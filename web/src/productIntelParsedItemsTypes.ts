import { apiJson } from "./productIntelApiClient";
import { csrfFetch } from "./csrfClient";

export type ParsedVisualFilter = "all" | "triggered" | "adopted" | "abstained" | "route_image";
export type ParsedOovFilter = "all" | "has_oov" | "no_oov";
export type ParsedStatusFilter = "all" | "completed" | "failed" | "last_failed";
export type ParsedReviewStatusFilter =
  | "all"
  | "pending_review"
  | "auto_approved"
  | "human_approved"
  | "flagged"
  | "v3_only";
export type ParsedAttrSourceFilter = "all" | "structured" | "text" | "image" | "derived" | "oov";

export interface ParsedItemFacetCount {
  value: string;
  count: number;
}

export interface ParsedItemAttrFacet {
  code: string;
  label: string;
  branches: string[];
  mechanism: "route" | "derived" | "measure" | "code" | "dict_m2" | string;
  valueType: string;
  groupCount: number;
  hitCount: number;
  supportsStandardValues: boolean;
}

export interface ParsedItemsFacets {
  profileId: string;
  profileName: string;
  activeReleaseId: string | null;
  totals: {
    total: number;
    completed: number;
    failed: number;
    visualTriggered: number;
    visualAdopted: number;
    hasOov: number;
    sameStyleGroupCount?: number | null;
    sameStyleItemCount?: number | null;
    v3Total?: number;
    autoApproved?: number;
    pendingReview?: number;
    humanApproved?: number;
    flagged?: number;
    highPriorityPending?: number;
  };
  categories: ParsedItemFacetCount[];
  datasets: ParsedItemFacetCount[];
  attributes: ParsedItemAttrFacet[];
}

export interface ParsedItemAttrValueOption {
  groupId: string;
  groupCode: string;
  canonicalName: string;
  status: "active" | "pending" | string;
  scopeKey: string;
  scopeLabel: string;
  hitCount: number;
  matchedAlias: string | null;
}

export interface ParsedItemAttrValuesResponse {
  attrCode: string;
  attrLabel: string;
  total: number;
  values: ParsedItemAttrValueOption[];
}

export interface ParsedItemCalls {
  calls9bText: number;
  calls9bVisual: number;
  calls4b: number;
  calls4bText: number;
  calls4bImage: number;
}

export interface ParsedItemCoreAttr {
  code: string;
  label: string;
  rawValue: string;
  canonicalValue: string;
  rewritten: boolean;
  source: string;
  isPendingOov: boolean;
}

export interface ParsedItemOovPreview {
  attrCode: string;
  attrLabel: string;
  rawValue: string;
  missReason: string;
}

export interface ParsedItemVisualSummary {
  attempted: boolean;
  stage: string | null;
  boxCount: number;
  acceptedSlots: string[];
  abstainedSlots: string[];
}

export interface ParsedItemSummary {
  id: string;
  profileId: string;
  profileVersion: number;
  itemKey: string | null;
  sourceDataset: string | null;
  sourceRecordId: string | null;
  title: string;
  thumbnailUrl: string | null;
  imageCount: number;
  routedCategory: string | null;
  routeMethod: "cpu" | "4b_image" | "4b_text" | string | null;
  status: "completed" | "failed" | string;
  lastAttemptStatus: string | null;
  errorMessage: string | null;
  imageTriggered: boolean;
  calls: ParsedItemCalls;
  visualSummary: ParsedItemVisualSummary;
  coreAttributes: ParsedItemCoreAttr[];
  stats: {
    extractedCount: number;
    rewrittenCount: number;
    oovCount: number;
    imageFilledCount: number;
    conflictCount?: number;
    hintCount?: number;
  };
  oovPreviews: ParsedItemOovPreview[];
  v3Summary?: {
    evidenceGrade: string;
    reviewStatus: string;
    reviewPriority: string;
    photoMatch: string;
    hasDualRef: boolean;
    redCount: number;
    yellowCount: number;
    greenCount: number;
  } | null;
  sameStyleKey?: string | null;
  sameStyleCount?: number;
  m2ReleaseId: string | null;
  createdAt: string | null;
  updatedAt: string | null;
}

export interface ParsedSameStyleMeta {
  anchorItemId: string;
  signature: string | null;
  groupSize: number;
  attributes: Array<{ code: string; label: string; value: string }>;
}

export interface ParsedItemsListResponse {
  items: ParsedItemSummary[];
  total: number;
  limit: number;
  offset: number;
  sameStyleMeta?: ParsedSameStyleMeta | null;
}

