import { apiJson } from "./productIntelApiClient";

export function resolveRefImageUrl(rawUrl?: string | null): string {
  const u = (rawUrl || "").trim();
  if (!u) return "";
  if (u.startsWith("/desktop/")) return `/api/actuator${u}`;
  return u;
}

export interface V5CatalogModelNode {
  modelCode: string;
  normModel: string;
  isPendingModel: boolean;
  entityCount: number;
  recordCount: number;
  conflictCount: number;
  visionAlertCount: number;
  confirmedCount: number;
}

export interface V5CatalogBrandNode {
  brand: string;
  normBrand: string;
  entityCount: number;
  recordCount: number;
  modelCount: number;
  conflictCount: number;
  visionAlertCount: number;
  models: V5CatalogModelNode[];
}

export interface V5CatalogCategoryNode {
  category: string;
  entityCount: number;
  recordCount: number;
  modelCount: number;
  conflictCount: number;
  visionAlertCount: number;
  brands: V5CatalogBrandNode[];
}

export interface V5CatalogTreeResponse {
  summary: {
    totalEntities: number;
    totalSourceRecords: number;
    totalModels: number;
    multiEntityModels: number;
    recoveredModelRecords: number;
    pendingModelEntities: number;
    conflictEntities: number;
    visionAlertEntities: number;
    dynamicAttrNames: number;
  };
  categories: V5CatalogCategoryNode[];
}

export interface V5RefImage {
  filename?: string;
  domain?: string;
  pageUrl?: string;
  sourceUrl?: string;
  origDim?: string;
  alt?: string;
  imageUrl: string;
}

export interface V5EntityListItem {
  id: string;
  category: string;
  brand: string;
  normBrand: string;
  modelCode: string;
  normModel: string;
  isPendingModel: boolean;
  variantLabel: string;
  repRecordId: string;
  repImageUrl: string;
  refImages: V5RefImage[];
  sourceRecordCount: number;
  evidenceGrade: string;
  status: string;
  visionSummary: string;
  hasMultiValueConflict: boolean;
  hasVisionAlert: boolean;
  attrCount: number;
  multiValueAttrs: number;
  visionAlerts: number;
  previewAttrs: Array<{
    attrName: string;
    value: string;
    valueCount: number;
    hasVisionAlert: boolean;
  }>;
  updatedAt: string;
}

export interface V5EntityListResponse {
  total: number;
  items: V5EntityListItem[];
}

export interface V5AttrProvenanceSource {
  type: "official_web" | "auth_web" | "derived_web" | "source_db" | "vision" | "human" | string;
  label: string;
  grade?: string;
  url?: string;
  count?: number;
  note?: string;
}

export interface V5EntityAttrValueCandidate {
  id: string;
  value: string;
  sources: V5AttrProvenanceSource[];
  sourceCount: number;
  maxAuthority: number;
  isRecommended: boolean;
  recommendedBy: string;
  recommendReason: string;
  isVisionNew: boolean;
  isVisionSupplement: boolean;
  isHumanLocked: boolean;
}

export interface V5EntityAttributeGroup {
  attrName: string;
  normAttrName: string;
  hasConflict: boolean;
  hasVisionAlert: boolean;
  hasVisionSupplement: boolean;
  isHumanLocked: boolean;
  recommendedValue: string;
  recommendedBy: string;
  recommendReason: string;
  valueCount: number;
  values: V5EntityAttrValueCandidate[];
}

export interface V5SourceRecordItem {
  id: string;
  sourceDataset: string;
  sourceRecordId: string;
  rawTitle: string;
  imageUrl: string;
  rawModelCode: string;
  resolvedModelCode: string;
  modelResolutionSource: string;
  modelRecoveryNote: string;
  candidateModels: string[];
  sourceClues: Record<string, string>;
  skuFields: Record<string, string>;
  visualGroupReason: string;
  isRep: boolean;
}

export interface V5SiblingEntity {
  id: string;
  variantLabel: string;
  repImageUrl: string;
  sourceRecordCount: number;
  evidenceGrade: string;
  hasMultiValueConflict: boolean;
  hasVisionAlert: boolean;
  status: string;
}

export interface V5EntityDetail {
  id: string;
  profileId: string;
  category: string;
  brand: string;
  normBrand: string;
  modelCode: string;
  normModel: string;
  isPendingModel: boolean;
  variantLabel: string;
  repRecordId: string;
  repImageUrl: string;
  refImages: V5RefImage[];
  sourceRecordCount: number;
  evidenceGrade: string;
  status: string;
  visionSummary: string;
  searchSources: Array<{ title?: string; url: string; grade?: string }>;
  searchNote: string;
  visionAuditNote: string;
  hasMultiValueConflict: boolean;
  hasVisionAlert: boolean;
  attributes: V5EntityAttributeGroup[];
  sourceRecords: V5SourceRecordItem[];
  siblingEntities: V5SiblingEntity[];
  updatedAt: string;
}

export interface V5AttrLibraryValueDist {
  value: string;
  entityCount: number;
  recommendedCount: number;
  sourceTypes: Record<string, number>;
  entityIds: string[];
}

