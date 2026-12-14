"""FastAPI routes for the Configurable Product Attribute Center (`/desktop/product-intel/*`)."""

from __future__ import annotations

import asyncio
import re
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Response

from product_intel.schemas import (
    AliasCreateRequest,
    AttributeUpdateRequest,
    AttributeUpsertRequest,
    BatchRunDatasetRequest,
    DatasetBindingUpdateRequest,
    DatasetBindingUpsertRequest,
    DiscoveryAdoptRequest,
    GroupBatchDeleteRequest,
    GroupCreateRequest,
    GroupMergeRequest,
    GroupUpdateRequest,
    ModelSettingsTestRequest,
    ModelSettingsUpdateRequest,
    ProfileCreateRequest,
    ProfileUpdateRequest,
    ResumeJobRequest,
    ReviewDecisionBatchRequest,
    ReviewReleasePublishRequest,
    ReviewReleaseRollbackRequest,
    RunBatchRequest,
    RunSingleRequest,
    TreeNodeCreateRequest,
    TreeNodeUpdateRequest,
)
from product_intel.service import ProductIntelService
from product_intel.store import ProfileMaintenanceError
from product_intel.v4_review_release import (
    ReviewConflictError,
    ReviewNotFoundError,
    ReviewValidationError,
    publish_review_release,
    rollback_review_release,
    submit_review_decisions,
)

_IMAGE_FIELD_NAME_RE = re.compile(
    r"(?:^|_|-)(?:image|images|img|imgs|pic|pics|photo|photos|thumb|thumbnail|cover|gallery|banner|avatar|poster)(?:$|_|s\b|\d|url|urls)",
    re.IGNORECASE,
)
_IMAGE_URL_VALUE_RE = re.compile(
    r"^https?://.+\.(?:jpe?g|png|webp|gif|bmp|avif)(?:[?#].*)?$",
    re.IGNORECASE,
)


def _looks_like_image_value(value: Any) -> bool:
    if isinstance(value, str):
        return bool(_IMAGE_URL_VALUE_RE.match(value.strip()))
    if isinstance(value, list):
        return any(isinstance(v, str) and bool(_IMAGE_URL_VALUE_RE.match(v.strip())) for v in value[:5])
    return False