export type ParsedNodeStatus = "ok" | "warn" | "error" | "muted";

export interface ParsedItemPipelineStage {
  id: "source_input" | "route" | "text_extract" | "visual_completion" | "m2_projection" | string;
  label: string;
  status: ParsedNodeStatus;
  badge: string;
  metric: string;
  detail: string;
}

export type ParsedVisualBbox = [number, number, number, number];

export interface ParsedItemVisualSlot {
  attrCode: string;
  attrLabel: string;
  part: string;
  partLabel: string;
  outcome: "adopted" | "abstained" | "text_satisfied" | "not_invoked" | string;
  bbox: ParsedVisualBbox | null;
  visible: boolean | null;
  confused: boolean | null;
  risk: string | null;
  observation: string | null;
  candidateValue: string | null;
  finalValue: string | null;
  finalSource: string;
  reasonCode: string | null;
  reasonLabel: string;
}

export interface ParsedItemVisualCanvas {
  hasVisualEvaluation: boolean;
  attempted: boolean;
  imageIndex: number;
  imageUrl: string | null;
  subject: string | null;
  stage: string | null;
  originalSize: [number, number] | null;
  processedSize: [number, number] | null;
  sharpness: number | null;
  latencyMs: number | null;
  slots: ParsedItemVisualSlot[];
}

export interface ParsedItemEnrichedGroup {
  groupId: string | null;
  groupCode: string | null;
  canonicalName: string | null;
  status: string;
  isPendingOov: boolean;
  targetConceptId: string | null;
  scopeKey: string;
  scopeLabel: string;
  rawAlias: string | null;
  ruleKind: string;
  ruleKindLabel: string;
  ruleId: string | null;
}

export interface ParsedItemDecisionSourceNode {
  configuredHints: string[];
  matchedField: string | null;
  fieldRawText: string | null;
  span: string | null;
  highlightRanges: [number, number][];
  usedImageIndex: number | null;
  bbox: ParsedVisualBbox | null;
}

export interface ParsedItemDecisionExtractNode {
  mode: string;
  title: string;
  status: ParsedNodeStatus;
  summary: string;
  details: Array<{ key: string; value: string }>;
}

export interface ParsedItemDecisionParseNode {
  title: string;
  status: ParsedNodeStatus;
  rawInput: string | null;
  parsedOutput: string | null;
  unitInfo: string | null;
  abstainReason: string | null;
  abstainLabel: string | null;
}

export interface ParsedItemDecisionProjectionNode {
  outcome:
    | "route_branch"
    | "active_concept"
    | "approved_rule"
    | "open_normalized"
    | "pending_oov"
    | "not_grouped"
    | "empty"
    | string;
  title: string;
  status: ParsedNodeStatus;
  scopeLabel: string;
  ruleKindLabel: string;
  rawSurface: string | null;
  canonicalName: string | null;
  conceptId: string | null;
  groupCode: string | null;
  isRewritten: boolean;
  forkReason: string | null;
}

export interface ParsedItemDecisionPath {
  sourceNode: ParsedItemDecisionSourceNode;
  extractNode: ParsedItemDecisionExtractNode;
  parseNode: ParsedItemDecisionParseNode;
  projectionNode: ParsedItemDecisionProjectionNode;
}

export interface ParsedItemMatrixRow {
  code: string;
  label: string;
  valueType: string;
  mechanism: string;
  isRoute: boolean;
  isBranchOwn: boolean;
  finalStatus: "ok" | "pending_oov" | "unverifiable" | "missing" | "failed" | string;
  source: string;
  sourceLabel: string;
  rawValue: string | null;
  extractedValue: string | null;
  canonicalValue: string | null;
  displayValue: string;
  isRewritten: boolean;
  groups: ParsedItemEnrichedGroup[];
  oovEvidences: Array<Record<string, unknown>>;
  visualBox: ParsedVisualBbox | null;
  decisionPath: ParsedItemDecisionPath;
}

export interface ParsedSinglePassConflict {
  attr: string;
  attrLabel: string;
  text: string;
  image: string;
  rec: string;
  reason: string;
}

export interface ParsedSinglePassHint {
  attr: string;
  attrLabel: string;
  value: string;
  reason: string;
}

export interface ParsedSinglePassAudit {
  auditMode: string;
  usedImage: boolean;
  visualSummary: string;
  origImageSize: [number, number] | null;
  processedImageSize: [number, number] | null;
  conflicts: ParsedSinglePassConflict[];
  knowledgeHints: ParsedSinglePassHint[];
}

