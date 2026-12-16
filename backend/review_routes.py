"""Review endpoints. A browser actor comes exclusively from the router dependency."""

from contextlib import closing
import json
import time
from typing import Literal

from fastapi import HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from backend.review_auth import CSRF, TTL, permissions
from product_intel.schemas import (
    ReviewDecisionBatchRequest,
    ReviewBatchRequest,
    ReviewConceptRequest,
    ReviewReleasePublishRequest,
    ReviewReleasePreviewRequest,
    ReviewReleaseRollbackRequest,
)
from product_intel.store import ProfileMaintenanceError
from product_intel.v4_lexicon import review_brand_labels
from product_intel.v4_profile import review_display_attributes
from product_intel.v4_review_decisions import (
    ReviewError,
    ReviewConflictError,
    ReviewForbiddenError,
    ReviewNotFoundError,
    submit_review_decisions,
    create_profile_concept_and_approve,
    definition,
)
from product_intel.v4_review_release import (
    ReviewEquivalenceError,
    preview_review_release,
    publish_review_release,
    rollback_review_release,
)
from product_intel.v4_review_vote import _format_vote_short, _get_release_target_index


class IntelRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def handle(request):
            try:
                return await original(request)
            except RequestValidationError as e:
                if "/review/" not in request.url.path:
                    raise
                errors = e.errors()
                err = next((error for error in errors if error["type"] == "extra_forbidden"), errors[0])
                code = {
                    "previewFingerprint": "preview_fingerprint_required",
                    "expectedRowVersions": "expected_row_versions_required",
                    "reason": "reason_required",
                    "candidateIds": "batch_size_exceeded",
                }.get(err["loc"][-1], err["type"])
                raise HTTPException(422, dict(code=code, message=err["msg"])) from e
            except ReviewEquivalenceError as e:
                raise HTTPException(409, dict(code="equivalence_verification_failed", report=e.report)) from e
            except ReviewError as e:
                status = (
                    403 if isinstance(e, ReviewForbiddenError) else 409 if isinstance(e, ReviewConflictError) else 422
                )
                raise HTTPException(status, e.detail) from e
            except ProfileMaintenanceError as e:
                raise HTTPException(
                    503, dict(code="profile_maintenance", profileId=e.profile_id, maintenanceJobId=e.maintenance_job_id)
                ) from e
            except (KeyError, ValueError) as e:
                if "/review/" not in request.url.path:
                    raise
                raise HTTPException(
                    404 if isinstance(e, KeyError) else 422,
                    dict(code="not_found" if isinstance(e, KeyError) else "review_rules_blocked", message=str(e)),
                ) from e

        return handle


def _token(request, response):
    response.headers["Cache-Control"] = "no-store"
    auth = request.state.auth
    token = request.state.csrf
    if "review_auth" not in request.scope and auth.check_token(token, request.state.subject, int(time.time())):
        token = auth.issue(request.state.subject, int(time.time()))
        response.set_cookie(CSRF, token, max_age=TTL, samesite="lax", secure=request.url.scheme == "https")
    return token


def job_details(job):
    params = job.get("jobParams") or {}
    fields = (
        "operator",
        "operatorType",
        "operatorSource",
        "operation",
        "reason",
        "affectedItems",
        "actuallyChangedItems",
        "authenticated",
        "previewFingerprint",
        "profileChangeSeq",
        "pendingSpotCheckCount",
        "phase",
        "chunksProcessed",
        "totalChunks",
        "verificationFailed",
        "equivalenceCheck",
        "toReleaseId",
        "fromReleaseId",
    )
    return {**job, **{k: params[k] for k in fields if k in params}}


