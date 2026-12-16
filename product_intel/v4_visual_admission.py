"""Text-side evidence and admission, before any image acquisition or visual request."""

from __future__ import annotations

import re
from time import thread_time_ns
from typing import Any

from .parsers import normalize_alias_key
from .v4_parsers import nfkc_clean, verify_span_in_fields
from .v4_visual_config import validate_visual_release


# Only positive proof of absence (including a configured exception) permits
# a second source. A missing audit from an old item is never such proof.
_EMPTY = {"absent", "placeholder", "irrelevant", "other_part", "ungrounded"}
_BRANCH_EVIDENCE_CACHE: dict[tuple[str, str, str], tuple[dict[str, Any], dict[str, frozenset[str]]]] = {}


def _matches(expressions, text):
    return any(rx.search(text) for rx in expressions)


def _branch_evidence_meta(compiled, branch):
    ck = (
        compiled.visual_contract.digest,
        str(compiled.digests.get("bundleDigest") or ""),
        branch.route_canonical_name,
    )
    cached = _BRANCH_EVIDENCE_CACHE.get(ck)
    if cached is not None:
        return cached
    rules = {s.code: s.evidence for s in compiled.visual_contract.branches[branch.route_canonical_name]}
    owners_tmp: dict[str, set[str]] = {}
    for code, parse in branch.compiled_attr_parse.items():
        for name in (*parse.hint_fields, *parse.nested_key_aliases_norm):
            owners_tmp.setdefault(normalize_alias_key(name), set()).add(code)
    owners = {k: frozenset(v) for k, v in owners_tmp.items()}
    res = (rules, owners)
    _BRANCH_EVIDENCE_CACHE[ck] = res
    return res


class VisualTextEvidence:
    """One attempt, one effective branch. Keep pointers to text, not a copy of the listing."""

    def __init__(self, compiled, branch, fields, descriptive, fold):
        self.compiled = compiled
        self.branch = branch
        self.fields = fields
        self.fold = fold
        self.rules, self.field_owners = _branch_evidence_meta(compiled, branch)
        self.states = {code: {"state": "absent"} for code in self.rules}
        self._leaf_by_field = {f: normalize_alias_key(f.rsplit(".", 1)[-1]) for f in fields}
        self._folded_by_field = {f: fold(raw) for f, raw in fields.items()}
        self._folded_field_name = {f: fold(f) for f in fields}
        for code, rules in self.rules.items():
            parse = branch.compiled_attr_parse[code]
            for field, raw in fields.items():
                leaf = self._leaf_by_field[field]
                text = self._folded_by_field[field]
                if leaf in rules.labels:
                    self.observe(code, field, raw, "unresolved", "dedicated_field")
                elif field in descriptive or field in ("text", "title", "name"):
                    self._scan(code, field, text, rules)
                elif self.other_part(code, field, raw):
                    self.note(code, "other_part", "other_field", field)
                if _matches(parse.exclude_record_patterns, text) or _matches(rules.not_applicable, text):
                    self.note(code, "not_applicable", "excluded_by_record_pattern", field)

    def _scan(self, code, field, text, rules):
        # Do not count the words in a field label as evidence for its value.
        for match in rules.labeled_value.finditer(text):
            self.observe(code, field, match.group(1), "unresolved", "label", match.span(1))
        text = rules.labeled_value.sub(lambda m: " " * len(m[0]), text)
        for rx in rules.negative:
            match = rx.search(text)
            if match:
                self.note(code, "negative", "explicit_negative", field, match.span())
        for rx in rules.patterns:
            for match in rx.finditer(text):
                self.observe(code, field, match.group(1), "unresolved", "description", match.span(1))

    def note(self, code, state, reason, field="", span=None):
        if code not in self.rules:
            return
        current = self.states[code]["state"]
        if current == "not_applicable" or (state in _EMPTY and current not in _EMPTY):
            return
        if state == "other_part" and current in {"placeholder", "irrelevant"}:
            return
        if current == "negative" and state in {"unresolved", "rejected"}:
            return
        info = {"state": state, "reason": reason, "sourceField": field}
        if span is not None:
            info["spanCodepoints"] = list(span)
        self.states[code] = info

    def other_part(self, code, field, value):
        rules = self.rules[code]
        leaf = self._leaf_by_field.get(field)
        if leaf is None:
            leaf = normalize_alias_key(field.rsplit(".", 1)[-1])
        owners = self.field_owners.get(leaf)
        if leaf not in rules.labels and owners and code not in owners:
            return True
        phrase = self.fold(nfkc_clean(value))
        text = self._folded_by_field.get(field)
        if text is None:
            text = self.fold(self.fields.get(field, ""))
        folded_field = self._folded_field_name.get(field)
        if folded_field is None:
            folded_field = self.fold(field)
        return rules.excludes_span(folded_field, text, phrase)

    def exception(self, code, field, value):
        text = self.fold(nfkc_clean(value))
        rules = self.rules[code]
        if self.compiled.lexicon.is_placeholder(text) or re.fullmatch(r"0+(?:[.\-]0+)*", text):
            return "placeholder"
        if any(rx.fullmatch(text) for rx in rules.ignore_values):
            return "irrelevant"
        if self.other_part(code, field, text):
            return "other_part"
        return None

    def observe(self, code, field, value, state, reason, span=None):
        exempt = self.exception(code, field, value)
        if exempt:
            state = exempt
        elif normalize_alias_key(value) in self.compiled.default_negative_sentinels:
            state = "negative"
        self.note(code, state, reason, field, span)

    def rejected(self, code, field, span, reason):
        if code not in self.rules:
            return
        if reason in ("missing_part_context", "excluded_local_context", "excluded_source_field"):
            self.note(code, "other_part", reason, field)
        elif reason == "excluded_by_record_pattern":
            self.note(code, "not_applicable", reason, field)
        else:
            self.observe(code, field, span, "rejected", reason or "rejected")

    def model_candidate(self, code, field, span, reason):
        grounded, actual, _, why = verify_span_in_fields(
            span, field, self.fields, allow_fallback=True, fold_fn=self.fold
        )
        if grounded:
            self.rejected(code, actual or field, span, reason)
        else:
            self.note(code, "ungrounded", why, field)

    def finish(self, attrs, oovs):
        for code, rules in self.rules.items():
            slot = attrs[code]
            field = slot.get("sourceField", "")
            reason = slot.get("abstainReason")
            if slot.get("conflictingTextValue"):
                self.note(code, "conflict", "structured_text_conflict_kept_structured", field)
            elif slot["status"] == "ok":
                value = str(slot["value"])
                parse = self.branch.compiled_attr_parse[code]
                negative = normalize_alias_key(value) in parse.allow_negative_values or _matches(rules.negative, value)
                self.note(code, "negative" if negative else "present", slot["source"], field)
            elif slot["status"] == "unverifiable":
                conflict = slot.get("conflictingValues") or "conflict" in (reason or "")
                self.note(code, "conflict" if conflict else "unverifiable", reason, field)
            elif any(ev["attrCode"] == code for ev in oovs):
                ev = next(ev for ev in oovs if ev["attrCode"] == code)
                self.note(code, "oov", ev["missReason"], ev["sourceField"], ev.get("spanCodepoints"))
        return self.states


