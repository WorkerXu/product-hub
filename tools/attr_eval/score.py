"""Concept-based scoring engine for attr-spec A1–A11 (M0 redesign).

Design invariants:
- Gates are STRICTLY limited to docs/attr-spec.md Section 2 (A1–A11). Diagnostic metrics
  (coverage, OOV counts, "other" counts, per-subset error rates) NEVER create extra gates.
- All ratio thresholds use exact big-integer cross-multiplication (`check_rate_gate`), with an
  additional float helper (`compare_float_rate`, abs_tol=1e-12 on [0, 1]) for float callers.
- JSON and Markdown outputs render from the exact same `gates` decision table object.
- OOV / scope-mismatch / invalid open-value predictions are scored WRONG in the current run
  and aggregated into a pending-review list (`pending_review`).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Iterable, Literal, Mapping

from tools.attr_eval.adapter_product_intel import SHARED_STYLE_ATTRS
from tools.attr_eval.lexicon import ConceptLexicon, EquivalenceTable, LookupResult
from tools.attr_eval.normalize import (
    ALL_OPEN_VALUE_ATTRS,
    HARD_PARAM_ATTRS,
    NORMALIZATION_VERSION,
    detect_status_sentinel,
    normalize_format,
)
from tools.attr_eval.schema import (
    A12CaseSlot,
    A12CaseSuite,
    FaultInjection,
    GoldRecord,
    GoldSlot,
    GroupIndex,
    GroupIndexEntry,
    GroupMembershipEntry,
    LedgerSnapshot,
    PredictionRecord,
    get_category_attributes,
    get_vision_allowed_attributes,
)

RateOp = Literal[">=", "<=", "=="]
FLOAT_RATE_ABS_TOL = 1e-12
MIN_CELL_SUPPORT = 10


def check_rate_gate(
    num: int,
    den: int,
    op: RateOp,
    target_num: int,
    target_den: int,
) -> bool:
    """Authoritative exact integer cross-multiplication rate gate check.

    Avoids all IEEE-754 rounding issues (e.g. `1 - 49/50 = 0.020000000000000018 > 0.02`).
    """
    if den <= 0 or target_den <= 0:
        raise ValueError(f"Denominators must be positive: den={den}, target_den={target_den}")
    lhs = int(num) * int(target_den)
    rhs = int(target_num) * int(den)
    if op == ">=":
        return lhs >= rhs
    if op == "<=":
        return lhs <= rhs
    if op == "==":
        return lhs == rhs
    raise ValueError(f"Unsupported gate operator: {op!r}")


def compare_float_rate(
    rate: float,
    op: RateOp,
    threshold: float,
    *,
    abs_tol: float = FLOAT_RATE_ABS_TOL,
) -> bool:
    """Float-entry rate comparator on [0, 1] with absolute tolerance 1e-12 (rel_tol=0)."""
    r = float(rate)
    t = float(threshold)
    tol = float(abs_tol)
    if op == ">=":
        return r >= t - tol
    if op == "<=":
        return r <= t + tol
    if op == "==":
        return abs(r - t) <= tol
    raise ValueError(f"Unsupported gate operator: {op!r}")


def _safe_rate(num: int, den: int) -> float | None:
    if den <= 0:
        return None
    return num / den


@dataclass
class _PendingBucket:
    lexicon_version: str
    normalization_version: str
    attr_code: str
    category_scope: str
    brand_scope: str | None
    normalized_key: str
    reason: str
    count: int = 0
    raw_examples: list[str] = field(default_factory=list)
    record_ids: list[str] = field(default_factory=list)


class PendingReviewCollector:
    """Collects OOV, scope-mismatch, ambiguous-brand, and invalid-open-value predictions."""

    def __init__(self, lexicon: ConceptLexicon) -> None:
        self._lexicon_version = lexicon.lexicon_version
        self._normalization_version = lexicon.normalization_version or NORMALIZATION_VERSION
        self._buckets: dict[tuple[str, str, str | None, str, str], _PendingBucket] = {}

    def add(
        self,
        *,
        attr_code: str,
        category_scope: str,
        brand_scope: str | None,
        raw_value: str,
        lookup: LookupResult,
        record_id: str,
    ) -> None:
        if lookup.matched:
            return
        key = (attr_code, category_scope, brand_scope, lookup.normalized_key, lookup.reason)
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = _PendingBucket(
                lexicon_version=self._lexicon_version,
                normalization_version=self._normalization_version,
                attr_code=attr_code,
                category_scope=category_scope,
                brand_scope=brand_scope,
                normalized_key=lookup.normalized_key,
                reason=lookup.reason,
            )
            self._buckets[key] = bucket
        bucket.count += 1
        raw_s = str(raw_value)
        if raw_s not in bucket.raw_examples and len(bucket.raw_examples) < 5:
            bucket.raw_examples.append(raw_s)
        if record_id not in bucket.record_ids:
            bucket.record_ids.append(record_id)

    def to_list(self, *, include_record_ids: bool = True) -> list[dict[str, Any]]:
        items = sorted(
            self._buckets.values(),
            key=lambda b: (-b.count, b.attr_code, b.category_scope, b.normalized_key, b.reason),
        )
        out: list[dict[str, Any]] = []
        for b in items:
            row: dict[str, Any] = {
                "lexicon_version": b.lexicon_version,
                "normalization_version": b.normalization_version,
                "attr_code": b.attr_code,
                "category_scope": b.category_scope,
                "brand_scope": b.brand_scope,
                "normalized_key": b.normalized_key,
                "reason": b.reason,
                "count": b.count,
                "raw_examples": list(b.raw_examples),
            }
            if include_record_ids:
                row["record_ids"] = list(b.record_ids)
            out.append(row)
        return out


def _is_pred_record_failed(pred: PredictionRecord | None) -> bool:
    if pred is None:
        return False
    return normalize_format(pred.item_status) == "failed"


def _gold_brand_scope(gold_rec: GoldRecord) -> str | None:
    """Return text/structured-evidenced gold brand concept_id for series disambiguation (review risk #3)."""
    bslot = gold_rec.attributes.get("brand")
    if bslot is None:
        return None
    if bslot.status == "value" and bslot.is_text_or_structured and bslot.concept_id:
        return bslot.concept_id
    return None


def _is_multi_attr(attr_code: str, lexicon: ConceptLexicon) -> bool:
    rule = lexicon.attribute_rules.get(attr_code) or {}
    if "multi_value" in rule:
        return bool(rule["multi_value"])
    return attr_code == "functions"


def _classify_scalar_prediction(
    pred: PredictionRecord | None,
    attr_code: str,
    *,
    lexicon: ConceptLexicon,
    category_label: str,
    brand_scope: str | None,
    pending: PendingReviewCollector | None,
    record_id: str,
) -> tuple[str, LookupResult | None, Any]:
    """Return `(state, lookup_result, raw_val)`.

    state is one of: `"missing_row"`, `"record_failed"`, `"slot_failed"`, `"abstain"`, `"answered"`.
    """
    if pred is None:
        return "missing_row", None, None
    if _is_pred_record_failed(pred):
        return "record_failed", None, None
    if attr_code not in pred.attributes:
        return "abstain", None, None
    raw_val = pred.attributes[attr_code]
    sentinel = detect_status_sentinel(raw_val, config=lexicon.norm_config)
    if sentinel == "MISSING":
        return "abstain", None, raw_val
    if sentinel == "FAILED":
        return "slot_failed", None, raw_val

    lookup = lexicon.lookup(
        attr_code,
        raw_val,
        category=category_label,
        brand_concept_id=brand_scope if attr_code == "series" else None,
    )
    if not lookup.matched and pending is not None:
        pending.add(
            attr_code=attr_code,
            category_scope=category_label,
            brand_scope=brand_scope if attr_code == "series" else None,
            raw_value=str(raw_val),
            lookup=lookup,
            record_id=record_id,
        )
    return "answered", lookup, raw_val


def _classify_multivalue_prediction(
    pred: PredictionRecord | None,
    attr_code: str,
    *,
    lexicon: ConceptLexicon,
    category_label: str,
    pending: PendingReviewCollector | None,
    record_id: str,
) -> tuple[str, list[tuple[str, LookupResult]]]:
    """Classify a multi-value prediction slot (e.g. `functions`)."""
    if pred is None:
        return "missing_row", []
    if _is_pred_record_failed(pred):
        return "record_failed", []
    if attr_code not in pred.attributes:
        return "abstain", []
    raw_val = pred.attributes[attr_code]
    sentinel = detect_status_sentinel(raw_val, config=lexicon.norm_config)
    if sentinel == "MISSING":
        return "abstain", []
    if sentinel == "FAILED":
        return "slot_failed", []

    if isinstance(raw_val, list):
        items = [str(x) for x in raw_val if detect_status_sentinel(x, config=lexicon.norm_config) != "MISSING"]
        if any(detect_status_sentinel(x, config=lexicon.norm_config) == "FAILED" for x in raw_val):
            return "slot_failed", []
        if not items:
            return "abstain", []
    else:
        items = [str(raw_val)]

    resolved: list[tuple[str, LookupResult]] = []
    for elem in items:
        lk = lexicon.lookup(attr_code, elem, category=category_label, brand_concept_id=None)
        if not lk.matched and pending is not None:
            pending.add(
                attr_code=attr_code,
                category_scope=category_label,
                brand_scope=None,
                raw_value=elem,
                lookup=lk,
                record_id=record_id,
            )
        resolved.append((elem, lk))
    return "answered", resolved


# ------------------------------------------------------------------------------
# A1: Primary Category Routing
# ------------------------------------------------------------------------------


def score_a1(
    gold_records: list[GoldRecord],
    predictions: Mapping[str, PredictionRecord],
    lexicon: ConceptLexicon,
    *,
    pending: PendingReviewCollector | None = None,
) -> dict[str, Any]:
    """Score A1: overall accuracy >= 98% AND hard-negative false-target rate <= 2%."""
    target_cats = lexicon.target_category_ids()
    non_target_id = lexicon.non_target_category_id()

    total = len(gold_records)
    correct = 0
    missing_rows = 0
    failed_rows = 0
    abstain_rows = 0
    other_rows = 0
    oov_rows = 0

    hn_total = 0
    hn_correct = 0
    hn_false_target = 0
    hn_other = 0
    hn_nontarget_total = 0
    hn_nontarget_false_target = 0

    per_cat: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "correct": 0})

    for g in gold_records:
        gold_cat = g.category_concept_id
        gold_label = lexicon.get_category_label(gold_cat)
        per_cat[gold_label]["total"] += 1

        is_hn = g.role == "hard_negative"
        if is_hn:
            hn_total += 1
            if gold_cat == non_target_id:
                hn_nontarget_total += 1

        pred = predictions.get(g.record_id)
        pred_cat_id: str | None = None
        is_other = False

        if pred is None:
            missing_rows += 1
        elif _is_pred_record_failed(pred):
            failed_rows += 1
        else:
            raw_cat = pred.category
            sent = detect_status_sentinel(raw_cat, config=lexicon.norm_config)
            if sent == "MISSING":
                abstain_rows += 1
            elif sent == "FAILED":
                failed_rows += 1
            else:
                norm_cat = normalize_format(raw_cat, config=lexicon.norm_config)
                if norm_cat in ("其他", "other"):
                    is_other = True
                    other_rows += 1
                lk = lexicon.lookup("category", str(raw_cat), category="*", brand_concept_id=None)
                if lk.matched and lk.concept_id is not None:
                    pred_cat_id = lk.concept_id
                else:
                    oov_rows += 1
                    if pending is not None:
                        pending.add(
                            attr_code="category",
                            category_scope="*",
                            brand_scope=None,
                            raw_value=str(raw_cat),
                            lookup=lk,
                            record_id=g.record_id,
                        )

        is_correct = pred_cat_id is not None and pred_cat_id == gold_cat
        if is_correct:
            correct += 1
            per_cat[gold_label]["correct"] += 1
            if is_hn:
                hn_correct += 1
        elif is_hn:
            if is_other:
                hn_other += 1
            # Misrouted into ONE of the 6 target categories (and != gold_cat)
            if pred_cat_id is not None and pred_cat_id in target_cats and pred_cat_id != gold_cat:
                hn_false_target += 1
                if gold_cat == non_target_id:
                    hn_nontarget_false_target += 1

    if total == 0:
        status = "unverifiable"
        overall_pass = None
        hn_pass = None
    else:
        overall_pass = check_rate_gate(correct, total, ">=", 98, 100)
        if hn_total == 0:
            hn_pass = None
            status = "unverifiable"
        else:
            hn_pass = check_rate_gate(hn_false_target, hn_total, "<=", 2, 100)
            status = "pass" if (overall_pass and hn_pass) else "fail"

    return {
        "metric": "A1",
        "status": status,
        "overall": {
            "correct": correct,
            "errors": total - correct,
            "total": total,
            "rate": _safe_rate(correct, total),
            "threshold": ">= 98%",
            "passed": overall_pass,
        },
        "hard_negative_false_target": {
            "false_target_count": hn_false_target,
            "total": hn_total,
            "rate": _safe_rate(hn_false_target, hn_total),
            "threshold": "<= 2%",
            "passed": hn_pass,
        },
        "diagnostics": {
            "missing_rows": missing_rows,
            "failed_rows": failed_rows,
            "abstain_rows": abstain_rows,
            "other_rows": other_rows,
            "oov_rows": oov_rows,
            "hn_all_errors": hn_total - hn_correct,
            "hn_all_error_rate": _safe_rate(hn_total - hn_correct, hn_total),
            "hn_other_count": hn_other,
            "hn_other_rate": _safe_rate(hn_other, hn_total),
            "nontarget_hn_false_target": hn_nontarget_false_target,
            "nontarget_hn_total": hn_nontarget_total,
            "nontarget_hn_false_target_rate": _safe_rate(hn_nontarget_false_target, hn_nontarget_total),
            "per_category": {
                k: {**v, "rate": _safe_rate(v["correct"], v["total"])}
                for k, v in sorted(per_cat.items())
            },
        },
    }


