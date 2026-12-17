export type PiValueType = "text" | "enum" | "numeric" | "composite" | "identifier";
export type PiImagePolicy = "never" | "on_missing" | "on_ambiguous" | "always";
export type PiGroupingMode = "none" | "exact_dict" | "dict_then_llm_full" | "dict_then_recall_llm";
export type PiExtractionStrategy = "standard_guided" | "exact_code" | "raw_only";
export type PiStrictness = "normal" | "strict";
export type PiNewGroupStatus = "active" | "pending";
export type PiModelTier = "default" | "advanced";

export interface PiModelEndpointConfig {
  baseUrl: string;
  apiKey?: string;
  hasApiKey?: boolean;
  apiKeyMasked?: string;
  model: string;
  maxCompletionTokens?: number;
  enablePrefixCacheOrdering?: boolean;
  enableThinking?: boolean;
  enabled?: boolean;
  dimensions?: number | null;
  timeoutSeconds?: number;
  samplingOverride?: Record<string, unknown>;
}

export interface PiImageBudgetConfig {
  maxImages: number;
  minPixels: number;
  standardMaxPixels: number;
  ocrMaxPixels: number;
  format: "PNG" | "JPEG";
  jpegQuality: number;
  useThinkingForOcr: boolean;
}

export interface PiModelSettings {
  engineMode?: "v2" | "v3" | "v4";
  defaultModel: PiModelEndpointConfig;
  advancedModel: PiModelEndpointConfig;
  embeddingModel: PiModelEndpointConfig;
  imageBudget: PiImageBudgetConfig;
  updatedAt?: string | null;
}

export interface PiAttributeDef {
  id: string;
  profileId: string;
  nodeId?: string | null;
  code: string;
  label: string;
  description: string;
  extractionHint: string;
  required: boolean;
  multiValue: boolean;
  enabled: boolean;
  sortOrder: number;
  valueType: PiValueType;
  parseConfig: Record<string, any>;
  imagePolicy: PiImagePolicy;
  imageConfig: Record<string, any>;
  extractionStrategy?: PiExtractionStrategy;
  maxGroupsPerCall?: number;
  autoAliasEnabled?: boolean;
  autoAliasMaxLen?: number;
  scopeAttrCodes?: string[];
  sourceFieldHints?: string[];
  groupingMode: PiGroupingMode;
  groupingConfig: Record<string, any>;
  inherited?: boolean;
  overridesAncestor?: boolean;
  sourceNodeId?: string;
  sourceNodeName?: string;
  disabledByThisNode?: boolean;
  disabledByAncestor?: boolean;
  overriddenByThisNode?: boolean;
  createdAt?: string;
  updatedAt?: string;
}

export interface PiTreePathHop {
  nodeId: string;
  name: string;
  depth: number;
}

export interface PiTreeNode {
  id: string;
  profileId: string;
  parentNodeId: string | null;
  name: string;
  depth: number;
  routeAttrCode: string;
  routeAttrLabel: string;
  routeGroupId: string | null;
  rawRouteGroupId?: string | null;
  routeGroupCode: string | null;
  routeCanonicalName: string | null;
  routeGroupStatus: string | null;
  disabledAttrCodes: string[];
  effectiveDisabledAttrCodes: string[];
  sortOrder: number;
  enabled: boolean;
  path: PiTreePathHop[];
  attributes: PiAttributeDef[];
  ownAttributeCount: number;
  inheritedAttributes: PiAttributeDef[];
  children: PiTreeNode[];
  createdAt: string;
  updatedAt: string;
}

export interface PiProfileTree {
  profileId: string;
  profileName: string;
  profileVersion: number;
  root: PiTreeNode;
  nodes: Array<Omit<PiTreeNode, "children">>;
  totalNodes: number;
  maxDepth: number;
}

export interface PiProfile {
  activeReleaseId?: string | null;
  maintenanceJobId?: string | null;
  id: string;
  rootNodeId?: string | null;
  name: string;
  description: string;
  parentProfileId: string | null;
  discoverUndiscovered: boolean;
  ignoredDiscoveryKeys: string[];
  version: number;
  createdAt: string;
  updatedAt: string;
  stats: {
    ownAttributeCount: number;
    nodeCount?: number;
    groupCount: number;
    pendingGroupCount: number;
    openDiscoveryCount: number;
    itemCount: number;
  };
  attributes?: PiAttributeDef[];
  effectiveAttributes?: PiAttributeDef[];
}