def create_product_intel_router(
    pi_service: ProductIntelService,
    desktop_store: Any = None,
) -> APIRouter:
    router = APIRouter(prefix="/desktop/product-intel", tags=["product-intel"])
    store = pi_service.store

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------

    @router.get("/settings")
    async def get_settings() -> dict[str, Any]:
        return store.get_settings(include_secrets=False)

    @router.put("/settings")
    async def update_settings(req: ModelSettingsUpdateRequest) -> dict[str, Any]:
        patch = req.model_dump(exclude_none=True)
        return store.update_settings(patch)

    @router.post("/settings/test")
    async def test_settings(req: ModelSettingsTestRequest) -> dict[str, Any]:
        override = req.override.model_dump(exclude_none=True) if req.override else None
        return await pi_service.test_model_settings(target=req.target, override=override)

    # ------------------------------------------------------------------
    # Profiles & Attributes
    # ------------------------------------------------------------------

    @router.get("/profiles")
    async def list_profiles(includeAttributes: bool = True) -> dict[str, Any]:
        return {"profiles": store.list_profiles(include_attributes=includeAttributes)}

    @router.post("/profiles", status_code=201)
    async def create_profile(req: ProfileCreateRequest) -> dict[str, Any]:
        try:
            return store.create_profile(
                name=req.name,
                description=req.description,
                parent_profile_id=req.parentProfileId,
                discover_undiscovered=req.discoverUndiscovered,
                ignored_discovery_keys=req.ignoredDiscoveryKeys,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/profiles/example-template", status_code=201)
    async def load_example_template(name: str = Query(default="通用商品示例方案")) -> dict[str, Any]:
        return pi_service.create_example_template_profile(name=name)

    @router.get("/profiles/{profile_id}")
    async def get_profile(profile_id: str) -> dict[str, Any]:
        try:
            return store.get_profile(profile_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="找不到指定的属性方案。") from exc

    @router.put("/profiles/{profile_id}")
    async def update_profile(profile_id: str, req: ProfileUpdateRequest) -> dict[str, Any]:
        try:
            return store.update_profile(
                profile_id,
                name=req.name,
                description=req.description,
                parent_profile_id=req.parentProfileId,
                clear_parent_profile=req.clearParentProfile,
                discover_undiscovered=req.discoverUndiscovered,
                ignored_discovery_keys=req.ignoredDiscoveryKeys,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.delete("/profiles/{profile_id}")
    async def delete_profile(profile_id: str) -> dict[str, Any]:
        if not store.delete_profile(profile_id):
            raise HTTPException(status_code=404, detail="找不到要删除的属性方案。")
        return {"deleted": profile_id}

    @router.get("/profiles/{profile_id}/tree")
    async def get_profile_tree(profile_id: str) -> dict[str, Any]:
        try:
            return store.get_profile_tree(profile_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="找不到指定的属性方案。") from exc

    @router.post("/profiles/{profile_id}/nodes", status_code=201)
    async def create_tree_node(profile_id: str, req: TreeNodeCreateRequest) -> dict[str, Any]:
        try:
            node = store.create_tree_node(
                profile_id,
                parent_node_id=req.parentNodeId,
                name=req.name,
                route_attr_code=req.routeAttrCode,
                route_group_id=req.routeGroupId,
                new_group_canonical_name=req.newGroupCanonicalName,
                route_scope_key=req.routeScopeKey,
                disabled_attr_codes=req.disabledAttrCodes,
                sort_order=req.sortOrder,
                enabled=req.enabled,
            )
            return {"node": node, "tree": store.get_profile_tree(profile_id)}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.put("/profiles/{profile_id}/nodes/{node_id}")
    async def update_tree_node(profile_id: str, node_id: str, req: TreeNodeUpdateRequest) -> dict[str, Any]:
        try:
            node = store.update_tree_node(
                profile_id,
                node_id,
                name=req.name,
                route_attr_code=req.routeAttrCode,
                route_group_id=req.routeGroupId,
                disabled_attr_codes=req.disabledAttrCodes,
                sort_order=req.sortOrder,
                enabled=req.enabled,
            )
            return {"node": node, "tree": store.get_profile_tree(profile_id)}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.delete("/profiles/{profile_id}/nodes/{node_id}")
    async def delete_tree_node(profile_id: str, node_id: str) -> dict[str, Any]:
        try:
            deleted = store.delete_tree_node(profile_id, node_id)
            return {**deleted, "tree": store.get_profile_tree(profile_id)}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/profiles/{profile_id}/attributes")
    async def upsert_attribute(profile_id: str, req: AttributeUpsertRequest) -> dict[str, Any]:
        try:
            attr = store.upsert_attribute(profile_id, req.model_dump(exclude_unset=True))
            return {
                "attribute": attr,
                "profile": store.get_profile(profile_id),
                "tree": store.get_profile_tree(profile_id),
            }
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.put("/profiles/{profile_id}/attributes/{attr_id}")
    async def update_attribute(profile_id: str, attr_id: str, req: AttributeUpdateRequest) -> dict[str, Any]:
        try:
            attr = store.update_attribute(profile_id, attr_id, req.model_dump(exclude_none=True))
            return {
                "attribute": attr,
                "profile": store.get_profile(profile_id),
                "tree": store.get_profile_tree(profile_id),
            }
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.delete("/profiles/{profile_id}/attributes/{attr_id}")
    async def delete_attribute(profile_id: str, attr_id: str, nodeId: str | None = None) -> dict[str, Any]:
        if not store.delete_attribute(profile_id, attr_id, node_id=nodeId):
            raise HTTPException(status_code=404, detail="找不到要删除的属性定义。")
        return {
            "deleted": attr_id,
            "profile": store.get_profile(profile_id),
            "tree": store.get_profile_tree(profile_id),
        }

    # ------------------------------------------------------------------
    # Groups & Aliases
    # ------------------------------------------------------------------

    @router.get("/groups")
    async def list_groups(
        profileId: str | None = None,
        attrCode: str | None = None,
        scopeKey: str | None = None,
        status: str | None = None,
        excludeMerged: bool = False,
        q: str = "",
        limit: int | None = Query(default=None, ge=1, le=5000),
        offset: int = Query(default=0, ge=0),
    ) -> Response:
        try:
            payload_bytes = await asyncio.to_thread(
                store.list_groups_page_json,
                profile_id=profileId,
                attr_code=attrCode,
                scope_key=scopeKey,
                status=status,
                exclude_merged=excludeMerged,
                query=q,
                include_aliases=True,
                limit=limit,
                offset=offset,
            )
            return Response(content=payload_bytes, media_type="application/json")
        except ProfileMaintenanceError as exc:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "profile_maintenance",
                    "profileId": exc.profile_id,
                    "maintenanceJobId": exc.maintenance_job_id,
                    "message": str(exc),
                },
            ) from exc

    @router.post("/groups", status_code=201)
    async def create_group(req: GroupCreateRequest) -> dict[str, Any]:
        try:
            return store.create_group(
                profile_id=req.profileId,
                attr_code=req.attrCode,
                scope_key=req.scopeKey,
                group_code=req.groupCode,
                canonical_name=req.canonicalName,
                status=req.status,
                aliases=req.aliases,
                alias_source="manual",
            )
        except ProfileMaintenanceError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/groups/merge")
    async def merge_groups(req: GroupMergeRequest) -> dict[str, Any]:
        sources = list(req.sourceGroupIds)
        if req.sourceGroupId and req.sourceGroupId not in sources:
            sources.insert(0, req.sourceGroupId)
        try:
            return store.merge_groups(sources, req.targetGroupId)
        except ProfileMaintenanceError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/groups/batch-delete")
    async def batch_delete_groups(req: GroupBatchDeleteRequest) -> dict[str, Any]:
        try:
            deleted_ids = store.delete_groups(req.groupIds)
            return {"deleted": deleted_ids, "deletedCount": len(deleted_ids)}
        except ProfileMaintenanceError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @router.put("/groups/{group_id}")
    async def update_group(group_id: str, req: GroupUpdateRequest) -> dict[str, Any]:
        try:
            return store.update_group(
                group_id,
                canonical_name=req.canonicalName,
                group_code=req.groupCode,
                status=req.status,
            )
        except ProfileMaintenanceError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/groups/{group_id}/approve")
    async def approve_group(group_id: str) -> dict[str, Any]:
        try:
            return store.approve_group(group_id)
        except ProfileMaintenanceError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/groups/{group_id}/promote-alias/{alias_id}")
    async def promote_alias(group_id: str, alias_id: str) -> dict[str, Any]:
        try:
            return store.promote_alias_to_canonical(group_id, alias_id)
        except ProfileMaintenanceError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.delete("/groups/{group_id}")
    async def delete_group(group_id: str) -> dict[str, Any]:
        try:
            if not store.delete_group(group_id):
                raise HTTPException(status_code=404, detail="找不到要删除的属性组。")
            return {"deleted": group_id}
        except ProfileMaintenanceError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @router.get("/groups/{group_id}/aliases")
    async def list_aliases(group_id: str) -> dict[str, Any]:
        return {"aliases": store.list_aliases(group_id)}

    @router.post("/groups/{group_id}/aliases", status_code=201)
    async def add_alias(group_id: str, req: AliasCreateRequest) -> dict[str, Any]:
        try:
            return store.add_alias(group_id, req.rawAlias, source=req.source)
        except ProfileMaintenanceError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.delete("/aliases/{alias_id}")
    async def delete_alias(alias_id: str) -> dict[str, Any]:
        try:
            if not store.delete_alias(alias_id):
                raise HTTPException(status_code=404, detail="找不到要删除的别名。")
            return {"deleted": alias_id}
        except ProfileMaintenanceError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    # ------------------------------------------------------------------
    # Open-Schema Discovery Inbox
    # ------------------------------------------------------------------

    @router.get("/discoveries")
    async def list_discoveries(
        profileId: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any]:
        items = store.list_discoveries(profile_id=profileId, status=status)
        return {"discoveries": items, "total": len(items)}

    @router.post("/discoveries/{discovery_id}/adopt")
    async def adopt_discovery(discovery_id: str, req: DiscoveryAdoptRequest) -> dict[str, Any]:
        try:
            return store.adopt_discovery(discovery_id, req.model_dump(exclude_unset=True))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/discoveries/{discovery_id}/ignore")
    async def ignore_discovery(discovery_id: str) -> dict[str, Any]:
        try:
            return {"discovery": store.ignore_discovery(discovery_id)}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    # ------------------------------------------------------------------
    # Single-Item Live Debug Run & Items
    # ------------------------------------------------------------------

    @router.post("/run-single")
    async def run_single(req: RunSingleRequest) -> dict[str, Any]:
        try:
            mstate = store.get_profile_maintenance_state(req.profileId)
            if mstate.get("maintenanceJobId"):
                raise ProfileMaintenanceError(req.profileId, str(mstate["maintenanceJobId"]))
            return await pi_service.process_single(
                profile_id=req.profileId,
                text=req.text,
                item=req.item,
                images=req.images,
                persist_result=req.persistResult,
                bypass_cache=req.bypassCache,
                source_dataset=req.sourceDataset,
                source_record_id=req.sourceRecordId,
                engine=req.engine,
            )
        except ProfileMaintenanceError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"属性抽取执行失败：{exc}") from exc

    @router.post("/run-batch")
    async def run_batch(req: RunBatchRequest) -> dict[str, Any]:
        try:
            mstate = store.get_profile_maintenance_state(req.profileId)
            if mstate.get("maintenanceJobId"):
                raise ProfileMaintenanceError(req.profileId, str(mstate["maintenanceJobId"]))
            return await pi_service.process_batch_v3(
                profile_id=req.profileId,
                items=[it.model_dump() for it in req.items],
                concurrency=req.concurrency,
                persist_result=req.persistResult,
                use_secondary=req.useSecondary,
            )
        except ProfileMaintenanceError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"批量属性抽取执行失败：{exc}") from exc

    @router.get("/items")
    async def list_items(
        profileId: str | None = None,
        datasetName: str | None = None,
        q: str = "",
        limit: int = Query(default=50, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        try:
            if profileId:
                mstate = store.get_profile_maintenance_state(profileId)
                if mstate.get("maintenanceJobId"):
                    raise ProfileMaintenanceError(profileId, str(mstate["maintenanceJobId"]))
            return store.list_items(
                profile_id=profileId,
                dataset_name=datasetName,
                query=q,
                limit=limit,
                offset=offset,
            )
        except ProfileMaintenanceError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/items/{item_id}")
    async def get_item(item_id: str) -> dict[str, Any]:
        try:
            return store.get_item(item_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="找不到该属性解析记录。") from exc

    # ------------------------------------------------------------------
    # Dataset Bindings & Batch Jobs
    # ------------------------------------------------------------------

    @router.get("/datasets")
    async def list_available_datasets() -> dict[str, Any]:
        if desktop_store is None:
            return {"datasets": []}
        res = await asyncio.to_thread(desktop_store.emitted_data_summary)
        return {"datasets": res.get("datasetOptions") or []}

    @router.get("/datasets/{dataset_name}/fields")
    async def list_dataset_fields(
        dataset_name: str,
        ruleId: str | None = None,
    ) -> dict[str, Any]:
        clean_name = dataset_name.strip()
        if desktop_store is None or not clean_name:
            return {
                "datasetName": clean_name,
                "fields": [],
                "imageFieldSuggestions": [],
                "sampleCount": 0,
                "totalRecords": 0,
            }
        res = await asyncio.to_thread(
            desktop_store.query_emitted_records,
            dataset_name=clean_name,
            rule_id=ruleId or None,
            limit=20,
            offset=0,
        )
        records = res.get("records") or []
        fields: list[str] = []
        seen_fields: set[str] = set()
        image_suggestions: list[str] = []
        seen_images: set[str] = set()
        for rec in records:
            payload = rec.get("payload")
            if not isinstance(payload, dict):
                continue
            for key, val in payload.items():
                key_str = str(key).strip()
                if not key_str:
                    continue
                if key_str not in seen_fields and len(fields) < 200:
                    seen_fields.add(key_str)
                    fields.append(key_str)
                if key_str not in seen_images and (
                    _IMAGE_FIELD_NAME_RE.search(key_str) or _looks_like_image_value(val)
                ):
                    seen_images.add(key_str)
                    image_suggestions.append(key_str)
        return {
            "datasetName": clean_name,
            "fields": fields,
            "imageFieldSuggestions": image_suggestions,
            "sampleCount": len(records),
            "totalRecords": int(res.get("total") or 0),
        }

    @router.get("/bindings")
    async def list_bindings(
        datasetName: str | None = None,
        profileId: str | None = None,
    ) -> dict[str, Any]:
        return {"bindings": store.list_bindings(dataset_name=datasetName, profile_id=profileId)}

    @router.post("/bindings", status_code=201)
    async def create_binding(req: DatasetBindingUpsertRequest) -> dict[str, Any]:
        try:
            return store.create_binding(req.model_dump())
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.put("/bindings/{binding_id}")
    async def update_binding(binding_id: str, req: DatasetBindingUpdateRequest) -> dict[str, Any]:
        try:
            return store.update_binding(binding_id, req.model_dump(exclude_none=True))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.delete("/bindings/{binding_id}")
    async def delete_binding(binding_id: str) -> dict[str, Any]:
        if not store.delete_binding(binding_id):
            raise HTTPException(status_code=404, detail="找不到要删除的数据集绑定。")
        return {"deleted": binding_id}

    @router.get("/jobs")
    async def list_jobs(profileId: str | None = None, limit: int = Query(default=50, ge=1, le=200)) -> dict[str, Any]:
        return {"jobs": store.list_jobs(profile_id=profileId, limit=limit)}

    @router.get("/jobs/{job_id}")
    async def get_job(job_id: str) -> dict[str, Any]:
        try:
            return store.get_job(job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="找不到指定的批跑任务。") from exc

    @router.post("/jobs/run-dataset")
    async def run_dataset_batch(req: BatchRunDatasetRequest) -> dict[str, Any]:
        try:
            job = await pi_service.start_dataset_batch(
                profile_id=req.profileId,
                dataset_name=req.datasetName,
                rule_id=req.ruleId,
                text_fields=req.textFields,
                image_fields=req.imageFields,
                record_filter=[c.model_dump() for c in req.recordFilter] if req.recordFilter else None,
                limit=req.limit,
                offset=req.offset,
                after_emitted_at=req.afterEmittedAt,
                after_record_id=req.afterRecordId,
                bypass_cache=req.bypassCache,
                wait_for_completion=req.waitForCompletion,
                trigger_source=req.triggerSource,
            )
            return {"job": job}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"启动数据集批跑失败：{exc}") from exc

    @router.post("/jobs/{job_id}/cancel")
    async def cancel_job(job_id: str) -> dict[str, Any]:
        try:
            job = pi_service.cancel_job(job_id)
            return {"job": job}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="找不到指定的批跑任务。") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/jobs/{job_id}/resume")
    async def resume_job(
        job_id: str,
        req: ResumeJobRequest | None = None,
        waitForCompletion: bool = False,
    ) -> dict[str, Any]:
        try:
            wait_flag = bool(waitForCompletion or (req.waitForCompletion if req is not None else False))
            job = await pi_service.resume_job(job_id, wait_for_completion=wait_flag)
            return {"job": job}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"恢复数据集批跑失败：{exc}") from exc

    # ------------------------------------------------------------------
    # V4 M2 Offline Review, Releases & Rollback (Design §6.2)
    # ------------------------------------------------------------------

    @router.get("/review/candidates")
    async def list_review_candidates(
        profileId: str = Query(..., min_length=1),
        batchId: str | None = None,
        attrCode: str | None = None,
        brandScope: str | None = None,
        voteStatus: str | None = None,
        reviewStatus: str | None = "pending",
        candidateKind: str | None = None,
        limit: int = Query(default=50, ge=1, le=1000),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                store.list_review_candidates,
                profile_id=profileId,
                batch_id=batchId,
                attr_code=attrCode,
                brand_scope=brandScope,
                vote_status=voteStatus,
                review_status=reviewStatus,
                candidate_kind=candidateKind,
                limit=limit,
                offset=offset,
            )
        except ProfileMaintenanceError as exc:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "profile_maintenance",
                    "profileId": exc.profile_id,
                    "maintenanceJobId": exc.maintenance_job_id,
                    "message": str(exc),
                },
            ) from exc

    @router.post("/review/decisions")
    async def create_review_decisions(req: ReviewDecisionBatchRequest) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                submit_review_decisions,
                store,
                profile_id=req.profileId,
                candidate_ids=req.candidateIds,
                action=req.action,
                target_concept_id=req.targetConceptId,
                rule_kind=req.ruleKind,
                applicable_categories=req.applicableCategories,
                allowed_fields=req.allowedFields,
                base_release_id=req.baseReleaseId,
                operator=req.operator,
                reason=req.reason,
                idempotency_key=req.idempotencyKey,
            )
        except ProfileMaintenanceError as exc:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "profile_maintenance",
                    "profileId": exc.profile_id,
                    "maintenanceJobId": exc.maintenance_job_id,
                    "message": str(exc),
                },
            ) from exc
        except ReviewNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ReviewConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ReviewValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/review/releases")
    async def create_review_release(req: ReviewReleasePublishRequest) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                publish_review_release,
                store,
                profile_id=req.profileId,
                base_release_id=req.baseReleaseId,
                release_id=req.releaseId,
                candidate_ids=req.candidateIds,
                release_snapshot=req.releaseSnapshot,
                operator=req.operator,
                reason=req.reason,
                max_chunk_size=req.maxChunkSize,
            )
        except ProfileMaintenanceError as exc:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "profile_maintenance",
                    "profileId": exc.profile_id,
                    "maintenanceJobId": exc.maintenance_job_id,
                    "message": str(exc),
                },
            ) from exc
        except ReviewNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ReviewConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ReviewValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"发布重算失败：{exc}") from exc

    @router.post("/review/releases/{release_id}/rollback")
    async def rollback_release_endpoint(
        release_id: str,
        req: ReviewReleaseRollbackRequest,
    ) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                rollback_review_release,
                store,
                profile_id=req.profileId,
                target_release_id=release_id,
                operator=req.operator,
                reason=req.reason,
                max_chunk_size=req.maxChunkSize,
            )
        except ProfileMaintenanceError as exc:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "profile_maintenance",
                    "profileId": exc.profile_id,
                    "maintenanceJobId": exc.maintenance_job_id,
                    "message": str(exc),
                },
            ) from exc
        except ReviewNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ReviewConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ReviewValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"回滚重算失败：{exc}") from exc

    return router
