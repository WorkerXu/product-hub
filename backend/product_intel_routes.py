"""FastAPI routes for the Configurable Product Attribute Center (`/desktop/product-intel/*`)."""

from __future__ import annotations

import asyncio
from contextlib import closing
import json
import re
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Response, Depends, Request
from pydantic import BaseModel, Field
from backend.parsed_items_inspector import (
    get_parsed_item_detail,
    get_parsed_items_facets,
    list_parsed_item_attr_values,
    list_parsed_items,
)
from backend.review_auth import ReviewAuth, authorize
from backend.review_routes import IntelRoute, register_review_routes, job_details

from product_intel.v4_jobs import Conflict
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
    RunBatchRequest,
    RunSingleRequest,
    TreeNodeCreateRequest,
    TreeNodeUpdateRequest,
)
from product_intel.service import ProductIntelService
from product_intel.store import ProfileMaintenanceError
_IMAGE_FIELD_NAME_RE = re.compile(
    r"(?:^|_|-)(?:image|images|img|imgs|pic|pics|photo|photos|thumb|thumbnail|cover|gallery|banner|avatar|poster)(?:$|_|s\b|\d|url|urls)",
    re.IGNORECASE,
)
_IMAGE_URL_VALUE_RE = re.compile(
    r"^https?://.+\.(?:jpe?g|png|webp|gif|bmp|avif)(?:[?#].*)?$",
    re.IGNORECASE,
)


_REF_IMAGE_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.(?:jpg|jpeg|png|webp)$", re.IGNORECASE)


class ParsedItemReviewRequest(BaseModel):
    decision: str = Field(..., pattern="^(approve|flag_wrong_photo|flag_wrong_code|reopen)$")
    overrides: dict[str, dict[str, Any]] = Field(default_factory=dict)
    note: str = Field(default="", max_length=1000)


def _looks_like_image_value(value: Any) -> bool:
    if isinstance(value, str):
        return bool(_IMAGE_URL_VALUE_RE.match(value.strip()))
    if isinstance(value, list):
        return any(isinstance(v, str) and bool(_IMAGE_URL_VALUE_RE.match(v.strip())) for v in value[:5])
    return False


