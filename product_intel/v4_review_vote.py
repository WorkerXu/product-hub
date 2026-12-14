"""V4 M2 Phase C pure-text dual-model voting generator, executor, importer, and adjudicator.

Implements M2 design §6.1 and attr-spec §§1.2, 5, 7:
- ALL M2 9B (WeMM-Ecom-9B-FP8) and 4B (Qwen3-VL-4B-Instruct-FP8) voting requests are strictly
  pure text constructed ONLY from a text-field whitelist.
- Outbound payloads are hard-asserted by `assert_pure_text_vote_payload` to contain ZERO images,
  ZERO URLs, ZERO base64 `data:image/`, ZERO OCR, and ZERO visual descriptions (enforcing
  attr-spec §1.2 text-only attributes as well as M2 design §6.1(3)).
- Each candidate gets deterministic CPU-ranked target options (<= 8, same attr & brand scope,
  each showing canonical name + up to 5 existing surfaces) using literal, pinyin, bilingual,
  and same-product sample co-occurrence evidence.
- Compact Chinese voting prompt & 5-field JSON output (`action`, `target_concept_id`,
  `brand_scope`, `evidence_quotes`, `reason`); `applicable_categories`, `allowed_fields`,
  and `brand_only` are determined strictly on CPU from mining context.
- 9B defaults to `max_tokens=1024`; robust fenced/first-object JSON parser with automatic
  single retry doubling `max_tokens` on truncation or parse failure.
- Vote adjudication compares strictly core fields (`action`, `target`, `brand_scope`):
    * Double `reject` -> `agree` (`reject`) immediately (no secondary-field comparison).
    * Double `approve_alias` with matching folded target & brand_scope passing protection,
      cross-brand, and same-brand multi-target guards -> `agree` (`approve_alias`).
    * Otherwise `disagree` with reasons strictly in `action`, `target`, `brand_scope` (or
      explicit guard conflicts).
    * `missing_vote`, `failed`, `abstain`, `pending`, and `screened_out` tracked separately.
- Zero GPU calls during unit tests (supports injectable `httpx.AsyncBaseTransport` or mock/recorded JSONL).
"""

from __future__ import annotations

import asyncio
from collections import Counter, OrderedDict, defaultdict
from threading import RLock
from contextlib import closing
from dataclasses import dataclass
import difflib
import hashlib
import json
from pathlib import Path
import re
import time
from typing import Any, Iterable, Mapping

import httpx

try:
    from pypinyin import lazy_pinyin as _lazy_pinyin
except Exception:  # pragma: no cover - optional fallback
    _lazy_pinyin = None

from geefox_actuator.models.events import utc_now_iso
from product_intel.model_client import split_reasoning_and_content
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
DEFAULT_MAX_TARGET_OPTIONS = 8
DEFAULT_MAX_OPTION_SURFACES = 5
DEFAULT_MAX_TOKENS_9B = 1024
DEFAULT_MAX_TOKENS_4B = 512

VALID_VOTE_ACTIONS = frozenset({"approve_alias", "reject", "abstain", "new_concept"})
PROMPT_VOTE_ACTIONS = ("approve_alias", "reject", "abstain")

_ASCII_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")
_SLASH_SPLIT_RE = re.compile(r"[/／|｜]+")
_CODE_FENCE_BLOCK_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_CODE_FENCE_OPEN_RE = re.compile(r"^\s*```(?:json)?\s*", re.IGNORECASE)
_CODE_FENCE_CLOSE_RE = re.compile(r"\s*```\s*$")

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


class VoteJsonParseError(ValueError):
    """Raised when a model's voting output cannot be parsed or fails core field validation."""


def _ascii_boundary_ok(haystack: str, start: int, end: int) -> bool:
    if start > 0 and haystack[start - 1].isascii() and haystack[start - 1].isalnum():
        if haystack[start].isascii() and haystack[start].isalnum():
            return False
    if end < len(haystack) and haystack[end - 1].isascii() and haystack[end - 1].isalnum():
        if haystack[end].isascii() and haystack[end].isalnum():
            return False
    return True


def _find_brand_spans(norm_text: str, brand_surfs_norm: tuple[str, ...]) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    if not norm_text or not brand_surfs_norm:
        return spans
    for bs in brand_surfs_norm:
        if len(bs) < 2 or bs not in norm_text:
            continue
        pos = norm_text.find(bs)
        while pos >= 0:
            end = pos + len(bs)
            if _ascii_boundary_ok(norm_text, pos, end):
                spans.append((pos, end))
            pos = norm_text.find(bs, pos + 1)
    return spans


def _span_overlaps(span: tuple[int, int], blocked: list[tuple[int, int]]) -> bool:
    s0, e0 = span
    for s1, e1 in blocked:
        if s0 < e1 and s1 < e0:
            return True
    return False


def _cjk_only(text: str) -> str:
    return "".join(ch for ch in text if "\u4e00" <= ch <= "\u9fff")


def _ascii_tokens(text: str) -> tuple[str, ...]:
    return tuple(t for t in _ASCII_TOKEN_SPLIT_RE.split(text.lower()) if len(t) >= 2)


def _to_pinyin_features(text: str) -> tuple[str, tuple[str, ...]]:
    cjk = _cjk_only(text)
    if not cjk or _lazy_pinyin is None:
        return "", ()
    syls = tuple(str(s).lower() for s in _lazy_pinyin(cjk) if str(s).strip())
    return "".join(syls), syls


@dataclass(frozen=True, slots=True)
class _SurfaceFeatures:
    norm: str
    cjk: str
    cjk_set: frozenset[str]
    cjk_bigrams: frozenset[str]
    ascii_toks: frozenset[str]
    ascii_join: str
    pinyin_str: str
    pinyin_syls: frozenset[str]


@dataclass(frozen=True, slots=True)
class _IndexedTargetConcept:
    rep_cid: str
    canonical_name: str
    parent_concept_id: str | None
    ancestor_depth: int
    display_surfaces: tuple[str, ...]
    norm_surfaces: tuple[_SurfaceFeatures, ...]
    scan_surfaces: tuple[str, ...]


def _build_surface_features(norm_sf: str) -> _SurfaceFeatures:
    cjk = _cjk_only(norm_sf)
    cjk_set = frozenset(cjk)
    cjk_bigrams = frozenset(cjk[i : i + 2] for i in range(len(cjk) - 1)) if len(cjk) >= 2 else frozenset()
    a_toks = frozenset(_ascii_tokens(norm_sf))
    a_join = "".join(ch for ch in norm_sf.lower() if "a" <= ch <= "z" or "0" <= ch <= "9")
    py_str, py_syls = _to_pinyin_features(norm_sf)
    return _SurfaceFeatures(
        norm=norm_sf,
        cjk=cjk,
        cjk_set=cjk_set,
        cjk_bigrams=cjk_bigrams,
        ascii_toks=a_toks,
        ascii_join=a_join,
        pinyin_str=py_str,
        pinyin_syls=frozenset(py_syls),
    )


def _select_display_surfaces(
    canonical_label: str,
    member_canonicals: list[str],
    all_surfaces: list[str],
    max_surfaces: int = DEFAULT_MAX_OPTION_SURFACES,
) -> tuple[str, ...]:
    """Deterministically select up to `max_surfaces` existing surfaces (canonical + diverse CN/EN)."""
    ordered: list[str] = []
    seen_norm: set[str] = set()

    def _try_add(raw: str) -> None:
        clean = _sanitize_text_for_vote(raw, max_len=60)
        if not clean:
            return
        key = clean.casefold()
        if key in seen_norm:
            return
        seen_norm.add(key)
        ordered.append(clean)

    _try_add(canonical_label)
    for mc in member_canonicals:
        if len(ordered) >= max_surfaces:
            break
        _try_add(mc)
    # Prefer adding at least one opposite-script surface early if available
    canon_has_cjk = bool(_cjk_only(canonical_label))
    for sf in all_surfaces:
        if len(ordered) >= max_surfaces:
            break
        if bool(_cjk_only(sf)) != canon_has_cjk:
            _try_add(sf)
            break
    for sf in all_surfaces:
        if len(ordered) >= max_surfaces:
            break
        _try_add(sf)
    return tuple(ordered[:max_surfaces])


