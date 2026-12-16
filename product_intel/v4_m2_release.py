"""Versioned M2 release loader, validator, and compile-time indexer (CPU-only).

Supports:
- Loading frozen M2 release snapshots (file path or dict) bound to an explicit
  public lexicon directory (3.0.7, 3.0.8, or 3.0.9) with full manifest SHA-256 verification.
- Loading and strictly validating concept equivalence tables (inline or external
  JSON file with optional SHA-256 verification), rejecting:
    * unknown target concept IDs
    * cross-attribute merges
    * cross-brand merges
    * hierarchy collapse (ancestor <-> descendant)
    * multi-target conflicts for the same old ID
    * self-loops and multi-hop cycles
- Validating and indexing single-hop approved rules (official / synonym / nickname)
  by `(attr_code, alias_scope_key, normalized_surface)` with condition narrowing
  (`applicableCategories`, `allowedFields`) and first-char scan indexes.
- Deterministic natural-key JSON encoding and full SHA-256 `group_code` generation.

Zero hardcoded domain vocabulary: all concepts, scopes, equivalences, and rules
come strictly from the public lexicon and release snapshot.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Mapping

from types import MappingProxyType
from product_intel.v4_lexicon import V4ConceptEntry, V4PublicLexicon, resolve_lexicon_dir, load_v4_public_lexicon

KEY_ENCODING_VERSION = "v4_m2_key.v1"
RELEASE_SCHEMA_VERSION = "v4_m2_release.v1"
VALID_RULE_KINDS = frozenset({"official", "synonym", "nickname"})


class V4M2ReleaseError(ValueError):
    """Raised when an M2 release snapshot, equivalence table, or rule set fails validation."""


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_json(obj: Any) -> str:
    return _sha256_bytes(_canonical_json(obj).encode("utf-8"))


def format_scope_key(ordered_parents: list[tuple[str, str]] | tuple[tuple[str, str], ...]) -> str:
    """Format ordered `(parent_attr_code, parent_id)` pairs into a stable SQL `scope_key`."""
    if not ordered_parents:
        return ""
    return "|".join(f"{k}:{v}" for k, v in ordered_parents if k and v)


def build_natural_key_and_group_code(
    *,
    attr_code: str,
    ordered_parents: list[tuple[str, str]] | tuple[tuple[str, str], ...],
    value_type: str,
    canonical_payload: Any,
) -> tuple[str, str]:
    """Encode deterministic natural key `[attr_code, ordered_parents, value_type, payload]` and SHA-256 group_code."""
    norm_parents = [[str(k), str(v)] for k, v in ordered_parents if str(k) and str(v)]
    key_obj = [str(attr_code), norm_parents, str(value_type), canonical_payload]
    natural_key_json = _canonical_json(key_obj)
    group_code = hashlib.sha256(natural_key_json.encode("utf-8")).hexdigest()
    return natural_key_json, group_code


@dataclass(frozen=True, slots=True)
class CompiledApprovedRule:
    rule_id: str
    attr_code: str
    surface: str
    normalized_surface: str
    rule_kind: str
    brand_scope: str
    alias_scope_key: str
    target_concept_id: str
    target_canonical_name: str
    target_group_scope_key: str
    target_ordered_parents: tuple[tuple[str, str], ...]
    applicable_categories: frozenset[str]
    allowed_fields: frozenset[str]
    provenance: str
    approved_batch_id: str | None


@dataclass(frozen=True, slots=True)
class CompiledDeclaredGroup:
    attr_code: str
    scope_key: str
    ordered_parents: tuple[tuple[str, str], ...]
    natural_key_json: str
    group_code: str
    value_type: str
    target_concept_id: str | None
    canonical_name: str
    status: str = "active"


@dataclass(frozen=True, slots=True)
class CompiledM2Release:
    release_id: str
    parent_release_id: str | None
    key_encoding_version: str
    lexicon: V4PublicLexicon
    lexicon_version: str
    lexicon_manifest_sha256: str
    equivalence_table_sha256: str
    equivalence_map: Mapping[str, str]
    approved_batch_id: str | None
    release_digest: str
    raw_snapshot: Mapping[str, Any]
    rules_by_key: Mapping[tuple[str, str, str], CompiledApprovedRule]
    rules_by_attr_brand: Mapping[tuple[str, str], tuple[CompiledApprovedRule, ...]]
    rules_first_char_index: Mapping[tuple[str, str], Mapping[str, tuple[tuple[int, CompiledApprovedRule], ...]]]
    declared_groups: tuple[CompiledDeclaredGroup, ...]
    protected_feature_res: Mapping[str, tuple[re.Pattern[str], ...]]
    profile_concepts_by_id: Mapping[str, V4ConceptEntry]
    profile_rule_surfaces: frozenset[tuple[str, str]]
    brand_only_allowed_brands: Mapping[tuple[str, str], frozenset[str]] = None  # type: ignore[assignment]
    brand_only_surfaces_by_concept: Mapping[tuple[str, str], frozenset[str]] = None  # type: ignore[assignment]
    declared_group_keys: frozenset[tuple[str, str, str]] = frozenset()
    allowed_equivalence_exceptions: tuple[tuple[str, str], ...] = ()
    cross_attr_collisions: tuple[Mapping[str, Any], ...] = ()
    r65_rule_sha256: str | None = None
    visual_binding: tuple[str, str] | None = None

    def resolve_concept(self, concept_id: str | None) -> V4ConceptEntry | None:
        rep = self.resolve_representative_concept_id(concept_id)
        return (self.lexicon.concepts.get(rep) or self.profile_concepts_by_id.get(rep)) if rep else None

    def resolve_representative_concept_id(self, concept_id: str | None) -> str | None:
        if not concept_id:
            return None
        cid = str(concept_id).strip()
        if not cid:
            return None
        return self.equivalence_map.get(cid, cid)

    def is_surface_brand_only(self, attr_code: str, normalized_surface: str) -> bool:
        if not normalized_surface or not self.brand_only_allowed_brands:
            return False
        return (attr_code, normalized_surface) in self.brand_only_allowed_brands

    def brand_only_brands_for(self, attr_code: str, normalized_surface: str) -> frozenset[str]:
        if not normalized_surface or not self.brand_only_allowed_brands:
            return frozenset()
        return self.brand_only_allowed_brands.get((attr_code, normalized_surface), frozenset())

    def is_declared_group(self, attr_code: str, scope_key: str, group_code: str) -> bool:
        return (attr_code, scope_key, group_code) in self.declared_group_keys

    def lookup_approved_rule(
        self,
        attr_code: str,
        alias_scope_key: str,
        normalized_surface: str,
    ) -> CompiledApprovedRule | None:
        return self.rules_by_key.get((attr_code, alias_scope_key, normalized_surface))

    @staticmethod
    def rule_matches_context(
        rule: CompiledApprovedRule,
        *,
        category: str,
        source_field: str,
    ) -> bool:
        if rule.applicable_categories and category not in rule.applicable_categories:
            return False
        if rule.allowed_fields and source_field:
            if source_field not in rule.allowed_fields:
                # Also allow nested leaf match if parent prefix is allowed (e.g. "properties_map.X")
                parent_prefix = source_field.split(".", 1)[0] if "." in source_field else ""
                if not parent_prefix or parent_prefix not in rule.allowed_fields:
                    return False
        elif rule.allowed_fields and not source_field:
            return False
        return True

    def is_narrowed_blocked_surface(
        self,
        attr_code: str,
        alias_scope_key: str,
        normalized_surface: str,
        *,
        category: str,
        source_field: str,
    ) -> bool:
        """Return True iff an approved rule occupies this alias key but narrows out this item's context."""
        rule = self.rules_by_key.get((attr_code, alias_scope_key, normalized_surface))
        if rule is None:
            return False
        return not self.rule_matches_context(rule, category=category, source_field=source_field)