export interface PiAlias {
  id: string;
  groupId: string;
  rawAlias: string;
  normalizedAlias: string;
  source: string;
  hitCount: number;
  lastHitAt?: string | null;
  createdAt: string;
}

export interface PiGroup {
  id: string;
  profileId: string;
  attrCode: string;
  scopeKey: string;
  groupCode: string;
  canonicalName: string;
  isProfileConcept?: boolean;
  status: "active" | "pending" | "merged";
  mergedIntoGroupId: string | null;
  mergedIntoGroupCode?: string | null;
  version: number;
  hasEmbedding: boolean;
  createdAt: string;
  updatedAt: string;
  aliases?: PiAlias[];
}

export interface PiDiscoveryEvidence {
  rawValue: string;
  evidence: string;
  source: string;
  reason: string;
}

export interface PiDiscovery {
  id: string;
  profileId: string;
  suggestedCode: string;
  suggestedLabel: string;
  occurrenceCount: number;
  sampleValues: string[];
  sampleEvidences: PiDiscoveryEvidence[];
  status: "open" | "adopted" | "ignored";
  adoptedAttrCode: string | null;
  firstSeenAt: string;
  lastSeenAt: string;
}

export interface PiExtractedAttr {
  code: string;
  label?: string;
  valueType?: PiValueType;
  rawValue?: unknown;
  value?: unknown;
  values?: unknown[];
  normalizedValue?: unknown;
  parsedValue?: unknown;
  evidence?: string;
  span?: string;
  sourceField?: string;
  conceptId?: string | null;
  abstainReason?: string | null;
  m2RuleFilled?: boolean;
  m2RuleId?: string | null;
  m2RuleKind?: string | null;
  m2Source?: string | null;
  confidence?: number;
  source: "text" | "image" | "source_field" | string;
  status: "ok" | "missing" | "ambiguous" | "unit_suspect" | "unverifiable" | string;
  warning?: string | null;
}

export interface PiMatchedNodeHop {
  nodeId: string;
  nodeName?: string;
  name?: string;
  depth: number;
  routeAttrCode?: string | null;
  routeGroupId?: string | null;
  routeCanonicalName?: string | null;
  routeGroupName?: string | null;
  terminal?: boolean;
  matchedVia?: string;
}

export interface PiAttrRunTrace {
  nodeId?: string;
  nodeName?: string;
  depth?: number;
  strategy?: PiExtractionStrategy;
  path: string;
  scopeKey?: string;
  groupId?: string | null;
  groupCode?: string | null;
  canonicalName?: string | null;
  chunkCount?: number;
  candidateGroupCount?: number;
  tieBreakerCalled?: boolean;
  autoAliasAdded?: boolean;
  autoAliasTerm?: string | null;
  sourceField?: string | null;
  imageSupplemented?: boolean;
  llmCalled?: boolean;
  llmCallCount?: number;
  created?: boolean;
  confidence?: number;
  latencyMs?: number;
  candidatesCount?: number;
  disabledByNodeId?: string;
  depthLimitReached?: boolean;
}

export interface PiDiscoveredItem {
  suggestedCode: string;
  suggestedLabel: string;
  rawValue: unknown;
  evidence: string;
  source: string;
  reason: string;
}

export interface PiV4CallStats {
  calls9bText?: number;
  calls9bVisual?: number;
  calls4b?: number;
  calls4bText?: number;
  calls4bImage?: number;
}

export interface PiV4VisualSlotTrace {
  part?: string;
  eligible?: boolean;
  reason?: string;
  accepted?: boolean;
  visualReason?: string;
  applied?: boolean;
  projectionReason?: string;
  candidate?: string | null;
  supportedValue?: string | null;
  conceptId?: string | null;
  evidence?: Record<string, any>;
  answer?: Record<string, any>;
}

export interface PiV4VisualTrace {
  version?: number;
  stage?: string;
  subject?: string;
  eligibleCodes?: string[];
  slots?: Record<string, PiV4VisualSlotTrace>;
  image?: Record<string, any>;
  errorType?: string;
}