def create_product_intel_router(
    pi_service: ProductIntelService,
    desktop_store: Any = None,
    auth: ReviewAuth | None = None,
) -> APIRouter:
    store = pi_service.store
    auth = auth or ReviewAuth(store.data_dir)

    async def protect(request: Request):
        authorize(request, auth)
        if request.method not in ("POST", "PUT", "DELETE", "PATCH") or "/review/" in request.url.path:
            return
        # Existing writes may identify a profile through an entity instead of the payload.
        params = request.path_params
        pid = params.get("profile_id") or request.query_params.get("profileId")
        if not pid and request.headers.get("content-type", "").startswith("application/json"):
            raw = await request.body()
            body = await request.json() if raw else None
            if isinstance(body, dict) and isinstance(body.get("profileId"), str):
                pid = body["profileId"]
        with closing(store._open_readonly_conn()) as conn:
            for param, table in (
                ("group_id", "pi_attr_groups"),
                ("alias_id", "pi_attr_aliases"),
                ("discovery_id", "pi_discoveries"),
                ("job_id", "pi_jobs"),
                ("binding_id", "pi_dataset_bindings"),
            ):
                if param in params:
                    row = conn.execute(f"SELECT profile_id FROM {table} WHERE id=?", (params[param],)).fetchone()
                    if row:
                        pid = row[0]
            if pid:
                store._check_profile_maintenance_conn(conn, pid)

    router = APIRouter(prefix="/desktop/product-intel", tags=["product-intel"],
                       route_class=IntelRoute,dependencies=[Depends(protect)])

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------

    @router.get("/settings")
    async def get_settings() -> dict[str, Any]:
        return await asyncio.to_thread(store.get_settings, include_secrets=False)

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
        return {"profiles": await asyncio.to_thread(store.list_profiles, include_attributes=includeAttributes)}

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
            return await asyncio.to_thread(store.get_profile, profile_id)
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
            return await asyncio.to_thread(store.get_profile_tree, profile_id)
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

    @router.get("/groups/attr-counts")
    async def list_group_attr_counts(
        profileId: str,
        status: str | None = None,
        excludeMerged: bool = False,
    ) -> dict[str, Any]:
        try:
            counts = await asyncio.to_thread(
                store.count_groups_by_attr,
                profile_id=profileId,
                status=status,
                exclude_merged=excludeMerged,
            )
            return {"counts": counts}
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
        items = await asyncio.to_thread(store.list_discoveries, profile_id=profileId, status=status)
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
                use_images=req.useImages,
                rule_id=req.ruleId,
                cache_refs=req.cacheRefs,
                expected_image_sha256_by_index=req.expectedImageSha256ByIndex,
            )
        except Conflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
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
            return await pi_service.process_batch(
                engine=req.engine,
                use_images=req.useImages,
                bypass_cache=req.bypassCache,
                profile_id=req.profileId,
                items=[it.model_dump() for it in req.items],
                concurrency=req.concurrency,
                persist_result=req.persistResult,
                use_secondary=req.useSecondary,
            )
        except Conflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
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

    @router.get("/parsed-items/facets")
    async def parsed_items_facets(profileId: str | None = None) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(get_parsed_items_facets, store, profile_id=profileId)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="找不到指定的属性方案。") from exc

    @router.get("/parsed-items/attr-values")
    async def parsed_items_attr_values(
        attrCode: str,
        profileId: str | None = None,
        q: str = "",
        status: str = "all",
        limit: int = Query(default=60, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                list_parsed_item_attr_values,
                store,
                profile_id=profileId,
                attr_code=attrCode,
                query=q,
                status=status,
                limit=limit,
                offset=offset,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="找不到指定的属性方案。") from exc

    @router.get("/parsed-items")
    async def parsed_items_list(
        profileId: str | None = None,
        datasetName: str | None = None,
        datasetNames: str | None = None,
        category: str | None = None,
        status: str = "all",
        reviewStatus: str = "all",
        visualFilter: str = "all",
        oovFilter: str = "all",
        attrCode: str | None = None,
        groupId: str | None = None,
        attrValue: str | None = None,
        attrSource: str = "all",
        attrFilters: str | None = None,
        onlySameStyle: bool = False,
        sameStyleOf: str | None = None,
        q: str = "",
        limit: int = Query(default=30, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        parsed_attr_filters: list[dict[str, Any]] | None = None
        if attrFilters and attrFilters.strip():
            try:
                raw_filters = json.loads(attrFilters)
            except Exception as exc:
                raise HTTPException(status_code=422, detail="属性联合筛选参数格式无效。") from exc
            if not isinstance(raw_filters, list):
                raise HTTPException(status_code=422, detail="属性联合筛选参数必须为数组。")
            parsed_attr_filters = [f for f in raw_filters if isinstance(f, dict)]
        parsed_dataset_names = (
            [s.strip() for s in datasetNames.split(",") if s.strip()]
            if datasetNames and datasetNames.strip()
            else None
        )
        try:
            return await asyncio.to_thread(
                list_parsed_items,
                store,
                profile_id=profileId,
                dataset_name=datasetName,
                dataset_names=parsed_dataset_names,
                category=category,
                status=status,
                review_status=reviewStatus,
                visual_filter=visualFilter,
                oov_filter=oovFilter,
                attr_code=attrCode,
                group_id=groupId,
                attr_value=attrValue,
                attr_source=attrSource,
                attr_filters=parsed_attr_filters,
                only_same_style=onlySameStyle,
                same_style_of=sameStyleOf,
                query=q,
                limit=limit,
                offset=offset,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="找不到指定的属性方案。") from exc

    @router.get("/parsed-items/{item_id}")
    async def parsed_item_detail(item_id: str) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(get_parsed_item_detail, store, item_id=item_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="找不到该商品解析记录。") from exc

    @router.post("/parsed-items/{item_id}/review")
    async def submit_parsed_item_review(item_id: str, req: ParsedItemReviewRequest) -> dict[str, Any]:
        try:
            await asyncio.to_thread(
                store.apply_parsed_item_review,
                item_id,
                decision=req.decision,
                overrides=req.overrides,
                note=req.note,
            )
            return await asyncio.to_thread(get_parsed_item_detail, store, item_id=item_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="找不到该商品解析记录。") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.get("/ref-images/{filename}")
    async def get_cached_ref_image(filename: str) -> Response:
        clean = filename.strip()
        if not _REF_IMAGE_FILENAME_RE.match(clean):
            raise HTTPException(status_code=400, detail="无效的参考图文件名。")
        target = (store.ref_images_dir / clean).resolve()
        if target.parent != store.ref_images_dir.resolve() or not target.exists() or not target.is_file():
            raise HTTPException(status_code=404, detail="参考图不存在。")
        suffix = target.suffix.lower()
        media_type = "image/png" if suffix == ".png" else ("image/webp" if suffix == ".webp" else "image/jpeg")
        return Response(
            content=target.read_bytes(),
            media_type=media_type,
            headers={"Cache-Control": "public, max-age=86400"},
        )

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
        bindings = await asyncio.to_thread(store.list_bindings, dataset_name=datasetName, profile_id=profileId)
        return {"bindings": bindings}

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
    async def list_jobs(
        profileId: str | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        includeHeavy: bool = False,
    ) -> dict[str, Any]:
        jobs = await asyncio.to_thread(store.list_jobs, profile_id=profileId, limit=limit, compact=not includeHeavy)
        return {"jobs": jobs}

    @router.get("/jobs/{job_id}")
    async def get_job(job_id: str) -> dict[str, Any]:
        try:
            job = await asyncio.to_thread(store.get_job, job_id)
            return job_details(job)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail={"code": "not_found", "message": "找不到指定任务。"}) from exc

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
                after_record_index=req.afterRecordIndex,
                bypass_cache=req.bypassCache,
                wait_for_completion=req.waitForCompletion,
                trigger_source=req.triggerSource,
                engine=req.engine,
                use_images=req.useImages,
                concurrency=req.concurrency,
            )
            return {"job": job}
        except Conflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ProfileMaintenanceError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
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
        except Conflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ProfileMaintenanceError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail={"code": "not_found", "message": "找不到指定任务。"}) from exc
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
        except Conflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ProfileMaintenanceError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"恢复数据集批跑失败：{exc}") from exc

    # ------------------------------------------------------------------
    from backend.v5_catalog_routes import register_v5_catalog_routes
    register_v5_catalog_routes(router, pi_service)
    register_review_routes(router, pi_service)
    return router