def _extract_raw_equivalence_pairs(raw_obj: Any) -> list[tuple[str, str]]:
    """Parse flexible equivalence table JSON shapes into raw `(old_id, rep_id)` pairs."""
    pairs: list[tuple[str, str]] = []
    if raw_obj is None:
        return pairs
    if isinstance(raw_obj, Mapping):
        # Check known wrapper keys first
        for wrap_key in ("equivalence_map", "equivalenceTable", "equivalence_table", "id_mappings", "mappings"):
            if wrap_key in raw_obj and isinstance(raw_obj[wrap_key], Mapping):
                for k, v in raw_obj[wrap_key].items():
                    ks = str(k or "").strip()
                    vs = str(v or "").strip()
                    if ks or vs:
                        pairs.append((ks, vs))
                return pairs
        if "pairs" in raw_obj and isinstance(raw_obj["pairs"], list):
            for entry in raw_obj["pairs"]:
                if isinstance(entry, Mapping):
                    old_id = str(
                        entry.get("old_id")
                        or entry.get("oldId")
                        or entry.get("from")
                        or entry.get("alias_id")
                        or entry.get("source_id")
                        or ""
                    ).strip()
                    rep_id = str(
                        entry.get("rep_id")
                        or entry.get("repId")
                        or entry.get("representative_id")
                        or entry.get("to")
                        or entry.get("target_id")
                        or ""
                    ).strip()
                    if old_id or rep_id:
                        pairs.append((old_id, rep_id))
                elif isinstance(entry, (list, tuple)) and len(entry) == 2:
                    pairs.append((str(entry[0] or "").strip(), str(entry[1] or "").strip()))
            return pairs
        if "groups" in raw_obj and isinstance(raw_obj["groups"], list):
            for grp in raw_obj["groups"]:
                if isinstance(grp, Mapping):
                    rep = str(
                        grp.get("primary_id")
                        or grp.get("primaryId")
                        or grp.get("representative_id")
                        or grp.get("rep_id")
                        or grp.get("canonical_id")
                        or ""
                    ).strip()
                    members = grp.get("member_ids") or grp.get("members") or grp.get("aliases") or []
                    for m in members:
                        ms = str(m or "").strip()
                        if ms and ms != rep:
                            pairs.append((ms, rep))
                elif isinstance(grp, (list, tuple)) and len(grp) >= 2:
                    rep = str(grp[0] or "").strip()
                    for m in grp[1:]:
                        ms = str(m or "").strip()
                        if ms:
                            pairs.append((ms, rep))
            return pairs
        # Flat dict: {old_id: rep_id}
        for k, v in raw_obj.items():
            if isinstance(v, str):
                pairs.append((str(k).strip(), v.strip()))
            elif isinstance(v, (list, tuple)):
                # Reject multi-target list explicitly
                for elem in v:
                    pairs.append((str(k).strip(), str(elem or "").strip()))
            else:
                raise V4M2ReleaseError(f"Unsupported equivalence value for '{k}': {type(v).__name__}")
        return pairs
    if isinstance(raw_obj, list):
        for entry in raw_obj:
            if isinstance(entry, Mapping):
                old_id = str(entry.get("old_id") or entry.get("from") or entry.get("oldId") or "").strip()
                rep_id = str(entry.get("rep_id") or entry.get("to") or entry.get("repId") or "").strip()
                pairs.append((old_id, rep_id))
            elif isinstance(entry, (list, tuple)) and len(entry) == 2:
                pairs.append((str(entry[0] or "").strip(), str(entry[1] or "").strip()))
            else:
                raise V4M2ReleaseError(f"Invalid equivalence list entry: {entry!r}")
        return pairs
    raise V4M2ReleaseError(f"Unsupported equivalence table type: {type(raw_obj).__name__}")


