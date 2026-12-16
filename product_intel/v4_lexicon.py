"""V4 configurable public concept lexicon loader, R9.1 normalizer, and phrase resolver.

Zero domain vocabulary is hardcoded anywhere in this module. All concepts, synonyms,
hierarchy edges, brand scopes, normalization tables (punct_map, trad_to_simp_map,
tm_sentinel, test_vectors), R3.2 placeholders, R2.2 vision-allowed matrix, and
open-value validation regexes are loaded directly from the configured public lexicon
directory (e.g., `docs/attr-vocab/v3/`).
"""

from __future__ import annotations

from collections import OrderedDict, defaultdict
from functools import lru_cache
from threading import RLock
from types import MappingProxyType

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any, Iterable, Mapping
import unicodedata

from product_intel.v4_compiled_rules import CompiledLexiconPolicy, compile_lexicon_policy

_EMPTY_COMPILED_POLICY = compile_lexicon_policy({})
_LATIN_CJK_TAIL_RE = re.compile(r"^([a-z\u00c0-\u024f][a-z\u00c0-\u024f\s\-\.&]+?)([\u4e00-\u9fff]{3,})$")
_DIGIT_RE = re.compile(r"\d")
_TOKEN_SPLIT_TAIL_RE = re.compile(r"[\s,，;；/／、()（）\[\]【】+＋:：]+")
_PAREN_STRIP_RE = re.compile(r"[（(][^()（）]{0,40}[)）]")
_WS_SPLIT_RE = re.compile(r"\s+")


_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u200e\u200f\ufeff\u00ad\u2060]")
_ZERO_WIDTH_TABLE = str.maketrans("", "", "\u200b\u200c\u200d\u200e\u200f\ufeff\u00ad\u2060")
_EXPLICIT_TM_RE = re.compile(r"\s*™\s*")
_STANDALONE_TM_RE = re.compile(r"(?<![a-z0-9])\s*tm\s*(?![a-z0-9])")
_AROUND_PUNCT_RE = re.compile(r"\s*([,;:.()\[\]\"'\-·/+*])\s*")
_WHITESPACE_RE = re.compile(r"\s+")
_BETWEEN_ZH_EN_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[a-z0-9])|(?<=[a-z0-9])\s+(?=[\u4e00-\u9fff])")
_BETWEEN_ZH_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])")
_ZERO_ONLY_RE = re.compile(r"^[0]+(?:[.\-_/][0]+)*$")
_PERCENT_PREFIX_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%\s*([^,，;；/、\n\d%]+)")
_PERCENT_SUFFIX_RE = re.compile(r"([^,，;；/、\n\d%]+?)\s*(\d+(?:\.\d+)?)\s*%")
_LATIN_THEN_CJK_RE = re.compile(
    r"^([A-Za-z0-9\s\-\.'&®™\u00c0-\u024f]+?)\s*([\u4e00-\u9fff][\u4e00-\u9fff\s]*)$"
)
_HAS_LATIN_LETTER_RE = re.compile(r"[A-Za-z\u00c0-\u024f]")
_HAS_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_R63_CONNECTOR_GUARD_RE = re.compile(r"^(?:[&×+]|(?:x|de|by|par|of|pour)\s)", re.IGNORECASE)

ENV_LEXICON_DIR = "PRODUCT_INTEL_V4_LEXICON_DIR"


class V4LexiconError(ValueError):
    """Raised when loading or validating the configured public lexicon fails."""


@dataclass(frozen=True, slots=True)
class V4ConceptEntry:
    concept_id: str
    canonical_label: str
    attributes: tuple[str, ...]
    categories: tuple[str, ...]
    brand_scopes: tuple[str, ...]
    requires_brand_scope: bool
    export_global_key: bool
    parent_concept_id: str | None
    coarse_group: str | None
    attr_category_scope: tuple[tuple[str, tuple[str, ...]], ...]
    maps_to_color_concept_id: str | None
    rule_refs: tuple[str, ...]
    surfaces: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class V4OpenValueRule:
    attr_code: str
    eval_bucket: str
    categories: tuple[str, ...]
    evidence_policy: str
    validation_regex: re.Pattern[str]
    validation_regex_raw: str
    required_units: tuple[str, ...]
    canonical_unit: str | None
    rule_refs: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class V4LexiconHit:
    matched: bool
    concept_id: str | None
    canonical_label: str | None
    normalized_key: str
    reason: str
    is_open_value: bool = False
    raw_concept_id: str | None = None
    matched_surface: str | None = None


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _parse_codepoint_spec(spec: str) -> str:
    s = str(spec or "").strip()
    if s.upper().startswith("U+"):
        return chr(int(s[2:], 16))
    if len(s) == 1:
        return s
    raise V4LexiconError(f"Unsupported sentinel codepoint specification: {spec!r}")


def _pick_sentinel(text: str, preferred: str) -> str:
    if preferred and preferred not in text:
        return preferred
    code = ord(preferred) if preferred else 0xE000
    while chr(code) in text:
        code += 1
    return chr(code)


def _ascii_boundary_ok(haystack: str, start: int, end: int) -> bool:
    if start > 0 and haystack[start].isascii() and haystack[start].isalnum():
        prev = haystack[start - 1]
        if prev.isascii() and prev.isalnum():
            return False
    if end < len(haystack) and haystack[end - 1].isascii() and haystack[end - 1].isalnum():
        nxt = haystack[end]
        if nxt.isascii() and nxt.isalnum():
            return False
    return True


def _is_non_cjk_alnum(ch: str) -> bool:
    return ch.isalnum() and not ("\u4e00" <= ch <= "\u9fff")


def _script_boundary_ok(text: str, split: int) -> bool:
    """Forbid splitting inside any non-CJK alphanumeric word (including accented Latin)."""
    if split <= 0 or split >= len(text):
        return False
    return not (_is_non_cjk_alnum(text[split - 1]) and _is_non_cjk_alnum(text[split]))


def _sub_tracked(
    pattern: re.Pattern[str],
    repl: str,
    text: str,
    spans: list[tuple[int, int]],
    *,
    copy_group1: bool = False,
) -> tuple[str, list[tuple[int, int]]]:
    """Regex substitution preserving per-character `(orig_start, orig_end)` span provenance."""
    if not text:
        return text, spans
    out_chars: list[str] = []
    out_spans: list[tuple[int, int]] = []
    last = 0
    for m in pattern.finditer(text):
        st, en = m.start(), m.end()
        if st > last:
            out_chars.append(text[last:st])
            out_spans.extend(spans[last:st])
        if copy_group1:
            g1_st, g1_en = m.start(1), m.end(1)
            out_chars.append(text[g1_st:g1_en])
            out_spans.extend(spans[g1_st:g1_en])
        elif repl:
            if st < en:
                m_span = (spans[st][0], spans[en - 1][1])
            elif st > 0:
                m_span = spans[st - 1]
            elif spans:
                m_span = spans[0]
            else:
                m_span = (0, 0)
            out_chars.append(repl)
            out_spans.extend([m_span] * len(repl))
        last = en
    if last < len(text):
        out_chars.append(text[last:])
        out_spans.extend(spans[last:])
    return "".join(out_chars), out_spans


def _strip_tracked(text: str, spans: list[tuple[int, int]]) -> tuple[str, list[tuple[int, int]]]:
    left = 0
    right = len(text)
    while left < right and text[left].isspace():
        left += 1
    while right > left and text[right - 1].isspace():
        right -= 1
    return text[left:right], spans[left:right]


def resolve_lexicon_dir(
    configured_path: str | Path | None = None,
    *,
    base_dir: Path | None = None,
) -> Path | None:
    """Resolve configurable public lexicon directory path (env override > explicit/config path)."""
    env_override = str(os.environ.get(ENV_LEXICON_DIR) or "").strip()
    raw = env_override or (str(configured_path).strip() if configured_path is not None else "")
    if not raw:
        return None
    p = Path(raw).expanduser()
    if p.is_absolute():
        return p.resolve()

    search_roots: list[Path] = []
    if base_dir is not None:
        cur = base_dir.expanduser().resolve()
        search_roots.append(cur)
        search_roots.extend(cur.parents[:6])
    here = Path(__file__).resolve()
    search_roots.extend(here.parents[:4])
    search_roots.append(Path.cwd().resolve())

    seen: set[Path] = set()
    for root in search_roots:
        if root in seen:
            continue
        seen.add(root)
        cand = (root / p).resolve()
        if (cand / "concepts.json").is_file():
            return cand
        if cand.is_file() and cand.name == "concepts.json":
            return cand.parent
    return (search_roots[0] / p).resolve() if search_roots else p.resolve()


def _verify_manifest(bundle_dir, manifest):
    hashes = {}
    files = manifest.get("files") if isinstance(manifest, Mapping) else None
    if isinstance(files, Mapping):
        for fname, meta in files.items():
            path = bundle_dir / str(fname)
            expected = str(meta.get("sha256") or "").strip() if isinstance(meta, Mapping) else ""
            if not path.is_file():
                raise V4LexiconError(f"Manifest file missing on disk: {path}")
            actual = _file_sha256(path)
            hashes[str(fname)] = actual
            if expected and actual != expected:
                raise V4LexiconError(f"SHA-256 mismatch for {fname}: expected {expected}, got {actual}")
    return hashes


@lru_cache(maxsize=4)
def _brand_labels(directory, signature):
    manifest = directory / "manifest.json"
    if manifest.is_file():
        _verify_manifest(directory, json.loads(manifest.read_bytes()))
    source = json.loads((directory / "concepts.json").read_bytes())
    retired = {
        (item.get("concept_id") or item.get("conceptId")) if isinstance(item, dict) else item
        for item in source.get("retired_concepts") or []
    }
    labels = {
        item["concept_id"]: item["canonical_name"].strip()
        for item in source["concepts"]
        if "brand" in item.get("applicable_attrs", []) and item["concept_id"] not in retired
    }
    return source["version"], MappingProxyType(labels)


def review_brand_labels(configured_path, snapshot):
    """Read display names only on a cold queue. Decisions still require full compilation."""
    directory = resolve_lexicon_dir(snapshot.get("lexiconDir") or configured_path)
    if not directory:
        raise V4LexiconError("Missing review lexicon")
    manifest = directory / "manifest.json"
    signature = _file_sha256(manifest if manifest.is_file() else directory / "concepts.json")
    version, labels = _brand_labels(directory, signature)
    if (snapshot.get("lexiconManifestSha256", signature) != signature
            or snapshot.get("lexiconVersion", version) != version):
        raise V4LexiconError("Release lexicon mismatch")
    return labels