_TARGET_INDEX_LOCK = RLock()
_TARGET_INDEX_CACHE = OrderedDict()


def _get_release_target_index(m2_release: CompiledM2Release):
    key = (m2_release.release_digest, m2_release.lexicon_manifest_sha256,
           tuple(m2_release.profile_concepts_by_id))
    with _TARGET_INDEX_LOCK:
        if key not in _TARGET_INDEX_CACHE:
            _TARGET_INDEX_CACHE[key] = _build_target_index(m2_release)
            if len(_TARGET_INDEX_CACHE) > 8:
                _TARGET_INDEX_CACHE.popitem(last=False)
        _TARGET_INDEX_CACHE.move_to_end(key)
        return _TARGET_INDEX_CACHE[key]


def _build_target_index(m2_release: CompiledM2Release):
    lex = m2_release.lexicon
    members_by_rep: dict[str, list[str]] = defaultdict(list)
    for cid in sorted(lex.concepts.keys() | m2_release.profile_concepts_by_id.keys()):
        rcid = m2_release.resolve_representative_concept_id(cid) or cid
        members_by_rep[rcid].append(cid)

    # Group representative concepts by (attr_code, rep_brand_or_empty)
    buckets: dict[tuple[str, str], list[_IndexedTargetConcept]] = defaultdict(list)
    for rcid, member_cids in sorted(members_by_rep.items()):
        rent = m2_release.resolve_concept(rcid)
        if rent is None:
            continue
        member_order = [rcid, *[m for m in member_cids if m != rcid]]
        member_canonicals: list[str] = []
        raw_surfaces: list[str] = []
        seen_raw: set[str] = set()
        for mcid in member_order:
            ment = (m2_release.profile_concepts_by_id.get(mcid) or lex.concepts.get(mcid))
            if ment is None:
                continue
            if ment.canonical_label:
                member_canonicals.append(ment.canonical_label)
            for sf in ment.surfaces:
                if sf and sf not in seen_raw:
                    seen_raw.add(sf)
                    raw_surfaces.append(sf)

        display_sfs = _select_display_surfaces(
            rent.canonical_label,
            member_canonicals,
            raw_surfaces,
            max_surfaces=DEFAULT_MAX_OPTION_SURFACES,
        )
        parent_rep = (
            (m2_release.resolve_representative_concept_id(rent.parent_concept_id) or rent.parent_concept_id)
            if rent.parent_concept_id
            else None
        )
        anc_depth = len(lex.ancestors_of(rcid))
        brand_reps = sorted({m2_release.resolve_representative_concept_id(b) or b for b in rent.brand_scopes})
        brand_keys = brand_reps if brand_reps else [""]

        for attr_code in rent.attributes:
            seen_norm_sf: set[str] = set()
            sf_feats: list[_SurfaceFeatures] = []
            scan_sfs: list[str] = []
            for sf in raw_surfaces:
                sfn = lex.normalize(sf, attr_code=attr_code)
                if not sfn or sfn in seen_norm_sf:
                    continue
                seen_norm_sf.add(sfn)
                sf_feats.append(_build_surface_features(sfn))
                if (not sfn.isascii() and len(sfn) >= 2) or (sfn.isascii() and len(sfn) >= 3):
                    scan_sfs.append(sfn)
            # Longest-first for scan surfaces
            scan_sfs.sort(key=lambda s: (-len(s), s))
            indexed = _IndexedTargetConcept(
                rep_cid=rcid,
                canonical_name=rent.canonical_label,
                parent_concept_id=parent_rep,
                ancestor_depth=anc_depth,
                display_surfaces=display_sfs,
                norm_surfaces=tuple(sf_feats),
                scan_surfaces=tuple(scan_sfs),
            )
            for bkey in brand_keys:
                buckets[(attr_code, bkey)].append(indexed)

    frozen = {k: tuple(v) for k, v in buckets.items()}
    return frozen


def derive_candidate_context_scope(candidate: Mapping[str, Any]) -> dict[str, Any]:
    """Deterministically compute applicable_categories, allowed_fields, and brand_only from mined context."""
    cats: set[str] = set()
    fields: set[str] = set()

    for c in candidate.get("applicableCategories") or candidate.get("applicable_categories") or ():
        cs = str(c or "").strip()
        if cs:
            cats.add(cs)
    for f in candidate.get("allowedFields") or candidate.get("allowed_fields") or ():
        fs = str(f or "").strip()
        if fs:
            fields.add(fs)

    samples = candidate.get("representativeSamples") or candidate.get("representative_samples") or ()
    for samp in samples:
        if not isinstance(samp, Mapping):
            continue
        cat = str(samp.get("category") or "").strip()
        if cat:
            cats.add(cat)
        sf = str(samp.get("sourceField") or samp.get("source_field") or "").strip()
        if sf:
            fields.add(sf)

    brand_scope = str(candidate.get("brandScope") or candidate.get("brand_scope") or "").strip()
    return {
        "applicable_categories": sorted(cats),
        "allowed_fields": sorted(fields),
        "brand_only": bool(brand_scope),
    }


def _collect_attr_strip_suffixes(
    compiled: CompiledV4Profile | None,
    lex: Any,
    attr_code: str,
) -> tuple[str, ...]:
    if compiled is None:
        return ()
    sfxs: set[str] = set()
    root_attr = compiled.root_attrs_by_code.get(attr_code)
    if isinstance(root_attr, Mapping):
        pc = root_attr.get("parseConfig") or {}
        for x in pc.get("stripSuffixes") or ():
            nx = lex.normalize(str(x), attr_code=attr_code)
            if nx:
                sfxs.add(nx)
    for br in compiled.branches_by_category.values():
        adef = br.effective_attrs_by_code.get(attr_code)
        if isinstance(adef, Mapping):
            pc = adef.get("parseConfig") or {}
            for x in pc.get("stripSuffixes") or ():
                nx = lex.normalize(str(x), attr_code=attr_code)
                if nx:
                    sfxs.add(nx)
    return tuple(sorted(sfxs, key=lambda s: (-len(s), s)))


