"""Public concept lexicon v3 loader, validator, and scoped lookup engine.

Implements:
- Schema, uniqueness, conflict, cross-coarse-group, and parent-cycle validation on load.
- Series brand-scope rules (review risk #3):
  * Unique series (no cross-brand surface collision) export BOTH brand-scoped and global keys,
    so records with `gold.brand = MISSING` still resolve unique series.
  * Cross-brand colliding series ONLY export brand-scoped keys and require brand evidence.
  * Known conflicting brand scope never resolves another brand's exclusive series.
- Hardware color (`hardware_color`) mapped onto the 16 color coarse concepts.
- Open-value delegation to deterministic parsers (`parse_open_value`).
- Strict OOV / scope_mismatch / ambiguous_brand_required reporting.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from typing import Any

from tools.attr_eval.normalize import (
    ALL_OPEN_VALUE_ATTRS,
    NORMALIZATION_VERSION,
    normalize_format,
    parse_open_value,
)


class LexiconValidationError(ValueError):
    """Raised when a concept lexicon violates structural, uniqueness, or DAG invariants."""


@dataclass(frozen=True, slots=True)
class ConceptEntry:
    concept_id: str
    canonical_label: str
    attributes: tuple[str, ...]
    categories: tuple[str, ...]
    brand_concept_id: str | None
    coarse_group: str | None
    parent_concept_id: str | None
    granularity: str
    deprecated: bool = False


@dataclass(frozen=True, slots=True)
class ExpressionEntry:
    surface: str
    normalized_key: str
    concept_id: str
    attributes: tuple[str, ...]
    categories: tuple[str, ...]
    brand_concept_id: str | None
    relation_type: str
    rule_id: str


@dataclass(frozen=True, slots=True)
class LookupResult:
    matched: bool
    concept_id: str | None
    normalized_key: str
    reason: str  # "hit_concept" | "hit_open_value" | "oov" | "scope_mismatch" | "ambiguous_brand_required" | "invalid_open_value"
    relation_type: str | None = None
    rule_id: str | None = None
    is_open_value: bool = False


def compute_lexicon_content_sha256(raw_obj: dict[str, Any]) -> str:
    """Compute canonical content SHA-256 of a lexicon payload (excluding `content_sha256` itself)."""
    payload = {k: v for k, v in raw_obj.items() if k != "content_sha256"}
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ConceptLexicon:
    """Validated, immutable in-memory concept lexicon and lookup index."""

    def __init__(self, raw_data: dict[str, Any], *, verify_sha256: bool = True) -> None:
        if not isinstance(raw_data, dict):
            raise LexiconValidationError("Lexicon root must be a JSON object.")

        self.schema_version = str(raw_data.get("schema_version") or "").strip()
        if self.schema_version != "attr-lexicon-v3":
            raise LexiconValidationError(
                f"Unsupported lexicon schema_version={self.schema_version!r}; expected 'attr-lexicon-v3'."
            )
        self.lexicon_version = str(raw_data.get("lexicon_version") or "").strip()
        if not self.lexicon_version:
            raise LexiconValidationError("Lexicon missing required 'lexicon_version'.")
        self.normalization_version = str(raw_data.get("normalization_version") or NORMALIZATION_VERSION).strip()
        self.spec_commit = str(raw_data.get("spec_commit") or "").strip()
        self.computed_sha256 = compute_lexicon_content_sha256(raw_data)

        declared_sha = str(raw_data.get("content_sha256") or "").strip()
        if verify_sha256 and declared_sha and declared_sha != self.computed_sha256:
            raise LexiconValidationError(
                f"Lexicon content_sha256 mismatch: declared={declared_sha}, computed={self.computed_sha256}."
            )
        self.content_sha256 = declared_sha or self.computed_sha256

        self.attribute_rules: dict[str, dict[str, Any]] = dict(raw_data.get("attribute_rules") or {})
        self.category_attributes: dict[str, list[str]] = {
            str(k): [str(a) for a in v]
            for k, v in (raw_data.get("category_attributes") or {}).items()
        }
        self.vision_allowed_attributes: dict[str, set[str]] = {
            str(k): {str(a) for a in v}
            for k, v in (raw_data.get("vision_allowed_attributes") or {}).items()
        }

        self.concepts: dict[str, ConceptEntry] = {}
        self.expressions: list[ExpressionEntry] = []

        # Lookup indexes:
        # exact_index[(attr_code, category_scope, brand_scope, norm_key)] -> (concept_id, relation_type, rule_id)
        self._exact_index: dict[tuple[str, str, str | None, str], tuple[str, str, str]] = {}
        # unique_series_global[(attr_code, category_scope, norm_key)] -> (concept_id, owner_brand_id, relation_type, rule_id)
        self._unique_series_global: dict[tuple[str, str, str], tuple[str, str, str, str]] = {}
        # Track colliding brand-scoped keys so missing brand reports `ambiguous_brand_required`
        self._colliding_brand_keys: set[tuple[str, str, str]] = set()
        # Track all normalized keys known for an attribute (under any scope) to distinguish scope_mismatch vs pure OOV
        self._attr_any_scope_keys: dict[str, set[str]] = {}

        self._load_and_validate(raw_data)

    def _load_and_validate(self, raw_data: dict[str, Any]) -> None:
        errors: list[str] = []

        raw_concepts = raw_data.get("concepts")
        if not isinstance(raw_concepts, list) or not raw_concepts:
            raise LexiconValidationError("Lexicon 'concepts' must be a non-empty list.")

        for idx, item in enumerate(raw_concepts):
            if not isinstance(item, dict):
                errors.append(f"concepts[{idx}] is not an object")
                continue
            cid = str(item.get("concept_id") or "").strip()
            label = str(item.get("canonical_label") or "").strip()
            attrs = tuple(str(a).strip() for a in (item.get("attributes") or []) if str(a).strip())
            cats = tuple(str(c).strip() for c in (item.get("categories") or ["*"]) if str(c).strip())
            brand_cid = str(item["brand_concept_id"]).strip() if item.get("brand_concept_id") else None
            coarse = str(item["coarse_group"]).strip() if item.get("coarse_group") else None
            parent = str(item["parent_concept_id"]).strip() if item.get("parent_concept_id") else None
            granularity = str(item.get("granularity") or "exact").strip()
            deprecated = bool(item.get("deprecated", False))

            if not cid:
                errors.append(f"concepts[{idx}] missing concept_id")
                continue
            if cid in self.concepts:
                errors.append(f"Duplicate concept_id: {cid}")
                continue
            if not label:
                errors.append(f"Concept '{cid}' missing canonical_label")
            if not attrs:
                errors.append(f"Concept '{cid}' missing attributes")
            self.concepts[cid] = ConceptEntry(
                concept_id=cid,
                canonical_label=label,
                attributes=attrs,
                categories=cats or ("*",),
                brand_concept_id=brand_cid,
                coarse_group=coarse,
                parent_concept_id=parent,
                granularity=granularity,
                deprecated=deprecated,
            )

        # Validate concept parent/brand references & cycles
        for cid, entry in self.concepts.items():
            if entry.brand_concept_id and entry.brand_concept_id not in self.concepts:
                errors.append(f"Concept '{cid}' references unknown brand_concept_id '{entry.brand_concept_id}'")
            if entry.parent_concept_id:
                if entry.parent_concept_id not in self.concepts:
                    errors.append(f"Concept '{cid}' references unknown parent_concept_id '{entry.parent_concept_id}'")
                elif entry.parent_concept_id == cid:
                    errors.append(f"Self-parent cycle on concept '{cid}'")

        # Full parent-edge cycle detection (DFS)
        visit_state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
        for cid in self.concepts:
            if visit_state.get(cid, 0) != 0:
                continue
            cur: str | None = cid
            trail: list[str] = []
            while cur is not None and cur in self.concepts:
                st = visit_state.get(cur, 0)
                if st == 1:
                    errors.append(f"Parent hierarchy cycle detected: {' -> '.join(trail + [cur])}")
                    break
                if st == 2:
                    break
                visit_state[cur] = 1
                trail.append(cur)
                cur = self.concepts[cur].parent_concept_id
            for node in trail:
                visit_state[node] = 2

        # Build expression list: auto-index every non-deprecated concept's canonical_label + explicit expressions
        all_exprs: list[ExpressionEntry] = []
        for entry in self.concepts.values():
            if entry.deprecated:
                continue
            for attr in entry.attributes:
                nk = normalize_format(entry.canonical_label, attr_code=attr)
                if not nk:
                    errors.append(f"Concept '{entry.concept_id}' canonical_label normalizes to empty string")
                    continue
                all_exprs.append(
                    ExpressionEntry(
                        surface=entry.canonical_label,
                        normalized_key=nk,
                        concept_id=entry.concept_id,
                        attributes=(attr,),
                        categories=entry.categories,
                        brand_concept_id=entry.brand_concept_id,
                        relation_type="canonical",
                        rule_id="CANONICAL",
                    )
                )

        raw_exprs = raw_data.get("expressions") or []
        if not isinstance(raw_exprs, list):
            errors.append("Lexicon 'expressions' must be a list")
            raw_exprs = []

        for idx, item in enumerate(raw_exprs):
            if not isinstance(item, dict):
                errors.append(f"expressions[{idx}] is not an object")
                continue
            surface = str(item.get("surface") or "").strip()
            cid = str(item.get("concept_id") or "").strip()
            if cid not in self.concepts:
                errors.append(f"expressions[{idx}] targets unknown concept_id '{cid}'")
                continue
            concept = self.concepts[cid]
            if concept.deprecated:
                errors.append(f"expressions[{idx}] targets deprecated concept_id '{cid}'")
                continue
            attrs = tuple(str(a).strip() for a in (item.get("attributes") or concept.attributes) if str(a).strip())
            cats = tuple(str(c).strip() for c in (item.get("categories") or concept.categories) if str(c).strip())
            brand_cid = (
                str(item["brand_concept_id"]).strip()
                if "brand_concept_id" in item and item["brand_concept_id"] is not None
                else concept.brand_concept_id
            )
            if brand_cid and brand_cid not in self.concepts:
                errors.append(f"expressions[{idx}] references unknown brand_concept_id '{brand_cid}'")
                continue
            rel = str(item.get("relation_type") or "strict_synonym").strip()
            rule_id = str(item.get("rule_id") or "UNSPECIFIED").strip()
            if not surface:
                errors.append(f"expressions[{idx}] has empty surface")
                continue
            for attr in attrs:
                nk = normalize_format(surface, attr_code=attr)
                if not nk:
                    errors.append(f"expressions[{idx}] surface {surface!r} normalizes to empty")
                    continue
                all_exprs.append(
                    ExpressionEntry(
                        surface=surface,
                        normalized_key=nk,
                        concept_id=cid,
                        attributes=(attr,),
                        categories=cats or ("*",),
                        brand_concept_id=brand_cid,
                        relation_type=rel,
                        rule_id=rule_id,
                    )
                )

        self.expressions = all_exprs

        # Populate exact index and check conflicts (same lookup key -> different concept_id,
        # or wildcard vs specific category conflict with different concept_id).
        brand_scoped_series_map: dict[tuple[str, str, str], dict[str, tuple[str, str, str]]] = {}

        for ex in all_exprs:
            for attr in ex.attributes:
                self._attr_any_scope_keys.setdefault(attr, set()).add(ex.normalized_key)
                for cat in ex.categories:
                    k = (attr, cat, ex.brand_concept_id, ex.normalized_key)
                    existing = self._exact_index.get(k)
                    if existing is not None:
                        if existing[0] != ex.concept_id:
                            c1 = self.concepts[existing[0]]
                            c2 = self.concepts[ex.concept_id]
                            extra = ""
                            if c1.coarse_group != c2.coarse_group:
                                extra = f" (cross-coarse-group: {c1.coarse_group!r} vs {c2.coarse_group!r})"
                            errors.append(
                                f"Normalized key conflict for {k}: '{existing[0]}' vs '{ex.concept_id}'{extra}"
                            )
                        continue
                    self._exact_index[k] = (ex.concept_id, ex.relation_type, ex.rule_id)

                    if ex.brand_concept_id is not None and self._attr_exports_unique_global(attr):
                        skey = (attr, cat, ex.normalized_key)
                        brand_scoped_series_map.setdefault(skey, {})[ex.concept_id] = (
                            ex.brand_concept_id,
                            ex.relation_type,
                            ex.rule_id,
                        )

        # Also detect global-category '*' overlapping with specific category for different concepts under same brand scope
        for (attr, cat, brand_cid, nk), (cid, _, _) in self._exact_index.items():
            if cat == "*":
                continue
            star_hit = self._exact_index.get((attr, "*", brand_cid, nk))
            if star_hit is not None and star_hit[0] != cid:
                errors.append(
                    f"Category wildcard overlap conflict for {(attr, cat, brand_cid, nk)}: "
                    f"global '*' -> '{star_hit[0]}' vs specific '{cat}' -> '{cid}'"
                )

        # Detect explicit global (brand=None) overlapping with brand-scoped entry for same (attr, cat, nk)
        # unless separated intentionally; per redesign Section 2 line 33, global & brand overlap must be explicit!
        for (attr, cat, nk), cid_map in brand_scoped_series_map.items():
            global_hit = self._exact_index.get((attr, cat, None, nk))
            if global_hit is not None:
                # If global entry exists AND points to a different concept than brand entry, disallow ambiguous overlap
                other_cids = [c for c in cid_map if c != global_hit[0]]
                if other_cids:
                    errors.append(
                        f"Global vs brand-scoped overlap conflict for {(attr, cat, nk)}: "
                        f"global -> '{global_hit[0]}' vs brand-scoped -> {other_cids}"
                    )
                continue

            # Check cross-brand collision across all categories for this (attr, nk)
            all_cids_for_surface: set[str] = set()
            for (a2, _c2, nk2), cmap2 in brand_scoped_series_map.items():
                if a2 == attr and nk2 == nk:
                    all_cids_for_surface.update(cmap2.keys())

            if len(all_cids_for_surface) == 1:
                # Unique series across brands -> export global lookup key!
                only_cid = next(iter(cid_map.keys()))
                owner_brand, rel, rule_id = cid_map[only_cid]
                self._unique_series_global[(attr, cat, nk)] = (only_cid, owner_brand, rel, rule_id)
            else:
                # Cross-brand collision -> brand scope REQUIRED!
                self._colliding_brand_keys.add((attr, cat, nk))

        if errors:
            raise LexiconValidationError("Lexicon validation failed:\n- " + "\n- ".join(errors))

    def _attr_exports_unique_global(self, attr_code: str) -> bool:
        rule = self.attribute_rules.get(attr_code) or {}
        if "unique_series_export_global" in rule:
            return bool(rule["unique_series_export_global"])
        return attr_code == "series"

    def is_open_value_attr(self, attr_code: str) -> bool:
        rule = self.attribute_rules.get(attr_code) or {}
        if "value_mode" in rule:
            return str(rule["value_mode"]) == "open_value"
        return attr_code in ALL_OPEN_VALUE_ATTRS

    def open_value_key_prefix(self, attr_code: str) -> str:
        rule = self.attribute_rules.get(attr_code) or {}
        if "key_prefix" in rule and rule["key_prefix"] is not None:
            return str(rule["key_prefix"])
        return f"open:{attr_code}:"

    def is_ancestor(self, ancestor_id: str, descendant_id: str) -> bool:
        """Return True iff `ancestor_id` is a strict ancestor of `descendant_id` via parent edges."""
        if ancestor_id == descendant_id:
            return False
        cur = self.concepts.get(descendant_id)
        seen: set[str] = {descendant_id}
        while cur is not None and cur.parent_concept_id:
            pid = cur.parent_concept_id
            if pid == ancestor_id:
                return True
            if pid in seen:
                break
            seen.add(pid)
            cur = self.concepts.get(pid)
        return False

    def are_hierarchically_related(self, c1: str, c2: str) -> bool:
        return self.is_ancestor(c1, c2) or self.is_ancestor(c2, c1)

    def get_category_label(self, category_concept_id: str) -> str:
        c = self.concepts.get(category_concept_id)
        return c.canonical_label if c is not None else category_concept_id

    def target_category_ids(self) -> set[str]:
        out: set[str] = set()
        for cid, entry in self.concepts.items():
            if "category" in entry.attributes and not entry.deprecated:
                if entry.coarse_group != "non_target" and entry.canonical_label != "非主品类":
                    out.add(cid)
        return out

    def non_target_category_id(self) -> str:
        for cid, entry in self.concepts.items():
            if "category" in entry.attributes and not entry.deprecated:
                if entry.coarse_group == "non_target" or entry.canonical_label == "非主品类":
                    return cid
        return "cat:non_target"

    def lookup(
        self,
        attr_code: str,
        raw_value: str | int | float,
        *,
        category: str | None = None,
        brand_concept_id: str | None = None,
    ) -> LookupResult:
        """Resolve a non-empty, non-sentinel prediction string into a concept_id or open-value key.

        Lookup order for closed concepts:
        1. Brand-scoped exact `(attr, cat, brand, nk)` then `(attr, "*", brand, nk)` (when `brand_concept_id` known).
        2. Global unscoped `(attr, cat, None, nk)` then `(attr, "*", None, nk)`.
        3. Unique-series global export `(attr, cat, nk)` then `(attr, "*", nk)` — ONLY when
           `brand_concept_id` is None OR equals the series's owning brand (conflicting known brand
           returns `scope_mismatch`).
        4. If key exists for a colliding cross-brand series and `brand_concept_id` is None -> `ambiguous_brand_required`.
        5. If key exists for `attr_code` under a different category/brand scope -> `scope_mismatch`.
        6. Otherwise -> `oov`.
        """
        norm = normalize_format(raw_value, attr_code=attr_code)

        # Open-value attributes use deterministic public parsing rules
        if self.is_open_value_attr(attr_code):
            res = parse_open_value(
                attr_code,
                raw_value,
                key_prefix=self.open_value_key_prefix(attr_code),
            )
            if res.ok and res.canonical_key is not None:
                return LookupResult(
                    matched=True,
                    concept_id=res.canonical_key,
                    normalized_key=norm,
                    reason="hit_open_value",
                    relation_type="open_value_parser",
                    rule_id=f"OPEN-{attr_code.upper()}",
                    is_open_value=True,
                )
            return LookupResult(
                matched=False,
                concept_id=None,
                normalized_key=norm,
                reason="invalid_open_value",
                is_open_value=True,
            )

        if not norm:
            return LookupResult(matched=False, concept_id=None, normalized_key="", reason="oov")

        # Category scopes to probe: specific category label/id first, then wildcard "*"
        cat_candidates: list[str] = []
        if category:
            cat_candidates.append(category)
            # Also support matching by canonical label if category passed as concept_id
            cat_entry = self.concepts.get(category)
            if cat_entry is not None and cat_entry.canonical_label != category:
                cat_candidates.append(cat_entry.canonical_label)
        cat_candidates.append("*")

        # 1. Brand-scoped exact match
        if brand_concept_id is not None:
            for cscope in cat_candidates:
                hit = self._exact_index.get((attr_code, cscope, brand_concept_id, norm))
                if hit is not None:
                    return LookupResult(
                        matched=True,
                        concept_id=hit[0],
                        normalized_key=norm,
                        reason="hit_concept",
                        relation_type=hit[1],
                        rule_id=hit[2],
                    )

        # 2. Explicit global unscoped match (brand=None)
        for cscope in cat_candidates:
            hit = self._exact_index.get((attr_code, cscope, None, norm))
            if hit is not None:
                return LookupResult(
                    matched=True,
                    concept_id=hit[0],
                    normalized_key=norm,
                    reason="hit_concept",
                    relation_type=hit[1],
                    rule_id=hit[2],
                )

        # 3. Unique-series global export (review risk #3)
        for cscope in cat_candidates:
            uhit = self._unique_series_global.get((attr_code, cscope, norm))
            if uhit is not None:
                cid, owner_brand, rel, rule_id = uhit
                if brand_concept_id is None or brand_concept_id == owner_brand:
                    return LookupResult(
                        matched=True,
                        concept_id=cid,
                        normalized_key=norm,
                        reason="hit_concept",
                        relation_type=rel,
                        rule_id=rule_id,
                    )
                # Explicit conflicting brand scope cannot hit another brand's exclusive series
                return LookupResult(
                    matched=False,
                    concept_id=None,
                    normalized_key=norm,
                    reason="scope_mismatch",
                )

        # 4. Colliding cross-brand series without brand evidence
        if brand_concept_id is None:
            for cscope in cat_candidates:
                if (attr_code, cscope, norm) in self._colliding_brand_keys:
                    return LookupResult(
                        matched=False,
                        concept_id=None,
                        normalized_key=norm,
                        reason="ambiguous_brand_required",
                    )

        # 5. Known under another category/brand scope vs genuine OOV
        if norm in self._attr_any_scope_keys.get(attr_code, set()):
            return LookupResult(
                matched=False,
                concept_id=None,
                normalized_key=norm,
                reason="scope_mismatch",
            )

        return LookupResult(
            matched=False,
            concept_id=None,
            normalized_key=norm,
            reason="oov",
        )


def load_lexicon(path: str | Path, *, verify_sha256: bool = True) -> ConceptLexicon:
    p = Path(path).expanduser().resolve()
    raw = json.loads(p.read_text(encoding="utf-8"))
    return ConceptLexicon(raw, verify_sha256=verify_sha256)
