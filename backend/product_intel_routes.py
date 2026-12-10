"""FastAPI routes for the Configurable Product Attribute Center (`/desktop/product-intel/*`)."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException, Query

from product_intel.schemas import (
    AliasCreateRequest,
    AttributeUpdateRequest,
    AttributeUpsertRequest,
    BatchRunDatasetRequest,
    DatasetBindingUpdateRequest,
    DatasetBindingUpsertRequest,
    DiscoveryAdoptRequest,
    GroupCreateRequest,
    GroupMergeRequest,
    GroupUpdateRequest,
    ModelSettingsTestRequest,
    ModelSettingsUpdateRequest,
    ProfileCreateRequest,
    ProfileUpdateRequest,
    RunSingleRequest,
)
from product_intel.service import ProductIntelService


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

    @router.post("/profiles/{profile_id}/attributes")
    async def upsert_attribute(profile_id: str, req: AttributeUpsertRequest) -> dict[str, Any]:
        try:
            attr = store.upsert_attribute(profile_id, req.model_dump())
            return {"attribute": attr, "profile": store.get_profile(profile_id)}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.put("/profiles/{profile_id}/attributes/{attr_id}")
    async def update_attribute(profile_id: str, attr_id: str, req: AttributeUpdateRequest) -> dict[str, Any]:
        try:
            attr = store.update_attribute(profile_id, attr_id, req.model_dump(exclude_none=True))
            return {"attribute": attr, "profile": store.get_profile(profile_id)}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.delete("/profiles/{profile_id}/attributes/{attr_id}")
    async def delete_attribute(profile_id: str, attr_id: str) -> dict[str, Any]:
        if not store.delete_attribute(profile_id, attr_id):
            raise HTTPException(status_code=404, detail="找不到要删除的属性定义。")
        return {"deleted": attr_id, "profile": store.get_profile(profile_id)}

    # ------------------------------------------------------------------
    # Groups & Aliases
    # ------------------------------------------------------------------

    @router.get("/groups")
    async def list_groups(
        profileId: str | None = None,
        attrCode: str | None = None,
        scopeKey: str | None = None,
        status: str | None = None,
        q: str = "",
    ) -> dict[str, Any]:
        groups = store.list_groups(
            profile_id=profileId,
            attr_code=attrCode,
            scope_key=scopeKey,
            status=status,
            query=q,
            include_aliases=True,
        )
        return {"groups": groups, "total": len(groups)}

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
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/groups/merge")
    async def merge_groups(req: GroupMergeRequest) -> dict[str, Any]:
        sources = list(req.sourceGroupIds)
        if req.sourceGroupId and req.sourceGroupId not in sources:
            sources.insert(0, req.sourceGroupId)
        try:
            return store.merge_groups(sources, req.targetGroupId)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.put("/groups/{group_id}")
    async def update_group(group_id: str, req: GroupUpdateRequest) -> dict[str, Any]:
        try:
            return store.update_group(
                group_id,
                canonical_name=req.canonicalName,
                group_code=req.groupCode,
                status=req.status,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/groups/{group_id}/approve")
    async def approve_group(group_id: str) -> dict[str, Any]:
        try:
            return store.approve_group(group_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.delete("/groups/{group_id}")
    async def delete_group(group_id: str) -> dict[str, Any]:
        if not store.delete_group(group_id):
            raise HTTPException(status_code=404, detail="找不到要删除的属性组。")
        return {"deleted": group_id}

    @router.get("/groups/{group_id}/aliases")
    async def list_aliases(group_id: str) -> dict[str, Any]:
        return {"aliases": store.list_aliases(group_id)}

    @router.post("/groups/{group_id}/aliases", status_code=201)
    async def add_alias(group_id: str, req: AliasCreateRequest) -> dict[str, Any]:
        try:
            return store.add_alias(group_id, req.rawAlias, source=req.source)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.delete("/aliases/{alias_id}")
    async def delete_alias(alias_id: str) -> dict[str, Any]:
        if not store.delete_alias(alias_id):
            raise HTTPException(status_code=404, detail="找不到要删除的别名。")
        return {"deleted": alias_id}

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
            return store.adopt_discovery(discovery_id, req.model_dump())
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
            return await pi_service.process_single(
                profile_id=req.profileId,
                text=req.text,
                item=req.item,
                images=req.images,
                persist_result=req.persistResult,
                bypass_cache=req.bypassCache,
                source_dataset=req.sourceDataset,
                source_record_id=req.sourceRecordId,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"属性抽取执行失败：{exc}") from exc

    @router.get("/items")
    async def list_items(
        profileId: str | None = None,
        datasetName: str | None = None,
        q: str = "",
        limit: int = Query(default=50, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        return store.list_items(
            profile_id=profileId,
            dataset_name=datasetName,
            query=q,
            limit=limit,
            offset=offset,
        )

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
                limit=req.limit,
                bypass_cache=req.bypassCache,
                wait_for_completion=req.waitForCompletion,
                trigger_source=req.triggerSource,
            )
            return {"job": job}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"启动数据集批跑失败：{exc}") from exc

    return router