def build_candidate_target_options(
    *,
    m2_release: CompiledM2Release,
    attr_code: str,
    brand_scope: str,
    normalized_surface: str,
    raw_surface: str | None = None,
    representative_samples: Iterable[Mapping[str, Any]] | None = None,
    compiled: CompiledV4Profile | None = None,
    suggested_target_concept_id: str | None = None,
    max_options: int = DEFAULT_MAX_TARGET_OPTIONS,
    max_surfaces: int = DEFAULT_MAX_OPTION_SURFACES,
    include_scores: bool = False,
) -> list[dict[str, Any]]:
    """Select bounded (<= 8) deterministic target concept options from the release lexicon.

    Strictly scoped to the same `attr_code` and `brand_scope`. Ranks candidates deterministically using:
    1. Literal overlap (exact, brand/suffix/slash-stripped, substring, ASCII tokens, CJK bigrams/chars).
    2. Pinyin overlap (CJK <-> CJK homophones/syllables) and cross-lingual phonetic/fuzzy similarity (CN <-> EN).
    3. Representative sample co-occurrence (already-matched series/concept on the same item + brand-masked snippet hits).
    """
    lex = m2_release.lexicon
    rep_brand = m2_release.resolve_representative_concept_id(brand_scope) if brand_scope else ""
    idx = _get_release_target_index(m2_release)

    entries: list[_IndexedTargetConcept] = []
    seen_rep: set[str] = set()
    if rep_brand:
        for bucket_key in ((attr_code, rep_brand), (attr_code, "")):
            for ent in idx.get(bucket_key, ()):
                if ent.rep_cid not in seen_rep:
                    seen_rep.add(ent.rep_cid)
                    entries.append(ent)
    else:
        for ent in idx.get((attr_code, ""), ()):
            if ent.rep_cid not in seen_rep:
                seen_rep.add(ent.rep_cid)
                entries.append(ent)

    if not entries:
        return []

    norm_surf = lex.normalize(normalized_surface or raw_surface or "", attr_code=attr_code)
    sugg_rep = (
        m2_release.resolve_representative_concept_id(suggested_target_concept_id)
        if suggested_target_concept_id
        else None
    )

    # Candidate surface variants (slash-split, brand-prefix-stripped, profile suffix-stripped)
    brand_surfs_norm = lex.brand_surfaces_norm_for(rep_brand) if rep_brand else ()
    cand_variants: list[str] = []
    if norm_surf:
        cand_variants.append(norm_surf)
    for part in _SLASH_SPLIT_RE.split(norm_surf):
        p = part.strip()
        if p and p not in cand_variants:
            cand_variants.append(p)
    for bs in brand_surfs_norm:
        if norm_surf.startswith(bs) and len(norm_surf) > len(bs) + 1:
            rem = norm_surf[len(bs) :].strip(" -_/")
            if rem and rem not in cand_variants:
                cand_variants.append(rem)
    strip_sfxs = _collect_attr_strip_suffixes(compiled, lex, attr_code)
    for v in list(cand_variants):
        for sfx in strip_sfxs:
            if len(v) > len(sfx) + 1 and v.endswith(sfx):
                rem = v[: -len(sfx)].strip()
                if rem and rem not in cand_variants:
                    cand_variants.append(rem)
                break

    cand_feat = _build_surface_features(norm_surf)
    variant_ascii_toks: set[str] = set(cand_feat.ascii_toks)
    for v in cand_variants:
        variant_ascii_toks.update(_ascii_tokens(v))

    # Collect sample co-occurrence evidence (direct already-matched concepts + brand-masked snippet texts)
    samples_list = [s for s in (representative_samples or ()) if isinstance(s, Mapping)][:5]
    n_samples = len(samples_list)
    direct_concept_hits: Counter[str] = Counter()
    sample_norm_texts: list[tuple[str, list[tuple[int, int]]]] = []
    is_brand_scoped_scan = bool(rep_brand) or attr_code == "series"
    for samp in samples_list:
        for mk in ("matchedConceptId", "matchedSeriesConceptId", "matched_concept_id", "matched_series_concept_id"):
            mc = samp.get(mk)
            if mc:
                mrep = m2_release.resolve_representative_concept_id(str(mc)) or str(mc)
                if mrep:
                    direct_concept_hits[mrep] += 1
        for mlist_k in ("cooccurringConceptIds", "cooccurring_concept_ids"):
            for mc in samp.get(mlist_k) or ():
                if mc:
                    mrep = m2_release.resolve_representative_concept_id(str(mc)) or str(mc)
                    if mrep:
                        direct_concept_hits[mrep] += 1

        snips = samp.get("fieldSnippets")
        if isinstance(snips, Mapping):
            src_f = str(samp.get("sourceField") or "").strip()
            parts: list[str] = []
            if is_brand_scoped_scan:
                scan_keys = list(
                    dict.fromkeys([src_f, "title", "sku_name", "series_name", "series_other_name", "alias_name"])
                )
            else:
                scan_keys = [src_f] if src_f else []
            for fk in scan_keys:
                if fk and snips.get(fk):
                    nv = lex.normalize(str(snips[fk]), attr_code=attr_code)
                    if nv:
                        parts.append(nv)
            if parts:
                joined = " | ".join(parts)
                b_spans = _find_brand_spans(joined, brand_surfs_norm) if brand_surfs_norm else []
                sample_norm_texts.append((joined, b_spans))

    scored: list[tuple[int, int, str, dict[str, Any]]] = []
    eff_max_sfs = max(1, int(max_surfaces))

    for entry in entries:
        best_lex_score = 0
        for sf in entry.norm_surfaces:
            sfn = sf.norm
            if not sfn:
                continue
            if norm_surf and sfn == norm_surf:
                best_lex_score = max(best_lex_score, 1000)
                continue
            for v in cand_variants:
                if not v:
                    continue
                if sfn == v:
                    best_lex_score = max(best_lex_score, 720)
                elif len(v) >= 2 and len(sfn) >= 2 and (v in sfn or sfn in v):
                    # Enforce ASCII boundary if both are ASCII to avoid 'lou' matching 'louis'
                    if v.isascii() and sfn.isascii():
                        longer, shorter = (sfn, v) if len(sfn) >= len(v) else (v, sfn)
                        pos = longer.find(shorter)
                        if pos < 0 or not _ascii_boundary_ok(longer, pos, pos + len(shorter)):
                            continue
                    ratio = min(len(v), len(sfn)) / max(len(v), len(sfn))
                    best_lex_score = max(best_lex_score, int(180 + 260 * ratio))

            # ASCII token overlap
            if variant_ascii_toks and sf.ascii_toks:
                inter = variant_ascii_toks & sf.ascii_toks
                if inter:
                    jacc = len(inter) / len(variant_ascii_toks | sf.ascii_toks)
                    cov = len(inter) / min(len(variant_ascii_toks), len(sf.ascii_toks))
                    best_lex_score = max(best_lex_score, int(120 + 180 * jacc + 120 * cov))

            # CJK bigram & character overlap
            if cand_feat.cjk_set and sf.cjk_set:
                ch_inter = cand_feat.cjk_set & sf.cjk_set
                if ch_inter:
                    bi_inter = cand_feat.cjk_bigrams & sf.cjk_bigrams
                    min_set_len = min(len(cand_feat.cjk_set), len(sf.cjk_set))
                    if bi_inter or len(ch_inter) >= 2 or min_set_len <= 2:
                        max_set_len = max(len(cand_feat.cjk_set), len(sf.cjk_set))
                        sc_c = int(
                            min(len(bi_inter) * 100, 300)
                            + 160 * (len(ch_inter) / max_set_len)
                            + 90 * (len(ch_inter) / min_set_len)
                        )
                        best_lex_score = max(best_lex_score, min(sc_c, 480))

            # Pinyin overlap (CJK <-> CJK) and phonetic/cross-lingual similarity (CJK pinyin <-> Latin)
            if cand_feat.pinyin_str and sf.pinyin_str:
                if cand_feat.pinyin_str == sf.pinyin_str:
                    best_lex_score = max(best_lex_score, 560)
                elif len(cand_feat.pinyin_syls) >= 2 and len(sf.pinyin_syls) >= 2:
                    inter_syl = cand_feat.pinyin_syls & sf.pinyin_syls
                    if inter_syl:
                        r_py = len(inter_syl) / max(len(cand_feat.pinyin_syls), len(sf.pinyin_syls))
                        best_lex_score = max(best_lex_score, int(100 + 220 * r_py))

            if cand_feat.pinyin_str and sf.ascii_join and len(cand_feat.pinyin_str) >= 3 and len(sf.ascii_join) >= 3:
                rat = difflib.SequenceMatcher(None, cand_feat.pinyin_str, sf.ascii_join).ratio()
                if rat >= 0.58:
                    best_lex_score = max(best_lex_score, int(rat * 260))
            elif sf.pinyin_str and cand_feat.ascii_join and len(sf.pinyin_str) >= 3 and len(cand_feat.ascii_join) >= 3:
                rat = difflib.SequenceMatcher(None, sf.pinyin_str, cand_feat.ascii_join).ratio()
                if rat >= 0.58:
                    best_lex_score = max(best_lex_score, int(rat * 260))
            elif cand_feat.ascii_join and sf.ascii_join and len(cand_feat.ascii_join) >= 4 and len(sf.ascii_join) >= 4:
                rat = difflib.SequenceMatcher(None, cand_feat.ascii_join, sf.ascii_join).ratio()
                if rat >= 0.65:
                    best_lex_score = max(best_lex_score, int(rat * 240))

        # Representative sample co-occurrence score
        cooccur_score = 0
        if n_samples > 0:
            d_hits = direct_concept_hits.get(entry.rep_cid, 0)
            if d_hits > 0:
                cooccur_score = max(cooccur_score, int(160 + 380 * (d_hits / n_samples)))
            if sample_norm_texts and entry.scan_surfaces:
                txt_hits = 0
                for st, b_spans in sample_norm_texts:
                    matched_st = False
                    for scan_sf in entry.scan_surfaces:
                        if scan_sf == norm_surf or scan_sf not in st:
                            continue
                        pos = st.find(scan_sf)
                        while pos >= 0:
                            end = pos + len(scan_sf)
                            if _ascii_boundary_ok(st, pos, end) and not _span_overlaps((pos, end), b_spans):
                                matched_st = True
                                break
                            pos = st.find(scan_sf, pos + 1)
                        if matched_st:
                            break
                    if matched_st:
                        txt_hits += 1
                if txt_hits > 0:
                    cooccur_score = max(cooccur_score, int(140 + 280 * (txt_hits / len(sample_norm_texts))))

        total_score = best_lex_score + cooccur_score
        if sugg_rep and entry.rep_cid == sugg_rep and total_score == 0:
            total_score = 1
        elif sugg_rep and entry.rep_cid == sugg_rep:
            total_score += 50

        opt: dict[str, Any] = {
            "conceptId": entry.rep_cid,
            "canonicalName": entry.canonical_name,
            "surfaces": list(entry.display_surfaces[:eff_max_sfs]),
        }
        if entry.parent_concept_id:
            opt["parentConceptId"] = entry.parent_concept_id
        if include_scores:
            opt["matchScore"] = total_score
        scored.append((-total_score, entry.ancestor_depth, entry.rep_cid, opt))

    scored.sort(key=lambda x: (x[0], x[1], x[2]))
    return [opt for _, _, _, opt in scored[: max(1, int(max_options))]]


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
                        "enum": list(PROMPT_VOTE_ACTIONS),
                    },
                    "target_concept_id": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                    "brand_scope": {"type": "string"},
                    "evidence_quotes": {"type": "array", "items": {"type": "string"}},
                    "reason": {"type": "string"},
                },
                "required": [
                    "action",
                    "target_concept_id",
                    "brand_scope",
                    "evidence_quotes",
                    "reason",
                ],
                "additionalProperties": False,
            },
        },
    }


