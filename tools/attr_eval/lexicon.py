"""Public concept lexicon v3 loader, validator, and scoped lookup engine.

Supports:
1. Official published v3 bundle (`docs/attr-vocab/v3/` or `docs/attr-vocab/v3/concepts.json`):
   - Loads `concepts.json`, `open_value_rules.json`, `normalization_and_rules.json`, and `manifest.json`.
   - Verifies SHA-256 digests of every file declared in `manifest.json` and summary counts.
   - Loads R9.1 normalization parameters and verifies all declared `test_vectors`.
   - Validates all `synonym_entries` normalized keys, `hierarchy_edges` parity & acyclicity,
     `brand_scope` / `requires_brand_scope` / `export_global_key`, `maps_to_color_concept_id`,
     `rule_refs`, and disjointness between enumerated concepts and open-value attributes.
2. Synthetic v3 fixture (`schema_version == "attr-lexicon-v3"`), retained for unit tests.

Lookup guarantees:
- Series brand scoping:
  * Unique series with `export_global_key=True` and zero cross-brand synonym collisions export
    BOTH brand-scoped and global keys (so records with missing brand resolve unique series).
  * Cross-brand colliding series (whether via `requires_brand_scope=True` or cross-brand synonym
    collision) require brand scope and report `ambiguous_brand_required` when brand is absent.
  * Conflicting known brand never resolves another brand's series (`scope_mismatch`).
- Hardware color (`hardware_color`): resolves `hw_*` concepts via `maps_to_color_concept_id` onto
  the 16 color coarse concepts (`color_*`), while keeping `hw_none` (`无金属`) distinct.
- Open-value attributes: delegated to deterministic `parse_open_value` using `open_value_rules.json`.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from typing import Any, Mapping

from tools.attr_eval.normalize import (
    ALL_OPEN_VALUE_ATTRS,
    DEFAULT_NORMALIZATION_CONFIG,
    DEFAULT_OPEN_VALUE_RULES,
    HARD_PARAM_ATTRS,
    NORMALIZATION_VERSION,
    NormalizationConfig,
    OpenValueRule,
    load_normalization_config,
    load_open_value_rules,
    normalize_format,
    parse_open_value,
)


class LexiconValidationError(ValueError):
    """Raised when a concept lexicon bundle violates structural, SHA-256, uniqueness, or DAG invariants."""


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
    brand_scopes: tuple[str, ...] = ()
    requires_brand_scope: bool = False
    export_global_key: bool = True
    attr_category_scope: tuple[tuple[str, tuple[str, ...]], ...] = ()
    maps_to_color_concept_id: str | None = None
    rule_refs: tuple[str, ...] = ()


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
    raw_concept_id: str | None = None


def compute_lexicon_content_sha256(raw_obj: dict[str, Any]) -> str:
    """Compute canonical content SHA-256 of a synthetic lexicon payload (excluding `content_sha256`)."""
    payload = {k: v for k, v in raw_obj.items() if k != "content_sha256"}
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class ConceptLexicon:
    """Validated, immutable in-memory concept lexicon and scoped lookup index."""

    def __init__(
        self,
        raw_data: dict[str, Any],
        *,
        verify_sha256: bool = True,
        open_value_rules_data: Mapping[str, Any] | None = None,
        normalization_rules_data: Mapping[str, Any] | None = None,
        manifest_data: Mapping[str, Any] | None = None,
        bundle_dir: Path | None = None,
    ) -> None:
        if not isinstance(raw_data, dict):
            raise LexiconValidationError("Lexicon root must be a JSON object.")

        self.concepts: dict[str, ConceptEntry] = {}
        self.expressions: list[ExpressionEntry] = []
        self.hierarchy_edges: tuple[tuple[str, str], ...] = ()
        self.warnings: tuple[str, ...] = ()
        self.file_sha256s: dict[str, str] = {}
        self.manifest_verified: bool = False
        self.manifest_sha256: str | None = None
        self.rule_registry: dict[str, dict[str, Any]] = {}
        self.norm_config: NormalizationConfig = DEFAULT_NORMALIZATION_CONFIG
        self.open_value_rules: dict[str, OpenValueRule] = dict(DEFAULT_OPEN_VALUE_RULES)
        self.hard_param_attrs: tuple[str, ...] = HARD_PARAM_ATTRS

        self.attribute_rules: dict[str, dict[str, Any]] = {}
        self.category_attributes: dict[str, list[str]] = {}
        self.vision_allowed_attributes: dict[str, set[str]] = {}

        # Lookup indexes:
        # exact_index[(attr_code, category_scope, brand_scope, norm_key)] -> (concept_id, relation_type, rule_id)
        self._exact_index: dict[tuple[str, str, str | None, str], tuple[str, str, str]] = {}
        # unique_series_global[(attr_code, category_scope, norm_key)] -> (concept_id, owner_brands, relation_type, rule_id)
        self._unique_series_global: dict[tuple[str, str, str], tuple[str, tuple[str, ...], str, str]] = {}
        # Keys requiring brand scope (cross-brand collision or requires_brand_scope=True)
        self._colliding_brand_keys: set[tuple[str, str, str]] = set()
        # All normalized keys known for an attribute under any scope (scope_mismatch vs oov)
        self._attr_any_scope_keys: dict[str, set[str]] = {}

        if raw_data.get("schema_version") == "attr-lexicon-v3":
            self.lexicon_format = "synthetic-v3-fixture"
            self._init_synthetic_fixture(raw_data, verify_sha256=verify_sha256)
        elif "version" in raw_data and "concepts" in raw_data and "hierarchy_edges" in raw_data:
            self.lexicon_format = "official-v3-bundle"
            self._init_official_v3_bundle(
                raw_data,
                verify_sha256=verify_sha256,
                open_value_rules_data=open_value_rules_data,
                normalization_rules_data=normalization_rules_data,
                manifest_data=manifest_data,
                bundle_dir=bundle_dir,
            )
        else:
            schema_v = raw_data.get("schema_version")
            ver = raw_data.get("version")
            raise LexiconValidationError(
                f"Unrecognized lexicon format (schema_version={schema_v!r}, version={ver!r}); "
                "expected official v3 bundle (concepts.json + open_value_rules.json + "
                "normalization_and_rules.json + manifest.json) or synthetic 'attr-lexicon-v3'."
            )

    # ------------------------------------------------------------------
    # Official published v3 bundle loader & validator
    # ------------------------------------------------------------------

    def _init_official_v3_bundle(
        self,
        raw_data: dict[str, Any],
        *,
        verify_sha256: bool,
        open_value_rules_data: Mapping[str, Any] | None,
        normalization_rules_data: Mapping[str, Any] | None,
        manifest_data: Mapping[str, Any] | None,
        bundle_dir: Path | None,
    ) -> None:
        errors: list[str] = []
        warnings: list[str] = []

        version = str(raw_data.get("version") or "").strip()
        if not version or not version.startswith("3."):
            raise LexiconValidationError(f"Unsupported official concepts.json version={version!r}; expected '3.x'.")

        if open_value_rules_data is None or not isinstance(open_value_rules_data, Mapping):
            raise LexiconValidationError("Official v3 bundle requires open_value_rules.json.")
        if normalization_rules_data is None or not isinstance(normalization_rules_data, Mapping):
            raise LexiconValidationError("Official v3 bundle requires normalization_and_rules.json.")

        open_ver = str(open_value_rules_data.get("version") or "").strip()
        rules_ver = str(normalization_rules_data.get("version") or "").strip()
        if open_ver != version:
            errors.append(f"open_value_rules.json version={open_ver!r} != concepts.json version={version!r}")
        if rules_ver != version:
            errors.append(f"normalization_and_rules.json version={rules_ver!r} != concepts.json version={version!r}")

        # 1. Manifest SHA-256 verification
        if verify_sha256:
            if manifest_data is None or not isinstance(manifest_data, Mapping):
                raise LexiconValidationError("Official v3 bundle SHA-256 verification requires manifest.json.")
            if bundle_dir is None:
                raise LexiconValidationError("Official v3 bundle SHA-256 verification requires bundle_dir on disk.")
            man_ver = str(manifest_data.get("version") or "").strip()
            if man_ver != version:
                errors.append(f"manifest.json version={man_ver!r} != concepts.json version={version!r}")
            files_map = manifest_data.get("files")
            if not isinstance(files_map, Mapping) or not files_map:
                raise LexiconValidationError("manifest.json missing non-empty 'files' map.")
            for required_f in ("concepts.json", "open_value_rules.json", "normalization_and_rules.json"):
                if required_f not in files_map:
                    errors.append(f"manifest.json missing required file entry '{required_f}'")
            for fname, meta in files_map.items():
                fpath = bundle_dir / str(fname)
                expected_sha = str((meta or {}).get("sha256") or "").strip() if isinstance(meta, Mapping) else ""
                if not fpath.is_file():
                    errors.append(f"Manifest file missing on disk: {fpath}")
                    continue
                if not expected_sha:
                    errors.append(f"Manifest entry '{fname}' missing sha256")
                    continue
                actual_sha = compute_file_sha256(fpath)
                self.file_sha256s[str(fname)] = actual_sha
                if actual_sha != expected_sha:
                    errors.append(
                        f"Manifest SHA-256 mismatch for {fname}: expected {expected_sha}, got {actual_sha}"
                    )
            if not errors:
                self.manifest_verified = True
        elif bundle_dir is not None and (bundle_dir / "concepts.json").is_file():
            self.file_sha256s["concepts.json"] = compute_file_sha256(bundle_dir / "concepts.json")

        # 2. Load normalization_and_rules.json (parameters, test vectors, rule registry, attr_matrix)
        try:
            self.norm_config = load_normalization_config(normalization_rules_data)
        except ValueError as exc:
            raise LexiconValidationError(str(exc)) from exc

        norm_rule_declared = str(raw_data.get("normalization_rule") or "").strip()
        if norm_rule_declared and norm_rule_declared != self.norm_config.rule_id:
            errors.append(
                f"concepts.json normalization_rule={norm_rule_declared!r} != "
                f"normalization_and_rules.json rule_id={self.norm_config.rule_id!r}"
            )

        raw_rules = normalization_rules_data.get("rules")
        if not isinstance(raw_rules, list) or not raw_rules:
            raise LexiconValidationError("normalization_and_rules.json missing non-empty 'rules' list.")
        for r in raw_rules:
            if not isinstance(r, Mapping) or not r.get("rule_id"):
                errors.append("Invalid rule entry in normalization_and_rules.json")
                continue
            rid = str(r["rule_id"]).strip()
            if rid in self.rule_registry:
                errors.append(f"Duplicate rule_id in normalization_and_rules.json: {rid}")
                continue
            self.rule_registry[rid] = dict(r)

        # Populate category_attributes and vision_allowed_attributes from R2.2 attr_matrix
        r22 = self.rule_registry.get("R2.2")
        if r22 and isinstance(r22.get("params"), Mapping) and isinstance(r22["params"].get("attr_matrix"), Mapping):
            for cat_lbl, info in r22["params"]["attr_matrix"].items():
                if not isinstance(info, Mapping):
                    continue
                all_a = [str(a) for a in (info.get("all") or []) if str(a) and str(a) != "category"]
                img_a = {str(a) for a in (info.get("image_allowed") or []) if str(a)}
                self.category_attributes[str(cat_lbl)] = all_a
                self.vision_allowed_attributes[str(cat_lbl)] = img_a

        # 3. Load open_value_rules.json
        try:
            self.open_value_rules = load_open_value_rules(open_value_rules_data)
        except ValueError as exc:
            raise LexiconValidationError(str(exc)) from exc

        for oa, orule in self.open_value_rules.items():
            for rref in orule.rule_refs:
                if rref not in self.rule_registry:
                    errors.append(f"Open attribute '{oa}' references unknown rule_id '{rref}'")
            self.attribute_rules[oa] = {
                "value_mode": "open_value",
                "eval_bucket": orule.eval_bucket,
                "key_prefix": f"open:{oa}:",
            }
        self.attribute_rules["functions"] = {"multi_value": True}
        self.attribute_rules["series"] = {"unique_series_export_global": True}

        a4_attrs = [a for a in HARD_PARAM_ATTRS if a in self.open_value_rules and self.open_value_rules[a].eval_bucket == "A4"]
        extra_a4 = sorted(
            a for a, r in self.open_value_rules.items() if r.eval_bucket == "A4" and a not in a4_attrs
        )
        self.hard_param_attrs = tuple(a4_attrs + extra_a4)

        self.schema_version = "official-attr-vocab-v3"
        self.lexicon_version = version
        self.normalization_version = self.norm_config.rule_id
        self.spec_commit = ""
        self.computed_sha256 = self.file_sha256s.get("concepts.json") or compute_lexicon_content_sha256(raw_data)
        self.content_sha256 = self.computed_sha256

        # 4. Parse & validate concepts
        raw_concepts = raw_data.get("concepts")
        if not isinstance(raw_concepts, list) or not raw_concepts:
            raise LexiconValidationError("concepts.json 'concepts' must be a non-empty list.")

        raw_by_id: dict[str, dict[str, Any]] = {}
        attr_counts: Counter[str] = Counter()
        open_attr_set = set(self.open_value_rules.keys())

        for idx, item in enumerate(raw_concepts):
            if not isinstance(item, dict):
                errors.append(f"concepts[{idx}] is not an object")
                continue
            cid = str(item.get("concept_id") or "").strip()
            label = str(item.get("canonical_name") or "").strip()
            raw_attrs = item.get("applicable_attrs")
            attrs = tuple(str(a).strip() for a in (raw_attrs or []) if str(a).strip())
            raw_cats = item.get("applicable_categories")
            cats = tuple(str(c).strip() for c in (raw_cats or []) if str(c).strip())
            raw_acs = item.get("attr_category_scope")
            if not isinstance(raw_acs, Mapping):
                errors.append(f"Concept '{cid}' missing 'attr_category_scope' object")
                acs_tuple: tuple[tuple[str, tuple[str, ...]], ...] = ()
            else:
                if set(raw_acs.keys()) != set(attrs):
                    errors.append(
                        f"Concept '{cid}' attr_category_scope keys {sorted(raw_acs.keys())} != applicable_attrs {sorted(attrs)}"
                    )
                acs_tuple = tuple(
                    (str(a), tuple(str(c).strip() for c in (cs or []) if str(c).strip()))
                    for a, cs in raw_acs.items()
                )

            raw_bs = item.get("brand_scope")
            if raw_bs is None:
                brand_scopes: tuple[str, ...] = ()
            elif isinstance(raw_bs, list):
                brand_scopes = tuple(str(b).strip() for b in raw_bs if str(b).strip())
            elif isinstance(raw_bs, str) and raw_bs.strip():
                brand_scopes = (raw_bs.strip(),)
            else:
                errors.append(f"Concept '{cid}' has invalid brand_scope={raw_bs!r}")
                brand_scopes = ()

            req_brand = bool(item.get("requires_brand_scope", False))
            exp_global = bool(item.get("export_global_key", True))
            if req_brand and exp_global:
                errors.append(f"Concept '{cid}' cannot have both requires_brand_scope=True and export_global_key=True")

            coarse = str(item["coarse_category"]).strip() if item.get("coarse_category") else None
            parent = str(item["parent_concept_id"]).strip() if item.get("parent_concept_id") else None
            maps_to_color = (
                str(item["maps_to_color_concept_id"]).strip()
                if item.get("maps_to_color_concept_id")
                else None
            )
            rule_refs = tuple(str(r).strip() for r in (item.get("rule_refs") or []) if str(r).strip())

            if not cid:
                errors.append(f"concepts[{idx}] missing concept_id")
                continue
            if cid in self.concepts:
                errors.append(f"Duplicate concept_id: {cid}")
                continue
            if not label:
                errors.append(f"Concept '{cid}' missing canonical_name")
            if not attrs:
                errors.append(f"Concept '{cid}' missing applicable_attrs")

            overlap_open = open_attr_set.intersection(attrs)
            if overlap_open:
                errors.append(f"Concept '{cid}' enumerates open attribute(s): {sorted(overlap_open)}")

            for rref in rule_refs:
                if rref not in self.rule_registry:
                    errors.append(f"Concept '{cid}' references unknown rule_id '{rref}'")

            for a in attrs:
                attr_counts[a] += 1

            raw_by_id[cid] = item
            self.concepts[cid] = ConceptEntry(
                concept_id=cid,
                canonical_label=label,
                attributes=attrs,
                categories=cats or ("*",),
                brand_concept_id=brand_scopes[0] if len(brand_scopes) == 1 else None,
                coarse_group=coarse,
                parent_concept_id=parent,
                granularity="coarse" if parent is None else "exact",
                deprecated=False,
                brand_scopes=brand_scopes,
                requires_brand_scope=req_brand,
                export_global_key=exp_global,
                attr_category_scope=acs_tuple,
                maps_to_color_concept_id=maps_to_color,
                rule_refs=rule_refs,
            )

        # 5. Validate manifest summary counts if manifest provided
        if manifest_data is not None and isinstance(manifest_data, Mapping):
            if "total_concepts" in manifest_data and int(manifest_data["total_concepts"]) != len(self.concepts):
                errors.append(
                    f"manifest total_concepts={manifest_data['total_concepts']} != actual {len(self.concepts)}"
                )
            if "total_open_attributes" in manifest_data and int(manifest_data["total_open_attributes"]) != len(
                self.open_value_rules
            ):
                errors.append(
                    f"manifest total_open_attributes={manifest_data['total_open_attributes']} != actual {len(self.open_value_rules)}"
                )
            if "total_rules" in manifest_data and int(manifest_data["total_rules"]) != len(self.rule_registry):
                errors.append(
                    f"manifest total_rules={manifest_data['total_rules']} != actual {len(self.rule_registry)}"
                )
            if isinstance(manifest_data.get("counts_by_attr"), Mapping):
                man_counts = {str(k): int(v) for k, v in manifest_data["counts_by_attr"].items()}
                if man_counts != dict(attr_counts):
                    errors.append("manifest counts_by_attr does not match actual concepts.json counts")

        # 6. Validate brand_scope, parent_concept_id, hierarchy_edges, cycles, and hardware_color -> color mapping
        brand_ids = {cid for cid, e in self.concepts.items() if "brand" in e.attributes}
        color_ids = {cid for cid, e in self.concepts.items() if "color" in e.attributes}

        for cid, entry in self.concepts.items():
            for b in entry.brand_scopes:
                if b not in brand_ids:
                    errors.append(f"Concept '{cid}' references unknown brand_scope '{b}'")
            if entry.parent_concept_id:
                if entry.parent_concept_id not in self.concepts:
                    errors.append(f"Concept '{cid}' references unknown parent_concept_id '{entry.parent_concept_id}'")
                elif entry.parent_concept_id == cid:
                    errors.append(f"Self-parent cycle on concept '{cid}'")
            if entry.maps_to_color_concept_id is not None:
                if entry.maps_to_color_concept_id not in color_ids:
                    errors.append(
                        f"Concept '{cid}' references invalid maps_to_color_concept_id '{entry.maps_to_color_concept_id}'"
                    )
            elif "hardware_color" in entry.attributes and entry.canonical_label != "无金属":
                errors.append(f"hardware_color concept '{cid}' missing maps_to_color_concept_id")

        raw_edges = raw_data.get("hierarchy_edges")
        if not isinstance(raw_edges, list):
            errors.append("concepts.json 'hierarchy_edges' must be a list")
            raw_edges = []
        edge_pairs: set[tuple[str, str]] = set()
        for idx, edge in enumerate(raw_edges):
            if not isinstance(edge, Mapping):
                errors.append(f"hierarchy_edges[{idx}] is not an object")
                continue
            ch = str(edge.get("child_concept_id") or "").strip()
            pa = str(edge.get("parent_concept_id") or "").strip()
            if ch not in self.concepts or pa not in self.concepts:
                errors.append(f"hierarchy_edges[{idx}] references unknown concept: {ch!r} -> {pa!r}")
                continue
            edge_pairs.add((ch, pa))

        concept_parent_pairs = {
            (cid, e.parent_concept_id) for cid, e in self.concepts.items() if e.parent_concept_id
        }
        if edge_pairs != concept_parent_pairs:
            errors.append(
                f"hierarchy_edges mismatch parent_concept_id pointers: {len(edge_pairs ^ concept_parent_pairs)} diffs"
            )
        if manifest_data is not None and isinstance(manifest_data, Mapping) and "total_hierarchy_edges" in manifest_data:
            if int(manifest_data["total_hierarchy_edges"]) != len(raw_edges):
                errors.append(
                    f"manifest total_hierarchy_edges={manifest_data['total_hierarchy_edges']} != actual {len(raw_edges)}"
                )
        self.hierarchy_edges = tuple(sorted(edge_pairs))

        # Full DFS cycle detection
        self._detect_parent_cycles(errors)

        # 7. Build expression entries & O(N) lookup indexes
        all_exprs: list[ExpressionEntry] = []
        # brand_scoped_series_map[(attr, cat, nk)][cid] = (brand_scopes, rel, rule_id)
        brand_scoped_series_map: dict[tuple[str, str, str], dict[str, tuple[tuple[str, ...], str, str]]] = {}
        # brand_scoped_by_attr_nk[(attr, nk)] -> set[cid] (for O(N) collision check across all brands)
        brand_scoped_by_attr_nk: dict[tuple[str, str], set[str]] = defaultdict(set)
        # Track canonical global series uniqueness check
        global_canonical_series: dict[str, str] = {}

        for cid, entry in self.concepts.items():
            raw_item = raw_by_id[cid]
            syn_entries = raw_item.get("synonym_entries")
            if not isinstance(syn_entries, list) or not syn_entries:
                errors.append(f"Concept '{cid}' missing non-empty 'synonym_entries'")
                continue
            rule_tag = ",".join(entry.rule_refs) if entry.rule_refs else "UNSPECIFIED"
            acs_map = dict(entry.attr_category_scope)

            if "series" in entry.attributes and entry.export_global_key:
                canon_nk = normalize_format(entry.canonical_label, attr_code="series", config=self.norm_config)
                if canon_nk in global_canonical_series and global_canonical_series[canon_nk] != cid:
                    errors.append(
                        f"Global series canonical_name collision on {canon_nk!r}: "
                        f"'{global_canonical_series[canon_nk]}' vs '{cid}'"
                    )
                global_canonical_series[canon_nk] = cid

            for se_idx, se in enumerate(syn_entries):
                if not isinstance(se, Mapping):
                    errors.append(f"Concept '{cid}' synonym_entries[{se_idx}] is not an object")
                    continue
                surface = str(se.get("surface") or "").strip()
                declared_nk = str(se.get("normalized_key") or "").strip()
                is_canon = bool(se.get("is_canonical", False))
                rel = "canonical" if is_canon else "synonym"
                if not surface:
                    errors.append(f"Concept '{cid}' synonym_entries[{se_idx}] has empty surface")
                    continue

                computed_nk = normalize_format(surface, config=self.norm_config)
                if not computed_nk:
                    errors.append(f"Concept '{cid}' surface {surface!r} normalizes to empty string")
                    continue
                if declared_nk and computed_nk != declared_nk:
                    errors.append(
                        f"Concept '{cid}' surface {surface!r} normalized_key mismatch: "
                        f"file={declared_nk!r}, computed={computed_nk!r}"
                    )

                for attr in entry.attributes:
                    cats = acs_map.get(attr, entry.categories) or ("*",)
                    # For top-level category lookup, also index under wildcard "*"
                    cats_to_index = ("*",) + cats if attr == "category" else cats
                    self._attr_any_scope_keys.setdefault(attr, set()).add(computed_nk)

                    all_exprs.append(
                        ExpressionEntry(
                            surface=surface,
                            normalized_key=computed_nk,
                            concept_id=cid,
                            attributes=(attr,),
                            categories=cats_to_index,
                            brand_concept_id=entry.brand_concept_id,
                            relation_type=rel,
                            rule_id=rule_tag,
                        )
                    )

                    if entry.brand_scopes:
                        brand_scoped_by_attr_nk[(attr, computed_nk)].add(cid)
                        for b_cid in entry.brand_scopes:
                            for cat in cats_to_index:
                                k = (attr, cat, b_cid, computed_nk)
                                existing = self._exact_index.get(k)
                                if existing is not None:
                                    if existing[0] != cid:
                                        errors.append(
                                            f"Exact key conflict for {k}: '{existing[0]}' vs '{cid}'"
                                        )
                                else:
                                    self._exact_index[k] = (cid, rel, rule_tag)
                        if self._attr_exports_unique_global(attr):
                            for cat in cats_to_index:
                                skey = (attr, cat, computed_nk)
                                brand_scoped_series_map.setdefault(skey, {})[cid] = (
                                    entry.brand_scopes,
                                    rel,
                                    rule_tag,
                                )
                    else:
                        for cat in cats_to_index:
                            k = (attr, cat, None, computed_nk)
                            existing = self._exact_index.get(k)
                            if existing is not None:
                                if existing[0] != cid:
                                    c1 = self.concepts[existing[0]]
                                    c2 = self.concepts[cid]
                                    extra = ""
                                    if c1.coarse_group != c2.coarse_group:
                                        extra = f" (cross-coarse-group: {c1.coarse_group!r} vs {c2.coarse_group!r})"
                                    errors.append(
                                        f"Exact key conflict for {k}: '{existing[0]}' vs '{cid}'{extra}"
                                    )
                            else:
                                self._exact_index[k] = (cid, rel, rule_tag)

        self.expressions = all_exprs

        # 8. Build global unique-series export index & colliding brand-required keys in O(N)
        warned_series_nks: set[tuple[str, str]] = set()
        for (attr, cat, nk), cid_map in brand_scoped_series_map.items():
            global_hit = self._exact_index.get((attr, cat, None, nk))
            if global_hit is not None:
                other_cids = [c for c in cid_map if c != global_hit[0]]
                if other_cids:
                    errors.append(
                        f"Global vs brand-scoped overlap conflict for {(attr, cat, nk)}: "
                        f"global -> '{global_hit[0]}' vs brand-scoped -> {other_cids}"
                    )
                continue

            all_cids_for_surface = brand_scoped_by_attr_nk[(attr, nk)]
            if len(all_cids_for_surface) == 1:
                only_cid = next(iter(all_cids_for_surface))
                only_entry = self.concepts[only_cid]
                if only_entry.export_global_key and not only_entry.requires_brand_scope:
                    owner_brands, rel, rule_id = cid_map[only_cid]
                    self._unique_series_global[(attr, cat, nk)] = (only_cid, owner_brands, rel, rule_id)
                else:
                    self._colliding_brand_keys.add((attr, cat, nk))
            else:
                # Multiple brands share this normalized_key (via canonical or synonym):
                # ALWAYS require brand scope so brandless lookup never guesses a brand!
                self._colliding_brand_keys.add((attr, cat, nk))
                if (attr, nk) not in warned_series_nks:
                    if any(self.concepts[c].export_global_key for c in all_cids_for_surface):
                        warned_series_nks.add((attr, nk))
                        warnings.append(
                            f"Cross-brand series synonym collision on {nk!r} across "
                            f"{sorted(all_cids_for_surface)} (enforced brand-scoped lookup)"
                        )

        self.warnings = tuple(sorted(warnings))

        if errors:
            raise LexiconValidationError("Official v3 lexicon validation failed:\n- " + "\n- ".join(errors[:50]))

    # ------------------------------------------------------------------
    # Synthetic fixture loader & validator (retained for unit tests)
    # ------------------------------------------------------------------

    def _init_synthetic_fixture(self, raw_data: dict[str, Any], *, verify_sha256: bool) -> None:
        self.schema_version = str(raw_data.get("schema_version") or "").strip()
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
        self.manifest_verified = bool(verify_sha256 and declared_sha == self.computed_sha256)

        self.attribute_rules = dict(raw_data.get("attribute_rules") or {})
        self.category_attributes = {
            str(k): [str(a) for a in v]
            for k, v in (raw_data.get("category_attributes") or {}).items()
        }
        self.vision_allowed_attributes = {
            str(k): {str(a) for a in v}
            for k, v in (raw_data.get("vision_allowed_attributes") or {}).items()
        }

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
                brand_scopes=(brand_cid,) if brand_cid else (),
                requires_brand_scope=False,
                export_global_key=True,
            )

        for cid, entry in self.concepts.items():
            if entry.brand_concept_id and entry.brand_concept_id not in self.concepts:
                errors.append(f"Concept '{cid}' references unknown brand_concept_id '{entry.brand_concept_id}'")
            if entry.parent_concept_id:
                if entry.parent_concept_id not in self.concepts:
                    errors.append(f"Concept '{cid}' references unknown parent_concept_id '{entry.parent_concept_id}'")
                elif entry.parent_concept_id == cid:
                    errors.append(f"Self-parent cycle on concept '{cid}'")

        self.hierarchy_edges = tuple(
            sorted((cid, e.parent_concept_id) for cid, e in self.concepts.items() if e.parent_concept_id)
        )
        self._detect_parent_cycles(errors)

        all_exprs: list[ExpressionEntry] = []
        for entry in self.concepts.values():
            if entry.deprecated:
                continue
            for attr in entry.attributes:
                nk = normalize_format(entry.canonical_label, attr_code=attr, config=self.norm_config)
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
                nk = normalize_format(surface, attr_code=attr, config=self.norm_config)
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

        brand_scoped_series_map: dict[tuple[str, str, str], dict[str, tuple[tuple[str, ...], str, str]]] = {}
        brand_scoped_by_attr_nk: dict[tuple[str, str], set[str]] = defaultdict(set)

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
                        brand_scoped_by_attr_nk[(attr, ex.normalized_key)].add(ex.concept_id)
                        skey = (attr, cat, ex.normalized_key)
                        brand_scoped_series_map.setdefault(skey, {})[ex.concept_id] = (
                            (ex.brand_concept_id,),
                            ex.relation_type,
                            ex.rule_id,
                        )

        for (attr, cat, brand_cid, nk), (cid, _, _) in self._exact_index.items():
            if cat == "*":
                continue
            star_hit = self._exact_index.get((attr, "*", brand_cid, nk))
            if star_hit is not None and star_hit[0] != cid:
                errors.append(
                    f"Category wildcard overlap conflict for {(attr, cat, brand_cid, nk)}: "
                    f"global '*' -> '{star_hit[0]}' vs specific '{cat}' -> '{cid}'"
                )

        for (attr, cat, nk), cid_map in brand_scoped_series_map.items():
            global_hit = self._exact_index.get((attr, cat, None, nk))
            if global_hit is not None:
                other_cids = [c for c in cid_map if c != global_hit[0]]
                if other_cids:
                    errors.append(
                        f"Global vs brand-scoped overlap conflict for {(attr, cat, nk)}: "
                        f"global -> '{global_hit[0]}' vs brand-scoped -> {other_cids}"
                    )
                continue

            all_cids_for_surface = brand_scoped_by_attr_nk[(attr, nk)]
            if len(all_cids_for_surface) == 1:
                only_cid = next(iter(cid_map.keys()))
                owner_brands, rel, rule_id = cid_map[only_cid]
                self._unique_series_global[(attr, cat, nk)] = (only_cid, owner_brands, rel, rule_id)
            else:
                self._colliding_brand_keys.add((attr, cat, nk))

        if errors:
            raise LexiconValidationError("Lexicon validation failed:\n- " + "\n- ".join(errors))

    # ------------------------------------------------------------------
    # Common helpers & queries
    # ------------------------------------------------------------------

    def _detect_parent_cycles(self, errors: list[str]) -> None:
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

    def _attr_exports_unique_global(self, attr_code: str) -> bool:
        rule = self.attribute_rules.get(attr_code) or {}
        if "unique_series_export_global" in rule:
            return bool(rule["unique_series_export_global"])
        return attr_code == "series"

    def is_open_value_attr(self, attr_code: str) -> bool:
        rule = self.attribute_rules.get(attr_code) or {}
        if "value_mode" in rule:
            return str(rule["value_mode"]) == "open_value"
        return attr_code in self.open_value_rules or attr_code in ALL_OPEN_VALUE_ATTRS

    def open_value_key_prefix(self, attr_code: str) -> str:
        rule = self.attribute_rules.get(attr_code) or {}
        if "key_prefix" in rule and rule["key_prefix"] is not None:
            return str(rule["key_prefix"])
        return f"open:{attr_code}:"

    def resolve_concept_id(self, attr_code: str, concept_id: str) -> str:
        """Resolve canonical comparison concept_id (maps `hw_*` hardware_color -> `color_*` via R5.3)."""
        if attr_code == "hardware_color":
            entry = self.concepts.get(concept_id)
            if entry is not None and entry.maps_to_color_concept_id:
                return entry.maps_to_color_concept_id
        return concept_id

    def is_concept_applicable(self, attr_code: str, concept_id: str) -> bool:
        """Check whether `concept_id` is valid for `attr_code` (allowing `color_*` on `hardware_color`)."""
        entry = self.concepts.get(concept_id)
        if entry is None or entry.deprecated:
            return False
        if attr_code in entry.attributes:
            return True
        if attr_code == "hardware_color" and "color" in entry.attributes:
            return True
        return False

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
        return "cat_non_target"

    def series_scope_counts(self) -> dict[str, int]:
        total = 0
        req_brand = 0
        exp_global = 0
        for e in self.concepts.values():
            if "series" in e.attributes:
                total += 1
                if e.requires_brand_scope:
                    req_brand += 1
                if e.export_global_key:
                    exp_global += 1
        return {
            "total_series_concepts": total,
            "requires_brand_scope": req_brand,
            "export_global_key": exp_global,
            "indexed_unique_global_keys": len(self._unique_series_global),
            "indexed_brand_required_keys": len(self._colliding_brand_keys),
        }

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
           `brand_concept_id` is None OR belongs to the series's owning brand_scopes (conflicting
           known brand returns `scope_mismatch`).
        4. If key exists for a brand-required / colliding series and `brand_concept_id` is None
           -> `ambiguous_brand_required`.
        5. If key exists for `attr_code` under a different category/brand scope -> `scope_mismatch`.
        6. Otherwise -> `oov`.
        """
        norm = normalize_format(raw_value, attr_code=attr_code, config=self.norm_config)

        # Open-value attributes use deterministic public parsing rules from open_value_rules.json
        if self.is_open_value_attr(attr_code):
            res = parse_open_value(
                attr_code,
                raw_value,
                key_prefix=self.open_value_key_prefix(attr_code),
                norm_config=self.norm_config,
                open_rules=self.open_value_rules,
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
            cat_entry = self.concepts.get(category)
            if cat_entry is not None and cat_entry.canonical_label != category:
                cat_candidates.append(cat_entry.canonical_label)
        cat_candidates.append("*")

        # 1. Brand-scoped exact match
        if brand_concept_id is not None:
            for cscope in cat_candidates:
                hit = self._exact_index.get((attr_code, cscope, brand_concept_id, norm))
                if hit is not None:
                    raw_cid, rel, rule_id = hit
                    return LookupResult(
                        matched=True,
                        concept_id=self.resolve_concept_id(attr_code, raw_cid),
                        normalized_key=norm,
                        reason="hit_concept",
                        relation_type=rel,
                        rule_id=rule_id,
                        raw_concept_id=raw_cid,
                    )

        # 2. Explicit global unscoped match (brand=None)
        for cscope in cat_candidates:
            hit = self._exact_index.get((attr_code, cscope, None, norm))
            if hit is not None:
                raw_cid, rel, rule_id = hit
                return LookupResult(
                    matched=True,
                    concept_id=self.resolve_concept_id(attr_code, raw_cid),
                    normalized_key=norm,
                    reason="hit_concept",
                    relation_type=rel,
                    rule_id=rule_id,
                    raw_concept_id=raw_cid,
                )

        # 3. Unique-series global export
        for cscope in cat_candidates:
            uhit = self._unique_series_global.get((attr_code, cscope, norm))
            if uhit is not None:
                raw_cid, owner_brands, rel, rule_id = uhit
                if brand_concept_id is None or brand_concept_id in owner_brands:
                    return LookupResult(
                        matched=True,
                        concept_id=self.resolve_concept_id(attr_code, raw_cid),
                        normalized_key=norm,
                        reason="hit_concept",
                        relation_type=rel,
                        rule_id=rule_id,
                        raw_concept_id=raw_cid,
                    )
                return LookupResult(
                    matched=False,
                    concept_id=None,
                    normalized_key=norm,
                    reason="scope_mismatch",
                )

        # 4. Colliding or brand-required series without brand evidence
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


def load_lexicon(
    path: str | Path,
    *,
    verify_sha256: bool = True,
    open_value_rules_path: str | Path | None = None,
    normalization_rules_path: str | Path | None = None,
    manifest_path: str | Path | None = None,
) -> ConceptLexicon:
    """Load either an official v3 public bundle (directory or `concepts.json`) or a synthetic fixture."""
    p = Path(path).expanduser().resolve()
    if p.is_dir():
        bundle_dir = p
        concepts_path = p / "concepts.json"
        if not concepts_path.is_file():
            raise LexiconValidationError(f"Directory '{p}' does not contain 'concepts.json'.")
    else:
        concepts_path = p
        bundle_dir = p.parent
        if not concepts_path.is_file():
            raise LexiconValidationError(f"Lexicon file not found: {concepts_path}")

    raw = json.loads(concepts_path.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and raw.get("schema_version") == "attr-lexicon-v3":
        return ConceptLexicon(raw, verify_sha256=verify_sha256)

    # Official v3 bundle: resolve sibling files unless explicitly overridden
    open_p = Path(open_value_rules_path).expanduser().resolve() if open_value_rules_path else (bundle_dir / "open_value_rules.json")
    norm_p = Path(normalization_rules_path).expanduser().resolve() if normalization_rules_path else (bundle_dir / "normalization_and_rules.json")
    man_p = Path(manifest_path).expanduser().resolve() if manifest_path else (bundle_dir / "manifest.json")

    open_data = json.loads(open_p.read_text(encoding="utf-8")) if open_p.is_file() else None
    norm_data = json.loads(norm_p.read_text(encoding="utf-8")) if norm_p.is_file() else None
    man_data = json.loads(man_p.read_text(encoding="utf-8")) if man_p.is_file() else None

    lex = ConceptLexicon(
        raw,
        verify_sha256=verify_sha256,
        open_value_rules_data=open_data,
        normalization_rules_data=norm_data,
        manifest_data=man_data,
        bundle_dir=bundle_dir,
    )
    if man_p.is_file():
        lex.manifest_sha256 = compute_file_sha256(man_p)
    return lex


_GRANDFATHERED_DIAL_SHAPE_EQUIV: frozenset[str] = frozenset({"shape_rectangle", "shape_rectangular"})


@dataclass(frozen=True, slots=True)
class EquivalenceGroup:
    """Single approved concept-equivalence group mapping synonymous concepts onto one primary ID."""

    group_id: str
    attr: str
    primary_id: str
    member_ids: tuple[str, ...]
    brand_scope: str | None = None


@dataclass(frozen=True, slots=True)
class EquivalenceTable:
    """Validated 3.0.8 concept equivalence table for A6/A7/A12 scoring-time folding only."""

    version: str
    sha256: str
    groups: tuple[EquivalenceGroup, ...]
    concept_to_primary: Mapping[str, str]
    group_by_concept: Mapping[str, str]

    def fold(self, concept_id: str | None) -> str | None:
        if concept_id is None:
            return None
        return self.concept_to_primary.get(concept_id, concept_id)


def parse_equivalence_table(
    raw: Mapping[str, Any],
    *,
    lexicon: ConceptLexicon | None = None,
    sha256: str | None = None,
) -> EquivalenceTable:
    """Parse and validate equivalence.json (rejects pending/parent-child leaks, cycles, cross-attr, cross-brand, hierarchy collapse)."""
    if not isinstance(raw, Mapping):
        raise LexiconValidationError("Equivalence table root must be a JSON object.")
    for forbidden in ("pending_review", "parent_child_relations"):
        if raw.get(forbidden):
            raise LexiconValidationError(
                f"Equivalence table must contain only approved equivalence groups, found {forbidden!r}."
            )
    raw_groups = raw.get("groups")
    if not isinstance(raw_groups, list):
        raise LexiconValidationError("Equivalence table requires a 'groups' list.")

    computed_sha = sha256 or hashlib.sha256(
        json.dumps(dict(raw), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    version = str(raw.get("version") or "").strip()

    groups: list[EquivalenceGroup] = []
    concept_to_primary: dict[str, str] = {}
    group_by_concept: dict[str, str] = {}
    primaries_seen: set[str] = set()
    errors: list[str] = []

    for idx, g in enumerate(raw_groups):
        if not isinstance(g, Mapping):
            errors.append(f"groups[{idx}] must be an object")
            continue
        gid = str(g.get("group_id") or f"EQ_{idx + 1}").strip()
        attr = str(g.get("attr") or "").strip()
        pid = str(g.get("primary_id") or g.get("suggested_primary_id") or "").strip()
        raw_mids = g.get("member_ids")
        if raw_mids is None and isinstance(g.get("members"), list):
            raw_mids = [m.get("concept_id") if isinstance(m, Mapping) else m for m in g["members"]]
        if not isinstance(raw_mids, list):
            errors.append(f"{gid}: member_ids must be a list")
            continue
        mids = [str(x).strip() for x in raw_mids if str(x).strip()]
        bscope = str(g["brand_scope"]).strip() if g.get("brand_scope") else None

        if not attr or not pid:
            errors.append(f"{gid}: missing attr or primary_id")
            continue
        if len(mids) < 2 or len(set(mids)) != len(mids):
            errors.append(f"{gid}: member_ids must contain >= 2 unique concept IDs")
            continue
        if pid not in mids:
            errors.append(f"{gid}: primary_id {pid!r} not in member_ids")
            continue

        # Multi-target / cycle guards across groups
        for mid in mids:
            if mid in concept_to_primary:
                errors.append(
                    f"{gid}: duplicate concept {mid!r} already mapped in {group_by_concept[mid]}"
                )
        if pid in primaries_seen or pid in concept_to_primary:
            errors.append(f"{gid}: cycle or multi-hop primary {pid!r}")

        if lexicon is not None:
            member_brand_sets: list[tuple[str, ...]] = []
            for mid in mids:
                entry = lexicon.concepts.get(mid)
                if entry is None:
                    errors.append(f"{gid}: unknown concept_id {mid!r}")
                    continue
                if attr not in entry.attributes:
                    errors.append(f"{gid}: concept {mid!r} lacks attr {attr!r} ({entry.attributes})")
                member_brand_sets.append(tuple(sorted(entry.brand_scopes)))
                if bscope and entry.brand_scopes and bscope not in entry.brand_scopes:
                    errors.append(f"{gid}: concept {mid!r} brand_scopes={entry.brand_scopes} != {bscope!r}")
            if member_brand_sets and len(set(member_brand_sets)) != 1:
                errors.append(f"{gid}: cross-brand equivalence disallowed: {member_brand_sets}")

            is_grandfathered = attr == "dial_shape" and frozenset(mids) == _GRANDFATHERED_DIAL_SHAPE_EQUIV
            if not is_grandfathered:
                for i in range(len(mids)):
                    for j in range(i + 1, len(mids)):
                        if lexicon.are_hierarchically_related(mids[i], mids[j]):
                            errors.append(
                                f"{gid}: hierarchy collapse disallowed between {mids[i]!r} and {mids[j]!r}"
                            )

        for mid in mids:
            concept_to_primary[mid] = pid
            group_by_concept[mid] = gid
        primaries_seen.add(pid)
        groups.append(
            EquivalenceGroup(
                group_id=gid,
                attr=attr,
                primary_id=pid,
                member_ids=tuple(mids),
                brand_scope=bscope,
            )
        )

    for target in set(concept_to_primary.values()):
        if concept_to_primary.get(target) != target:
            errors.append(f"Cycle or multi-hop target detected for primary_id {target!r}")

    if errors:
        raise LexiconValidationError("; ".join(errors[:10]))

    return EquivalenceTable(
        version=version,
        sha256=computed_sha,
        groups=tuple(groups),
        concept_to_primary=concept_to_primary,
        group_by_concept=group_by_concept,
    )


def load_equivalence_table(
    path: str | Path,
    *,
    lexicon: ConceptLexicon | None = None,
) -> EquivalenceTable:
    p = Path(path).expanduser().resolve()
    if not p.is_file():
        raise LexiconValidationError(f"Equivalence table file not found: {p}")
    raw = json.loads(p.read_text(encoding="utf-8"))
    return parse_equivalence_table(raw, lexicon=lexicon, sha256=compute_file_sha256(p))
