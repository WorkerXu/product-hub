"""V4 declarative profile loader, validator, compiler, and SQLite publisher.

Contains zero domain vocabulary: all categories, attributes, field contracts,
synonyms, and validation rules are loaded from external profile configuration
files or persisted SQLite profile records.
"""

from __future__ import annotations

from contextlib import closing
from copy import deepcopy
from dataclasses import dataclass, field, replace
import hashlib
import json
from pathlib import Path
from typing import Any
import uuid

from geefox_actuator.models.events import utc_now_iso
from product_intel.parsers import normalize_alias_key
from product_intel.store import ProductIntelStore
from product_intel.v4_compiled_rules import (
    CompiledAttrParse,
    CompiledRouteIndex,
    compile_attr_parse,
    compile_binding_meta,
    compile_route_index,
)
from product_intel.v4_lexicon import V4PublicLexicon, load_v4_public_lexicon
from product_intel.v4_visual_config import (
    V4_VISUAL_PROFILE_DIR,
    V4ProfileValidationError,
    VisualContract,
    apply_image_configs,
    compile_visual_contract,
    validate_visual_tree,
)


DEFAULT_V4_PROFILE_DIR = Path(__file__).resolve().parent / "profiles" / "v4"
MAX_PIXEL_PARAMS = 5


@dataclass(frozen=True, slots=True)
class VocabEntry:
    group_code: str
    canonical_name: str
    attr_code: str
    scope_key: str
    raw_alias: str


@dataclass(slots=True)
class CompiledBranch:
    node_id: str
    name: str
    route_attr_code: str
    route_canonical_name: str
    sort_order: int
    terminal: bool
    disabled_attr_codes: tuple[str, ...]
    effective_attrs: list[dict[str, Any]]
    effective_attrs_by_code: dict[str, dict[str, Any]]
    compiled_attr_parse: dict[str, CompiledAttrParse] = field(default_factory=dict)
    prompt_cache: dict[tuple[str, ...], tuple[str, dict[str, Any]]] = field(default_factory=dict)
    refine_cache: dict[tuple[str, str], Any] = field(default_factory=dict)


@dataclass(slots=True)
class CompiledV4Profile:
    profile_id: str
    profile_name: str
    profile_version: int
    root_node_id: str
    schema_version: str
    digests: dict[str, str]
    global_config: dict[str, Any]
    unknown_sentinels: frozenset[str]
    default_negative_sentinels: frozenset[str]
    explicit_other_tokens: frozenset[str]
    pixel_params: dict[str, Any]
    route_attr: dict[str, Any]
    route_config: dict[str, Any]
    terminal_category: str
    target_categories: tuple[str, ...]
    root_attrs_by_code: dict[str, dict[str, Any]]
    branches_by_category: dict[str, CompiledBranch]
    bindings_by_dataset: dict[str, dict[str, Any]]
    vocab_by_attr_scope: dict[tuple[str, str], dict[str, VocabEntry]]
    approved_groups: list[dict[str, Any]]
    lexicon: V4PublicLexicon | None = None
    compiled_route: CompiledRouteIndex | None = None
    route_prompt_schema: tuple[str, dict[str, Any]] | None = None
    vocab_aliases_by_group: dict[tuple[str, str, str], tuple[str, ...]] = field(default_factory=dict)
    vocab_loose_by_group: dict[tuple[str, str, str], tuple[str, ...]] = field(default_factory=dict)
    visual_contract: VisualContract | None = None
    rule_bindings: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)

    def binding_for(self, dataset, rule=None):
        if self.rule_bindings:
            selected = self.rule_bindings.get((dataset, rule))
            if selected:
                return selected
            if dataset not in self.bindings_by_dataset and any(ds == dataset for ds, _ in self.rule_bindings):
                raise V4ProfileValidationError("No matching rule binding")
        return self.bindings_by_dataset.get(dataset)


def scoped_profile(profile, scope):
    """Use one binding for field extraction, routing and the precompiled M1 indices."""
    if "textFields" not in scope:
        return profile
    ds = scope["datasetName"]
    rule = scope.get("bindingRule", scope.get("ruleId"))
    original = profile.bindings_by_dataset.get(ds)
    selected = profile.rule_bindings.get((ds, rule)) or original or {}
    binding = dict(selected, datasetName=ds, textFields=scope["textFields"],
                   imageFields=scope["imageFields"], ruleId=rule)
    if original == binding and not profile.rule_bindings:
        return profile
    route = profile.compiled_route
    if route:
        meta = compile_binding_meta(ds, binding)
        route = replace(route, bindings_meta={**route.bindings_meta, ds: meta})
    return replace(profile, bindings_by_dataset={**profile.bindings_by_dataset, ds: binding},
                   compiled_route=route, rule_bindings={})