def parse_vote_response_json(text: str) -> dict[str, Any]:
    """Robustly parse one voting JSON object: strip markdown code fences and decode first complete object."""
    if not isinstance(text, str) or not text.strip():
        raise VoteJsonParseError("Empty model output; cannot parse vote JSON.")

    cleaned = text.strip()
    fence_m = _CODE_FENCE_BLOCK_RE.search(cleaned)
    if fence_m:
        cleaned = fence_m.group(1).strip()
    else:
        cleaned = _CODE_FENCE_OPEN_RE.sub("", cleaned)
        cleaned = _CODE_FENCE_CLOSE_RE.sub("", cleaned).strip()

    first_brace = cleaned.find("{")
    if first_brace < 0:
        raise VoteJsonParseError(f"No JSON object found in model output: {cleaned[:160]!r}")

    try:
        parsed, _end_idx = json.JSONDecoder().raw_decode(cleaned, first_brace)
    except json.JSONDecodeError as exc:
        raise VoteJsonParseError(f"Vote JSON parse failed (possibly truncated): {exc}") from exc

    if not isinstance(parsed, dict):
        raise VoteJsonParseError(f"Expected JSON object for vote, got {type(parsed).__name__}.")

    for req_k in ("action", "target_concept_id", "brand_scope", "evidence_quotes", "reason"):
        if req_k not in parsed:
            raise VoteJsonParseError(f"Missing required key '{req_k}' in vote JSON output.")

    action = str(parsed.get("action") or "").strip().lower()
    if action not in VALID_VOTE_ACTIONS:
        raise VoteJsonParseError(f"Invalid vote action: {parsed.get('action')!r}")

    target_raw = parsed.get("target_concept_id")
    if target_raw is not None and not isinstance(target_raw, str):
        raise VoteJsonParseError(f"Invalid target_concept_id type: {type(target_raw).__name__}")
    target_cid = target_raw.strip() if isinstance(target_raw, str) and target_raw.strip() else None

    bs_raw = parsed.get("brand_scope")
    if bs_raw is not None and not isinstance(bs_raw, str):
        raise VoteJsonParseError(f"Invalid brand_scope type: {type(bs_raw).__name__}")
    brand_scope = bs_raw.strip() if isinstance(bs_raw, str) else ""

    ev_raw = parsed.get("evidence_quotes")
    if not isinstance(ev_raw, list):
        raise VoteJsonParseError(f"evidence_quotes must be a list, got {type(ev_raw).__name__}")
    evidence_quotes = [str(q).strip() for q in ev_raw if isinstance(q, str) and str(q).strip()][:3]

    reason_raw = parsed.get("reason")
    if not isinstance(reason_raw, str):
        raise VoteJsonParseError(f"reason must be a string, got {type(reason_raw).__name__}")
    reason = " ".join(reason_raw.split())

    out: dict[str, Any] = {
        "action": action,
        "target_concept_id": target_cid,
        "brand_scope": brand_scope,
        "evidence_quotes": evidence_quotes,
        "reason": reason,
    }
    if "rule_kind" in parsed and parsed["rule_kind"] in ("official", "synonym", "nickname"):
        out["rule_kind"] = parsed["rule_kind"]
    return out


def _default_max_tokens_for_model(model_name: str, voter: str | None = None) -> int:
    if voter == "9b":
        return DEFAULT_MAX_TOKENS_9B
    if voter == "4b":
        return DEFAULT_MAX_TOKENS_4B
    low = str(model_name or "").lower()
    if "4b" in low and "9b" not in low:
        return DEFAULT_MAX_TOKENS_4B
    return DEFAULT_MAX_TOKENS_9B