export interface PiV4OovEvidence {
  attrCode: string;
  rawValue?: string;
  normalizedSurface?: string;
  sourceField?: string;
  span?: string;
  missReason?: string;
}

export interface PiSingleRunResult {
  itemId?: string | null;
  recordId?: string | null;
  jobId?: string | null;
  profileId?: string;
  profileVersion?: number;
  status?: string;
  category?: string;
  canonicalBrand?: string | null;
  m2ReleaseId?: string | null;
  m2ReleaseDigest?: string | null;
  m2RuleFilledAttrs?: string[];
  latencyMs?: number;
  calls?: PiV4CallStats;
  oovEvidences?: PiV4OovEvidence[];
  cacheHit?: boolean;
  contentHash?: string;
  matchedNodePath?: PiMatchedNodeHop[];
  attributes: Record<string, PiExtractedAttr>;
  groups: Record<string, any>;
  discoveredAttributes?: PiDiscoveredItem[];
  trace: {
    engine?: string;
    cacheHit?: boolean;
    matchedNodePath?: PiMatchedNodeHop[];
    totalLlmCalls?: number;
    totalLatencyMs?: number;
    calls?: PiV4CallStats;
    profileDigests?: Record<string, string>;
    route?: {
      status?: string;
      category?: string;
      method?: string;
      reason?: string;
      calls4b?: number;
      calls4bText?: number;
      calls4bImage?: number;
      trace?: Record<string, any>;
    };
    extract?: {
      terminal?: boolean;
      branchMatched?: boolean;
      structuredLocked?: string[];
      structuredCandidates?: string[];
      unconsumedText?: string;
      llm9b?: Record<string, any> | null;
      auditWarnings?: string[];
      visualEvidence?: Record<string, any>;
    };
    visual?: PiV4VisualTrace;
    visualLatencyMs?: number;
    visualModel?: Record<string, any>;
    failedStep?: string | null;
    errorType?: string | null;
    errorMessage?: string | null;
    step1Text?: Record<string, any>;
    step2Image?: {
      triggered: boolean;
      reason: string;
      triggeredAttrCodes: string[];
      budgetMode: string | null;
      imageCount: number;
      processedImages?: Array<{
        index: number;
        originalSize: number[];
        processedSize: number[];
        pixelArea: number;
        budgetMode: string;
      }>;
      imageErrors?: Array<{ index: number; ref: string; error: string }>;
      filledAttrCodes: string[];
      model?: string | null;
      thinkingMode?: boolean;
      latencyMs?: number;
    };
    step3Grouping?: Record<string, PiAttrRunTrace>;
    attributes?: Record<string, PiAttrRunTrace>;
  };
}

export interface PiDatasetBinding {
  id: string;
  datasetName: string;
  ruleId: string | null;
  profileId: string;
  textFields: string[];
  imageFields: string[];
  autoTrigger: boolean;
  enabled: boolean;
  createdAt: string;
  updatedAt: string;
}

export interface PiJob {
  id: string;
  profileId: string;
  datasetName: string;
  ruleId: string | null;
  bindingId: string | null;
  triggerSource: string;
  v4Kind?: "backfill" | "catchup" | "scan" | "manifest" | string | null;
  nextJobId?: string | null;
  resumedFrom?: string | null;
  waitingMaintenance?: boolean;
  status: "queued" | "running" | "paused" | "completed" | "failed" | "stopped" | "cancelled";
  total: number;
  processed: number;
  succeeded: number;
  failed: number;
  skippedCount?: number;
  cacheHitCount: number;
  imageTriggeredCount: number;
  dictHitCount: number;
  llmGroupCalls: number;
  newGroupsCreated: number;
  discoveriesFound: number;
  resumeCursor?: Record<string, any> | null;
  jobParams?: Record<string, any> | null;
  cancelRequested?: boolean;
  errorMessage: string | null;
  startedAt: string | null;
  finishedAt: string | null;
  createdAt: string;
}

export interface PiDatasetOption {
  datasetName: string;
  ruleId?: string;
  count?: number;
}

export interface PiDatasetFieldsResponse {
  datasetName: string;
  fields: string[];
  imageFieldSuggestions: string[];
  sampleCount: number;
  totalRecords: number;
}