class V4PublicLexicon:
    """In-memory index over an official v3 public lexicon bundle (zero hardcoded domain terms)."""

    def __init__(self, bundle_dir: Path, *, verify_sha256: bool = True) -> None:
        self.bundle_dir = bundle_dir.expanduser().resolve()
        concepts_path = self.bundle_dir / "concepts.json"
        open_path = self.bundle_dir / "open_value_rules.json"
        norm_path = self.bundle_dir / "normalization_and_rules.json"
        manifest_path = self.bundle_dir / "manifest.json"

        for req in (concepts_path, open_path, norm_path):
            if not req.is_file():
                raise V4LexiconError(f"Required public lexicon file missing: {req}")

        concepts_doc = json.loads(concepts_path.read_text(encoding="utf-8"))
        open_doc = json.loads(open_path.read_text(encoding="utf-8"))
        norm_doc = json.loads(norm_path.read_text(encoding="utf-8"))
        manifest_doc = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else None

        self.version: str = str(concepts_doc.get("version") or "").strip()
        if not self.version:
            raise V4LexiconError("concepts.json missing 'version'")

        self.manifest_sha256: str = _file_sha256(manifest_path) if manifest_path.is_file() else _file_sha256(concepts_path)
        self.file_sha256s = _verify_manifest(self.bundle_dir, manifest_doc) if verify_sha256 else {}

        # 1. Normalization config (R9.1) + rule registry + R3.2 placeholders + R2.2 attr_matrix
        algo = norm_doc.get("normalization_algorithm")
        if not isinstance(algo, Mapping):
            raise V4LexiconError("normalization_and_rules.json missing 'normalization_algorithm'")
        self.norm_rule_id: str = str(algo.get("rule_id") or "R9.1").strip()
        self.punct_map: dict[str, str] = {str(k): str(v) for k, v in (algo.get("punct_map") or {}).items()}
        self._punct_table: dict[int, str] = str.maketrans(self.punct_map)
        self.trad_to_simp_map: dict[str, str] = {
            str(k): str(v) for k, v in (algo.get("trad_to_simp_map") or {}).items()
        }
        self._trad_to_simp_table: dict[int, str] = str.maketrans(self.trad_to_simp_map)
        # Precompose single translation table for normalize(): strip '®', punct_map, then trad_to_simp_map
        merged_norm: dict[str, str] = {"®": ""}
        for k, v in self.punct_map.items():
            if k == "®":
                continue
            merged_norm[k] = v.translate(self._trad_to_simp_table) if self._trad_to_simp_table else v
        for k, v in self.trad_to_simp_map.items():
            if k not in merged_norm:
                merged_norm[k] = v
        self._norm_trans_table: dict[int, str] = str.maketrans(merged_norm)
        self._ascii_norm_stays_ascii: bool = all(
            (v.isascii() if isinstance(v, str) else True)
            for k, v in self._norm_trans_table.items()
            if k < 128
        )
        self.tm_sentinel: str = _parse_codepoint_spec(str(algo.get("tm_sentinel") or "U+E000"))
        self._tm_sentinel_re: re.Pattern[str] = re.compile(rf"\s*{re.escape(self.tm_sentinel)}\s*")
        self._norm_cache = lru_cache(32768)(self._normalize_text)
        self._brand_surfaces_norm_cache: dict[str, tuple[str, ...]] = {}

        # Verify R9.1 test vectors from normalization_and_rules.json
        for idx, tv in enumerate(algo.get("test_vectors") or []):
            na = self.normalize(str(tv.get("a", "")))
            nb = self.normalize(str(tv.get("b", "")))
            if (na == nb) != bool(tv.get("expected_equal")):
                raise V4LexiconError(
                    f"Lexicon normalization test_vectors[{idx}] failed: {na!r} vs {nb!r}"
                )

        self.rule_registry: dict[str, dict[str, Any]] = {}
        self.r65_rule: dict[str, Any] | None = None
        self.r65_rule_sha256: str | None = None
        self.has_r65: bool = False
        r65_global_logos: set[str] = set()
        r65_brand_logos_mut: dict[str, set[str]] = defaultdict(set)
        r65_patterns: set[str] = set()
        r65_desc_raw: list[str] = []
        raw_placeholders: list[str] = []
        self.category_attributes: dict[str, tuple[str, ...]] = {}
        self.vision_allowed_attributes: dict[str, frozenset[str]] = {}
        for r in norm_doc.get("rules") or []:
            if not isinstance(r, Mapping) or not r.get("rule_id"):
                continue
            rid = str(r["rule_id"]).strip()
            self.rule_registry[rid] = dict(r)
            params = r.get("params") if isinstance(r.get("params"), Mapping) else {}
            if rid == "R3.2" and isinstance(params.get("placeholders"), list):
                raw_placeholders = [str(x) for x in params["placeholders"]]
            if rid == "R2.2" and isinstance(params.get("attr_matrix"), Mapping):
                for cat_lbl, info in params["attr_matrix"].items():
                    if not isinstance(info, Mapping):
                        continue
                    all_a = tuple(str(a) for a in (info.get("all") or []) if str(a))
                    img_a = frozenset(str(a) for a in (info.get("image_allowed") or []) if str(a))
                    self.category_attributes[str(cat_lbl)] = all_a
                    self.vision_allowed_attributes[str(cat_lbl)] = img_a
            if rid == "R6.5":
                r65_obj = dict(r)
                self.r65_rule = r65_obj
                self.r65_rule_sha256 = hashlib.sha256(
                    json.dumps(r65_obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
                ).hexdigest()
                self.has_r65 = True
                for lm in params.get("logo_marks") or []:
                    if not isinstance(lm, Mapping):
                        continue
                    surf = str(lm.get("surface") or "").strip()
                    nk_lm = self.normalize(surf, attr_code="series")
                    if not nk_lm:
                        continue
                    bs = lm.get("brand_scope")
                    if bs is None or bs == "" or bs == []:
                        r65_global_logos.add(nk_lm)
                    elif isinstance(bs, str):
                        bs_s = bs.strip()
                        if bs_s:
                            r65_brand_logos_mut[bs_s].add(nk_lm)
                        else:
                            r65_global_logos.add(nk_lm)
                    elif isinstance(bs, list):
                        non_empty_bs = [str(b).strip() for b in bs if str(b or "").strip()]
                        if not non_empty_bs:
                            r65_global_logos.add(nk_lm)
                        else:
                            for b_id in non_empty_bs:
                                r65_brand_logos_mut[b_id].add(nk_lm)
                for pw in params.get("pattern_words") or []:
                    nk_pw = self.normalize(str(pw or "").strip(), attr_code="series")
                    if nk_pw:
                        r65_patterns.add(nk_pw)
                for dw in params.get("descriptor_words") or []:
                    dw_s = str(dw or "").strip()
                    if dw_s:
                        r65_desc_raw.append(dw_s)

        self.r65_global_logo_marks: frozenset[str] = frozenset(r65_global_logos)
        self.r65_brand_logo_marks: dict[str, frozenset[str]] = {
            k: frozenset(v) for k, v in r65_brand_logos_mut.items()
        }
        self.r65_pattern_words: frozenset[str] = frozenset(r65_patterns)
        self.r65_descriptor_words: tuple[str, ...] = tuple(
            sorted(dict.fromkeys(r65_desc_raw), key=lambda x: (-len(x), x))
        )
        desc_norms = sorted(
            {nk for nk in (self.normalize(w, attr_code="series") for w in self.r65_descriptor_words) if nk},
            key=lambda x: (-len(x), x),
        )
        self.r65_descriptor_words_norm: tuple[str, ...] = tuple(desc_norms)
        self._r65_default_suffixes_cache: tuple[tuple[str, str], ...] | None = None

        self.placeholders: frozenset[str] = frozenset(
            nk for nk in (self.normalize(p) for p in raw_placeholders) if nk
        )

        # 2. Open-value rules (open_value_rules.json)
        self.open_value_rules: dict[str, V4OpenValueRule] = {}
        for acode, info in (open_doc.get("open_attributes") or {}).items():
            if not isinstance(info, Mapping):
                continue
            rx_raw = str(info.get("validation_regex") or "").strip()
            if not rx_raw:
                raise V4LexiconError(f"Open attribute '{acode}' missing validation_regex")
            self.open_value_rules[str(acode).strip()] = V4OpenValueRule(
                attr_code=str(acode).strip(),
                eval_bucket=str(info.get("eval_bucket") or "A4").strip(),
                categories=tuple(str(c).strip() for c in (info.get("categories") or []) if str(c).strip()),
                evidence_policy=str(info.get("evidence_policy") or "text_or_structured_only").strip(),
                validation_regex=re.compile(rx_raw),
                validation_regex_raw=rx_raw,
                required_units=tuple(str(u).strip() for u in (info.get("required_units") or []) if str(u).strip()),
                canonical_unit=str(info["canonical_unit"]).strip() if info.get("canonical_unit") else None,
                rule_refs=tuple(str(r).strip() for r in (info.get("rule_refs") or []) if str(r).strip()),
            )

        # 3. Concepts & scoped lookup indexes (3.0.9+: retired_concepts are treated as non-existent)
        retired_names = defaultdict(list)
        retired_ids_set: set[str] = set()
        for rc in concepts_doc.get("retired_concepts") or []:
            if isinstance(rc, Mapping):
                code = rc.get("attr")
                names = [rc.get("original_canonical_name"), *(rc.get("original_surfaces") or []),
                         *(rc.get("original_synonyms") or [])]
                for norm in {self.normalize(n, attr_code=code) for n in names if n}:
                    retired_names[code, norm].append(MappingProxyType(dict(rc)))
                rcid = str(rc.get("concept_id") or rc.get("conceptId") or "").strip()
            else:
                rcid = str(rc or "").strip()
            if rcid:
                retired_ids_set.add(rcid)
        self.retired_surface_index = MappingProxyType({k: tuple(v) for k, v in retired_names.items()})
        self.retired_concept_ids: frozenset[str] = frozenset(retired_ids_set)

        self.concepts: dict[str, V4ConceptEntry] = {}
        self._children_by_parent: dict[str, list[str]] = defaultdict(list)
        self._exact_index: dict[tuple[str, str, str | None, str], str] = {}
        self._unique_brand_global: dict[tuple[str, str, str], tuple[str, tuple[str, ...]]] = {}
        self._colliding_brand_keys: set[tuple[str, str, str]] = set()
        self._attr_any_scope_keys: dict[str, set[str]] = defaultdict(set)
        self._attr_norm_keys: dict[str, set[str]] = defaultdict(set)
        self._attr_raw_surfaces: dict[str, set[str]] = defaultdict(set)
        self._concepts_by_attr_cat: dict[tuple[str, str], list[str]] = defaultdict(list)
        self._brand_series_surfaces: dict[tuple[str, str], list[tuple[str, str, str]]] = defaultdict(list)
        self._surface_scan_cache: dict[tuple[str, str], tuple[tuple[str, str, str], ...]] = {}
        self._surface_scan_fc_cache: dict[tuple[str, str, bool], tuple[tuple[tuple[str, str, str], ...], dict[str, tuple[tuple[int, str, str, str, int], ...]], frozenset[tuple[str, str]]]] = {}
        self._unique_child_tail_cache: dict[tuple[str, str], tuple[tuple[str, str, str], ...]] = {}
        self._unique_child_tail_lookup_cache: dict[tuple[str, str], dict[str, tuple[tuple[str, str, str, str, str], ...]]] = {}
        self._ancestor_norm_keys_cache: dict[tuple[str, str], frozenset[str]] = {}
        self._descendants_cache: dict[str, tuple[str, ...]] = {}
        self._ancestors_cache: dict[str, tuple[str, ...]] = {}
        self._brand_surfaces_cache: dict[str, tuple[str, ...]] = {}
        self._brand_series_cache: dict[tuple[str, str], tuple[tuple[str, str, str], ...]] = {}
        self._brand_series_fc_cache: dict[tuple[str, str], dict[str, tuple[tuple[int, str, str, str], ...]]] = {}
        self._brand_series_fw_cache: dict[tuple[str, str], dict[str, tuple[tuple[int, str, str, str], ...]]] = {}
        self._brand_series_nks_cache: dict[tuple[str, str], frozenset[str]] = {}
        self._attr_norm_keys_cache: dict[tuple[str, ...], frozenset[str]] = {}
        self._attr_raw_surfaces_cache: dict[tuple[str, ...], tuple[str, ...]] = {}
        self._cat_allowed_cids_cache: dict[tuple[str, str], frozenset[str]] = {}
        self._brand_keys_by_fc: dict[str, tuple[str, ...]] = {}

        brand_scoped_map: dict[tuple[str, str, str], dict[str, tuple[str, ...]]] = {}
        brand_scoped_by_attr_nk: dict[tuple[str, str], set[str]] = defaultdict(set)
        active_series_brand_keys_mut: dict[str, set[str]] = defaultdict(set)
        active_series_unscoped_keys_mut: set[str] = set()
        active_series_global_keys_mut: set[str] = set()

        for item in concepts_doc.get("concepts") or []:
            if not isinstance(item, Mapping):
                continue
            cid = str(item.get("concept_id") or "").strip()
            label = str(item.get("canonical_name") or "").strip()
            if not cid or not label or cid in self.retired_concept_ids:
                continue
            attrs = tuple(str(a).strip() for a in (item.get("applicable_attrs") or []) if str(a).strip())
            cats = tuple(str(c).strip() for c in (item.get("applicable_categories") or []) if str(c).strip()) or ("*",)
            raw_acs = item.get("attr_category_scope") if isinstance(item.get("attr_category_scope"), Mapping) else {}
            acs_tuple = tuple(
                (str(a), tuple(str(c).strip() for c in (cs or []) if str(c).strip()))
                for a, cs in raw_acs.items()
            )
            acs_map = dict(acs_tuple)
            raw_bs = item.get("brand_scope")
            if isinstance(raw_bs, list):
                brand_scopes = tuple(str(b).strip() for b in raw_bs if str(b).strip())
            elif isinstance(raw_bs, str) and raw_bs.strip():
                brand_scopes = (raw_bs.strip(),)
            else:
                brand_scopes = ()
            req_brand = bool(item.get("requires_brand_scope", False))
            exp_global = bool(item.get("export_global_key", True))
            parent = str(item["parent_concept_id"]).strip() if item.get("parent_concept_id") else None
            coarse = str(item["coarse_category"]).strip() if item.get("coarse_category") else None
            maps_to_color = (
                str(item["maps_to_color_concept_id"]).strip()
                if item.get("maps_to_color_concept_id")
                else None
            )
            rule_refs = tuple(str(r).strip() for r in (item.get("rule_refs") or []) if str(r).strip())
            syn_entries = item.get("synonym_entries") or []
            surfaces: list[str] = []
            for se in syn_entries:
                if not isinstance(se, Mapping):
                    continue
                surf = str(se.get("surface") or "").strip()
                if surf:
                    surfaces.append(surf)
            if label not in surfaces:
                surfaces.insert(0, label)

            entry = V4ConceptEntry(
                concept_id=cid,
                canonical_label=label,
                attributes=attrs,
                categories=cats,
                brand_scopes=brand_scopes,
                requires_brand_scope=req_brand,
                export_global_key=exp_global,
                parent_concept_id=parent,
                coarse_group=coarse,
                attr_category_scope=acs_tuple,
                maps_to_color_concept_id=maps_to_color,
                rule_refs=rule_refs,
                surfaces=tuple(surfaces),
            )
            self.concepts[cid] = entry
            if parent:
                self._children_by_parent[parent].append(cid)

            for attr in attrs:
                c_list = acs_map.get(attr, cats) or ("*",)
                cats_to_index = ("*",) + c_list if attr == "category" else c_list
                for cat in cats_to_index:
                    self._concepts_by_attr_cat[(attr, cat)].append(cid)

                for se in syn_entries:
                    if not isinstance(se, Mapping):
                        continue
                    surf = str(se.get("surface") or "").strip()
                    if not surf:
                        continue
                    nk = str(se.get("normalized_key") or "").strip() or self.normalize(surf)
                    if not nk:
                        continue
                    self._attr_any_scope_keys[attr].add(nk)
                    self._attr_norm_keys[attr].add(nk)
                    self._attr_raw_surfaces[attr].add(surf)

                    if brand_scopes:
                        brand_scoped_by_attr_nk[(attr, nk)].add(cid)
                        for b_cid in brand_scopes:
                            for cat in cats_to_index:
                                self._exact_index.setdefault((attr, cat, b_cid, nk), cid)
                                self._brand_series_surfaces[(b_cid, cat)].append((nk, surf, cid))
                            if attr == "series":
                                active_series_brand_keys_mut[b_cid].add(nk)
                        for cat in cats_to_index:
                            brand_scoped_map.setdefault((attr, cat, nk), {})[cid] = brand_scopes
                    else:
                        for cat in cats_to_index:
                            self._exact_index.setdefault((attr, cat, None, nk), cid)
                        if attr == "series":
                            active_series_unscoped_keys_mut.add(nk)
                            active_series_global_keys_mut.add(nk)

                if attr == "series":
                    lbl_nk = self.normalize(label, attr_code="series")
                    if lbl_nk:
                        if brand_scopes:
                            for b_cid in brand_scopes:
                                active_series_brand_keys_mut[b_cid].add(lbl_nk)
                        else:
                            active_series_unscoped_keys_mut.add(lbl_nk)
                            active_series_global_keys_mut.add(lbl_nk)

        # Build global unique-series export index & colliding keys
        for (attr, cat, nk), cid_map in brand_scoped_map.items():
            if (attr, cat, None, nk) in self._exact_index:
                continue
            all_cids = brand_scoped_by_attr_nk[(attr, nk)]
            if len(all_cids) == 1:
                only_cid = next(iter(all_cids))
                only_entry = self.concepts[only_cid]
                if only_entry.export_global_key and not only_entry.requires_brand_scope:
                    self._unique_brand_global[(attr, cat, nk)] = (only_cid, cid_map[only_cid])
                    if attr == "series":
                        active_series_global_keys_mut.add(nk)
                else:
                    self._colliding_brand_keys.add((attr, cat, nk))
            else:
                self._colliding_brand_keys.add((attr, cat, nk))

        self._active_series_brand_keys: dict[str, frozenset[str]] = {
            k: frozenset(v) for k, v in active_series_brand_keys_mut.items()
        }
        self._active_series_unscoped_keys: frozenset[str] = frozenset(active_series_unscoped_keys_mut)
        self._active_series_global_keys: frozenset[str] = frozenset(active_series_global_keys_mut)

        # Deduplicate & sort brand series scan tables longest-first
        for bkey, rows in list(self._brand_series_surfaces.items()):
            seen_pair: set[tuple[str, str]] = set()
            uniq: list[tuple[str, str, str]] = []
            for nk, surf, cid in rows:
                if (nk, cid) in seen_pair:
                    continue
                seen_pair.add((nk, cid))
                uniq.append((nk, surf, cid))
            uniq.sort(key=lambda x: (len(x[0]), len(x[1])), reverse=True)
            self._brand_series_surfaces[bkey] = uniq

        # Pre-index brand norm keys by first char for fast unique child tail derivation
        bk_by_fc: dict[str, list[str]] = defaultdict(list)
        for bk in sorted(
            (k for k in self._attr_norm_keys.get("brand", ()) if len(k) >= 2 and not _DIGIT_RE.search(k)),
            key=lambda s: (-len(s), s),
        ):
            bk_by_fc[bk[0]].append(bk)
        self._brand_keys_by_fc = {ch: tuple(vals) for ch, vals in bk_by_fc.items()}

    # ------------------------------------------------------------------
    # Normalization (R9.1) & Placeholders (R3.2)
    # ------------------------------------------------------------------

    def normalize(
        self,
        text: Any,
        *,
        attr_code: str | None = None,
        preserve_standalone_tm_spaces: bool | None = None,
    ) -> str:
        """Exact R9.1 format normalization using tables loaded from normalization_and_rules.json."""
        if text is None:
            return ""
        s_in = text if type(text) is str else str(text)
        if not s_in:
            return ""
        keep_tm_spaces = (
            (attr_code == "model_code")
            if preserve_standalone_tm_spaces is None
            else bool(preserve_standalone_tm_spaces)
        )
        return (self._norm_cache if len(s_in) <= 64 else self._normalize_text)(s_in, keep_tm_spaces)

    def _normalize_text(self, s_in: str, keep_tm_spaces: bool) -> str:
        if s_in.isascii() and self._ascii_norm_stays_ascii:
            s = s_in.strip()
            if not s:
                res = ""
            else:
                s = s.lower().translate(self._norm_trans_table)
                if not keep_tm_spaces and "tm" in s:
                    sentinel = self.tm_sentinel if self.tm_sentinel not in s else _pick_sentinel(s, self.tm_sentinel)
                    s = _STANDALONE_TM_RE.sub(f" {sentinel} ", s)
                    if sentinel == self.tm_sentinel:
                        s = self._tm_sentinel_re.sub("tm", s)
                    else:
                        s = re.sub(rf"\s*{re.escape(sentinel)}\s*", "tm", s)
                if not s.isalnum():
                    s = _AROUND_PUNCT_RE.sub(r"\1", s)
                    s = " ".join(s.split())
                res = s
        else:
            s = s_in.translate(_ZERO_WIDTH_TABLE).strip()
            if not s:
                res = ""
            else:
                used_sentinel = False
                sentinel = self.tm_sentinel
                if "™" in s:
                    sentinel = self.tm_sentinel if self.tm_sentinel not in s else _pick_sentinel(s, self.tm_sentinel)
                    s = _EXPLICIT_TM_RE.sub(f" {sentinel} ", s)
                    used_sentinel = True

                s = unicodedata.normalize("NFKC", s).lower().translate(self._norm_trans_table)

                if not keep_tm_spaces and "tm" in s:
                    if not used_sentinel:
                        sentinel = self.tm_sentinel if self.tm_sentinel not in s else _pick_sentinel(s, self.tm_sentinel)
                        used_sentinel = True
                    s = _STANDALONE_TM_RE.sub(f" {sentinel} ", s)

                if used_sentinel:
                    if sentinel == self.tm_sentinel:
                        s = self._tm_sentinel_re.sub("tm", s)
                    else:
                        s = re.sub(rf"\s*{re.escape(sentinel)}\s*", "tm", s)

                if not s.isalnum():
                    s = _AROUND_PUNCT_RE.sub(r"\1", s)
                    s = " ".join(s.split())
                    if not s.isascii():
                        s = _BETWEEN_ZH_EN_RE.sub("", s)
                        s = _BETWEEN_ZH_RE.sub("", s)
                res = s

        return res

    def normalize_with_spans(
        self,
        text: Any,
        *,
        attr_code: str | None = None,
        preserve_standalone_tm_spaces: bool | None = None,
    ) -> tuple[str, list[tuple[int, int]]]:
        """Exact R9.1 format normalization returning `(normalized_text, orig_char_spans)`."""
        if text is None:
            return "", []
        raw = str(text)
        if not raw:
            return "", []
        spans: list[tuple[int, int]] = [(i, i + 1) for i in range(len(raw))]
        is_ascii_raw = raw.isascii()
        if is_ascii_raw:
            s = raw
        else:
            s, spans = _sub_tracked(_ZERO_WIDTH_RE, "", raw, spans)
        s, spans = _strip_tracked(s, spans)
        if not s:
            return "", []

        used_sentinel = False
        sentinel = self.tm_sentinel
        if not is_ascii_raw and "™" in s:
            sentinel = self.tm_sentinel if self.tm_sentinel not in s else _pick_sentinel(s, self.tm_sentinel)
            s, spans = _sub_tracked(_EXPLICIT_TM_RE, f" {sentinel} ", s, spans)
            used_sentinel = True

        # Group combining marks with base character so NFKC matches whole-string NFKC exactly
        if is_ascii_raw and self._ascii_norm_stays_ascii:
            low_s = s.lower()
            nfkc_chars: list[str] = []
            nfkc_spans: list[tuple[int, int]] = []
            trans = self._norm_trans_table
            for idx, ch in enumerate(low_s):
                conv = ch.translate(trans)
                if conv:
                    nfkc_chars.append(conv)
                    if len(conv) == 1:
                        nfkc_spans.append(spans[idx])
                    else:
                        nfkc_spans.extend([spans[idx]] * len(conv))
            s = "".join(nfkc_chars)
            spans = nfkc_spans
        else:
            nfkc_chars = []
            nfkc_spans = []
            idx = 0
            n_len = len(s)
            trans = self._norm_trans_table
            while idx < n_len:
                end_i = idx + 1
                while end_i < n_len and unicodedata.combining(s[end_i]) != 0:
                    end_i += 1
                cluster = s[idx:end_i]
                c_span = (spans[idx][0], spans[end_i - 1][1])
                conv = (
                    cluster.lower().translate(trans)
                    if cluster.isascii()
                    else unicodedata.normalize("NFKC", cluster).lower().translate(trans)
                )
                if conv:
                    nfkc_chars.append(conv)
                    if len(conv) == 1:
                        nfkc_spans.append(c_span)
                    else:
                        nfkc_spans.extend([c_span] * len(conv))
                idx = end_i
            s = "".join(nfkc_chars)
            spans = nfkc_spans

        keep_tm_spaces = (
            (attr_code == "model_code")
            if preserve_standalone_tm_spaces is None
            else bool(preserve_standalone_tm_spaces)
        )
        if not keep_tm_spaces and "tm" in s:
            if not used_sentinel:
                sentinel = self.tm_sentinel if self.tm_sentinel not in s else _pick_sentinel(s, self.tm_sentinel)
                used_sentinel = True
            s, spans = _sub_tracked(_STANDALONE_TM_RE, f" {sentinel} ", s, spans)

        if used_sentinel:
            s_re = self._tm_sentinel_re if sentinel == self.tm_sentinel else re.compile(rf"\s*{re.escape(sentinel)}\s*")
            s, spans = _sub_tracked(s_re, "tm", s, spans)
        if not s.isalnum():
            s, spans = _sub_tracked(_AROUND_PUNCT_RE, "", s, spans, copy_group1=True)
            s, spans = _sub_tracked(_WHITESPACE_RE, " ", s, spans)
            s, spans = _strip_tracked(s, spans)
            if not s.isascii():
                s, spans = _sub_tracked(_BETWEEN_ZH_EN_RE, "", s, spans)
                s, spans = _sub_tracked(_BETWEEN_ZH_RE, "", s, spans)
        return s, spans

    def fold_trad_to_simp(self, text: Any) -> str:
        """Apply only R9.1 trad_to_simp_map folding without altering case or punctuation."""
        s = str(text or "")
        if not s or not self._trad_to_simp_table:
            return s
        return s.translate(self._trad_to_simp_table)

    def is_placeholder(self, text: Any) -> bool:
        nk = self.normalize(text)
        return (not nk) or (nk in self.placeholders)

    # ------------------------------------------------------------------
    # R6.5: Brand Logo Marks & Generic Pattern Words Non-Series Filter
    # ------------------------------------------------------------------

    def _get_r65_default_suffixes(self) -> tuple[tuple[str, str], ...]:
        """Lazy generic R6.2 category/style/collection suffix table derived purely from this lexicon."""
        if self._r65_default_suffixes_cache is not None:
            return self._r65_default_suffixes_cache
        style_attrs = [
            "category",
            "bag_style",
            "jewelry_style",
            "apparel_style",
            "shoe_style",
            "accessory_style",
        ]
        raw_sfxs: list[str] = ["系列", "Collection", "Series"]
        raw_sfxs.extend(self.attr_raw_surfaces(style_attrs))
        uniq = sorted({s.strip() for s in raw_sfxs if s and s.strip()}, key=lambda x: (-len(x), x))
        pairs = tuple((s, s.casefold()) for s in uniq)
        by_last: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for sf, sf_low in pairs:
            if sf_low:
                by_last[sf_low[-1]].append((sf, sf_low))
        self._r65_default_suffixes_by_last = {ch: tuple(items) for ch, items in by_last.items()}
        self._r65_default_suffixes_cache = pairs
        return self._r65_default_suffixes_cache

    def _r65_match_exact_token(self, norm_text: str, brand_ids: tuple[str, ...]) -> str | None:
        if not norm_text:
            return "r65_empty"
        if norm_text in self.r65_global_logo_marks:
            return "r65_logo_mark"
        for bid in brand_ids:
            b_marks = self.r65_brand_logo_marks.get(bid)
            if b_marks and norm_text in b_marks:
                return "r65_logo_mark"
        if norm_text in self.r65_pattern_words:
            return "r65_pattern_word"
        return None

    @staticmethod
    def _strip_single_descriptor_norm(norm_text: str, dw: str) -> str:
        """Remove occurrences of normalized descriptor `dw` honoring ASCII word boundaries."""
        if not norm_text or not dw or dw not in norm_text:
            return norm_text
        need_start_b = dw[0].isascii() and dw[0].isalnum()
        need_end_b = dw[-1].isascii() and dw[-1].isalnum()
        dw_len = len(dw)
        n_len = len(norm_text)
        out_parts: list[str] = []
        pos = 0
        changed = False
        while pos < n_len:
            idx = norm_text.find(dw, pos)
            if idx < 0:
                out_parts.append(norm_text[pos:])
                break
            end = idx + dw_len
            ok_left = True
            if need_start_b and idx > 0 and norm_text[idx - 1].isascii() and norm_text[idx - 1].isalnum():
                ok_left = False
            ok_right = True
            if need_end_b and end < n_len and norm_text[end].isascii() and norm_text[end].isalnum():
                ok_right = False
            if ok_left and ok_right:
                out_parts.append(norm_text[pos:idx])
                out_parts.append(" ")
                pos = end
                changed = True
            else:
                out_parts.append(norm_text[pos : idx + 1])
                pos = idx + 1
        return "".join(out_parts) if changed else norm_text

    def is_r65_non_series(
        self,
        candidate: Any,
        *,
        brand_concept_id: str | None = None,
        brand_concept_ids: Iterable[str] | None = None,
        parse_cfg: Mapping[str, Any] | None = None,
        compiled_parse: Any = None,
        extra_parent_values: Iterable[str] | None = None,
        unknown_sentinels: frozenset[str] | None = None,
        fold_fn: Any = None,
    ) -> tuple[bool, str]:
        """Pure-CPU R6.5 non-series check using ONLY lexicon R6.5 params (zero hardcoded domain terms).

        1. Returns `(False, "")` immediately when this lexicon has no R6.5 rule (e.g. 3.0.7 / 3.0.8).
        2. Protects any candidate whose whole-word surface matches an active (non-retired) series concept
           (including synonym surfaces) in this lexicon.
        3. Cleans candidate per R6.2 (deprecation markers, slash category prefix, generic/category suffixes)
           and R6.3 (own-brand leading prefix with ALL R6.3 protections: no intra-word split, no stripping
           to empty, own brand itself, single char, pure digits, preposition/collab connector, or non-R6.5
           protected generic remainder).
        4. Strips R6.5 `descriptor_words` iteratively (whole-word/boundary aware) while preserving R6.3
           protections.
        5. Rejects ONLY when remaining text becomes empty after descriptor stripping, or exact whole-word
           matches global/brand `logo_marks` or `pattern_words` — formal series like `<logo_mark> <distinguisher>`
           and repeated-brand series pass cleanly.
        """
        if not self.has_r65:
            return False, ""
        if candidate is None:
            return False, ""
        raw = unicodedata.normalize("NFKC", str(candidate)).strip()
        if not raw:
            return False, ""

        s = fold_fn(raw) if fold_fn is not None else self.fold_trad_to_simp(raw)
        s = s.strip(" \"'“”‘’「」『』")
        if not s:
            return False, ""

        # Collect brand IDs and own-brand surfaces from lexicon (zero hardcoded brand words)
        b_ids_list: list[str] = []
        if brand_concept_id and str(brand_concept_id).strip():
            b_ids_list.append(str(brand_concept_id).strip())
        if brand_concept_ids:
            for b in brand_concept_ids:
                bs = str(b or "").strip()
                if bs and bs not in b_ids_list:
                    b_ids_list.append(bs)
        brand_ids = tuple(b_ids_list)

        def _is_active_series_exact_match(text_in: str) -> bool:
            if not text_in:
                return False
            nk = self.normalize(text_in, attr_code="series")
            if not nk:
                return False
            if brand_ids:
                if nk in self._active_series_unscoped_keys:
                    return True
                for bid in brand_ids:
                    bset = self._active_series_brand_keys.get(bid)
                    if bset and nk in bset:
                        return True
                return False
            return nk in self._active_series_global_keys

        # Whole-word active (non-retired) series concept protection (before any stripping!)
        if _is_active_series_exact_match(raw) or (s != raw and _is_active_series_exact_match(s)):
            return False, ""

        brand_surfs_raw: list[str] = []
        for bid in brand_ids:
            brand_surfs_raw.extend(self.brand_surfaces_for(bid))
        if extra_parent_values:
            for pv in extra_parent_values:
                pvs = str(pv or "").strip()
                if pvs:
                    brand_surfs_raw.append(pvs)
        brand_surfs_folded = sorted(
            {
                (fold_fn(unicodedata.normalize("NFKC", p).strip()) if fold_fn is not None else self.fold_trad_to_simp(unicodedata.normalize("NFKC", p).strip()))
                for p in brand_surfs_raw
                if p and str(p).strip()
            },
            key=lambda x: (-len(x), x),
        )
        brand_surfs_norm = sorted(
            {nk for nk in (self.normalize(p, attr_code="series") for p in brand_surfs_folded) if len(nk) >= 2},
            key=lambda x: (-len(x), x),
        )
        brand_norm_set = frozenset(brand_surfs_norm)

        # R6.3 protected generic remainders (excluding tokens that are themselves R6.5 logo/pattern words)
        raw_prot_rem: set[str] = set()
        if compiled_parse is not None and getattr(compiled_parse, "parent_strip_protected_remainders", None):
            for x in compiled_parse.parent_strip_protected_remainders:
                nx = self.normalize(str(x), attr_code="series")
                if nx:
                    raw_prot_rem.add(nx)
        elif parse_cfg and parse_cfg.get("parentStripProtectedRemainders"):
            for x in parse_cfg.get("parentStripProtectedRemainders") or []:
                nx = self.normalize(str(x), attr_code="series")
                if nx:
                    raw_prot_rem.add(nx)
        protected_rem_non_r65 = frozenset(
            x for x in raw_prot_rem if self._r65_match_exact_token(x, brand_ids) is None
        )

        # Step 1 (R6.2): Strip deprecation markers, slash category prefix, and generic/category suffixes
        if compiled_parse is not None and getattr(compiled_parse, "strip_trailing_markers", None):
            marker_pairs = compiled_parse.strip_trailing_markers
        elif parse_cfg and parse_cfg.get("stripTrailingMarkers"):
            mks = [str(x).strip() for x in (parse_cfg.get("stripTrailingMarkers") or []) if str(x).strip()]
            marker_pairs = tuple((mk, mk.casefold()) for mk in sorted(mks, key=len, reverse=True))
        else:
            marker_pairs = (("-废弃", "-废弃"), ("-重复", "-重复"))

        if marker_pairs:
            changed = True
            while changed and s:
                changed = False
                s_low = s.casefold()
                for mk, mk_low in marker_pairs:
                    if s_low.endswith(mk_low):
                        s = s[: -len(mk)].strip(" -_·/()（）\"'“”‘’「」『』")
                        changed = True
                        break
        if not s:
            return False, ""
        if _is_active_series_exact_match(s):
            return False, ""

        # R6.2 slash category prefix ("Category/Core" -> "Core", preserving numeric ratios like "24/24"
        # and active series containing "/")
        if "/" in s or "／" in s:
            segs = [seg.strip() for seg in re.split(r"\s*[/／]\s*", s) if seg.strip()]
            if len(segs) >= 2 and not all(seg.isdigit() for seg in segs):
                rej_set: set[str] = set()
                if compiled_parse is not None and getattr(compiled_parse, "reject_exact_values", None):
                    rej_set.update(compiled_parse.reject_exact_values)
                elif parse_cfg and parse_cfg.get("rejectExactValues"):
                    rej_set.update(self.normalize(str(x)) for x in (parse_cfg.get("rejectExactValues") or []) if str(x).strip())
                if unknown_sentinels:
                    rej_set.update(unknown_sentinels)
                rej_set.update(self.placeholders)
                rej_set.update(self.attr_norm_keys(("category", "bag_style", "jewelry_style", "apparel_style", "shoe_style", "accessory_style")))
                while segs and self.normalize(segs[0]) in rej_set:
                    segs.pop(0)
                while segs and self.normalize(segs[-1]) in rej_set:
                    segs.pop()
                if not segs:
                    # Pure category/placeholder segments -> R6.1/R3.2, NOT R6.5!
                    return False, ""
                s = "/".join(segs).strip()
                if _is_active_series_exact_match(s):
                    return False, ""

        # R6.2 trailing generic/category/style suffixes
        suffix_by_last = None
        if compiled_parse is not None and getattr(compiled_parse, "strip_suffixes_with_lexicon", None):
            suffix_pairs = compiled_parse.strip_suffixes_with_lexicon
            suffix_by_last = getattr(compiled_parse, "strip_suffixes_with_lexicon_by_last", None)
        elif parse_cfg and parse_cfg.get("stripSuffixes"):
            sfxs = [str(x).strip() for x in (parse_cfg.get("stripSuffixes") or []) if str(x).strip()]
            if parse_cfg.get("stripLexiconSuffixAttrs"):
                sfxs.extend(self.attr_raw_surfaces(parse_cfg["stripLexiconSuffixAttrs"]))
            suffix_pairs = tuple((sf, sf.casefold()) for sf in sorted(dict.fromkeys(sfxs), key=len, reverse=True))
        else:
            suffix_pairs = self._get_r65_default_suffixes()
            suffix_by_last = getattr(self, "_r65_default_suffixes_by_last", None)

        def _strip_r62_suffixes(text_in: str) -> str:
            cur = text_in
            changed_sf = True
            while changed_sf and cur:
                if _is_active_series_exact_match(cur):
                    break
                changed_sf = False
                cur_low = cur.casefold()
                c_len = len(cur)
                candidates = suffix_by_last.get(cur_low[-1], ()) if (suffix_by_last is not None and cur_low) else suffix_pairs
                for sfx, sfx_low in candidates:
                    if c_len > len(sfx) and cur_low.endswith(sfx_low):
                        # Honor ASCII left word boundary for ASCII suffixes
                        if sfx_low[0].isascii() and sfx_low[0].isalnum():
                            prev_ch = cur_low[c_len - len(sfx) - 1]
                            if prev_ch.isascii() and prev_ch.isalnum():
                                continue
                        cand_s = cur[: -len(sfx)].strip(" -_·/()（）\"'“”‘’「」『』")
                        if cand_s:
                            cur = cand_s
                            changed_sf = True
                            break
            return cur

        def _r63_remainder_allowed(rem: str) -> bool:
            """Enforce ALL R6.3 guards: never strip to empty, 1-char, digits, own-brand, connector, or protected generic."""
            if not rem or len(rem) < 2:
                return False
            if rem.isdigit():
                return False
            if _R63_CONNECTOR_GUARD_RE.match(rem):
                return False
            rem_nk = self.normalize(rem, attr_code="series")
            if not rem_nk or len(rem_nk) < 2:
                return False
            if rem_nk.isdigit():
                return False
            if rem_nk in brand_norm_set:
                return False
            if rem_nk in protected_rem_non_r65:
                return False
            return True

        def _strip_r63_brand_prefix_raw(text_in: str) -> str:
            cur = text_in
            if not cur or not brand_surfs_folded or _is_active_series_exact_match(cur):
                return cur
            cur_low = cur.casefold()
            for pfx in brand_surfs_folded:
                p_low = pfx.casefold()
                if len(cur) <= len(pfx) or not cur_low.startswith(p_low):
                    continue
                rest = cur[len(pfx) :]
                if not rest:
                    continue
                # Strictly forbid splitting inside an ASCII alphanumeric word (e.g. "Velmontia")
                if pfx[-1].isascii() and pfx[-1].isalnum() and rest[0].isascii() and rest[0].isalnum():
                    continue
                rem = rest.lstrip(" -_·/()（）:：\"'“”‘’「」『』").strip()
                if not _r63_remainder_allowed(rem):
                    continue
                return rem
            return cur

        def _strip_r63_brand_prefix_norm(norm_in: str) -> str:
            if not norm_in or not brand_surfs_norm or _is_active_series_exact_match(norm_in):
                return norm_in
            for bp in brand_surfs_norm:
                if len(norm_in) <= len(bp) or not norm_in.startswith(bp):
                    continue
                rest = norm_in[len(bp) :]
                if not rest:
                    continue
                if bp[-1].isascii() and bp[-1].isalnum() and rest[0].isascii() and rest[0].isalnum():
                    continue
                rem = rest.lstrip(" -_·/()（）:：").strip()
                if not _r63_remainder_allowed(rem):
                    continue
                return rem
            return norm_in

        s = _strip_r62_suffixes(s)
        if _is_active_series_exact_match(s):
            return False, ""
        s = _strip_r63_brand_prefix_raw(s)
        if _is_active_series_exact_match(s):
            return False, ""
        s = _strip_r62_suffixes(s)
        if _is_active_series_exact_match(s):
            return False, ""

        norm_cur = self.normalize(s, attr_code="series").strip(" ,.;:()[]\"'-·/+*")
        norm_cur = self.normalize(norm_cur, attr_code="series")
        if not norm_cur:
            return False, ""
        if _is_active_series_exact_match(norm_cur):
            return False, ""

        # Check exact whole-word R6.5 match BEFORE descriptor stripping (protects multi-word pattern/logo containing a descriptor)
        pre_hit = self._r65_match_exact_token(norm_cur, brand_ids)
        if pre_hit is not None:
            return True, pre_hit

        # Step 2: Iteratively strip R6.5 descriptor_words (plus any newly exposed brand prefix honoring R6.3)
        cur = norm_cur
        stripped_any_descriptor = False
        if self.r65_descriptor_words_norm and cur:
            for _ in range(len(cur) + 2):
                before = cur
                for dw in self.r65_descriptor_words_norm:
                    if not cur:
                        break
                    if dw in cur:
                        nxt = self._strip_single_descriptor_norm(cur, dw)
                        if nxt != cur:
                            stripped_any_descriptor = True
                            cur = self.normalize(nxt.strip(" ,.;:()[]\"'-·/+*"), attr_code="series")
                if cur:
                    b_stripped = _strip_r63_brand_prefix_norm(cur)
                    if b_stripped != cur:
                        cur = self.normalize(b_stripped.strip(" ,.;:()[]\"'-·/+*"), attr_code="series")
                if cur == before or not cur:
                    break

        if not cur:
            return (True, "r65_empty") if stripped_any_descriptor else (False, "")
        if _is_active_series_exact_match(cur):
            return False, ""
        post_hit = self._r65_match_exact_token(cur, brand_ids)
        if post_hit is not None:
            return True, post_hit
        return False, ""

    # ------------------------------------------------------------------
    # Hierarchy & metadata queries
    # ------------------------------------------------------------------

    def is_open_value_attr(self, attr_code: str) -> bool:
        return attr_code in self.open_value_rules

    def vision_allowed_for(self, category_label: str) -> frozenset[str]:
        return self.vision_allowed_attributes.get(category_label, frozenset())

    def category_attrs_for(self, category_label: str) -> tuple[str, ...]:
        return self.category_attributes.get(category_label, ())

    def ancestors_of(self, concept_id: str) -> tuple[str, ...]:
        cached = self._ancestors_cache.get(concept_id)
        if cached is not None:
            return cached
        out: list[str] = []
        seen: set[str] = {concept_id}
        cur = self.concepts.get(concept_id)
        while cur is not None and cur.parent_concept_id:
            pid = cur.parent_concept_id
            if pid in seen:
                break
            seen.add(pid)
            out.append(pid)
            cur = self.concepts.get(pid)
        res = tuple(out)
        self._ancestors_cache[concept_id] = res
        return res

    def descendants_of(self, concept_id: str) -> tuple[str, ...]:
        cached = self._descendants_cache.get(concept_id)
        if cached is not None:
            return cached
        out: list[str] = []
        stack = list(self._children_by_parent.get(concept_id, ()))
        seen: set[str] = {concept_id}
        while stack:
            nid = stack.pop()
            if nid in seen:
                continue
            seen.add(nid)
            out.append(nid)
            stack.extend(self._children_by_parent.get(nid, ()))
        res = tuple(out)
        self._descendants_cache[concept_id] = res
        return res

    def is_ancestor(self, ancestor_id: str, descendant_id: str) -> bool:
        if ancestor_id == descendant_id:
            return False
        return ancestor_id in self.ancestors_of(descendant_id)

    def is_descendant(self, descendant_id: str, ancestor_id: str) -> bool:
        return self.is_ancestor(ancestor_id, descendant_id)

    def are_hierarchically_related(self, c1: str, c2: str) -> bool:
        return c1 == c2 or self.is_ancestor(c1, c2) or self.is_ancestor(c2, c1)

    def _canonical_output_for(self, attr_code: str, raw_cid: str) -> tuple[str, str]:
        entry = self.concepts[raw_cid]
        resolved_cid = entry.maps_to_color_concept_id if (attr_code == "hardware_color" and entry.maps_to_color_concept_id) else raw_cid
        resolved_entry = self.concepts.get(resolved_cid) or entry
        return resolved_cid, resolved_entry.canonical_label

    def brand_surfaces_for(self, brand_concept_id: str | None) -> tuple[str, ...]:
        if not brand_concept_id:
            return ()
        cached = self._brand_surfaces_cache.get(brand_concept_id)
        if cached is not None:
            return cached
        entry = self.concepts.get(brand_concept_id)
        if entry is None:
            return ()
        res = tuple(sorted(dict.fromkeys(entry.surfaces), key=len, reverse=True))
        self._brand_surfaces_cache[brand_concept_id] = res
        return res

    def brand_surfaces_norm_for(self, brand_concept_id: str | None) -> tuple[str, ...]:
        """Cached R9.1-normalized brand surfaces (incl. hyphen/middle-dot variants), sorted longest-first."""
        if not brand_concept_id:
            return ()
        cached = self._brand_surfaces_norm_cache.get(brand_concept_id)
        if cached is not None:
            return cached
        seen: set[str] = set()
        out: list[str] = []
        for s in self.brand_surfaces_for(brand_concept_id):
            nk = self.normalize(s)
            if len(nk) >= 2 and nk not in seen:
                seen.add(nk)
                out.append(nk)
            if " " in nk:
                for sep in ("-", "·"):
                    alt = nk.replace(" ", sep)
                    if alt not in seen:
                        seen.add(alt)
                        out.append(alt)
        out.sort(key=lambda x: (-len(x), x))
        res = tuple(out)
        self._brand_surfaces_norm_cache[brand_concept_id] = res
        return res

    def attr_norm_keys(self, attr_codes: Iterable[str]) -> frozenset[str]:
        key = tuple(str(ac) for ac in attr_codes)
        cached = self._attr_norm_keys_cache.get(key)
        if cached is not None:
            return cached
        out: set[str] = set()
        for ac in key:
            out.update(self._attr_norm_keys.get(ac, ()))
        res = frozenset(out)
        self._attr_norm_keys_cache[key] = res
        return res

    def attr_raw_surfaces(self, attr_codes: Iterable[str]) -> tuple[str, ...]:
        key = tuple(str(ac) for ac in attr_codes)
        cached = self._attr_raw_surfaces_cache.get(key)
        if cached is not None:
            return cached
        out: set[str] = set()
        for ac in key:
            out.update(self._attr_raw_surfaces.get(ac, ()))
        res = tuple(sorted(out, key=lambda s: (-len(s), s)))
        self._attr_raw_surfaces_cache[key] = res
        return res

    def _cat_allowed_cids_for(self, attr_code: str, category: str) -> frozenset[str]:
        ck = (attr_code, category)
        cached = self._cat_allowed_cids_cache.get(ck)
        if cached is not None:
            return cached
        res = frozenset(self._concepts_by_attr_cat.get((attr_code, category), ())) | frozenset(
            self._concepts_by_attr_cat.get((attr_code, "*"), ())
        )
        self._cat_allowed_cids_cache[ck] = res
        return res

    def brand_scoped_series_surfaces(
        self,
        brand_concept_id: str,
        *,
        category: str | None = None,
    ) -> tuple[tuple[str, str, str], ...]:
        ck = (brand_concept_id, category or "*")
        cached = self._brand_series_cache.get(ck)
        if cached is not None:
            return cached
        rows: list[tuple[str, str, str]] = []
        if category:
            rows.extend(self._brand_series_surfaces.get((brand_concept_id, category), ()))
        rows.extend(self._brand_series_surfaces.get((brand_concept_id, "*"), ()))
        if not rows:
            # Fallback: collect across all categories for this brand
            seen: set[tuple[str, str]] = set()
            for (b_cid, _cat), items in self._brand_series_surfaces.items():
                if b_cid != brand_concept_id:
                    continue
                for nk, surf, cid in items:
                    if (nk, cid) not in seen:
                        seen.add((nk, cid))
                        rows.append((nk, surf, cid))
            rows.sort(key=lambda x: (len(x[0]), len(x[1])), reverse=True)
        res = tuple(rows)
        self._brand_series_cache[ck] = res
        return res

    def brand_scoped_series_first_char_index(
        self,
        brand_concept_id: str,
        *,
        category: str | None = None,
    ) -> dict[str, tuple[tuple[int, str, str, str], ...]]:
        """First-char index over brand_scoped_series_surfaces preserving exact rank order."""
        ck = (brand_concept_id, category or "*")
        cached = self._brand_series_fc_cache.get(ck)
        if cached is not None:
            return cached
        rows = self.brand_scoped_series_surfaces(brand_concept_id, category=category)
        by_fc: dict[str, list[tuple[int, str, str, str]]] = defaultdict(list)
        for rank, (nk, surf, cid) in enumerate(rows):
            if nk:
                by_fc[nk[0]].append((rank, nk, surf, cid))
        res = {ch: tuple(items) for ch, items in by_fc.items()}
        self._brand_series_fc_cache[ck] = res
        return res

    def brand_scoped_series_first_word_index(
        self,
        brand_concept_id: str,
        *,
        category: str | None = None,
    ) -> dict[str, tuple[tuple[int, str, str, str], ...]]:
        """First-space-token index over multi-word brand_scoped_series_surfaces preserving exact rank order."""
        ck = (brand_concept_id, category or "*")
        cached = self._brand_series_fw_cache.get(ck)
        if cached is not None:
            return cached
        rows = self.brand_scoped_series_surfaces(brand_concept_id, category=category)
        by_fw: dict[str, list[tuple[int, str, str, str]]] = defaultdict(list)
        for rank, (nk, surf, cid) in enumerate(rows):
            sp = nk.find(" ")
            if sp > 0:
                by_fw[nk[:sp]].append((rank, nk, surf, cid))
        res = {fw: tuple(items) for fw, items in by_fw.items()}
        self._brand_series_fw_cache[ck] = res
        return res

    def brand_scoped_series_nks_set(
        self,
        brand_concept_id: str,
        *,
        category: str | None = None,
    ) -> frozenset[str]:
        ck = (brand_concept_id, category or "*")
        cached = self._brand_series_nks_cache.get(ck)
        if cached is not None:
            return cached
        res = frozenset(r[0] for r in self.brand_scoped_series_surfaces(brand_concept_id, category=category))
        self._brand_series_nks_cache[ck] = res
        return res

    def surface_candidates_for(
        self,
        attr_code: str,
        *,
        category: str | None = None,
    ) -> tuple[tuple[str, str, str], ...]:
        ck = (attr_code, category or "*")
        cached = self._surface_scan_cache.get(ck)
        if cached is not None:
            return cached
        cids: list[str] = []
        seen_c: set[str] = set()
        for cscope in ([category, "*"] if category else ["*"]):
            for cid in self._concepts_by_attr_cat.get((attr_code, cscope), ()):
                if cid not in seen_c:
                    seen_c.add(cid)
                    cids.append(cid)
        rows: list[tuple[str, str, str]] = []
        seen_nk_cid: set[tuple[str, str]] = set()
        for cid in cids:
            entry = self.concepts[cid]
            for surf in entry.surfaces:
                nk = self.normalize(surf, attr_code=attr_code)
                if not nk or (nk, cid) in seen_nk_cid:
                    continue
                seen_nk_cid.add((nk, cid))
                rows.append((nk, surf, cid))
        # Prefer longer normalized key first; on tie, prefer deeper (more specific) concept, deterministic tiebreak
        rows.sort(key=lambda x: (-len(x[0]), -len(self.ancestors_of(x[2])), -len(x[1]), x[2], x[0]))
        res = tuple(rows)
        self._surface_scan_cache[ck] = res
        return res

    def _ancestor_norm_keys_for(self, attr_code: str, concept_id: str) -> frozenset[str]:
        ck = (attr_code, concept_id)
        cached = self._ancestor_norm_keys_cache.get(ck)
        if cached is not None:
            return cached
        keys: set[str] = set()
        for aid in self.ancestors_of(concept_id):
            aent = self.concepts.get(aid)
            if aent is None:
                continue
            for surf in aent.surfaces:
                nk = self.normalize(surf, attr_code=attr_code)
                if len(nk) >= 2:
                    keys.add(nk)
        res = frozenset(keys)
        self._ancestor_norm_keys_cache[ck] = res
        return res

    def _tail_contains_shorter_ancestor(self, attr_code: str, concept_id: str, norm_tail: str) -> bool:
        anc_keys = self._ancestor_norm_keys_for(attr_code, concept_id)
        return any(len(norm_tail) > len(ank) and ank in norm_tail for ank in anc_keys)

    def _as_compiled_policy(
        self,
        policy: Mapping[str, Any] | CompiledLexiconPolicy | None,
        attr_code: str = "",
    ) -> CompiledLexiconPolicy:
        if isinstance(policy, CompiledLexiconPolicy):
            return policy
        if not policy:
            return _EMPTY_COMPILED_POLICY
        return compile_lexicon_policy(policy, lexicon=self, attr_code=attr_code)

    def _unique_child_tail_lookup_index_for(
        self,
        attr_code: str,
        *,
        category: str | None = None,
    ) -> dict[str, tuple[tuple[str, str, str, str, str], ...]]:
        """Precompute O(1) tail -> tuple[(cid, res_cid, label, surf, prefix)] index for _lookup_unique_child_tail."""
        ck = (attr_code, category or "*")
        cached = self._unique_child_tail_lookup_cache.get(ck)
        if cached is not None:
            return cached
        exact_keys = self._attr_norm_keys.get(attr_code, ())
        candidates = self.surface_candidates_for(attr_code, category=category)
        tail_map: dict[str, list[tuple[str, str, str, str, str]]] = defaultdict(list)
        for nk, surf, cid in candidates:
            entry = self.concepts.get(cid)
            if entry is None or not entry.parent_concept_id:
                continue
            nk_len = len(nk)
            if nk_len < 5:
                continue
            anc_keys = self._ancestor_norm_keys_for(attr_code, cid)
            if not anc_keys:
                continue
            res_cid, label = self._canonical_output_for(attr_code, cid)
            for split in range(2, nk_len - 2):
                tail = nk[split:]
                if tail[0] == " " or tail in exact_keys:
                    continue
                if not _script_boundary_ok(nk, split):
                    continue
                prefix = nk[:split].strip()
                if len(prefix) < 2 or _DIGIT_RE.search(prefix):
                    continue
                if any(len(tail) > len(ank) and ank in tail for ank in anc_keys):
                    tail_map[tail].append((cid, res_cid, label, surf, prefix))
        res = {t: tuple(items) for t, items in tail_map.items()}
        self._unique_child_tail_lookup_cache[ck] = res
        return res

    def _lookup_unique_child_tail(
        self,
        attr_code: str,
        raw_text: str,
        *,
        category: str | None = None,
        policy: Mapping[str, Any] | CompiledLexiconPolicy | None = None,
    ) -> V4LexiconHit | None:
        """Resolve an OOV phrase if it is the unique prefix-stripped complete tail of a child concept surface."""
        cpol = self._as_compiled_policy(policy, attr_code)
        norm_p = self.normalize(raw_text, attr_code=attr_code)
        if not norm_p or len(norm_p) < cpol.unique_child_tail_min_len:
            return None
        if norm_p.isascii() and len(norm_p) < cpol.unique_child_tail_min_ascii_len:
            return None
        # Rule strictly applies ONLY when the phrase is NOT an exact surface of any concept
        if norm_p in self._attr_norm_keys.get(attr_code, ()):
            return None
        tail_index = self._unique_child_tail_lookup_index_for(attr_code, category=category)
        entries = tail_index.get(norm_p)
        if not entries:
            return None
        if self.lookup(attr_code, raw_text, category=category).matched:
            return None

        rej_prefix_res = cpol.unique_child_tail_reject_prefix_res
        matched_by_res_cid: dict[str, tuple[str, str, str]] = {}
        raw_stripped = str(raw_text).strip()

        for cid, res_cid, label, surf, prefix in entries:
            if rej_prefix_res and any(rx.search(prefix) for rx in rej_prefix_res):
                continue
            probe = V4LexiconHit(True, res_cid, label, norm_p, "unique_child_tail", raw_concept_id=cid, matched_surface=raw_stripped)
            if not self._hit_allowed_by_policy(probe, cpol):
                continue
            if res_cid not in matched_by_res_cid:
                matched_by_res_cid[res_cid] = (cid, label, surf)
            if len(matched_by_res_cid) > 1:
                return None

        if len(matched_by_res_cid) != 1:
            return None
        res_cid, (raw_cid, label, _surf) = next(iter(matched_by_res_cid.items()))
        return V4LexiconHit(
            True,
            res_cid,
            label,
            norm_p,
            "unique_child_tail",
            raw_concept_id=raw_cid,
            matched_surface=raw_stripped or label,
        )

    def derived_unique_child_tails_for(
        self,
        attr_code: str,
        *,
        category: str | None = None,
    ) -> tuple[tuple[str, str, str], ...]:
        """Precompute unambiguous prefix-stripped child tails (script-boundary or known-brand prefix)."""
        ck = (attr_code, category or "*")
        cached = self._unique_child_tail_cache.get(ck)
        if cached is not None:
            return cached

        exact_keys = self._attr_norm_keys.get(attr_code, set())
        bk_by_fc = self._brand_keys_by_fc
        tail_to_cids: dict[str, set[str]] = defaultdict(set)

        for nk, _surf, cid in self.surface_candidates_for(attr_code, category=category):
            entry = self.concepts.get(cid)
            if entry is None or not entry.parent_concept_id:
                continue
            m = _LATIN_CJK_TAIL_RE.match(nk)
            if m:
                pref, tail = m.group(1).strip(), m.group(2).strip()
                if (
                    len(pref) >= 2
                    and not _DIGIT_RE.search(pref)
                    and tail not in exact_keys
                    and self._tail_contains_shorter_ancestor(attr_code, cid, tail)
                ):
                    tail_to_cids[tail].add(cid)
            if nk:
                for bk in bk_by_fc.get(nk[0], ()):
                    if len(nk) > len(bk) + 2 and nk.startswith(bk) and _script_boundary_ok(nk, len(bk)):
                        tail = nk[len(bk):].strip()
                        if (
                            len(tail) >= 3
                            and tail not in exact_keys
                            and self._tail_contains_shorter_ancestor(attr_code, cid, tail)
                        ):
                            tail_to_cids[tail].add(cid)

        rows: list[tuple[str, str, str]] = []
        for tail, cids in sorted(tail_to_cids.items()):
            if len(cids) == 1:
                only_cid = next(iter(cids))
                rows.append((tail, tail, only_cid))
        rows.sort(key=lambda x: (-len(x[0]), -len(self.ancestors_of(x[2])), x[2], x[0]))
        res = tuple(rows)
        self._unique_child_tail_cache[ck] = res
        return res

    def _surface_scan_first_char_for(
        self,
        attr_code: str,
        *,
        category: str | None = None,
        include_derived_tails: bool = False,
    ) -> tuple[
        tuple[tuple[str, str, str], ...],
        dict[str, tuple[tuple[int, str, str, str, int], ...]],
        frozenset[tuple[str, str]],
    ]:
        """Precompute `(ordered_candidates, by_first_char, seen_nk_cid)` for fast scan matching."""
        ck = (attr_code, category or "*", include_derived_tails)
        cached = self._surface_scan_fc_cache.get(ck)
        if cached is not None:
            return cached
        base = self.surface_candidates_for(attr_code, category=category)
        if not include_derived_tails:
            ordered = base
            seen_pairs = frozenset((nk, cid) for nk, _surf, cid in base)
        else:
            seen_mut: set[tuple[str, str]] = {(nk, cid) for nk, _surf, cid in base}
            extra: list[tuple[str, str, str]] = []
            for tnk, tsurf, tcid in self.derived_unique_child_tails_for(attr_code, category=category):
                if (tnk, tcid) not in seen_mut:
                    seen_mut.add((tnk, tcid))
                    extra.append((tnk, tsurf, tcid))
            if extra:
                merged = list(base) + extra
                merged.sort(key=lambda x: (-len(x[0]), -len(self.ancestors_of(x[2])), -len(x[1]), x[2], x[0]))
                ordered = tuple(merged)
            else:
                ordered = base
            seen_pairs = frozenset(seen_mut)

        by_fc: dict[str, list[tuple[int, str, str, str, int]]] = defaultdict(list)
        for rank, (nk, surf, cid) in enumerate(ordered):
            if nk:
                by_fc[nk[0]].append((rank, nk, surf, cid, len(nk)))
        by_fc_frozen = {ch: tuple(items) for ch, items in by_fc.items()}
        res = (ordered, by_fc_frozen, seen_pairs)
        self._surface_scan_fc_cache[ck] = res
        return res

    # ------------------------------------------------------------------
    # Exact lookup (parity with tools/attr_eval/lexicon.py)
    # ------------------------------------------------------------------

    def lookup(
        self,
        attr_code: str,
        raw_value: Any,
        *,
        category: str | None = None,
        brand_concept_id: str | None = None,
    ) -> V4LexiconHit:
        norm = self.normalize(raw_value, attr_code=attr_code)
        if not norm or norm in self.placeholders:
            return V4LexiconHit(False, None, None, norm, "placeholder_or_empty")

        if self.is_open_value_attr(attr_code):
            ok, cleaned, reason = self.validate_open_value(attr_code, raw_value)
            if ok and cleaned is not None:
                return V4LexiconHit(
                    matched=True,
                    concept_id=f"open:{attr_code}:{cleaned}",
                    canonical_label=str(raw_value).strip(),
                    normalized_key=norm,
                    reason="hit_open_value",
                    is_open_value=True,
                )
            return V4LexiconHit(False, None, None, norm, reason, is_open_value=True)

        cat_candidates: list[str] = []
        if category:
            cat_candidates.append(category)
            c_ent = self.concepts.get(category)
            if c_ent is not None and c_ent.canonical_label != category:
                cat_candidates.append(c_ent.canonical_label)
        cat_candidates.append("*")

        raw_surf = str(raw_value).strip() or None

        # 1. Brand-scoped exact
        if brand_concept_id is not None:
            for cscope in cat_candidates:
                raw_cid = self._exact_index.get((attr_code, cscope, brand_concept_id, norm))
                if raw_cid is not None:
                    res_cid, label = self._canonical_output_for(attr_code, raw_cid)
                    return V4LexiconHit(
                        True, res_cid, label, norm, "hit_concept", raw_concept_id=raw_cid, matched_surface=raw_surf
                    )

        # 2. Global unscoped exact
        for cscope in cat_candidates:
            raw_cid = self._exact_index.get((attr_code, cscope, None, norm))
            if raw_cid is not None:
                res_cid, label = self._canonical_output_for(attr_code, raw_cid)
                return V4LexiconHit(
                    True, res_cid, label, norm, "hit_concept", raw_concept_id=raw_cid, matched_surface=raw_surf
                )

        # 3. Unique-series global export
        for cscope in cat_candidates:
            uhit = self._unique_brand_global.get((attr_code, cscope, norm))
            if uhit is not None:
                raw_cid, owner_brands = uhit
                if brand_concept_id is None or brand_concept_id in owner_brands:
                    res_cid, label = self._canonical_output_for(attr_code, raw_cid)
                    return V4LexiconHit(
                        True, res_cid, label, norm, "hit_concept", raw_concept_id=raw_cid, matched_surface=raw_surf
                    )
                return V4LexiconHit(False, None, None, norm, "scope_mismatch")

        # 4. Colliding/brand-required series without brand
        if brand_concept_id is None:
            for cscope in cat_candidates:
                if (attr_code, cscope, norm) in self._colliding_brand_keys:
                    return V4LexiconHit(False, None, None, norm, "ambiguous_brand_required")

        # 5. Scope mismatch vs OOV
        if norm in self._attr_any_scope_keys.get(attr_code, ()):
            return V4LexiconHit(False, None, None, norm, "scope_mismatch")
        return V4LexiconHit(False, None, None, norm, "oov")

    def validate_open_value(
        self,
        attr_code: str,
        raw_value: Any,
        *,
        strip_prefix_regex: str | None = None,
        strip_trailing_token_regex: str | None = None,
        strip_prefix_re: re.Pattern[str] | None = None,
        strip_trailing_token_re: re.Pattern[str] | None = None,
    ) -> tuple[bool, str | None, str]:
        """Validate an open-value attribute against open_value_rules.json validation_regex."""
        rule = self.open_value_rules.get(attr_code)
        if rule is None:
            return False, None, f"unknown_open_attr:{attr_code}"
        norm = self.normalize(raw_value, attr_code=attr_code)
        if not norm or norm in self.placeholders:
            return False, None, "placeholder_or_empty"

        cand = norm
        if strip_prefix_re is not None:
            cand = strip_prefix_re.sub("", cand).strip()
        elif strip_prefix_regex:
            cand = re.sub(strip_prefix_regex, "", cand, flags=re.IGNORECASE).strip()
        if strip_trailing_token_re is not None:
            cand = strip_trailing_token_re.sub("", cand).strip()
        elif strip_trailing_token_regex:
            cand = re.sub(strip_trailing_token_regex, "", cand, flags=re.IGNORECASE).strip()
        if not cand or cand in self.placeholders:
            return False, None, "empty_after_strip"
        if _ZERO_ONLY_RE.fullmatch(cand):
            return False, None, "zero_placeholder"

        # Allow compact matching when rule regex forbids internal whitespace
        if rule.validation_regex.fullmatch(cand):
            return True, cand, "ok"
        compact = cand.replace(" ", "")
        if compact and rule.validation_regex.fullmatch(compact):
            return True, compact, "ok"
        return False, None, "invalid_open_value_regex"

    # ------------------------------------------------------------------
    # Config-driven phrase-to-concept resolver (R4 / R5 / R6 / R9)
    # ------------------------------------------------------------------

    def _hit_allowed_by_policy(
        self,
        hit: V4LexiconHit,
        policy: Mapping[str, Any] | CompiledLexiconPolicy,
    ) -> bool:
        if not hit.matched or not hit.concept_id:
            return False
        cpol = self._as_compiled_policy(policy)
        if cpol.reject_concept_ids:
            if hit.concept_id in cpol.reject_concept_ids or (hit.raw_concept_id and hit.raw_concept_id in cpol.reject_concept_ids):
                return False
        if cpol.reject_ancestor_concept_ids:
            ancs = self.ancestors_of(hit.concept_id)
            if hit.concept_id in cpol.reject_ancestor_concept_ids or any(a in cpol.reject_ancestor_concept_ids for a in ancs):
                return False
        if cpol.require_ancestor_concept_ids:
            ancs = self.ancestors_of(hit.concept_id)
            if hit.concept_id not in cpol.require_ancestor_concept_ids and not any(a in cpol.require_ancestor_concept_ids for a in ancs):
                return False
        return True

    def _apply_policy_pre_normalize(self, text: str, policy: Mapping[str, Any] | CompiledLexiconPolicy) -> str:
        cpol = self._as_compiled_policy(policy)
        if not text or not cpol.pre_normalize_patterns:
            return text
        out = text
        for rx, repl in cpol.pre_normalize_patterns:
            out = rx.sub(repl, out)
        return out

    def _collect_scan_candidates(
        self,
        attr_code: str,
        pre_clause: str,
        *,
        category: str | None,
        policy: Mapping[str, Any] | CompiledLexiconPolicy,
    ) -> list[tuple[str, str, str]]:
        """Collect longest-first scan candidates, optionally including unique prefix-stripped child tails."""
        cpol = self._as_compiled_policy(policy, attr_code)
        ordered, _by_fc, seen_static = self._surface_scan_first_char_for(
            attr_code, category=category, include_derived_tails=cpol.enable_unique_child_tail_match
        )
        if not cpol.enable_unique_child_tail_match:
            return list(ordered)
        extra: list[tuple[str, str, str]] = []
        seen_extra: set[tuple[str, str]] = set()
        for tok in _TOKEN_SPLIT_TAIL_RE.split(pre_clause):
            tok_clean = tok.strip()
            if len(tok_clean) < 3:
                continue
            thit = self._lookup_unique_child_tail(attr_code, tok_clean, category=category, policy=cpol)
            if thit is not None and thit.matched and (thit.raw_concept_id or thit.concept_id):
                tcid = thit.raw_concept_id or str(thit.concept_id)
                tnk = thit.normalized_key
                pair = (tnk, tcid)
                if pair not in seen_static and pair not in seen_extra:
                    seen_extra.add(pair)
                    extra.append((tnk, tok_clean, tcid))
        if not extra:
            return list(ordered)
        merged = list(ordered) + extra
        merged.sort(key=lambda x: (-len(x[0]), -len(self.ancestors_of(x[2])), -len(x[1]), x[2], x[0]))
        return merged

    def _gather_matching_scan_candidates(
        self,
        attr_code: str,
        pre_clause: str,
        norm_clause: str,
        *,
        category: str | None,
        cpol: CompiledLexiconPolicy,
        min_len: int,
    ) -> list[tuple[str, str, str]]:
        """Use first-char index to gather ONLY candidates present in `norm_clause`, in exact priority order."""
        _ordered, by_fc, seen_static = self._surface_scan_first_char_for(
            attr_code, category=category, include_derived_tails=cpol.enable_unique_child_tail_match
        )
        hits_ranked: list[tuple[int, str, str, str]] = []
        for ch in set(norm_clause):
            bucket = by_fc.get(ch)
            if not bucket:
                continue
            for rank, nk, surf, cid, nk_len in bucket:
                if nk_len < min_len and nk != norm_clause:
                    continue
                if nk in norm_clause:
                    hits_ranked.append((rank, nk, surf, cid))

        extra: list[tuple[str, str, str]] = []
        if cpol.enable_unique_child_tail_match:
            seen_extra: set[tuple[str, str]] = set()
            for tok in _TOKEN_SPLIT_TAIL_RE.split(pre_clause):
                tok_clean = tok.strip()
                if len(tok_clean) < 3:
                    continue
                thit = self._lookup_unique_child_tail(attr_code, tok_clean, category=category, policy=cpol)
                if thit is not None and thit.matched and (thit.raw_concept_id or thit.concept_id):
                    tcid = thit.raw_concept_id or str(thit.concept_id)
                    tnk = thit.normalized_key
                    pair = (tnk, tcid)
                    if pair not in seen_static and pair not in seen_extra:
                        seen_extra.add(pair)
                        if (len(tnk) >= min_len or tnk == norm_clause) and tnk in norm_clause:
                            extra.append((tnk, tok_clean, tcid))

        if not extra:
            hits_ranked.sort(key=lambda x: x[0])
            return [(nk, surf, cid) for _r, nk, surf, cid in hits_ranked]
        merged = [(nk, surf, cid) for _r, nk, surf, cid in hits_ranked] + extra
        merged.sort(key=lambda x: (-len(x[0]), -len(self.ancestors_of(x[2])), -len(x[1]), x[2], x[0]))
        return merged

    def _scan_clause_concepts(
        self,
        attr_code: str,
        clause: str,
        *,
        category: str | None,
        policy: Mapping[str, Any] | CompiledLexiconPolicy,
        max_hits: int = 8,
        min_len_override: int | None = None,
    ) -> list[tuple[int, int, str, str]]:
        """Scan a normalized clause for known concept surfaces, returning [(start, end, cid, surface), ...]."""
        cpol = self._as_compiled_policy(policy, attr_code)
        pre_clause = self._apply_policy_pre_normalize(clause, cpol)
        norm_clause = self.normalize(pre_clause, attr_code=attr_code)
        if not norm_clause:
            return []
        min_len = cpol.min_scan_surface_len if min_len_override is None else min_len_override
        neg_prefix_res = cpol.negative_prefix_res
        neg_suffix_res = cpol.negative_suffix_res
        candidates = self._gather_matching_scan_candidates(
            attr_code, pre_clause, norm_clause, category=category, cpol=cpol, min_len=min_len
        )
        if not candidates:
            return []

        occupied = [False] * len(norm_clause)
        found: list[tuple[int, int, str, str]] = []
        n_len = len(norm_clause)
        for nk, surf, cid in candidates:
            nk_len = len(nk)
            search_from = 0
            while search_from < n_len:
                idx = norm_clause.find(nk, search_from)
                if idx < 0:
                    break
                end = idx + nk_len
                search_from = idx + 1
                if any(occupied[idx:end]):
                    continue
                if not _ascii_boundary_ok(norm_clause, idx, end):
                    continue
                # Check negative local context (prefix / suffix)
                if neg_prefix_res:
                    before = norm_clause[max(0, idx - 8) : idx]
                    if any(rx.search(before) for rx in neg_prefix_res):
                        continue
                if neg_suffix_res:
                    after = norm_clause[end : min(n_len, end + 8)]
                    if any(rx.search(after) for rx in neg_suffix_res):
                        continue
                res_cid, label = self._canonical_output_for(attr_code, cid)
                probe = V4LexiconHit(True, res_cid, label, nk, "scan", raw_concept_id=cid, matched_surface=surf)
                if not self._hit_allowed_by_policy(probe, cpol):
                    continue
                for pos in range(idx, end):
                    occupied[pos] = True
                found.append((idx, end, res_cid, surf))
                if len(found) >= max_hits:
                    break
            if len(found) >= max_hits:
                break
        found.sort(key=lambda x: x[0])
        return found

    def find_longer_enclosing_surface(
        self,
        attr_code: str,
        text: str,
        target_surface: str,
        *,
        category: str | None = None,
        policy: Mapping[str, Any] | CompiledLexiconPolicy | None = None,
    ) -> tuple[str, str, str, str] | None:
        """Return `(concept_id, canonical_label, verbatim_span, matched_surface)` if a strictly longer
        concept surface encloses `target_surface` in `text` after R9.1 whitespace normalization."""
        cpol = self._as_compiled_policy(policy, attr_code)
        pre_text = self._apply_policy_pre_normalize(text, cpol)
        norm_text = self.normalize(pre_text, attr_code=attr_code)
        norm_target = self.normalize(self._apply_policy_pre_normalize(target_surface, cpol), attr_code=attr_code)
        if not norm_text or not norm_target:
            return None

        target_spans: list[tuple[int, int]] = []
        t_pos = 0
        nt_len = len(norm_text)
        tg_len = len(norm_target)
        while t_pos < nt_len:
            t_idx = norm_text.find(norm_target, t_pos)
            if t_idx < 0:
                break
            t_end = t_idx + tg_len
            t_pos = t_idx + 1
            if _ascii_boundary_ok(norm_text, t_idx, t_end):
                target_spans.append((t_idx, t_end))
        if not target_spans:
            return None

        neg_prefix_res = cpol.negative_prefix_res
        neg_suffix_res = cpol.negative_suffix_res
        candidates = self._gather_matching_scan_candidates(
            attr_code, pre_text, norm_text, category=category, cpol=cpol, min_len=tg_len + 1
        )
        if not candidates:
            return None

        for nk, surf, cid in candidates:
            if len(nk) <= tg_len:
                break
            if norm_target not in nk:
                continue
            search_from = 0
            while search_from < nt_len:
                idx = norm_text.find(nk, search_from)
                if idx < 0:
                    break
                end = idx + len(nk)
                search_from = idx + 1
                if not _ascii_boundary_ok(norm_text, idx, end):
                    continue
                if not any(idx <= t_st and t_en <= end for t_st, t_en in target_spans):
                    continue
                if neg_prefix_res:
                    before = norm_text[max(0, idx - 8) : idx]
                    if any(rx.search(before) for rx in neg_prefix_res):
                        continue
                if neg_suffix_res:
                    after = norm_text[end : min(nt_len, end + 8)]
                    if any(rx.search(after) for rx in neg_suffix_res):
                        continue
                res_cid, label = self._canonical_output_for(attr_code, cid)
                probe = V4LexiconHit(True, res_cid, label, nk, "enclosing_surface", raw_concept_id=cid, matched_surface=surf)
                if not self._hit_allowed_by_policy(probe, cpol):
                    continue
                norm_s, orig_spans = self.normalize_with_spans(pre_text, attr_code=attr_code)
                if norm_s == norm_text and end <= len(orig_spans):
                    orig_st = orig_spans[idx][0]
                    orig_en = orig_spans[end - 1][1]
                    verbatim = pre_text[orig_st:orig_en].strip() or surf
                else:
                    s_idx = norm_s.find(nk)
                    if s_idx >= 0 and s_idx + len(nk) <= len(orig_spans):
                        verbatim = pre_text[orig_spans[s_idx][0] : orig_spans[s_idx + len(nk) - 1][1]].strip() or surf
                    else:
                        verbatim = surf
                return (res_cid, label, verbatim, surf)
        return None

    def _apply_composite_features(
        self,
        attr_code: str,
        base_cid: str | None,
        full_text: str,
        *,
        category: str | None,
        policy: Mapping[str, Any] | CompiledLexiconPolicy,
    ) -> str | None:
        """Synthesize child concept via hierarchy_edges when text contains composite feature cues."""
        cpol = self._as_compiled_policy(policy, attr_code)
        if not cpol.composite_feature_rules:
            return base_cid
        norm_full = self.normalize(full_text, attr_code=attr_code)
        cat_allowed_cids = self._cat_allowed_cids_for(attr_code, category) if category else None

        for rule in cpol.composite_feature_rules:
            if not (rule.pattern.search(full_text) or rule.pattern.search(norm_full)):
                continue
            if rule.exclude_pattern is not None and (
                rule.exclude_pattern.search(full_text) or rule.exclude_pattern.search(norm_full)
            ):
                continue
            if base_cid is not None:
                descendants = (base_cid, *self.descendants_of(base_cid))
                matched_desc: list[str] = []
                for dcid in descendants:
                    if cat_allowed_cids is not None and dcid not in cat_allowed_cids:
                        continue
                    ent = self.concepts.get(dcid)
                    if ent is None or attr_code not in ent.attributes:
                        continue
                    if any(rx.search(ent.canonical_label) for rx in rule.child_label_patterns):
                        matched_desc.append(dcid)
                if matched_desc:
                    # Prefer shallowest matching descendant closest to base_cid (avoid overshooting)
                    matched_desc.sort(key=lambda x: len(self.ancestors_of(x)))
                    return matched_desc[0]
            elif rule.fallback_concept_id:
                fb_cid = rule.fallback_concept_id
                if fb_cid in self.concepts and attr_code in self.concepts[fb_cid].attributes:
                    if cat_allowed_cids is None or fb_cid in cat_allowed_cids:
                        return fb_cid
        return base_cid

    def _check_composite_pairs(
        self,
        attr_code: str,
        full_text: str,
        found_cids: list[str],
        *,
        category: str | None,
        policy: Mapping[str, Any] | CompiledLexiconPolicy,
    ) -> str | None:
        cpol = self._as_compiled_policy(policy, attr_code)
        if not cpol.composite_pair_rules:
            return None
        norm_full = self.normalize(full_text, attr_code=attr_code)
        cat_allowed_cids = self._cat_allowed_cids_for(attr_code, category) if category else None
        all_anc_sets = [set(self.ancestors_of(c)) | {c} for c in found_cids]
        for rule in cpol.composite_pair_rules:
            target_cid = rule.target_concept_id
            if target_cid not in self.concepts:
                continue
            if cat_allowed_cids is not None and target_cid not in cat_allowed_cids:
                continue
            has_a = any(bool(s & rule.group_a) for s in all_anc_sets) if rule.group_a else True
            has_b = any(bool(s & rule.group_b) for s in all_anc_sets) if rule.group_b else True
            has_pat = (
                bool(rule.require_pattern.search(full_text) or rule.require_pattern.search(norm_full))
                if rule.require_pattern is not None
                else True
            )
            if has_a and has_b and has_pat:
                return target_cid
        return None

    def resolve_phrase(
        self,
        attr_code: str,
        raw_text: Any,
        *,
        category: str | None = None,
        brand_concept_id: str | None = None,
        policy: Mapping[str, Any] | CompiledLexiconPolicy | None = None,
        _disable_percent_blend: bool = False,
    ) -> V4LexiconHit:
        """Resolve a raw or descriptive phrase into an official concept using declarative policy."""
        cpol = self._as_compiled_policy(policy, attr_code)
        text = str(raw_text or "").strip()
        norm = self.normalize(text, attr_code=attr_code)
        if not norm or norm in self.placeholders:
            return V4LexiconHit(False, None, None, norm, "placeholder_or_empty")

        for rej in cpol.reject_patterns:
            if rej.search(text) or rej.search(norm):
                return V4LexiconHit(False, None, None, norm, "rejected_by_policy")

        if cpol.pre_normalize_patterns:
            pre_text = self._apply_policy_pre_normalize(text, cpol).strip()
            if pre_text and pre_text != text:
                text = pre_text
                norm = self.normalize(text, attr_code=attr_code)
                if not norm or norm in self.placeholders:
                    return V4LexiconHit(False, None, None, norm, "placeholder_or_empty")

        # 1. Exact lookup on full string
        direct = self.lookup(attr_code, text, category=category, brand_concept_id=brand_concept_id)
        if direct.matched and self._hit_allowed_by_policy(direct, cpol):
            return direct
        if direct.reason in ("scope_mismatch", "ambiguous_brand_required") and not cpol.allow_fallback_on_scope_mismatch:
            return direct

        # Clean noise prefixes/suffixes/parentheticals for a second exact check
        cleaned = text
        if cpol.strip_parentheticals:
            cleaned = _PAREN_STRIP_RE.sub(" ", cleaned).strip()
        for pat in cpol.strip_noise_patterns:
            cleaned = pat.sub(" ", cleaned).strip()
        cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip(" ,，;；:：。·/-+、")
        if cleaned and cleaned != text:
            direct2 = self.lookup(attr_code, cleaned, category=category, brand_concept_id=brand_concept_id)
            if direct2.matched and self._hit_allowed_by_policy(direct2, cpol):
                return direct2

        if not cpol.enable_phrase_resolution:
            return direct

        # 1b. Unique prefix-stripped child tail match (prevents hypernym collapse when phrase is not exact)
        use_unique_tail = cpol.enable_unique_child_tail_match
        if use_unique_tail:
            tail_hit = self._lookup_unique_child_tail(attr_code, text, category=category, policy=cpol)
            if tail_hit is not None and tail_hit.matched:
                return tail_hit
            if cleaned and cleaned != text:
                tail_hit2 = self._lookup_unique_child_tail(attr_code, cleaned, category=category, policy=cpol)
                if tail_hit2 is not None and tail_hit2.matched:
                    return tail_hit2

        strict_first = cpol.strict_first_item_on_composite

        # 2. Percent-blend rule (R4.2 #3: pick strictly highest percentage, tie -> first-listed)
        if cpol.percent_blend_rule and not _disable_percent_blend and "%" in text:
            blend_items: list[tuple[int, float, str]] = []
            for m in _PERCENT_PREFIX_RE.finditer(text):
                blend_items.append((m.start(), float(m.group(1)), m.group(2).strip()))
            if not blend_items:
                for m in _PERCENT_SUFFIX_RE.finditer(text):
                    blend_items.append((m.start(), float(m.group(2)), m.group(1).strip()))
            if blend_items:
                ordered_blends = sorted(
                    ((pct, -order_idx, seg) for order_idx, (_pos, pct, seg) in enumerate(blend_items)),
                    key=lambda x: (x[0], x[1]),
                    reverse=True,
                )
                for idx_b, (_pct, _neg_ord, seg) in enumerate(ordered_blends):
                    sub_hit = self.resolve_phrase(
                        attr_code,
                        seg,
                        category=category,
                        brand_concept_id=brand_concept_id,
                        policy=cpol,
                        _disable_percent_blend=True,
                    )
                    if sub_hit.matched:
                        return sub_hit
                    if strict_first and idx_b == 0 and len(blend_items) >= 2:
                        return V4LexiconHit(False, None, None, norm, "composite_first_item_oov")

        # 3. Multi-distinct mode (e.g. two distinct concepts "A/B" -> target, two synonyms -> single concept)
        multi_target = cpol.multi_distinct_target_concept_id
        if multi_target and multi_target in self.concepts:
            compact_map = cpol.compact_two_token_map
            compact_excl = cpol.compact_two_token_exclude
            parts = [p.strip() for p in cpol.multi_split_re.split(cleaned or text) if p.strip()]
            if len(parts) >= 2:
                distinct_cids: list[str] = []
                for part in parts:
                    h = self.lookup(attr_code, part, category=category, brand_concept_id=brand_concept_id)
                    if h.matched and h.concept_id and self._hit_allowed_by_policy(h, cpol):
                        if h.concept_id not in distinct_cids:
                            distinct_cids.append(h.concept_id)
                        continue
                    p_norm = self.normalize(part, attr_code=attr_code)
                    if compact_map is not None and p_norm in compact_map:
                        ccid = str(compact_map[p_norm]).strip()
                        if ccid in self.concepts and ccid not in distinct_cids:
                            distinct_cids.append(ccid)
                        continue
                    if cpol.raw.get("allowSubstringScan", False):
                        scanned = self._scan_clause_concepts(attr_code, part, category=category, policy=cpol, max_hits=3)
                        for _, _, scid, _ in scanned:
                            if scid not in distinct_cids:
                                distinct_cids.append(scid)
                if len(distinct_cids) >= 2:
                    res_cid, label = self._canonical_output_for(attr_code, multi_target)
                    return V4LexiconHit(True, res_cid, label, norm, "multi_distinct_target", raw_concept_id=multi_target)
                if len(distinct_cids) == 1:
                    only_cid = distinct_cids[0]
                    res_cid, label = self._canonical_output_for(attr_code, only_cid)
                    return V4LexiconHit(True, res_cid, label, norm, "multi_same_concept", raw_concept_id=only_cid)
            elif compact_map is not None:
                cand_compact = norm
                if len(cand_compact) == 3 and cpol.compact_two_token_strip_suffixes:
                    for sfx in cpol.compact_two_token_strip_suffixes:
                        if sfx and cand_compact.endswith(sfx) and len(cand_compact) - len(sfx) == 2:
                            cand_compact = cand_compact[: -len(sfx)]
                            break
                if len(cand_compact) == 2 and cand_compact not in compact_excl:
                    c0 = compact_map.get(cand_compact[0])
                    c1 = compact_map.get(cand_compact[1])
                    if c0 and c1 and c0 != c1:
                        res_cid, label = self._canonical_output_for(attr_code, multi_target)
                        return V4LexiconHit(True, res_cid, label, norm, "compact_two_token_multi", raw_concept_id=multi_target)
            if cpol.detect_concatenated_multi_distinct:
                target_src = cleaned or text
                ws_parts = [p.strip() for p in _WS_SPLIT_RE.split(target_src) if p.strip()]
                if len(ws_parts) >= 2:
                    ws_cids: list[str] = []
                    for wp in ws_parts:
                        wh = self.lookup(attr_code, wp, category=category, brand_concept_id=brand_concept_id)
                        if wh.matched and wh.concept_id and self._hit_allowed_by_policy(wh, cpol):
                            if wh.concept_id not in ws_cids:
                                ws_cids.append(wh.concept_id)
                        elif compact_map is not None:
                            wpn = self.normalize(wp, attr_code=attr_code)
                            ccid = str(compact_map.get(wpn) or "").strip()
                            if ccid in self.concepts and ccid not in ws_cids:
                                ws_cids.append(ccid)
                    if len(ws_cids) >= 2:
                        res_cid, label = self._canonical_output_for(attr_code, multi_target)
                        return V4LexiconHit(True, res_cid, label, norm, "multi_whitespace_distinct", raw_concept_id=multi_target)
                scanned_concat = self._scan_clause_concepts(
                    attr_code,
                    target_src,
                    category=category,
                    policy=cpol,
                    max_hits=6,
                    min_len_override=max(2, cpol.min_scan_surface_len),
                )
                distinct_scan_cids: list[str] = []
                covered = 0
                for s_st, s_en, scid, _ in scanned_concat:
                    covered += max(0, s_en - s_st)
                    if scid not in distinct_scan_cids:
                        distinct_scan_cids.append(scid)
                norm_target = self.normalize(target_src, attr_code=attr_code)
                if len(distinct_scan_cids) >= 2 and norm_target and (covered / max(1, len(norm_target))) >= 0.85:
                    res_cid, label = self._canonical_output_for(attr_code, multi_target)
                    return V4LexiconHit(True, res_cid, label, norm, "multi_concatenated_distinct", raw_concept_id=multi_target)

        # 4. Clause splitting & primary/secondary part selection (R4.2 #2)
        raw_clauses = [c.strip() for c in cpol.clause_split_re.split(text) if c.strip()]
        if not raw_clauses:
            raw_clauses = [text]

        primary_pats = cpol.primary_part_res
        secondary_pats = cpol.secondary_part_res

        primary_clauses: list[str] = []
        neutral_clauses: list[str] = []
        secondary_clauses: list[str] = []
        for cl in raw_clauses:
            if primary_pats and any(rx.search(cl) for rx in primary_pats):
                primary_clauses.append(cl)
            elif secondary_pats and any(rx.search(cl) for rx in secondary_pats):
                secondary_clauses.append(cl)
            else:
                neutral_clauses.append(cl)

        ordered_clauses = primary_clauses + neutral_clauses
        if not ordered_clauses:
            ordered_clauses = secondary_clauses
        is_multi_clause = len(raw_clauses) >= 2
        if strict_first:
            if primary_clauses:
                ordered_clauses = primary_clauses[:1]
            elif neutral_clauses:
                ordered_clauses = neutral_clauses[:1]
            elif secondary_clauses:
                ordered_clauses = secondary_clauses[:1]

        primary_label_strip_re = cpol.primary_label_strip_re

        # Collect concepts from ordered non-secondary clauses
        prefer_desc = cpol.prefer_most_specific_among_related
        allow_scan = cpol.allow_substring_scan

        clause_hits: list[tuple[str, str | None]] = []
        first_item_oov = False
        for cl in ordered_clauses:
            cl_clean = cl
            if cpol.strip_parentheticals:
                cl_clean = _PAREN_STRIP_RE.sub(" ", cl_clean).strip()
            for pat in cpol.strip_noise_patterns:
                cl_clean = pat.sub(" ", cl_clean).strip()
            cl_clean = _WHITESPACE_RE.sub(" ", cl_clean).strip(" ,，;；:：。·/-+、")
            if primary_label_strip_re is not None and cl_clean:
                stripped_lbl = primary_label_strip_re.sub("", cl_clean).strip()
                if stripped_lbl:
                    cl_clean = stripped_lbl

            # Try exact match on clause
            h_cl = self.lookup(attr_code, cl_clean or cl, category=category, brand_concept_id=brand_concept_id)
            if h_cl.matched and h_cl.concept_id and self._hit_allowed_by_policy(h_cl, cpol):
                clause_hits.append((h_cl.concept_id, h_cl.matched_surface or (cl_clean or cl)))
                continue

            if use_unique_tail:
                t_cl = self._lookup_unique_child_tail(attr_code, cl_clean or cl, category=category, policy=cpol)
                if t_cl is not None and t_cl.matched and t_cl.concept_id:
                    clause_hits.append((t_cl.concept_id, t_cl.matched_surface or (cl_clean or cl)))
                    continue

            # Try sub-segments split by secondary delimiters
            segs = [s.strip() for s in cpol.sub_split_re.split(cl_clean or cl) if s.strip()]
            seg_hits: list[tuple[str, str | None]] = []
            if len(segs) >= 2:
                if strict_first:
                    p_segs: list[str] = []
                    n_segs: list[str] = []
                    s_segs: list[str] = []
                    for seg in segs:
                        if primary_pats and any(rx.search(seg) for rx in primary_pats):
                            p_segs.append(seg)
                        elif secondary_pats and any(rx.search(seg) for rx in secondary_pats):
                            s_segs.append(seg)
                        else:
                            n_segs.append(seg)
                    active_segs = p_segs[:1] if p_segs else (n_segs[:1] if n_segs else s_segs[:1])
                else:
                    active_segs = segs
                for seg in active_segs:
                    seg_clean = primary_label_strip_re.sub("", seg).strip() if primary_label_strip_re is not None else seg
                    seg_eff = seg_clean or seg
                    hs = self.lookup(attr_code, seg_eff, category=category, brand_concept_id=brand_concept_id)
                    if hs.matched and hs.concept_id and self._hit_allowed_by_policy(hs, cpol):
                        seg_hits.append((hs.concept_id, hs.matched_surface or seg_eff))
                    elif use_unique_tail:
                        ts = self._lookup_unique_child_tail(attr_code, seg_eff, category=category, policy=cpol)
                        if ts is not None and ts.matched and ts.concept_id:
                            seg_hits.append((ts.concept_id, ts.matched_surface or seg_eff))
                        elif allow_scan:
                            for _, _, scid, ssurf in self._scan_clause_concepts(attr_code, seg_eff, category=category, policy=cpol, max_hits=3):
                                seg_hits.append((scid, ssurf))
                    elif allow_scan:
                        for _, _, scid, ssurf in self._scan_clause_concepts(attr_code, seg_eff, category=category, policy=cpol, max_hits=3):
                            seg_hits.append((scid, ssurf))
                if seg_hits:
                    clause_hits.extend(seg_hits)
                    continue
                if strict_first:
                    # R4.2 #2: when first-listed composite sub-segment is OOV, do NOT fall through to later segments
                    first_item_oov = True
                    break

            # Longest-first surface scan within clause
            if allow_scan:
                for _, _, scid, ssurf in self._scan_clause_concepts(attr_code, cl_clean or cl, category=category, policy=cpol, max_hits=4):
                    clause_hits.append((scid, ssurf))
            if strict_first and not clause_hits and is_multi_clause:
                first_item_oov = True
                break

        if first_item_oov and not clause_hits:
            return V4LexiconHit(False, None, None, norm, "composite_first_item_oov")

        # 5. Composite pair synthesis (e.g. groupA + groupB -> composite target concept)
        if clause_hits and cpol.composite_pair_rules:
            pair_cid = self._check_composite_pairs(
                attr_code,
                " ".join(ordered_clauses),
                [cid for cid, _ in clause_hits],
                category=category,
                policy=cpol,
            )
            if pair_cid is not None:
                res_cid, label = self._canonical_output_for(attr_code, pair_cid)
                return V4LexiconHit(
                    True, res_cid, label, norm, "composite_pair", raw_concept_id=pair_cid, matched_surface=label
                )

        # Pick primary base concept: declarative priorityConceptIds (when configured), else first-listed, refining to a strict descendant
        base_cid: str | None = None
        base_surf: str | None = None
        if clause_hits:
            if cpol.priority_rank:
                prio_len = len(cpol.priority_rank)
                base_cid, base_surf = min(clause_hits, key=lambda item: cpol.priority_rank.get(item[0], prio_len))
            else:
                base_cid, base_surf = clause_hits[0]
            if prefer_desc:
                for other_cid, other_surf in clause_hits:
                    if other_cid != base_cid and self.is_descendant(other_cid, base_cid):
                        base_cid, base_surf = other_cid, other_surf

        # 6. Composite feature synthesis (e.g. base concept + modifier feature -> child concept)
        if cpol.composite_feature_rules:
            synth_cid = self._apply_composite_features(
                attr_code,
                base_cid,
                " ".join(ordered_clauses) if primary_clauses else text,
                category=category,
                policy=cpol,
            )
            if synth_cid is not None and synth_cid != base_cid:
                base_cid = synth_cid
                base_surf = None

        if base_cid is not None:
            res_cid, label = self._canonical_output_for(attr_code, base_cid)
            final_hit = V4LexiconHit(
                True,
                res_cid,
                label,
                norm,
                "phrase_resolved",
                raw_concept_id=base_cid,
                matched_surface=base_surf or label,
            )
            if self._hit_allowed_by_policy(final_hit, cpol):
                return final_hit

        return V4LexiconHit(False, None, None, norm, direct.reason or "oov")

    def resolve_latin_cjk_gloss(
        self,
        attr_code: str,
        raw_text: Any,
        *,
        category: str | None = None,
        brand_concept_id: str | None = None,
        policy: Mapping[str, Any] | CompiledLexiconPolicy | None = None,
    ) -> V4LexiconHit | None:
        """Resolve `<LatinOfficial><TrailingCjkGloss>` strings via declarative policy without hardcoded terms."""
        cpol = self._as_compiled_policy(policy, attr_code)
        mode = cpol.prefer_latin_over_cjk_gloss_mode
        always_cats = cpol.prefer_latin_over_cjk_gloss_always_cats
        strip_on_oov = cpol.strip_trailing_cjk_gloss_on_oov
        if not mode and not always_cats and not strip_on_oov:
            return None

        text = str(raw_text or "").strip()
        if not text:
            return None

        # Strip declared trailing generic suffixes (e.g. collection/series markers) before script split
        cleaned = text
        if cpol.gloss_strip_suffixes:
            changed = True
            while changed:
                changed = False
                c_low = cleaned.casefold()
                for sfx, sfx_low in cpol.gloss_strip_suffixes:
                    if len(cleaned) > len(sfx) and c_low.endswith(sfx_low):
                        rem = cleaned[: -len(sfx)].strip(" -_·/()（）")
                        if rem:
                            cleaned = rem
                            changed = True
                            break

        m = _LATIN_THEN_CJK_RE.fullmatch(cleaned)
        if not m:
            return None
        lat_part = m.group(1).strip(" -_·/()（）")
        cjk_part = m.group(2).strip(" -_·/()（）")
        has_latin_or_year = bool(_HAS_LATIN_LETTER_RE.search(lat_part)) or (lat_part.isdigit() and len(lat_part) == 4)
        if len(lat_part) < 2 or not has_latin_or_year or not cjk_part:
            return None

        hit_full = self.lookup(attr_code, cleaned, category=category, brand_concept_id=brand_concept_id)
        hit_lat = self.lookup(attr_code, lat_part, category=category, brand_concept_id=brand_concept_id)
        hit_cjk = self.lookup(attr_code, cjk_part, category=category, brand_concept_id=brand_concept_id)

        def _cjk_is_sub_of_lat(h_lat: V4LexiconHit, h_cjk: V4LexiconHit) -> bool:
            if not (h_lat.matched and h_cjk.matched and h_lat.concept_id and h_cjk.concept_id):
                return False
            if h_lat.concept_id == h_cjk.concept_id:
                return False
            if not (h_lat.canonical_label and h_cjk.canonical_label):
                return False
            n_lat = self.normalize(h_lat.canonical_label, attr_code=attr_code)
            n_cjk = self.normalize(h_cjk.canonical_label, attr_code=attr_code)
            return bool(n_lat and n_cjk.startswith(n_lat + " "))

        if hit_full.matched and hit_full.concept_id:
            if hit_lat.matched and hit_lat.concept_id and hit_lat.concept_id != hit_full.concept_id:
                is_same_syn = bool(hit_cjk.matched and hit_cjk.concept_id == hit_lat.concept_id)
                if is_same_syn and mode in ("synonym_only", "always"):
                    return hit_lat
                if mode == "always" or (category and category in always_cats):
                    if _cjk_is_sub_of_lat(hit_lat, hit_cjk):
                        return hit_cjk
                    return hit_lat
            return None

        if not strip_on_oov:
            return None

        if hit_lat.matched and hit_lat.concept_id:
            if _cjk_is_sub_of_lat(hit_lat, hit_cjk):
                return hit_cjk
            return hit_lat

        # When the stripped Latin phrase itself is OOV (e.g. a modifier + official name), find longest scoped Latin concept
        if brand_concept_id:
            norm_lat = self.normalize(lat_part, attr_code=attr_code)
            min_ascii = cpol.gloss_sub_match_min_ascii_len
            excl_keys = cpol.gloss_sub_match_exclude
            if norm_lat:
                suffix_cand: V4LexiconHit | None = None
                sub_cand: V4LexiconHit | None = None
                for nk, surf, scid in self.brand_scoped_series_surfaces(brand_concept_id, category=category):
                    if not nk or _HAS_CJK_CHAR_RE.search(nk) or len(nk) < min_ascii or nk in excl_keys:
                        continue
                    if norm_lat == nk or norm_lat.endswith(" " + nk):
                        res_cid, label = self._canonical_output_for(attr_code, scid)
                        suffix_cand = V4LexiconHit(True, res_cid, label, nk, "latin_gloss_suffix", raw_concept_id=scid, matched_surface=surf)
                        break
                    if sub_cand is None:
                        idx = norm_lat.find(nk)
                        if idx >= 0 and _ascii_boundary_ok(norm_lat, idx, idx + len(nk)):
                            res_cid, label = self._canonical_output_for(attr_code, scid)
                            sub_cand = V4LexiconHit(True, res_cid, label, nk, "latin_gloss_submatch", raw_concept_id=scid, matched_surface=surf)
                if suffix_cand is not None:
                    return suffix_cand
                if sub_cand is not None:
                    return sub_cand

        if hit_cjk.matched and hit_cjk.concept_id:
            return hit_cjk
        return None

    def scan_multi_concepts(
        self,
        attr_code: str,
        text: str,
        *,
        category: str | None = None,
        policy: Mapping[str, Any] | CompiledLexiconPolicy | None = None,
    ) -> list[V4LexiconHit]:
        """Scan free/structured text for all non-overlapping concepts of a multi-value attribute."""
        cpol = self._as_compiled_policy(policy, attr_code)
        hits_raw = self._scan_clause_concepts(
            attr_code,
            text,
            category=category,
            policy=cpol,
            max_hits=cpol.max_scan_hits,
        )
        out: list[V4LexiconHit] = []
        seen_cids: set[str] = set()
        for _start, _end, cid, surf in hits_raw:
            if cid in seen_cids:
                continue
            seen_cids.add(cid)
            res_cid, label = self._canonical_output_for(attr_code, cid)
            out.append(
                V4LexiconHit(
                    matched=True,
                    concept_id=res_cid,
                    canonical_label=label,
                    normalized_key=self.normalize(surf, attr_code=attr_code),
                    reason="multi_scan",
                    raw_concept_id=cid,
                    matched_surface=surf,
                )
            )
        return out

    # ------------------------------------------------------------------
    # Export non-series concepts as V4 vocabGroups (single source of truth)
    # ------------------------------------------------------------------

    def export_vocab_groups(
        self,
        *,
        exclude_attrs: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Project public lexicon concepts into V4 vocabGroups format without copying files on disk."""
        excl = exclude_attrs if exclude_attrs is not None else {"series", "category"}
        groups: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str, str]] = set()
        for cid in sorted(self.concepts.keys()):
            entry = self.concepts[cid]
            if entry.brand_scopes:
                continue
            for attr in entry.attributes:
                if attr in excl:
                    continue
                gkey = (attr, "", cid)
                if gkey in seen_keys:
                    continue
                seen_keys.add(gkey)
                aliases = [s for s in entry.surfaces if s != entry.canonical_label]
                groups.append(
                    {
                        "attrCode": attr,
                        "scopeKey": "",
                        "groupCode": cid,
                        "targetConceptId": cid,
                        "canonicalName": entry.canonical_label,
                        "status": "active",
                        "aliases": aliases,
                    }
                )
        return groups


_LEXICON_CACHE = OrderedDict()
_LEXICON_LOCK = RLock()


def load_v4_public_lexicon(
    configured_path: str | Path | None = None,
    *,
    base_dir: Path | None = None,
    verify_sha256: bool = True,
) -> V4PublicLexicon | None:
    """Load and process-cache a validated V4PublicLexicon from the configured directory."""
    resolved = resolve_lexicon_dir(configured_path, base_dir=base_dir)
    if resolved is None:
        return None
    if not (resolved / "concepts.json").is_file():
        raise V4LexiconError(f"Configured publicLexiconPath does not contain concepts.json: {resolved}")
    man = resolved / "manifest.json"
    sig = _file_sha256(man) if man.is_file() else _file_sha256(resolved / "concepts.json")
    ck = (str(resolved), sig, verify_sha256)
    with _LEXICON_LOCK:
        if ck not in _LEXICON_CACHE:
            _LEXICON_CACHE[ck] = V4PublicLexicon(resolved, verify_sha256=verify_sha256)
            if len(_LEXICON_CACHE) > 4:
                _LEXICON_CACHE.popitem(last=False)
        _LEXICON_CACHE.move_to_end(ck)
        return _LEXICON_CACHE[ck]
