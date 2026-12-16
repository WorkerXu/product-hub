"""Compile the opt-in visual contract. The reviewed ceiling is independent of editable slots."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import json
from pathlib import Path
import re
from types import MappingProxyType
from typing import Mapping

from .parsers import normalize_alias_key
from .v4_lexicon import V4PublicLexicon


V4_VISUAL_PROFILE_DIR = Path(__file__).parent / "profiles" / "v4" / "visual"
_RESERVED = {"subject", "part", "bbox", "visible", "confused", "observation", "risk", "unknown", "other"}
_IMAGE_KEYS = {
    "part", "targetRegion", "regionDescription", "contrastBoundary", "visualPrompt", "textEvidence",
    "valueField", "visualSchema", "abstainToken", "abstainTokens", "observationValueRules",
}
_BRANCH_OVERRIDABLE_IMAGE_KEYS = frozenset({"visualSchema", "abstainTokens", "observationValueRules"})
_EXTRA_IMAGE_LIMIT = re.compile(r"pixel|sharpness|confidence|bbox|contrast|(?:area|variance|px)$", re.I)


class V4ProfileValidationError(ValueError):
    """Raised when a V4 profile fails structural or semantic publish checks."""


def _require(valid, message):
    if not valid:
        raise V4ProfileValidationError(message)


def _name(value):
    return isinstance(value, str) and bool(value.strip()) and value == value.strip()


def _tokens(values, key):
    _require(isinstance(values, list) and values and all(map(_name, values))
             and len(set(values)) == len(values), f"Invalid or duplicate tokens in {key}")
    return tuple(values)


def validate_visual_tree(bundle):
    """The five global parameters are the only numeric image controls."""
    def check_extra_limits(obj):
        if isinstance(obj, dict):
            for key, value in obj.items():
                if isinstance(value, (dict, list, float, int)):
                    _require(not _EXTRA_IMAGE_LIMIT.search(key), f"Unexpected visual limit {key}")
                check_extra_limits(value)
        elif isinstance(obj, list):
            for value in obj:
                check_extra_limits(value)

    for node in ({"attributes": bundle.get("rootAttributes")}, *bundle.get("branches", [])):
        _require(type(node.get("enabled", True)) is bool, "Invalid branch enabled flag")
        for attr in node.get("attributes") or ():
            _require(type(attr.get("sortOrder", 0)) is int and type(attr.get("enabled", True)) is bool,
                     "Invalid attribute order or enabled flag")
            for key in ("parseConfig", "groupingConfig", "imageConfig"):
                _require(isinstance(attr.get(key, {}), dict), f"Invalid {key}")
            check_extra_limits({k: v for k, v in attr.items() if k != "imageConfig"})
            image = attr.get("imageConfig", {})
            if "byCategory" in image:
                _require(set(image) == {"byCategory"} and isinstance(image["byCategory"], dict),
                         "Invalid inherited imageConfig")
            configs = image["byCategory"].values() if "byCategory" in image else (image,)
            for config in configs:
                _require(isinstance(config, dict) and config.keys() <= _IMAGE_KEYS | {"requiresOcr", "visualHint"},
                         "Unexpected imageConfig fields")


def apply_image_configs(overlay, root, branches):
    """Expand shared definitions before digest, export and SQLite import, preserving inheritance."""
    definitions = overlay["imageConfigs"]
    overrides = overlay["branchImageConfigs"]
    disabled_visual = overlay.get("disabledVisualSlots")
    if disabled_visual is not None:
        _require(isinstance(disabled_visual, dict), "Invalid disabledVisualSlots")
    else:
        disabled_visual = {}
    roots = {a["code"]: a for a in root}
    route_codes = {
        a["code"]
        for a in root
        if (a.get("groupingConfig") or {}).get("archetype") == "route"
        or isinstance((a.get("parseConfig") or {}).get("routeConfig"), dict)
    }
    branch_names = {b["routeCanonicalName"] for b in branches}
    _require(set(overrides) <= branch_names, "Unknown visual branch")
    _require(set(disabled_visual) <= branch_names, "Unknown disabled visual branch")
    _require(set(definitions) == {code for attrs in overrides.values() for code in attrs},
             "Incomplete visual definitions")
    for branch in branches:
        category = branch["routeCanonicalName"]
        local = {a["code"]: a for a in branch["attributes"]}
        branch_overrides = overrides.get(category, {})
        branch_disabled = disabled_visual.get(category)
        if branch_disabled is not None:
            _require(
                isinstance(branch_disabled, list)
                and all(map(_name, branch_disabled))
                and len(set(branch_disabled)) == len(branch_disabled),
                f"{category}: invalid disabledVisualSlots",
            )
            if branch_disabled:
                _require(not branch.get("terminal", False), f"{category}: disabledVisualSlots on terminal branch")
            _require(
                not (set(branch_disabled) & set(branch_overrides)),
                f"{category}: conflicting disabledVisualSlots and branchImageConfigs",
            )
            disabled_branch_attrs = set(branch.get("disabledAttrCodes") or ())
            for code in branch_disabled:
                _require(code in local or code in roots, f"{category}.{code}: unknown disabled visual slot")
                _require(code not in disabled_branch_attrs, f"{category}.{code}: already disabled in branch")
                _require(
                    code not in route_codes and code != branch.get("routeAttrCode"),
                    f"{category}.{code}: cannot disable route attribute visual slot",
                )
                if code in local:
                    local[code]["imagePolicy"] = "never"
                    local[code]["imageConfig"] = {}
                else:
                    cloned = deepcopy(roots[code])
                    cloned["imagePolicy"] = "never"
                    cloned["imageConfig"] = {}
                    branch["attributes"].append(cloned)
                    local[code] = cloned
        for code, details in branch_overrides.items():
            _require(code in local or code in roots, f"{category}.{code}: unknown visual slot")
            overlap = definitions[code].keys() & details.keys()
            _require(overlap <= _BRANCH_OVERRIDABLE_IMAGE_KEYS, f"{category}.{code}: conflicting definition")
            config = {**deepcopy(definitions[code]), **deepcopy(details)}
            if code in local:
                local[code]["imageConfig"] = config
            else:
                attr = roots[code]
                if "byCategory" not in attr["imageConfig"]:
                    attr["imageConfig"] = {"byCategory": {}}
                attr["imageConfig"]["byCategory"][category] = config


@dataclass(frozen=True, slots=True)
class TextEvidenceRules:
    labels: frozenset[str]
    labeled_value: re.Pattern
    patterns: tuple[re.Pattern, ...]
    ignore_values: tuple[re.Pattern, ...]
    other_parts: tuple[re.Pattern, ...]
    not_applicable: tuple[re.Pattern, ...]
    negative: tuple[re.Pattern, ...]

    def excludes_span(self, field, text, phrase):
        if not self.other_parts:
            return False
        if any(rx.search(field) or rx.search(phrase) for rx in self.other_parts):
            return True
        if not phrase or phrase not in text:
            return False
        # Only adjacent mentions count. An independent mention elsewhere
        # in the same field may still describe the primary part.
        for match in re.finditer(re.escape(phrase), text, re.IGNORECASE):
            before = text[:match.start()].rstrip("：:=")
            after = text[match.end():].lstrip("：:=")
            if not any(rx.match(after) or any(m.end() == len(before) for m in rx.finditer(before))
                       for rx in self.other_parts):
                return False
        return True


@dataclass(frozen=True, slots=True)
class VisualSlot:
    code: str
    part: str
    value_field: str
    concepts: Mapping[str, str]
    abstain_tokens: tuple[str, ...]
    observations: Mapping[str, str | None]
    evidence: TextEvidenceRules
    target_region: str
    region_description: str
    contrast_boundary: str
    visual_prompt: str

    def supported_concept(self, observation: str, value: str) -> str | None:
        """Exact semantic lookup after the separate subject, part, risk and box checks."""
        if self.observations.get(observation) == value:
            return self.concepts.get(value)
        return None


@dataclass(frozen=True, slots=True)
class VisualContract:
    version: int
    digest: str
    lexicon_sha256: str
    risk_tokens: tuple[str, ...]
    branches: Mapping[str, tuple[VisualSlot, ...]]

    def manifest(self):
        return [
            dict(category=category, code=s.code, part=s.part, valueField=s.value_field,
                 concepts=dict(s.concepts), abstainTokens=list(s.abstain_tokens))
            for category, slots in self.branches.items() for s in slots
        ]


def _compile_evidence(config, attr, key):
    allowed = {"labels", "patterns", "ignoreValues", "otherParts", "notApplicable", "negative"}
    _require(isinstance(config, dict) and config and config.keys() <= allowed, f"{key}: invalid textEvidence")
    for name, strings in config.items():
        _tokens(strings, f"{key}.{name}")

    def patterns(name):
        return tuple(re.compile(expr, re.IGNORECASE) for expr in config.get(name, ()))

    labels = set(config.get("labels", ()))
    parse = attr.get("parseConfig", {})
    labels.update(parse.get("nestedKeyAliases", ()))
    labels.update(parse.get("preferFieldOrder", ()))
    labels.update(attr.get("sourceFieldHints", ()))
    labels.add(attr["code"])
    alternatives = "|".join(map(re.escape, sorted(labels, key=lambda x: (-len(x), x))))
    try:
        rules = TextEvidenceRules(
            frozenset(map(normalize_alias_key, labels)),
            re.compile(rf"(?:{alternatives})\s*[:：=]\s*([^,，;；|\s]+)", re.IGNORECASE),
            patterns("patterns"), patterns("ignoreValues"), patterns("otherParts"),
            patterns("notApplicable"), patterns("negative"),
        )
    except re.error as exc:
        raise V4ProfileValidationError(f"{key}: invalid evidence pattern: {exc}") from exc
    _require(all(p.groups == 1 for p in rules.patterns), f"{key}: expected one evidence capture")
    return rules


def _compile_observations(rules, concepts, key):
    _require(isinstance(rules, list), f"{key}: missing observationValueRules")
    observations = {}
    for rule in rules:
        _require(isinstance(rule, dict) and isinstance(rule.get("when"), dict)
                 and set(rule["when"]) == {"observation"}, f"{key}: invalid observation condition")
        cue = rule["when"]["observation"]
        _require(_name(cue) and cue not in observations and cue not in concepts,
                 f"{key}: invalid or ambiguous observation {cue!r}")
        if rule.get("abstain") is True:
            _require(set(rule) == {"when", "abstain"}, f"{key}: conflicting rejection")
            observations[cue] = None
        else:
            _require(set(rule) == {"when", "value"} and _name(rule["value"]) and rule["value"] in concepts,
                     f"{key}: invalid observation target")
            observations[cue] = rule["value"]
    _require("unknown" in observations and observations["unknown"] is None
             and set(observations.values()) == {*concepts, None}, f"{key}: incomplete observation coverage")
    return MappingProxyType(observations)


def _exact_concept(lex, category, code, value):
    # A mapped display/group concept may belong to another attribute. The raw hit
    # must itself be the canonical, in-scope concept of this slot.
    hit = lex.lookup(code, value, category=category)
    cid = hit.raw_concept_id
    entry = lex.concepts.get(cid)
    candidates = lex._cat_allowed_cids_for(code, category)
    _require(hit.matched and entry and entry.canonical_label == value and code in entry.attributes
             and cid in candidates and cid not in lex.retired_concept_ids
             and not any(other != cid and lex.concepts[other].canonical_label == value for other in candidates),
             f"{category}.{code}: no exact applicable concept for {value!r}")
    return cid


def _compile_slot(category, attr, domains, lex):
    code = attr["code"]
    key = f"{category}.{code}"
    config = attr.get("imageConfig")
    _require(code not in _RESERVED and code in domains["parts"][category]
             and code in lex.vision_allowed_for(category) and code in lex.category_attrs_for(category),
             f"{key}: missing visual permission")
    domain = domains["attributes"][code]
    _require(attr.get("multiValue", False) is False and attr.get("enabled", True) is True
             and attr.get("valueType") == domain["valueType"]
             and attr.get("parseConfig", {}).get("textOnly", False) is False
             and attr.get("groupingConfig", {}).get("granularity") == domain["granularity"]
             and type(attr.get("sortOrder")) is int, f"{key}: invalid visual attribute")
    _require(isinstance(config, dict) and set(config) == _IMAGE_KEYS, f"{key}: invalid imageConfig keys")
    field = config["valueField"]
    _require(_name(field) and field.isidentifier() and field not in _RESERVED and field != code,
             f"{key}: invalid or reserved valueField")
    _require(config["part"] == domains["parts"][category][code]
             and config["targetRegion"] == domain["targetRegion"]
             and all(_name(config[k]) for k in ("regionDescription", "contrastBoundary", "visualPrompt")),
             f"{key}: invalid part, target or guidance")
    schema = config["visualSchema"]
    _require(isinstance(schema, dict) and set(schema) == {"type", "properties"} and schema["type"] == "object"
             and isinstance(schema["properties"], dict) and set(schema["properties"]) == {field},
             f"{key}: invalid visualSchema.properties")
    spec = schema["properties"][field]
    _require(isinstance(spec, dict) and set(spec) == {"type", "enum"} and spec["type"] == "string",
             f"{key}: invalid visual enum")
    enum = _tokens(spec["enum"], key)
    abstain = _tokens(config["abstainTokens"], key)
    base_abstain = tuple(domain["abstainTokens"])
    _require(config["abstainToken"] == abstain[0] and set(abstain) <= set(enum)
             and abstain[:len(base_abstain)] == base_abstain
             and not any(lex.lookup(code, t, category=category).matched for t in abstain),
             f"{key}: invalid abstention")
    concepts = {v: _exact_concept(lex, category, code, v) for v in enum if v not in abstain}
    _require(concepts and len(concepts) == len(set(concepts.values()))
             and set(concepts.values()) <= set(domain["conceptIds"]), f"{key}: outside reviewed visual domain")
    return VisualSlot(
        code, config["part"], field, MappingProxyType(concepts), abstain,
        _compile_observations(config["observationValueRules"], concepts, key),
        _compile_evidence(config["textEvidence"], attr, key),
        config["targetRegion"], config["regionDescription"], config["contrastBoundary"], config["visualPrompt"],
    )


def compile_visual_contract(bundle, lex: V4PublicLexicon | None, route, effective, digest):
    cfg = bundle["globalConfig"]
    visual = cfg.get("visualCompletion")
    _require(isinstance(visual, dict) and set(visual) == {"version", "domainDigest", "riskTokens"}
             and type(visual["version"]) is int and visual["version"] == 1, "Invalid visualCompletion v1")
    domains = json.loads((V4_VISUAL_PROFILE_DIR / "domains.json").read_text(encoding="utf-8"))
    _require(visual["domainDigest"] == digest(domains), "Changed visual domain contract")
    _require(lex and cfg.get("publicLexiconPath") and lex.version == domains["lexiconVersion"]
             and lex.manifest_sha256 == domains["lexiconManifestSha256"], "Invalid visual lexicon manifest")
    _require(cfg.get("pixelParams") == domains["pixelParams"]
             and all(type(n) is int for n in cfg["pixelParams"].values()), "Invalid visual pixelParams")
    _require(cfg.keys() <= {"publicLexiconPath", "extraTradToSimpMap", "unknownSentinels",
                            "defaultNegativeSentinels", "explicitOtherTokens", "pixelParams", "visualCompletion"},
             "Unexpected globalConfig key")
    risks = _tokens(visual["riskTokens"], "riskTokens")
    _require({"unknown", "clear"} <= set(risks), "Incomplete risk tokens")
    _require(route.get("imagePolicy") in ("on_ambiguous", "never") and route.get("enabled", True) is True
             and set(route.get("imageConfig", {})) <= {"visualHint", "requiresOcr"}
             and route.get("imageConfig", {}).get("requiresOcr", False) is False, "Invalid route image policy")
    branches = {}
    matrix = lex.rule_registry.get("R2.2", {}).get("params", {}).get("attr_matrix") or {}
    for category, attrs in sorted(effective.items()):
        _require(category in domains["parts"] and category in lex.vision_allowed_attributes
                 and category in lex.category_attributes and "image_allowed" in matrix.get(category, {})
                 and set(matrix[category]["image_allowed"]) == lex.vision_allowed_for(category),
                 f"{category}: missing R2.2 matrix")
        slots = []
        for attr in attrs:
            policy = attr.get("imagePolicy", "never")
            _require(policy in ("never", "on_missing"), f"{category}.{attr['code']}: invalid imagePolicy")
            if policy == "on_missing":
                slots.append(_compile_slot(category, attr, domains, lex))
        fields = {s.value_field for s in slots}
        _require(len(fields) == len(slots) and not fields.intersection(a["code"] for a in attrs),
                 f"{category}: conflicting visual value fields")
        branches[category] = tuple(slots)
    ordered = {
        cat: [
            (a["code"], a["sortOrder"], a["imageConfig"], a.get("sourceFieldHints", []), a.get("parseConfig", {}))
            for a in attrs if a.get("imagePolicy") == "on_missing"
        ]
        for cat, attrs in effective.items()
    }
    signature = digest(dict(schemaVersion=bundle["schemaVersion"], config=cfg, slots=ordered))
    return VisualContract(visual["version"], signature, lex.manifest_sha256, risks, MappingProxyType(branches))


def validate_visual_release(contract, release, *, compiling=False):
    if contract is None:
        return
    _require(release and release.release_id and release.release_digest
             and release.lexicon_manifest_sha256 == release.lexicon.manifest_sha256 == contract.lexicon_sha256,
             "Missing or incompatible visual planning release")
    if not compiling:
        if release.visual_binding == (contract.digest, release.release_digest):
            return
        from .v4_m2_release import _sha256_json

        _require(_sha256_json(release.raw_snapshot) == release.release_digest,
                 "Visual planning release digest mismatch")
    for category, slots in contract.branches.items():
        for slot in slots:
            code = slot.code
            _require(code in release.lexicon.vision_allowed_for(category), f"{category}.{code}: missing release permission")
            for value, cid in slot.concepts.items():
                hit = _exact_concept(release.lexicon, category, code, value)
                representative = release.resolve_concept(cid)
                _require(hit == cid and representative and code in representative.attributes
                         and representative.concept_id in release.lexicon._cat_allowed_cids_for(code, category),
                         f"{category}.{code}: incompatible release concept for {value!r}")