def compile_and_validate_equivalence_table(
    raw_pairs: list[tuple[str, str]],
    *,
    lexicon: V4PublicLexicon,
    allowed_hierarchy_exceptions: frozenset[frozenset[str]] = frozenset(),
) -> dict[str, str]:
    """Compile and strictly validate concept equivalence pairs against `lexicon`.

    Rejects:
    - empty old/target IDs
    - self-loops and cycles (of any length)
    - multi-target conflicts for the same old_id
    - unknown target concept IDs
    - cross-attribute merges
    - cross-brand merges
    - hierarchy collapse (ancestor <-> descendant)
    """
    direct_map: dict[str, str] = {}
    for old_id, rep_id in raw_pairs:
        if old_id.startswith("pconcept_") or rep_id.startswith("pconcept_"):
            raise V4M2ReleaseError("Profile concepts cannot participate in equivalence.")
        if not old_id or not rep_id:
            raise V4M2ReleaseError(f"Equivalence entry has empty concept ID: ({old_id!r}, {rep_id!r})")
        if old_id == rep_id:
            raise V4M2ReleaseError(f"Equivalence cycle (self-loop) rejected for concept '{old_id}'.")
        prev = direct_map.get(old_id)
        if prev is not None and prev != rep_id:
            raise V4M2ReleaseError(
                f"Equivalence multi-target conflict for '{old_id}': '{prev}' vs '{rep_id}'."
            )
        direct_map[old_id] = rep_id

    # Cycle detection & chain flattening
    resolved: dict[str, str] = {}
    for start in list(direct_map.keys()):
        visited: list[str] = [start]
        visited_set: set[str] = {start}
        cur = start
        while cur in direct_map:
            nxt = direct_map[cur]
            if nxt in visited_set:
                cycle_str = " -> ".join(visited + [nxt])
                raise V4M2ReleaseError(f"Equivalence cycle rejected: {cycle_str}")
            visited.append(nxt)
            visited_set.add(nxt)
            cur = nxt
        resolved[start] = cur

    # Validate semantic invariants against lexicon concepts
    retired_cids = getattr(lexicon, "retired_concept_ids", frozenset()) or frozenset()
    for old_id, rep_id in resolved.items():
        if old_id in retired_cids:
            raise V4M2ReleaseError(
                f"Equivalence source concept '{old_id}' is a retired concept in lexicon {lexicon.version}."
            )
        if rep_id in retired_cids:
            raise V4M2ReleaseError(
                f"Equivalence target concept '{rep_id}' (from '{old_id}') is a retired concept in lexicon {lexicon.version}."
            )
        rep_ent = lexicon.concepts.get(rep_id)
        if rep_ent is None:
            raise V4M2ReleaseError(
                f"Equivalence target concept '{rep_id}' (from '{old_id}') does not exist in lexicon {lexicon.version}."
            )
        old_ent = lexicon.concepts.get(old_id)
        if old_ent is not None:
            # 1. Hierarchy collapse check first (ancestor <-> descendant)
            if (
                frozenset((old_id, rep_id)) not in allowed_hierarchy_exceptions
                and lexicon.are_hierarchically_related(old_id, rep_id)
            ):
                raise V4M2ReleaseError(
                    f"Equivalence hierarchy collapse rejected: '{old_id}' and '{rep_id}' are ancestor/descendant."
                )
            # 2. Cross-attribute check
            old_attrs = set(old_ent.attributes)
            rep_attrs = set(rep_ent.attributes)
            if not old_attrs or old_attrs != rep_attrs:
                raise V4M2ReleaseError(
                    f"Equivalence cross-attribute merge rejected: '{old_id}' attrs={sorted(old_attrs)} "
                    f"vs '{rep_id}' attrs={sorted(rep_attrs)}."
                )
            # 3. Cross-brand check (compare brand_scopes after resolving brand equivalences if any)
            old_brands = frozenset(resolved.get(b, b) for b in old_ent.brand_scopes)
            rep_brands = frozenset(resolved.get(b, b) for b in rep_ent.brand_scopes)
            if old_brands != rep_brands:
                raise V4M2ReleaseError(
                    f"Equivalence cross-brand merge rejected: '{old_id}' brand_scopes={sorted(old_brands)} "
                    f"vs '{rep_id}' brand_scopes={sorted(rep_brands)}."
                )

    return resolved


def _validate_profile_parent_dag(profile: Any) -> dict[str, tuple[str, ...]]:
    """Extract per-attribute `scopeAttrCodes` from a compiled V4 profile and verify acyclicity."""
    scope_map: dict[str, tuple[str, ...]] = {}
    if profile is None:
        return scope_map

    branches = getattr(profile, "branches_by_category", None)
    if not isinstance(branches, Mapping):
        return scope_map

    for branch in branches.values():
        eff_attrs = getattr(branch, "effective_attrs", ()) or ()
        adj: dict[str, list[str]] = {}
        for attr in eff_attrs:
            code = str(attr.get("code") or "").strip()
            if not code:
                continue
            scopes = tuple(str(s).strip() for s in (attr.get("scopeAttrCodes") or []) if str(s).strip())
            adj[code] = list(scopes)
            if scopes:
                scope_map[code] = scopes
            elif code not in scope_map:
                scope_map[code] = ()

        # 3-color DFS cycle detection per branch
        color: dict[str, int] = {}

        def _dfs(node: str, path: list[str]) -> None:
            color[node] = 1
            for parent in adj.get(node, ()):
                st = color.get(parent, 0)
                if st == 1:
                    raise V4M2ReleaseError(
                        f"Cyclic scopeAttrCodes parent dependency detected: {' -> '.join(path + [parent])}"
                    )
                if st == 0 and parent in adj:
                    _dfs(parent, path + [parent])
            color[node] = 2

        for code in adj:
            if color.get(code, 0) == 0:
                _dfs(code, [code])

    return scope_map


def _resolve_relative_path(raw_path: str | Path, *, base_dir: Path | None) -> Path:
    p = Path(raw_path).expanduser()
    if p.is_absolute():
        return p.resolve()
    if base_dir is not None:
        cand = (base_dir / p).resolve()
        if cand.exists():
            return cand
    repo_root = Path(__file__).resolve().parent.parent
    cand_repo = (repo_root / p).resolve()
    if cand_repo.exists():
        return cand_repo
    return (base_dir / p).resolve() if base_dir is not None else p.resolve()


def series_blocked(lex, value, brand):
    if not lex.has_r65:
        return False
    from .v4_review_miner import _is_numeric_size_or_model_shape

    norm = lex.normalize(value, attr_code="series")
    shapes = tuple((ac, r.validation_regex) for ac, r in lex.open_value_rules.items() if r.eval_bucket == "A4")
    return (
        lex.is_placeholder(value)
        or lex.is_r65_non_series(value, brand_concept_id=brand)[0]
        or lex.lookup("brand", value).matched
        or bool(_is_numeric_size_or_model_shape(norm, "", shapes))
    )


def profile_concept_entry(pc, lex, profile, eq):
    from .v4_grouping import _attr_granularity

    cid, ac = pc["conceptId"], pc["attrCode"]
    name, brand = pc["canonicalName"], pc.get("brandScope") or ""
    norm = lex.normalize(name, attr_code=ac)
    cats = tuple(pc.get("applicableCategories") or ())
    if not cid.startswith("pconcept_") or not norm or pc.get("normalizedCanonicalName", norm) != norm:
        raise V4M2ReleaseError("Invalid profile concept identity.")
    if ac in ("category", "brand", "color") or ac in lex.open_value_rules or not cats:
        raise V4M2ReleaseError("disallowed_new_concept_attr")
    if profile:
        for cat in cats:
            branch = profile.branches_by_category.get(cat)
            attr = branch.effective_attrs_by_code.get(ac) if branch else None
            if not attr or pc.get("granularity") != _attr_granularity(attr):
                raise V4M2ReleaseError("Invalid profile concept attribute, category or granularity.")
            if "brand" in attr.get("scopeAttrCodes", []) and not brand:
                raise V4M2ReleaseError("Missing profile concept brand.")
    elif not any(ac in e.attributes for e in lex.concepts.values()):
        raise V4M2ReleaseError("disallowed_new_concept_attr")
    if ac == "series" and not brand:
        raise V4M2ReleaseError("Missing profile concept brand.")
    if brand and (
        brand not in lex.concepts or "brand" not in lex.concepts[brand].attributes or eq.get(brand, brand) != brand
    ):
        raise V4M2ReleaseError("Invalid profile concept brand.")
    for rc in lex.retired_surface_index.get((ac, norm), ()):
        scopes = rc.get("brand_scope") or []
        if not scopes or not brand or brand in {eq.get(b, b) for b in scopes}:
            raise V4M2ReleaseError("retired_concept_resurrection_blocked: " + _canonical_json(dict(rc)))
    for ent in lex.concepts.values():
        if ac not in ent.attributes or (
            brand and ent.brand_scopes and brand not in {eq.get(b, b) for b in ent.brand_scopes}
        ):
            continue
        if any(lex.normalize(s, attr_code=ac) == norm for s in (ent.canonical_label, *ent.surfaces)):
            raise V4M2ReleaseError("duplicate_concept_exists: " + ent.concept_id)
    if ac == "series" and series_blocked(lex, name, brand):
        raise V4M2ReleaseError("r65_non_series_blocked")
    return V4ConceptEntry(
        cid, name, (ac,), cats, (brand,) if brand else (), bool(brand), False, None, None, (), None, (), (name,)
    )