def _canonical_digest(obj: Any) -> str:
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def compute_bundle_digests(bundle: dict[str, Any]) -> dict[str, str]:
    """Compute deterministic logic, extraction-policy, vocab, and overall bundle digests."""
    prof_meta = bundle.get("profile") or {}
    logic_payload = {
        "schemaVersion": bundle.get("schemaVersion", "v4.1"),
        "profile": {
            "name": str(prof_meta.get("name") or ""),
            "description": str(prof_meta.get("description") or ""),
            "discoverUndiscovered": bool(prof_meta.get("discoverUndiscovered", False)),
        },
        "globalConfig": bundle.get("globalConfig") or {},
        "bindings": sorted(
            [
                {
                    "datasetName": str(b.get("datasetName") or ""),
                    "ruleId": b.get("ruleId"),
                    "textFields": list(b.get("textFields") or []),
                    "imageFields": list(b.get("imageFields") or []),
                    "fieldContracts": b.get("fieldContracts") or {},
                }
                for b in (bundle.get("bindings") or [])
            ],
            key=lambda x: (x["datasetName"], (x["ruleId"] or "") if bundle.get("schemaVersion") == "v4.2" else ""),
        ),
        "branches": sorted(
            [
                {
                    "name": b.get("name"),
                    "routeAttrCode": b.get("routeAttrCode"),
                    "routeCanonicalName": b.get("routeCanonicalName"),
                    "sortOrder": int(b.get("sortOrder", 0)),
                    "terminal": bool(b.get("terminal", False)),
                    **({"enabled": False} if bundle.get("schemaVersion") == "v4.2" and b.get("enabled") is False else {}),
                    "disabledAttrCodes": list(b.get("disabledAttrCodes") or []),
                }
                for b in (bundle.get("branches") or [])
            ],
            key=lambda x: (int(x.get("sortOrder", 0)), str(x.get("routeCanonicalName") or "")),
        ),
    }
    def _norm_attr_for_digest(a: dict[str, Any]) -> dict[str, Any]:
        return {
            "code": str(a.get("code") or ""),
            "label": str(a.get("label") or ""),
            "description": str(a.get("description") or ""),
            "extractionHint": str(a.get("extractionHint") or ""),
            "required": bool(a.get("required", False)),
            "multiValue": bool(a.get("multiValue", False)),
            "enabled": bool(a.get("enabled", True)),
            "sortOrder": int(a.get("sortOrder", 0)),
            "valueType": str(a.get("valueType") or "text"),
            "parseConfig": {k: v for k, v in (a.get("parseConfig") or {}).items() if k != "_v4Meta"},
            "imagePolicy": str(a.get("imagePolicy") or "never"),
            "imageConfig": a.get("imageConfig") or {},
            "groupingMode": str(a.get("groupingMode") or "exact_dict"),
            "groupingConfig": a.get("groupingConfig") or {},
            "extractionStrategy": str(a.get("extractionStrategy") or "standard_guided"),
            "scopeAttrCodes": list(a.get("scopeAttrCodes") or []),
            "sourceFieldHints": list(a.get("sourceFieldHints") or []),
        }

    extraction_payload = {
        "rootAttributes": sorted(
            [_norm_attr_for_digest(a) for a in (bundle.get("rootAttributes") or [])],
            key=lambda x: (x["sortOrder"], x["code"]),
        ),
        "branchAttributes": sorted(
            [
                {
                    "routeCanonicalName": b.get("routeCanonicalName"),
                    "attributes": sorted(
                        [_norm_attr_for_digest(a) for a in (b.get("attributes") or [])],
                        key=lambda x: (x["sortOrder"], x["code"]),
                    ),
                }
                for b in (bundle.get("branches") or [])
            ],
            key=lambda x: str(x.get("routeCanonicalName") or ""),
        ),
    }
    vocab_payload = sorted(
        [
            {
                "attrCode": str(g.get("attrCode") or ""),
                "scopeKey": str(g.get("scopeKey") or ""),
                "groupCode": str(g.get("groupCode") or ""),
                "canonicalName": str(g.get("canonicalName") or ""),
                "status": str(g.get("status") or "active"),
                "normalizedAliases": sorted(
                    {
                        normalize_alias_key(str(x))
                        for x in [g.get("canonicalName"), *(g.get("aliases") or [])]
                        if normalize_alias_key(str(x))
                    }
                ),
            }
            for g in (bundle.get("vocabGroups") or [])
        ],
        key=lambda x: (x["attrCode"], x["scopeKey"], x["groupCode"]),
    )
    logic_d = _canonical_digest(logic_payload)
    ext_d = _canonical_digest(extraction_payload)
    vocab_d = _canonical_digest(vocab_payload)
    lex_path = (bundle.get("globalConfig") or {}).get("publicLexiconPath")
    lex_meta: dict[str, str] = {}
    if lex_path:
        lex_obj = load_v4_public_lexicon(lex_path)
        if lex_obj is not None:
            lex_meta = {
                "lexiconVersion": lex_obj.version,
                "lexiconManifestSha256": lex_obj.manifest_sha256,
            }
    bundle_d = _canonical_digest({"logic": logic_d, "extraction": ext_d, "vocab": vocab_d, **lex_meta})
    out = {
        "logicConfigDigest": logic_d,
        "extractionPolicyDigest": ext_d,
        "vocabDigest": vocab_d,
        "bundleDigest": bundle_d,
    }
    out.update(lex_meta)
    return out


