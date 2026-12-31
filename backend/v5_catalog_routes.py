"""FastAPI routes for v5 Entity-First Standard Product Catalog & Dynamic Attribute Library."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field


class V5SelectValueRequest(BaseModel):
    attrName: str = Field(..., min_length=1)
    valueId: str | None = None
    customValue: str | None = None
    note: str = ""


class V5MergeEntitiesRequest(BaseModel):
    targetEntityId: str = Field(..., min_length=1)
    sourceEntityIds: list[str] = Field(..., min_length=1)


class V5SplitEntityRequest(BaseModel):
    recordIds: list[str] = Field(..., min_length=1)
    variantLabel: str = "人工拆分新商品"


class V5UpdateEntityMetaRequest(BaseModel):
    status: str | None = None
    variantLabel: str | None = None
    category: str | None = None
    brand: str | None = None
    modelCode: str | None = None


class V5MergeAttrNamesRequest(BaseModel):
    profileId: str = Field(..., min_length=1)
    category: str = Field(..., min_length=1)
    sourceName: str = Field(..., min_length=1)
    targetName: str = Field(..., min_length=1)


class V5ToggleAttrDisabledRequest(BaseModel):
    profileId: str = Field(..., min_length=1)
    category: str = Field(..., min_length=1)
    attrName: str = Field(..., min_length=1)
    disabled: bool


def register_v5_catalog_routes(router: APIRouter, pi_service: Any) -> None:
    store = pi_service.store

    @router.get("/v5/catalog/tree")
    async def v5_catalog_tree(profileId: str = Query(..., min_length=1)) -> dict[str, Any]:
        return await asyncio.to_thread(store.v5.get_catalog_tree, profileId)

    @router.get("/v5/catalog/entities")
    async def v5_list_entities(
        profileId: str = Query(..., min_length=1),
        category: str = "all",
        normBrand: str = "all",
        normModel: str = "all",
        status: str = "all",
        onlyConflicts: bool = False,
        onlyVisionAlerts: bool = False,
        onlyPendingModel: bool = False,
        q: str = "",
        limit: int = Query(default=60, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            store.v5.list_entities,
            profileId,
            category=category,
            norm_brand=normBrand,
            norm_model=normModel,
            status=status,
            only_conflicts=onlyConflicts,
            only_vision_alerts=onlyVisionAlerts,
            only_pending_model=onlyPendingModel,
            q=q,
            limit=limit,
            offset=offset,
        )

    @router.get("/v5/catalog/entities/{entity_id}")
    async def v5_entity_detail(entity_id: str) -> dict[str, Any]:
        detail = await asyncio.to_thread(store.v5.get_entity_detail, entity_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="找不到指定标准商品。")
        return detail

    @router.post("/v5/catalog/entities/{entity_id}/select-value")
    async def v5_select_value(entity_id: str, req: V5SelectValueRequest) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                store.v5.human_select_or_add_value,
                entity_id,
                attr_name=req.attrName,
                value_id=req.valueId,
                custom_value=req.customValue,
                note=req.note,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"找不到目标记录：{exc}") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/v5/catalog/entities/{entity_id}/meta")
    async def v5_update_entity_meta(entity_id: str, req: V5UpdateEntityMetaRequest) -> dict[str, Any]:
        detail = await asyncio.to_thread(store.v5.get_entity_detail, entity_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="找不到指定标准商品。")
        await asyncio.to_thread(
            store.v5.update_entity_enrichment_meta,
            entity_id,
            status=req.status,
            variant_label=req.variantLabel,
            category=req.category,
            brand=req.brand,
            model_code=req.modelCode,
        )
        return {"entityId": entity_id, "status": "ok"}

    @router.post("/v5/catalog/entities/merge")
    async def v5_merge_entities(req: V5MergeEntitiesRequest) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(store.v5.merge_entities, req.targetEntityId, req.sourceEntityIds)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"找不到目标标准商品：{exc}") from exc

    @router.post("/v5/catalog/entities/{entity_id}/split")
    async def v5_split_entity(entity_id: str, req: V5SplitEntityRequest) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(store.v5.split_entity, entity_id, req.recordIds, req.variantLabel)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"找不到目标标准商品：{exc}") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.get("/v5/attr-library")
    async def v5_attr_library(
        profileId: str = Query(..., min_length=1),
        category: str = "all",
        normBrand: str = "all",
        normModel: str = "all",
        includeDisabled: bool = False,
        q: str = "",
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            store.v5.get_attr_library,
            profileId,
            category=category,
            norm_brand=normBrand,
            norm_model=normModel,
            include_disabled=includeDisabled,
            q=q,
        )

    @router.post("/v5/attr-library/merge-names")
    async def v5_merge_attr_names(req: V5MergeAttrNamesRequest) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                store.v5.merge_attr_names,
                req.profileId,
                req.category,
                req.sourceName,
                req.targetName,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/v5/attr-library/toggle-disabled")
    async def v5_toggle_attr_disabled(req: V5ToggleAttrDisabledRequest) -> dict[str, Any]:
        return await asyncio.to_thread(
            store.v5.toggle_attr_disabled,
            req.profileId,
            req.category,
            req.attrName,
            req.disabled,
        )