def compile_m2_release(
    release_doc: Mapping[str, Any],
    *,
    lexicon: V4PublicLexicon | None = None,
    base_dir: str | Path | None = None,
    profile: Any = None,
) -> CompiledM2Release:
    """Compile and strictly validate an M2 release snapshot dict into a frozen `CompiledM2Release`."""
    if not isinstance(release_doc, Mapping):
        raise V4M2ReleaseError("M2 release snapshot must be a JSON object.")

    base_path = Path(base_dir).expanduser().resolve() if base_dir is not None else None
    release_id = str(release_doc.get("releaseId") or release_doc.get("release_id") or "").strip()
    if not release_id:
        raise V4M2ReleaseError("M2 release snapshot is missing required 'releaseId'.")

    parent_release_id = str(
        release_doc.get("parentReleaseId") or release_doc.get("parent_release_id") or ""
    ).strip() or None
    key_encoding_version = str(
        release_doc.get("keyEncodingVersion") or release_doc.get("key_encoding_version") or KEY_ENCODING_VERSION
    ).strip()
    approved_batch_id = str(
        release_doc.get("approvedBatchId") or release_doc.get("approved_batch_id") or ""
    ).strip() or None

    # 1. Load or bind explicit read-only lexicon and verify manifest SHA-256
    lex_dir_raw = release_doc.get("lexiconDir") or release_doc.get("lexicon_dir")
    if lexicon is None:
        if lex_dir_raw:
            resolved_lex_dir = _resolve_relative_path(str(lex_dir_raw), base_dir=base_path)
            lex = load_v4_public_lexicon(resolved_lex_dir, verify_sha256=True)
        elif profile is not None and getattr(profile, "lexicon", None) is not None:
            lex = profile.lexicon
        else:
            default_lex = resolve_lexicon_dir("docs/attr-vocab/v3", base_dir=base_path)
            if default_lex is None:
                raise V4M2ReleaseError(f"Release '{release_id}' has no lexiconDir and default public lexicon was not found.")
            lex = V4PublicLexicon(default_lex, verify_sha256=True)
    else:
        lex = lexicon

    exp_lex_ver = str(release_doc.get("lexiconVersion") or release_doc.get("lexicon_version") or "").strip()
    if exp_lex_ver and lex.version != exp_lex_ver:
        raise V4M2ReleaseError(
            f"Lexicon version mismatch in release '{release_id}': expected {exp_lex_ver!r}, got {lex.version!r}."
        )
    exp_manifest_sha = str(
        release_doc.get("lexiconManifestSha256") or release_doc.get("lexicon_manifest_sha256") or ""
    ).strip()
    if exp_manifest_sha and lex.manifest_sha256 != exp_manifest_sha:
        raise V4M2ReleaseError(
            f"Lexicon manifest SHA-256 mismatch in release '{release_id}': "
            f"expected {exp_manifest_sha}, got {lex.manifest_sha256}."
        )
    exp_r65_sha = str(
        release_doc.get("r65RuleSha256") or release_doc.get("r6_5_rule_sha256") or ""
    ).strip()
    if exp_r65_sha and (lex.r65_rule_sha256 or "") != exp_r65_sha:
        raise V4M2ReleaseError(
            f"Lexicon R6.5 rule SHA-256 mismatch in release '{release_id}': "
            f"expected {exp_r65_sha}, got {lex.r65_rule_sha256!r}."
        )
    retired_cids = getattr(lex, "retired_concept_ids", frozenset()) or frozenset()

    # 2. Load & validate equivalence table (lexicon id_mappings + release inline/external equivalence table)
    raw_eq_pairs: list[tuple[str, str]] = []
    # Include lexicon's own id_mappings first (e.g. retired IDs in manifest.json / concepts.json)
    for k, v in (getattr(lex, "id_mappings", None) or {}).items():
        ks = str(k or "").strip()
        vs = str(v or "").strip()
        if ks and vs and ks != vs:
            raw_eq_pairs.append((ks, vs))

    eq_path_raw = release_doc.get("equivalenceTablePath") or release_doc.get("equivalence_table_path")
    eq_sha_exp = str(
        release_doc.get("equivalenceTableSha256") or release_doc.get("equivalence_table_sha256") or ""
    ).strip()
    eq_inline = release_doc.get("equivalenceTable")
    if eq_inline is None:
        eq_inline = release_doc.get("equivalence_table")

    eq_file_sha: str | None = None
    if eq_path_raw:
        eq_path = _resolve_relative_path(str(eq_path_raw), base_dir=base_path)
        if not eq_path.is_file():
            raise V4M2ReleaseError(f"Equivalence table file not found: {eq_path}")
        raw_bytes = eq_path.read_bytes()
        eq_file_sha = _sha256_bytes(raw_bytes)
        if eq_sha_exp and eq_file_sha != eq_sha_exp:
            raise V4M2ReleaseError(
                f"Equivalence table SHA-256 mismatch for {eq_path}: expected {eq_sha_exp}, got {eq_file_sha}."
            )
        eq_file_obj = json.loads(raw_bytes.decode("utf-8"))
        raw_eq_pairs.extend(_extract_raw_equivalence_pairs(eq_file_obj))

    eq_inline_sha_exp = str(
        release_doc.get("equivalenceTableInlineSha256") or release_doc.get("equivalence_table_inline_sha256") or ""
    ).strip()
    if eq_inline is not None:
        inline_sha = _sha256_json(eq_inline)
        if eq_inline_sha_exp and inline_sha != eq_inline_sha_exp:
            raise V4M2ReleaseError(
                f"Inline equivalence table SHA-256 mismatch: expected {eq_inline_sha_exp}, got {inline_sha}."
            )
        if eq_sha_exp and eq_file_sha is None and not eq_inline_sha_exp and inline_sha != eq_sha_exp:
            raise V4M2ReleaseError(
                f"Inline equivalence table SHA-256 mismatch: expected {eq_sha_exp}, got {inline_sha}."
            )
        raw_eq_pairs.extend(_extract_raw_equivalence_pairs(eq_inline))

    raw_hier_exc = (
        release_doc.get("allowedEquivalenceExceptions")
        or release_doc.get("allowed_equivalence_exceptions")
        or []
    )
    allowed_hier_exc: set[frozenset[str]] = set()
    if isinstance(raw_hier_exc, list):
        for pair in raw_hier_exc:
            if isinstance(pair, (list, tuple)) and len(pair) == 2:
                a_s, b_s = str(pair[0] or "").strip(), str(pair[1] or "").strip()
                if a_s and b_s and a_s != b_s:
                    allowed_hier_exc.add(frozenset((a_s, b_s)))

    equivalence_map = compile_and_validate_equivalence_table(
        raw_eq_pairs,
        lexicon=lex,
        allowed_hierarchy_exceptions=frozenset(allowed_hier_exc),
    )
    eq_map_inline_sha = _sha256_json(equivalence_map)
    equivalence_table_sha256 = eq_file_sha or (eq_sha_exp if eq_inline_sha_exp else eq_map_inline_sha)

    # 3. Validate parent dependency DAG if profile is supplied
    profile_scope_map = _validate_profile_parent_dag(profile)

    concepts = {}
    definitions = {}
    names = set()
    for pc in release_doc.get("profileConcepts") or ():
        ent = profile_concept_entry(pc, lex, profile, equivalence_map)
        key = (pc["attrCode"], pc.get("brandScope") or "", lex.normalize(ent.canonical_label, attr_code=pc["attrCode"]))
        if key in names or ent.concept_id in concepts:
            raise V4M2ReleaseError("duplicate_concept_exists")
        names.add(key)
        concepts[ent.concept_id] = ent
        definitions[ent.concept_id] = dict(pc)

    # 4. Validate & compile approved rules
    raw_rules = release_doc.get("approvedRules")
    if raw_rules is None:
        raw_rules = release_doc.get("approved_rules") or []
    if not isinstance(raw_rules, list):
        raise V4M2ReleaseError("'approvedRules' must be a JSON list.")

    rules_by_key: dict[tuple[str, str, str], CompiledApprovedRule] = {}
    rules_by_attr_brand_mut: dict[tuple[str, str], list[CompiledApprovedRule]] = defaultdict(list)
    seen_rule_ids: set[str] = set()

    for idx, r in enumerate(raw_rules):
        if not isinstance(r, Mapping):
            raise V4M2ReleaseError(f"approvedRules[{idx}] must be an object.")
        rule_id = str(r.get("ruleId") or r.get("rule_id") or f"rule_{idx}").strip()
        if rule_id in seen_rule_ids:
            raise V4M2ReleaseError(f"Duplicate approved ruleId '{rule_id}'.")
        seen_rule_ids.add(rule_id)

        attr_code = str(r.get("attrCode") or r.get("attr_code") or "").strip()
        surface = str(r.get("surface") or "").strip()
        if not attr_code or not surface:
            raise V4M2ReleaseError(f"Approved rule '{rule_id}' missing required attrCode or surface.")

        rule_kind = str(r.get("ruleKind") or r.get("rule_kind") or "nickname").strip().lower()
        if rule_kind not in VALID_RULE_KINDS:
            raise V4M2ReleaseError(
                f"Approved rule '{rule_id}' has invalid ruleKind={rule_kind!r}; expected one of {sorted(VALID_RULE_KINDS)}."
            )

        norm_surf = lex.normalize(surface, attr_code=attr_code)
        explicit_norm = str(r.get("normalizedSurface") or r.get("normalized_surface") or "").strip()
        if explicit_norm and explicit_norm != norm_surf:
            raise V4M2ReleaseError(
                f"Approved rule '{rule_id}' normalizedSurface {explicit_norm!r} != computed {norm_surf!r}."
            )
        if not norm_surf:
            raise V4M2ReleaseError(f"Approved rule '{rule_id}' surface '{surface}' normalizes to empty string.")

        raw_target_cid = str(r.get("targetConceptId") or r.get("target_concept_id") or "").strip()
        if not raw_target_cid:
            raise V4M2ReleaseError(f"Approved rule '{rule_id}' missing targetConceptId.")
        if raw_target_cid in retired_cids:
            raise V4M2ReleaseError(
                f"Approved rule '{rule_id}' targets retired concept '{raw_target_cid}' in lexicon {lex.version}."
            )
        target_cid = equivalence_map.get(raw_target_cid, raw_target_cid)
        if target_cid in retired_cids:
            raise V4M2ReleaseError(
                f"Approved rule '{rule_id}' resolves to retired concept '{target_cid}' in lexicon {lex.version}."
            )
        target_ent = lex.concepts.get(target_cid) or concepts.get(target_cid)
        if target_ent is None:
            raise V4M2ReleaseError(
                f"Approved rule '{rule_id}' targets unknown concept '{raw_target_cid}' (resolved '{target_cid}')."
            )
        if attr_code not in target_ent.attributes:
            raise V4M2ReleaseError(
                f"Approved rule '{rule_id}' cross-attribute target: attrCode={attr_code!r} not in target '{target_cid}' attrs={target_ent.attributes}."
            )

        raw_brand_scope = str(r.get("brandScope") or r.get("brand_scope") or "").strip()
        brand_scope = equivalence_map.get(raw_brand_scope, raw_brand_scope) if raw_brand_scope else ""
        if brand_scope:
            b_ent = lex.concepts.get(brand_scope)
            if b_ent is None or "brand" not in b_ent.attributes:
                raise V4M2ReleaseError(
                    f"Approved rule '{rule_id}' references unknown or non-brand brandScope '{raw_brand_scope}'."
                )

        # Target concept's own semantic parent brand scope(s)
        target_brands = tuple(equivalence_map.get(b, b) for b in target_ent.brand_scopes)
        attr_requires_brand = "brand" in (profile_scope_map.get(attr_code) or ()) or bool(target_brands) or target_ent.requires_brand_scope

        if target_brands:
            # Brand-scoped target concept MUST have a matching brandScope on the rule!
            if not brand_scope:
                raise V4M2ReleaseError(
                    f"Approved rule '{rule_id}' targets brand-scoped concept '{target_cid}' ({target_brands}) without brandScope."
                )
            if brand_scope not in target_brands:
                raise V4M2ReleaseError(
                    f"Approved rule '{rule_id}' cross-brand mismatch: rule brandScope={brand_scope!r} vs target '{target_cid}' brand_scopes={target_brands}."
                )
            target_ordered_parents: tuple[tuple[str, str], ...] = (("brand", brand_scope),)
        elif attr_requires_brand:
            if not brand_scope:
                raise V4M2ReleaseError(
                    f"Approved rule '{rule_id}' for brand-scoped attribute '{attr_code}' must specify brandScope."
                )
            target_ordered_parents = (("brand", brand_scope),)
        else:
            # Target group is unscoped (e.g. shared style group); brand-scoped alias -> unscoped group is LEGAL!
            target_ordered_parents = ()

        alias_scope_key = format_scope_key((("brand", brand_scope),)) if brand_scope else ""
        target_group_scope_key = format_scope_key(target_ordered_parents)

        # Unique executable target per (attr_code, alias_scope_key, normalized_surface)
        ukey = (attr_code, alias_scope_key, norm_surf)
        if ukey in rules_by_key:
            prev_r = rules_by_key[ukey]
            raise V4M2ReleaseError(
                f"Conflicting approved rules for {ukey}: '{prev_r.rule_id}' (-> '{prev_r.target_concept_id}') "
                f"and '{rule_id}' (-> '{target_cid}')."
            )

        app_cats = frozenset(
            str(c).strip() for c in (r.get("applicableCategories") or r.get("applicable_categories") or []) if str(c).strip()
        )
        allowed_fields = frozenset(
            str(f).strip() for f in (r.get("allowedFields") or r.get("allowed_fields") or []) if str(f).strip()
        )
        target_canon = str(r.get("targetCanonicalName") or r.get("target_canonical_name") or target_ent.canonical_label).strip()
        provenance = str(r.get("provenance") or "approved_release").strip()
        r_batch = str(r.get("approvedBatchId") or r.get("approved_batch_id") or approved_batch_id or "").strip() or None

        if target_cid in definitions:
            pc = definitions[target_cid]
            if (brand_scope != pc.get("brandScope", "") or target_canon != pc["canonicalName"]
                    or not app_cats or not app_cats.issubset(pc["applicableCategories"])
                    or not allowed_fields or not allowed_fields.issubset(pc["allowedFields"])
                    or (attr_code == "series" and series_blocked(lex, surface, brand_scope))):
                raise V4M2ReleaseError("Invalid profile concept rule context.")
        compiled_rule = CompiledApprovedRule(
            rule_id=rule_id,
            attr_code=attr_code,
            surface=surface,
            normalized_surface=norm_surf,
            rule_kind=rule_kind,
            brand_scope=brand_scope,
            alias_scope_key=alias_scope_key,
            target_concept_id=target_cid,
            target_canonical_name=target_canon,
            target_group_scope_key=target_group_scope_key,
            target_ordered_parents=target_ordered_parents,
            applicable_categories=app_cats,
            allowed_fields=allowed_fields,
            provenance=provenance,
            approved_batch_id=r_batch,
        )
        rules_by_key[ukey] = compiled_rule
        rules_by_attr_brand_mut[(attr_code, brand_scope)].append(compiled_rule)

    # Sort each (attr_code, brand_scope) rule list longest-first and build O(1) first-char scan index
    rules_by_attr_brand: dict[tuple[str, str], tuple[CompiledApprovedRule, ...]] = {}
    rules_first_char_index: dict[tuple[str, str], dict[str, tuple[tuple[int, CompiledApprovedRule], ...]]] = {}
    for ab_key, rlist in rules_by_attr_brand_mut.items():
        rlist.sort(key=lambda x: (-len(x.normalized_surface), -len(x.surface), x.rule_id))
        rtuple = tuple(rlist)
        rules_by_attr_brand[ab_key] = rtuple
        fc_map: dict[str, list[tuple[int, CompiledApprovedRule]]] = defaultdict(list)
        for rank, rule in enumerate(rtuple):
            if rule.normalized_surface:
                fc_map[rule.normalized_surface[0]].append((rank, rule))
        rules_first_char_index[ab_key] = {ch: tuple(items) for ch, items in fc_map.items()}

    # 5. Compile declared zero-hit / baseline groups
    raw_declared = release_doc.get("declaredGroups")
    if raw_declared is None:
        raw_declared = release_doc.get("declared_groups") or []
    if not isinstance(raw_declared, list):
        raise V4M2ReleaseError("'declaredGroups' must be a JSON list.")

    declared_groups: list[CompiledDeclaredGroup] = []
    seen_decl_codes: set[tuple[str, str, str]] = set()
    for idx, dg in enumerate(raw_declared):
        if not isinstance(dg, Mapping):
            raise V4M2ReleaseError(f"declaredGroups[{idx}] must be an object.")
        attr_code = str(dg.get("attrCode") or dg.get("attr_code") or "").strip()
        if not attr_code:
            raise V4M2ReleaseError(f"declaredGroups[{idx}] missing attrCode.")
        raw_cid = str(dg.get("conceptId") or dg.get("targetConceptId") or dg.get("target_concept_id") or "").strip()
        raw_brand = str(dg.get("brandScope") or dg.get("brand_scope") or "").strip()
        raw_scope = str(dg.get("scopeKey") or dg.get("scope_key") or "").strip()
        vtype = str(dg.get("valueType") or dg.get("value_type") or "").strip()
        canon_name = str(dg.get("canonicalName") or dg.get("canonical_name") or "").strip()
        status = str(dg.get("status") or "active").strip() or "active"

        target_cid: str | None = None
        ordered_parents: tuple[tuple[str, str], ...] = ()
        if raw_cid:
            if raw_cid in retired_cids:
                raise V4M2ReleaseError(f"declaredGroups[{idx}] references retired concept '{raw_cid}'.")
            target_cid = equivalence_map.get(raw_cid, raw_cid)
            if target_cid in retired_cids:
                raise V4M2ReleaseError(f"declaredGroups[{idx}] resolves to retired concept '{target_cid}'.")
            ent = lex.concepts.get(target_cid) or concepts.get(target_cid)
            if ent is None:
                raise V4M2ReleaseError(f"declaredGroups[{idx}] references unknown concept '{raw_cid}'.")
            if attr_code not in ent.attributes:
                raise V4M2ReleaseError(
                    f"declaredGroups[{idx}] attrCode={attr_code!r} not in concept '{target_cid}' attrs."
                )
            if not canon_name:
                canon_name = ent.canonical_label
            if not vtype:
                vtype = "concept"
            eff_brand = equivalence_map.get(raw_brand, raw_brand) if raw_brand else (
                equivalence_map.get(ent.brand_scopes[0], ent.brand_scopes[0]) if ent.brand_scopes else ""
            )
            if eff_brand:
                ordered_parents = (("brand", eff_brand),)
            payload: Any = target_cid
        else:
            if not canon_name:
                raise V4M2ReleaseError(f"declaredGroups[{idx}] without conceptId requires canonicalName.")
            if not vtype:
                vtype = "exact_open"
            if raw_brand:
                ordered_parents = (("brand", equivalence_map.get(raw_brand, raw_brand)),)
            elif raw_scope and ":" in raw_scope:
                parts = []
                for tok in raw_scope.split("|"):
                    if ":" in tok:
                        pk, pv = tok.split(":", 1)
                        parts.append((pk.strip(), pv.strip()))
                ordered_parents = tuple(parts)
            payload = dg.get("canonicalPayload") if dg.get("canonicalPayload") is not None else canon_name

        scope_key = format_scope_key(ordered_parents)
        if target_cid in definitions:
            pc = definitions[target_cid]
            expected = "coarse" if pc["granularity"] == "coarse" else "concept"
            expected_scope = "brand:" + pc["brandScope"] if pc.get("brandScope") else ""
            if raw_scope != expected_scope or scope_key != expected_scope or vtype != expected or canon_name != pc["canonicalName"]:
                raise V4M2ReleaseError("Invalid profile concept group scope or valueType.")
        nk_json, gcode = build_natural_key_and_group_code(
            attr_code=attr_code,
            ordered_parents=ordered_parents,
            value_type=vtype,
            canonical_payload=payload,
        )
        dkey = (attr_code, scope_key, gcode)
        if dkey in seen_decl_codes:
            continue
        seen_decl_codes.add(dkey)
        declared_groups.append(
            CompiledDeclaredGroup(
                attr_code=attr_code,
                scope_key=scope_key,
                ordered_parents=ordered_parents,
                natural_key_json=nk_json,
                group_code=gcode,
                value_type=vtype,
                target_concept_id=target_cid,
                canonical_name=canon_name,
                status=status,
            )
        )

    # 6. Optional config-driven protected feature regexes (zero hardcoded domain terms)
    raw_pf = release_doc.get("protectedFeaturePatterns") or release_doc.get("protected_feature_patterns") or {}
    protected_feature_res: dict[str, tuple[re.Pattern[str], ...]] = {}
    protected_feature_raw_out: dict[str, list[str]] = {}
    if isinstance(raw_pf, Mapping):
        for ac, pats in raw_pf.items():
            if isinstance(pats, list):
                cleaned_p = [str(p) for p in pats if str(p).strip()]
                if cleaned_p:
                    protected_feature_res[str(ac)] = tuple(re.compile(p, re.IGNORECASE) for p in cleaned_p)
                    protected_feature_raw_out[str(ac)] = cleaned_p

    # 6b. Compile per-surface brand-only restrictions (zero hardcoded domain terms)
    raw_brand_only = release_doc.get("brandOnlySurfaces")
    if raw_brand_only is None:
        raw_brand_only = release_doc.get("brand_only_surfaces") or []
    if not isinstance(raw_brand_only, list):
        raise V4M2ReleaseError("'brandOnlySurfaces' must be a JSON list.")

    brand_only_allowed_mut: dict[tuple[str, str], set[str]] = defaultdict(set)
    brand_only_by_concept_mut: dict[tuple[str, str], set[str]] = defaultdict(set)
    canonical_brand_only_list: list[dict[str, Any]] = []
    seen_bo_entries: set[tuple[str, str, str, str]] = set()
    for idx, bo in enumerate(raw_brand_only):
        if not isinstance(bo, Mapping):
            raise V4M2ReleaseError(f"brandOnlySurfaces[{idx}] must be an object.")
        bo_attr = str(bo.get("attrCode") or bo.get("attr_code") or "").strip()
        bo_surface = str(bo.get("surface") or "").strip()
        bo_norm = str(bo.get("normalizedSurface") or bo.get("normalized_surface") or "").strip()
        if not bo_attr or (not bo_surface and not bo_norm):
            raise V4M2ReleaseError(f"brandOnlySurfaces[{idx}] missing required attrCode or surface.")
        computed_norm = lex.normalize(bo_surface or bo_norm, attr_code=bo_attr)
        if bo_norm and bo_surface and bo_norm != computed_norm:
            raise V4M2ReleaseError(
                f"brandOnlySurfaces[{idx}] normalizedSurface {bo_norm!r} != computed {computed_norm!r}."
            )
        eff_norm = computed_norm or bo_norm
        if not eff_norm:
            continue
        raw_bs = bo.get("brandScope")
        if raw_bs is None:
            raw_bs = bo.get("brand_scope")
        if isinstance(raw_bs, list):
            bs_list = [str(b).strip() for b in raw_bs if str(b).strip()]
        elif isinstance(raw_bs, str) and raw_bs.strip():
            bs_list = [raw_bs.strip()]
        else:
            bs_list = []
        raw_bo_cid = str(
            bo.get("targetConceptId") or bo.get("target_concept_id") or bo.get("conceptId") or bo.get("concept_id") or ""
        ).strip()
        if raw_bo_cid and raw_bo_cid in retired_cids:
            raise V4M2ReleaseError(
                f"brandOnlySurfaces[{idx}] references retired concept '{raw_bo_cid}' in lexicon {lex.version}."
            )
        bo_cid = equivalence_map.get(raw_bo_cid, raw_bo_cid) if raw_bo_cid else ""
        if bo_cid and bo_cid in retired_cids:
            raise V4M2ReleaseError(
                f"brandOnlySurfaces[{idx}] resolves to retired concept '{bo_cid}' in lexicon {lex.version}."
            )
        if bo_cid and bo_cid not in lex.concepts and bo_cid not in concepts:
            raise V4M2ReleaseError(
                f"brandOnlySurfaces[{idx}] references unknown concept '{raw_bo_cid}' (resolved '{bo_cid}')."
            )
        rep_bs_list: list[str] = []
        for b_raw in bs_list:
            b_rep = equivalence_map.get(b_raw, b_raw)
            b_ent = lex.concepts.get(b_rep)
            if b_ent is None:
                raise V4M2ReleaseError(f"brandOnlySurfaces[{idx}] references unknown brandScope '{b_raw}'.")
            rep_bs_list.append(b_rep)
            brand_only_allowed_mut[(bo_attr, eff_norm)].add(b_rep)
        if not rep_bs_list:
            # Ensure key exists even if allowed brands set is empty (blocks all brandless lookups)
            brand_only_allowed_mut.setdefault((bo_attr, eff_norm), set())
        if bo_cid:
            brand_only_by_concept_mut[(bo_attr, bo_cid)].add(eff_norm)
        for b_key in (rep_bs_list or [""]):
            ek = (bo_attr, b_key, bo_cid, eff_norm)
            if ek in seen_bo_entries:
                continue
            seen_bo_entries.add(ek)
            canonical_brand_only_list.append(
                {
                    "attrCode": bo_attr,
                    "surface": bo_surface or eff_norm,
                    "normalizedSurface": eff_norm,
                    "brandScope": b_key,
                    "targetConceptId": bo_cid or None,
                }
            )

    canonical_brand_only_list.sort(
        key=lambda x: (x["attrCode"], x["brandScope"], x["normalizedSurface"], x["targetConceptId"] or "")
    )
    brand_only_allowed_brands: dict[tuple[str, str], frozenset[str]] = {
        k: frozenset(v) for k, v in brand_only_allowed_mut.items()
    }
    brand_only_surfaces_by_concept: dict[tuple[str, str], frozenset[str]] = {
        k: frozenset(v) for k, v in brand_only_by_concept_mut.items()
    }
    declared_group_keys = frozenset((g.attr_code, g.scope_key, g.group_code) for g in declared_groups)
    allowed_exc_sorted = tuple(sorted(tuple(sorted(pair)) for pair in allowed_hier_exc))

    raw_cross_attr = release_doc.get("crossAttrCollisions")
    if raw_cross_attr is None:
        raw_cross_attr = release_doc.get("cross_attr_non_series_collisions") or []
    cross_attr_collisions: tuple[Mapping[str, Any], ...] = (
        tuple(dict(item) for item in raw_cross_attr if isinstance(item, Mapping))
        if isinstance(raw_cross_attr, list)
        else ()
    )

    # 7. Canonical snapshot + deterministic release digest
    canonical_snapshot: dict[str, Any] = {
        "schemaVersion": RELEASE_SCHEMA_VERSION,
        "releaseId": release_id,
        "parentReleaseId": parent_release_id,
        "keyEncodingVersion": key_encoding_version,
        "lexiconVersion": lex.version,
        "lexiconManifestSha256": lex.manifest_sha256,
        "equivalenceTableSha256": equivalence_table_sha256,
        "equivalenceTableInlineSha256": eq_map_inline_sha,
        "equivalenceTable": dict(sorted(equivalence_map.items())),
        "approvedBatchId": approved_batch_id,
        "approvedRules": [
            {
                "ruleId": r.rule_id,
                "attrCode": r.attr_code,
                "surface": r.surface,
                "normalizedSurface": r.normalized_surface,
                "ruleKind": r.rule_kind,
                "brandScope": r.brand_scope,
                "aliasScopeKey": r.alias_scope_key,
                "targetConceptId": r.target_concept_id,
                "targetCanonicalName": r.target_canonical_name,
                "targetGroupScopeKey": r.target_group_scope_key,
                "applicableCategories": sorted(r.applicable_categories),
                "allowedFields": sorted(r.allowed_fields),
                "provenance": r.provenance,
                "approvedBatchId": r.approved_batch_id,
            }
            for r in sorted(rules_by_key.values(), key=lambda x: x.rule_id)
        ],
        "declaredGroups": [
            {
                "attrCode": g.attr_code,
                "scopeKey": g.scope_key,
                "naturalKeyJson": g.natural_key_json,
                "groupCode": g.group_code,
                "valueType": g.value_type,
                "targetConceptId": g.target_concept_id,
                "canonicalName": g.canonical_name,
                "status": g.status,
            }
            for g in declared_groups
        ],
    }
    if lex_dir_raw:
        canonical_snapshot["lexiconDir"] = str(lex_dir_raw)
    if lex.r65_rule_sha256:
        canonical_snapshot["r65RuleSha256"] = lex.r65_rule_sha256
    if allowed_exc_sorted:
        canonical_snapshot["allowedEquivalenceExceptions"] = [list(p) for p in allowed_exc_sorted]
    if canonical_brand_only_list:
        canonical_snapshot["brandOnlySurfaces"] = canonical_brand_only_list
    if protected_feature_raw_out:
        canonical_snapshot["protectedFeaturePatterns"] = protected_feature_raw_out
    if cross_attr_collisions:
        canonical_snapshot["crossAttrCollisions"] = list(cross_attr_collisions)
    if definitions:
        canonical_snapshot["profileConcepts"] = [definitions[k] for k in sorted(definitions)]
    release_digest = _sha256_json(canonical_snapshot)

    visual = getattr(profile, "visual_contract", None)
    if visual and "releaseDigest" in release_doc and release_doc["releaseDigest"] != release_digest:
        raise V4M2ReleaseError("Visual planning release digest mismatch")
    release = CompiledM2Release(
        release_id=release_id,
        parent_release_id=parent_release_id,
        key_encoding_version=key_encoding_version,
        lexicon=lex,
        lexicon_version=lex.version,
        lexicon_manifest_sha256=lex.manifest_sha256,
        equivalence_table_sha256=equivalence_table_sha256,
        equivalence_map=equivalence_map,
        approved_batch_id=approved_batch_id,
        release_digest=release_digest,
        raw_snapshot=canonical_snapshot,
        profile_concepts_by_id=MappingProxyType(concepts),
        profile_rule_surfaces=frozenset((r.attr_code, r.normalized_surface) for r in rules_by_key.values()
                                        if r.target_concept_id in concepts),
        rules_by_key=rules_by_key,
        rules_by_attr_brand=rules_by_attr_brand,
        rules_first_char_index=rules_first_char_index,
        declared_groups=tuple(declared_groups),
        protected_feature_res=protected_feature_res,
        brand_only_allowed_brands=brand_only_allowed_brands,
        brand_only_surfaces_by_concept=brand_only_surfaces_by_concept,
        declared_group_keys=declared_group_keys,
        allowed_equivalence_exceptions=allowed_exc_sorted,
        cross_attr_collisions=cross_attr_collisions,
        r65_rule_sha256=lex.r65_rule_sha256,
        visual_binding=(visual.digest, release_digest) if visual else None,
    )
    if visual:
        from .v4_visual_config import validate_visual_release

        validate_visual_release(visual, release, compiling=True)
    return release