def load_v4_bundle_from_dir(
    profile_dir: str | Path = DEFAULT_V4_PROFILE_DIR,
    *,
    lexicon_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Load a modular V4 profile directory (profile.json + branches/* + public lexicon or vocab/*)."""
    base = Path(profile_dir).expanduser().resolve()
    root_file = base / "profile.json"
    if not root_file.is_file():
        raise FileNotFoundError(f"V4 profile manifest not found: {root_file}")
    manifest = json.loads(root_file.read_text(encoding="utf-8"))
    overlay = None
    if "baseProfile" in manifest:
        overlay = manifest
        required_keys = {"schemaVersion", "baseProfile", "globalConfig", "imageConfigs", "branchImageConfigs"}
        optional_keys = {"disabledVisualSlots"}
        if not (required_keys <= set(overlay) <= (required_keys | optional_keys)):
            raise V4ProfileValidationError("Unexpected visual profile fields")
        base_file = (base / overlay["baseProfile"]).resolve()
        base = base_file.parent
        manifest = json.loads(base_file.read_text(encoding="utf-8"))
        manifest["schemaVersion"] = overlay["schemaVersion"]
        manifest["globalConfig"].update(overlay["globalConfig"])

    global_cfg = deepcopy(manifest.get("globalConfig") or {})
    if lexicon_dir is not None:
        global_cfg["publicLexiconPath"] = str(Path(lexicon_dir).expanduser().resolve())

    branches: list[dict[str, Any]] = []
    if isinstance(manifest.get("branches"), list):
        branches.extend(deepcopy(manifest["branches"]))
    for rel in manifest.get("branchFiles") or []:
        bf = (base / str(rel)).resolve()
        if not bf.is_file():
            raise FileNotFoundError(f"V4 branch file not found: {bf}")
        branches.append(json.loads(bf.read_text(encoding="utf-8")))
    if overlay is not None:
        apply_image_configs(overlay, manifest["rootAttributes"], branches)

    vocab_groups: list[dict[str, Any]] = []
    if isinstance(manifest.get("vocabGroups"), list):
        vocab_groups.extend(deepcopy(manifest["vocabGroups"]))
    for rel in manifest.get("vocabFiles") or []:
        vf = (base / str(rel)).resolve()
        if not vf.is_file():
            raise FileNotFoundError(f"V4 vocab file not found: {vf}")
        vdata = json.loads(vf.read_text(encoding="utf-8"))
        for block in vdata.get("groups") or []:
            attr_codes = [str(c).strip() for c in (block.get("attrCodes") or []) if str(c).strip()]
            scope_key = str(block.get("scopeKey") or "").strip()
            for item in block.get("items") or []:
                for ac in attr_codes:
                    vocab_groups.append(
                        {
                            "attrCode": ac,
                            "scopeKey": scope_key,
                            "groupCode": str(item.get("groupCode") or "").strip(),
                            "canonicalName": str(item.get("canonicalName") or "").strip(),
                            "status": str(item.get("status") or "active").strip(),
                            "aliases": [str(a).strip() for a in (item.get("aliases") or []) if str(a).strip()],
                        }
                    )

    if not vocab_groups and global_cfg.get("publicLexiconPath"):
        lex = load_v4_public_lexicon(global_cfg["publicLexiconPath"], base_dir=base)
        if lex is not None:
            vocab_groups = lex.export_vocab_groups()

    bundle: dict[str, Any] = {
        "schemaVersion": str(manifest.get("schemaVersion") or "v4.1"),
        "profile": deepcopy(manifest.get("profile") or {}),
        "globalConfig": global_cfg,
        "bindings": deepcopy(manifest.get("bindings") or []),
        "rootAttributes": deepcopy(manifest.get("rootAttributes") or []),
        "branches": branches,
        "vocabGroups": vocab_groups,
    }
    bundle["digests"] = compute_bundle_digests(bundle)
    return bundle


def _check_dependency_cycles(graph: dict[str, list[str]], label: str) -> None:
    visiting: set[str] = set()
    visited: set[str] = set()

    def _dfs(node: str, trail: list[str]) -> None:
        if node in visiting:
            cycle = " -> ".join([*trail, node])
            raise V4ProfileValidationError(f"Cyclic {label} dependency detected: {cycle}")
        if node in visited:
            return
        visiting.add(node)
        for nxt in graph.get(node) or []:
            if nxt in graph:
                _dfs(nxt, [*trail, node])
        visiting.remove(node)
        visited.add(node)

    for start in sorted(graph.keys()):
        if start not in visited:
            _dfs(start, [])


def _expand_branch_effective_attrs(
    root_attrs: list[dict[str, Any]],
    branch: dict[str, Any],
    route_attr_code: str,
) -> list[dict[str, Any]]:
    disabled = {str(c).strip() for c in (branch.get("disabledAttrCodes") or []) if str(c).strip()}
    if branch.get("enabled") is False:
        return []
    merged: dict[str, dict[str, Any]] = {}
    for attr in root_attrs:
        code = str(attr.get("code") or "").strip()
        if not code or code == route_attr_code or code in disabled:
            continue
        if not attr.get("enabled", True):
            continue
        merged[code] = deepcopy(attr)
    for attr in branch.get("attributes") or []:
        code = str(attr.get("code") or "").strip()
        if not code or code in disabled:
            continue
        if not attr.get("enabled", True):
            merged.pop(code, None)
            continue
        merged[code] = deepcopy(attr)
    for attr in merged.values():
        image = attr.get("imageConfig") or {}
        if not isinstance(image, dict):
            raise V4ProfileValidationError("Invalid imageConfig")
        if "byCategory" in image:
            if set(image) != {"byCategory"} or not isinstance(image["byCategory"], dict):
                raise V4ProfileValidationError("Invalid inherited imageConfig")
            attr["imageConfig"] = image["byCategory"].get(branch["routeCanonicalName"], {})
    return sorted(merged.values(), key=lambda a: (int(a.get("sortOrder", 0)), str(a.get("code", ""))))


def validate_v4_bundle(
    bundle: dict[str, Any],
    *,
    lexicon: V4PublicLexicon | None = None,
) -> None:
    """Validate structural integrity, visual permissions, public-lexicon alignment, scope cycles, and alias uniqueness."""
    _validate_v4_bundle(bundle, lexicon)


def _validate_v4_bundle(bundle, lexicon) -> VisualContract | None:
    if not isinstance(bundle, dict):
        raise V4ProfileValidationError("Profile bundle must be a dict.")

    global_cfg = bundle.get("globalConfig") or {}
    schema = bundle.get("schemaVersion", "v4.1")
    if schema not in ("v4.1", "v4.2") or ("visualCompletion" in global_cfg) != (schema == "v4.2"):
        raise V4ProfileValidationError("Invalid schemaVersion or conflicting visualCompletion")
    visual = schema == "v4.2"
    if visual:
        validate_visual_tree(bundle)
    lex = lexicon
    if lex is None and global_cfg.get("publicLexiconPath"):
        lex = load_v4_public_lexicon(global_cfg["publicLexiconPath"])

    pixel_params = global_cfg.get("pixelParams") or {}
    if isinstance(pixel_params, dict) and len(pixel_params) > MAX_PIXEL_PARAMS:
        raise V4ProfileValidationError(
            f"pixelParams has {len(pixel_params)} keys; maximum allowed is {MAX_PIXEL_PARAMS}."
        )

    root_attrs = list(bundle.get("rootAttributes") or [])
    if not root_attrs:
        raise V4ProfileValidationError("Profile bundle must define at least one root attribute.")

    root_codes: set[str] = set()
    route_attr: dict[str, Any] | None = None
    for attr in root_attrs:
        code = str(attr.get("code") or "").strip()
        if not code:
            raise V4ProfileValidationError("Root attribute missing code.")
        if code in root_codes:
            raise V4ProfileValidationError(f"Duplicate root attribute code: {code}")
        root_codes.add(code)
        gcfg = attr.get("groupingConfig") or {}
        if gcfg.get("archetype") == "route" or isinstance((attr.get("parseConfig") or {}).get("routeConfig"), dict):
            if visual and route_attr is not None:
                raise V4ProfileValidationError("Multiple route attributes")
            route_attr = attr

    if route_attr is None:
        raise V4ProfileValidationError("Root attributes must declare a route attribute with routeConfig.")

    route_attr_code = str(route_attr["code"])
    route_cfg = (route_attr.get("parseConfig") or {}).get("routeConfig") or {}
    terminal_cat = str(route_cfg.get("terminalCategory") or "").strip()
    target_cats = [str(c).strip() for c in (route_cfg.get("targetCategories") or []) if str(c).strip()]
    if not target_cats:
        raise V4ProfileValidationError("routeConfig.targetCategories must be non-empty.")
    if not terminal_cat:
        raise V4ProfileValidationError("routeConfig.terminalCategory must be non-empty.")
    if terminal_cat in target_cats:
        raise V4ProfileValidationError("terminalCategory must not appear inside targetCategories.")

    branches = list(bundle.get("branches") or [])
    if not branches:
        raise V4ProfileValidationError("Profile bundle must define branch nodes.")

    branch_names: set[str] = set()
    effective = {}
    has_terminal = False
    for b in branches:
        cname = str(b.get("routeCanonicalName") or b.get("name") or "").strip()
        if not cname:
            raise V4ProfileValidationError("Branch missing routeCanonicalName.")
        if cname in branch_names:
            raise V4ProfileValidationError(f"Duplicate branch routeCanonicalName: {cname}")
        branch_names.add(cname)

        is_term = bool(b.get("terminal", False))
        if is_term:
            if cname != terminal_cat:
                raise V4ProfileValidationError(
                    f"Terminal branch '{cname}' does not match routeConfig.terminalCategory '{terminal_cat}'."
                )
            has_terminal = True
            if b.get("attributes"):
                raise V4ProfileValidationError(f"Terminal branch '{cname}' must not define extraction attributes.")
            continue

        if cname not in target_cats:
            raise V4ProfileValidationError(f"Branch '{cname}' is not listed in routeConfig.targetCategories.")

        if visual:
            codes = [a.get("code") for a in b.get("attributes", [])]
            if (len(codes) != len(set(codes)) or route_attr_code in codes or not all(codes)
                    or b.get("routeAttrCode") != route_attr_code):
                raise V4ProfileValidationError(f"Invalid branch attributes for {cname}")
        eff_attrs = _expand_branch_effective_attrs(root_attrs, b, route_attr_code)
        effective[cname] = eff_attrs
        eff_codes = {str(a["code"]) for a in eff_attrs}

        # Validate per-attribute visual permission & dependency graph
        scope_graph: dict[str, list[str]] = {}
        derive_graph: dict[str, list[str]] = {}
        for attr in eff_attrs:
            acode = str(attr["code"])
            pcfg = attr.get("parseConfig") or {}
            img_policy = str(attr.get("imagePolicy") or "never").strip().lower()
            if pcfg.get("textOnly") and img_policy != "never":
                raise V4ProfileValidationError(
                    f"Visual permission violation on '{cname}.{acode}': textOnly=true cannot have imagePolicy='{img_policy}'."
                )
            if not visual and lex is not None and img_policy != "never":
                if cname in lex.vision_allowed_attributes and acode not in lex.vision_allowed_for(cname):
                    raise V4ProfileValidationError(
                        f"Visual permission violation on '{cname}.{acode}': not in public lexicon R2.2 image_allowed."
                    )
                icfg = attr.get("imageConfig") or {}
                vschema = icfg.get("visualSchema") if isinstance(icfg, dict) else None
                if isinstance(vschema, dict):
                    vfield = str(icfg.get("valueField") or "value")
                    vprops = vschema.get("properties") if isinstance(vschema.get("properties"), dict) else {}
                    fspec = vprops.get(vfield) if isinstance(vprops.get(vfield), dict) else {}
                    raw_enum = fspec.get("enum")
                    if isinstance(raw_enum, list):
                        abstain_tokens = {
                            str(t).strip()
                            for t in (
                                "MISSING",
                                icfg.get("abstainToken"),
                                *(icfg.get("abstainTokens") or ()),
                            )
                            if t is not None and str(t).strip()
                        }
                        for ev in raw_enum:
                            if ev is None:
                                continue
                            s_ev = str(ev).strip()
                            if not s_ev or s_ev in abstain_tokens:
                                continue
                            lhit = lex.lookup(acode, s_ev, category=cname)
                            if not lhit.matched:
                                raise V4ProfileValidationError(
                                    f"Visual schema enum violation on '{cname}.{acode}': value {s_ev!r} "
                                    f"not in public lexicon ({lhit.reason})."
                                )
            scopes = [str(s).strip() for s in (attr.get("scopeAttrCodes") or []) if str(s).strip()]
            for sc in scopes:
                if sc not in eff_codes and sc != route_attr_code:
                    raise V4ProfileValidationError(
                        f"Attribute '{cname}.{acode}' references unknown scopeAttrCode '{sc}'."
                    )
            scope_graph[acode] = scopes
            deriv = str(pcfg.get("deriveFromAttr") or "").strip()
            if deriv:
                if deriv not in eff_codes:
                    raise V4ProfileValidationError(
                        f"Attribute '{cname}.{acode}' deriveFromAttr references missing attribute '{deriv}'."
                    )
                derive_graph[acode] = [deriv]
            else:
                derive_graph[acode] = []

        _check_dependency_cycles(scope_graph, f"scopeAttrCodes ({cname})")
        _check_dependency_cycles(derive_graph, f"deriveFromAttr ({cname})")

    for tc in target_cats:
        if tc not in branch_names:
            raise V4ProfileValidationError(f"targetCategory '{tc}' has no matching branch definition.")
    if not has_terminal:
        raise V4ProfileValidationError(f"Missing terminal branch for '{terminal_cat}'.")

    contract = compile_visual_contract(bundle, lex, route_attr, effective, _canonical_digest) if visual else None

    # Validate approved vocab: no alias conflict within same (attrCode, scopeKey)
    seen_alias_target: dict[tuple[str, str, str], tuple[str, str]] = {}
    seen_group_codes: set[tuple[str, str, str]] = set()
    for grp in bundle.get("vocabGroups") or []:
        ac = str(grp.get("attrCode") or "").strip()
        sk = str(grp.get("scopeKey") or "").strip()
        gc = str(grp.get("groupCode") or "").strip()
        cn = str(grp.get("canonicalName") or "").strip()
        if not ac or not gc or not cn:
            raise V4ProfileValidationError(f"Invalid vocab group entry: {grp!r}")
        gkey = (ac, sk, gc)
        if gkey in seen_group_codes:
            raise V4ProfileValidationError(f"Duplicate vocab groupCode '{gc}' for ({ac}, scope='{sk}').")
        seen_group_codes.add(gkey)

        all_forms = [cn, *(grp.get("aliases") or [])]
        for form in all_forms:
            norm = normalize_alias_key(str(form))
            if not norm:
                continue
            akey = (ac, sk, norm)
            prev = seen_alias_target.get(akey)
            if prev is not None and prev[0] != gc:
                raise V4ProfileValidationError(
                    f"Alias conflict in ({ac}, scope='{sk}'): '{form}' maps to both '{prev[0]}' ({prev[1]}) and '{gc}' ({cn})."
                )
            seen_alias_target[akey] = (gc, cn)
    return contract


def compile_v4_bundle(
    bundle: dict[str, Any],
    *,
    profile_id: str = "",
    profile_version: int = 1,
    root_node_id: str = "",
    branch_node_ids: dict[str, str] | None = None,
    lexicon_dir: str | Path | None = None,
) -> CompiledV4Profile:
    """Validate and compile a V4 bundle into fast immutable/in-memory lookup structures."""
    global_cfg_in = bundle.get("globalConfig") or {}
    lex = load_v4_public_lexicon(lexicon_dir or global_cfg_in.get("publicLexiconPath"))
    contract = _validate_v4_bundle(bundle, lex)
    digests = compute_bundle_digests(bundle)
    if contract and contract.lexicon_sha256 != digests.get("lexiconManifestSha256"):
        raise V4ProfileValidationError("Configured and actual lexicon manifests differ")

    global_cfg = deepcopy(global_cfg_in)
    unknown_set = {
        normalize_alias_key(str(x))
        for x in (global_cfg.get("unknownSentinels") or [])
    } | {""}
    if lex is not None:
        unknown_set |= {normalize_alias_key(p) for p in lex.placeholders} | set(lex.placeholders)
    unknown_sentinels = frozenset(unknown_set)
    default_neg = frozenset(
        normalize_alias_key(str(x))
        for x in (global_cfg.get("defaultNegativeSentinels") or [])
        if str(x).strip()
    )
    explicit_other = frozenset(
        normalize_alias_key(str(x))
        for x in (global_cfg.get("explicitOtherTokens") or [])
        if str(x).strip()
    )
    pixel_params = deepcopy(global_cfg.get("pixelParams") or {})

    root_attrs = [deepcopy(a) for a in (bundle.get("rootAttributes") or [])]
    root_attrs_by_code = {str(a["code"]): a for a in root_attrs}
    route_attr = next(
        a for a in root_attrs
        if (a.get("groupingConfig") or {}).get("archetype") == "route"
        or isinstance((a.get("parseConfig") or {}).get("routeConfig"), dict)
    )
    route_attr_code = str(route_attr["code"])
    route_cfg = deepcopy((route_attr.get("parseConfig") or {}).get("routeConfig") or {})
    terminal_cat = str(route_cfg["terminalCategory"]).strip()
    target_cats = tuple(str(c).strip() for c in route_cfg["targetCategories"])

    bindings_by_ds: dict[str, dict[str, Any]] = {}
    rule_bindings = {}
    for b in bundle.get("bindings") or []:
        ds = str(b.get("datasetName") or "").strip()
        if not ds:
            continue
        if contract and b.get("ruleId"):
            key = ds, b["ruleId"]
            if key in rule_bindings:
                raise V4ProfileValidationError("Duplicate rule binding")
            rule_bindings[key] = deepcopy(b)
        else:
            if contract and ds in bindings_by_ds:
                raise V4ProfileValidationError("Duplicate dataset binding")
            bindings_by_ds[ds] = deepcopy(b)

    compiled_route = compile_route_index(
        route_attr=route_attr,
        route_config=route_cfg,
        terminal_category=terminal_cat,
        target_categories=target_cats,
        bindings_by_dataset=bindings_by_ds,
        global_config=global_cfg,
        lexicon=lex,
    )

    branches_by_cat: dict[str, CompiledBranch] = {}
    node_id_map = branch_node_ids or {}
    for b in sorted(bundle.get("branches") or [], key=lambda x: (int(x.get("sortOrder", 0)), str(x.get("routeCanonicalName", "")))):
        cname = str(b.get("routeCanonicalName") or b.get("name")).strip()
        is_term = bool(b.get("terminal", False))
        eff_attrs = [] if is_term else _expand_branch_effective_attrs(root_attrs, b, route_attr_code)
        eff_by_code = {str(a["code"]): a for a in eff_attrs}
        compiled_ap: dict[str, CompiledAttrParse] = {}
        for attr in eff_attrs:
            acode = str(attr["code"])
            cp = compile_attr_parse(attr, lexicon=lex, fold_fn=compiled_route.fold_fn)
            compiled_ap[acode] = cp
            # Warm lexicon scan & tail indexes once at compile time for closed attributes
            if lex is not None and not lex.is_open_value_attr(acode):
                lex._surface_scan_first_char_for(
                    acode,
                    category=cname,
                    include_derived_tails=cp.lexicon_policy.enable_unique_child_tail_match,
                )
                if cp.lexicon_policy.enable_unique_child_tail_match:
                    lex._unique_child_tail_lookup_index_for(acode, category=cname)
        branches_by_cat[cname] = CompiledBranch(
            node_id=str(node_id_map.get(cname) or b.get("nodeId") or f"v4_node_{cname}"),
            name=str(b.get("name") or cname),
            route_attr_code=str(b.get("routeAttrCode") or route_attr_code),
            route_canonical_name=cname,
            sort_order=int(b.get("sortOrder", 0)),
            terminal=is_term,
            disabled_attr_codes=tuple(str(c).strip() for c in (b.get("disabledAttrCodes") or []) if str(c).strip()),
            effective_attrs=eff_attrs,
            effective_attrs_by_code=eff_by_code,
            compiled_attr_parse=compiled_ap,
        )

    vocab_by_attr_scope: dict[tuple[str, str], dict[str, VocabEntry]] = {}
    vocab_aliases_mut: dict[tuple[str, str, str], list[str]] = {}
    approved_groups = [deepcopy(g) for g in (bundle.get("vocabGroups") or [])]
    for grp in approved_groups:
        ac = str(grp["attrCode"]).strip()
        sk = str(grp.get("scopeKey") or "").strip()
        gc = str(grp["groupCode"]).strip()
        cn = str(grp["canonicalName"]).strip()
        bucket = vocab_by_attr_scope.setdefault((ac, sk), {})
        for raw_form in [cn, *(grp.get("aliases") or [])]:
            norm = normalize_alias_key(str(raw_form))
            if norm:
                raw_clean = str(raw_form).strip()
                bucket[norm] = VocabEntry(
                    group_code=gc,
                    canonical_name=cn,
                    attr_code=ac,
                    scope_key=sk,
                    raw_alias=raw_clean,
                )
    from product_intel.v4_compiled_rules import _normalize_loose
    for (ac, sk), bucket in vocab_by_attr_scope.items():
        for ent in bucket.values():
            if ent.raw_alias:
                vocab_aliases_mut.setdefault((ac, sk, ent.group_code), []).append(ent.raw_alias)
    vocab_aliases_by_group = {k: tuple(v) for k, v in vocab_aliases_mut.items()}
    vocab_loose_by_group = {
        k: tuple(dict.fromkeys(_normalize_loose(a) for a in v if _normalize_loose(a)))
        for k, v in vocab_aliases_mut.items()
    }

    prof_meta = bundle.get("profile") or {}
    return CompiledV4Profile(
        profile_id=str(profile_id or prof_meta.get("id") or "v4_mem"),
        profile_name=str(prof_meta.get("name") or "V4 Profile"),
        profile_version=int(profile_version or prof_meta.get("version") or 1),
        root_node_id=str(root_node_id or "v4_root"),
        schema_version=str(bundle.get("schemaVersion") or "v4.1"),
        digests=digests,
        global_config=global_cfg,
        unknown_sentinels=unknown_sentinels,
        default_negative_sentinels=default_neg,
        explicit_other_tokens=explicit_other,
        pixel_params=pixel_params,
        route_attr=deepcopy(route_attr),
        route_config=route_cfg,
        terminal_category=terminal_cat,
        target_categories=target_cats,
        root_attrs_by_code=root_attrs_by_code,
        branches_by_category=branches_by_cat,
        bindings_by_dataset=bindings_by_ds,
        vocab_by_attr_scope=vocab_by_attr_scope,
        approved_groups=approved_groups,
        visual_contract=contract,
        rule_bindings=rule_bindings,
        lexicon=lex,
        compiled_route=compiled_route,
        vocab_aliases_by_group=vocab_aliases_by_group,
        vocab_loose_by_group=vocab_loose_by_group,
    )


def _store_attr_payload(node_id: str, attr: dict[str, Any]) -> dict[str, Any]:
    return {
        "nodeId": node_id,
        "code": str(attr["code"]),
        "label": str(attr.get("label") or attr["code"]),
        "description": str(attr.get("description") or ""),
        "extractionHint": str(attr.get("extractionHint") or ""),
        "required": bool(attr.get("required", False)),
        "multiValue": bool(attr.get("multiValue", False)),
        "enabled": bool(attr.get("enabled", True)),
        "sortOrder": int(attr.get("sortOrder", 0)),
        "valueType": str(attr.get("valueType") or "text"),
        "parseConfig": deepcopy(attr.get("parseConfig") or {}),
        "imagePolicy": str(attr.get("imagePolicy") or "never"),
        "imageConfig": deepcopy(attr.get("imageConfig") or {}),
        "extractionStrategy": attr.get("extractionStrategy") or "standard_guided",
        "maxGroupsPerCall": int(attr.get("maxGroupsPerCall") or 40),
        "autoAliasEnabled": bool(attr.get("autoAliasEnabled", False)),
        "autoAliasMaxLen": int(attr.get("autoAliasMaxLen") or 40),
        "scopeAttrCodes": list(attr.get("scopeAttrCodes") or []),
        "sourceFieldHints": list(attr.get("sourceFieldHints") or []),
        "groupingMode": attr.get("groupingMode") or "exact_dict",
        "groupingConfig": deepcopy(attr.get("groupingConfig") or {}),
    }


def import_v4_bundle_to_store(
    store: ProductIntelStore,
    bundle: dict[str, Any],
    *,
    import_bindings: bool = True,
    import_vocab: bool = True,
) -> tuple[dict[str, Any], CompiledV4Profile]:
    """Publish a validated V4 bundle as an independent SQLite profile in `store`."""
    validate_v4_bundle(bundle)
    digests = compute_bundle_digests(bundle)
    prof_meta = bundle.get("profile") or {}
    created = store.create_profile(
        name=str(prof_meta.get("name") or "V4 Profile"),
        description=str(prof_meta.get("description") or ""),
        discover_undiscovered=bool(prof_meta.get("discoverUndiscovered", False)),
    )
    pid = str(created["id"])
    root_nid = str(created["rootNodeId"])

    # Embed V4 metadata (globalConfig, fieldContracts, digests, schemaVersion) on the root route attribute
    # so the full V4 configuration survives round-trip export/import through SQLite without schema breakage.
    root_attrs = [deepcopy(a) for a in (bundle.get("rootAttributes") or [])]
    bindings_contracts = {
        str(b["datasetName"]): deepcopy(b.get("fieldContracts") or {})
        for b in (bundle.get("bindings") or [])
        if str(b.get("datasetName") or "").strip() and (not b.get("ruleId") or bundle.get("schemaVersion") != "v4.2")
    }
    rule_contracts = {}
    if bundle.get("schemaVersion") == "v4.2":
        for b in bundle.get("bindings") or []:
            if b.get("ruleId"):
                rule_contracts.setdefault(b["datasetName"], {})[b["ruleId"]] = b.get("fieldContracts") or {}
    # M2-backed jobs skip seeding the alias ledger. Keep the extraction
    # vocabulary reproducible independently of that storage optimization.
    global_cfg_imp = bundle.get("globalConfig") or {}
    lex_path_imp = global_cfg_imp.get("publicLexiconPath")
    lex_for_import = load_v4_public_lexicon(str(lex_path_imp)) if lex_path_imp else None
    unseeded = {}
    if bundle.get("schemaVersion") == "v4.2":
        # V4.2 always uses M2 natural keys. Seeding M1 concept IDs as competing
        # live groups makes the first observed canonical alias ambiguous.
        import_vocab = False
    if bundle.get("schemaVersion") == "v4.2" and bundle.get("vocabGroups"):
        if bundle["vocabGroups"] == lex_for_import.export_vocab_groups():
            unseeded["vocabFromLexicon"] = True
        else:
            unseeded["unseededVocabGroups"] = bundle["vocabGroups"]
    for a in root_attrs:
        pcfg = a.setdefault("parseConfig", {})
        if isinstance(pcfg.get("routeConfig"), dict) or (a.get("groupingConfig") or {}).get("archetype") == "route":
            pcfg["_v4Meta"] = {
                **unseeded,
                "schemaVersion": str(bundle.get("schemaVersion") or "v4.1"),
                "globalConfig": deepcopy(bundle.get("globalConfig") or {}),
                "fieldContractsByDataset": bindings_contracts,
                **({"fieldContractsByRule": rule_contracts} if rule_contracts else {}),
                "digests": digests,
                "terminalBranches": [
                    str(b.get("routeCanonicalName") or b.get("name"))
                    for b in (bundle.get("branches") or [])
                    if b.get("terminal")
                ],
            }
        store.upsert_attribute(pid, _store_attr_payload(root_nid, a))

    # Create child tree nodes & upsert branch-specific attributes
    branch_node_ids: dict[str, str] = {}
    for b in sorted(bundle.get("branches") or [], key=lambda x: (int(x.get("sortOrder", 0)), str(x.get("routeCanonicalName", "")))):
        cname = str(b.get("routeCanonicalName") or b.get("name")).strip()
        r_attr = str(b.get("routeAttrCode") or "category")
        route_target_cid: str | None = None
        if lex_for_import is not None:
            r_hit = lex_for_import.lookup(r_attr, cname)
            if r_hit.matched and r_hit.concept_id:
                route_target_cid = r_hit.concept_id
        node = store.create_tree_node(
            pid,
            parent_node_id=root_nid,
            name=str(b.get("name") or cname),
            route_attr_code=r_attr,
            new_group_canonical_name=cname,
            disabled_attr_codes=list(b.get("disabledAttrCodes") or []),
            sort_order=int(b.get("sortOrder", 0)),
            enabled=bundle.get("schemaVersion") != "v4.2" or b.get("enabled", True),
            target_concept_id=route_target_cid,
            value_type="concept" if route_target_cid else None,
        )
        nid = str(node["id"])
        branch_node_ids[cname] = nid
        for a in b.get("attributes") or []:
            store.upsert_attribute(pid, _store_attr_payload(nid, a))

    # Import approved vocabulary groups + aliases with source='config' and hit_count=0
    if import_vocab and bundle.get("vocabGroups"):
        now = utc_now_iso()
        with store._lock, closing(store._connect()) as conn, conn:
            for grp in bundle["vocabGroups"]:
                ac = str(grp["attrCode"]).strip()
                sk = str(grp.get("scopeKey") or "").strip()
                gc = str(grp["groupCode"]).strip()
                cn = str(grp["canonicalName"]).strip()
                status = str(grp.get("status") or "active").strip()
                tcid = str(grp.get("targetConceptId") or "").strip() or None
                if tcid is None and lex_for_import is not None and gc in lex_for_import.concepts:
                    tcid = gc
                gid = f"grp_{uuid.uuid4().hex[:10]}"
                conn.execute(
                    """
                    INSERT OR IGNORE INTO pi_attr_groups (
                        id, profile_id, attr_code, scope_key, group_code, canonical_name,
                        status, target_concept_id, value_type, merged_into_group_id, version, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 1, ?, ?)
                    """,
                    (gid, pid, ac, sk, gc, cn, status, tcid, "concept" if tcid else None, now, now),
                )
                row = conn.execute(
                    """
                    SELECT id FROM pi_attr_groups
                    WHERE profile_id = ? AND attr_code = ? AND scope_key = ? AND group_code = ?
                    """,
                    (pid, ac, sk, gc),
                ).fetchone()
                if row is None:
                    continue
                resolved_gid = str(row["id"])
                for raw_form in [cn, *(grp.get("aliases") or [])]:
                    clean_form = str(raw_form or "").strip()
                    norm = normalize_alias_key(clean_form)
                    if not norm:
                        continue
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO pi_attr_aliases (
                            id, profile_id, attr_code, scope_key, group_id,
                            raw_alias, normalized_alias, source, hit_count, last_hit_at, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'config', 0, NULL, ?)
                        """,
                        (f"als_{uuid.uuid4().hex[:10]}", pid, ac, sk, resolved_gid, clean_form, norm, now),
                    )

    # Ensure route group aliases created by create_tree_node start with config hit_count=0
    with store._lock, closing(store._connect()) as conn, conn:
        conn.execute(
            "UPDATE pi_attr_aliases SET hit_count = 0, source = 'config' WHERE profile_id = ? AND attr_code = ?",
            (pid, str(next(
                a["code"] for a in root_attrs
                if isinstance((a.get("parseConfig") or {}).get("routeConfig"), dict)
            ))),
        )

    if import_bindings:
        for b in bundle.get("bindings") or []:
            ds = str(b.get("datasetName") or "").strip()
            if not ds:
                continue
            store.create_binding(
                {
                    "datasetName": ds,
                    "ruleId": b.get("ruleId"),
                    "profileId": pid,
                    "textFields": list(b.get("textFields") or []),
                    "imageFields": list(b.get("imageFields") or []),
                    "autoTrigger": False,
                    "enabled": True,
                }
            )

    profile_out = store.get_profile(pid)
    compiled = compile_v4_bundle(
        bundle,
        profile_id=pid,
        profile_version=int(profile_out.get("version") or 1),
        root_node_id=root_nid,
        branch_node_ids=branch_node_ids,
    )
    return profile_out, compiled


def export_v4_snapshot_from_store(store: ProductIntelStore, profile_id: str, *, conn=None) -> dict[str, Any]:
    """Export a self-contained V4 bundle snapshot (including approved vocab & digests) from SQLite."""
    if conn is None:
        with closing(store._open_readonly_conn()) as ro:
            ro.execute("BEGIN")
            return export_v4_snapshot_from_store(store, profile_id, conn=ro)
    bundle = _read_profile_bundle(conn, profile_id)
    bundle["digests"] = compute_bundle_digests(bundle)
    return bundle


def _read_profile_bundle(conn, profile_id):
    prof_row = conn.execute("SELECT * FROM pi_profiles WHERE id = ?", (profile_id,)).fetchone()
    if prof_row is None:
        raise KeyError(f"Profile not found: {profile_id}")
    prof = dict(prof_row)
    nodes = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM pi_tree_nodes WHERE profile_id = ? ORDER BY sort_order ASC, created_at ASC",
            (profile_id,),
        ).fetchall()
    ]
    attrs_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM pi_attributes WHERE profile_id = ? ORDER BY sort_order ASC, code ASC",
            (profile_id,),
        ).fetchall()
    ]
    route_groups = {
        str(r["id"]): dict(r)
        for r in conn.execute(
            "SELECT * FROM pi_attr_groups WHERE profile_id = ? AND (id IN (SELECT route_group_id FROM pi_tree_nodes WHERE profile_id=?) OR id IN (SELECT group_id FROM pi_attr_aliases WHERE profile_id=? AND source='config'))",
            (profile_id, profile_id, profile_id),
        ).fetchall()
    }
    aliases_by_group: dict[str, list[dict[str, Any]]] = {}
    for r in conn.execute(
        "SELECT * FROM pi_attr_aliases WHERE profile_id = ? AND source = 'config' ORDER BY created_at ASC, id ASC",
        (profile_id,),
    ).fetchall():
        aliases_by_group.setdefault(str(r["group_id"]), []).append(dict(r))
    binding_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM pi_dataset_bindings WHERE profile_id = ? AND enabled = 1 ORDER BY dataset_name ASC",
            (profile_id,),
        ).fetchall()
    ]

    root_node = next((n for n in nodes if not n.get("parent_node_id")), None)
    if root_node is None:
        raise V4ProfileValidationError(f"Profile '{profile_id}' has no root tree node.")
    root_nid = str(root_node["id"])

    def _row_to_attr(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "code": str(row["code"]),
            "label": str(row["label"]),
            "description": str(row.get("description") or ""),
            "extractionHint": str(row.get("extraction_hint") or ""),
            "required": bool(row.get("required", 0)),
            "multiValue": bool(row.get("multi_value", 0)),
            "enabled": bool(row.get("enabled", 1)),
            "sortOrder": int(row.get("sort_order") or 0),
            "valueType": str(row.get("value_type") or "text"),
            "parseConfig": json.loads(row.get("parse_config_json") or "{}"),
            "imagePolicy": str(row.get("image_policy") or "never"),
            "imageConfig": json.loads(row.get("image_config_json") or "{}"),
            "groupingMode": str(row.get("grouping_mode") or "exact_dict"),
            "groupingConfig": json.loads(row.get("grouping_config_json") or "{}"),
            "extractionStrategy": str(row.get("extraction_strategy") or "standard_guided"),
            "maxGroupsPerCall": int(row.get("max_groups_per_call") or 40),
            "autoAliasEnabled": bool(row.get("auto_alias_enabled", 0)),
            "autoAliasMaxLen": int(row.get("auto_alias_max_len") or 40),
            "scopeAttrCodes": json.loads(row.get("scope_attr_codes_json") or "[]"),
            "sourceFieldHints": json.loads(row.get("source_field_hints_json") or "[]"),
        }

    attrs_by_node: dict[str, list[dict[str, Any]]] = {}
    # A disabled child definition masks an inherited slot. Dropping the row
    # would silently re-enable the parent when the snapshot is restored.
    include_disabled = any(
        (json.loads(row["parse_config_json"] or "{}").get("_v4Meta") or {}).get("schemaVersion") == "v4.2"
        for row in attrs_rows if row["node_id"] == root_nid and row["enabled"]
    )
    for row in attrs_rows:
        if not include_disabled and not row["enabled"]:
            continue
        attrs_by_node.setdefault(str(row.get("node_id") or root_nid), []).append(_row_to_attr(row))

    root_attrs = attrs_by_node.get(root_nid, [])
    v4_meta: dict[str, Any] = {}
    route_attr_code = ""
    for a in root_attrs:
        pcfg = a.get("parseConfig") or {}
        if isinstance(pcfg.get("_v4Meta"), dict):
            v4_meta = deepcopy(pcfg.pop("_v4Meta"))
            route_attr_code = str(a["code"])

    terminal_set = set(v4_meta.get("terminalBranches") or [])
    contracts_by_ds = v4_meta.get("fieldContractsByDataset") or {}

    branches: list[dict[str, Any]] = []
    for n in nodes:
        if not n.get("parent_node_id"):
            continue
        rg = route_groups.get(str(n.get("route_group_id") or "")) or {}
        cname = str(rg.get("canonical_name") or n.get("name") or "").strip()
        nid = str(n["id"])
        branches.append(
            {
                "nodeId": nid,
                "name": str(n.get("name") or cname),
                "routeAttrCode": str(n.get("route_attr_code") or route_attr_code),
                "routeCanonicalName": cname,
                "sortOrder": int(n.get("sort_order") or 0),
                "terminal": cname in terminal_set,
                **({"enabled": False} if include_disabled and not n.get("enabled") else {}),
                "disabledAttrCodes": json.loads(n.get("disabled_attr_codes_json") or "[]"),
                "attributes": attrs_by_node.get(nid, []),
            }
        )

    bindings: list[dict[str, Any]] = []
    for b in binding_rows:
        ds = str(b["dataset_name"])
        by_rule = (v4_meta.get("fieldContractsByRule") or {}).get(ds, {})
        bindings.append(
            {
                "datasetName": ds,
                "ruleId": b.get("rule_id"),
                "textFields": json.loads(b.get("text_fields_json") or "[]"),
                "imageFields": json.loads(b.get("image_fields_json") or "[]"),
                "fieldContracts": deepcopy(by_rule.get(b.get("rule_id"), contracts_by_ds.get(ds) or {})),
            }
        )

    vocab_groups: list[dict[str, Any]] = []
    for gid, g in sorted(
        route_groups.items(),
        key=lambda kv: (str(kv[1].get("attr_code")), str(kv[1].get("scope_key")), str(kv[1].get("group_code"))),
    ):
        if str(g.get("attr_code") or "") == route_attr_code:
            continue
        if str(g.get("status") or "") == "merged":
            continue
        als = aliases_by_group.get(gid) or []
        if not als:
            continue
        cn = str(g["canonical_name"])
        alias_list = [str(a["raw_alias"]) for a in als if str(a["raw_alias"]) != cn]
        vocab_groups.append(
            {
                "attrCode": str(g["attr_code"]),
                "scopeKey": str(g.get("scope_key") or ""),
                "groupCode": str(g["group_code"]),
                "canonicalName": cn,
                "status": str(g.get("status") or "active"),
                "aliases": alias_list,
            }
        )

    bundle: dict[str, Any] = {
        "schemaVersion": str(v4_meta.get("schemaVersion") or "v4.1"),
        "profile": {
            "id": str(prof["id"]),
            "name": str(prof["name"]),
            "description": str(prof.get("description") or ""),
            "discoverUndiscovered": bool(prof.get("discover_undiscovered", 0)),
            "version": int(prof.get("version") or 1),
        },
        "globalConfig": deepcopy(v4_meta.get("globalConfig") or {}),
        "bindings": bindings,
        "rootAttributes": root_attrs,
        "branches": branches,
        "vocabGroups": vocab_groups,
    }
    if v4_meta.get("digests"):
        bundle["publishedDigests"] = deepcopy(v4_meta["digests"])
    if v4_meta.get("vocabFromLexicon"):
        lexicon = load_v4_public_lexicon(bundle["globalConfig"]["publicLexiconPath"])
        bundle["vocabGroups"] = lexicon.export_vocab_groups()
    elif "unseededVocabGroups" in v4_meta:
        bundle["vocabGroups"] = v4_meta["unseededVocabGroups"]
    return bundle


def review_display_attributes(conn, profile_id):
    """Match the first effective branch used by the queue without building extraction indexes."""
    bundle = _read_profile_bundle(conn, profile_id)
    root = bundle["rootAttributes"]
    route = next((
        a for a in root if a["groupingConfig"].get("archetype") == "route"
        or isinstance(a["parseConfig"].get("routeConfig"), dict)
    ), None)
    if not route:
        raise V4ProfileValidationError(f"Profile '{profile_id}' has no route attribute.")
    attrs = {}
    for branch in sorted(bundle["branches"], key=lambda b: (b["sortOrder"], b["routeCanonicalName"])):
        if not branch["terminal"]:
            for attr in _expand_branch_effective_attrs(root, branch, route["code"]):
                attrs.setdefault(attr["code"], attr)
    return attrs, bundle["globalConfig"].get("publicLexiconPath")


def load_v4_profile_from_store(
    store: ProductIntelStore,
    profile_id: str,
    *,
    conn=None,
    verify_digest: bool = False,
    lexicon_dir: str | Path | None = None,
) -> CompiledV4Profile:
    """Load and compile a V4 profile back from SQLite, optionally verifying its published digest."""
    if conn is None:
        with closing(store._open_readonly_conn()) as ro:
            ro.execute("BEGIN")
            return load_v4_profile_from_store(store, profile_id, conn=ro, verify_digest=verify_digest, lexicon_dir=lexicon_dir)
    snapshot = export_v4_snapshot_from_store(store, profile_id, conn=conn)
    if verify_digest and snapshot.get("publishedDigests"):
        pub = snapshot["publishedDigests"]
        cur = snapshot["digests"]
        for key in ("logicConfigDigest", "extractionPolicyDigest", "vocabDigest", "bundleDigest"):
            if pub.get(key) and cur.get(key) != pub.get(key):
                raise V4ProfileValidationError(
                    f"V4 profile '{profile_id}' {key} mismatch: expected {pub.get(key)}, got {cur.get(key)}."
                )
    branch_ids = {
        str(b["routeCanonicalName"]): str(b.get("nodeId") or "")
        for b in snapshot.get("branches") or []
    }
    prof_meta = snapshot.get("profile") or {}
    root_nid = conn.execute("SELECT id FROM pi_tree_nodes WHERE profile_id=? AND parent_node_id IS NULL", (profile_id,)).fetchone()[0]
    return compile_v4_bundle(
        snapshot,
        profile_id=profile_id,
        profile_version=int(prof_meta.get("version") or 1),
        root_node_id=root_nid,
        branch_node_ids=branch_ids,
        lexicon_dir=lexicon_dir,
    )