def register_review_routes(router, service):
    store = service.store

    @router.get("/csrf-token")
    def token(request: Request, response: Response):
        return dict(csrfToken=_token(request, response))

    @router.get("/review/status")
    def status(
        request: Request,
        response: Response,
        profileId: str,
        batchId: str | None = None,
        reviewStatus: str | None = None,
    ):
        actor = request.state.actor
        with closing(store._open_readonly_conn()) as conn:
            conn.execute("BEGIN")
            row = conn.execute(
                """SELECT p.active_release_id,r.release_digest,r.lexicon_version,s.change_seq,p.maintenance_job_id
                FROM pi_profiles p JOIN pi_profile_state_seq s ON s.profile_id=p.id
                LEFT JOIN pi_v4_release r ON p.active_release_id=r.release_id WHERE p.id=?""",
                (profileId,),
            ).fetchone()
            if not row:
                raise ReviewNotFoundError(profileId)
            maintenance = None
            if row[4]:
                j = conn.execute("SELECT * FROM pi_jobs WHERE id=?", (row[4],)).fetchone()
                maintenance = job_details(store._row_to_job(j)) if j else dict(id=row[4], status="failed")
            args = [profileId]
            where = " WHERE profile_id=?"
            if batchId:
                where += " AND batch_id=?"
                args.append(batchId)
            if reviewStatus and reviewStatus != "all":
                where += " AND review_status=?"
                args.append(reviewStatus)
            counts = dict.fromkeys(
                ("agree_approve", "agree_reject", "disagree", "cross_brand_or_multi", "screened_out", "abstain"), 0
            )
            counts.update(
                conn.execute(
                    "SELECT queue_section,count(*) FROM pi_v4_review_candidate" + where + " GROUP BY queue_section",
                    args,
                )
            )
            counts["all"] = sum(counts.values())
            facets = {
                k: [
                    v[0]
                    for v in conn.execute(
                        f"SELECT DISTINCT {col} FROM pi_v4_review_candidate WHERE profile_id=? ORDER BY 1", (profileId,)
                    )
                ]
                for k, col in (("batches", "batch_id"), ("attrs", "attr_code"), ("brands", "brand_scope"))
            }
            approved, pending = conn.execute(
                """SELECT count(*),count(*) FILTER (WHERE spot_check_status='pending_spot_check')
                FROM pi_v4_review_candidate WHERE profile_id=? AND review_status='approved' AND decided_release_id IS NULL""",
                (profileId,),
            ).fetchone()
            staged = conn.execute(
                "SELECT count(*) FROM pi_v4_profile_concepts WHERE profile_id=? AND status='staged'", (profileId,)
            ).fetchone()[0]
        return dict(
            activeRelease=dict(releaseId=row[0], releaseDigest=row[1], lexiconVersion=row[2]) if row[0] else None,
            profileChangeSeq=row[3],
            maintenance=maintenance,
            authMode=actor.source,
            permissions=permissions(actor),
            operator=dict(**actor.audit(), currentOperator=actor.operator, operatorLocked=True),
            csrfToken=_token(request, response),
            pendingPublish=dict(
                approvedCandidateCount=approved, stagedProfileConceptCount=staged, pendingSpotCheckCount=pending
            ),
            sectionCounts=counts,
            facets=facets,
        )

    def describe(pid, rows, full):
        with closing(store._open_readonly_conn()) as conn:
            conn.execute("BEGIN")
            context = service.review_context(conn, pid, cached_only=True)
            if context:
                comp, rel = context
                attrs = {}
                for branch in comp.branches_by_category.values():
                    for code, attr in branch.effective_attrs_by_code.items():
                        attrs.setdefault(code, attr)
                brands = {}
                for brand in {c["brandScope"] for c in rows}:
                    ent = rel.resolve_concept(brand)
                    brands[brand] = ent.canonical_label if ent else brand
            else:
                # Queues outside the lifespan warmup set must not build extraction indexes on GET.
                attrs, path = review_display_attributes(conn, pid)
                rid, release = conn.execute("""SELECT p.active_release_id,r.snapshot_json FROM pi_profiles p
                    LEFT JOIN pi_v4_release r ON r.release_id=p.active_release_id AND r.profile_id=p.id
                    WHERE p.id=?""", (pid,)).fetchone()
                if rid and not release:
                    raise ReviewNotFoundError(rid)
                snapshot = json.loads(release) if release else {}
                labels = review_brand_labels(path, snapshot)
                aliases = snapshot.get("equivalenceTable", {})
                brands = {key: labels.get(aliases.get(key, key), key) for key in {c["brandScope"] for c in rows}}
            for c in rows:
                ac = c["attrCode"]
                attr = attrs.get(ac, {})
                detail = c.get("voteDetail")
                c.update(
                    brandLabel=brands[c["brandScope"]],
                    attrLabel=attr.get("label", ac),
                    vote9bSummary=_format_vote_short(c["vote9b"]),
                    vote4bSummary=_format_vote_short(c["vote4b"]),
                    guardWarning=detail.get("guardConflictType") if isinstance(detail, dict) else None,
                    isTextOnlyAttr=attr.get("imagePolicy", "never") == "never",
                )
                if not full:
                    for key in ("vote9b", "vote4b", "voteDetail"):
                        c.pop(key, None)

    @router.get("/review/candidates")
    def candidates(
        profileId: str,
        batchId: str | None = None,
        attrCode: str | None = None,
        brandScope: str | None = None,
        voteStatus: str | None = None,
        reviewStatus: str | None = "pending",
        candidateKind: str | None = None,
        queueSection: Literal[
            "agree_approve", "agree_reject", "disagree", "cross_brand_or_multi", "screened_out", "abstain", "all"
        ] = "all",
        spotCheckStatus: Literal["not_required", "pending_spot_check", "human_verified", "all"] | None = None,
        decisionOperatorType: Literal["human", "ai", "all"] | None = None,
        sortBy: Literal[
            "distinct_item_count", "attr_code", "brand_scope", "raw_surface", "vote_status", "updated_at"
        ] = "distinct_item_count",
        sortDir: str = "desc",
        minItemCount: int | None = None,
        maxItemCount: int | None = None,
        q: str = "",
        unpublishedOnly: bool = False,
        includeSamples: bool = True,
        allowDuringMaintenance: bool = False,
        limit: int = Query(50, ge=1, le=1000),
        offset: int = Query(0, ge=0),
    ):
        data = store.list_review_candidates(
            profile_id=profileId,
            batch_id=batchId,
            attr_code=attrCode,
            brand_scope=brandScope,
            vote_status=voteStatus,
            review_status=reviewStatus,
            candidate_kind=candidateKind,
            queue_section=queueSection,
            spot_check_status=spotCheckStatus,
            decision_operator_type=decisionOperatorType,
            sort_by=sortBy,
            sort_dir=sortDir,
            min_item_count=minItemCount,
            max_item_count=maxItemCount,
            q=q,
            unpublished_only=unpublishedOnly,
            include_samples=includeSamples,
            allow_during_maintenance=allowDuringMaintenance,
            limit=limit,
            offset=offset,
        )
        if data["candidates"]:
            describe(profileId, data["candidates"], includeSamples)
        else:
            store.get_profile_maintenance_state(profileId)  # Raises KeyError for unknown profiles.
        return data

    @router.get("/review/candidates/{candidate_id}")
    def detail(candidate_id: str, profileId: str | None = None, allowDuringMaintenance: bool = False):
        c = store.get_review_candidate(candidate_id)
        if not c or profileId and c["profileId"] != profileId:
            raise ReviewNotFoundError(candidate_id)
        if not allowDuringMaintenance:
            with closing(store._open_readonly_conn()) as conn:
                store._check_profile_maintenance_conn(conn, c["profileId"])
        describe(c["profileId"], [c], True)
        return c

    @router.get("/review/concepts")
    def concepts(
        profileId: str,
        attrCode: str,
        brandScope: str = "",
        q: str = "",
        suggestedConceptId: str | None = None,
        includeProfileConcepts: bool = True,
        limit: int = Query(50, ge=1, le=200),
    ):
        with closing(store._open_readonly_conn()) as conn:
            conn.execute("BEGIN")
            comp, rel = service.review_context(conn, profileId)
            brand = rel.resolve_representative_concept_id(brandScope) or ""
            norm = rel.lexicon.normalize(q, attr_code=attrCode)
            matches = []

            def add(cid, name, surfaces, source, display=None, **extra):
                ns = [rel.lexicon.normalize(s, attr_code=attrCode) for s in (name, *surfaces)]
                rank = min((0 if n == norm else 1 if n.startswith(norm) else 2 for n in ns if norm in n), default=3)
                if rank < 3:
                    matches.append(
                        (
                            (cid != suggestedConceptId, rank, name, cid),
                            dict(
                                conceptId=cid,
                                canonicalName=name,
                                attrCode=attrCode,
                                brandScope=brand,
                                source=source,
                                aliases=list(display or surfaces)[:8],
                                **extra,
                            ),
                        )
                    )

            for ent in _get_release_target_index(rel).get((attrCode, brand), ()):
                if ent.rep_cid not in rel.profile_concepts_by_id:
                    add(
                        ent.rep_cid,
                        ent.canonical_name,
                        [v.norm for v in ent.norm_surfaces],
                        "public_lexicon",
                        display=ent.display_surfaces,
                    )
            if includeProfileConcepts:
                for row in conn.execute(
                    """SELECT * FROM pi_v4_profile_concepts WHERE profile_id=? AND attr_code=?
                    AND brand_scope=? AND status!='withdrawn'""",
                    (profileId, attrCode, brand),
                ):
                    pc = definition(row)
                    add(
                        pc["conceptId"],
                        pc["canonicalName"],
                        [pc["canonicalName"]],
                        "profile_" + row["status"],
                        applicableCategories=pc["applicableCategories"],
                        allowedFields=pc["allowedFields"],
                    )
            return dict(concepts=[m[1] for m in sorted(matches)[:limit]], total=len(matches))

    def batch(request, req):
        actor = request.state.actor
        return dict(
            profile_id=req.profileId,
            operator=actor.operator,
            _session=actor,
            _service=service,
            candidate_ids=req.candidateIds,
            expected_row_versions=req.expectedRowVersions,
            base_release_id=req.baseReleaseId,
            reason=req.reason,
            idempotency_key=req.idempotencyKey,
        )

    @router.post("/review/decisions")
    def decide(request: Request, req: ReviewDecisionBatchRequest):
        return submit_review_decisions(
            store,
            **batch(request, req),
            action=req.action,
            target_concept_id=req.targetConceptId,
            rule_kind=req.ruleKind,
            applicable_categories=req.applicableCategories,
            allowed_fields=req.allowedFields,
        )

    @router.post("/review/spot-check")
    def spot_check(request: Request, req: ReviewBatchRequest):
        return submit_review_decisions(store, **batch(request, req), action="spot_check")

    @router.post("/review/concepts")
    def create(request: Request, req: ReviewConceptRequest):
        return create_profile_concept_and_approve(
            store,
            **batch(request, req),
            attr_code=req.attrCode,
            canonical_name=req.canonicalName,
            brand_scope=req.brandScope,
            applicable_categories=req.applicableCategories,
            allowed_fields=req.allowedFields,
        )

    @router.post("/review/releases/preview")
    def preview(req: ReviewReleasePreviewRequest):
        return preview_review_release(
            store,
            profile_id=req.profileId,
            mode=req.mode,
            base_release_id=req.baseReleaseId,
            target_release_id=req.targetReleaseId,
            candidate_ids=req.candidateIds,
            exact_preview_max_items=req.exactPreviewMaxItems,
        )

    def release_args(request, response, req):
        if req.asyncExecution:
            response.status_code = 202
        return dict(
            profile_id=req.profileId,
            base_release_id=req.baseReleaseId,
            operator=request.state.actor.operator,
            _session=request.state.actor,
            reason=req.reason,
            idempotency_key=req.idempotencyKey,
            preview_fingerprint=req.previewFingerprint,
            async_execution=req.asyncExecution,
            max_chunk_size=req.maxChunkSize,
        )

    @router.post("/review/releases")
    def publish(request: Request, response: Response, req: ReviewReleasePublishRequest):
        return publish_review_release(
            store, **release_args(request, response, req), release_id=req.releaseId, candidate_ids=req.candidateIds
        )

    @router.post("/review/releases/{release_id}/rollback")
    def rollback(request: Request, response: Response, release_id: str, req: ReviewReleaseRollbackRequest):
        return rollback_review_release(store, **release_args(request, response, req), target_release_id=release_id)

    def history(rows):
        with closing(store._open_readonly_conn()) as conn:
            for row in rows:
                j = conn.execute(
                    """SELECT * FROM pi_jobs WHERE profile_id=? AND dataset_name IN
                    ('v4_release_publish','v4_release_rollback') AND rule_id=? ORDER BY created_at DESC LIMIT 1""",
                    (row["profileId"], row["releaseId"]),
                ).fetchone()
                if j:
                    job = job_details(store._row_to_job(j))
                    row.update(
                        {k: v for k, v in job.items() if k not in ("jobParams", "id", "profileId", "createdAt")},
                        jobId=j["id"],
                    )
        return rows

    @router.get("/review/releases")
    def releases(profileId: str):
        store.get_profile_maintenance_state(profileId)
        return dict(releases=history(store.list_v4_releases(profileId)))

    @router.get("/review/releases/{release_id}")
    def get_release(release_id: str, profileId: str | None = None):
        r = store.get_v4_release(release_id)
        if not r or profileId and profileId != r["profileId"]:
            raise ReviewNotFoundError(release_id)
        return history([r])[0]