def load_m2_release(
    path_or_doc: str | Path | Mapping[str, Any],
    *,
    lexicon: V4PublicLexicon | None = None,
    base_dir: str | Path | None = None,
    profile: Any = None,
) -> CompiledM2Release:
    """Load and compile an M2 release snapshot from a JSON file path or dict."""
    if isinstance(path_or_doc, Mapping):
        return compile_m2_release(path_or_doc, lexicon=lexicon, base_dir=base_dir, profile=profile)
    p = Path(path_or_doc).expanduser().resolve()
    if not p.is_file():
        raise V4M2ReleaseError(f"M2 release file not found: {p}")
    doc = json.loads(p.read_text(encoding="utf-8"))
    return compile_m2_release(
        doc,
        lexicon=lexicon,
        base_dir=base_dir if base_dir is not None else p.parent,
        profile=profile,
    )


def build_base_m2_release_from_lexicon(
    lexicon: V4PublicLexicon,
    *,
    profile: Any = None,
    release_id: str | None = None,
) -> CompiledM2Release:
    """Build a default baseline M2 release backed solely by `lexicon` (zero custom approved rules)."""
    rid = release_id or f"rel_base_{lexicon.version}_{lexicon.manifest_sha256[:12]}"
    return compile_m2_release(
        {
            "schemaVersion": RELEASE_SCHEMA_VERSION,
            "releaseId": rid,
            "keyEncodingVersion": KEY_ENCODING_VERSION,
            "lexiconVersion": lexicon.version,
            "lexiconManifestSha256": lexicon.manifest_sha256,
            "approvedRules": [],
            "declaredGroups": [],
        },
        lexicon=lexicon,
        profile=profile,
    )
