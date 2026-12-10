export type PiValueType = "text" | "enum" | "numeric" | "composite" | "identifier";
export type PiImagePolicy = "never" | "on_missing" | "on_ambiguous" | "always";
export type PiGroupingMode = "none" | "exact_dict" | "dict_then_llm_full" | "dict_then_recall_llm";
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
  defaultModel: PiModelEndpointConfig;
  advancedModel: PiModelEndpointConfig;
  embeddingModel: PiModelEndpointConfig;
  imageBudget: PiImageBudgetConfig;
  updatedAt?: string | null;
}

export interface PiAttributeDef {
  id: string;
  profileId: string;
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
  groupingMode: PiGroupingMode;
  groupingConfig: Record<string, any>;
  inherited?: boolean;
  createdAt?: string;
  updatedAt?: string;
}

export interface PiProfile {
  id: string;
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
  createdAt: string;
}

export interface PiGroup {
  id: string;
  profileId: string;
  attrCode: string;
  scopeKey: string;
  groupCode: string;
  canonicalName: string;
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
  label: string;
  valueType: PiValueType;
  rawValue: unknown;
  normalizedValue: unknown;
  parsedValue: unknown;
  evidence: string;
  confidence: number;
  source: "text" | "image";
  status: "ok" | "missing" | "ambiguous" | "unit_suspect";
  warning?: string | null;
}

export interface PiDiscoveredItem {
  suggestedCode: string;
  suggestedLabel: string;
  rawValue: unknown;
  evidence: string;
  source: string;
  reason: string;
}

export interface PiSingleRunResult {
  itemId: string | null;
  profileId: string;
  profileVersion: number;
  cacheHit: boolean;
  contentHash: string;
  attributes: Record<string, PiExtractedAttr>;
  groups: Record<string, any>;
  discoveredAttributes: PiDiscoveredItem[];
  trace: {
    cacheHit?: boolean;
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
    step3Grouping?: Record<string, any>;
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
  status: "queued" | "running" | "completed" | "failed";
  total: number;
  processed: number;
  succeeded: number;
  failed: number;
  cacheHitCount: number;
  imageTriggeredCount: number;
  dictHitCount: number;
  llmGroupCalls: number;
  newGroupsCreated: number;
  discoveriesFound: number;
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
