"""Transactional queue changes and profile concept registration."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, replace
import hashlib
import json
import re
import uuid

from geefox_actuator.models.events import utc_now_iso
from .store import ProfileMaintenanceError
from .v4_grouping import _attr_granularity, _passes_protected_feature_guard, extract_protected_tokens
from .v4_m2_release import (
    V4M2ReleaseError,
    build_base_m2_release_from_lexicon,
    compile_m2_release,
    profile_concept_entry,
    series_blocked,
)
from .v4_profile import load_v4_profile_from_store
from .v4_review_vote import derive_candidate_context_scope, queue_section


class ReviewNotFoundError(KeyError):
    pass


class ReviewError(ValueError):
    def __init__(self, code, message=None, **meta):
        super().__init__(message or code)
        self.detail = dict(code=code, message=message or code, **meta)


class ReviewValidationError(ReviewError):
    pass


class ReviewConflictError(ReviewError):
    pass


class ReviewForbiddenError(ReviewError):
    pass


@dataclass(frozen=True, slots=True)
class ReviewActor:
    operator: str
    source: str = "cli"
    authenticated: bool = False

    @property
    def human(self):
        return isinstance(self, HumanBrowserSession)

    def audit(self):
        return dict(
            operator=self.operator,
            operatorType="human" if self.human else "ai",
            operatorSource=self.source,
            authenticated=self.authenticated,
        )


class HumanBrowserSession(ReviewActor):
    __slots__ = ()


def script_actor(operator):
    if not operator.strip():
        raise ReviewValidationError("operator_required")
    return ReviewActor("cli:" + operator.strip())


def digest(obj):
    return hashlib.sha256(
        json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def release_from_conn(conn, profile, rid):
    if not rid:
        return build_base_m2_release_from_lexicon(profile.lexicon, profile=profile)
    row = conn.execute(
        "SELECT snapshot_json FROM pi_v4_release WHERE release_id=? AND profile_id=?", (rid, profile.profile_id)
    ).fetchone()
    if not row:
        raise ReviewNotFoundError(rid)
    snap = json.loads(row[0])
    return compile_m2_release(snap, profile=profile)


def definition(row):
    return dict(
        conceptId=row["concept_id"],
        attrCode=row["attr_code"],
        canonicalName=row["canonical_name"],
        normalizedCanonicalName=row["normalized_canonical_name"],
        brandScope=row["brand_scope"],
        applicableCategories=json.loads(row["applicable_categories_json"]),
        allowedFields=json.loads(row["allowed_fields_json"]),
        granularity=row["granularity"],
        sourceCandidateIds=json.loads(row["source_candidate_ids_json"]),
        createdOperator=row["created_operator"],
        createdOperatorType=row["created_operator_type"],
        createdOperatorSource=row["created_operator_source"],
        createdAuthenticated=bool(row["created_authenticated"]),
        createdAt=row["created_at"],
        createdReason=row["created_reason"],
        revision=row["revision"],
        createdIdempotencyKey=row["created_idempotency_key"],
        createdBaseReleaseId=row["created_base_release_id"],
        provenance="review_ui:" + row["created_idempotency_key"],
    )


def store_definition(conn, pid, pc, release_id=None):
    cols = dict(
        concept_id=pc["conceptId"],
        profile_id=pid,
        attr_code=pc["attrCode"],
        canonical_name=pc["canonicalName"],
        normalized_canonical_name=pc["normalizedCanonicalName"],
        brand_scope=pc.get("brandScope", ""),
        applicable_categories_json=json.dumps(pc["applicableCategories"]),
        allowed_fields_json=json.dumps(pc["allowedFields"]),
        granularity=pc["granularity"],
        status="active" if release_id else "staged",
        revision=pc.get("revision", 1),
        source_candidate_ids_json=json.dumps(pc.get("sourceCandidateIds", [])),
        created_operator=pc["createdOperator"],
        created_operator_type=pc["createdOperatorType"],
        created_operator_source=pc.get("createdOperatorSource", "local_unauthenticated"),
        created_authenticated=int(pc.get("createdAuthenticated", False)),
        created_reason=pc["createdReason"],
        created_idempotency_key=pc.get("createdIdempotencyKey", pc.get("provenance", "")),
        created_base_release_id=pc.get("createdBaseReleaseId"),
        introduced_release_id=release_id,
        created_at=pc["createdAt"],
        updated_at=utc_now_iso(),
    )
    updates = [
        f"{k}=excluded.{k}" for k in cols if k not in ("concept_id", "profile_id", "introduced_release_id", "revision")
    ]
    updates.extend(
        [
            "introduced_release_id=COALESCE(introduced_release_id,excluded.introduced_release_id)",
            "revision=MAX(revision,excluded.revision)",
        ]
    )
    cur = conn.execute(
        f"""INSERT INTO pi_v4_profile_concepts ({",".join(cols)})
        VALUES ({",".join(":" + k for k in cols)}) ON CONFLICT(concept_id) DO UPDATE SET {",".join(updates)}
        WHERE profile_id=excluded.profile_id""",
        cols,
    )
    if not cur.rowcount:
        raise ReviewConflictError("duplicate_concept_exists")


def sync_definitions(conn, pid, release=None):
    if release:
        conn.execute("UPDATE pi_v4_profile_concepts SET status='staged' WHERE profile_id=? AND status='active'", (pid,))
        for pc in release.raw_snapshot.get("profileConcepts", []):
            store_definition(conn, pid, pc, release.release_id)
    conn.execute(
        """UPDATE pi_v4_profile_concepts AS p SET status='withdrawn', updated_at=?
        WHERE profile_id=? AND status='staged' AND NOT EXISTS (
        SELECT 1 FROM pi_v4_review_candidate c WHERE c.profile_id=p.profile_id AND c.review_status='approved'
        AND c.decided_release_id IS NULL AND c.target_concept_id=p.concept_id)""",
        (utc_now_iso(), pid),
    )


def _create(conn, comp, rel, cands, actor, reason, key, base, now, attr, brand, name, cats, fields):
    if not reason.strip():
        raise ReviewValidationError("reason_required")
    pid, lex = comp.profile_id, rel.lexicon
    brand = rel.resolve_representative_concept_id(brand) or ""
    if any(
        c["attrCode"] != attr or (rel.resolve_representative_concept_id(c["brandScope"]) or "") != brand for c in cands
    ):
        raise ReviewConflictError("candidate_scope_mismatch")
    attrs = [
        comp.branches_by_category[c].effective_attrs_by_code.get(attr) for c in cats if c in comp.branches_by_category
    ]
    if (
        len(attrs) != len(cats)
        or not attrs
        or not all(attrs)
        or attr in ("category", "color", "brand")
        or attr in lex.open_value_rules
    ):
        raise ReviewValidationError("disallowed_new_concept_attr")
    hints = {f for a in attrs for f in a.get("sourceFieldHints") or []}
    observed = {f for c in cands for f in derive_candidate_context_scope(c)["allowed_fields"]}
    legal = hints | {f for b in comp.bindings_by_dataset.values() for f in b.get("textFields", [])}
    if not fields:
        fields = sorted({f for f in observed if f.split(".")[0] in legal or f in legal} or hints)
    if not fields or any(f not in legal and f.split(".")[0] not in legal for f in fields):
        raise ReviewValidationError("review_rules_blocked", "来源字段超出方案范围")
    name = name.strip()
    norm = lex.normalize(name, attr_code=attr)
    slug = re.sub(r"[^a-zA-Z0-9_]+", "_", brand or "global")
    suffix = hashlib.sha256(f"{pid}|{attr}|{brand}|{norm}".encode()).hexdigest()[:12]
    cid = f"pconcept_{attr}_{slug}_{suffix}"
    old = conn.execute(
        """SELECT * FROM pi_v4_profile_concepts WHERE profile_id=? AND attr_code=?
                       AND brand_scope=? AND normalized_canonical_name=?""",
        (pid, attr, brand, norm),
    ).fetchone()
    if old and (old["status"] != "withdrawn" or old["concept_id"] != cid):
        raise ReviewConflictError("duplicate_concept_exists", conceptId=old["concept_id"])
    pc = dict(
        conceptId=cid,
        attrCode=attr,
        canonicalName=name,
        normalizedCanonicalName=norm,
        brandScope=brand,
        applicableCategories=cats,
        allowedFields=fields,
        granularity=_attr_granularity(attrs[0]),
        sourceCandidateIds=sorted(c["id"] for c in cands),
        revision=old["revision"] + 1 if old else 1,
        createdOperator=actor.operator,
        createdOperatorType=actor.audit()["operatorType"],
        createdOperatorSource=actor.source,
        createdAuthenticated=actor.authenticated,
        createdReason=reason,
        createdAt=now,
        createdBaseReleaseId=base,
        createdIdempotencyKey=key,
    )
    try:
        profile_concept_entry(pc, lex, comp, rel.equivalence_map)
    except V4M2ReleaseError as e:
        code = str(e).split(":")[0]
        if code in ("duplicate_concept_exists", "retired_concept_resurrection_blocked"):
            raise ReviewConflictError(code, str(e)) from e
        raise ReviewValidationError(
            "review_rules_blocked",
            str(e),
            blockedItems=[_blocked(c, code, str(e), cid) for c in cands],
            blockedCount=len(cands),
        ) from e
    store_definition(conn, pid, pc)
    return dict(**pc, beforeConceptDefinition=definition(old) if old else None, reusedWithdrawnConcept=bool(old))


def _blocked(c, code, reason, target=None, **meta):
    return dict(
        candidateId=c["id"],
        attrCode=c["attrCode"],
        rawSurface=c["rawSurface"],
        brandScope=c["brandScope"],
        targetConceptId=target,
        code=code,
        reason=reason,
        ruleRef="R_PROTECTED_TOKEN" if code == "protected_feature_blocked" else code,
        meta=meta,
    )


def _restricted(c):
    detail = c["voteDetail"]
    if not isinstance(detail, dict) or not detail or not isinstance(detail.get("reasons", []), list):
        return True
    if c["voteStatus"] == "agree" and detail.get("agreedAction") not in ("approve_alias", "reject"):
        return True
    if any(not isinstance(reason, str) for reason in detail.get("reasons", [])):
        return True
    if detail.get("guardConflictType") or c["voteStatus"] not in ("agree", "screened_out", "abstain"):
        return True
    return c["queueSection"] != queue_section(c) or c["queueSection"] not in {
        "agree_approve",
        "agree_reject",
        "screened_out",
        "abstain",
    }


def _decision(c):
    return {
        k: v
        for k, v in c.items()
        if k.startswith(("decision", "decided", "spot"))
        or k
        in (
            "reviewStatus",
            "targetConceptId",
            "targetCanonicalName",
            "ruleKind",
            "allowedFields",
            "applicableCategories",
        )
    }


def submit_review_decisions(
    store,
    *,
    profile_id,
    candidate_ids,
    action,
    operator,
    idempotency_key,
    reason="",
    target_concept_id=None,
    rule_kind=None,
    applicable_categories=None,
    allowed_fields=None,
    base_release_id=None,
    compiled=None,
    m2_release=None,
    expected_row_versions=None,
    _session=None,
    _concept=None,
    _service=None,
):
    actor = _session if isinstance(_session, ReviewActor) else script_actor(operator)
    spot = action == "spot_check"
    if spot and not actor.human:
        raise ReviewForbiddenError("ai_spot_check_forbidden")
    if action not in ("approve", "reject", "assign", "spot_check") or rule_kind not in (
        None,
        "official",
        "synonym",
        "nickname",
    ):
        raise ReviewValidationError("invalid_action")
    if (action == "assign" and not target_concept_id and not _concept) or (action == "reject" and target_concept_id):
        raise ReviewValidationError("invalid_target")
    if not 1 <= len(candidate_ids) <= 500:
        raise ReviewValidationError("batch_size_exceeded")
    ids = sorted(set(candidate_ids))
    if not idempotency_key.strip() or not all(i.strip() for i in ids):
        raise ReviewValidationError("invalid_request")
    if (_session or expected_row_versions is not None) and set(expected_row_versions or {}) != set(ids):
        raise ReviewValidationError("expected_row_versions_required")
    pid, key, now = profile_id, idempotency_key, utc_now_iso()
    ds = "v4_profile_concept_create" if _concept else "v4_review_spot_check" if spot else "v4_review_decision"
    cats, fields = sorted(set(applicable_categories or [])), sorted(set(allowed_fields or []))
    fp = digest(
        [
            pid,
            ids,
            action,
            actor.audit(),
            target_concept_id,
            rule_kind,
            cats,
            fields,
            base_release_id,
            reason,
            expected_row_versions,
            _concept,
        ]
    )
    with store._lock, closing(store._connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        profile = conn.execute("SELECT * FROM pi_profiles WHERE id=?", (pid,)).fetchone()
        if not profile:
            raise ReviewNotFoundError(pid)
        if profile["maintenance_job_id"]:
            raise ProfileMaintenanceError(pid, profile["maintenance_job_id"])
        prev = conn.execute(
            "SELECT job_params_json FROM pi_jobs WHERE profile_id=? AND dataset_name=? AND rule_id=?", (pid, ds, key)
        ).fetchone()
        if prev:
            saved = json.loads(prev[0])
            if saved.get("requestFingerprint") != fp:
                raise ReviewConflictError("idempotency_conflict")
            return {**saved["decisionResult"], "idempotentReplay": True}
        active = profile["active_release_id"]
        if (base_release_id is not None or _concept) and base_release_id != active:
            raise ReviewConflictError("stale_base_release")
        sql = (
            "SELECT * FROM pi_v4_review_candidate WHERE profile_id=? AND id IN ("
            + ",".join("?" * len(ids))
            + ") ORDER BY id"
        )
        rows = conn.execute(sql, [pid, *ids]).fetchall()
        cands = [store._row_to_review_candidate(r) for r in rows]
        if len(cands) != len(ids):
            raise ReviewNotFoundError("candidate")
        if not actor.human and action != "reject":
            blocked = []
            for row, c in zip(rows, cands):
                try:
                    json.loads(row["vote_detail_json"] or "{}")
                    if not _restricted(c):
                        continue
                except (ValueError, TypeError):
                    pass
                blocked.append(_blocked(c, "ai_approval_restricted_section", "该候选需要人工审批"))
            if blocked:
                raise ReviewForbiddenError(
                    "ai_approval_restricted_section", blockedItems=blocked, blockedCount=len(blocked)
                )
        for c in cands:
            if expected_row_versions is not None and expected_row_versions.get(c["id"]) != c["rowVersion"]:
                raise ReviewConflictError("candidate_version_conflict", candidateId=c["id"], rowVersion=c["rowVersion"])
            if c["decidedReleaseId"]:
                raise ReviewConflictError("already_published_immutable")
        extra, blocked, targets = {}, [], {}
        if not spot and action != "reject":
            if _service:
                comp, rel = _service.review_context(conn, pid)
            else:
                comp = compiled or load_v4_profile_from_store(store, pid, conn=conn)
                rel = m2_release or release_from_conn(conn, comp, active)
            if _concept:
                extra = _create(conn, comp, rel, cands, actor, reason, key, active, now, *_concept, cats, fields)
                target_concept_id = extra["conceptId"]
            pcs = {
                r["concept_id"]: definition(r)
                for r in conn.execute(
                    "SELECT * FROM pi_v4_profile_concepts WHERE profile_id=? AND status IN ('staged','active')", (pid,)
                )
            }
            entries = dict(rel.profile_concepts_by_id)
            for cid in pcs.keys() - entries.keys():
                entries[cid] = profile_concept_entry(pcs[cid], rel.lexicon, comp, rel.equivalence_map)
            rel = replace(rel, profile_concepts_by_id=entries)
            selected = set(ids)
            for r in conn.execute(
                """SELECT id,attr_code,brand_scope,normalized_surface,target_concept_id
                    FROM pi_v4_review_candidate WHERE profile_id=? AND review_status='approved' AND decided_release_id IS NULL""",
                (pid,),
            ):
                if r[0] not in selected:
                    targets[r[1], rel.resolve_representative_concept_id(r[2]) or "", r[3]] = r[4]

        for c in cands:
            cid = c["id"]
            if spot:
                if c["spotCheckStatus"] != "pending_spot_check" or c["reviewStatus"] != "approved":
                    raise ReviewConflictError("candidate_version_conflict")
                cur = conn.execute(
                    """UPDATE pi_v4_review_candidate SET spot_check_status='human_verified',
                    spot_checked_by=?,spot_checked_at=?,updated_at=?,row_version=row_version+1
                    WHERE id=? AND row_version=? AND decided_release_id IS NULL""",
                    (actor.operator, now, now, cid, c["rowVersion"]),
                )
            else:
                tid = label = rk = None
                categories, sources = [], []
                status, check = "rejected", "not_required"
                if action != "reject":
                    ac, raw = c["attrCode"], c["rawSurface"]
                    brand = rel.resolve_representative_concept_id(c["brandScope"]) or ""
                    tid = rel.resolve_representative_concept_id(
                        target_concept_id or c["targetConceptId"] or c["suggestedTargetConceptId"]
                    )
                    ent = rel.resolve_concept(tid)
                    attr = next(
                        (
                            b.effective_attrs_by_code[ac]
                            for b in comp.branches_by_category.values()
                            if ac in b.effective_attrs_by_code
                        ),
                        {},
                    )
                    if not ent or ac not in ent.attributes:
                        blocked.append(_blocked(c, "invalid_target", "目标不存在或属性不符", tid))
                        continue
                    brands = {rel.resolve_representative_concept_id(b) for b in ent.brand_scopes}
                    if (
                        (brands and brand not in brands)
                        or (
                            not brand
                            and (
                                ent.requires_brand_scope
                                or "brand" in attr.get("scopeAttrCodes", [])
                                or rel.is_surface_brand_only(ac, c["normalizedSurface"])
                            )
                        )
                        or (tid in pcs and pcs[tid]["brandScope"] != brand)
                        or brand
                        and (brand not in rel.lexicon.concepts or "brand" not in rel.lexicon.concepts[brand].attributes)
                    ):
                        blocked.append(_blocked(c, "brand_scope_mismatch", "品牌范围不符", tid))
                        continue
                    if ac == "series" and series_blocked(rel.lexicon, raw, brand):
                        blocked.append(_blocked(c, "r65_non_series_blocked", "该写法不能作为系列", tid))
                        continue
                    patterns = rel.protected_feature_res.get(ac, ())
                    if not _passes_protected_feature_guard(
                        attr_code=ac,
                        granularity=_attr_granularity(attr),
                        raw_surface=raw,
                        target_concept_id=tid,
                        m2_release=rel,
                        extra_res=patterns,
                    ):
                        missing = set(extract_protected_tokens(raw, extra_res=patterns))
                        for name in (ent.canonical_label, *ent.surfaces):
                            missing.difference_update(extract_protected_tokens(name, extra_res=patterns))
                        blocked.append(
                            _blocked(
                                c,
                                "protected_feature_blocked",
                                "不能合并不同规格或上下位概念",
                                tid,
                                missingTokens=sorted(missing),
                            )
                        )
                        continue
                    k = (ac, brand, c["normalizedSurface"])
                    if targets.setdefault(k, tid) != tid:
                        raise ReviewConflictError("same_key_multi_target_conflict", candidateId=cid)
                    categories, sources = cats or c["applicableCategories"], fields or c["allowedFields"]
                    if tid in pcs:
                        pc = pcs[tid]
                        categories, sources = cats or pc["applicableCategories"], fields or pc["allowedFields"]
                        if not set(categories) <= set(pc["applicableCategories"]) or not set(sources) <= set(
                            pc["allowedFields"]
                        ):
                            raise ReviewValidationError("review_rules_blocked")
                    label, rk, status = ent.canonical_label, rule_kind or c["suggestedRuleKind"], "approved"
                    if not actor.human:
                        check = "pending_spot_check"
                cur = conn.execute(
                    """UPDATE pi_v4_review_candidate SET review_status=?,target_concept_id=?,
                    target_canonical_name=?,rule_kind=?,applicable_categories_json=?,allowed_fields_json=?,
                    decision_operator=?,decision_reason=?,decision_idempotency_key=?,decision_base_release_id=?,
                    decided_at=?,updated_at=?,decision_operator_type=?,spot_check_status=?,spot_checked_by=NULL,
                    spot_checked_at=NULL,row_version=row_version+1 WHERE id=? AND row_version=? AND decided_release_id IS NULL""",
                    (
                        status,
                        tid,
                        label,
                        rk,
                        json.dumps(categories),
                        json.dumps(sources),
                        actor.operator,
                        reason,
                        key,
                        active,
                        now,
                        now,
                        actor.audit()["operatorType"],
                        check,
                        cid,
                        c["rowVersion"],
                    ),
                )
            if cur.rowcount != 1:
                raise ReviewConflictError("candidate_version_conflict")
        if blocked:
            raise ReviewValidationError(
                "review_rules_blocked",
                f"有 {len(blocked)} 条候选被规则拦截，整批未提交。",
                blockedCount=len(blocked),
                blockedItems=blocked,
            )
        sync_definitions(conn, pid)
        after = [store._row_to_review_candidate(r) for r in conn.execute(sql, [pid, *ids])]
        transitions = [
            dict(
                candidateId=b["id"],
                beforeRowVersion=b["rowVersion"],
                afterRowVersion=a["rowVersion"],
                beforeDecision=_decision(b),
                afterDecision=_decision(a),
                beforeSpotCheckStatus=b["spotCheckStatus"],
                afterSpotCheckStatus=a["spotCheckStatus"],
            )
            for b, a in zip(cands, after)
        ]
        job = "pijob_" + uuid.uuid4().hex[:10]
        distinct = {c["targetConceptId"] for c in after}
        result = dict(
            jobId=job,
            profileId=pid,
            action=action,
            **actor.audit(),
            reason=reason,
            idempotencyKey=key,
            baseReleaseId=active,
            processedCount=len(ids),
            updatedCount=len(ids),
            unchangedCount=0,
            idempotentReplay=False,
            candidateIds=ids,
            decidedAt=now,
            **extra,
            targetConceptId=next(iter(distinct)) if len(distinct) == 1 else None,
        )
        params = dict(
            **result, operation=ds, requestFingerprint=fp, candidateTransitions=transitions, decisionResult=result
        )
        if spot:
            params["checkedAt"] = now
        conn.execute(
            """INSERT INTO pi_jobs(id,profile_id,dataset_name,rule_id,trigger_source,status,total,processed,
            succeeded,failed,job_params_json,started_at,finished_at,created_at)
            VALUES(?,?,?,?,'review_api','completed',?,?,?,0,?,?,?,?)""",
            (job, pid, ds, key, len(ids), len(ids), len(ids), json.dumps(params, ensure_ascii=False), now, now, now),
        )
        return result


def create_profile_concept_and_approve(store, *, attr_code, brand_scope, canonical_name, **kwargs):
    return submit_review_decisions(store, action="assign", _concept=(attr_code, brand_scope, canonical_name), **kwargs)