def check_visual_admission(slot, evidence, raw, projected):
    code = slot.code
    m1 = raw["attributes"].get(code) or {}
    text = projected["attributes"].get(code) or {}
    group = projected["groups"].get(code)
    state = evidence.get("state")
    decision = dict(part=slot.part, evidence=evidence, eligible=False)
    if m1.get("status") != "missing":
        reason = state or "m1_occupied"
    elif code in projected.get("m2RuleConflicts", {}):
        reason = "conflict"
        decision["ruleIds"] = projected["m2RuleConflicts"][code]
    elif text.get("m2RuleFilled"):
        reason = "approved_alias"
        decision["ruleId"] = text.get("m2RuleId")
    elif text.get("status") != "missing":
        reason = "text_occupied"
    elif group:
        reason = "pending" if group.get("isPendingOov") else "group_occupied"
    elif any(ev["attrCode"] == code for ev in raw["oovEvidences"]):
        reason = "oov"
    elif state not in _EMPTY:
        reason = state or "missing_evidence_audit"
    else:
        decision["eligible"] = True
        reason = state
    decision["reason"] = reason
    return decision


def plan_visual_admission(compiled, release, result, field_texts, binding):
    """Return a stable decision and transient text projection for this attempt."""
    from .v4_grouping import project_v4_text

    contract = compiled.visual_contract
    validate_visual_release(contract, release)
    slots = contract.branches.get(result["category"], ())
    trace = result["trace"]
    plan: dict[str, Any] = dict(
        version=contract.version, contractDigest=contract.digest,
        planningReleaseId=release.release_id, planningReleaseDigest=release.release_digest,
        slots={}, eligibleCodes=[],
    )
    if result["status"] != "ok":
        plan["stage"] = result["failedStep"]
        return plan, None, 0
    route = trace["route"]
    if not slots or route.get("reason") == "text_image_conflict":
        plan["stage"] = "route_excluded"
        return plan, None, 0
    states = trace["extract"].get("visualEvidence", {})
    projection = None
    cpu_ns = 0
    if any(result["attributes"][s.code]["status"] == "missing" for s in slots):
        start = thread_time_ns()
        projection = project_v4_text(
            compiled=compiled, m2_release=release, item_result=result, field_texts=field_texts, binding=binding,
        )
        cpu_ns = thread_time_ns() - start
    for slot in slots:
        decision = check_visual_admission(slot, states.get(slot.code, {}), result, projection or result)
        plan["slots"][slot.code] = decision
        if decision["eligible"]:
            plan["eligibleCodes"].append(slot.code)
    plan["stage"] = "admission"
    return plan, projection, cpu_ns