# ------------------------------------------------------------------------------
# A2 (Text/Structured Precision), A3 (Evidenced Recall), A5 (Visual Completion)
# ------------------------------------------------------------------------------


def score_a2_a3_a5(
    gold_records: list[GoldRecord],
    predictions: Mapping[str, PredictionRecord],
    lexicon: ConceptLexicon,
    *,
    pending: PendingReviewCollector | None = None,
    min_support: int = MIN_CELL_SUPPORT,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Score A2, A3, and A5 independently per (category x attribute) with support >= 10 gating."""
    target_cats = lexicon.target_category_ids()

    # Cell accumulators keyed by (cat_label, attr_code)
    text_cells: dict[tuple[str, str], dict[str, int]] = defaultdict(
        lambda: {
            "evidenced_support": 0,
            "text_pool_answered": 0,
            "correct": 0,
            "errors": 0,
            "hallucinated_on_missing": 0,
            "answered_on_evidenced": 0,
            "excluded_unverifiable": 0,
            "abstain": 0,
            "failed": 0,
            "missing_row": 0,
            "oov_errors": 0,
            "hierarchy_errors": 0,
            "upward_collapse_errors": 0,
            "reverse_refinement_errors": 0,
        }
    )
    vis_cells: dict[tuple[str, str], dict[str, int]] = defaultdict(
        lambda: {
            "judgeable_support": 0,
            "visual_pool_answered": 0,
            "correct": 0,
            "errors": 0,
            "hallucinated_on_missing": 0,
            "coverage_answered": 0,
            "excluded_unverifiable": 0,
            "abstain": 0,
            "failed": 0,
            "missing_row": 0,
            "oov_errors": 0,
            "hierarchy_errors": 0,
            "upward_collapse_errors": 0,
            "reverse_refinement_errors": 0,
        }
    )

    for g in gold_records:
        if g.role != "positive" or g.category_concept_id not in target_cats:
            continue
        cat_label = lexicon.get_category_label(g.category_concept_id)
        applicable_attrs = get_category_attributes(cat_label, lexicon)
        if not applicable_attrs:
            applicable_attrs = tuple(sorted(a for a in g.attributes.keys() if a != "category"))
        vision_allowed = get_vision_allowed_attributes(cat_label, lexicon)
        brand_scope = _gold_brand_scope(g)
        pred = predictions.get(g.record_id)

        for attr in applicable_attrs:
            if attr == "category":
                continue
            gslot = g.attributes.get(attr)
            if gslot is None:
                # Default unspecified slot on a positive record as MISSING with no evidence
                gslot = GoldSlot(status="MISSING", evidence_type="none")

            is_vis_allowed = attr in vision_allowed
            is_multi = _is_multi_attr(attr, lexicon)
            cell_key = (cat_label, attr)

            # Determine pool strictly by gold evidence & vision whitelist
            in_visual_pool = is_vis_allowed and not gslot.is_text_or_structured

            if in_visual_pool:
                vc = vis_cells[cell_key]
                if gslot.status == "unverifiable":
                    vc["excluded_unverifiable"] += 1
                    continue

                is_judgeable = gslot.status == "value" and gslot.is_visual
                if is_judgeable:
                    vc["judgeable_support"] += 1

                if is_multi:
                    state, mv_res = _classify_multivalue_prediction(
                        pred, attr, lexicon=lexicon, category_label=cat_label, pending=pending, record_id=g.record_id
                    )
                else:
                    state, lk, _ = _classify_scalar_prediction(
                        pred,
                        attr,
                        lexicon=lexicon,
                        category_label=cat_label,
                        brand_scope=brand_scope,
                        pending=pending,
                        record_id=g.record_id,
                    )

                if state == "missing_row":
                    vc["missing_row"] += 1
                elif state in ("record_failed", "slot_failed"):
                    vc["failed"] += 1
                elif state == "abstain":
                    vc["abstain"] += 1
                elif state == "answered":
                    vc["visual_pool_answered"] += 1
                    if is_judgeable:
                        vc["coverage_answered"] += 1
                        if is_multi:
                            all_hit = all(r.matched and r.concept_id is not None for _, r in mv_res)
                            pred_set = {r.concept_id for _, r in mv_res if r.matched and r.concept_id is not None}
                            gold_set = {lexicon.resolve_concept_id(attr, c) for c in gslot.concept_ids}
                            if all_hit and pred_set == gold_set:
                                vc["correct"] += 1
                            else:
                                vc["errors"] += 1
                                if not all_hit:
                                    vc["oov_errors"] += 1
                                else:
                                    up = any(
                                        lexicon.is_ancestor(pc, gc)
                                        for pc in (pred_set - gold_set)
                                        for gc in (gold_set - pred_set)
                                    )
                                    rev = any(
                                        lexicon.is_ancestor(gc, pc)
                                        for pc in (pred_set - gold_set)
                                        for gc in (gold_set - pred_set)
                                    )
                                    if up or rev:
                                        vc["hierarchy_errors"] += 1
                                        if up:
                                            vc["upward_collapse_errors"] += 1
                                        if rev:
                                            vc["reverse_refinement_errors"] += 1
                        else:
                            assert lk is not None
                            target_cid = (
                                lexicon.resolve_concept_id(attr, gslot.concept_id) if gslot.concept_id else None
                            )
                            if lk.matched and lk.concept_id == target_cid:
                                vc["correct"] += 1
                            else:
                                vc["errors"] += 1
                                if not lk.matched:
                                    vc["oov_errors"] += 1
                                elif lk.concept_id and target_cid:
                                    if lexicon.is_ancestor(lk.concept_id, target_cid):
                                        vc["hierarchy_errors"] += 1
                                        vc["upward_collapse_errors"] += 1
                                    elif lexicon.is_ancestor(target_cid, lk.concept_id):
                                        vc["hierarchy_errors"] += 1
                                        vc["reverse_refinement_errors"] += 1
                    else:
                        # gslot.status == "MISSING" in visual pool: guessing enters error denominator!
                        vc["errors"] += 1
                        vc["hallucinated_on_missing"] += 1
                continue

            # Text/structured pool (evidenced text/structured OR text-only MISSING)
            tc = text_cells[cell_key]
            if gslot.status == "unverifiable":
                tc["excluded_unverifiable"] += 1
                continue
            is_evidenced = gslot.status == "value" and gslot.is_text_or_structured
            if is_evidenced:
                tc["evidenced_support"] += 1

            if is_multi:
                state, mv_res = _classify_multivalue_prediction(
                    pred, attr, lexicon=lexicon, category_label=cat_label, pending=pending, record_id=g.record_id
                )
            else:
                state, lk, _ = _classify_scalar_prediction(
                    pred,
                    attr,
                    lexicon=lexicon,
                    category_label=cat_label,
                    brand_scope=brand_scope,
                    pending=pending,
                    record_id=g.record_id,
                )

            if state == "missing_row":
                tc["missing_row"] += 1
            elif state in ("record_failed", "slot_failed"):
                tc["failed"] += 1
            elif state == "abstain":
                tc["abstain"] += 1
            elif state == "answered":
                tc["text_pool_answered"] += 1
                if is_evidenced:
                    tc["answered_on_evidenced"] += 1
                    if is_multi:
                        all_hit = all(r.matched and r.concept_id is not None for _, r in mv_res)
                        pred_set = {r.concept_id for _, r in mv_res if r.matched and r.concept_id is not None}
                        gold_set = {lexicon.resolve_concept_id(attr, c) for c in gslot.concept_ids}
                        if all_hit and pred_set == gold_set:
                            tc["correct"] += 1
                        else:
                            tc["errors"] += 1
                            if not all_hit:
                                tc["oov_errors"] += 1
                            else:
                                up = any(
                                    lexicon.is_ancestor(pc, gc)
                                    for pc in (pred_set - gold_set)
                                    for gc in (gold_set - pred_set)
                                )
                                rev = any(
                                    lexicon.is_ancestor(gc, pc)
                                    for pc in (pred_set - gold_set)
                                    for gc in (gold_set - pred_set)
                                )
                                if up or rev:
                                    tc["hierarchy_errors"] += 1
                                    if up:
                                        tc["upward_collapse_errors"] += 1
                                    if rev:
                                        tc["reverse_refinement_errors"] += 1
                    else:
                        assert lk is not None
                        target_cid = (
                            lexicon.resolve_concept_id(attr, gslot.concept_id) if gslot.concept_id else None
                        )
                        if lk.matched and lk.concept_id == target_cid:
                            tc["correct"] += 1
                        else:
                            tc["errors"] += 1
                            if not lk.matched:
                                tc["oov_errors"] += 1
                            elif lk.concept_id and target_cid:
                                if lexicon.is_ancestor(lk.concept_id, target_cid):
                                    tc["hierarchy_errors"] += 1
                                    tc["upward_collapse_errors"] += 1
                                elif lexicon.is_ancestor(target_cid, lk.concept_id):
                                    tc["hierarchy_errors"] += 1
                                    tc["reverse_refinement_errors"] += 1
                else:
                    # Text-only MISSING slot guessed -> error in A2 precision!
                    tc["errors"] += 1
                    tc["hallucinated_on_missing"] += 1

    # Assemble A2 & A3 cell results
    a2_cells_out: dict[str, dict[str, Any]] = {}
    a3_cells_out: dict[str, dict[str, Any]] = {}
    a2_failed_cells: list[str] = []
    a2_gated_cells = 0
    a2_no_pred_cells: list[str] = []
    a3_failed_cells: list[str] = []
    a3_gated_cells = 0

    for (cat_label, attr), tc in sorted(text_cells.items()):
        ckey = f"{cat_label}.{attr}"
        support = tc["evidenced_support"]
        answered = tc["text_pool_answered"]
        correct = tc["correct"]
        gated = support >= min_support

        # A2
        if not gated:
            a2_cell_status = "report_only"
            a2_pass: bool | None = None
        elif answered == 0:
            a2_cell_status = "no_prediction"
            a2_pass = None
            a2_no_pred_cells.append(ckey)
        else:
            a2_gated_cells += 1
            a2_pass = check_rate_gate(correct, answered, ">=", 95, 100)
            a2_cell_status = "pass" if a2_pass else "fail"
            if not a2_pass:
                a2_failed_cells.append(ckey)

        a2_cells_out[ckey] = {
            "category": cat_label,
            "attribute": attr,
            "support": support,
            "gated": gated,
            "correct": correct,
            "errors": tc["errors"],
            "answered": answered,
            "rate": _safe_rate(correct, answered),
            "status": a2_cell_status,
            "passed": a2_pass,
            "hallucinated_on_missing": tc["hallucinated_on_missing"],
            "excluded_unverifiable": tc["excluded_unverifiable"],
            "abstain": tc["abstain"],
            "failed": tc["failed"],
            "missing_row": tc["missing_row"],
            "oov_errors": tc["oov_errors"],
            "hierarchy_errors": tc["hierarchy_errors"],
            "upward_collapse_errors": tc["upward_collapse_errors"],
            "reverse_refinement_errors": tc["reverse_refinement_errors"],
        }

        # A3
        if not gated:
            a3_cell_status = "report_only"
            a3_pass: bool | None = None
        else:
            a3_gated_cells += 1
            a3_pass = check_rate_gate(correct, support, ">=", 90, 100)
            a3_cell_status = "pass" if a3_pass else "fail"
            if not a3_pass:
                a3_failed_cells.append(ckey)

        a3_cells_out[ckey] = {
            "category": cat_label,
            "attribute": attr,
            "support": support,
            "gated": gated,
            "correct": correct,
            "evidenced": support,
            "rate": _safe_rate(correct, support),
            "answered_coverage_num": tc["answered_on_evidenced"],
            "answered_coverage_rate": _safe_rate(tc["answered_on_evidenced"], support),
            "status": a3_cell_status,
            "passed": a3_pass,
            "abstain": tc["abstain"],
            "failed": tc["failed"],
            "missing_row": tc["missing_row"],
        }

    # Assemble A5 cell results
    a5_cells_out: dict[str, dict[str, Any]] = {}
    a5_failed_cells: list[str] = []
    a5_gated_cells = 0
    a5_no_pred_cells: list[str] = []

    for (cat_label, attr), vc in sorted(vis_cells.items()):
        ckey = f"{cat_label}.{attr}"
        support = vc["judgeable_support"]
        answered = vc["visual_pool_answered"]
        correct = vc["correct"]
        gated = support >= min_support

        if not gated:
            a5_cell_status = "report_only"
            a5_pass: bool | None = None
        elif answered == 0:
            a5_cell_status = "no_prediction"
            a5_pass = None
            a5_no_pred_cells.append(ckey)
        else:
            a5_gated_cells += 1
            a5_pass = check_rate_gate(correct, answered, ">=", 90, 100)
            a5_cell_status = "pass" if a5_pass else "fail"
            if not a5_pass:
                a5_failed_cells.append(ckey)

        a5_cells_out[ckey] = {
            "category": cat_label,
            "attribute": attr,
            "support": support,
            "gated": gated,
            "correct": correct,
            "errors": vc["errors"],
            "answered": answered,
            "rate": _safe_rate(correct, answered),
            "coverage_num": vc["coverage_answered"],
            "coverage_den": support,
            "coverage_rate": _safe_rate(vc["coverage_answered"], support),
            "excluded_unverifiable": vc["excluded_unverifiable"],
            "status": a5_cell_status,
            "passed": a5_pass,
            "hallucinated_on_missing": vc["hallucinated_on_missing"],
            "abstain": vc["abstain"],
            "failed": vc["failed"],
            "missing_row": vc["missing_row"],
            "oov_errors": vc["oov_errors"],
            "hierarchy_errors": vc["hierarchy_errors"],
            "upward_collapse_errors": vc["upward_collapse_errors"],
            "reverse_refinement_errors": vc["reverse_refinement_errors"],
        }

    if a2_failed_cells:
        a2_status = "fail"
    elif a2_gated_cells > 0:
        a2_status = "pass"
    elif a2_no_pred_cells:
        a2_status = "no_prediction"
    else:
        a2_status = "unverifiable"

    if a3_failed_cells:
        a3_status = "fail"
    elif a3_gated_cells > 0:
        a3_status = "pass"
    else:
        a3_status = "unverifiable"

    if a5_failed_cells:
        a5_status = "fail"
    elif a5_gated_cells > 0:
        a5_status = "pass"
    elif a5_no_pred_cells:
        a5_status = "no_prediction"
    else:
        a5_status = "unverifiable"

    a2_report = {
        "metric": "A2",
        "status": a2_status,
        "threshold": ">= 95% per (category x attribute) with support >= 10",
        "min_support": min_support,
        "gated_cells": a2_gated_cells,
        "failed_cells": a2_failed_cells,
        "no_prediction_cells": a2_no_pred_cells,
        "cells": a2_cells_out,
    }
    a3_report = {
        "metric": "A3",
        "status": a3_status,
        "threshold": ">= 90% per (category x attribute) with support >= 10",
        "min_support": min_support,
        "gated_cells": a3_gated_cells,
        "failed_cells": a3_failed_cells,
        "cells": a3_cells_out,
    }
    a5_report = {
        "metric": "A5",
        "status": a5_status,
        "threshold": ">= 90% per vision-allowed (category x attribute) with support >= 10; coverage report-only",
        "min_support": min_support,
        "gated_cells": a5_gated_cells,
        "failed_cells": a5_failed_cells,
        "no_prediction_cells": a5_no_pred_cells,
        "cells": a5_cells_out,
    }
    return a2_report, a3_report, a5_report


# ------------------------------------------------------------------------------
# A4: Hard Parameter Precision (8 declared attrs only; excludes model_code & movement_model)
# ------------------------------------------------------------------------------


def score_a4(
    gold_records: list[GoldRecord],
    predictions: Mapping[str, PredictionRecord],
    lexicon: ConceptLexicon,
    *,
    pending: PendingReviewCollector | None = None,
) -> dict[str, Any]:
    """Score A4 globally over the 8 hard parameters (>= 98%)."""
    target_cats = lexicon.target_category_ids()
    hard_attrs = lexicon.hard_param_attrs or HARD_PARAM_ATTRS
    hard_set = set(hard_attrs)

    total_answered = 0
    total_correct = 0
    total_errors = 0
    total_abstain = 0
    total_failed = 0
    total_missing_row = 0
    total_excluded_unverifiable = 0
    per_attr: dict[str, dict[str, int]] = defaultdict(
        lambda: {"answered": 0, "correct": 0, "errors": 0, "hallucinated_on_missing": 0, "abstain": 0, "failed": 0}
    )

    for g in gold_records:
        if g.role != "positive" or g.category_concept_id not in target_cats:
            continue
        cat_label = lexicon.get_category_label(g.category_concept_id)
        applicable = get_category_attributes(cat_label, lexicon)
        if not applicable:
            applicable = tuple(g.attributes.keys())
        pred = predictions.get(g.record_id)

        for attr in applicable:
            if attr not in hard_set:
                continue
            gslot = g.attributes.get(attr) or GoldSlot(status="MISSING", evidence_type="none")
            if gslot.status == "unverifiable":
                total_excluded_unverifiable += 1
                continue
            pa = per_attr[attr]

            state, lk, _ = _classify_scalar_prediction(
                pred,
                attr,
                lexicon=lexicon,
                category_label=cat_label,
                brand_scope=None,
                pending=pending,
                record_id=g.record_id,
            )
            if state == "missing_row":
                total_missing_row += 1
            elif state in ("record_failed", "slot_failed"):
                total_failed += 1
                pa["failed"] += 1
            elif state == "abstain":
                total_abstain += 1
                pa["abstain"] += 1
            elif state == "answered":
                total_answered += 1
                pa["answered"] += 1
                assert lk is not None
                if (
                    gslot.status == "value"
                    and gslot.is_text_or_structured
                    and lk.matched
                    and lk.concept_id == gslot.concept_id
                ):
                    total_correct += 1
                    pa["correct"] += 1
                else:
                    total_errors += 1
                    pa["errors"] += 1
                    if gslot.status != "value":
                        pa["hallucinated_on_missing"] += 1

    if total_answered == 0:
        status = "no_prediction"
        passed: bool | None = None
    else:
        passed = check_rate_gate(total_correct, total_answered, ">=", 98, 100)
        status = "pass" if passed else "fail"

    return {
        "metric": "A4",
        "status": status,
        "correct": total_correct,
        "errors": total_errors,
        "answered": total_answered,
        "rate": _safe_rate(total_correct, total_answered),
        "threshold": ">= 98%",
        "passed": passed,
        "hard_param_attributes": list(hard_attrs),
        "diagnostics": {
            "abstain": total_abstain,
            "failed": total_failed,
            "missing_row": total_missing_row,
            "excluded_unverifiable": total_excluded_unverifiable,
            "per_attribute": {
                k: {**v, "rate": _safe_rate(v["correct"], v["answered"])}
                for k, v in sorted(per_attr.items())
            },
        },
    }


# ------------------------------------------------------------------------------
# A6 (Wrong Merge = 0) & A7 (Synonym Split <= 5%)
# ------------------------------------------------------------------------------


def _resolve_equiv_map(equivalence: EquivalenceTable | Mapping[str, str] | None) -> Mapping[str, str]:
    if equivalence is None:
        return {}
    if isinstance(equivalence, EquivalenceTable):
        return equivalence.concept_to_primary
    return equivalence


def _fold_cid(cid: str | None, eq_map: Mapping[str, str]) -> str | None:
    if cid is None:
        return None
    return eq_map.get(cid, cid)


A6GroupSignature = tuple[str, tuple[str, ...], tuple[str, ...]]


def _a6_group_signature(entry: Mapping[str, Any]) -> A6GroupSignature:
    """Build canonical (attr_code, sorted record_ids, sorted true_concepts) key for A6 baseline diffing."""
    attr_code = entry.get("attr_code")
    if not isinstance(attr_code, str) or not attr_code.strip():
        raise ValueError(f"A6 wrong_merge_details entry missing valid attr_code: {entry!r}")
    if "record_ids" not in entry or not isinstance(entry["record_ids"], (list, tuple, set, frozenset)):
        raise ValueError(
            "A6 baseline wrong_merge_details entry is missing 'record_ids'; "
            "regenerate baseline report with the current scorer before using --a6-baseline."
        )
    if "true_concepts" not in entry or not isinstance(entry["true_concepts"], (list, tuple, set, frozenset)):
        raise ValueError(f"A6 wrong_merge_details entry missing valid true_concepts: {entry!r}")
    return (
        attr_code.strip(),
        tuple(sorted({str(r) for r in entry["record_ids"]})),
        tuple(sorted({str(c) for c in entry["true_concepts"]})),
    )


def _extract_a6_baseline_signatures(a6_baseline: Any) -> set[A6GroupSignature] | None:
    """Extract canonical mixed-group signatures from a baseline scoring report, A6 dict, or detail list."""
    if a6_baseline is None:
        return None
    if isinstance(a6_baseline, (set, frozenset)):
        return set(a6_baseline)
    details: Any
    if isinstance(a6_baseline, Mapping):
        if "wrong_merge_details" in a6_baseline:
            details = a6_baseline["wrong_merge_details"]
        elif isinstance(a6_baseline.get("metrics"), Mapping) and isinstance(
            a6_baseline["metrics"].get("A6"), Mapping
        ):
            a6_sec = a6_baseline["metrics"]["A6"]
            if "wrong_merge_details" not in a6_sec:
                raise ValueError("A6 baseline report metrics.A6 is missing 'wrong_merge_details'.")
            details = a6_sec["wrong_merge_details"]
        else:
            raise ValueError(
                "Unsupported --a6-baseline JSON structure: expected metrics.A6.wrong_merge_details "
                "or top-level wrong_merge_details."
            )
    elif isinstance(a6_baseline, (list, tuple)):
        details = a6_baseline
    else:
        raise ValueError(f"Unsupported a6_baseline type: {type(a6_baseline).__name__}")
    if not isinstance(details, list):
        raise ValueError("A6 baseline wrong_merge_details must be a list.")
    return {_a6_group_signature(item) for item in details}


def score_a6_a7(
    gold_records: list[GoldRecord],
    predictions: Mapping[str, PredictionRecord],
    lexicon: ConceptLexicon,
    *,
    pending: PendingReviewCollector | None = None,
    equivalence: EquivalenceTable | Mapping[str, str] | None = None,
    a6_baseline: Any = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Score A6 & A7 globally per attribute across all categories.

    Equivalence ID folding (3.0.8+) is applied strictly inside `score_a6_a7` after
    lexicon lookup / resolution, preserving raw IDs in diagnostics while keeping
    `load_gold_jsonl` and A2/A3/A5 completely invariant.

    Per the 2026-12-14 A6 ruling, A6 gates only on:
    - grouping-caused wrong merges (`true_grouping_wrong_merge`), including
      multi-value attributes with >= 2 gold concepts collapsed onto a single scalar group;
    - spillover-shaped mixed groups newly introduced relative to `a6_baseline`
      (`release_introduced`), when `a6_baseline` is provided.
    Baseline/ungated upstream extraction misprediction spillovers are reported
    separately without failing A6.
    """
    target_cats = lexicon.target_category_ids()
    eq_map = _resolve_equiv_map(equivalence)
    baseline_sigs = _extract_a6_baseline_signatures(a6_baseline)

    # A6 structures: attr -> group_id -> ...
    group_true_concepts: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    group_raw_true_concepts: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    group_pred_concepts: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    group_categories: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    group_member_records: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    group_scalar_collapse: dict[str, set[str]] = defaultdict(set)

    # A7 structures: attr -> true_concept_id -> record_id -> set of group_ids
    # Deduplicated by (record_id, attr, atomic_concept_id) so each item contributes
    # at most one member per (attr, true_concept_id).
    concept_members: dict[str, dict[str, dict[str, set[str]]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(set))
    )

    total_grouped_members = 0
    ungrouped_members = 0
    oov_grouped_members = 0
    extra_lexicon_grouped_members = 0
    missing_gold_grouped_members = 0
    scalar_collapse_events: list[dict[str, Any]] = []

    for g in gold_records:
        if g.role != "positive" or g.category_concept_id not in target_cats:
            continue
        pred = predictions.get(g.record_id)
        if pred is None or _is_pred_record_failed(pred):
            continue

        cat_label = lexicon.get_category_label(g.category_concept_id)
        applicable = get_category_attributes(cat_label, lexicon)
        if not applicable:
            applicable = tuple(sorted(a for a in g.attributes.keys() if a != "category"))
        brand_scope = _gold_brand_scope(g)

        for attr in applicable:
            if attr == "category":
                continue
            gslot = g.attributes.get(attr)
            if attr not in pred.attributes:
                continue
            raw_val = pred.attributes[attr]
            if detect_status_sentinel(raw_val, config=lexicon.norm_config) is not None:
                continue

            is_multi = _is_multi_attr(attr, lexicon) or isinstance(raw_val, list)

            if is_multi:
                raw_gold_set = (
                    {lexicon.resolve_concept_id(attr, c) for c in gslot.concept_ids}
                    if (gslot is not None and gslot.status == "value")
                    else set()
                )
                gold_set = {_fold_cid(c, eq_map) for c in raw_gold_set}
                # Check scalar collapse of multiple gold concepts onto a single scalar group_id
                if attr in pred.scalar_group_collapsed_multivalue:
                    collapsed_gid = pred.scalar_group_collapsed_multivalue[attr]
                    scalar_collapse_events.append(
                        {"record_id": g.record_id, "attr_code": attr, "group_id": collapsed_gid}
                    )
                    if len(gold_set) >= 2:
                        for raw_gc in raw_gold_set:
                            gc = _fold_cid(raw_gc, eq_map)
                            assert gc is not None
                            group_raw_true_concepts[attr][collapsed_gid].add(raw_gc)
                            group_true_concepts[attr][collapsed_gid].add(gc)
                        group_categories[attr][collapsed_gid].add(cat_label)
                        group_member_records[attr][collapsed_gid].add(g.record_id)
                        group_scalar_collapse[attr].add(collapsed_gid)

                pairs = pred.paired_multivalue.get(attr, ())
                seen_item_concept_group: set[tuple[str, str]] = set()
                for elem_val, gid in pairs:
                    if detect_status_sentinel(elem_val, config=lexicon.norm_config) is not None:
                        continue
                    if not gid:
                        ungrouped_members += 1
                        continue
                    total_grouped_members += 1
                    lk = lexicon.lookup(attr, elem_val, category=cat_label, brand_concept_id=None)
                    if lk.matched and lk.concept_id is not None:
                        raw_cid = lk.concept_id
                        cid = _fold_cid(raw_cid, eq_map)
                        assert cid is not None
                        if (cid, gid) in seen_item_concept_group:
                            continue
                        seen_item_concept_group.add((cid, gid))

                        # Both State 1 (in gold_set) and State 2 (extra valid lexicon concept) enter A6!
                        group_raw_true_concepts[attr][gid].add(raw_cid)
                        group_true_concepts[attr][gid].add(cid)
                        group_pred_concepts[attr][gid].add(cid)
                        group_categories[attr][gid].add(cat_label)
                        group_member_records[attr][gid].add(g.record_id)

                        if cid in gold_set:
                            # State 1: enters A7 true-concept synonym pair stats
                            concept_members[attr][cid][g.record_id].add(gid)
                        else:
                            # State 2: valid lexicon concept not in this record's gold
                            extra_lexicon_grouped_members += 1
                    else:
                        # State 3: OOV grouped member
                        oov_grouped_members += 1
                        if pending is not None:
                            pending.add(
                                attr_code=attr,
                                category_scope=cat_label,
                                brand_scope=None,
                                raw_value=elem_val,
                                lookup=lk,
                                record_id=g.record_id,
                            )
                continue

            # Scalar attribute
            raw_gid = pred.groups.get(attr)
            gid = raw_gid.strip() if isinstance(raw_gid, str) and raw_gid.strip() else None
            if gid is None:
                ungrouped_members += 1
                continue

            total_grouped_members += 1
            lk = lexicon.lookup(
                attr,
                raw_val,
                category=cat_label,
                brand_concept_id=brand_scope if attr == "series" else None,
            )
            folded_pred_cid = _fold_cid(lk.concept_id, eq_map) if (lk.matched and lk.concept_id is not None) else None
            pred_tag = folded_pred_cid if folded_pred_cid is not None else f"OOV:{lk.normalized_key}"

            if gslot is None or gslot.status != "value" or not gslot.concept_id:
                missing_gold_grouped_members += 1
                continue

            raw_gold_cid = lexicon.resolve_concept_id(attr, gslot.concept_id)
            gold_cid = _fold_cid(raw_gold_cid, eq_map)
            assert gold_cid is not None
            group_raw_true_concepts[attr][gid].add(raw_gold_cid)
            group_true_concepts[attr][gid].add(gold_cid)
            group_pred_concepts[attr][gid].add(pred_tag)
            group_categories[attr][gid].add(cat_label)
            group_member_records[attr][gid].add(g.record_id)
            concept_members[attr][gold_cid][g.record_id].add(gid)

    # Compute A6 wrong merges
    wrong_merge_details: list[dict[str, Any]] = []
    per_attr_a6: dict[str, dict[str, int]] = {}
    true_grouping_merges = 0
    scalar_collapse_wrong_merges = 0
    upstream_spillover_merges = 0
    release_introduced_merges = 0

    for attr, grp_map in sorted(group_true_concepts.items()):
        wm_cnt = 0
        attr_gated_cnt = 0
        attr_spillover_cnt = 0
        attr_release_intro_cnt = 0
        for gid, cset in sorted(grp_map.items()):
            if len(cset) >= 2:
                wm_cnt += 1
                sorted_cs = sorted(cset)
                raw_sorted_cs = sorted(group_raw_true_concepts[attr].get(gid, set()))
                pred_cs = sorted(group_pred_concepts[attr].get(gid, set()))
                cats = sorted(group_categories[attr].get(gid, set()))
                member_rids = sorted(group_member_records[attr].get(gid, set()))
                has_hierarchy = any(
                    lexicon.are_hierarchically_related(sorted_cs[i], sorted_cs[j])
                    for i in range(len(sorted_cs))
                    for j in range(i + 1, len(sorted_cs))
                )
                is_cross_cat = len(cats) >= 2
                has_scalar_collapse = gid in group_scalar_collapse[attr]
                if has_scalar_collapse or len(pred_cs) >= 2:
                    attribution = "true_grouping_wrong_merge"
                    is_gated = True
                    true_grouping_merges += 1
                    attr_gated_cnt += 1
                    if has_scalar_collapse:
                        scalar_collapse_wrong_merges += 1
                else:
                    sig = (attr, tuple(member_rids), tuple(sorted_cs))
                    if baseline_sigs is not None and sig not in baseline_sigs:
                        attribution = "release_introduced"
                        is_gated = True
                        release_introduced_merges += 1
                        attr_release_intro_cnt += 1
                        attr_gated_cnt += 1
                    else:
                        attribution = "upstream_extraction_misprediction_spillover"
                        is_gated = False
                        upstream_spillover_merges += 1
                        attr_spillover_cnt += 1
                wrong_merge_details.append(
                    {
                        "attr_code": attr,
                        "group_id": gid,
                        "record_ids": member_rids,
                        "true_concepts": sorted_cs,
                        "raw_true_concepts": raw_sorted_cs,
                        "predicted_concepts": pred_cs,
                        "categories": cats,
                        "record_count": len(member_rids),
                        "has_hierarchy_collapse": has_hierarchy,
                        "has_scalar_collapse": has_scalar_collapse,
                        "is_cross_category": is_cross_cat,
                        "is_gated": is_gated,
                        "attribution": attribution,
                    }
                )
        per_attr_a6[attr] = {
            "total_groups": len(grp_map),
            "wrong_merge_groups": wm_cnt,
            "gated_wrong_merge_groups": attr_gated_cnt,
            "upstream_spillover_groups": attr_spillover_cnt,
            "release_introduced_groups": attr_release_intro_cnt,
        }

    wrong_merge_total = len(wrong_merge_details)
    gated_wrong_merge_total = true_grouping_merges + release_introduced_merges
    baseline_compared = baseline_sigs is not None
    if baseline_sigs is not None:
        gate_basis = (
            "grouping_wrong_merge + scalar_collapse + release_introduced_vs_baseline "
            f"(baseline_groups={len(baseline_sigs)})"
        )
    else:
        gate_basis = (
            "grouping_wrong_merge + scalar_collapse "
            "(no --a6-baseline supplied; release_introduced check not performed)"
        )

    if total_grouped_members == 0 and not scalar_collapse_events:
        a6_status = "unverifiable"
        a6_passed: bool | None = None
    else:
        a6_passed = gated_wrong_merge_total == 0
        a6_status = "pass" if a6_passed else "fail"

    a6_report = {
        "metric": "A6",
        "status": a6_status,
        "wrong_merge_groups": wrong_merge_total,
        "gated_wrong_merge_groups": gated_wrong_merge_total,
        "upstream_spillover_groups": upstream_spillover_merges,
        "release_introduced_groups": release_introduced_merges,
        "baseline_compared": baseline_compared,
        "gate_basis": gate_basis,
        "total_grouped_members": total_grouped_members,
        "threshold": "= 0",
        "passed": a6_passed,
        "per_attribute": per_attr_a6,
        "wrong_merge_details": wrong_merge_details,
        "diagnostics": {
            "true_grouping_wrong_merges": true_grouping_merges,
            "scalar_collapse_wrong_merges": scalar_collapse_wrong_merges,
            "upstream_misprediction_spillover_merges": upstream_spillover_merges,
            "release_introduced_merges": release_introduced_merges,
            "baseline_compared": baseline_compared,
            "baseline_group_count": len(baseline_sigs) if baseline_sigs is not None else None,
            "ungrouped_members": ungrouped_members,
            "oov_grouped_members": oov_grouped_members,
            "extra_lexicon_grouped_members": extra_lexicon_grouped_members,
            "missing_gold_grouped_members": missing_gold_grouped_members,
            "scalar_collapse_events": scalar_collapse_events,
        },
    }

    # Compute A7 synonym splits: C(n, 2) - sum C(n_i, 2)
    # Members are deduplicated by (record_id, attr, atomic_concept_id): n is the number of
    # distinct items carrying (attr, cid). Two distinct items form an unsplit pair iff both
    # map uniquely to the same single group_id.
    total_syn_pairs = 0
    total_split_pairs = 0
    same_item_multi_group_members = 0
    per_attr_a7: dict[str, dict[str, Any]] = {}

    for attr, cmap in sorted(concept_members.items()):
        attr_total_pairs = 0
        attr_split_pairs = 0
        for cid, item_groups in sorted(cmap.items()):
            for gids in item_groups.values():
                if len(gids) > 1:
                    same_item_multi_group_members += 1
            n = len(item_groups)
            if n < 2:
                continue
            by_gid: dict[str, int] = defaultdict(int)
            for gids in item_groups.values():
                if len(gids) == 1:
                    by_gid[next(iter(gids))] += 1
            c_n_2 = n * (n - 1) // 2
            same_pairs = sum(cnt * (cnt - 1) // 2 for cnt in by_gid.values())
            attr_total_pairs += c_n_2
            attr_split_pairs += c_n_2 - same_pairs
        total_syn_pairs += attr_total_pairs
        total_split_pairs += attr_split_pairs
        per_attr_a7[attr] = {
            "split_pairs": attr_split_pairs,
            "total_pairs": attr_total_pairs,
            "rate": _safe_rate(attr_split_pairs, attr_total_pairs),
        }

    if total_syn_pairs == 0:
        a7_status = "unverifiable"
        a7_passed: bool | None = None
    else:
        a7_passed = check_rate_gate(total_split_pairs, total_syn_pairs, "<=", 5, 100)
        a7_status = "pass" if a7_passed else "fail"

    a7_report = {
        "metric": "A7",
        "status": a7_status,
        "split_pairs": total_split_pairs,
        "total_synonym_pairs": total_syn_pairs,
        "rate": _safe_rate(total_split_pairs, total_syn_pairs),
        "threshold": "<= 5%",
        "passed": a7_passed,
        "per_attribute": per_attr_a7,
        "diagnostics": {
            "ungrouped_members": ungrouped_members,
            "oov_grouped_members": oov_grouped_members,
            "extra_lexicon_grouped_members": extra_lexicon_grouped_members,
            "same_item_concept_multi_group_members": same_item_multi_group_members,
        },
    }

    return a6_report, a7_report


# ------------------------------------------------------------------------------
# A8 (Incremental 50+50 vs 100) & A9 (Order Invariance)
# ------------------------------------------------------------------------------


def _extract_attr_partition(
    run_preds: Mapping[str, PredictionRecord],
    expected_ids: list[str],
    attr_code: str,
    lexicon: ConceptLexicon,
    gold_by_id: Mapping[str, GoldRecord] | None = None,
) -> tuple[frozenset[frozenset[Any]], frozenset[Any]]:
    """Build group-ID-invariant partition `(blocks, ungrouped)` for one attribute."""
    groups_map: dict[str, set[Any]] = defaultdict(set)
    ungrouped: set[Any] = set()
    is_multi = _is_multi_attr(attr_code, lexicon)

    for rid in expected_ids:
        pred = run_preds.get(rid)
        if pred is None or _is_pred_record_failed(pred):
            continue
        if attr_code not in pred.attributes:
            continue
        raw_val = pred.attributes[attr_code]
        if detect_status_sentinel(raw_val, config=lexicon.norm_config) is not None:
            continue

        g_rec = gold_by_id.get(rid) if gold_by_id else None
        cat_label = (
            lexicon.get_category_label(g_rec.category_concept_id)
            if g_rec is not None
            else (pred.category or "*")
        )
        brand_scope = _gold_brand_scope(g_rec) if g_rec is not None else None

        if is_multi or isinstance(raw_val, list):
            pairs = pred.paired_multivalue.get(attr_code, ())
            for elem_val, gid in pairs:
                if detect_status_sentinel(elem_val, config=lexicon.norm_config) is not None:
                    continue
                lk = lexicon.lookup(attr_code, elem_val, category=cat_label, brand_concept_id=None)
                if lk.matched and lk.concept_id is not None:
                    member_id: Any = (rid, attr_code, f"concept:{lk.concept_id}")
                else:
                    member_id = (rid, attr_code, f"oov:{cat_label}:{brand_scope or ''}:{lk.normalized_key}")
                if gid:
                    groups_map[gid].add(member_id)
                else:
                    ungrouped.add(member_id)
        else:
            raw_gid = pred.groups.get(attr_code)
            gid = raw_gid.strip() if isinstance(raw_gid, str) and raw_gid.strip() else None
            member_id = rid
            if gid:
                groups_map[gid].add(member_id)
            else:
                ungrouped.add(member_id)

    blocks = frozenset(frozenset(members) for members in groups_map.values() if members)
    return blocks, frozenset(ungrouped)


def score_a8_or_a9(
    metric: Literal["A8", "A9"],
    run_a: Mapping[str, PredictionRecord],
    run_b: Mapping[str, PredictionRecord],
    expected_record_ids: Iterable[str],
    lexicon: ConceptLexicon,
    *,
    gold_records: list[GoldRecord] | None = None,
    attributes: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Score partition consistency across two runs (invariant to group ID renaming)."""
    exp_ids = list(dict.fromkeys(str(x) for x in expected_record_ids))
    missing_a = sorted(rid for rid in exp_ids if rid not in run_a)
    missing_b = sorted(rid for rid in exp_ids if rid not in run_b)

    gold_by_id = {g.record_id: g for g in (gold_records or [])}

    if attributes is not None:
        attr_list = sorted({str(a) for a in attributes if str(a) != "category"})
    else:
        seen_attrs: set[str] = set()
        for rid in exp_ids:
            for run in (run_a, run_b):
                p = run.get(rid)
                if p is not None:
                    seen_attrs.update(k for k in p.attributes.keys() if k != "category")
        attr_list = sorted(seen_attrs)

    comparable = 0
    consistent = 0
    unobserved_attrs: list[str] = []
    divergent_attrs: list[str] = []
    per_attr: dict[str, dict[str, Any]] = {}

    for attr in attr_list:
        blocks_a, ung_a = _extract_attr_partition(run_a, exp_ids, attr, lexicon, gold_by_id)
        blocks_b, ung_b = _extract_attr_partition(run_b, exp_ids, attr, lexicon, gold_by_id)
        if not blocks_a and not blocks_b and not ung_a and not ung_b:
            unobserved_attrs.append(attr)
            per_attr[attr] = {"status": "unobserved", "consistent": None}
            continue
        comparable += 1
        same = (blocks_a == blocks_b) and (ung_a == ung_b)
        if same:
            consistent += 1
        else:
            divergent_attrs.append(attr)
        per_attr[attr] = {
            "status": "consistent" if same else "divergent",
            "consistent": same,
            "groups_a": len(blocks_a),
            "groups_b": len(blocks_b),
            "ungrouped_a": len(ung_a),
            "ungrouped_b": len(ung_b),
        }

    manifest_ok = (len(missing_a) == 0) and (len(missing_b) == 0) and (len(exp_ids) > 0)

    if not exp_ids:
        status = "unverifiable"
        passed: bool | None = None
    elif not manifest_ok:
        status = "fail"
        passed = False
    elif comparable == 0:
        status = "unverifiable"
        passed = None
    else:
        passed = check_rate_gate(consistent, comparable, ">=", 95, 100)
        status = "pass" if passed else "fail"

    return {
        "metric": metric,
        "status": status,
        "consistent_attributes": consistent,
        "comparable_attributes": comparable,
        "rate": _safe_rate(consistent, comparable),
        "threshold": ">= 95%",
        "passed": passed,
        "expected_record_count": len(exp_ids),
        "manifest_complete": manifest_ok,
        "missing_expected_ids_a": missing_a,
        "missing_expected_ids_b": missing_b,
        "divergent_attributes": divergent_attrs,
        "unobserved_attributes": unobserved_attrs,
        "per_attribute": per_attr,
    }


# ------------------------------------------------------------------------------
# A10: hitCount Ledger Accuracy (Deviation = 0)
# ------------------------------------------------------------------------------


def _is_valid_nonneg_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val >= 0


def score_a10(snapshot: LedgerSnapshot) -> dict[str, Any]:
    """Score A10 ledger integrity across all active/pending groups including 0-member groups."""
    invalid_sources = {"", "missing", "self_backfilled", "none"}
    if snapshot.recorded_source.strip().lower() in invalid_sources:
        return {
            "metric": "A10",
            "status": "unverifiable",
            "reason": f"No independent recorded hitCount source ({snapshot.recorded_source!r}).",
            "recorded_source": snapshot.recorded_source,
            "actual_source": snapshot.actual_source,
            "total_groups": len(snapshot.groups),
            "drift_groups": 0,
            "incomplete_groups": 0,
            "material_conflict_groups": 0,
            "missing_groups": len(snapshot.actual_only_group_ids) + len(snapshot.recorded_only_group_ids),
            "threshold": "deviation = 0",
            "passed": None,
        }

    drift_details: list[dict[str, Any]] = []
    incomplete_details: list[dict[str, Any]] = []
    conflict_details: list[dict[str, Any]] = []
    zero_zero_groups = 0

    for g in snapshot.groups:
        if g.cross_domain_conflicts:
            conflict_details.append(
                {
                    "group_id": g.group_id,
                    "attr_code": g.attr_code,
                    "reason": "cross_domain_conflict",
                    "cross_domain_conflicts": list(g.cross_domain_conflicts),
                }
            )
            continue

        # 1. Validate recorded_hit_count (0 IS valid; missing/NULL/negative/bool is incomplete!)
        if not g.has_recorded_field or not _is_valid_nonneg_int(g.recorded_hit_count):
            incomplete_details.append(
                {
                    "group_id": g.group_id,
                    "attr_code": g.attr_code,
                    "reason": "recorded_hit_count_null_or_missing",
                    "recorded_hit_count": g.recorded_hit_count,
                }
            )
            continue

        rec_cnt = int(g.recorded_hit_count)

        # 2. Validate actual side (item_keys and/or distinct_item_count)
        if not g.has_item_keys and not g.has_distinct_item_count:
            incomplete_details.append(
                {
                    "group_id": g.group_id,
                    "attr_code": g.attr_code,
                    "reason": "actual_membership_missing",
                }
            )
            continue

        keys_cnt: int | None = None
        if g.has_item_keys:
            if not isinstance(g.item_keys, list):
                incomplete_details.append(
                    {
                        "group_id": g.group_id,
                        "attr_code": g.attr_code,
                        "reason": "invalid_item_keys_type",
                    }
                )
                continue
            keys_cnt = len({str(k) for k in g.item_keys})

        decl_cnt: int | None = None
        if g.has_distinct_item_count:
            if not _is_valid_nonneg_int(g.distinct_item_count):
                incomplete_details.append(
                    {
                        "group_id": g.group_id,
                        "attr_code": g.attr_code,
                        "reason": "invalid_distinct_item_count",
                        "distinct_item_count": g.distinct_item_count,
                    }
                )
                continue
            decl_cnt = int(g.distinct_item_count)

        if keys_cnt is not None and decl_cnt is not None and keys_cnt != decl_cnt:
            conflict_details.append(
                {
                    "group_id": g.group_id,
                    "attr_code": g.attr_code,
                    "item_keys_distinct_count": keys_cnt,
                    "declared_distinct_item_count": decl_cnt,
                }
            )
            continue

        actual_cnt = keys_cnt if keys_cnt is not None else decl_cnt
        assert actual_cnt is not None

        if rec_cnt == 0 and actual_cnt == 0:
            zero_zero_groups += 1
        elif rec_cnt != actual_cnt:
            drift_details.append(
                {
                    "group_id": g.group_id,
                    "attr_code": g.attr_code,
                    "recorded_hit_count": rec_cnt,
                    "actual_distinct_items": actual_cnt,
                    "drift": rec_cnt - actual_cnt,
                }
            )

    missing_group_details = [
        {"group_id": gid, "reason": "present_in_actual_missing_from_recorded"}
        for gid in snapshot.actual_only_group_ids
    ] + [
        {"group_id": gid, "reason": "present_in_recorded_missing_from_actual"}
        for gid in snapshot.recorded_only_group_ids
    ]

    total_checked = len(snapshot.groups) + len(missing_group_details)
    if total_checked == 0:
        status = "unverifiable"
        passed: bool | None = None
    else:
        passed = (
            len(drift_details) == 0
            and len(incomplete_details) == 0
            and len(conflict_details) == 0
            and len(missing_group_details) == 0
        )
        status = "pass" if passed else "fail"

    return {
        "metric": "A10",
        "status": status,
        "recorded_source": snapshot.recorded_source,
        "actual_source": snapshot.actual_source,
        "total_groups": total_checked,
        "zero_zero_groups": zero_zero_groups,
        "drift_groups": len(drift_details),
        "incomplete_groups": len(incomplete_details),
        "material_conflict_groups": len(conflict_details),
        "missing_groups": len(missing_group_details),
        "threshold": "deviation = 0",
        "passed": passed,
        "drift_details": drift_details,
        "incomplete_details": incomplete_details,
        "conflict_details": conflict_details,
        "missing_group_details": missing_group_details,
    }


# ------------------------------------------------------------------------------
# A11: Fault Handling (100% explicit FAILED)
# ------------------------------------------------------------------------------


def score_a11(
    injections: list[FaultInjection],
    predictions: Mapping[str, PredictionRecord],
) -> dict[str, Any]:
    """Score A11: 100% of injected faults must be explicitly marked FAILED at injected scope."""
    total = len(injections)
    if total == 0:
        return {
            "metric": "A11",
            "status": "unverifiable",
            "marked_failed": 0,
            "total_injected": 0,
            "rate": None,
            "threshold": "= 100%",
            "passed": None,
            "missed_injections": [],
            "by_fault_type": {},
        }

    marked = 0
    missed: list[dict[str, Any]] = []
    by_type: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "marked_failed": 0})

    for inj in injections:
        by_type[inj.fault_type]["total"] += 1
        pred = predictions.get(inj.record_id)
        if pred is None:
            missed.append(
                {
                    "record_id": inj.record_id,
                    "fault_type": inj.fault_type,
                    "scope": inj.scope,
                    "attr_code": inj.attr_code,
                    "reason": "missing_record",
                }
            )
            continue

        if inj.scope == "record":
            st_ok = normalize_format(pred.item_status) == "failed"
            cat_ok = (pred.category is None) or (normalize_format(pred.category) == "failed")
            if st_ok and cat_ok:
                marked += 1
                by_type[inj.fault_type]["marked_failed"] += 1
            else:
                missed.append(
                    {
                        "record_id": inj.record_id,
                        "fault_type": inj.fault_type,
                        "scope": inj.scope,
                        "attr_code": None,
                        "observed_item_status": pred.item_status,
                        "observed_category": pred.category,
                        "reason": "record_not_marked_failed",
                    }
                )
        else:
            assert inj.attr_code is not None
            if inj.attr_code not in pred.attributes:
                missed.append(
                    {
                        "record_id": inj.record_id,
                        "fault_type": inj.fault_type,
                        "scope": inj.scope,
                        "attr_code": inj.attr_code,
                        "reason": "missing_attribute_slot",
                    }
                )
                continue
            val = pred.attributes[inj.attr_code]
            if isinstance(val, str) and normalize_format(val) == "failed":
                marked += 1
                by_type[inj.fault_type]["marked_failed"] += 1
            else:
                missed.append(
                    {
                        "record_id": inj.record_id,
                        "fault_type": inj.fault_type,
                        "scope": inj.scope,
                        "attr_code": inj.attr_code,
                        "observed_value": val,
                        "reason": "attribute_not_marked_failed",
                    }
                )

    passed = marked == total
    return {
        "metric": "A11",
        "status": "pass" if passed else "fail",
        "marked_failed": marked,
        "total_injected": total,
        "rate": _safe_rate(marked, total),
        "threshold": "= 100%",
        "passed": passed,
        "missed_injections": missed,
        "by_fault_type": {
            k: {**v, "rate": _safe_rate(v["marked_failed"], v["total"])}
            for k, v in sorted(by_type.items())
        },
    }


# ------------------------------------------------------------------------------
# A12: Nickname Grouping & Cross-Brand Isolation
# ------------------------------------------------------------------------------


def _extract_brand_scope_tokens(scope_key: str | None) -> set[str]:
    """Extract normalized brand scope identifiers from a Product Hub `scope_key` string."""
    if not scope_key:
        return set()
    raw = scope_key.strip()
    if not raw:
        return set()
    tokens: set[str] = set()
    for part in raw.split("|"):
        seg = part.strip()
        if not seg:
            continue
        low = seg.lower()
        if low.startswith("brand:"):
            val = seg.split(":", 1)[1].strip().lower()
            if val:
                tokens.add(val)
        elif low.startswith("brand_") and ":" not in low:
            tokens.add(low)
    return tokens


def _scope_matches_expected(
    actual_scope_key: str | None,
    expected_scope_key: str | None,
    brand_concept_id: str | None,
    target_attr: str,
) -> bool:
    """Verify catalog group `scope_key` matches required semantic parent entity for the A12 slot."""
    if actual_scope_key is None:
        return False
    actual = actual_scope_key.strip()
    if expected_scope_key is not None:
        exp = expected_scope_key.strip()
        if exp == "":
            return actual == ""
        exp_tokens = _extract_brand_scope_tokens(exp)
        act_tokens = _extract_brand_scope_tokens(actual)
        if exp_tokens:
            return act_tokens == exp_tokens
        return actual.lower() == exp.lower()

    if target_attr == "series":
        if not brand_concept_id or not brand_concept_id.strip():
            return False
        exp_b = _extract_brand_scope_tokens(brand_concept_id) or {brand_concept_id.strip().lower()}
        return _extract_brand_scope_tokens(actual) == exp_b

    if target_attr in SHARED_STYLE_ATTRS:
        return actual == ""
    if actual == "":
        return True
    if brand_concept_id:
        exp_b = _extract_brand_scope_tokens(brand_concept_id) or {brand_concept_id.strip().lower()}
        return _extract_brand_scope_tokens(actual) == exp_b
    return False


def _fold_attr_concept(
    attr_code: str,
    concept_id: str | None,
    lexicon: ConceptLexicon,
    eq_map: Mapping[str, str],
) -> str | None:
    if not concept_id:
        return None
    cid = concept_id.strip()
    if lexicon.is_concept_applicable(attr_code, cid):
        cid = lexicon.resolve_concept_id(attr_code, cid)
    return _fold_cid(cid, eq_map)


def _extract_pred_slot_groups(
    pred: PredictionRecord,
    attr_code: str,
    norm_nickname: str,
    lexicon: ConceptLexicon,
) -> tuple[bool, tuple[str, ...]]:
    """Return `(is_failed, emitted_group_ids)` for `(pred, attr_code, norm_nickname)`."""
    if _is_pred_record_failed(pred):
        return True, ()
    raw_attr = pred.attributes.get(attr_code)
    if detect_status_sentinel(raw_attr, config=lexicon.norm_config) == "FAILED":
        return True, ()

    g_entry = pred.groups.get(attr_code)
    if g_entry is None:
        return False, ()
    if isinstance(g_entry, str):
        gs = g_entry.strip()
        return (False, (gs,)) if gs else (False, ())
    if isinstance(g_entry, dict):
        matched: list[str] = []
        for k, gv in g_entry.items():
            kn = normalize_format(str(k), config=lexicon.norm_config)
            if kn == norm_nickname or str(k).strip() == norm_nickname:
                if isinstance(gv, str) and gv.strip():
                    matched.append(gv.strip())
        return False, tuple(matched)
    if isinstance(g_entry, list):
        pairs = pred.paired_multivalue.get(attr_code, ())
        matched_list: list[str] = []
        for elem_val, gid in pairs:
            if gid and normalize_format(elem_val, config=lexicon.norm_config) == norm_nickname:
                matched_list.append(gid)
        if matched_list:
            return False, tuple(matched_list)
        non_empty = tuple(str(x).strip() for x in g_entry if isinstance(x, str) and x.strip())
        return False, () if pairs else non_empty
    return False, ()


def _match_case_memberships(
    case: A12CaseSlot,
    mem_list: list[GroupMembershipEntry],
    lexicon: ConceptLexicon,
) -> list[GroupMembershipEntry]:
    """Match committed membership rows belonging to one `(record_id, normalized_nickname, target_attr)` slot."""
    if not mem_list:
        return []
    disambiguated = [
        m
        for m in mem_list
        if m.normalized_surface
        and (
            m.normalized_surface == case.normalized_nickname
            or normalize_format(m.normalized_surface, config=lexicon.norm_config) == case.normalized_nickname
        )
    ]
    if disambiguated:
        return disambiguated
    has_other_surfaces = any(m.normalized_surface is not None for m in mem_list)
    if has_other_surfaces:
        return []
    return mem_list


def _validate_a12_materials(
    *,
    cases_suite: A12CaseSuite,
    predictions: Mapping[str, PredictionRecord] | None,
    group_index: GroupIndex | None,
    lexicon: ConceptLexicon,
    equivalence: EquivalenceTable | Mapping[str, str] | None,
) -> tuple[
    list[dict[str, Any]],
    dict[str, GroupIndexEntry],
    dict[tuple[str, str], list[GroupMembershipEntry]],
    dict[str, tuple[bool, tuple[str, ...]]],
]:
    """Verify A12 materials: no missing rows, duplicate cases, incomplete catalog, dangling IDs, ledger/pred mismatches, or release drift."""
    errors: list[dict[str, Any]] = list(cases_suite.parse_errors)
    catalog_by_id: dict[str, GroupIndexEntry] = {}
    memberships_by_rec_attr: dict[tuple[str, str], list[GroupMembershipEntry]] = defaultdict(list)
    pred_groups_by_case: dict[str, tuple[bool, tuple[str, ...]]] = {}

    if predictions is None:
        errors.append({"code": "missing_predictions", "detail": "predictions input is required for A12"})
    if group_index is None:
        errors.append({"code": "missing_group_index", "detail": "--group-index input is required for A12"})
        return errors, catalog_by_id, memberships_by_rec_attr, pred_groups_by_case

    errors.extend(group_index.parse_errors)

    release = group_index.release
    rel_id = str(release.get("release_id") or release.get("releaseId") or release.get("id") or "").strip()
    if release.get("vocab_version") and lexicon.lexicon_version and str(release["vocab_version"]).strip() != lexicon.lexicon_version:
        errors.append(
            {
                "code": "release_mismatch",
                "field": "vocab_version",
                "expected": lexicon.lexicon_version,
                "actual": release.get("vocab_version"),
            }
        )
    if release.get("manifest_sha256") and lexicon.manifest_sha256 and str(release["manifest_sha256"]).strip() != lexicon.manifest_sha256:
        errors.append(
            {
                "code": "release_mismatch",
                "field": "manifest_sha256",
                "expected": lexicon.manifest_sha256,
                "actual": release.get("manifest_sha256"),
            }
        )
    if (
        isinstance(equivalence, EquivalenceTable)
        and release.get("equivalence_sha256")
        and str(release["equivalence_sha256"]).strip() != equivalence.sha256
    ):
        errors.append(
            {
                "code": "release_mismatch",
                "field": "equivalence_sha256",
                "expected": equivalence.sha256,
                "actual": release.get("equivalence_sha256"),
            }
        )
    for k, exp_v in cases_suite.expected_release.items():
        if release.get(k) != exp_v:
            errors.append(
                {
                    "code": "release_mismatch",
                    "field": k,
                    "expected": exp_v,
                    "actual": release.get(k),
                }
            )

    for entry in group_index.groups:
        if entry.group_id and entry.group_id not in catalog_by_id:
            catalog_by_id[entry.group_id] = entry
        if entry.release_id and rel_id and entry.release_id != rel_id:
            errors.append(
                {
                    "code": "release_mismatch",
                    "group_id": entry.group_id,
                    "expected": rel_id,
                    "actual": entry.release_id,
                }
            )
        if entry.status == "active" and entry.attr_code not in ALL_OPEN_VALUE_ATTRS and not entry.target_concept_id:
            errors.append(
                {
                    "code": "incomplete_catalog",
                    "group_id": entry.group_id,
                    "detail": "active closed-attribute catalog entry missing target_concept_id",
                }
            )

    for mem in group_index.memberships:
        memberships_by_rec_attr[(mem.record_id, mem.attr_code)].append(mem)
        if mem.release_id and rel_id and mem.release_id != rel_id:
            errors.append(
                {
                    "code": "release_mismatch",
                    "record_id": mem.record_id,
                    "expected": rel_id,
                    "actual": mem.release_id,
                }
            )
        cat = catalog_by_id.get(mem.group_id)
        if cat is None:
            errors.append(
                {
                    "code": "dangling_group_id",
                    "source": "group_index.memberships",
                    "record_id": mem.record_id,
                    "attr_code": mem.attr_code,
                    "group_id": mem.group_id,
                }
            )
            continue
        if mem.attr_code != cat.attr_code:
            errors.append(
                {
                    "code": "pred_actual_mismatch",
                    "detail": "membership attr_code != catalog attr_code",
                    "record_id": mem.record_id,
                    "group_id": mem.group_id,
                }
            )
        if mem.group_code and cat.group_code and mem.group_code != cat.group_code:
            errors.append(
                {
                    "code": "incomplete_catalog",
                    "detail": "membership group_code != catalog group_code",
                    "group_id": mem.group_id,
                }
            )

    if predictions is None:
        return errors, catalog_by_id, memberships_by_rec_attr, pred_groups_by_case

    for case in cases_suite.cases:
        pred = predictions.get(case.record_id)
        if pred is None:
            errors.append(
                {
                    "code": "missing_prediction_row",
                    "case_id": case.case_id,
                    "record_id": case.record_id,
                }
            )
            continue

        for pattr, pgval in pred.groups.items():
            pg_ids: list[str] = []
            if isinstance(pgval, str) and pgval.strip():
                pg_ids.append(pgval.strip())
            elif isinstance(pgval, list):
                pg_ids.extend(str(x).strip() for x in pgval if isinstance(x, str) and x.strip())
            elif isinstance(pgval, dict):
                pg_ids.extend(str(v).strip() for v in pgval.values() if isinstance(v, str) and v.strip())
            for gid in pg_ids:
                if gid not in catalog_by_id:
                    errors.append(
                        {
                            "code": "dangling_group_id",
                            "source": "predictions",
                            "record_id": case.record_id,
                            "attr_code": pattr,
                            "group_id": gid,
                        }
                    )

        pred_failed, emitted_gids = _extract_pred_slot_groups(
            pred, case.target_attr, case.normalized_nickname, lexicon
        )
        pred_groups_by_case[case.case_id] = (pred_failed, emitted_gids)

        if len(emitted_gids) > 1:
            errors.append(
                {
                    "code": "duplicate_slot",
                    "case_id": case.case_id,
                    "record_id": case.record_id,
                    "attr_code": case.target_attr,
                    "group_ids": list(emitted_gids),
                }
            )

        matched_mems = _match_case_memberships(
            case, memberships_by_rec_attr.get((case.record_id, case.target_attr), []), lexicon
        )
        actual_gids = {m.group_id for m in matched_mems}

        if emitted_gids:
            gid = emitted_gids[0]
            if gid in catalog_by_id and gid not in actual_gids:
                errors.append(
                    {
                        "code": "pred_actual_mismatch",
                        "case_id": case.case_id,
                        "record_id": case.record_id,
                        "attr_code": case.target_attr,
                        "predicted_group_id": gid,
                        "actual_group_ids": sorted(actual_gids),
                    }
                )
        elif not pred_failed:
            active_hidden = [
                m.group_id
                for m in matched_mems
                if m.status == "active"
                and catalog_by_id.get(m.group_id) is not None
                and catalog_by_id[m.group_id].status == "active"
            ]
            if active_hidden:
                errors.append(
                    {
                        "code": "hidden_actual_group",
                        "case_id": case.case_id,
                        "record_id": case.record_id,
                        "attr_code": case.target_attr,
                        "actual_group_ids": sorted(set(active_hidden)),
                    }
                )

    return errors, catalog_by_id, memberships_by_rec_attr, pred_groups_by_case


def _detect_cross_brand_slot_error(
    case: A12CaseSlot,
    cat: GroupIndexEntry,
    lexicon: ConceptLexicon,
    eq_map: Mapping[str, str],
) -> str | None:
    """Detect whether a predicted group points to a DIFFERENT brand's group/concept."""
    if case.target_attr in SHARED_STYLE_ATTRS or not case.brand_concept_id:
        return None
    case_brand = case.brand_concept_id.strip().lower()
    scope_brands = _extract_brand_scope_tokens(cat.scope_key)
    if scope_brands and scope_brands != {case_brand}:
        return f"group_scope_brands={sorted(scope_brands)} != case_brand={case_brand}"
    if cat.target_concept_id:
        folded_gid_cid = _fold_attr_concept(case.target_attr, cat.target_concept_id, lexicon, eq_map)
        centry = lexicon.concepts.get(folded_gid_cid or "") or lexicon.concepts.get(cat.target_concept_id)
        if centry is not None and centry.brand_scopes:
            concept_brands = {b.lower() for b in centry.brand_scopes}
            if case_brand not in concept_brands:
                return f"group_concept_brands={sorted(concept_brands)} != case_brand={case_brand}"
    return None


def score_a12(
    cases_suite: A12CaseSuite,
    predictions: Mapping[str, PredictionRecord] | None,
    group_index: GroupIndex | None,
    lexicon: ConceptLexicon,
    *,
    equivalence: EquivalenceTable | Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Score A12 nickname grouping accuracy, recall, cross-brand isolation, and material integrity."""
    eq_map = _resolve_equiv_map(equivalence)
    material_errors, catalog_by_id, memberships_by_rec_attr, pred_groups_by_case = _validate_a12_materials(
        cases_suite=cases_suite,
        predictions=predictions,
        group_index=group_index,
        lexicon=lexicon,
        equivalence=equivalence,
    )

    if material_errors:
        return {
            "metric": "A12",
            "status": "fail",
            "passed": False,
            "material_valid": False,
            "material_errors": material_errors,
            "release": dict(group_index.release) if group_index is not None else {},
            "precision": {"correct": 0, "predicted_grouped": 0, "rate": None, "threshold": ">= 95%", "passed": False},
            "recall": {"correct": 0, "positive_total": 0, "rate": None, "threshold": ">= 90%", "passed": False},
            "counts": {
                "C": 0,
                "P": 0,
                "T": len([c for c in cases_suite.cases if c.polarity == "positive"]),
                "wrong_count": 0,
                "positive_wrong_count": 0,
                "negative_false_group_count": 0,
                "abstain_count": 0,
                "negative_abstain_count": 0,
                "failed_count": 0,
                "pending_only_count": 0,
                "pending_emitted_as_business_count": 0,
                "total_cases": len(cases_suite.cases),
            },
            "cross_brand": {
                "min_comparable_pairs": cases_suite.min_comparable_pairs,
                "sealed_comparable_pair_specs": len(cases_suite.comparable_pairs),
                "qualified_comparable_pairs": 0,
                "both_emitted_comparable_pairs": 0,
                "covered_nickname_brand_pairs": [],
                "collision_pairs": 0,
                "cross_brand_misassigned_slots": 0,
                "collision_details": [],
                "misassignment_details": [],
                "coverage_sufficient": False,
            },
            "breakdowns": {"by_polarity": {}, "by_brand": {}, "by_attribute": {}},
            "failure_reasons": [f"material_invalid({len(material_errors)} errors)"],
            "threshold": ">= 95% precision, >= 90% recall, 0 cross-brand collisions/misassignments",
        }

    c_cnt = 0
    p_cnt = 0
    t_cnt = 0
    pos_wrong = 0
    neg_false_grp = 0
    abstain_cnt = 0
    neg_abstain_cnt = 0
    failed_cnt = 0
    pending_only_cnt = 0
    pending_emitted_cnt = 0

    def _new_bucket() -> dict[str, int]:
        return {"C": 0, "P": 0, "T": 0, "wrong": 0, "abstain": 0, "failed": 0}

    by_pol: dict[str, dict[str, Any]] = {"positive": _new_bucket(), "negative": _new_bucket()}
    by_brand: dict[str, dict[str, Any]] = {}
    by_attr: dict[str, dict[str, Any]] = {}

    misassigned_slot_ids: set[str] = set()
    misassignment_details: list[dict[str, Any]] = []
    emitted_cat_by_case: dict[str, GroupIndexEntry | None] = {}
    case_by_id: dict[str, A12CaseSlot] = {}

    for case in cases_suite.cases:
        case_by_id[case.case_id] = case
        bkey = case.brand_concept_id or "MISSING_BRAND"
        pol_b = by_pol[case.polarity]
        br_b = by_brand.setdefault(bkey, _new_bucket())
        at_b = by_attr.setdefault(case.target_attr, _new_bucket())

        pred_failed, emitted_gids = pred_groups_by_case.get(case.case_id, (False, ()))
        matched_mems = _match_case_memberships(
            case, memberships_by_rec_attr.get((case.record_id, case.target_attr), []), lexicon
        )
        has_pending_mem = any(
            (m.status == "pending")
            or (catalog_by_id.get(m.group_id) is not None and catalog_by_id[m.group_id].status == "pending")
            for m in matched_mems
        )

        if case.polarity == "positive":
            t_cnt += 1
            pol_b["T"] += 1
            br_b["T"] += 1
            at_b["T"] += 1

        if pred_failed and not emitted_gids:
            emitted_cat_by_case[case.case_id] = None
            failed_cnt += 1
            pol_b["failed"] += 1
            br_b["failed"] += 1
            at_b["failed"] += 1
            continue

        if not emitted_gids:
            emitted_cat_by_case[case.case_id] = None
            if case.polarity == "positive":
                abstain_cnt += 1
                pol_b["abstain"] += 1
                br_b["abstain"] += 1
                at_b["abstain"] += 1
                if has_pending_mem:
                    pending_only_cnt += 1
            else:
                neg_abstain_cnt += 1
                pol_b["abstain"] += 1
                br_b["abstain"] += 1
                at_b["abstain"] += 1
            continue

        gid = emitted_gids[0]
        cat = catalog_by_id[gid]
        emitted_cat_by_case[case.case_id] = cat
        p_cnt += 1
        pol_b["P"] += 1
        br_b["P"] += 1
        at_b["P"] += 1

        if cat.status == "pending":
            pending_emitted_cnt += 1

        slot_xb_err = _detect_cross_brand_slot_error(case, cat, lexicon, eq_map)
        if slot_xb_err is not None:
            misassigned_slot_ids.add(case.case_id)
            misassignment_details.append(
                {
                    "case_id": case.case_id,
                    "record_id": case.record_id,
                    "attr_code": case.target_attr,
                    "case_brand": case.brand_concept_id,
                    "group_id": cat.group_id,
                    "group_scope_key": cat.scope_key,
                    "target_concept_id": cat.target_concept_id,
                    "reason": slot_xb_err,
                }
            )

        if case.polarity == "negative":
            neg_false_grp += 1
            pol_b["wrong"] += 1
            br_b["wrong"] += 1
            at_b["wrong"] += 1
            continue

        exp_folded = _fold_attr_concept(case.target_attr, case.expected_concept_id, lexicon, eq_map)
        act_folded = _fold_attr_concept(case.target_attr, cat.target_concept_id, lexicon, eq_map)
        is_correct = (
            cat.status == "active"
            and cat.attr_code == case.target_attr
            and _scope_matches_expected(cat.scope_key, case.expected_scope_key, case.brand_concept_id, case.target_attr)
            and exp_folded is not None
            and act_folded == exp_folded
        )
        if is_correct:
            c_cnt += 1
            pol_b["C"] += 1
            br_b["C"] += 1
            at_b["C"] += 1
        else:
            pos_wrong += 1
            pol_b["wrong"] += 1
            br_b["wrong"] += 1
            at_b["wrong"] += 1

    # Evaluate pairwise cross-brand comparable checks & collision counts
    qualified_pair_keys: set[tuple[str, str, tuple[str, str]]] = set()
    both_emitted_pair_keys: set[tuple[str, str, tuple[str, str]]] = set()
    collision_details: list[dict[str, Any]] = []

    for spec in cases_suite.comparable_pairs:
        ca = case_by_id.get(spec.case_id_a)
        cb = case_by_id.get(spec.case_id_b)
        if ca is None or cb is None or ca.case_id == cb.case_id or ca.record_id == cb.record_id:
            continue
        ba = (ca.brand_concept_id or spec.brand_a or "").strip()
        bb = (cb.brand_concept_id or spec.brand_b or "").strip()
        attr = spec.target_attr
        if not ba or not bb or ba == bb or attr in SHARED_STYLE_ATTRS:
            continue

        ga = emitted_cat_by_case.get(ca.case_id)
        gb = emitted_cat_by_case.get(cb.case_id)
        if ga is not None and gb is not None:
            if ga.group_id == gb.group_id or (ga.group_code and ga.group_code == gb.group_code):
                collision_details.append(
                    {
                        "pair_id": spec.pair_id,
                        "normalized_nickname": spec.normalized_nickname,
                        "attr_code": attr,
                        "brand_a": ba,
                        "brand_b": bb,
                        "group_id_a": ga.group_id,
                        "group_id_b": gb.group_id,
                        "group_code": ga.group_code,
                    }
                )

        if ga is not None and cb.expected_concept_id and ca.case_id not in misassigned_slot_ids:
            ga_cid = _fold_attr_concept(attr, ga.target_concept_id, lexicon, eq_map)
            cb_cid = _fold_attr_concept(attr, cb.expected_concept_id, lexicon, eq_map)
            if ga_cid and cb_cid and ga_cid == cb_cid:
                misassigned_slot_ids.add(ca.case_id)
                misassignment_details.append(
                    {"case_id": ca.case_id, "pair_id": spec.pair_id, "reason": "matched_partner_brand_target"}
                )
        if gb is not None and ca.expected_concept_id and cb.case_id not in misassigned_slot_ids:
            gb_cid = _fold_attr_concept(attr, gb.target_concept_id, lexicon, eq_map)
            ca_cid = _fold_attr_concept(attr, ca.expected_concept_id, lexicon, eq_map)
            if gb_cid and ca_cid and gb_cid == ca_cid:
                misassigned_slot_ids.add(cb.case_id)
                misassignment_details.append(
                    {"case_id": cb.case_id, "pair_id": spec.pair_id, "reason": "matched_partner_brand_target"}
                )

        if (
            ca.polarity == "positive"
            and cb.polarity == "positive"
            and ca.target_attr == cb.target_attr == attr
            and ca.normalized_nickname == cb.normalized_nickname
        ):
            ea = _fold_attr_concept(attr, ca.expected_concept_id, lexicon, eq_map)
            eb = _fold_attr_concept(attr, cb.expected_concept_id, lexicon, eq_map)
            if ea and eb and ea != eb:
                sorted_brands = tuple(sorted((ba.lower(), bb.lower())))
                dedup_key = (attr, ca.normalized_nickname, (sorted_brands[0], sorted_brands[1]))
                qualified_pair_keys.add(dedup_key)
                if ga is not None and gb is not None and ga.status == "active" and gb.status == "active":
                    both_emitted_pair_keys.add(dedup_key)

    for bdict in (by_pol, by_brand, by_attr):
        for bucket in bdict.values():
            bucket["precision_rate"] = _safe_rate(bucket["C"], bucket["P"])
            bucket["recall_rate"] = _safe_rate(bucket["C"], bucket["T"])

    prec_ok = check_rate_gate(c_cnt, p_cnt, ">=", 95, 100) if p_cnt > 0 else None
    rec_ok = check_rate_gate(c_cnt, t_cnt, ">=", 90, 100) if t_cnt > 0 else None
    min_req = cases_suite.min_comparable_pairs
    qualified_cnt = len(qualified_pair_keys)
    both_emitted_cnt = len(both_emitted_pair_keys)
    coverage_sufficient = bool(
        min_req is not None and min_req >= 1 and qualified_cnt >= min_req and both_emitted_cnt >= min_req
    )

    collision_pairs = len(collision_details)
    misassigned_cnt = len(misassignment_details)
    failure_reasons: list[str] = []

    if collision_pairs > 0:
        failure_reasons.append(f"cross_brand_collisions={collision_pairs}")
    if misassigned_cnt > 0:
        failure_reasons.append(f"cross_brand_misassigned_slots={misassigned_cnt}")
    if prec_ok is False:
        failure_reasons.append(f"precision_below_95pct({c_cnt}/{p_cnt})")
    if rec_ok is False:
        failure_reasons.append(f"recall_below_90pct({c_cnt}/{t_cnt})")

    if collision_pairs > 0 or misassigned_cnt > 0 or prec_ok is False or rec_ok is False:
        status = "fail"
        passed: bool | None = False
    elif p_cnt == 0 or t_cnt == 0 or not coverage_sufficient:
        status = "unverifiable"
        passed = None
        if min_req is None or min_req < 1:
            failure_reasons.append("missing_min_comparable_pairs_spec")
        elif qualified_cnt < min_req:
            failure_reasons.append(f"insufficient_qualified_pairs({qualified_cnt}<{min_req})")
        elif both_emitted_cnt < min_req:
            failure_reasons.append(f"insufficient_both_emitted_comparable_pairs({both_emitted_cnt}<{min_req})")
    else:
        status = "pass"
        passed = True

    return {
        "metric": "A12",
        "status": status,
        "passed": passed,
        "material_valid": True,
        "material_errors": [],
        "release": dict(group_index.release) if group_index is not None else {},
        "precision": {
            "correct": c_cnt,
            "predicted_grouped": p_cnt,
            "rate": _safe_rate(c_cnt, p_cnt),
            "threshold": ">= 95%",
            "passed": prec_ok,
        },
        "recall": {
            "correct": c_cnt,
            "positive_total": t_cnt,
            "rate": _safe_rate(c_cnt, t_cnt),
            "threshold": ">= 90%",
            "passed": rec_ok,
        },
        "counts": {
            "C": c_cnt,
            "P": p_cnt,
            "T": t_cnt,
            "wrong_count": pos_wrong + neg_false_grp,
            "positive_wrong_count": pos_wrong,
            "negative_false_group_count": neg_false_grp,
            "abstain_count": abstain_cnt,
            "negative_abstain_count": neg_abstain_cnt,
            "failed_count": failed_cnt,
            "pending_only_count": pending_only_cnt,
            "pending_emitted_as_business_count": pending_emitted_cnt,
            "total_cases": len(cases_suite.cases),
        },
        "cross_brand": {
            "min_comparable_pairs": min_req,
            "sealed_comparable_pair_specs": len(cases_suite.comparable_pairs),
            "qualified_comparable_pairs": qualified_cnt,
            "both_emitted_comparable_pairs": both_emitted_cnt,
            "covered_nickname_brand_pairs": [
                {"attr": k[0], "normalized_nickname": k[1], "brands": list(k[2])}
                for k in sorted(both_emitted_pair_keys)
            ],
            "collision_pairs": collision_pairs,
            "cross_brand_misassigned_slots": misassigned_cnt,
            "collision_details": collision_details,
            "misassignment_details": misassignment_details,
            "coverage_sufficient": coverage_sufficient,
        },
        "breakdowns": {
            "by_polarity": by_pol,
            "by_brand": by_brand,
            "by_attribute": by_attr,
        },
        "failure_reasons": failure_reasons,
        "threshold": ">= 95% precision, >= 90% recall, 0 cross-brand collisions/misassignments",
    }


# ------------------------------------------------------------------------------
# Unified Suite Evaluation & Shared-Object Markdown Renderer
# ------------------------------------------------------------------------------


def _gate_entry(metric: str, threshold: str, status: str, summary: str) -> dict[str, Any]:
    return {
        "metric": metric,
        "threshold": threshold,
        "status": status,  # "pass" | "fail" | "no_prediction" | "unverifiable" | "not_evaluated"
        "summary": summary,
    }


def _fmt_pct(rate: float | None) -> str:
    if rate is None:
        return "N/A"
    return f"{rate * 100:.2f}%"


def evaluate_suite(
    *,
    lexicon: ConceptLexicon,
    gold_records: list[GoldRecord] | None = None,
    predictions: Mapping[str, PredictionRecord] | None = None,
    a8_runs: tuple[Mapping[str, PredictionRecord], Mapping[str, PredictionRecord], list[str]] | None = None,
    a9_runs: tuple[Mapping[str, PredictionRecord], Mapping[str, PredictionRecord], list[str]] | None = None,
    ledger_snapshot: LedgerSnapshot | None = None,
    fault_injections: list[FaultInjection] | None = None,
    fault_predictions: Mapping[str, PredictionRecord] | None = None,
    min_support: int = MIN_CELL_SUPPORT,
    include_pending_record_ids: bool = True,
    equivalence: EquivalenceTable | Mapping[str, str] | None = None,
    a12_cases: A12CaseSuite | None = None,
    group_index: GroupIndex | None = None,
    a6_baseline: Any = None,
) -> dict[str, Any]:
    """Run all provided A1–A12 evaluations and emit one canonical decision table."""
    pending = PendingReviewCollector(lexicon)
    metrics: dict[str, Any] = {}
    gates: list[dict[str, Any]] = []

    if gold_records is not None and predictions is not None:
        a1 = score_a1(gold_records, predictions, lexicon, pending=pending)
        a2, a3, a5 = score_a2_a3_a5(gold_records, predictions, lexicon, pending=pending, min_support=min_support)
        a4 = score_a4(gold_records, predictions, lexicon, pending=pending)
        a6, a7 = score_a6_a7(
            gold_records,
            predictions,
            lexicon,
            pending=pending,
            equivalence=equivalence,
            a6_baseline=a6_baseline,
        )

        metrics.update({"A1": a1, "A2": a2, "A3": a3, "A4": a4, "A5": a5, "A6": a6, "A7": a7})

        gates.append(
            _gate_entry(
                "A1",
                ">= 98% overall, <= 2% HN false-target",
                a1["status"],
                f"overall={a1['overall']['correct']}/{a1['overall']['total']} ({_fmt_pct(a1['overall']['rate'])}), "
                f"HN_false_target={a1['hard_negative_false_target']['false_target_count']}/"
                f"{a1['hard_negative_false_target']['total']} ({_fmt_pct(a1['hard_negative_false_target']['rate'])})",
            )
        )
        gates.append(
            _gate_entry(
                "A2",
                ">= 95% per (cat x attr), support >= 10",
                a2["status"],
                f"gated={a2['gated_cells']}, failed={len(a2['failed_cells'])}, no_pred={len(a2['no_prediction_cells'])}",
            )
        )
        gates.append(
            _gate_entry(
                "A3",
                ">= 90% per (cat x attr), support >= 10",
                a3["status"],
                f"gated={a3['gated_cells']}, failed={len(a3['failed_cells'])}",
            )
        )
        gates.append(
            _gate_entry(
                "A4",
                ">= 98% hard params",
                a4["status"],
                f"{a4['correct']}/{a4['answered']} ({_fmt_pct(a4['rate'])})",
            )
        )
        gates.append(
            _gate_entry(
                "A5",
                ">= 90% visual per (cat x attr), support >= 10",
                a5["status"],
                f"gated={a5['gated_cells']}, failed={len(a5['failed_cells'])}, no_pred={len(a5['no_prediction_cells'])}",
            )
        )
        a6_baseline_note = "baseline_compared=yes" if a6["baseline_compared"] else "baseline_compared=no"
        gates.append(
            _gate_entry(
                "A6",
                "= 0 gated wrong merges",
                a6["status"],
                f"gated={a6['gated_wrong_merge_groups']} "
                f"(grouping={a6['diagnostics']['true_grouping_wrong_merges']}, "
                f"release_introduced={a6['release_introduced_groups']}), "
                f"spillover={a6['upstream_spillover_groups']}, "
                f"total_mixed={a6['wrong_merge_groups']}, "
                f"members={a6['total_grouped_members']}, {a6_baseline_note}",
            )
        )
        gates.append(
            _gate_entry(
                "A7",
                "<= 5% synonym split pairs",
                a7["status"],
                f"split={a7['split_pairs']}/{a7['total_synonym_pairs']} ({_fmt_pct(a7['rate'])})",
            )
        )
    else:
        for m, th in (
            ("A1", ">= 98% overall, <= 2% HN false-target"),
            ("A2", ">= 95% per (cat x attr), support >= 10"),
            ("A3", ">= 90% per (cat x attr), support >= 10"),
            ("A4", ">= 98% hard params"),
            ("A5", ">= 90% visual per (cat x attr), support >= 10"),
            ("A6", "= 0 gated wrong merges"),
            ("A7", "<= 5% synonym split pairs"),
        ):
            gates.append(_gate_entry(m, th, "not_evaluated", "gold/predictions not supplied"))

    if a8_runs is not None:
        a8 = score_a8_or_a9("A8", a8_runs[0], a8_runs[1], a8_runs[2], lexicon, gold_records=gold_records)
        metrics["A8"] = a8
        gates.append(
            _gate_entry(
                "A8",
                ">= 95% attributes consistent",
                a8["status"],
                f"{a8['consistent_attributes']}/{a8['comparable_attributes']} ({_fmt_pct(a8['rate'])})",
            )
        )
    else:
        gates.append(_gate_entry("A8", ">= 95% attributes consistent", "not_evaluated", "incremental runs not supplied"))

    if a9_runs is not None:
        a9 = score_a8_or_a9("A9", a9_runs[0], a9_runs[1], a9_runs[2], lexicon, gold_records=gold_records)
        metrics["A9"] = a9
        gates.append(
            _gate_entry(
                "A9",
                ">= 95% attributes consistent",
                a9["status"],
                f"{a9['consistent_attributes']}/{a9['comparable_attributes']} ({_fmt_pct(a9['rate'])})",
            )
        )
    else:
        gates.append(_gate_entry("A9", ">= 95% attributes consistent", "not_evaluated", "shuffled runs not supplied"))

    if ledger_snapshot is not None:
        a10 = score_a10(ledger_snapshot)
        metrics["A10"] = a10
        gates.append(
            _gate_entry(
                "A10",
                "deviation = 0",
                a10["status"],
                f"groups={a10['total_groups']}, drift={a10['drift_groups']}, "
                f"incomplete={a10['incomplete_groups']}, conflict={a10['material_conflict_groups']}, "
                f"missing={a10['missing_groups']}",
            )
        )
    else:
        gates.append(_gate_entry("A10", "deviation = 0", "not_evaluated", "ledger snapshot not supplied"))

    if fault_injections is not None:
        f_preds = fault_predictions if fault_predictions is not None else (predictions or {})
        a11 = score_a11(fault_injections, f_preds)
        metrics["A11"] = a11
        gates.append(
            _gate_entry(
                "A11",
                "= 100% explicit FAILED",
                a11["status"],
                f"{a11['marked_failed']}/{a11['total_injected']} ({_fmt_pct(a11['rate'])})",
            )
        )
    else:
        gates.append(_gate_entry("A11", "= 100% explicit FAILED", "not_evaluated", "fault manifest not supplied"))

    if a12_cases is not None:
        a12 = score_a12(a12_cases, predictions, group_index, lexicon, equivalence=equivalence)
        metrics["A12"] = a12
        gates.append(
            _gate_entry(
                "A12",
                ">= 95% prec, >= 90% rec, 0 cross-brand",
                a12["status"],
                f"prec={a12['counts']['C']}/{a12['counts']['P']} ({_fmt_pct(a12['precision']['rate'])}), "
                f"rec={a12['counts']['C']}/{a12['counts']['T']} ({_fmt_pct(a12['recall']['rate'])}), "
                f"collisions={a12['cross_brand']['collision_pairs']}, "
                f"misassigned={a12['cross_brand']['cross_brand_misassigned_slots']}, "
                f"pairs={a12['cross_brand']['both_emitted_comparable_pairs']}/{a12['cross_brand']['min_comparable_pairs']}",
            )
        )

    evaluated_statuses = [g["status"] for g in gates if g["status"] != "not_evaluated"]
    if any(s == "fail" for s in evaluated_statuses):
        overall_status = "fail"
    elif evaluated_statuses and all(s in ("pass", "no_prediction") for s in evaluated_statuses):
        overall_status = "pass"
    else:
        overall_status = "unverifiable"

    pending_list = pending.to_list(include_record_ids=include_pending_record_ids)

    return {
        "schema_version": "attr-eval-report-v3",
        "lexicon_format": lexicon.lexicon_format,
        "lexicon_version": lexicon.lexicon_version,
        "lexicon_sha256": lexicon.content_sha256,
        "manifest_verified": lexicon.manifest_verified,
        "file_sha256s": dict(lexicon.file_sha256s),
        "normalization_version": lexicon.normalization_version,
        "overall_status": overall_status,
        "gates": gates,
        "metrics": metrics,
        "pending_review": pending_list,
    }


def render_markdown_report(report: dict[str, Any]) -> str:
    """Render Markdown directly from the exact same `report['gates']` decision table as JSON."""
    lines: list[str] = [
        "# Product Hub Attribute Evaluation Report (v3)",
        "",
        f"- Lexicon format: `{report.get('lexicon_format')}`",
        f"- Lexicon version: `{report.get('lexicon_version')}`",
        f"- Lexicon SHA-256: `{report.get('lexicon_sha256')}`",
        f"- Manifest verified: `{report.get('manifest_verified')}`",
        f"- Normalization version: `{report.get('normalization_version')}`",
        f"- Overall status: **{report.get('overall_status')}**",
        "",
        "## Official Gate Table (attr-spec Section 2)",
        "",
        "| Metric | Threshold | Status | Summary |",
        "|---|---|---|---|",
    ]
    for g in report.get("gates") or []:
        lines.append(f"| {g['metric']} | {g['threshold']} | {g['status']} | {g['summary']} |")

    pending = report.get("pending_review") or []
    lines.extend(
        [
            "",
            f"## Pending Review List (OOV / Unmatched: {len(pending)} unique keys)",
            "",
        ]
    )
    if pending:
        lines.append("| Attr | Category | Brand | Normalized Key | Reason | Count |")
        lines.append("|---|---|---|---|---|---|")
        for item in pending[:50]:
            lines.append(
                f"| {item['attr_code']} | {item['category_scope']} | {item['brand_scope'] or '-'} | "
                f"{item['normalized_key']} | {item['reason']} | {item['count']} |"
            )
    else:
        lines.append("None.")

    return "\n".join(lines) + "\n"