export interface ParsedV3AuditGate {
  key: string;
  passed: boolean;
  label: string;
}

export interface ParsedV3RefImage {
  filename: string;
  domain: string;
  origDim: string;
  pageUrl: string;
  sourceUrl: string;
  imageUrl: string;
}

export interface ParsedV3Source {
  title: string;
  url: string;
}

export interface ParsedV3AuditField {
  code: string;
  label: string;
  auditState: "red" | "yellow" | "green" | "missing" | string;
  statusTag: string;
  finalValue: string;
  recommendedValue: string;
  stage1Value: string;
  stage2Value: string;
  imageSeen: string;
  reason: string;
  sourceBadge: string;
  sourceStage: string;
  humanLocked: boolean;
  humanChoice?: string;
}

export interface ParsedV3Audit {
  pipelineVersion: string;
  evidenceGrade: "A" | "B" | "C" | "D" | string;
  reviewStatus: "auto_approved" | "pending_review" | "human_approved" | "flagged_wrong_photo" | "flagged_wrong_code" | string;
  reviewPriority: "high" | "medium" | "low" | string;
  searchQuery: string;
  cacheHit: boolean;
  gates: ParsedV3AuditGate[];
  photoMatch: "match" | "wrong_photo" | "variant_mismatch" | "no_image" | string;
  photoMatchReason: string;
  refImageQuality: "clean" | "partial_noisy" | "unusable" | "none" | string;
  refComparison: string;
  visualSummary: string;
  visionMode: string;
  refImages: ParsedV3RefImage[];
  sources: ParsedV3Source[];
  verificationNote: string;
  auditFields: ParsedV3AuditField[];
  counts: {
    red: number;
    yellow: number;
    green: number;
    missing: number;
    totalReviewable: number;
  };
  humanReview?: {
    decision: string;
    status: string;
    overrides: Record<string, { value: string; choice: string }>;
    note: string;
    reviewedAt: string;
  } | null;
}

export interface ParsedItemDetail {
  id: string;
  profileId: string;
  profileVersion: number;
  itemKey: string | null;
  sourceDataset: string | null;
  sourceRecordId: string | null;
  sourceRevision: string | null;
  title: string;
  images: string[];
  inputText: string;
  boundFields: Record<string, string>;
  routedCategory: string | null;
  routeMethod: string | null;
  canonicalBrand: string | null;
  canonicalBrandName: string | null;
  sameStyleKey?: string | null;
  sameStyleCount?: number;
  status: "completed" | "failed" | string;
  errorMessage: string | null;
  lastAttemptStatus: string | null;
  lastAttemptError: string | null;
  lastAttemptAt: string | null;
  imageTriggered: boolean;
  calls: ParsedItemCalls;
  m2ReleaseId: string | null;
  m2ReleaseDigest: string | null;
  pipelineStages: ParsedItemPipelineStage[];
  visualCanvas: ParsedItemVisualCanvas;
  attributeMatrix: ParsedItemMatrixRow[];
  singlePassAudit?: ParsedSinglePassAudit | null;
  v3Audit?: ParsedV3Audit | null;
  stats: {
    extractedCount: number;
    rewrittenCount: number;
    activeGroupCount: number;
    oovAttrCount: number;
    visualAdoptedCount: number;
    visualAbstainedCount: number;
    conflictCount?: number;
    hintCount?: number;
  };
  createdAt: string | null;
  updatedAt: string | null;
}

export interface ParsedAttrFilterClause {
  id: string;
  attrCode: string;
  attrLabel: string;
  groupId?: string;
  attrValue?: string;
  scopeLabel?: string;
  attrSource?: ParsedAttrSourceFilter;
}

export interface ParsedItemsListParams {
  profileId: string;
  datasetName?: string;
  datasetNames?: string[];
  category?: string;
  status?: ParsedStatusFilter;
  reviewStatus?: ParsedReviewStatusFilter;
  visualFilter?: ParsedVisualFilter;
  oovFilter?: ParsedOovFilter;
  attrCode?: string;
  groupId?: string;
  attrValue?: string;
  attrSource?: ParsedAttrSourceFilter;
  attrFilters?: Array<{
    attrCode: string;
    groupId?: string;
    attrValue?: string;
    attrSource?: ParsedAttrSourceFilter;
  }>;
  onlySameStyle?: boolean;
  sameStyleOf?: string;
  q?: string;
  limit?: number;
  offset?: number;
}

export function fetchParsedItemsFacets(profileId: string, signal?: AbortSignal): Promise<ParsedItemsFacets> {
  const params = new URLSearchParams();
  if (profileId) params.set("profileId", profileId);
  return apiJson<ParsedItemsFacets>(`/parsed-items/facets?${params.toString()}`, { signal });
}