export interface V5AttrLibraryItem {
  attrName: string;
  normAttrName: string;
  disabled: boolean;
  aliases: string[];
  entityCount: number;
  coveragePct: number;
  distinctValueCount: number;
  multiValueEntityCount: number;
  visionAlertCount: number;
  sourceTypes: Record<string, number>;
  values: V5AttrLibraryValueDist[];
  sharedValue?: string;
  byEntity?: Array<{
    entityId: string;
    variantLabel: string;
    repImageUrl: string;
    value: string;
  }>;
}

export interface V5AttrLibraryResponse {
  scope: {
    category: string;
    normBrand: string;
    normModel: string;
    entityCount: number;
    isModelScope: boolean;
  };
  totalAttributes: number;
  attributes: V5AttrLibraryItem[];
  sharedSpecs: V5AttrLibraryItem[];
  variantDiffs: V5AttrLibraryItem[];
  entitiesInScope: Array<{
    id: string;
    brand: string;
    modelCode: string;
    variantLabel: string;
    repImageUrl: string;
    sourceRecordCount: number;
  }>;
}

export function fetchV5CatalogTree(profileId: string): Promise<V5CatalogTreeResponse> {
  return apiJson<V5CatalogTreeResponse>(`/v5/catalog/tree?profileId=${encodeURIComponent(profileId)}`);
}

export function fetchV5Entities(params: {
  profileId: string;
  category?: string;
  normBrand?: string;
  normModel?: string;
  status?: string;
  onlyConflicts?: boolean;
  onlyVisionAlerts?: boolean;
  onlyPendingModel?: boolean;
  q?: string;
  limit?: number;
  offset?: number;
}): Promise<V5EntityListResponse> {
  const qs = new URLSearchParams({ profileId: params.profileId });
  if (params.category && params.category !== "all") qs.set("category", params.category);
  if (params.normBrand && params.normBrand !== "all") qs.set("normBrand", params.normBrand);
  if (params.normModel && params.normModel !== "all") qs.set("normModel", params.normModel);
  if (params.status && params.status !== "all") qs.set("status", params.status);
  if (params.onlyConflicts) qs.set("onlyConflicts", "true");
  if (params.onlyVisionAlerts) qs.set("onlyVisionAlerts", "true");
  if (params.onlyPendingModel) qs.set("onlyPendingModel", "true");
  if (params.q && params.q.trim()) qs.set("q", params.q.trim());
  if (params.limit) qs.set("limit", String(params.limit));
  if (params.offset) qs.set("offset", String(params.offset));
  return apiJson<V5EntityListResponse>(`/v5/catalog/entities?${qs.toString()}`);
}

export function fetchV5EntityDetail(entityId: string): Promise<V5EntityDetail> {
  return apiJson<V5EntityDetail>(`/v5/catalog/entities/${encodeURIComponent(entityId)}`);
}

export function postV5SelectValue(
  entityId: string,
  payload: { attrName: string; valueId?: string; customValue?: string; note?: string },
): Promise<{ entityId: string; valueId: string; status: string }> {
  return apiJson(`/v5/catalog/entities/${encodeURIComponent(entityId)}/select-value`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function postV5UpdateEntityMeta(
  entityId: string,
  payload: { status?: string; variantLabel?: string; category?: string; brand?: string; modelCode?: string },
): Promise<{ entityId: string; status: string }> {
  return apiJson(`/v5/catalog/entities/${encodeURIComponent(entityId)}/meta`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function postV5MergeEntities(
  targetEntityId: string,
  sourceEntityIds: string[],
): Promise<{ targetEntityId: string; mergedCount: number; sourceRecordCount: number }> {
  return apiJson("/v5/catalog/entities/merge", {
    method: "POST",
    body: JSON.stringify({ targetEntityId, sourceEntityIds }),
  });
}

export function postV5SplitEntity(
  entityId: string,
  recordIds: string[],
  variantLabel = "人工拆分新商品",
): Promise<{ sourceEntityId: string; newEntityId: string; movedRecords: number }> {
  return apiJson(`/v5/catalog/entities/${encodeURIComponent(entityId)}/split`, {
    method: "POST",
    body: JSON.stringify({ recordIds, variantLabel }),
  });
}

export function fetchV5AttrLibrary(params: {
  profileId: string;
  category?: string;
  normBrand?: string;
  normModel?: string;
  includeDisabled?: boolean;
  q?: string;
}): Promise<V5AttrLibraryResponse> {
  const qs = new URLSearchParams({ profileId: params.profileId });
  if (params.category && params.category !== "all") qs.set("category", params.category);
  if (params.normBrand && params.normBrand !== "all") qs.set("normBrand", params.normBrand);
  if (params.normModel && params.normModel !== "all") qs.set("normModel", params.normModel);
  if (params.includeDisabled) qs.set("includeDisabled", "true");
  if (params.q && params.q.trim()) qs.set("q", params.q.trim());
  return apiJson<V5AttrLibraryResponse>(`/v5/attr-library?${qs.toString()}`);
}

export function postV5MergeAttrNames(payload: {
  profileId: string;
  category: string;
  sourceName: string;
  targetName: string;
}): Promise<{ mergedInto: string; rewrittenValues: number; affectedEntities: number }> {
  return apiJson("/v5/attr-library/merge-names", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function postV5ToggleAttrDisabled(payload: {
  profileId: string;
  category: string;
  attrName: string;
  disabled: boolean;
}): Promise<{ category: string; attrName: string; disabled: boolean }> {
  return apiJson("/v5/attr-library/toggle-disabled", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}
