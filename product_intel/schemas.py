"""Pydantic schemas and defaults for the Configurable Product Attribute Center."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel as PydanticModel, ConfigDict, Field, StrictInt


class BaseModel(PydanticModel):
    model_config = ConfigDict(extra="forbid")

ValueType = Literal["text", "enum", "numeric", "composite", "identifier"]
ImagePolicy = Literal["never", "on_missing", "on_ambiguous", "always"]
GroupingMode = Literal["none", "exact_dict", "dict_then_llm_full", "dict_then_recall_llm"]
ExtractionStrategy = Literal["standard_guided", "exact_code", "raw_only"]
StrictnessLevel = Literal["normal", "strict"]
NewGroupStatus = Literal["active", "pending"]
ModelTier = Literal["default", "advanced"]
GroupStatus = Literal["active", "pending", "merged"]
DiscoveryStatus = Literal["open", "adopted", "ignored"]
AttrStatus = Literal["ok", "missing", "ambiguous", "unit_suspect", "explicit_other"]

# Official WeMM-Ecom sampling profiles (from tencent/WeMM-Ecom-2B Best Practices)
WEMM_INSTRUCT_STRUCTURED_SAMPLING: dict[str, Any] = {
    "enable_thinking": False,
    "temperature": 0.7,
    "top_p": 0.8,
    "presence_penalty": 0.0,
    "top_k": 20,
    "min_p": 0.0,
    "repetition_penalty": 1.0,
}

WEMM_THINKING_OCR_SAMPLING: dict[str, Any] = {
    "enable_thinking": True,
    "temperature": 1.0,
    "top_p": 0.95,
    "presence_penalty": 2.0,
    "top_k": 20,
    "min_p": 0.0,
    "repetition_penalty": 1.05,
}

DEFAULT_MODEL_SETTINGS: dict[str, Any] = {
    "defaultModel": {
        "baseUrl": "http://127.0.0.1:8000/v1",
        "apiKey": "",
        "model": "tencent/WeMM-Ecom-2B",
        "maxCompletionTokens": 4096,
        "enablePrefixCacheOrdering": True,
        "timeoutSeconds": 90.0,
        "samplingOverride": {},
    },
    "advancedModel": {
        "enabled": False,
        "baseUrl": "",
        "apiKey": "",
        "model": "",
        "enableThinking": True,
        "maxCompletionTokens": 8192,
        "timeoutSeconds": 120.0,
        "samplingOverride": {},
    },
    "embeddingModel": {
        "enabled": False,
        "baseUrl": "",
        "apiKey": "",
        "model": "tencent/WeMM-Embedding",
        "dimensions": 512,
        "timeoutSeconds": 45.0,
    },
    "imageBudget": {
        "maxImages": 4,
        "minPixels": 64 * 28 * 28,          # 50,176 px (64 visual tokens @ 28x28)
        "standardMaxPixels": 256 * 28 * 28, # 200,704 px (low token cap for color/style)
        "ocrMaxPixels": 1280 * 28 * 28,     # 1,003,520 px (1280 visual tokens for OCR)
        "format": "PNG",
        "jpegQuality": 90,
        "useThinkingForOcr": True,
    },
}


class ModelEndpointPatch(BaseModel):
    baseUrl: str | None = None
    apiKey: str | None = None
    clearApiKey: bool = False
    model: str | None = None
    maxCompletionTokens: int | None = Field(default=None, ge=256, le=65536)
    enablePrefixCacheOrdering: bool | None = None
    enableThinking: bool | None = None
    enabled: bool | None = None
    dimensions: int | None = Field(default=None, ge=64, le=2048)
    timeoutSeconds: float | None = Field(default=None, ge=5.0, le=600.0)
    samplingOverride: dict[str, Any] | None = None


class ImageBudgetPatch(BaseModel):
    maxImages: int | None = Field(default=None, ge=1, le=16)
    minPixels: int | None = Field(default=None, ge=1024, le=4_000_000)
    standardMaxPixels: int | None = Field(default=None, ge=10_000, le=4_000_000)
    ocrMaxPixels: int | None = Field(default=None, ge=10_000, le=8_000_000)
    format: Literal["PNG", "JPEG"] | None = None
    jpegQuality: int | None = Field(default=None, ge=50, le=100)
    useThinkingForOcr: bool | None = None


class ModelSettingsUpdateRequest(BaseModel):
    defaultModel: ModelEndpointPatch | None = None
    advancedModel: ModelEndpointPatch | None = None
    embeddingModel: ModelEndpointPatch | None = None
    imageBudget: ImageBudgetPatch | None = None
    engineMode: Literal["v2", "v3", "v4"] | None = None
    disableCpuRules: bool | None = None
    singlePassVlm: bool | None = None
    singlePassAuditMode: Literal["strict", "fast"] | None = None
    imageMaxEdgePx: int | None = Field(default=None, ge=256, le=2048)


class ModelSettingsTestRequest(BaseModel):
    target: Literal["default", "advanced", "embedding"] = "default"
    override: ModelEndpointPatch | None = None


class ProfileCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    description: str = ""
    parentProfileId: str | None = None
    discoverUndiscovered: bool = True
    ignoredDiscoveryKeys: list[str] = Field(default_factory=list)


class ProfileUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=160)
    description: str | None = None
    parentProfileId: str | None = None
    clearParentProfile: bool = False
    discoverUndiscovered: bool | None = None
    ignoredDiscoveryKeys: list[str] | None = None


class TreeNodeCreateRequest(BaseModel):
    parentNodeId: str | None = None
    name: str = Field(default="", max_length=160)
    routeAttrCode: str = Field(min_length=1, max_length=80)
    routeGroupId: str | None = None
    newGroupCanonicalName: str | None = Field(default=None, max_length=200)
    routeScopeKey: str = ""
    disabledAttrCodes: list[str] = Field(default_factory=list)
    sortOrder: int = 0
    enabled: bool = True


class TreeNodeUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=160)
    routeAttrCode: str | None = Field(default=None, max_length=80)
    routeGroupId: str | None = None
    disabledAttrCodes: list[str] | None = None
    sortOrder: int | None = None
    enabled: bool | None = None


class AttributeUpsertRequest(BaseModel):
    id: str | None = None
    nodeId: str | None = None
    code: str = Field(min_length=1, max_length=80)
    label: str = Field(min_length=1, max_length=120)
    description: str = ""
    extractionHint: str = ""
    required: bool = False
    multiValue: bool = False
    enabled: bool = True
    sortOrder: int = 0
    valueType: ValueType = "text"
    parseConfig: dict[str, Any] = Field(default_factory=dict)
    imagePolicy: ImagePolicy = "never"
    imageConfig: dict[str, Any] = Field(default_factory=dict)
    extractionStrategy: ExtractionStrategy | None = None
    maxGroupsPerCall: int | None = Field(default=None, ge=5, le=200)
    autoAliasEnabled: bool | None = None
    autoAliasMaxLen: int | None = Field(default=None, ge=1, le=200)
    scopeAttrCodes: list[str] | None = None
    sourceFieldHints: list[str] | None = None
    groupingMode: GroupingMode | None = None
    groupingConfig: dict[str, Any] = Field(default_factory=dict)


class AttributeUpdateRequest(BaseModel):
    nodeId: str | None = None
    code: str | None = Field(default=None, min_length=1, max_length=80)
    label: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = None
    extractionHint: str | None = None
    required: bool | None = None
    multiValue: bool | None = None
    enabled: bool | None = None
    sortOrder: int | None = None
    valueType: ValueType | None = None
    parseConfig: dict[str, Any] | None = None
    imagePolicy: ImagePolicy | None = None
    imageConfig: dict[str, Any] | None = None
    extractionStrategy: ExtractionStrategy | None = None
    maxGroupsPerCall: int | None = Field(default=None, ge=5, le=200)
    autoAliasEnabled: bool | None = None
    autoAliasMaxLen: int | None = Field(default=None, ge=1, le=200)
    scopeAttrCodes: list[str] | None = None
    sourceFieldHints: list[str] | None = None
    groupingMode: GroupingMode | None = None
    groupingConfig: dict[str, Any] | None = None


class GroupCreateRequest(BaseModel):
    profileId: str = Field(min_length=1)
    attrCode: str = Field(min_length=1, max_length=80)
    scopeKey: str = ""
    groupCode: str | None = None
    canonicalName: str = Field(min_length=1, max_length=200)
    status: Literal["active", "pending"] = "active"
    aliases: list[str] = Field(default_factory=list)


class GroupUpdateRequest(BaseModel):
    canonicalName: str | None = Field(default=None, min_length=1, max_length=200)
    groupCode: str | None = Field(default=None, min_length=1, max_length=120)
    status: Literal["active", "pending"] | None = None


class GroupMergeRequest(BaseModel):
    sourceGroupId: str | None = None
    sourceGroupIds: list[str] = Field(default_factory=list)
    targetGroupId: str = Field(min_length=1)


class GroupBatchDeleteRequest(BaseModel):
    groupIds: list[str] = Field(min_length=1, max_length=2000)


class AliasCreateRequest(BaseModel):
    rawAlias: str = Field(min_length=1, max_length=240)
    source: str = "manual"


class DiscoveryAdoptRequest(BaseModel):
    nodeId: str | None = None
    code: str | None = None
    label: str | None = None
    description: str = ""
    extractionHint: str = ""
    required: bool = False
    multiValue: bool = False
    enabled: bool = True
    sortOrder: int = 100
    valueType: ValueType = "text"
    parseConfig: dict[str, Any] = Field(default_factory=dict)
    imagePolicy: ImagePolicy = "never"
    imageConfig: dict[str, Any] = Field(default_factory=dict)
    extractionStrategy: ExtractionStrategy | None = None
    maxGroupsPerCall: int | None = Field(default=None, ge=5, le=200)
    autoAliasEnabled: bool | None = None
    autoAliasMaxLen: int | None = Field(default=None, ge=1, le=200)
    scopeAttrCodes: list[str] | None = None
    sourceFieldHints: list[str] | None = None
    groupingMode: GroupingMode | None = None
    groupingConfig: dict[str, Any] = Field(default_factory=dict)


class BatchRunItemInput(BaseModel):
    ruleId: str | None = None
    cacheRefs: list[dict[str, Any]] = Field(default_factory=list)
    expectedImageSha256ByIndex: dict[str, str] | None = None
    recordId: str | None = None
    sourceDataset: str | None = None
    text: str = ""
    item: dict[str, Any] | None = None
    images: list[str] = Field(default_factory=list)


class RunBatchRequest(BaseModel):
    useImages: bool = True
    engine: Literal["auto", "v3", "v4"] = "auto"
    bypassCache: bool = False
    profileId: str = Field(min_length=1)
    items: list[BatchRunItemInput] = Field(min_length=1, max_length=2000)
    concurrency: int = Field(default=16, ge=1, le=64)
    persistResult: bool = True
    useSecondary: bool = True


class RunSingleRequest(BaseModel):
    useImages: bool = True
    profileId: str = Field(min_length=1)
    cacheRefs: list[dict[str, Any]] = Field(default_factory=list)
    text: str = ""
    item: dict[str, Any] | None = None
    images: list[str] = Field(default_factory=list)
    persistResult: bool = True
    bypassCache: bool = False
    sourceDataset: str | None = None
    sourceRecordId: str | None = None
    ruleId: str | None = None
    expectedImageSha256ByIndex: dict[str, str] | None = None
    engine: Literal["auto", "v2", "v3", "v4"] = "auto"


class DatasetBindingUpsertRequest(BaseModel):
    datasetName: str = Field(min_length=1, max_length=180)
    ruleId: str | None = None
    profileId: str = Field(min_length=1)
    textFields: list[str] = Field(default_factory=list)
    imageFields: list[str] = Field(default_factory=list)
    autoTrigger: bool = False
    enabled: bool = True


class DatasetBindingUpdateRequest(BaseModel):
    datasetName: str | None = None
    ruleId: str | None = None
    profileId: str | None = None
    textFields: list[str] | None = None
    imageFields: list[str] | None = None
    autoTrigger: bool | None = None
    enabled: bool | None = None


RecordFilterOp = Literal["eq", "in", "ne", "not_in"]


class RecordFilterClause(BaseModel):
    field: str = Field(min_length=1)
    op: RecordFilterOp
    values: list[str] = Field(default_factory=list)


class ResumeJobRequest(BaseModel):
    waitForCompletion: bool = False


class BatchRunDatasetRequest(BaseModel):
    useImages: bool = True
    engine: Literal["auto", "v2", "v3", "v4"] = "auto"
    concurrency: int = Field(default=16, ge=1, le=64)
    profileId: str = Field(min_length=1)
    datasetName: str = Field(min_length=1)
    ruleId: str | None = None
    textFields: list[str] = Field(default_factory=list)
    imageFields: list[str] = Field(default_factory=list)
    recordFilter: list[RecordFilterClause] | None = None
    limit: int = Field(default=200, ge=0, le=1000000)
    offset: int = Field(default=0, ge=0)
    afterEmittedAt: str | None = None
    afterRecordId: str | None = None
    afterRecordIndex: int | None = None
    bypassCache: bool = False
    waitForCompletion: bool = False
    triggerSource: str = "manual"


class ReviewBatchRequest(BaseModel):
    profileId: str = Field(min_length=1)
    candidateIds: list[str] = Field(min_length=1, max_length=500)
    expectedRowVersions: dict[str, StrictInt]
    baseReleaseId: str | None = None
    reason: str = Field(default="", max_length=1000)
    idempotencyKey: str = Field(min_length=1, max_length=160)


class ReviewDecisionBatchRequest(ReviewBatchRequest):
    action: Literal["approve", "reject", "assign"]
    targetConceptId: str | None = None
    ruleKind: Literal["official", "synonym", "nickname"] | None = None
    applicableCategories: list[str] = Field(default_factory=list)
    allowedFields: list[str] = Field(default_factory=list)


class ReviewConceptRequest(ReviewBatchRequest):
    attrCode: str = Field(min_length=1)
    canonicalName: str = Field(min_length=1)
    brandScope: str = ""
    applicableCategories: list[str] = Field(min_length=1)
    allowedFields: list[str] = Field(default_factory=list)
    reason: str = Field(min_length=1, max_length=1000)
    baseReleaseId: str | None


class ReviewReleasePreviewRequest(BaseModel):
    profileId: str = Field(min_length=1)
    mode: Literal["publish", "rollback"]
    baseReleaseId: str | None
    targetReleaseId: str | None = None
    candidateIds: list[str] | None = None
    exactPreviewMaxItems: int = Field(default=20000, ge=1, le=20000)


class ReviewReleaseRollbackRequest(BaseModel):
    profileId: str = Field(min_length=1)
    baseReleaseId: str | None
    previewFingerprint: str = Field(min_length=1)
    idempotencyKey: str = Field(min_length=1, max_length=160)
    reason: str = Field(default="", max_length=1000)
    asyncExecution: bool = True
    maxChunkSize: int = Field(default=32, ge=1, le=32)


class ReviewReleasePublishRequest(ReviewReleaseRollbackRequest):
    releaseId: str | None = None
    candidateIds: list[str] | None = None