export function fetchParsedItemAttrValues(
  args: {
    profileId: string;
    attrCode: string;
    q?: string;
    status?: "all" | "active" | "pending";
    limit?: number;
    offset?: number;
  },
  signal?: AbortSignal,
): Promise<ParsedItemAttrValuesResponse> {
  const params = new URLSearchParams({
    profileId: args.profileId,
    attrCode: args.attrCode,
    status: args.status ?? "all",
    limit: String(args.limit ?? 60),
    offset: String(args.offset ?? 0),
  });
  if (args.q && args.q.trim()) params.set("q", args.q.trim());
  return apiJson<ParsedItemAttrValuesResponse>(`/parsed-items/attr-values?${params.toString()}`, { signal });
}

export function fetchParsedItemsList(
  args: ParsedItemsListParams,
  signal?: AbortSignal,
): Promise<ParsedItemsListResponse> {
  const params = new URLSearchParams({
    profileId: args.profileId,
    limit: String(args.limit ?? 30),
    offset: String(args.offset ?? 0),
  });
  if (args.datasetNames && args.datasetNames.length > 0) {
    params.set("datasetNames", args.datasetNames.join(","));
  } else if (args.datasetName && args.datasetName !== "all") {
    params.set("datasetName", args.datasetName);
  }
  if (args.category && args.category !== "all") params.set("category", args.category);
  if (args.status && args.status !== "all") params.set("status", args.status);
  if (args.reviewStatus && args.reviewStatus !== "all") params.set("reviewStatus", args.reviewStatus);
  if (args.visualFilter && args.visualFilter !== "all") params.set("visualFilter", args.visualFilter);
  if (args.oovFilter && args.oovFilter !== "all") params.set("oovFilter", args.oovFilter);
  if (args.attrCode) params.set("attrCode", args.attrCode);
  if (args.groupId) params.set("groupId", args.groupId);
  if (args.attrValue) params.set("attrValue", args.attrValue);
  if (args.attrSource && args.attrSource !== "all") params.set("attrSource", args.attrSource);
  if (args.attrFilters && args.attrFilters.length > 0) {
    params.set("attrFilters", JSON.stringify(args.attrFilters));
  }
  if (args.onlySameStyle) params.set("onlySameStyle", "true");
  if (args.sameStyleOf) params.set("sameStyleOf", args.sameStyleOf);
  if (args.q && args.q.trim()) params.set("q", args.q.trim());
  return apiJson<ParsedItemsListResponse>(`/parsed-items?${params.toString()}`, { signal });
}

export function fetchParsedItemDetail(itemId: string, signal?: AbortSignal): Promise<ParsedItemDetail> {
  return apiJson<ParsedItemDetail>(`/parsed-items/${encodeURIComponent(itemId)}`, { signal });
}

export async function submitParsedItemReview(
  itemId: string,
  payload: {
    decision: "approve" | "flag_wrong_photo" | "flag_wrong_code" | "reopen";
    overrides?: Record<string, { value: string; choice: "stage1" | "stage2" | "manual"; label?: string }>;
    note?: string;
  },
): Promise<ParsedItemDetail> {
  return apiJson<ParsedItemDetail>(`/parsed-items/${encodeURIComponent(itemId)}/review`, {
    method: "POST",
    body: JSON.stringify({
      decision: payload.decision,
      overrides: payload.overrides || {},
      note: payload.note || "",
    }),
  });
}

export interface RawEmittedRecordResponse {
  record: {
    id: string;
    datasetName?: string | null;
    ruleName?: string | null;
    businessKey?: string | null;
    emittedAt?: string | null;
    payload?: Record<string, unknown>;
    [key: string]: unknown;
  };
}

export async function fetchRawSourceRecord(
  recordId: string,
  signal?: AbortSignal,
): Promise<RawEmittedRecordResponse> {
  const response = await csrfFetch(`/api/actuator/desktop/data/records/${encodeURIComponent(recordId)}`, {
    signal,
    credentials: "same-origin",
    cache: "no-store",
    redirect: "error",
  });
  const text = await response.text();
  let data: unknown = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    throw new Error(`读取原始记录失败（HTTP ${response.status}）`);
  }
  if (!response.ok) {
    const detail = (data as { detail?: unknown } | null)?.detail;
    const msg = typeof detail === "string" ? detail : `未找到原始记录（HTTP ${response.status}）`;
    throw new Error(msg);
  }
  return data as RawEmittedRecordResponse;
}