def build_pure_text_vote_payload(
    *,
    candidate: Mapping[str, Any],
    m2_release: CompiledM2Release,
    model_name: str,
    compiled: CompiledV4Profile | None = None,
    voter: str | None = None,
    max_options: int = DEFAULT_MAX_TARGET_OPTIONS,
    max_tokens: int | None = None,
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

    raw_samples = candidate.get("representativeSamples") or candidate.get("representative_samples") or []
    options = build_candidate_target_options(
        m2_release=m2_release,
        attr_code=attr_code,
        brand_scope=brand_scope,
        normalized_surface=norm_surf,
        raw_surface=raw_surf,
        representative_samples=raw_samples,
        compiled=compiled,
        suggested_target_concept_id=str(sugg_cid) if sugg_cid else None,
        max_options=max_options,
        max_surfaces=DEFAULT_MAX_OPTION_SURFACES,
    )

    clean_samples = [
        sanitize_sample_for_pure_text_vote(s)
        for s in raw_samples[:5]
        if isinstance(s, Mapping)
    ]

    sys_prompt = (
        "你是纯文本属性词表复核员，只能依据提供的文本样本判断候选写法是否对应候选目标之一。\n"
        "批准（approve_alias）：写法是某选项在该品牌下的通行叫法、俗称、译名或缩写，且代表样本支持；不得合并不同规格、成色或上下位层级。\n"
        "驳回（reject）：泛词、描述词、其他属性的值、或不对应任何选项。\n"
        "弃权（abstain）：文本证据不足或矛盾，无法判断。\n"
        "只输出严格 JSON，字段固定为 action、target_concept_id、brand_scope、evidence_quotes（最多3条原文短句）、reason（不超过40字）。"
        "仅 approve_alias 时填候选目标中的 conceptId，否则 target_concept_id 填 null；brand_scope 沿用候选的 brand_scope。"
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

    eff_max_tokens = int(max_tokens) if max_tokens is not None else _default_max_tokens_for_model(model_name, voter)
    payload: dict[str, Any] = {
        "model": str(model_name),
        "temperature": 0.0,
        "max_tokens": max(128, eff_max_tokens),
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
    compiled: CompiledV4Profile | None = None,
    batch_id: str | None = None,
    out_9b_path: str | Path | None = None,
    out_4b_path: str | Path | None = None,
    model_9b: str = DEFAULT_MODEL_9B,
    model_4b: str = DEFAULT_MODEL_4B,
    min_distinct_items: int = 1,
    limit: int = 500,
    max_options: int = DEFAULT_MAX_TARGET_OPTIONS,
    only_pending_votes: bool = True,
) -> dict[str, Any]:
    """Generate strict pure-text 9B and 4B voting request JSONL files (excluding `screened_out` candidates)."""
    clauses = ["profile_id = ?", "distinct_item_count >= ?", "vote_status != 'screened_out'"]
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
                compiled=compiled,
                voter=voter,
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
    """Execute generated pure-text voting requests against an OpenAI-compatible endpoint (or mock transport).

    Automatically retries ONCE with doubled `max_tokens` when JSON output is truncated or fails parsing.
    """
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
        base_payload = dict(req_rec["payload"])
        # Re-assert strict pure-text invariant immediately before every outbound POST
        assert_pure_text_vote_payload(base_payload)
        t0 = time.perf_counter()
        base_max_tokens = max(128, int(base_payload.get("max_tokens") or DEFAULT_MAX_TOKENS_9B))

        async with sem:
            retried = False
            last_exc: Exception | None = None
            cur_max_tokens = base_max_tokens
            for attempt in (0, 1):
                cur_payload = base_payload if attempt == 0 else {**base_payload, "max_tokens": cur_max_tokens}
                assert_pure_text_vote_payload(cur_payload)
                try:
                    resp = await client.post(url, json=cur_payload, headers=headers)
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
                            "retriedForTruncation": retried,
                            "effectiveMaxTokens": cur_max_tokens,
                            "errorType": "http_error",
                            "errorMessage": f"HTTP {resp.status_code}: {resp.text[:300]}",
                            "vote": None,
                            "latencyMs": latency_ms,
                            "votedAt": utc_now_iso(),
                        }
                    data = resp.json()
                    choices = data.get("choices") or []
                    if not choices:
                        raise VoteJsonParseError("Missing 'choices' in chat completion response.")
                    choice0 = choices[0] or {}
                    finish_reason = str(choice0.get("finish_reason") or "").strip().lower()
                    msg = choice0.get("message") or {}
                    raw_content = msg.get("content") or ""
                    parsed_reasoning = msg.get("reasoning") or msg.get("reasoning_content")
                    _, final_text = split_reasoning_and_content(
                        raw_content,
                        parsed_reasoning=parsed_reasoning,
                        thinking_expected=False,
                    )
                    try:
                        vote_obj = parse_vote_response_json(final_text)
                    except VoteJsonParseError as parse_exc:
                        last_exc = parse_exc
                        if attempt == 0:
                            retried = True
                            cur_max_tokens = cur_max_tokens * 2
                            continue
                        raise
                    return {
                        "requestId": req_rec.get("requestId"),
                        "candidateId": req_rec["candidateId"],
                        "voter": req_rec["voter"],
                        "model": req_rec["model"],
                        "requestSha256": req_rec.get("requestSha256"),
                        "status": "ok",
                        "hasImage": False,
                        "retriedForTruncation": retried,
                        "effectiveMaxTokens": cur_max_tokens,
                        "finishReason": finish_reason or "stop",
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
                        "retriedForTruncation": retried,
                        "effectiveMaxTokens": cur_max_tokens,
                        "errorType": "timeout",
                        "errorMessage": str(exc),
                        "vote": None,
                        "latencyMs": round((time.perf_counter() - t0) * 1000.0, 2),
                        "votedAt": utc_now_iso(),
                    }
                except Exception as exc:
                    last_exc = exc
                    if attempt == 0 and isinstance(exc, (VoteJsonParseError, json.JSONDecodeError)):
                        retried = True
                        cur_max_tokens = cur_max_tokens * 2
                        continue
                    return {
                        "requestId": req_rec.get("requestId"),
                        "candidateId": req_rec["candidateId"],
                        "voter": req_rec["voter"],
                        "model": req_rec["model"],
                        "requestSha256": req_rec.get("requestSha256"),
                        "status": "failed",
                        "hasImage": False,
                        "retriedForTruncation": retried,
                        "effectiveMaxTokens": cur_max_tokens,
                        "errorType": type(exc).__name__,
                        "errorMessage": str(exc),
                        "vote": None,
                        "latencyMs": round((time.perf_counter() - t0) * 1000.0, 2),
                        "votedAt": utc_now_iso(),
                    }

            return {
                "requestId": req_rec.get("requestId"),
                "candidateId": req_rec["candidateId"],
                "voter": req_rec["voter"],
                "model": req_rec["model"],
                "requestSha256": req_rec.get("requestSha256"),
                "status": "failed",
                "hasImage": False,
                "retriedForTruncation": retried,
                "effectiveMaxTokens": cur_max_tokens,
                "errorType": type(last_exc).__name__ if last_exc else "VoteExecutionError",
                "errorMessage": str(last_exc) if last_exc else "Unknown vote execution failure",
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
    retried_cnt = sum(1 for r in results if r.get("retriedForTruncation"))
    retry_ok_cnt = sum(1 for r in results if r.get("retriedForTruncation") and r["status"] == "ok")
    return {
        "requestsPath": str(in_p),
        "outVotesPath": str(out_p),
        "totalRequests": len(results),
        "okCount": ok_cnt,
        "failedCount": fail_cnt,
        "retriedCount": retried_cnt,
        "retryRecoveredCount": retry_ok_cnt,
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
    brand_scope = str(v.get("brand_scope") or v.get("brandScope") or "").strip()
    target_cid = str(v.get("target_concept_id") or v.get("targetConceptId") or "").strip() or None
    rule_kind = str(v.get("rule_kind") or v.get("ruleKind") or "").strip().lower() or None
    ev_quotes = [str(q).strip() for q in (v.get("evidence_quotes") or v.get("evidenceQuotes") or []) if str(q).strip()][:3]
    reason = str(v.get("reason") or "").strip()
    return (
        "ok",
        {
            "action": action,
            "brand_scope": brand_scope,
            "target_concept_id": target_cid,
            "rule_kind": rule_kind,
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
    """Adjudicate 9B + 4B votes for ONE candidate on core fields (`action`, `target`, `brand_scope`) only.

    - Double `reject` -> `agree` (`reject`) immediately without comparing secondary fields.
    - Double `approve_alias` with matching equivalence-folded `target` and `brand_scope`, passing
      protection, cross-brand, and same-brand multi-target guards -> `agree` (`approve_alias`).
    - All secondary scoping fields (`applicable_categories`, `allowed_fields`, `brand_only`) are
      derived strictly on CPU from the candidate's mining context.
    - Otherwise -> `disagree` with core reasons in `action` / `target` / `brand_scope` (or guard conflicts).
    - `pending`, `missing_vote`, `failed`, `abstain` remain tracked separately.
    """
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
    cpu_ctx = derive_candidate_context_scope(candidate)

    # Rule 1: Both votes reject -> immediately agree (reject), never compare other fields
    if v9["action"] == "reject" and v4["action"] == "reject":
        return "agree", {
            "reasons": ["unanimous_reject"],
            "agreedAction": "reject",
            "agreedAttrCode": cand_attr,
            "agreedBrandScope": cand_brand_rep,
            "agreedTargetConceptId": None,
            "agreedRuleKind": None,
            "agreedApplicableCategories": cpu_ctx["applicable_categories"],
            "agreedAllowedFields": cpu_ctx["allowed_fields"],
            "agreedBrandOnly": cpu_ctx["brand_only"],
        }

    b9 = m2_release.resolve_representative_concept_id(v9["brand_scope"]) if v9["brand_scope"] else ""
    b4 = m2_release.resolve_representative_concept_id(v4["brand_scope"]) if v4["brand_scope"] else ""
    t9 = m2_release.resolve_representative_concept_id(v9["target_concept_id"]) if v9["target_concept_id"] else None
    t4 = m2_release.resolve_representative_concept_id(v4["target_concept_id"]) if v4["target_concept_id"] else None

    disagree_reasons: list[str] = []
    disagree_categories: list[str] = []

    if v9["action"] != v4["action"]:
        disagree_reasons.append(f"action:{v9['action']}!={v4['action']}")
        disagree_categories.append("action")
    elif v9["action"] != "approve_alias":
        disagree_reasons.append(f"action:unsupported:{v9['action']}")
        disagree_categories.append("action")
    else:
        if b9 != b4 or (cand_brand_rep and b9 != cand_brand_rep) or (cand_brand_rep and b4 != cand_brand_rep):
            disagree_reasons.append(f"brand_scope:{b9}/{b4}/cand={cand_brand_rep}")
            disagree_categories.append("brand_scope")
        if t9 != t4:
            if t9 and t4 and lex.are_hierarchically_related(t9, t4):
                disagree_reasons.append(f"target:granularity_mismatch:{t9}!={t4}")
            else:
                disagree_reasons.append(f"target:{t9}!={t4}")
            disagree_categories.append("target")

    if disagree_reasons:
        return "disagree", {
            "reasons": disagree_reasons,
            "disagreeCategories": disagree_categories,
            "vote9bResolved": {**v9, "brand_scope": b9, "target_concept_id": t9},
            "vote4bResolved": {**v4, "brand_scope": b4, "target_concept_id": t4},
        }

    # Both votes agree on approve_alias + target + brand_scope; run protection, cross-brand, multi-target guards!
    agreed_attr = cand_attr
    agreed_brand = b9
    agreed_target = t9

    if not agreed_target:
        return "disagree", {"reasons": ["target:missing_target_concept_id"], "disagreeCategories": ["target"]}
    target_ent = m2_release.resolve_concept(agreed_target)
    if target_ent is None:
        return "disagree", {"reasons": [f"target:unknown_target_concept:{agreed_target}"], "disagreeCategories": ["target"]}
    if agreed_attr and agreed_attr not in target_ent.attributes:
        return "disagree", {
            "reasons": [f"target:cross_attribute_target:{agreed_attr}->{agreed_target}"],
            "disagreeCategories": ["target"],
        }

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
            return "disagree", {
                "reasons": ["cross_brand_confusion:missing_brand_scope"],
                "guardConflictType": "cross_brand_confusion",
            }
        if target_brands and agreed_brand not in target_brands:
            return "disagree", {
                "reasons": [f"cross_brand_confusion:{agreed_brand}_not_in_{sorted(target_brands)}"],
                "guardConflictType": "cross_brand_confusion",
            }
    elif not agreed_brand:
        if m2_release.is_surface_brand_only(agreed_attr, cand_norm_surf):
            return "disagree", {
                "reasons": ["cross_brand_confusion:surface_is_brand_only"],
                "guardConflictType": "cross_brand_confusion",
            }
        if any(
            (agreed_attr, c, cand_norm_surf) in getattr(lex, "_colliding_brand_keys", ())
            for c in ("*", *target_ent.categories)
        ):
            return "disagree", {
                "reasons": ["cross_brand_confusion:colliding_brand_surface"],
                "guardConflictType": "cross_brand_confusion",
            }

    # Same-brand multi-target conflict check (against existing release rules / existing batch targets)
    alias_sk = format_scope_key((("brand", agreed_brand),)) if agreed_brand else ""
    existing_rule = m2_release.lookup_approved_rule(agreed_attr, alias_sk, cand_norm_surf)
    if existing_rule is not None and existing_rule.target_concept_id != agreed_target:
        return "disagree", {
            "reasons": [f"same_brand_multi_target:existing_rule={existing_rule.target_concept_id}!=vote={agreed_target}"],
            "guardConflictType": "same_brand_multi_target",
        }
    other_targets = {t for t in existing_same_key_targets if t and t != agreed_target}
    if other_targets:
        return "disagree", {
            "reasons": [f"same_brand_multi_target:conflicts={sorted(other_targets)}"],
            "guardConflictType": "same_brand_multi_target",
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
        return "disagree", {
            "reasons": [f"protection_conflict:{cand_raw_surf}->{agreed_target}"],
            "guardConflictType": "protection_conflict",
        }

    return "agree", {
        "reasons": ["unanimous_and_verified"],
        "agreedAction": "approve_alias",
        "agreedAttrCode": agreed_attr,
        "agreedBrandScope": agreed_brand,
        "agreedTargetConceptId": agreed_target,
        "agreedTargetCanonicalName": target_ent.canonical_label,
        "agreedRuleKind": v9["rule_kind"] or ("nickname" if agreed_brand else "synonym"),
        "agreedApplicableCategories": cpu_ctx["applicable_categories"],
        "agreedAllowedFields": cpu_ctx["allowed_fields"],
        "agreedBrandOnly": cpu_ctx["brand_only"],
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
        conn.execute("BEGIN IMMEDIATE")
        store._check_profile_maintenance_conn(conn, profile_id)
        if all_cids:
            found_rows: list[Any] = []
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
                """
                SELECT * FROM pi_v4_review_candidate
                WHERE profile_id = ? AND batch_id = ? AND vote_status != 'screened_out'
                """,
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

            cpu_ctx = derive_candidate_context_scope(cand)
            app_cats_json = json.dumps(cpu_ctx["applicable_categories"], ensure_ascii=False, separators=(",", ":"))
            allowed_fields_json = json.dumps(cpu_ctx["allowed_fields"], ensure_ascii=False, separators=(",", ":"))

            updates.append(
                (
                    json.dumps(v9_eff, ensure_ascii=False, separators=(",", ":")) if v9_eff is not None else None,
                    json.dumps(v4_eff, ensure_ascii=False, separators=(",", ":")) if v4_eff is not None else None,
                    v_status,
                    queue_section({"voteStatus": v_status, "voteDetail": v_detail, "suggestedAction": sugg_act}),
                    json.dumps(v_detail, ensure_ascii=False, separators=(",", ":")),
                    sugg_act,
                    sugg_cid,
                    sugg_name,
                    sugg_rk,
                    app_cats_json,
                    allowed_fields_json,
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
                    vote_status = ?, queue_section = ?, row_version = row_version + 1,
                    vote_detail_json = ?,
                    suggested_action = ?,
                    suggested_target_concept_id = ?,
                    suggested_target_name = ?,
                    suggested_rule_kind = ?,
                    applicable_categories_json = ?,
                    allowed_fields_json = ?,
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


def _md_cell(text: Any, max_len: int = 120) -> str:
    s = str(text or "").replace("\r", " ").replace("\n", " ").replace("|", "\\|").strip()
    s = " ".join(s.split())
    if len(s) > max_len:
        return s[:max_len] + "..."
    return s


def _format_vote_short(vote_raw: Mapping[str, Any] | None) -> str:
    if not isinstance(vote_raw, Mapping):
        return "-"
    st = str(vote_raw.get("status") or "ok").strip().lower()
    if st != "ok":
        err = str(vote_raw.get("errorType") or "failed").strip()
        return f"failed({err})"
    if vote_raw.get("hasImage") or vote_raw.get("has_image"):
        return "failed(image)"
    v = vote_raw.get("vote") if isinstance(vote_raw.get("vote"), Mapping) else vote_raw
    if not isinstance(v, Mapping):
        return "-"
    act = str(v.get("action") or "-").strip()
    tcid = str(v.get("target_concept_id") or v.get("targetConceptId") or "").strip()
    if act == "approve_alias" and tcid:
        return f"{act}:{tcid}"
    return act


def _format_sample_snippets(samples: Any, max_samples: int = 2) -> str:
    if not isinstance(samples, list) or not samples:
        return "-"
    parts: list[str] = []
    for s in samples[:max_samples]:
        if not isinstance(s, Mapping):
            continue
        src_f = str(s.get("sourceField") or "").strip()
        snips = s.get("fieldSnippets") if isinstance(s.get("fieldSnippets"), Mapping) else {}
        text = ""
        if src_f and snips.get(src_f):
            text = _sanitize_text_for_vote(snips[src_f], max_len=55)
        elif snips.get("title"):
            text = _sanitize_text_for_vote(snips["title"], max_len=55)
        elif snips.get("sku_name"):
            text = _sanitize_text_for_vote(snips["sku_name"], max_len=55)
        else:
            text = _sanitize_text_for_vote(s.get("span") or s.get("rawSurface") or "", max_len=55)
        if not text:
            continue
        prefix = f"[{src_f}] " if src_f else ""
        parts.append(f"{prefix}{text}")
    return _md_cell(" ; ".join(parts), max_len=150) if parts else "-"


def _is_cross_brand_or_multi_target(cand: Mapping[str, Any]) -> bool:
    vd = cand.get("voteDetail") if isinstance(cand.get("voteDetail"), Mapping) else {}
    gtype = str(vd.get("guardConflictType") or "").strip()
    if gtype in ("cross_brand_confusion", "same_brand_multi_target"):
        return True
    reasons = vd.get("reasons") or ()
    if not isinstance(reasons, (list,tuple)):
        return False
    return any(
        str(r).startswith("cross_brand_confusion") or str(r).startswith("same_brand_multi_target")
        for r in reasons
    )


def queue_section(cand: Mapping[str, Any]) -> str:
    if _is_cross_brand_or_multi_target(cand):
        return "cross_brand_or_multi"
    status = cand.get("voteStatus")
    if status == "agree":
        return "agree_approve" if _is_agree_approve(cand) else "agree_reject"
    return status if status in ("screened_out", "disagree") else "abstain"


def _is_agree_approve(cand: Mapping[str, Any]) -> bool:
    vd = cand.get("voteDetail") if isinstance(cand.get("voteDetail"), Mapping) else {}
    agreed_act = str(vd.get("agreedAction") or "").strip().lower()
    if agreed_act:
        return agreed_act == "approve_alias"
    sugg_act = str(cand.get("suggestedAction") or "").strip().lower()
    return sugg_act != "reject"


def _build_batch_decisions_payload(
    *,
    batch_id: str | None,
    agree_approve: list[dict[str, Any]],
    agree_reject: list[dict[str, Any]],
    screened_out: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Build ready-to-submit decision batches for main-chat (`v4_review_cli.py decide --decisions-json`)."""
    btag = str(batch_id or "all").strip()
    decisions: list[dict[str, Any]] = []

    for idx, c in enumerate(agree_approve, start=1):
        vd = c.get("voteDetail") if isinstance(c.get("voteDetail"), Mapping) else {}
        ctx = derive_candidate_context_scope(c)
        target_cid = vd.get("agreedTargetConceptId") or c.get("suggestedTargetConceptId")
        target_name = vd.get("agreedTargetCanonicalName") or c.get("suggestedTargetName")
        rule_kind = vd.get("agreedRuleKind") or c.get("suggestedRuleKind") or ("nickname" if c.get("brandScope") else "synonym")
        decisions.append(
            {
                "batchSection": "agree_approve",
                "action": "approve",
                "candidateIds": [c["id"]],
                "targetConceptId": target_cid,
                "targetCanonicalName": target_name,
                "ruleKind": rule_kind,
                "attrCode": c["attrCode"],
                "brandScope": c["brandScope"],
                "surface": c["rawSurface"],
                "normalizedSurface": c["normalizedSurface"],
                "distinctItemCount": c["distinctItemCount"],
                "applicableCategories": vd.get("agreedApplicableCategories") or ctx["applicable_categories"],
                "allowedFields": vd.get("agreedAllowedFields") or ctx["allowed_fields"],
                "brandOnly": bool(vd.get("agreedBrandOnly", ctx["brand_only"])),
                "reason": f"双模型一致批准：{c['rawSurface']} -> {target_cid}（待主对话核对）",
                "idempotencyKey": f"dec_{btag}_approve_{idx:04d}_{c['id']}",
            }
        )

    if agree_reject:
        decisions.append(
            {
                "batchSection": "agree_reject",
                "action": "reject",
                "candidateIds": [c["id"] for c in agree_reject],
                "candidateCount": len(agree_reject),
                "reason": f"双模型一致驳回（共 {len(agree_reject)} 条）",
                "idempotencyKey": f"dec_{btag}_reject_agree_{len(agree_reject)}",
            }
        )

    if screened_out:
        decisions.append(
            {
                "batchSection": "screened_out",
                "action": "reject",
                "candidateIds": [c["id"] for c in screened_out],
                "candidateCount": len(screened_out),
                "reason": f"CPU 确定性预筛排除（共 {len(screened_out)} 条）",
                "idempotencyKey": f"dec_{btag}_reject_screened_{len(screened_out)}",
            }
        )

    return decisions


def export_review_tables(
    store: ProductIntelStore,
    *,
    profile_id: str,
    batch_id: str | None = None,
    out_json_path: str | Path | None = None,
    out_md_path: str | Path | None = None,
    out_decisions_json_path: str | Path | None = None,
    review_status: str = "pending",
    limit: int = 10000,
) -> dict[str, Any]:
    """Export structured JSON, sectioned Markdown review tables, and batch-decisions JSON.

    Sections (each sorted descending by `distinctItemCount`, tiebreak `id`):
    1. 一致批准 (`agreeApprove`)
    2. 一致驳回 (`agreeReject`)
    3. 分歧 (`disagreeCore` — approve vs reject, target mismatch, brand_scope mismatch)
    4. 跨品牌易混或同品牌多去向 (`crossBrandOrMultiTarget`)
    5. 预筛排除 (`screenedOut`)
    (Plus `other` for abstain/failed/missing_vote/pending.)
    """
    eff_limit = max(1, int(limit))
    cands: list[dict[str, Any]] = []
    offset = 0
    total = 0
    summary: dict[str, Any] = {}
    while len(cands) < eff_limit:
        page_sz = min(1000, eff_limit - len(cands))
        page = store.list_review_candidates(
            profile_id=profile_id,
            batch_id=batch_id,
            review_status=review_status,
            limit=page_sz,
            offset=offset,
        )
        if offset == 0:
            total = int(page["total"])
            summary = page["summary"]
        batch_rows = page["candidates"]
        if not batch_rows:
            break
        cands.extend(batch_rows)
        offset += len(batch_rows)
        if len(batch_rows) < page_sz or offset >= total:
            break

    def _sort_desc(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted(items, key=lambda c: (-int(c.get("distinctItemCount") or 0), str(c.get("id") or "")))

    agree_approve = _sort_desc([c for c in cands if c["voteStatus"] == "agree" and _is_agree_approve(c)])
    agree_reject = _sort_desc([c for c in cands if c["voteStatus"] == "agree" and not _is_agree_approve(c)])
    agree_list = _sort_desc([*agree_approve, *agree_reject])

    cross_brand_or_multi = _sort_desc([c for c in cands if c["voteStatus"] == "disagree" and _is_cross_brand_or_multi_target(c)])
    disagree_core = _sort_desc([c for c in cands if c["voteStatus"] == "disagree" and not _is_cross_brand_or_multi_target(c)])
    disagree_list = _sort_desc([*disagree_core, *cross_brand_or_multi])

    screened_out = _sort_desc([c for c in cands if c["voteStatus"] == "screened_out"])
    other_list = _sort_desc([c for c in cands if c["voteStatus"] not in ("agree", "disagree", "screened_out")])

    batch_decisions = _build_batch_decisions_payload(
        batch_id=batch_id,
        agree_approve=agree_approve,
        agree_reject=agree_reject,
        screened_out=screened_out,
    )

    decisions_out_str: str | None = None
    if out_decisions_json_path is not None:
        dp = Path(out_decisions_json_path).expanduser().resolve()
        dp.parent.mkdir(parents=True, exist_ok=True)
        dp.write_text(json.dumps(batch_decisions, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        decisions_out_str = str(dp)

    report: dict[str, Any] = {
        "profileId": profile_id,
        "batchId": batch_id,
        "exportedAt": utc_now_iso(),
        "total": total,
        "exportedCount": len(cands),
        "summary": summary,
        "agreeCount": len(agree_list),
        "agreeApproveCount": len(agree_approve),
        "agreeRejectCount": len(agree_reject),
        "disagreeCount": len(disagree_list),
        "disagreeCoreCount": len(disagree_core),
        "crossBrandOrMultiTargetCount": len(cross_brand_or_multi),
        "screenedOutCount": len(screened_out),
        "otherCount": len(other_list),
        "agreeApprove": agree_approve,
        "agreeReject": agree_reject,
        "disagreeCore": disagree_core,
        "crossBrandOrMultiTarget": cross_brand_or_multi,
        "screenedOut": screened_out,
        "agree": agree_list,
        "disagree": disagree_list,
        "other": other_list,
        "batchDecisionsCount": len(batch_decisions),
        "batchDecisions": batch_decisions,
        "outDecisionsJson": decisions_out_str,
    }

    if out_json_path is not None:
        jp = Path(out_json_path).expanduser().resolve()
        jp.parent.mkdir(parents=True, exist_ok=True)
        jp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if out_md_path is not None:
        def _sugg_str(c: Mapping[str, Any]) -> str:
            scid = c.get("suggestedTargetConceptId")
            sname = c.get("suggestedTargetName")
            if scid and sname:
                return _md_cell(f"{scid} ({sname})", max_len=64)
            if scid:
                return _md_cell(scid, max_len=64)
            return "-"

        def _render_section(
            title: str,
            items: list[dict[str, Any]],
            *,
            include_reason: bool = False,
            reason_col_name: str = "原因",
        ) -> list[str]:
            sec: list[str] = ["", f"## {title}（{len(items)}）", ""]
            if include_reason:
                sec.append(
                    f"| candidateId | 写法 | 品牌 | 属性 | 商品数 | 9B 票 | 4B 票 | 建议目标 | {reason_col_name} | 代表样本片段 |"
                )
                sec.append("|---|---|---|---|---:|---|---|---|---|---|")
            else:
                sec.append("| candidateId | 写法 | 品牌 | 属性 | 商品数 | 9B 票 | 4B 票 | 建议目标 | 代表样本片段 |")
                sec.append("|---|---|---|---|---:|---|---|---|---|")
            for c in items:
                vd = c.get("voteDetail") if isinstance(c.get("voteDetail"), Mapping) else {}
                reason_txt = _md_cell("; ".join(str(r) for r in (vd.get("reasons") or [])), max_len=80) or "-"
                v9_s = _md_cell(_format_vote_short(c.get("vote9b")), max_len=48)
                v4_s = _md_cell(_format_vote_short(c.get("vote4b")), max_len=48)
                snips = _format_sample_snippets(c.get("representativeSamples"), max_samples=2)
                base_cells = (
                    f"| {c['id']} | {_md_cell(c['rawSurface'], max_len=40)} | "
                    f"{_md_cell(c['brandScope'] or '-', max_len=32)} | {_md_cell(c['attrCode'], max_len=24)} | "
                    f"{c['distinctItemCount']} | {v9_s} | {v4_s} | {_sugg_str(c)} |"
                )
                if include_reason:
                    sec.append(f"{base_cells} {reason_txt} | {snips} |")
                else:
                    sec.append(f"{base_cells} {snips} |")
            return sec

        lines: list[str] = [
            f"# M2 待审候选表（batch={batch_id or 'all'}）",
            "",
            (
                f"- 总计：{len(cands)}（一致批准：{len(agree_approve)}，一致驳回：{len(agree_reject)}，"
                f"分歧：{len(disagree_core)}，跨品牌易混/同品牌多去向：{len(cross_brand_or_multi)}，"
                f"预筛排除：{len(screened_out)}，其他（弃权/失败/缺票/待投）：{len(other_list)}）"
            ),
        ]
        lines.extend(_render_section("1. 一致批准（供主对话核对批量批准并抽 10% 复查）", agree_approve))
        lines.extend(_render_section("2. 一致驳回", agree_reject))
        lines.extend(
            _render_section(
                "3. 分歧（批准对驳回 / 目标不同 / 品牌不同，交用户裁定）",
                disagree_core,
                include_reason=True,
                reason_col_name="分歧原因",
            )
        )
        lines.extend(
            _render_section(
                "4. 跨品牌易混或同品牌多去向（交用户裁定）",
                cross_brand_or_multi,
                include_reason=True,
                reason_col_name="冲突原因",
            )
        )
        lines.extend(
            _render_section(
                "5. 预筛排除（CPU 确定性规则，未送投票）",
                screened_out,
                include_reason=True,
                reason_col_name="预筛理由",
            )
        )
        if other_list:
            lines.extend(
                _render_section(
                    "6. 弃权 / 失败 / 缺票 / 待投",
                    other_list,
                    include_reason=True,
                    reason_col_name="状态说明",
                )
            )

        mp = Path(out_md_path).expanduser().resolve()
        mp.parent.mkdir(parents=True, exist_ok=True)
        mp.write_text("\n".join(lines) + "\n", encoding="utf-8")

    return report
