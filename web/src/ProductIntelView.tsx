import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Modal, Switch } from "@arco-design/web-react";
import {
  AlertTriangle,
  ArrowRight,
  Ban,
  Check,
  CheckCircle2,
  ClipboardCheck,
  ChevronDown,
  ChevronRight,
  Copy,
  GitBranch,
  GitMerge,
  Image as ImageIcon,
  Layers,
  Loader2,
  Pencil,
  Play,
  Plus,
  RefreshCw,
  RotateCcw,
  ScanSearch,
  Search,
  Settings2,
  Sparkles,
  Star,
  Tag,
  Trash2,
  Wand2,
  X,
} from "lucide-react";
import { StudioButton } from "@/components/ui/StudioButton";
import { StudioPagination } from "@/components/ui/StudioPagination";
import { StudioSelect } from "@/components/ui/StudioSelect";
import { DesktopPageHeading } from "./DesktopPageHeading";
import { ProductIntelParsedItemsView } from "./ProductIntelParsedItemsView";
import { ProductIntelReviewView } from "./ProductIntelReviewView";
import { ProductIntelV5CatalogView } from "./ProductIntelV5CatalogView";
import { ProductIntelV5AttrLibraryView } from "./ProductIntelV5AttrLibraryView";
import { useReviewSession } from "./useReviewSession";
import { apiJson } from "./productIntelApiClient";
import {
  JOB_STATUS_LABELS,
  V4_ATTR_CATEGORY_OPTIONS,
  V4_VISUAL_FILTER_OPTIONS,
  attrToV4Draft,
  buildV4AttrPayload,
  canRestoreInheritedVisualAttr,
  canResumeJob,
  classifyV4Attribute,
  createEmptyV4AttrDraft,
  detectV4Profile,
  findV4AttrDependents,
  formatJobTriggerLabel,
  formatV4AttrDependentsError,
  formatV4AttrSource,
  formatV4RouteMethod,
  formatV4VisualReason,
  formatV4VisualStage,
  formatVisualPart,
  isV4Job,
  isV4RouteAttr,
  isV4SingleRunResult,
  resolveV4VisualPolicy,
  shortDigest,
  type V4AttrFormDraft,
} from "./productIntelV4";
import { ProductIntelAttrDrawer, formatScopeText } from "./ProductIntelAttrDrawer";
import { ProductIntelV4AttrModal } from "./ProductIntelV4AttrModal";
import type { OperationNotice } from "./DesktopNotice";
import type {
  PiAlias,
  PiAttributeDef,
  PiDatasetBinding,
  PiDatasetFieldsResponse,
  PiDatasetOption,
  PiDiscovery,
  PiExtractionStrategy,
  PiGroup,
  PiImagePolicy,
  PiJob,
  PiModelSettings,
  PiModelTier,
  PiNewGroupStatus,
  PiProfile,
  PiProfileTree,
  PiSingleRunResult,
  PiTreeNode,
  PiValueType,
} from "./productIntelTypes";

type PiSubTab = "catalog" | "attrlib" | "profiles" | "items" | "groups" | "review" | "discoveries" | "debug";

const VALUE_TYPE_LABELS: Record<PiValueType, string> = {
  text: "文本",
  enum: "枚举",
  numeric: "数值",
  composite: "复合拆分",
  identifier: "标识编码",
};

const IMAGE_POLICY_LABELS: Record<PiImagePolicy, string> = {
  never: "不看图",
  on_missing: "缺失时补抽",
  on_ambiguous: "缺失或存疑时补抽",
  always: "始终看图",
};

const STRATEGY_LABELS: Record<PiExtractionStrategy, string> = {
  standard_guided: "标准词分批比对",
  exact_code: "精确编码匹配",
  raw_only: "数值与纯文本不归组",
};

const STRATEGY_SHORT_LABELS: Record<PiExtractionStrategy, string> = {
  standard_guided: "标准词分批",
  exact_code: "精确编码",
  raw_only: "数值/纯文本",
};

const STRATEGY_CARDS: Array<{ id: PiExtractionStrategy; title: string; desc: string }> = [
  {
    id: "standard_guided",
    title: "标准词分批比对",
    desc: "仅标准词入提示词，分批全扫并自动沉淀干净近义词。",
  },
  {
    id: "exact_code",
    title: "精确编码匹配",
    desc: "清洗空格与连字符后精确查词典，不模糊合并型号。",
  },
  {
    id: "raw_only",
    title: "数值与纯文本不归组",
    desc: "提取后执行单位换算或复合拆分，不建立属性组。",
  },
];

const PATH_LABELS: Record<string, string> = {
  skipped: "跳过",
  dict_hit: "词典直出",
  dict_recheck_hit: "词典复查命中",
  cache_hit: "缓存命中",
  standard_guided: "2B 分批命中",
  standard_guided_tiebreak: "2B 冲突终审命中",
  raw_only: "直出解析",
  missing: "未提及",
  llm_full: "全量模型匹配",
  llm_recall: "召回模型匹配",
  created_active: "新建生效组",
  created_pending: "新建待审组",
};

const ATTR_STATUS_LABELS: Record<string, string> = {
  ok: "已提取",
  missing: "未提取",
  unverifiable: "存疑弃权",
  abstain: "已弃权",
  unit_suspect: "单位存疑",
  ambiguous: "待确认",
  fallback: "回退值",
  error: "异常",
};

function formatPiCount(value: number | null | undefined): string {
  const safe = typeof value === "number" && Number.isFinite(value) ? value : 0;
  try {
    return new Intl.NumberFormat("zh-CN").format(safe);
  } catch {
    return String(safe);
  }
}

function resolveAttrStrategy(attr: PiAttributeDef): PiExtractionStrategy {
  if (
    attr.extractionStrategy === "standard_guided" ||
    attr.extractionStrategy === "exact_code" ||
    attr.extractionStrategy === "raw_only"
  ) {
    return attr.extractionStrategy;
  }
  if (attr.groupingMode === "exact_dict") return "exact_code";
  if (attr.groupingMode === "none") return "raw_only";
  return "standard_guided";
}

function findTreeNodeById(root: PiTreeNode | null | undefined, nodeId: string): PiTreeNode | null {
  if (!root || !nodeId) return null;
  if (root.id === nodeId) return root;
  for (const child of root.children || []) {
    const found = findTreeNodeById(child, nodeId);
    if (found) return found;
  }
  return null;
}

function countSubtreeStats(node: PiTreeNode): { nodeCount: number; attrCount: number } {
  let nodeCount = 1;
  let attrCount = node.ownAttributeCount ?? (node.attributes?.length || 0);
  for (const child of node.children || []) {
    const sub = countSubtreeStats(child);
    nodeCount += sub.nodeCount;
    attrCount += sub.attrCount;
  }
  return { nodeCount, attrCount };
}

function collectAllNodeIds(node: PiTreeNode | null | undefined): string[] {
  if (!node) return [];
  const out = [node.id];
  for (const c of node.children || []) {
    out.push(...collectAllNodeIds(c));
  }
  return out;
}

function formatHopVia(via?: string, chunkCount?: number): string {
  if (!via || via === "root") return "";
  if (via === "dict_hit") return "词典直出";
  if (via === "dict_recheck_hit") return "词典复查";
  if (via === "standard_guided_tiebreak") return "2B·终审命中";
  if (via === "standard_guided") return chunkCount ? `2B·${chunkCount}批命中` : "2B·命中";
  if (via === "created_active" || via === "created_pending") return "新建组命中";
  return PATH_LABELS[via] || via;
}

interface SubFieldDraft {
  key: string;
  label: string;
  valueType: "numeric" | "text";
  minValue: string;
  maxValue: string;
}

interface AttrFormDraft {
  original?: PiAttributeDef;
  id?: string;
  nodeId?: string;
  adoptDiscoveryId?: string;
  isOverride?: boolean;
  code: string;
  label: string;
  description: string;
  extractionHint: string;
  required: boolean;
  multiValue: boolean;
  enabled: boolean;
  sortOrder: number;
  valueType: PiValueType;
  // parseConfig fields
  targetUnit: string;
  unitConversionsText: string;
  minValue: string;
  maxValue: string;
  allowedValuesText: string;
  stripSpaces: boolean;
  stripPunctuation: boolean;
  uppercase: boolean;
  regexPattern: string;
  subFields: SubFieldDraft[];
  // imageConfig
  imagePolicy: PiImagePolicy;
  visualHint: string;
  requiresOcr: boolean;
  minConfidence: string;
  // v2 extraction strategy fields
  extractionStrategy: PiExtractionStrategy;
  maxGroupsPerCall: number;
  autoAliasEnabled: boolean;
  autoAliasMaxLen: number;
  scopeAttrCodes: string[];
  sourceFieldHints: string[];
  newGroupStatus: PiNewGroupStatus;
  modelTier: PiModelTier;
}

function emptyAttrDraft(nodeId?: string): AttrFormDraft {
  return {
    nodeId,
    code: "",
    label: "",
    description: "",
    extractionHint: "",
    required: false,
    multiValue: false,
    enabled: true,
    sortOrder: 10,
    valueType: "enum",
    targetUnit: "",
    unitConversionsText: "",
    minValue: "",
    maxValue: "",
    allowedValuesText: "",
    stripSpaces: true,
    stripPunctuation: false,
    uppercase: true,
    regexPattern: "",
    subFields: [
      { key: "length", label: "长", valueType: "numeric", minValue: "", maxValue: "" },
      { key: "width", label: "宽", valueType: "numeric", minValue: "", maxValue: "" },
      { key: "height", label: "高", valueType: "numeric", minValue: "", maxValue: "" },
    ],
    imagePolicy: "never",
    visualHint: "",
    requiresOcr: false,
    minConfidence: "0.6",
    extractionStrategy: "standard_guided",
    maxGroupsPerCall: 40,
    autoAliasEnabled: true,
    autoAliasMaxLen: 20,
    scopeAttrCodes: [],
    sourceFieldHints: [],
    newGroupStatus: "active",
    modelTier: "default",
  };
}

function attrToDraft(attr: PiAttributeDef, overrideNodeId?: string): AttrFormDraft {
  const pc = attr.parseConfig || {};
  const ic = attr.imageConfig || {};
  const gc = attr.groupingConfig || {};
  const subFields: SubFieldDraft[] =
    Array.isArray(pc.subFields) && pc.subFields.length > 0
      ? pc.subFields.map((s: any) => ({
          key: String(s.key ?? ""),
          label: String(s.label ?? ""),
          valueType: s.valueType === "text" ? "text" : "numeric",
          minValue: s.minValue != null ? String(s.minValue) : "",
          maxValue: s.maxValue != null ? String(s.maxValue) : "",
        }))
      : emptyAttrDraft().subFields;

  const scopeCodes =
    Array.isArray(attr.scopeAttrCodes) && attr.scopeAttrCodes.length > 0
      ? [...attr.scopeAttrCodes]
      : gc.scopeAttrCode
        ? [String(gc.scopeAttrCode)]
        : [];

  return {
    id: overrideNodeId ? undefined : attr.id,
    original: attr,
    nodeId: overrideNodeId || attr.nodeId || undefined,
    isOverride: Boolean(overrideNodeId),
    code: attr.code,
    label: attr.label,
    description: attr.description || "",
    extractionHint: attr.extractionHint || "",
    required: attr.required,
    multiValue: attr.multiValue,
    enabled: attr.enabled,
    sortOrder: attr.sortOrder ?? 0,
    valueType: attr.valueType,
    targetUnit: String(pc.targetUnit ?? pc.unit ?? ""),
    unitConversionsText:
      pc.unitConversions && Object.keys(pc.unitConversions).length > 0
        ? JSON.stringify(pc.unitConversions)
        : "",
    minValue: pc.minValue != null ? String(pc.minValue) : "",
    maxValue: pc.maxValue != null ? String(pc.maxValue) : "",
    allowedValuesText: Array.isArray(pc.allowedValues) ? pc.allowedValues.join(", ") : "",
    stripSpaces: pc.stripSpaces !== false,
    stripPunctuation: Boolean(pc.stripPunctuation),
    uppercase: pc.uppercase !== false,
    regexPattern: String(pc.regexPattern ?? ""),
    subFields,
    imagePolicy: attr.imagePolicy,
    visualHint: String(ic.visualHint ?? ""),
    requiresOcr: Boolean(ic.requiresOcr),
    minConfidence: ic.minConfidence != null ? String(ic.minConfidence) : "0.6",
    extractionStrategy: resolveAttrStrategy(attr),
    maxGroupsPerCall: typeof attr.maxGroupsPerCall === "number" ? attr.maxGroupsPerCall : 40,
    autoAliasEnabled: attr.autoAliasEnabled !== false,
    autoAliasMaxLen: typeof attr.autoAliasMaxLen === "number" ? attr.autoAliasMaxLen : 20,
    scopeAttrCodes: scopeCodes,
    sourceFieldHints: Array.isArray(attr.sourceFieldHints) ? [...attr.sourceFieldHints] : [],
    newGroupStatus: gc.newGroupStatus === "pending" ? "pending" : "active",
    modelTier: gc.modelTier === "advanced" ? "advanced" : "default",
  };
}

function hasVisualContract(draft: AttrFormDraft): boolean {
  const attr = draft.original;
  return Boolean(attr?.imageConfig?.byCategory || attr?.imageConfig?.textEvidence ||
    attr?.parseConfig?._v4Meta?.schemaVersion === "v4.2");
}

function buildAttributePayload(draft: AttrFormDraft): Record<string, unknown> {
  const payload = serializeAttributeForm(draft);
  const original = draft.original;
  if (!original?.groupingConfig?.archetype) return payload;

  // V4 owns additional rules and route metadata. Apply only edits to the
  // fields represented by the form, including explicit removals.
  const before = serializeAttributeForm(attrToDraft(original));
  for (const key of ["parseConfig", "imageConfig", "groupingConfig"] as const) {
    const merged = { ...original[key] };
    for (const field of new Set([...Object.keys(before[key]), ...Object.keys(payload[key])])) {
      if (JSON.stringify(before[key][field]) === JSON.stringify(payload[key][field])) continue;
      if (field in payload[key]) {
        merged[field] = payload[key][field];
      } else if (draft.id && field in merged) {
        // A missing key is preserved by the server for older form clients.
        merged[field] = null;
      } else {
        delete merged[field];
      }
    }
    payload[key] = merged;
  }
  if (payload.extractionStrategy === original.extractionStrategy) {
    return { ...payload, groupingMode: original.groupingMode };
  }
  return payload;
}

function serializeAttributeForm(draft: AttrFormDraft) {
  const parseConfig: Record<string, unknown> = {};
  const parseUnitConversions = () => {
    const raw = draft.unitConversionsText.trim();
    if (!raw) return undefined;
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      throw new Error('单位换算需填写 JSON 对象，例如 {"cm": 10, "mm": 1}');
    }
    return parsed;
  };

  if (draft.valueType === "numeric") {
    if (draft.targetUnit.trim()) parseConfig.targetUnit = draft.targetUnit.trim();
    const conv = parseUnitConversions();
    if (conv) parseConfig.unitConversions = conv;
    if (draft.minValue.trim() !== "") parseConfig.minValue = Number(draft.minValue);
    if (draft.maxValue.trim() !== "") parseConfig.maxValue = Number(draft.maxValue);
  } else if (draft.valueType === "composite") {
    if (draft.targetUnit.trim()) parseConfig.targetUnit = draft.targetUnit.trim();
    const conv = parseUnitConversions();
    if (conv) parseConfig.unitConversions = conv;
    parseConfig.subFields = draft.subFields
      .filter((sf) => sf.key.trim())
      .map((sf) => ({
        key: sf.key.trim(),
        label: sf.label.trim() || sf.key.trim(),
        valueType: sf.valueType,
        ...(sf.minValue.trim() !== "" ? { minValue: Number(sf.minValue) } : {}),
        ...(sf.maxValue.trim() !== "" ? { maxValue: Number(sf.maxValue) } : {}),
      }));
  } else if (draft.valueType === "identifier") {
    parseConfig.stripSpaces = draft.stripSpaces;
    parseConfig.stripPunctuation = draft.stripPunctuation;
    parseConfig.uppercase = draft.uppercase;
    if (draft.regexPattern.trim()) parseConfig.regexPattern = draft.regexPattern.trim();
  } else if (draft.valueType === "enum") {
    const allowed = draft.allowedValuesText
      .split(/[,，\n]/)
      .map((s) => s.trim())
      .filter(Boolean);
    if (allowed.length > 0) parseConfig.allowedValues = allowed;
  }

  const imageConfig: Record<string, unknown> = {};
  if (draft.imagePolicy !== "never") {
    if (draft.visualHint.trim()) imageConfig.visualHint = draft.visualHint.trim();
    imageConfig.requiresOcr = draft.requiresOcr;
    if (draft.imagePolicy === "on_ambiguous" && draft.minConfidence.trim() !== "") {
      imageConfig.minConfidence = Number(draft.minConfidence);
    }
  }

  const cleanScopes = Array.from(new Set(draft.scopeAttrCodes.map((s) => s.trim()).filter(Boolean)));
  const cleanSourceHints = Array.from(new Set(draft.sourceFieldHints.map((s) => s.trim()).filter(Boolean)));
  const groupingConfig: Record<string, unknown> = {};
  if (draft.extractionStrategy !== "raw_only") {
    groupingConfig.newGroupStatus = draft.newGroupStatus;
    groupingConfig.modelTier = draft.modelTier;
    if (cleanScopes.length > 0) {
      groupingConfig.scopeAttrCode = cleanScopes[0];
    }
  } else {
    parseConfig.modelTier = draft.modelTier;
  }

  const maxGroups = Math.max(5, Math.min(200, Math.round(Number(draft.maxGroupsPerCall) || 40)));
  const maxAliasLen = Math.max(1, Math.min(200, Math.round(Number(draft.autoAliasMaxLen) || 20)));

  return {
    ...(draft.id ? { id: draft.id } : {}),
    ...(draft.nodeId ? { nodeId: draft.nodeId } : {}),
    code: draft.code.trim(),
    label: draft.label.trim(),
    description: draft.description.trim(),
    extractionHint: draft.extractionHint.trim(),
    required: draft.required,
    multiValue: draft.multiValue,
    enabled: draft.enabled,
    sortOrder: Number(draft.sortOrder) || 0,
    valueType: draft.valueType,
    parseConfig,
    imagePolicy: draft.imagePolicy,
    imageConfig,
    extractionStrategy: draft.extractionStrategy,
    maxGroupsPerCall: maxGroups,
    autoAliasEnabled: draft.autoAliasEnabled,
    autoAliasMaxLen: maxAliasLen,
    scopeAttrCodes: draft.extractionStrategy === "raw_only" ? [] : cleanScopes,
    sourceFieldHints: cleanSourceHints,
    groupingConfig,
  };
}

function formatVal(val: unknown): string {
  if (val === null || val === undefined || val === "") return "-";
  if (typeof val === "string" || typeof val === "number" || typeof val === "boolean") return String(val);
  try {
    return JSON.stringify(val);
  } catch {
    return String(val);
  }
}

function matchSelectOption(inputValue: string, option: { props?: unknown } | null | undefined): boolean {
  const q = inputValue.trim().toLowerCase();
  if (!q) return true;
  const props = (option?.props ?? {}) as Record<string, unknown>;
  const val = String(props.value ?? "").toLowerCase();
  const extra = String(props.extra ?? "").toLowerCase();
  return val.includes(q) || extra.includes(q);
}

export function ProductIntelView({
  onNotice,
  onOpenModelSettings,
}: {
  onNotice: (notice: OperationNotice) => void;
  onOpenModelSettings?: () => void;
}) {
  const [subTab, setSubTab] = useState<PiSubTab>("profiles");
  const [v5AttrLibScope, setV5AttrLibScope] = useState<{ category: string; normBrand: string; normModel: string } | null>(null);
  const [loading, setLoading] = useState(true);
  const [profiles, setProfiles] = useState<PiProfile[]>([]);
  const [selectedProfileId, setSelectedProfileId] = useState<string>("");

  // Tab 1: Routing Tree & Node Attribute Filters
  const [profileTree, setProfileTree] = useState<PiProfileTree | null>(null);
  const [treeLoading, setTreeLoading] = useState(false);
  const [selectedNodeId, setSelectedNodeId] = useState<string>("");
  const [collapsedNodeIds, setCollapsedNodeIds] = useState<Set<string>>(() => new Set());
  const [showInheritedAttrs, setShowInheritedAttrs] = useState(false);
  const [attrQuery, setAttrQuery] = useState("");
  const [attrTypeFilter, setAttrTypeFilter] = useState<string>("all");
  const [attrStrategyFilter, setAttrStrategyFilter] = useState<string>("all");
  const [attrVisualFilter, setAttrVisualFilter] = useState<string>("all");
  const [detailAttrState, setDetailAttrState] = useState<{
    attrId: string;
    code: string;
    isInherited: boolean;
  } | null>(null);
  const [copiedKey, setCopiedKey] = useState<string | null>(null);
  const copyTimerRef = useRef<number | null>(null);
  const lastAutoInheritProfileRef = useRef<string>("");
  const treeFetchSeqRef = useRef(0);
  const treeAbortRef = useRef<AbortController | null>(null);

  // Tab 2: Groups state (server-side paginated)
  const GROUP_PAGE_SIZE = 25;
  const ALIAS_COLLAPSE_LIMIT = 5;
  const [groups, setGroups] = useState<PiGroup[]>([]);
  const [groupTotal, setGroupTotal] = useState(0);
  const [groupsLoading, setGroupsLoading] = useState(false);
  const [groupAttrCounts, setGroupAttrCounts] = useState<Record<string, number>>({});
  const [groupAttrFilter, setGroupAttrFilter] = useState<string>("all");
  const [groupStatusFilter, setGroupStatusFilter] = useState<string>("all");
  const [groupQuery, setGroupQuery] = useState("");
  const [debouncedGroupQuery, setDebouncedGroupQuery] = useState("");
  const [groupPage, setGroupPage] = useState(1);
  const [selectedGroupIds, setSelectedGroupIds] = useState<string[]>([]);
  const [selectedGroupsById, setSelectedGroupsById] = useState<Record<string, PiGroup>>({});
  const [expandedAliasGroupIds, setExpandedAliasGroupIds] = useState<Set<string>>(() => new Set());
  const [addingAliasGroupId, setAddingAliasGroupId] = useState<string | null>(null);
  const [aliasDraftByGroup, setAliasDraftByGroup] = useState<Record<string, string>>({});
  const groupSelectAllRef = useRef<HTMLInputElement>(null);
  const groupsFetchSeqRef = useRef(0);
  const groupsAbortRef = useRef<AbortController | null>(null);
  const groupCountsSeqRef = useRef(0);
  const groupCountsAbortRef = useRef<AbortController | null>(null);

  // Tab 3: Discoveries state
  const [discoveries, setDiscoveries] = useState<PiDiscovery[]>([]);
  const [discoveryStatusFilter, setDiscoveryStatusFilter] = useState<string>("open");

  // Tab 4: Debug & batch & dataset bindings & model settings state
  const [debugText, setDebugText] = useState("");
  const [debugImagesText, setDebugImagesText] = useState("");
  const [debugItemJson, setDebugItemJson] = useState("");
  const [showDebugItemJson, setShowDebugItemJson] = useState(false);
  const [debugPersist, setDebugPersist] = useState(true);
  const [debugBypassCache, setDebugBypassCache] = useState(true);
  const [debugRunning, setDebugRunning] = useState(false);
  const [debugResult, setDebugResult] = useState<PiSingleRunResult | null>(null);
  const [debugError, setDebugError] = useState<string | null>(null);
  const [expandedTraceCodes, setExpandedTraceCodes] = useState<Set<string>>(() => new Set());

  const [datasets, setDatasets] = useState<PiDatasetOption[]>([]);
  const [bindings, setBindings] = useState<PiDatasetBinding[]>([]);
  const [jobs, setJobs] = useState<PiJob[]>([]);
  const [resumingJobId, setResumingJobId] = useState<string | null>(null);
  const [editingBindingId, setEditingBindingId] = useState<string | null>(null);
  const [bindingDataset, setBindingDataset] = useState("");
  const [bindingTextFields, setBindingTextFields] = useState<string[]>([]);
  const [bindingImageFields, setBindingImageFields] = useState<string[]>([]);
  const [bindingAutoTrigger, setBindingAutoTrigger] = useState(false);
  const [savingBinding, setSavingBinding] = useState(false);
  const [datasetFieldOptions, setDatasetFieldOptions] = useState<string[]>([]);
  const [datasetImageSuggestions, setDatasetImageSuggestions] = useState<string[]>([]);
  const [datasetFieldsSampleCount, setDatasetFieldsSampleCount] = useState<number>(0);
  const [datasetFieldsLoading, setDatasetFieldsLoading] = useState(false);
  const [datasetFieldsError, setDatasetFieldsError] = useState<string | null>(null);
  const datasetFieldsSeqRef = useRef(0);
  const datasetFieldsAbortRef = useRef<AbortController | null>(null);

  const [settings, setSettings] = useState<PiModelSettings | null>(null);

  // Modals
  const [profileModal, setProfileModal] = useState<{
    mode: "create" | "edit";
    id?: string;
    name: string;
    description: string;
    discoverUndiscovered: boolean;
  } | null>(null);
  const [attrModal, setAttrModal] = useState<AttrFormDraft | null>(null);
  const [attrModalError, setAttrModalError] = useState<string | null>(null);
  const [v4AttrModal, setV4AttrModal] = useState<V4AttrFormDraft | null>(null);
  const [v4AttrModalError, setV4AttrModalError] = useState<string | null>(null);
  const [savingAttr, setSavingAttr] = useState(false);
  const [drawerActionBusy, setDrawerActionBusy] = useState(false);
  const [deleteAttrConfirmModal, setDeleteAttrConfirmModal] = useState<{
    attr: PiAttributeDef;
    deleting: boolean;
  } | null>(null);
  const [activeJobConfirmModal, setActiveJobConfirmModal] = useState<{
    actionLabel: string;
    activeJobs: PiJob[];
    executing: boolean;
    onConfirm: () => Promise<void>;
  } | null>(null);
  const pendingJumpAttrCodeRef = useRef<string | null>(null);
  const selectedNodeRef = useRef<PiTreeNode | null>(null);
  const [branchModal, setBranchModal] = useState<{
    mode: "create" | "edit";
    nodeId?: string;
    parentNode: PiTreeNode;
    routeAttrCode: string;
    groupMode: "existing" | "new";
    routeGroupId: string;
    newGroupCanonicalName: string;
    routeScopeKey: string;
    name: string;
    nameTouched: boolean;
    sortOrder: number;
    enabled: boolean;
    saving: boolean;
    error: string | null;
  } | null>(null);
  const [branchGroupOptions, setBranchGroupOptions] = useState<PiGroup[]>([]);
  const [branchGroupsLoading, setBranchGroupsLoading] = useState(false);
  const branchGroupsSeqRef = useRef(0);
  const branchGroupsAbortRef = useRef<AbortController | null>(null);
  const [deleteNodeModal, setDeleteNodeModal] = useState<{
    node: PiTreeNode;
    nodeCount: number;
    attrCount: number;
    deleting: boolean;
  } | null>(null);
  const [promoteAliasModal, setPromoteAliasModal] = useState<{
    group: PiGroup;
    alias: PiAlias;
    promoting: boolean;
    error: string | null;
  } | null>(null);
  const [newGroupModal, setNewGroupModal] = useState<{
    attrCode: string;
    scopeKey: string;
    canonicalName: string;
    aliasesText: string;
  } | null>(null);
  const [editGroupModal, setEditGroupModal] = useState<{
    group: PiGroup;
    canonicalName: string;
    groupCode: string;
    saving: boolean;
    error: string | null;
  } | null>(null);
  const [deleteGroupsModal, setDeleteGroupsModal] = useState<{
    groups: PiGroup[];
    deleting: boolean;
  } | null>(null);
  const [mergeModal, setMergeModal] = useState<{
    sourceIds: string[];
    targetGroupId: string;
  } | null>(null);

  const selectedProfile = useMemo(
    () => profiles.find((p) => p.id === selectedProfileId) ?? profiles[0] ?? null,
    [profiles, selectedProfileId],
  );

  const effectiveAttributes = useMemo(
    () => selectedProfile?.effectiveAttributes ?? selectedProfile?.attributes ?? [],
    [selectedProfile],
  );

  const selectedNode = useMemo<PiTreeNode | null>(() => {
    if (!profileTree?.root) return null;
    if (selectedNodeId) {
      const hit = findTreeNodeById(profileTree.root, selectedNodeId);
      if (hit) return hit;
    }
    return profileTree.root;
  }, [profileTree, selectedNodeId]);

  const totalOpenDiscoveries = useMemo(
    () => profiles.reduce((acc, p) => acc + (p.stats?.openDiscoveryCount ?? 0), 0),
    [profiles],
  );

  const {
    isV4: isV4Profile,
    meta: v4Meta,
  } = useMemo(
    () => detectV4Profile(selectedProfile, profileTree, settings),
    [selectedProfile, profileTree, settings],
  );

  const hideDiscoveriesTab = useMemo(
    () =>
      Boolean(selectedProfile) &&
      isV4Profile &&
      !selectedProfile?.discoverUndiscovered &&
      (selectedProfile?.stats?.openDiscoveryCount ?? 0) === 0,
    [selectedProfile, isV4Profile],
  );

  const isSelectedNodeTerminal = useMemo(() => {
    if (!selectedNode || selectedNode.parentNodeId === null || !v4Meta?.terminalBranches.length) return false;
    const cat = selectedNode.routeCanonicalName || selectedNode.name || "";
    return v4Meta.terminalBranches.includes(cat);
  }, [selectedNode, v4Meta]);

  const attrLabelByCode = useMemo(() => {
    const map = new Map<string, string>();
    for (const a of effectiveAttributes) {
      if (a.code && a.label) map.set(a.code, a.label);
    }
    if (profileTree && profileTree.profileId === selectedProfile?.id) {
      for (const n of profileTree.nodes || []) {
        for (const a of n.attributes || []) {
          if (a.code && a.label && !map.has(a.code)) map.set(a.code, a.label);
        }
      }
    }
    return map;
  }, [effectiveAttributes, profileTree, selectedProfile?.id]);

  useEffect(() => {
    if (hideDiscoveriesTab && subTab === "discoveries") {
      setSubTab("profiles");
    }
  }, [hideDiscoveriesTab, subTab]);

  useEffect(() => {
    const pid = selectedProfile?.id ?? "";
    if (!pid) return;
    if (lastAutoInheritProfileRef.current !== pid) {
      lastAutoInheritProfileRef.current = pid;
      setAttrStrategyFilter("all");
      setAttrVisualFilter("all");
      setDetailAttrState(null);
      setShowInheritedAttrs(isV4Profile);
    }
  }, [selectedProfile?.id, isV4Profile]);

  selectedNodeRef.current = selectedNode;

  useEffect(() => {
    const jumpCode = pendingJumpAttrCodeRef.current;
    if (jumpCode && subTab === "profiles" && selectedNodeRef.current) {
      pendingJumpAttrCodeRef.current = null;
      const target = (selectedNodeRef.current.attributes || []).find((a) => a.code === jumpCode);
      if (target) {
        setDetailAttrState({ attrId: target.id, code: target.code, isInherited: false });
        return;
      }
    }
    setDetailAttrState(null);
  }, [selectedProfile?.id, selectedNode?.id, subTab]);

  const handleCopyText = useCallback(
    async (key: string, text: string, label?: string) => {
      const value = String(text || "").trim();
      if (!value) return;
      try {
        if (navigator.clipboard?.writeText) {
          await navigator.clipboard.writeText(value);
        } else {
          const el = document.createElement("textarea");
          el.value = value;
          el.style.position = "fixed";
          el.style.opacity = "0";
          document.body.appendChild(el);
          el.select();
          document.execCommand("copy");
          document.body.removeChild(el);
        }
        setCopiedKey(key);
        if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
        copyTimerRef.current = window.setTimeout(() => setCopiedKey(null), 1500);
        onNotice({ state: "success", title: `已复制 ${label || value}` });
      } catch {
        onNotice({ state: "error", title: "复制失败" });
      }
    },
    [onNotice],
  );

  const profilesRequest = useRef(0);
  const fetchProfiles = useCallback(async () => {
    const seq = ++profilesRequest.current;
    const res = await apiJson<{ profiles: PiProfile[] }>("/profiles");
    if (seq !== profilesRequest.current) return;
    setProfiles(res.profiles);
    setSelectedProfileId((prev) => {
      if (prev && res.profiles.some((p) => p.id === prev)) return prev;
      return res.profiles[0]?.id ?? "";
    });
  }, []);

  const review = useReviewSession(selectedProfile?.id ?? "", subTab === "review", selectedProfile?.maintenanceJobId, fetchProfiles);
  const [progressRequest, setProgressRequest] = useState(0);
  const [parsedItemsRefreshKey, setParsedItemsRefreshKey] = useState(0);
  const tabsRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const revealTab = () => {
      const tab = tabsRef.current?.querySelector(".is-active");
      if (tab && tabsRef.current && tabsRef.current.scrollWidth > tabsRef.current.clientWidth) {
        tab.scrollIntoView({ block: "nearest", inline: "center" });
      }
    };
    revealTab();
    window.addEventListener("resize", revealTab);
    return () => window.removeEventListener("resize", revealTab);
  }, [subTab]);
  const locked = review.locked;
  const activeId = selectedProfile?.activeReleaseId;

  const fetchProfileTree = useCallback(
    async (pid: string) => {
      treeAbortRef.current?.abort();
      if (!pid) {
        setProfileTree(null);
        setSelectedNodeId("");
        setTreeLoading(false);
        return;
      }
      const ctrl = new AbortController();
      treeAbortRef.current = ctrl;
      const seq = ++treeFetchSeqRef.current;
      setTreeLoading(true);
      try {
        const tree = await apiJson<PiProfileTree>(`/profiles/${encodeURIComponent(pid)}/tree`, {
          signal: ctrl.signal,
        });
        if (seq !== treeFetchSeqRef.current) return;
        setProfileTree(tree);
        setSelectedNodeId((prev) => {
          if (prev && findTreeNodeById(tree.root, prev)) return prev;
          return tree.root.id;
        });
      } catch (err) {
        if (err instanceof DOMException && err.name === "AbortError") return;
        if (seq !== treeFetchSeqRef.current) return;
        onNotice({ state: "error", title: err instanceof Error ? err.message : "加载属性路由树失败" });
      } finally {
        if (seq === treeFetchSeqRef.current) {
          setTreeLoading(false);
        }
      }
    },
    [onNotice],
  );

  const fetchGroupAttrCounts = useCallback(async (pid: string) => {
    groupCountsAbortRef.current?.abort();
    if (!pid) {
      setGroupAttrCounts({});
      return;
    }
    const ctrl = new AbortController();
    groupCountsAbortRef.current = ctrl;
    const seq = ++groupCountsSeqRef.current;
    try {
      const res = await apiJson<{ counts: Record<string, number> }>(
        `/groups/attr-counts?profileId=${encodeURIComponent(pid)}`,
        { signal: ctrl.signal },
      );
      if (seq !== groupCountsSeqRef.current) return;
      setGroupAttrCounts(res.counts || {});
    } catch (err) {
      if (err instanceof DOMException && err.name === "AbortError") return;
    }
  }, []);

  const fetchGroups = useCallback(async (pid: string, pageOverride?: number) => {
    groupsAbortRef.current?.abort();
    if (!pid) {
      setGroups([]);
      setGroupTotal(0);
      setGroupsLoading(false);
      return;
    }
    const ctrl = new AbortController();
    groupsAbortRef.current = ctrl;
    const seq = ++groupsFetchSeqRef.current;
    const targetPage = Math.max(1, pageOverride ?? groupPage);
    setGroupsLoading(true);
    try {
      const params = new URLSearchParams({
        profileId: pid,
        limit: String(GROUP_PAGE_SIZE),
        offset: String((targetPage - 1) * GROUP_PAGE_SIZE),
      });
      if (groupAttrFilter !== "all") params.set("attrCode", groupAttrFilter);
      if (groupStatusFilter !== "all") params.set("status", groupStatusFilter);
      if (debouncedGroupQuery.trim()) params.set("q", debouncedGroupQuery.trim());
      const res = await apiJson<{ groups: PiGroup[]; total?: number }>(`/groups?${params.toString()}`, {
        signal: ctrl.signal,
      });
      if (seq !== groupsFetchSeqRef.current) return;
      const nextGroups = res.groups || [];
      const nextTotal = typeof res.total === "number" ? res.total : nextGroups.length;
      setGroups(nextGroups);
      setGroupTotal(nextTotal);
      if (nextGroups.length > 0) {
        setSelectedGroupsById((prev) => {
          let changed = false;
          const next = { ...prev };
          for (const g of nextGroups) {
            if (g.id in next) {
              next[g.id] = g;
              changed = true;
            }
          }
          return changed ? next : prev;
        });
      }
      const maxPage = Math.max(1, Math.ceil(nextTotal / GROUP_PAGE_SIZE));
      if (targetPage > maxPage && pageOverride === undefined) {
        setGroupPage(maxPage);
      }
    } catch (err) {
      if (err instanceof DOMException && err.name === "AbortError") return;
      if (seq !== groupsFetchSeqRef.current) return;
      onNotice({ state: "error", title: err instanceof Error ? err.message : "加载属性组失败" });
    } finally {
      if (seq === groupsFetchSeqRef.current) {
        setGroupsLoading(false);
      }
    }
  }, [groupAttrFilter, groupStatusFilter, debouncedGroupQuery, groupPage, onNotice]);

  const fetchDiscoveries = useCallback(async (pid: string) => {
    if (!pid) {
      setDiscoveries([]);
      return;
    }
    const params = new URLSearchParams({ profileId: pid });
    if (discoveryStatusFilter !== "all") params.set("status", discoveryStatusFilter);
    const res = await apiJson<{ discoveries: PiDiscovery[] }>(`/discoveries?${params.toString()}`);
    setDiscoveries(res.discoveries);
  }, [discoveryStatusFilter]);

  const fetchCoreBootstrapData = useCallback(async () => {
    const [, bindRes, setRes] = await Promise.all([
      fetchProfiles(),
      apiJson<{ bindings: PiDatasetBinding[] }>("/bindings"),
      apiJson<PiModelSettings>("/settings"),
    ]);
    setBindings(bindRes.bindings || []);
    setSettings(setRes);
  }, [fetchProfiles]);

  const fetchDebugPanelData = useCallback(async () => {
    const [dsRes, bindRes, jobsRes, setRes] = await Promise.all([
      apiJson<{ datasets: PiDatasetOption[] }>("/datasets"),
      apiJson<{ bindings: PiDatasetBinding[] }>("/bindings"),
      apiJson<{ jobs: PiJob[] }>("/jobs"),
      apiJson<PiModelSettings>("/settings"),
    ]);
    setDatasets(dsRes.datasets || []);
    setBindings(bindRes.bindings || []);
    setJobs(jobsRes.jobs || []);
    setSettings(setRes);
  }, []);

  const refreshAll = useCallback(async () => {
    try {
      await fetchCoreBootstrapData();
      setParsedItemsRefreshKey((n) => n + 1);
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "加载属性中心失败" });
    } finally {
      setLoading(false);
    }
  }, [fetchCoreBootstrapData, onNotice]);

  useEffect(() => {
    void refreshAll();
  }, [refreshAll]);

  useEffect(() => {
    const trimmed = groupQuery.trim();
    if (!trimmed) {
      setDebouncedGroupQuery("");
      return;
    }
    const timer = window.setTimeout(() => {
      setDebouncedGroupQuery(trimmed);
    }, 280);
    return () => window.clearTimeout(timer);
  }, [groupQuery]);

  useEffect(() => {
    const pid = selectedProfile?.id ?? "";
    if (subTab === "profiles" || subTab === "debug") void fetchProfileTree(pid);
    if (subTab === "groups" && !locked) {
      void fetchGroups(pid);
    }
    if (subTab === "discoveries") void fetchDiscoveries(pid);
    if (subTab === "debug") void fetchDebugPanelData();
  }, [subTab, locked, selectedProfile?.id, fetchProfileTree, fetchGroups, fetchDiscoveries, fetchDebugPanelData]);

  useEffect(() => {
    const pid = selectedProfile?.id ?? "";
    if (subTab === "groups" && !locked && pid) {
      void fetchGroupAttrCounts(pid);
    }
  }, [subTab, locked, selectedProfile?.id, fetchGroupAttrCounts]);

  useEffect(() => {
    const onChanged = () => {
      void fetchProfiles();
      const pid = selectedProfile?.id ?? "";
      if (pid && (subTab === "profiles" || subTab === "debug")) void fetchProfileTree(pid);
      if (subTab === "items") setParsedItemsRefreshKey((n) => n + 1);
      if (subTab === "groups" && !locked) {
        void fetchGroups(pid);
        if (pid) void fetchGroupAttrCounts(pid);
      }
      if (subTab === "discoveries") void fetchDiscoveries(pid);
      if (subTab === "debug") void fetchDebugPanelData();
    };
    window.addEventListener("product-hub:product-intel-changed", onChanged);
    return () => window.removeEventListener("product-hub:product-intel-changed", onChanged);
  }, [fetchProfiles, fetchProfileTree, fetchGroups, fetchGroupAttrCounts, fetchDiscoveries, fetchDebugPanelData, subTab, locked, selectedProfile?.id]);

  // Cleanup in-flight aborts on unmount
  useEffect(() => {
    return () => {
      treeAbortRef.current?.abort();
      groupsAbortRef.current?.abort();
      groupCountsAbortRef.current?.abort();
      branchGroupsAbortRef.current?.abort();
      datasetFieldsAbortRef.current?.abort();
      if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
    };
  }, []);

  // Fetch existing groups for branch trigger attribute inside Branch Modal (anti-race)
  const branchAttrCode = branchModal?.routeAttrCode ?? "";
  useEffect(() => {
    branchGroupsAbortRef.current?.abort();
    const pid = selectedProfile?.id ?? "";
    if (!branchModal || !pid || !branchAttrCode) {
      setBranchGroupOptions([]);
      setBranchGroupsLoading(false);
      return;
    }
    const ctrl = new AbortController();
    branchGroupsAbortRef.current = ctrl;
    const seq = ++branchGroupsSeqRef.current;
    setBranchGroupsLoading(true);
    const params = new URLSearchParams({
      profileId: pid,
      attrCode: branchAttrCode,
      excludeMerged: "true",
      limit: "200",
    });
    void apiJson<{ groups: PiGroup[] }>(`/groups?${params.toString()}`, { signal: ctrl.signal })
      .then((res) => {
        if (seq !== branchGroupsSeqRef.current) return;
        const activeList = (res.groups || []).filter((g) => g.status !== "merged");
        setBranchGroupOptions(activeList);
      })
      .catch((err) => {
        if (err instanceof DOMException && err.name === "AbortError") return;
        if (seq !== branchGroupsSeqRef.current) return;
        setBranchGroupOptions([]);
      })
      .finally(() => {
        if (seq === branchGroupsSeqRef.current) {
          setBranchGroupsLoading(false);
        }
      });
  }, [branchModal !== null, selectedProfile?.id, branchAttrCode]);

  // Reset group pagination when filters or profile change
  useEffect(() => {
    setGroupPage(1);
  }, [selectedProfile?.id, groupAttrFilter, groupStatusFilter, debouncedGroupQuery]);

  // Clear cross-page selection when switching profile
  useEffect(() => {
    setSelectedGroupIds([]);
    setSelectedGroupsById({});
  }, [selectedProfile?.id]);

  // Fetch dataset columns when selected binding dataset changes (AbortController + seq anti-race)
  useEffect(() => {
    datasetFieldsAbortRef.current?.abort();
    const clean = bindingDataset.trim();
    if (!clean) {
      setDatasetFieldOptions([]);
      setDatasetImageSuggestions([]);
      setDatasetFieldsSampleCount(0);
      setDatasetFieldsError(null);
      setDatasetFieldsLoading(false);
      return;
    }
    const ctrl = new AbortController();
    datasetFieldsAbortRef.current = ctrl;
    const seq = ++datasetFieldsSeqRef.current;
    setDatasetFieldsLoading(true);
    setDatasetFieldsError(null);
    void apiJson<PiDatasetFieldsResponse>(`/datasets/${encodeURIComponent(clean)}/fields`, {
      signal: ctrl.signal,
    })
      .then((res) => {
        if (seq !== datasetFieldsSeqRef.current) return;
        setDatasetFieldOptions(res.fields || []);
        setDatasetImageSuggestions(res.imageFieldSuggestions || []);
        setDatasetFieldsSampleCount(res.sampleCount || 0);
      })
      .catch((err) => {
        if (err instanceof DOMException && err.name === "AbortError") return;
        if (seq !== datasetFieldsSeqRef.current) return;
        setDatasetFieldOptions([]);
        setDatasetImageSuggestions([]);
        setDatasetFieldsSampleCount(0);
        setDatasetFieldsError(err instanceof Error ? err.message : "读取字段失败");
      })
      .finally(() => {
        if (seq === datasetFieldsSeqRef.current) {
          setDatasetFieldsLoading(false);
        }
      });
  }, [bindingDataset]);

  // ------------------------------------------------------------------
  // Handlers: Profiles, Tree Nodes & Attributes
  // ------------------------------------------------------------------

  const handleSaveProfile = async () => {
    if (!profileModal || !profileModal.name.trim()) return;
    try {
      if (profileModal.mode === "create") {
        const created = await apiJson<PiProfile>("/profiles", {
          method: "POST",
          body: JSON.stringify({
            name: profileModal.name.trim(),
            description: profileModal.description.trim(),
            discoverUndiscovered: profileModal.discoverUndiscovered,
          }),
        });
        setSelectedProfileId(created.id);
        setSelectedNodeId(created.rootNodeId || "");
        onNotice({ state: "success", title: `已创建方案「${created.name}」` });
      } else if (profileModal.id) {
        await apiJson<PiProfile>(`/profiles/${encodeURIComponent(profileModal.id)}`, {
          method: "PUT",
          body: JSON.stringify({
            name: profileModal.name.trim(),
            description: profileModal.description.trim(),
            discoverUndiscovered: profileModal.discoverUndiscovered,
          }),
        });
        onNotice({ state: "success", title: "属性方案已更新" });
      }
      setProfileModal(null);
      await fetchProfiles();
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "保存方案失败" });
    }
  };

  const handleLoadExample = async () => {
    try {
      const created = await apiJson<PiProfile>("/profiles/example-template", { method: "POST" });
      setProfileModal(null);
      await fetchProfiles();
      setSelectedProfileId(created.id);
      setSelectedNodeId(created.rootNodeId || "");
      onNotice({ state: "success", title: `已载入示例方案「${created.name}」` });
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "载入示例失败" });
    }
  };

  const handleToggleProfileDiscovery = async (profile: PiProfile, checked: boolean) => {
    try {
      await apiJson<PiProfile>(`/profiles/${encodeURIComponent(profile.id)}`, {
        method: "PUT",
        body: JSON.stringify({ discoverUndiscovered: checked }),
      });
      await fetchProfiles();
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "更新开关失败" });
    }
  };

  const handleDeleteProfile = async (profile: PiProfile) => {
    try {
      await apiJson(`/profiles/${encodeURIComponent(profile.id)}`, { method: "DELETE" });
      onNotice({ state: "success", title: `已删除方案「${profile.name}」` });
      await fetchProfiles();
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "删除方案失败" });
    }
  };

  const getBranchTriggerAttrsForNode = useCallback((node: PiTreeNode): PiAttributeDef[] => {
    const byCode = new Map<string, PiAttributeDef>();
    for (const a of node.inheritedAttributes || []) {
      if (a.disabledByThisNode || a.disabledByAncestor) continue;
      if (resolveAttrStrategy(a) !== "raw_only") {
        byCode.set(a.code, a);
      }
    }
    for (const a of node.attributes || []) {
      if (resolveAttrStrategy(a) !== "raw_only") {
        byCode.set(a.code, a);
      }
    }
    return Array.from(byCode.values());
  }, []);

  const openCreateBranchModal = (parentNode: PiTreeNode) => {
    const candidates = getBranchTriggerAttrsForNode(parentNode);
    const usedRouteCodes = new Set<string>();
    if (profileTree?.root) {
      for (const hop of parentNode.path || []) {
        const anc = findTreeNodeById(profileTree.root, hop.nodeId);
        if (anc?.routeAttrCode) usedRouteCodes.add(anc.routeAttrCode);
      }
    } else if (parentNode.routeAttrCode) {
      usedRouteCodes.add(parentNode.routeAttrCode);
    }
    const preferred = candidates.find((c) => !usedRouteCodes.has(c.code)) ?? candidates[0];
    setBranchModal({
      mode: "create",
      parentNode,
      routeAttrCode: preferred?.code ?? "",
      groupMode: "existing",
      routeGroupId: "",
      newGroupCanonicalName: "",
      routeScopeKey: "",
      name: "",
      nameTouched: false,
      sortOrder: (parentNode.children?.length || 0) * 10 + 10,
      enabled: true,
      saving: false,
      error: null,
    });
  };

  const openEditBranchModal = (node: PiTreeNode) => {
    const parentNode =
      (node.parentNodeId && profileTree?.root ? findTreeNodeById(profileTree.root, node.parentNodeId) : null) ||
      profileTree?.root ||
      node;
    setBranchModal({
      mode: "edit",
      nodeId: node.id,
      parentNode,
      routeAttrCode: node.routeAttrCode || "",
      groupMode: "existing",
      routeGroupId: node.routeGroupId || "",
      newGroupCanonicalName: "",
      routeScopeKey: "",
      name: node.name,
      nameTouched: true,
      sortOrder: node.sortOrder ?? 0,
      enabled: node.enabled,
      saving: false,
      error: null,
    });
  };

  const handleSaveBranchNode = async () => {
    if (!branchModal || !selectedProfile || branchModal.saving) return;
    if (!branchModal.routeAttrCode.trim()) {
      setBranchModal((prev) => (prev ? { ...prev, error: "请选择触发属性" } : prev));
      return;
    }
    if (branchModal.mode === "create") {
      if (branchModal.groupMode === "existing" && !branchModal.routeGroupId) {
        setBranchModal((prev) => (prev ? { ...prev, error: "请选择触发标准组，或切换至当场新建标准词" } : prev));
        return;
      }
      if (branchModal.groupMode === "new" && !branchModal.newGroupCanonicalName.trim()) {
        setBranchModal((prev) => (prev ? { ...prev, error: "请输入新标准词名称" } : prev));
        return;
      }
    } else if (!branchModal.name.trim()) {
      setBranchModal((prev) => (prev ? { ...prev, error: "节点名称不能为空" } : prev));
      return;
    }

    setBranchModal((prev) => (prev ? { ...prev, saving: true, error: null } : prev));
    try {
      if (branchModal.mode === "create") {
        const res = await apiJson<{ node: PiTreeNode; tree: PiProfileTree }>(
          `/profiles/${encodeURIComponent(selectedProfile.id)}/nodes`,
          {
            method: "POST",
            body: JSON.stringify({
              parentNodeId: branchModal.parentNode.id,
              name: branchModal.name.trim(),
              routeAttrCode: branchModal.routeAttrCode.trim(),
              ...(branchModal.groupMode === "existing"
                ? { routeGroupId: branchModal.routeGroupId }
                : {
                    newGroupCanonicalName: branchModal.newGroupCanonicalName.trim(),
                    routeScopeKey: branchModal.routeScopeKey.trim(),
                  }),
              sortOrder: Number(branchModal.sortOrder) || 0,
              enabled: branchModal.enabled,
            }),
          },
        );
        setProfileTree(res.tree);
        setSelectedNodeId(res.node.id);
        setCollapsedNodeIds((prev) => {
          const next = new Set(prev);
          next.delete(branchModal.parentNode.id);
          return next;
        });
        setBranchModal(null);
        await fetchProfiles();
        onNotice({ state: "success", title: `已创建下级分支「${res.node.name}」` });
      } else if (branchModal.nodeId) {
        const res = await apiJson<{ node: PiTreeNode; tree: PiProfileTree }>(
          `/profiles/${encodeURIComponent(selectedProfile.id)}/nodes/${encodeURIComponent(branchModal.nodeId)}`,
          {
            method: "PUT",
            body: JSON.stringify({
              name: branchModal.name.trim(),
              routeAttrCode: branchModal.routeAttrCode.trim(),
              ...(branchModal.routeGroupId ? { routeGroupId: branchModal.routeGroupId } : {}),
              sortOrder: Number(branchModal.sortOrder) || 0,
              enabled: branchModal.enabled,
            }),
          },
        );
        setProfileTree(res.tree);
        setBranchModal(null);
        await fetchProfiles();
        onNotice({ state: "success", title: `分支节点「${res.node.name}」已更新` });
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : "保存分支节点失败";
      setBranchModal((prev) => (prev ? { ...prev, saving: false, error: msg } : prev));
    }
  };

  const handleConfirmDeleteNode = async () => {
    if (!deleteNodeModal || !selectedProfile || deleteNodeModal.deleting) return;
    const target = deleteNodeModal.node;
    setDeleteNodeModal((prev) => (prev ? { ...prev, deleting: true } : prev));
    try {
      const res = await apiJson<{
        deletedNodeCount: number;
        deletedAttributeCount: number;
        tree: PiProfileTree;
      }>(`/profiles/${encodeURIComponent(selectedProfile.id)}/nodes/${encodeURIComponent(target.id)}`, {
        method: "DELETE",
      });
      setProfileTree(res.tree);
      setSelectedNodeId(target.parentNodeId || res.tree.root.id);
      setDeleteNodeModal(null);
      await fetchProfiles();
      onNotice({
        state: "success",
        title: `已删除分支「${target.name}」（共清理 ${res.deletedNodeCount} 个节点、${res.deletedAttributeCount} 个属性）`,
      });
    } catch (err) {
      setDeleteNodeModal((prev) => (prev ? { ...prev, deleting: false } : prev));
      onNotice({ state: "error", title: err instanceof Error ? err.message : "删除分支节点失败" });
    }
  };

  const fetchActiveProfileJobs = useCallback(
    async (profileId: string): Promise<PiJob[]> => {
      let list: PiJob[] = jobs;
      try {
        const res = await apiJson<{ jobs: PiJob[] }>("/jobs");
        if (Array.isArray(res.jobs)) {
          list = res.jobs;
          setJobs(res.jobs);
        }
      } catch {
        // Fallback to in-memory jobs when fetch fails
      }
      return list.filter((job) => {
        if (job.profileId !== profileId) return false;
        const st = String(job.status || "").toLowerCase();
        return st === "running" || st === "queued" || st === "pending" || Boolean(job.waitingMaintenance);
      });
    },
    [jobs],
  );

  const knownSourceFields = useMemo(() => {
    const set = new Set<string>();
    if (selectedProfile) {
      for (const b of bindings) {
        if (b.profileId === selectedProfile.id) {
          for (const f of b.textFields || []) {
            const clean = String(f || "").trim();
            if (clean) set.add(clean);
          }
        }
      }
    }
    if (profileTree && profileTree.profileId === selectedProfile?.id) {
      for (const n of profileTree.nodes || []) {
        for (const a of n.attributes || []) {
          for (const h of a.sourceFieldHints || []) {
            const clean = String(h || "").trim();
            if (clean) set.add(clean);
          }
        }
      }
    }
    for (const f of datasetFieldOptions) {
      const clean = String(f || "").trim();
      if (clean) set.add(clean);
    }
    return Array.from(set);
  }, [selectedProfile, bindings, profileTree, datasetFieldOptions]);

  const openCreateV4AttrModal = () => {
    if (!selectedNode || isSelectedNodeTerminal || locked) return;
    const maxOrder = (selectedNode.attributes || []).reduce(
      (acc, a) => Math.max(acc, Number(a.sortOrder) || 0),
      0,
    );
    setV4AttrModalError(null);
    setV4AttrModal(createEmptyV4AttrDraft(selectedNode, maxOrder + 10));
  };

  const openEditV4AttrModal = (attr: PiAttributeDef) => {
    if (!selectedNode || locked) return;
    setV4AttrModalError(null);
    setV4AttrModal(attrToV4Draft(attr, { mode: "edit", node: selectedNode }));
  };

  const openOverrideV4AttrModal = (attr: PiAttributeDef) => {
    if (!selectedNode || isSelectedNodeTerminal || isV4RouteAttr(attr) || locked) return;
    setV4AttrModalError(null);
    setV4AttrModal(attrToV4Draft(attr, { mode: "override", node: selectedNode }));
  };

  const handleJumpToSourceNode = (sourceNodeId: string, attrCode: string) => {
    if (!sourceNodeId) return;
    pendingJumpAttrCodeRef.current = attrCode;
    setSelectedNodeId(sourceNodeId);
  };

  const handleConfirmActiveJobMutation = async () => {
    if (!activeJobConfirmModal || activeJobConfirmModal.executing) return;
    setActiveJobConfirmModal((prev) => (prev ? { ...prev, executing: true } : prev));
    try {
      await activeJobConfirmModal.onConfirm();
      setActiveJobConfirmModal(null);
    } catch {
      setActiveJobConfirmModal(null);
    }
  };

  const handleToggleDisableInherited = async (
    node: PiTreeNode,
    attrCode: string,
    shouldDisable: boolean,
    attr?: PiAttributeDef,
  ) => {
    if (!selectedProfile || locked || drawerActionBusy) return;
    if (isV4Profile) {
      if (isSelectedNodeTerminal) return;
      const targetAttr = attr || (node.inheritedAttributes || []).find((a) => a.code === attrCode);
      if (targetAttr && isV4RouteAttr(targetAttr)) {
        onNotice({ state: "error", title: "根路由属性不可屏蔽" });
        return;
      }
      if (shouldDisable && targetAttr) {
        const deps = findV4AttrDependents(profileTree, v4Meta, node, targetAttr, "mask_inherited");
        if (deps.length > 0) {
          onNotice({ state: "error", title: formatV4AttrDependentsError(deps, "屏蔽") });
          return;
        }
      }
      if (!shouldDisable && targetAttr) {
        const branchCat = node.routeCanonicalName || node.name || "";
        const check = canRestoreInheritedVisualAttr(targetAttr, branchCat, v4Meta);
        if (!check.ok) {
          onNotice({ state: "error", title: check.reason });
          return;
        }
      }
    }

    const current = new Set(node.disabledAttrCodes || []);
    if (shouldDisable) current.add(attrCode);
    else current.delete(attrCode);

    const attrName = attr?.label || attrLabelByCode.get(attrCode) || attrCode;
    const executeToggle = async () => {
      setDrawerActionBusy(true);
      try {
        const res = await apiJson<{ tree: PiProfileTree }>(
          `/profiles/${encodeURIComponent(selectedProfile.id)}/nodes/${encodeURIComponent(node.id)}`,
          {
            method: "PUT",
            body: JSON.stringify({ disabledAttrCodes: Array.from(current) }),
          },
        );
        setProfileTree(res.tree);
        await Promise.all([fetchProfiles(), fetchDebugPanelData()]);
        onNotice({
          state: "success",
          title: shouldDisable ? `已在本分支屏蔽「${attrName}」` : `已恢复继承「${attrName}」`,
        });
      } catch (err) {
        onNotice({ state: "error", title: err instanceof Error ? err.message : "更新屏蔽状态失败" });
        throw err;
      } finally {
        setDrawerActionBusy(false);
      }
    };

    const activeJobs = await fetchActiveProfileJobs(selectedProfile.id);
    if (activeJobs.length > 0) {
      setActiveJobConfirmModal({
        actionLabel: shouldDisable ? `屏蔽继承属性「${attrName}」` : `恢复继承属性「${attrName}」`,
        activeJobs,
        executing: false,
        onConfirm: executeToggle,
      });
      return;
    }
    await executeToggle().catch(() => {});
  };

  const handleSaveV4Attribute = async () => {
    if (!v4AttrModal || !selectedProfile || savingAttr) return;
    const targetNode =
      (v4AttrModal.nodeId && profileTree?.root
        ? findTreeNodeById(profileTree.root, v4AttrModal.nodeId)
        : null) || selectedNode;
    if (!targetNode) return;

    const built = buildV4AttrPayload(v4AttrModal, {
      profileTree,
      targetNode,
      v4Meta,
    });
    if (built.error || !built.payload) {
      setV4AttrModalError(built.error || "属性配置校验未通过");
      return;
    }

    const snapshotDraft = v4AttrModal;
    const payload = built.payload;
    const executeSave = async () => {
      setSavingAttr(true);
      setV4AttrModalError(null);
      try {
        const res = await apiJson<{ attribute?: PiAttributeDef; tree?: PiProfileTree }>(
          `/profiles/${encodeURIComponent(selectedProfile.id)}/attributes`,
          {
            method: "POST",
            body: JSON.stringify(payload),
          },
        );
        if (res.tree) setProfileTree(res.tree);
        if (snapshotDraft.mode === "override" && res.attribute) {
          setDetailAttrState({
            attrId: res.attribute.id,
            code: res.attribute.code,
            isInherited: false,
          });
        }
        setV4AttrModal(null);
        setV4AttrModalError(null);
        onNotice({
          state: "success",
          title:
            snapshotDraft.mode === "override"
              ? `已创建本层覆写「${snapshotDraft.label.trim()}」`
              : snapshotDraft.mode === "edit"
                ? `已更新属性「${snapshotDraft.label.trim()}」`
                : `已新增属性「${snapshotDraft.label.trim()}」`,
        });
        await Promise.all([
          fetchProfiles(),
          fetchProfileTree(selectedProfile.id),
          fetchDebugPanelData(),
        ]);
      } catch (err) {
        setV4AttrModalError(err instanceof Error ? err.message : "保存属性失败");
        throw err;
      } finally {
        setSavingAttr(false);
      }
    };

    const activeJobs = await fetchActiveProfileJobs(selectedProfile.id);
    if (activeJobs.length > 0) {
      const verb =
        snapshotDraft.mode === "override"
          ? "创建本层覆写"
          : snapshotDraft.mode === "edit"
            ? "更新属性"
            : "新增属性";
      setActiveJobConfirmModal({
        actionLabel: `${verb}「${snapshotDraft.label.trim()}」`,
        activeJobs,
        executing: false,
        onConfirm: executeSave,
      });
      return;
    }
    await executeSave().catch(() => {});
  };

  const handleToggleV4AttrEnabled = async (attr: PiAttributeDef) => {
    if (!selectedProfile || !selectedNode || locked || drawerActionBusy) return;
    if (isV4RouteAttr(attr)) {
      onNotice({ state: "error", title: "根路由属性不可停用" });
      return;
    }
    const nextEnabled = !attr.enabled;
    if (!nextEnabled) {
      if (attr.imagePolicy === "on_missing") {
        onNotice({ state: "error", title: "该属性已启用视觉补全，请先在编辑中关闭看图后再停用" });
        return;
      }
      const deps = findV4AttrDependents(profileTree, v4Meta, selectedNode, attr, "disable");
      if (deps.length > 0) {
        onNotice({ state: "error", title: formatV4AttrDependentsError(deps, "停用") });
        return;
      }
    }

    const executeToggle = async () => {
      setDrawerActionBusy(true);
      try {
        const res = await apiJson<{ tree?: PiProfileTree }>(
          `/profiles/${encodeURIComponent(selectedProfile.id)}/attributes/${encodeURIComponent(attr.id)}`,
          {
            method: "PUT",
            body: JSON.stringify({ enabled: nextEnabled }),
          },
        );
        if (res.tree) setProfileTree(res.tree);
        onNotice({
          state: "success",
          title: nextEnabled ? `已启用属性「${attr.label}」` : `已停用属性「${attr.label}」`,
        });
        await Promise.all([
          fetchProfiles(),
          fetchProfileTree(selectedProfile.id),
          fetchDebugPanelData(),
        ]);
      } catch (err) {
        onNotice({ state: "error", title: err instanceof Error ? err.message : "更新属性状态失败" });
        throw err;
      } finally {
        setDrawerActionBusy(false);
      }
    };

    const activeJobs = await fetchActiveProfileJobs(selectedProfile.id);
    if (activeJobs.length > 0) {
      setActiveJobConfirmModal({
        actionLabel: nextEnabled ? `启用属性「${attr.label}」` : `停用属性「${attr.label}」`,
        activeJobs,
        executing: false,
        onConfirm: executeToggle,
      });
      return;
    }
    await executeToggle().catch(() => {});
  };

  const executeDeleteV4Attr = async (attr: PiAttributeDef) => {
    if (!selectedProfile) return;
    setDrawerActionBusy(true);
    try {
      const res = await apiJson<{ tree?: PiProfileTree }>(
        `/profiles/${encodeURIComponent(selectedProfile.id)}/attributes/${encodeURIComponent(attr.id)}`,
        { method: "DELETE" },
      );
      if (res.tree) setProfileTree(res.tree);
      setDetailAttrState(null);
      setDeleteAttrConfirmModal(null);
      onNotice({
        state: "success",
        title: attr.overridesAncestor ? `已删除覆写「${attr.label}」` : `已删除属性「${attr.label}」`,
      });
      await Promise.all([
        fetchProfiles(),
        fetchProfileTree(selectedProfile.id),
        fetchDebugPanelData(),
      ]);
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "删除属性失败" });
      throw err;
    } finally {
      setDrawerActionBusy(false);
    }
  };

  const handleRequestDeleteV4Attr = async (attr: PiAttributeDef) => {
    if (!selectedProfile || !selectedNode || locked || drawerActionBusy) return;
    if (isV4RouteAttr(attr)) {
      onNotice({ state: "error", title: "根路由属性不可删除" });
      return;
    }
    const deps = findV4AttrDependents(profileTree, v4Meta, selectedNode, attr, "delete");
    if (deps.length > 0) {
      onNotice({ state: "error", title: formatV4AttrDependentsError(deps, "删除") });
      return;
    }

    const activeJobs = await fetchActiveProfileJobs(selectedProfile.id);
    if (activeJobs.length > 0) {
      setActiveJobConfirmModal({
        actionLabel: attr.overridesAncestor ? `删除覆写「${attr.label}」` : `删除属性「${attr.label}」`,
        activeJobs,
        executing: false,
        onConfirm: () => executeDeleteV4Attr(attr),
      });
      return;
    }
    setDeleteAttrConfirmModal({ attr, deleting: false });
  };

  const handleConfirmDeleteV4Attr = async () => {
    if (!deleteAttrConfirmModal || deleteAttrConfirmModal.deleting) return;
    const target = deleteAttrConfirmModal.attr;
    setDeleteAttrConfirmModal((prev) => (prev ? { ...prev, deleting: true } : prev));
    try {
      await executeDeleteV4Attr(target);
    } catch {
      setDeleteAttrConfirmModal((prev) => (prev ? { ...prev, deleting: false } : prev));
    }
  };

  const handleSaveAttribute = async () => {
    if (!attrModal || !selectedProfile) return;
    if (!attrModal.code.trim() || !attrModal.label.trim()) {
      setAttrModalError("请填写属性编码与显示名称");
      return;
    }
    let payload: Record<string, unknown>;
    try {
      payload = buildAttributePayload({
        ...attrModal,
        nodeId: attrModal.nodeId || selectedNode?.id || selectedProfile.rootNodeId || undefined,
      });
    } catch (err) {
      setAttrModalError(err instanceof Error ? err.message : "保存属性失败");
      return;
    }

    const snapshotDraft = attrModal;
    const executeSave = async () => {
      setSavingAttr(true);
      setAttrModalError(null);
      try {
        if (snapshotDraft.adoptDiscoveryId) {
          await apiJson(`/discoveries/${encodeURIComponent(snapshotDraft.adoptDiscoveryId)}/adopt`, {
            method: "POST",
            body: JSON.stringify(payload),
          });
          onNotice({ state: "success", title: `已采纳并新增属性「${snapshotDraft.label}」` });
          await fetchDiscoveries(selectedProfile.id);
        } else {
          const res = await apiJson<{ tree?: PiProfileTree }>(
            `/profiles/${encodeURIComponent(selectedProfile.id)}/attributes`,
            {
              method: "POST",
              body: JSON.stringify(payload),
            },
          );
          if (res.tree) setProfileTree(res.tree);
          onNotice({
            state: "success",
            title: snapshotDraft.isOverride ? "已为当前节点创建属性覆写" : snapshotDraft.id ? "属性定义已更新" : "属性定义已添加",
          });
        }
        setAttrModal(null);
        setAttrModalError(null);
        await Promise.all([
          fetchProfiles(),
          fetchProfileTree(selectedProfile.id),
          fetchDebugPanelData(),
        ]);
      } catch (err) {
        setAttrModalError(err instanceof Error ? err.message : "保存属性失败");
        throw err;
      } finally {
        setSavingAttr(false);
      }
    };

    const activeJobs = await fetchActiveProfileJobs(selectedProfile.id);
    if (activeJobs.length > 0) {
      setActiveJobConfirmModal({
        actionLabel: snapshotDraft.isOverride
          ? `覆写属性「${snapshotDraft.label}」`
          : snapshotDraft.id
            ? `更新属性「${snapshotDraft.label}」`
            : `新增属性「${snapshotDraft.label}」`,
        activeJobs,
        executing: false,
        onConfirm: executeSave,
      });
      return;
    }
    await executeSave().catch(() => {});
  };

  const handleDeleteAttribute = async (attr: PiAttributeDef) => {
    if (!selectedProfile) return;
    const executeDelete = async () => {
      try {
        const res = await apiJson<{ tree?: PiProfileTree }>(
          `/profiles/${encodeURIComponent(selectedProfile.id)}/attributes/${encodeURIComponent(attr.id)}`,
          { method: "DELETE" },
        );
        if (res.tree) setProfileTree(res.tree);
        onNotice({ state: "success", title: `已删除属性「${attr.label}」` });
        await Promise.all([fetchProfiles(), fetchDebugPanelData()]);
      } catch (err) {
        onNotice({ state: "error", title: err instanceof Error ? err.message : "删除属性失败" });
        throw err;
      }
    };
    const activeJobs = await fetchActiveProfileJobs(selectedProfile.id);
    if (activeJobs.length > 0) {
      setActiveJobConfirmModal({
        actionLabel: `删除属性「${attr.label}」`,
        activeJobs,
        executing: false,
        onConfirm: executeDelete,
      });
      return;
    }
    await executeDelete().catch(() => {});
  };

  // ------------------------------------------------------------------
  // Handlers: Groups & Aliases
  // ------------------------------------------------------------------

  const handleCreateGroup = async () => {
    if (!selectedProfile || !newGroupModal || !newGroupModal.canonicalName.trim() || !newGroupModal.attrCode) return;
    try {
      const aliases = newGroupModal.aliasesText
        .split(/[,，\n]/)
        .map((s) => s.trim())
        .filter(Boolean);
      await apiJson("/groups", {
        method: "POST",
        body: JSON.stringify({
          profileId: selectedProfile.id,
          attrCode: newGroupModal.attrCode,
          scopeKey: newGroupModal.scopeKey.trim(),
          canonicalName: newGroupModal.canonicalName.trim(),
          status: "active",
          aliases,
        }),
      });
      setNewGroupModal(null);
      await Promise.all([fetchGroups(selectedProfile.id), fetchGroupAttrCounts(selectedProfile.id)]);
      await fetchProfiles();
      onNotice({ state: "success", title: "属性组已创建" });
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "创建属性组失败" });
    }
  };

  const handleApproveGroup = async (group: PiGroup) => {
    try {
      await apiJson(`/groups/${encodeURIComponent(group.id)}/approve`, { method: "POST" });
      if (selectedProfile) {
        await fetchGroups(selectedProfile.id);
        await fetchProfileTree(selectedProfile.id);
      }
      await fetchProfiles();
      onNotice({ state: "success", title: `「${group.canonicalName}」已转正生效` });
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "转正失败" });
    }
  };

  const handleAddAlias = async (group: PiGroup) => {
    const raw = (aliasDraftByGroup[group.id] || "").trim();
    if (!raw) return;
    try {
      await apiJson(`/groups/${encodeURIComponent(group.id)}/aliases`, {
        method: "POST",
        body: JSON.stringify({ rawAlias: raw }),
      });
      setAliasDraftByGroup((prev) => ({ ...prev, [group.id]: "" }));
      setAddingAliasGroupId(null);
      if (selectedProfile) await fetchGroups(selectedProfile.id);
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "添加别名失败" });
    }
  };

  const handleConfirmPromoteAlias = async () => {
    if (!promoteAliasModal || promoteAliasModal.promoting) return;
    const { group, alias } = promoteAliasModal;
    setPromoteAliasModal((prev) => (prev ? { ...prev, promoting: true, error: null } : prev));
    try {
      await apiJson<PiGroup>(
        `/groups/${encodeURIComponent(group.id)}/promote-alias/${encodeURIComponent(alias.id)}`,
        { method: "POST" },
      );
      setPromoteAliasModal(null);
      if (selectedProfile) {
        await Promise.all([fetchGroups(selectedProfile.id), fetchProfileTree(selectedProfile.id)]);
      }
      await fetchProfiles();
      onNotice({
        state: "success",
        title: `已将「${alias.rawAlias}」设为标准词（树路由保持有效）`,
      });
    } catch (err) {
      const msg = err instanceof Error ? err.message : "切换标准词失败";
      setPromoteAliasModal((prev) => (prev ? { ...prev, promoting: false, error: msg } : prev));
    }
  };

  const handleSaveEditGroup = async () => {
    if (!editGroupModal || editGroupModal.saving) return;
    const cleanName = editGroupModal.canonicalName.trim();
    const cleanCode = editGroupModal.groupCode.trim();
    if (!cleanName) {
      setEditGroupModal((prev) => (prev ? { ...prev, error: "标准名称不能为空" } : prev));
      return;
    }
    if (!cleanCode) {
      setEditGroupModal((prev) => (prev ? { ...prev, error: "组编码不能为空" } : prev));
      return;
    }
    setEditGroupModal((prev) => (prev ? { ...prev, saving: true, error: null } : prev));
    try {
      await apiJson<PiGroup>(`/groups/${encodeURIComponent(editGroupModal.group.id)}`, {
        method: "PUT",
        body: JSON.stringify({
          canonicalName: cleanName,
          groupCode: cleanCode,
        }),
      });
      setEditGroupModal(null);
      if (selectedProfile) {
        await Promise.all([fetchGroups(selectedProfile.id), fetchProfileTree(selectedProfile.id)]);
      }
      await fetchProfiles();
      onNotice({ state: "success", title: `标准名已更新为「${cleanName}」` });
    } catch (err) {
      const msg = err instanceof Error ? err.message : "更新属性组失败";
      setEditGroupModal((prev) => (prev ? { ...prev, saving: false, error: msg } : prev));
    }
  };

  const handleConfirmDeleteGroups = async () => {
    if (!deleteGroupsModal || deleteGroupsModal.deleting || deleteGroupsModal.groups.length === 0) return;
    const targets = deleteGroupsModal.groups;
    setDeleteGroupsModal((prev) => (prev ? { ...prev, deleting: true } : prev));
    try {
      if (targets.length === 1) {
        await apiJson(`/groups/${encodeURIComponent(targets[0].id)}`, { method: "DELETE" });
      } else {
        await apiJson("/groups/batch-delete", {
          method: "POST",
          body: JSON.stringify({ groupIds: targets.map((g) => g.id) }),
        });
      }
      const deletedSet = new Set(targets.map((g) => g.id));
      setSelectedGroupIds((prev) => prev.filter((id) => !deletedSet.has(id)));
      setSelectedGroupsById((prev) => {
        const next = { ...prev };
        for (const id of deletedSet) delete next[id];
        return next;
      });
      setDeleteGroupsModal(null);
      if (selectedProfile) {
        await Promise.all([
          fetchGroups(selectedProfile.id),
          fetchGroupAttrCounts(selectedProfile.id),
          fetchProfileTree(selectedProfile.id),
        ]);
      }
      await fetchProfiles();
      onNotice({
        state: "success",
        title:
          targets.length === 1
            ? `已删除属性组「${targets[0].canonicalName}」`
            : `已批量删除 ${targets.length} 个属性组`,
      });
    } catch (err) {
      setDeleteGroupsModal((prev) => (prev ? { ...prev, deleting: false } : prev));
      onNotice({ state: "error", title: err instanceof Error ? err.message : "删除属性组失败" });
    }
  };

  const handleDeleteAlias = async (aliasId: string) => {
    try {
      await apiJson(`/aliases/${encodeURIComponent(aliasId)}`, { method: "DELETE" });
      if (selectedProfile) await fetchGroups(selectedProfile.id);
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "删除别名失败" });
    }
  };

  const handleMergeGroups = async () => {
    if (!mergeModal || !mergeModal.targetGroupId) return;
    const sources = mergeModal.sourceIds.filter((id) => id !== mergeModal.targetGroupId);
    if (sources.length === 0) {
      onNotice({ state: "error", title: "请至少选择一个不同于目标组的源组" });
      return;
    }
    try {
      await apiJson("/groups/merge", {
        method: "POST",
        body: JSON.stringify({
          sourceGroupIds: sources,
          targetGroupId: mergeModal.targetGroupId,
        }),
      });
      setMergeModal(null);
      setSelectedGroupIds([]);
      setSelectedGroupsById({});
      if (selectedProfile) {
        await Promise.all([
          fetchGroups(selectedProfile.id),
          fetchGroupAttrCounts(selectedProfile.id),
          fetchProfileTree(selectedProfile.id),
        ]);
      }
      await fetchProfiles();
      onNotice({ state: "success", title: `已合并 ${sources.length} 个属性组并建立重定向` });
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "合并失败" });
    }
  };

  // ------------------------------------------------------------------
  // Handlers: Discoveries
  // ------------------------------------------------------------------

  const openAdoptModal = (disc: PiDiscovery) => {
    setAttrModalError(null);
    setAttrModal({
      ...emptyAttrDraft(selectedNode?.id || selectedProfile?.rootNodeId || undefined),
      adoptDiscoveryId: disc.id,
      code: disc.suggestedCode,
      label: disc.suggestedLabel,
      extractionHint: disc.sampleValues.length > 0 ? `示例值：${disc.sampleValues.slice(0, 4).join("、")}` : "",
    });
  };

  const openAdoptFromDebug = (item: { suggestedCode: string; suggestedLabel: string; rawValue: unknown }) => {
    setAttrModalError(null);
    setAttrModal({
      ...emptyAttrDraft(selectedNode?.id || selectedProfile?.rootNodeId || undefined),
      code: item.suggestedCode,
      label: item.suggestedLabel,
      extractionHint: item.rawValue != null ? `示例值：${String(item.rawValue)}` : "",
    });
  };

  const handleIgnoreDiscovery = async (disc: PiDiscovery) => {
    try {
      await apiJson(`/discoveries/${encodeURIComponent(disc.id)}/ignore`, { method: "POST" });
      if (selectedProfile) await fetchDiscoveries(selectedProfile.id);
      await fetchProfiles();
      onNotice({ state: "success", title: `已忽略「${disc.suggestedLabel}」` });
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "忽略失败" });
    }
  };

  // ------------------------------------------------------------------
  // Handlers: Debug Run, Bindings, Batch Jobs, Settings
  // ------------------------------------------------------------------

  const handleRunSingleDebug = async () => {
    if (!selectedProfile) {
      onNotice({ state: "error", title: "请先创建或选择属性方案" });
      return;
    }
    const imgs = debugImagesText
      .split(/\r?\n/)
      .map((s) => s.trim())
      .filter(Boolean);
    let parsedItem: Record<string, unknown> | undefined;
    if (debugItemJson.trim()) {
      try {
        const obj = JSON.parse(debugItemJson);
        if (!obj || typeof obj !== "object" || Array.isArray(obj)) {
          setDebugError("源数据结构化 JSON 必须是一个 JSON 对象");
          return;
        }
        parsedItem = obj as Record<string, unknown>;
      } catch (err) {
        setDebugError(`源数据 JSON 解析失败：${err instanceof Error ? err.message : String(err)}`);
        return;
      }
    }
    if (!debugText.trim() && imgs.length === 0 && !parsedItem) {
      onNotice({ state: "error", title: "请输入商品文本、源数据 JSON 或图片地址" });
      return;
    }
    setDebugRunning(true);
    setDebugError(null);
    setExpandedTraceCodes(new Set());
    try {
      const res = await apiJson<PiSingleRunResult>("/run-single", {
        method: "POST",
        body: JSON.stringify({
          profileId: selectedProfile.id,
          text: debugText,
          ...(parsedItem ? { item: parsedItem } : {}),
          images: imgs,
          persistResult: debugPersist,
          bypassCache: debugBypassCache,
        }),
      });
      setDebugResult(res);
      await fetchProfiles();
    } catch (err) {
      setDebugError(err instanceof Error ? err.message : String(err));
    } finally {
      setDebugRunning(false);
    }
  };

  const resetBindingForm = () => {
    setEditingBindingId(null);
    setBindingDataset("");
    setBindingTextFields([]);
    setBindingImageFields([]);
    setBindingAutoTrigger(false);
  };

  const handleStartEditBinding = (binding: PiDatasetBinding) => {
    setEditingBindingId(binding.id);
    setBindingDataset(binding.datasetName);
    setBindingTextFields([...(binding.textFields || [])]);
    setBindingImageFields([...(binding.imageFields || [])]);
    setBindingAutoTrigger(Boolean(binding.autoTrigger));
  };

  const handleSaveBinding = async () => {
    if (!selectedProfile || !bindingDataset.trim()) {
      onNotice({ state: "error", title: "请选择或输入数据集名称" });
      return;
    }
    const cleanTextFields = Array.from(
      new Set(bindingTextFields.map((s) => s.trim()).filter(Boolean)),
    );
    const cleanImageFields = Array.from(
      new Set(bindingImageFields.map((s) => s.trim()).filter(Boolean)),
    );
    setSavingBinding(true);
    try {
      if (editingBindingId) {
        await apiJson(`/bindings/${encodeURIComponent(editingBindingId)}`, {
          method: "PUT",
          body: JSON.stringify({
            datasetName: bindingDataset.trim(),
            textFields: cleanTextFields,
            imageFields: cleanImageFields,
            autoTrigger: bindingAutoTrigger,
          }),
        });
        onNotice({ state: "success", title: `已更新数据集「${bindingDataset.trim()}」绑定` });
      } else {
        await apiJson("/bindings", {
          method: "POST",
          body: JSON.stringify({
            datasetName: bindingDataset.trim(),
            profileId: selectedProfile.id,
            textFields: cleanTextFields,
            imageFields: cleanImageFields,
            autoTrigger: bindingAutoTrigger,
            enabled: true,
          }),
        });
        onNotice({ state: "success", title: "数据集绑定已保存" });
      }
      resetBindingForm();
      await fetchDebugPanelData();
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "保存绑定失败" });
    } finally {
      setSavingBinding(false);
    }
  };

  const handleRunBindingBatch = async (binding: PiDatasetBinding) => {
    try {
      await apiJson("/jobs/run-dataset", {
        method: "POST",
        body: JSON.stringify({
          profileId: binding.profileId,
          datasetName: binding.datasetName,
          ruleId: binding.ruleId,
          textFields: binding.textFields,
          imageFields: binding.imageFields,
          waitForCompletion: false,
        }),
      });
      await fetchDebugPanelData();
      onNotice({ state: "success", title: `已启动「${binding.datasetName}」批跑任务` });
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "启动批跑失败" });
    }
  };

  const handleToggleBindingAuto = async (binding: PiDatasetBinding, checked: boolean) => {
    try {
      await apiJson(`/bindings/${encodeURIComponent(binding.id)}`, {
        method: "PUT",
        body: JSON.stringify({ autoTrigger: checked }),
      });
      await fetchDebugPanelData();
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "更新自动触发失败" });
    }
  };

  const handleDeleteBinding = async (bindingId: string) => {
    try {
      await apiJson(`/bindings/${encodeURIComponent(bindingId)}`, { method: "DELETE" });
      if (editingBindingId === bindingId) resetBindingForm();
      await fetchDebugPanelData();
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "删除绑定失败" });
    }
  };

  const handleResumeJob = async (job: PiJob) => {
    if (resumingJobId) return;
    setResumingJobId(job.id);
    try {
      await apiJson<{ job: PiJob }>(`/jobs/${encodeURIComponent(job.id)}/resume`, {
        method: "POST",
        body: JSON.stringify({ waitForCompletion: false }),
      });
      await fetchDebugPanelData();
      onNotice({ state: "success", title: `已恢复任务「${job.datasetName}」` });
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "恢复任务失败" });
    } finally {
      setResumingJobId(null);
    }
  };

  // ------------------------------------------------------------------
  // Derived views (Tab 1 tree/node attributes, Tab 2 pagination & selection, Tab 4 options)
  // ------------------------------------------------------------------

  const currentNodeOwnAttrs = useMemo(() => selectedNode?.attributes || [], [selectedNode]);
  const currentNodeInheritedAttrs = useMemo(
    () => (selectedNode?.inheritedAttributes || []).filter((a) => !a.overriddenByThisNode),
    [selectedNode],
  );

  const detailAttr = useMemo<PiAttributeDef | null>(() => {
    if (!detailAttrState) return null;
    const pool = detailAttrState.isInherited ? currentNodeInheritedAttrs : currentNodeOwnAttrs;
    return (
      pool.find((a) => a.id === detailAttrState.attrId) ||
      pool.find((a) => a.code === detailAttrState.code) ||
      null
    );
  }, [detailAttrState, currentNodeOwnAttrs, currentNodeInheritedAttrs]);

  const handleOpenAttrDetail = useCallback((attr: PiAttributeDef, isInherited: boolean) => {
    setDetailAttrState({ attrId: attr.id, code: attr.code, isInherited });
  }, []);

  const handleCloseAttrDetail = useCallback(() => {
    setDetailAttrState(null);
  }, []);

  const filterAttrPredicate = useCallback(
    (attr: PiAttributeDef) => {
      if (attrTypeFilter !== "all" && attr.valueType !== attrTypeFilter) return false;
      if (isV4Profile) {
        if (attrStrategyFilter !== "all") {
          const mech = classifyV4Attribute(attr);
          if (mech.category !== attrStrategyFilter) return false;
        }
        if (attrVisualFilter !== "all") {
          const vp = resolveV4VisualPolicy(attr, selectedNode, profileTree, v4Meta, {
            isDisabled: Boolean(attr.disabledByThisNode || attr.disabledByAncestor),
          });
          if (vp.kind !== attrVisualFilter) return false;
        }
      } else {
        const strat = resolveAttrStrategy(attr);
        if (attrStrategyFilter !== "all" && strat !== attrStrategyFilter) return false;
      }
      const q = attrQuery.trim().toLowerCase();
      if (q) {
        const hay = `${attr.label} ${attr.code} ${attr.extractionHint || ""} ${attr.description || ""} ${(attr.sourceFieldHints || []).join(" ")}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    },
    [attrQuery, attrTypeFilter, attrStrategyFilter, attrVisualFilter, isV4Profile, selectedNode, profileTree, v4Meta],
  );

  const filteredOwnAttributes = useMemo(
    () => currentNodeOwnAttrs.filter(filterAttrPredicate),
    [currentNodeOwnAttrs, filterAttrPredicate],
  );

  const filteredInheritedAttributes = useMemo(
    () => (showInheritedAttrs ? currentNodeInheritedAttrs.filter(filterAttrPredicate) : []),
    [showInheritedAttrs, currentNodeInheritedAttrs, filterAttrPredicate],
  );

  const hasAttrFilters =
    Boolean(attrQuery.trim()) ||
    attrTypeFilter !== "all" ||
    attrStrategyFilter !== "all" ||
    (isV4Profile && attrVisualFilter !== "all");

  // Scope candidate attributes available to the currently edited attribute (current node + ancestors)
  const attrScopeCandidates = useMemo(() => {
    const targetNode =
      (attrModal?.nodeId && profileTree?.root ? findTreeNodeById(profileTree.root, attrModal.nodeId) : null) ||
      selectedNode;
    const byCode = new Map<string, PiAttributeDef>();
    if (targetNode) {
      for (const a of targetNode.inheritedAttributes || []) byCode.set(a.code, a);
      for (const a of targetNode.attributes || []) byCode.set(a.code, a);
    } else {
      for (const a of effectiveAttributes) byCode.set(a.code, a);
    }
    return Array.from(byCode.values()).filter((a) => a.code !== attrModal?.code);
  }, [attrModal?.nodeId, attrModal?.code, profileTree, selectedNode, effectiveAttributes]);

  const toggleNodeCollapsed = (nodeId: string) => {
    setCollapsedNodeIds((prev) => {
      const next = new Set(prev);
      if (next.has(nodeId)) next.delete(nodeId);
      else next.add(nodeId);
      return next;
    });
  };

  const toggleExpandAllNodes = () => {
    if (!profileTree?.root) return;
    if (collapsedNodeIds.size > 0) {
      setCollapsedNodeIds(new Set());
    } else {
      const allIds = collectAllNodeIds(profileTree.root).filter((id) => id !== profileTree.root.id);
      setCollapsedNodeIds(new Set(allIds));
    }
  };

  const toggleTraceRowExpanded = (code: string) => {
    setExpandedTraceCodes((prev) => {
      const next = new Set(prev);
      if (next.has(code)) next.delete(code);
      else next.add(code);
      return next;
    });
  };

  const renderTreeNode = (node: PiTreeNode) => {
    const isSelected = selectedNode?.id === node.id;
    const hasChildren = (node.children?.length || 0) > 0;
    const isCollapsed = collapsedNodeIds.has(node.id);
    const isRoot = node.parentNodeId === null;
    const routeLabel = node.routeAttrLabel || node.routeAttrCode;
    const routeTarget = node.routeCanonicalName || node.routeGroupCode || "未绑定";
    const showRouteBadge = !isRoot && Boolean(routeLabel) && node.name.trim() !== routeTarget.trim();
    const isTerminalNode = !isRoot && Boolean(v4Meta?.terminalBranches.includes(node.routeCanonicalName || node.name));
    return (
      <div key={node.id} className="pi-tree-node-wrap">
        <div
          className={`pi-tree-row ${isSelected ? "is-selected" : ""} ${!node.enabled ? "is-disabled" : ""}`}
        >
          {hasChildren ? (
            <button
              type="button"
              className="pi-tree-chevron"
              aria-label={isCollapsed ? `展开 ${node.name}` : `收起 ${node.name}`}
              aria-expanded={!isCollapsed}
              onClick={() => toggleNodeCollapsed(node.id)}
            >
              {isCollapsed ? <ChevronRight size={13} aria-hidden="true" /> : <ChevronDown size={13} aria-hidden="true" />}
            </button>
          ) : (
            <span className="pi-tree-chevron-spacer" aria-hidden="true" />
          )}

          <button
            type="button"
            className="pi-tree-select-btn"
            aria-current={isSelected ? "true" : undefined}
            onClick={() => setSelectedNodeId(node.id)}
          >
            <span className="pi-tree-name-line">
              <span className="pi-tree-name-text">{node.name}</span>
              {isTerminalNode && <span className="pi-chip">终止</span>}
              {!node.enabled && <span className="pi-chip">停用</span>}
            </span>
            {showRouteBadge && (
              <span className="pi-tree-route-badge" title={`${routeLabel} = ${routeTarget}`}>
                {routeLabel} = {routeTarget}
              </span>
            )}
          </button>

          <div className="pi-tree-row-end">
            <span className="pi-tree-count tabular-nums" title={`${node.ownAttributeCount} 个本层属性`}>
              {node.ownAttributeCount}
            </span>
            {!isV4Profile && (
              <button
                type="button"
                className="pi-tree-add-btn"
                title="新增下级分支"
                aria-label={`在 ${node.name} 下新增下级分支`}
                onClick={(e) => {
                  e.stopPropagation();
                  openCreateBranchModal(node);
                }}
              >
                <Plus size={13} aria-hidden="true" />
              </button>
            )}
          </div>
        </div>

        {hasChildren && !isCollapsed && (
          <div className="pi-tree-children">
            {node.children.map((child) => renderTreeNode(child))}
          </div>
        )}
      </div>
    );
  };

  const groupById = useMemo(() => {
    const map = new Map<string, PiGroup>();
    for (const g of Object.values(selectedGroupsById)) map.set(g.id, g);
    for (const g of groups) map.set(g.id, g);
    return map;
  }, [groups, selectedGroupsById]);

  const effectiveGroupTotal = Math.max(groupTotal, groups.length);
  const groupTotalPages = Math.max(1, Math.ceil(effectiveGroupTotal / GROUP_PAGE_SIZE));
  const visibleGroupPage = Math.min(groupPage, groupTotalPages);
  const visibleGroups = groups;

  const selectedGroupIdSet = useMemo(() => new Set(selectedGroupIds), [selectedGroupIds]);
  const visibleGroupIds = useMemo(() => visibleGroups.map((g) => g.id), [visibleGroups]);
  const allVisibleGroupsSelected = visibleGroupIds.length > 0 && visibleGroupIds.every((id) => selectedGroupIdSet.has(id));
  const someVisibleGroupsSelected = visibleGroupIds.some((id) => selectedGroupIdSet.has(id)) && !allVisibleGroupsSelected;

  useEffect(() => {
    if (groupSelectAllRef.current) {
      groupSelectAllRef.current.indeterminate = someVisibleGroupsSelected;
    }
  }, [someVisibleGroupsSelected]);

  const selectedGroupObjects = useMemo(
    () => selectedGroupIds.map((id) => groupById.get(id)).filter((g): g is PiGroup => Boolean(g)),
    [selectedGroupIds, groupById],
  );

  const selectedMergeableGroupIds = useMemo(
    () => selectedGroupObjects.filter((g) => g.status !== "merged").map((g) => g.id),
    [selectedGroupObjects],
  );

  const activeGroupsForMerge = useMemo(() => {
    const byId = new Map<string, PiGroup>();
    for (const g of selectedGroupObjects) {
      if (g.status !== "merged") byId.set(g.id, g);
    }
    for (const g of groups) {
      if (g.status !== "merged" && !byId.has(g.id)) byId.set(g.id, g);
    }
    return Array.from(byId.values());
  }, [groups, selectedGroupObjects]);

  const toggleSelectAllVisibleGroups = (checked: boolean) => {
    setSelectedGroupIds((prev) => {
      const next = new Set(prev);
      for (const id of visibleGroupIds) {
        if (checked) next.add(id);
        else next.delete(id);
      }
      return Array.from(next);
    });
    setSelectedGroupsById((prev) => {
      const next = { ...prev };
      for (const g of visibleGroups) {
        if (checked) next[g.id] = g;
        else delete next[g.id];
      }
      return next;
    });
  };

  const toggleAliasExpanded = (groupId: string) => {
    setExpandedAliasGroupIds((prev) => {
      const next = new Set(prev);
      if (next.has(groupId)) next.delete(groupId);
      else next.add(groupId);
      return next;
    });
  };

  const hasGroupFilters = Boolean(groupQuery.trim()) || groupAttrFilter !== "all" || groupStatusFilter !== "all";
  const selectedProfileBindingsCount = useMemo(
    () => (selectedProfile ? bindings.filter((b) => b.profileId === selectedProfile.id).length : 0),
    [bindings, selectedProfile],
  );

  const uniqueDatasetOptions = useMemo(() => {
    const byName = new Map<string, number>();
    for (const d of datasets) {
      const name = String(d.datasetName || "").trim();
      if (!name) continue;
      byName.set(name, (byName.get(name) || 0) + (typeof d.count === "number" ? d.count : 0));
    }
    return Array.from(byName.entries()).map(([datasetName, count]) => ({ datasetName, count }));
  }, [datasets]);

  const textFieldSelectOptions = useMemo(
    () => Array.from(new Set([...datasetFieldOptions, ...bindingTextFields])),
    [datasetFieldOptions, bindingTextFields],
  );

  const imageFieldSelectOptions = useMemo(() => {
    const suggestedSet = new Set(datasetImageSuggestions);
    const ordered = [
      ...datasetImageSuggestions,
      ...datasetFieldOptions.filter((f) => !suggestedSet.has(f)),
      ...bindingImageFields,
    ];
    return Array.from(new Set(ordered));
  }, [datasetImageSuggestions, datasetFieldOptions, bindingImageFields]);

  return (
    <section className="desktop-page-view pi-page" data-subtab={subTab} aria-label="属性中心">
      <div className="desktop-data-header-row">
        <DesktopPageHeading title="属性中心" />
        <div className="pi-heading-actions">
          {profiles.length > 0 && (
            <StudioSelect
              aria-label="当前属性方案"
              value={selectedProfile?.id ?? ""}
              getPopupContainer={() => document.body}
              onChange={(val: string) => {
                setSelectedProfileId(val);
                setSelectedNodeId("");
                setCollapsedNodeIds(new Set());
                setGroupAttrFilter("all");
                setSelectedGroupIds([]);
                setGroupAttrCounts({});
              }}
              style={{ width: 248 }}
            >
              {profiles.map((p) => {
                const isOptionV4 = detectV4Profile(
                  p,
                  p.id === profileTree?.profileId ? profileTree : null,
                  settings,
                ).isV4;
                return (
                  <StudioSelect.Option key={p.id} value={p.id}>
                    {isOptionV4 ? p.name : `${p.name} · v${p.version}`}
                  </StudioSelect.Option>
                );
              })}
            </StudioSelect>
          )}
          <StudioButton
            className="studio-button primary-button"
            disabled={locked}
            onClick={() =>
              setProfileModal({
                mode: "create",
                name: "",
                description: "",
                discoverUndiscovered: true,
              })
            }
          >
            <Plus size={13} aria-hidden="true" />
            <span>新建方案</span>
          </StudioButton>
          <StudioButton className="studio-button" disabled={loading} onClick={() => {
            if (subTab === "review") {
              review.refresh();
              void fetchProfiles().catch(error => onNotice({ state: "error", title: error.message }));
            } else if (subTab === "items") {
              setParsedItemsRefreshKey((n) => n + 1);
              void fetchProfiles().catch(error => onNotice({ state: "error", title: error.message }));
            } else if (subTab === "groups" && selectedProfile && !locked) {
              void Promise.all([
                fetchCoreBootstrapData(),
                fetchGroups(selectedProfile.id),
                fetchGroupAttrCounts(selectedProfile.id),
              ]).catch(error => onNotice({ state: "error", title: error.message }));
            } else if (subTab === "debug") {
              void Promise.all([fetchProfiles(), fetchDebugPanelData()]).catch(error =>
                onNotice({ state: "error", title: error.message }),
              );
            } else void refreshAll();
          }}>
            <RefreshCw size={14} className={loading ? "animate-spin" : undefined} aria-hidden="true" />
            <span>刷新</span>
          </StudioButton>
        </div>
      </div>

      {!loading && selectedProfile && subTab !== "review" && (
        <div className="desktop-surface-card cf-summary-strip" data-cols="4" role="region" aria-label="当前方案概览">
          <button
            type="button"
            className="cf-task-stat cf-task-stat-btn"
            data-active={subTab === "profiles" || undefined}
            data-tone={selectedProfile.stats.ownAttributeCount > 0 ? "default" : "muted"}
            aria-pressed={subTab === "profiles"}
            onClick={() => setSubTab("profiles")}
          >
            <span className="cf-task-stat-label">
              <span>属性字段</span>
            </span>
            <strong className="cf-task-stat-value tabular-nums">{formatPiCount(selectedProfile.stats.ownAttributeCount)}</strong>
          </button>

          <button
            type="button"
            className="cf-task-stat cf-task-stat-btn"
            data-active={subTab === "groups" || undefined}
            data-tone={selectedProfile.stats.groupCount > 0 ? "default" : "muted"}
            aria-pressed={subTab === "groups"}
            onClick={() => setSubTab("groups")}
          >
            <span className="cf-task-stat-label">
              <span className="cf-task-stat-dot" data-tone={selectedProfile.stats.groupCount > 0 ? "success" : "idle"} aria-hidden="true" />
              <span>标准属性组</span>
            </span>
            <strong className="cf-task-stat-value tabular-nums">{formatPiCount(selectedProfile.stats.groupCount)}</strong>
          </button>

          {hideDiscoveriesTab ? (
            <button
              type="button"
              className="cf-task-stat cf-task-stat-btn"
              data-active={subTab === "items" || undefined}
              data-tone={selectedProfile.stats.itemCount > 0 ? "default" : "muted"}
              aria-pressed={subTab === "items"}
              onClick={() => setSubTab("items")}
            >
              <span className="cf-task-stat-label">
                <span className="cf-task-stat-dot" data-tone={selectedProfile.activeReleaseId ? "success" : "idle"} aria-hidden="true" />
                <span>已解析商品</span>
                {selectedProfile.activeReleaseId && <span className="cf-task-stat-sub">已发布</span>}
              </span>
              <strong className="cf-task-stat-value tabular-nums">{formatPiCount(selectedProfile.stats.itemCount)}</strong>
            </button>
          ) : (
            <button
              type="button"
              className="cf-task-stat cf-task-stat-btn"
              data-active={subTab === "discoveries" || undefined}
              data-tone={selectedProfile.stats.openDiscoveryCount > 0 ? "accent" : "muted"}
              aria-pressed={subTab === "discoveries"}
              onClick={() => setSubTab("discoveries")}
            >
              <span className="cf-task-stat-label">
                <span className="cf-task-stat-dot" data-tone={selectedProfile.stats.openDiscoveryCount > 0 ? "accent" : "idle"} aria-hidden="true" />
                <span>待处理新发现</span>
              </span>
              <strong className="cf-task-stat-value tabular-nums">{formatPiCount(selectedProfile.stats.openDiscoveryCount)}</strong>
            </button>
          )}

          <button
            type="button"
            className="cf-task-stat cf-task-stat-btn cf-task-stat-total"
            data-active={subTab === "debug" || undefined}
            data-tone={selectedProfileBindingsCount > 0 ? "default" : "muted"}
            aria-pressed={subTab === "debug"}
            onClick={() => setSubTab("debug")}
          >
            <span className="cf-task-stat-label">
              <span>已绑定数据集</span>
            </span>
            <strong className="cf-task-stat-value tabular-nums">{formatPiCount(selectedProfileBindingsCount)}</strong>
          </button>
        </div>
      )}

      <div ref={tabsRef} className="pi-subtabs" role="tablist" aria-label="属性中心功能区">
        {(
          [
            { id: "catalog", label: "标准商品库", Icon: Layers },
            { id: "attrlib", label: "动态属性库", Icon: Sparkles },
            { id: "profiles", label: "方案与字段", Icon: Settings2 },
            { id: "items", label: "解析结果", Icon: ScanSearch },
            { id: "groups", label: "属性组与别名", Icon: Tag },
            { id: "review", label: "批量审核与发布", Icon: ClipboardCheck },
            ...(hideDiscoveriesTab
              ? []
              : [{ id: "discoveries" as const, label: "新属性发现", Icon: Sparkles, badge: totalOpenDiscoveries }]),
            { id: "debug", label: "试跑与批跑", Icon: Play },
          ] as const
        ).map(({ id, label, Icon, ...rest }) => {
          const badge = "badge" in rest ? rest.badge : 0;
          return (
            <button
              key={id}
              type="button"
              role="tab"
              aria-selected={subTab === id}
              className={`pi-subtab ${subTab === id ? "is-active" : ""}`}
              onClick={() => setSubTab(id)}
            >
              <Icon size={14} aria-hidden="true" />
              <span>{label}</span>
              {badge > 0 && <span className="pi-tab-badge tabular-nums">{formatPiCount(badge)}</span>}
            </button>
          );
        })}
      </div>

      {locked && (
        <div className={`review-warning review-line ${review.job?.status === "failed" ? "is-error" : ""}`} role="status" data-testid="review-maintenance">
          {review.job?.status === "failed" ? "执行失败，当前方案保持只读" : "当前方案维护中，暂时只读"}
          <StudioButton className="studio-button" onClick={() => {
            setSubTab("review");
            setProgressRequest(n => n + 1);
          }}>{review.job?.status === "failed" ? "查看详情" : "查看进度"}</StudioButton>
        </div>
      )}
      {loading ? (
        <div className="pi-empty-state" role="status">
          <Loader2 size={18} className="desktop-studio-spin" aria-hidden="true" />
          <span>正在加载属性中心…</span>
        </div>
      ) : (
        <div className="pi-content">
          {subTab === "catalog" && (selectedProfile
            ? <ProductIntelV5CatalogView
                profileId={selectedProfile.id}
                onNotice={onNotice}
                onJumpToAttrLibrary={(scope) => {
                  setV5AttrLibScope(scope);
                  setSubTab("attrlib");
                }}
              />
            : <div className="pi-empty-state">请先新建方案</div>)}
          {subTab === "attrlib" && (selectedProfile
            ? <ProductIntelV5AttrLibraryView
                profileId={selectedProfile.id}
                initialScope={v5AttrLibScope}
                onNotice={onNotice}
              />
            : <div className="pi-empty-state">请先新建方案</div>)}
          {subTab === "review" && (selectedProfile
            ? <ProductIntelReviewView key={selectedProfile.id} profileId={selectedProfile.id}
                session={review} onNotice={onNotice} progressRequest={progressRequest} activeReleaseId={activeId} />
            : <div className="pi-empty-state">请先新建方案</div>)}
          {subTab === "items" && (selectedProfile
            ? <ProductIntelParsedItemsView
                profileId={selectedProfile.id}
                refreshSignal={parsedItemsRefreshKey}
                copiedKey={copiedKey}
                onCopy={handleCopyText}
                onNotice={onNotice}
                onOpenInGroups={(targetAttrCode, query) => {
                  setGroupAttrFilter(targetAttrCode || "all");
                  setGroupStatusFilter("all");
                  setGroupQuery(query);
                  setDebouncedGroupQuery(query.trim());
                  setGroupPage(1);
                  setSubTab("groups");
                }}
              />
            : <div className="pi-empty-state">请先新建方案</div>)}
          <fieldset className="pi-legacy-content" disabled={locked} hidden={subTab === "catalog" || subTab === "attrlib" || subTab === "review" || subTab === "items"}>
          {/* ============================================================
              TAB 1: PROFILES & RECURSIVE ROUTING TREE ATTRIBUTES
             ============================================================ */}
          {subTab === "profiles" && (
            <>
              {profiles.length === 0 ? (
                <div className="pi-card">
                  <div className="cf-task-empty" role="status">
                    <p className="cf-task-empty-title">暂无属性方案</p>
                    <p className="cf-task-empty-desc">新建空白方案，或载入示例模板快速开始配置递归属性树。</p>
                    <div className="pi-inline-actions">
                      <StudioButton
                        className="studio-button primary-button"
                        onClick={() =>
                          setProfileModal({
                            mode: "create",
                            name: "",
                            description: "",
                            discoverUndiscovered: true,
                          })
                        }
                      >
                        <Plus size={13} aria-hidden="true" />
                        <span>新建方案</span>
                      </StudioButton>
                      <StudioButton className="studio-button" onClick={() => void handleLoadExample()}>
                        <Wand2 size={13} aria-hidden="true" />
                        <span>载入示例</span>
                      </StudioButton>
                    </div>
                  </div>
                </div>
              ) : (
                <div className="pi-profiles-layout">
                  <aside className="pi-card pi-tree-sidebar" aria-label="属性路由树">
                    <div className="pi-card-header" style={{ marginBottom: 4 }}>
                      <div className="pi-cell-title">
                        <GitBranch size={14} aria-hidden="true" />
                        <h3>路由树</h3>
                        {profileTree && (
                          <span className="pi-tree-count tabular-nums">{formatPiCount(profileTree.totalNodes)}</span>
                        )}
                      </div>
                      <div className="pi-inline-actions">
                        {profileTree && profileTree.totalNodes > 1 && (
                          <StudioButton
                            className="studio-button"
                            onClick={toggleExpandAllNodes}
                            title={collapsedNodeIds.size > 0 ? "展开全部节点" : "收起分支节点"}
                          >
                            <span>{collapsedNodeIds.size > 0 ? "展开" : "收起"}</span>
                          </StudioButton>
                        )}
                      </div>
                    </div>

                    {treeLoading && !profileTree ? (
                      <div className="pi-empty-state" role="status">
                        <Loader2 size={16} className="desktop-studio-spin" aria-hidden="true" />
                        <span>正在加载路由树…</span>
                      </div>
                    ) : profileTree?.root ? (
                      <div className="pi-tree-scroll" role="tree" aria-label="方案路由层级">
                        {renderTreeNode(profileTree.root)}
                      </div>
                    ) : (
                      <div className="cf-task-empty pi-empty-compact" role="status">
                        <p className="cf-task-empty-title">暂无节点</p>
                      </div>
                    )}
                  </aside>

                  <div className="pi-card pi-profile-detail">
                    {!selectedProfile || !selectedNode ? (
                      <div className="cf-task-empty">
                        <p className="cf-task-empty-title">正在准备节点配置</p>
                      </div>
                    ) : (
                      <>
                        <div className="pi-card-header">
                          <div className="min-w-0">
                            <nav className="pi-breadcrumb" aria-label="节点层级路径">
                              {(selectedNode.path || []).map((hop, idx) => {
                                const isLast = idx === (selectedNode.path?.length || 1) - 1;
                                return (
                                  <Fragment key={hop.nodeId}>
                                    {idx > 0 && <span className="pi-breadcrumb-sep" aria-hidden="true">›</span>}
                                    <button
                                      type="button"
                                      className={`pi-breadcrumb-btn ${isLast ? "is-current" : ""}`}
                                      aria-current={isLast ? "page" : undefined}
                                      onClick={() => setSelectedNodeId(hop.nodeId)}
                                    >
                                      {hop.name}
                                    </button>
                                  </Fragment>
                                );
                              })}
                              {isSelectedNodeTerminal && (
                                <span className="pi-chip pi-chip-warn">终止分支</span>
                              )}
                            </nav>

                            {(() => {
                              const selectedRouteTarget =
                                selectedNode.routeCanonicalName || selectedNode.routeGroupCode || "未绑定";
                              const showNodeTriggerBadge =
                                !isV4Profile &&
                                selectedNode.parentNodeId !== null &&
                                Boolean(selectedNode.routeAttrCode) &&
                                selectedNode.name.trim() !== selectedRouteTarget.trim();
                              const showRootDesc =
                                !isV4Profile &&
                                selectedNode.parentNodeId === null &&
                                Boolean(selectedProfile.description?.trim());
                              const showDisabledChip = !selectedNode.enabled;
                              if (!showNodeTriggerBadge && !showRootDesc && !showDisabledChip) {
                                return null;
                              }
                              return (
                                <div className="pi-node-meta-strip">
                                  {showNodeTriggerBadge && (
                                    <span className="pi-chip pi-chip-accent">
                                      触发：{selectedNode.routeAttrLabel || selectedNode.routeAttrCode} ={" "}
                                      {selectedRouteTarget}
                                    </span>
                                  )}
                                  {showRootDesc && (
                                    <span className="pi-muted-line" style={{ marginTop: 0 }}>
                                      {selectedProfile.description}
                                    </span>
                                  )}
                                  {showDisabledChip && <span className="pi-chip pi-chip-warn">已停用</span>}
                                </div>
                              );
                            })()}
                          </div>

                          {isV4Profile ? (
                            !isSelectedNodeTerminal && (
                              <div className="pi-inline-actions">
                                <StudioButton
                                  className="studio-button primary-button"
                                  disabled={locked}
                                  onClick={openCreateV4AttrModal}
                                >
                                  <Plus size={13} aria-hidden="true" />
                                  <span>新增属性</span>
                                </StudioButton>
                              </div>
                            )
                          ) : (
                            <div className="pi-inline-actions">
                              <StudioButton
                                className="studio-button"
                                onClick={() => openCreateBranchModal(selectedNode)}
                              >
                                <GitBranch size={13} aria-hidden="true" />
                                <span>新增下级分支</span>
                              </StudioButton>
                              {selectedNode.parentNodeId !== null ? (
                                <>
                                  <StudioButton
                                    className="studio-icon-button cf-task-row-btn cf-task-row-detail"
                                    title="编辑当前分支节点"
                                    aria-label={`编辑分支 ${selectedNode.name}`}
                                    onClick={() => openEditBranchModal(selectedNode)}
                                  >
                                    <Pencil size={13} aria-hidden="true" />
                                  </StudioButton>
                                  <StudioButton
                                    className="studio-icon-button cf-task-row-btn cf-task-row-danger"
                                    title="删除当前分支及子树"
                                    aria-label={`删除分支 ${selectedNode.name}`}
                                    onClick={() => {
                                      const stats = countSubtreeStats(selectedNode);
                                      setDeleteNodeModal({
                                        node: selectedNode,
                                        nodeCount: stats.nodeCount,
                                        attrCount: stats.attrCount,
                                        deleting: false,
                                      });
                                    }}
                                  >
                                    <Trash2 size={13} aria-hidden="true" />
                                  </StudioButton>
                                </>
                              ) : (
                                <>
                                  <label className="pi-switch-label">
                                    <span>新属性发现</span>
                                    <Switch
                                      size="small"
                                      checked={selectedProfile.discoverUndiscovered}
                                      onChange={(v) => void handleToggleProfileDiscovery(selectedProfile, v)}
                                    />
                                  </label>
                                  <StudioButton
                                    className="studio-icon-button cf-task-row-btn cf-task-row-detail"
                                    title="编辑方案信息"
                                    aria-label={`编辑方案 ${selectedProfile.name}`}
                                    onClick={() =>
                                      setProfileModal({
                                        mode: "edit",
                                        id: selectedProfile.id,
                                        name: selectedProfile.name,
                                        description: selectedProfile.description,
                                        discoverUndiscovered: selectedProfile.discoverUndiscovered,
                                      })
                                    }
                                  >
                                    <Pencil size={13} aria-hidden="true" />
                                  </StudioButton>
                                  <StudioButton
                                    className="studio-icon-button cf-task-row-btn cf-task-row-danger"
                                    title="删除方案"
                                    aria-label={`删除方案 ${selectedProfile.name}`}
                                    onClick={() => void handleDeleteProfile(selectedProfile)}
                                  >
                                    <Trash2 size={13} aria-hidden="true" />
                                  </StudioButton>
                                </>
                              )}
                              <StudioButton
                                className="studio-button primary-button"
                                onClick={() => {
                                  setAttrModalError(null);
                                  setAttrModal(emptyAttrDraft(selectedNode.id));
                                }}
                              >
                                <Plus size={13} aria-hidden="true" />
                                <span>新增属性</span>
                              </StudioButton>
                            </div>
                          )}
                        </div>

                        <div className="pi-toolbar pi-attr-filter-bar">
                          <div className="pi-toolbar-left">
                            <div className="desktop-search-box pi-search-box-unified">
                              <Search size={14} aria-hidden="true" />
                              <input
                                type="text"
                                placeholder="搜索属性、编码或源字段"
                                aria-label="搜索属性字段"
                                value={attrQuery}
                                onChange={(e) => setAttrQuery(e.target.value)}
                              />
                              {attrQuery && (
                                <button
                                  type="button"
                                  className="cf-search-clear"
                                  aria-label="清空属性搜索"
                                  title="清空属性搜索"
                                  onClick={() => setAttrQuery("")}
                                >
                                  <X size={12} aria-hidden="true" />
                                </button>
                              )}
                            </div>
                            {isV4Profile ? (
                              <>
                                <StudioSelect
                                  aria-label="按归组机制筛选"
                                  value={attrStrategyFilter}
                                  onChange={setAttrStrategyFilter}
                                  getPopupContainer={() => document.body}
                                  style={{ width: 118 }}
                                >
                                  {V4_ATTR_CATEGORY_OPTIONS.map((opt) => (
                                    <StudioSelect.Option key={opt.value} value={opt.value}>
                                      {opt.label}
                                    </StudioSelect.Option>
                                  ))}
                                </StudioSelect>
                                <StudioSelect
                                  aria-label="按视觉策略筛选"
                                  value={attrVisualFilter}
                                  onChange={setAttrVisualFilter}
                                  getPopupContainer={() => document.body}
                                  style={{ width: 118 }}
                                >
                                  {V4_VISUAL_FILTER_OPTIONS.map((opt) => (
                                    <StudioSelect.Option key={opt.value} value={opt.value}>
                                      {opt.label}
                                    </StudioSelect.Option>
                                  ))}
                                </StudioSelect>
                              </>
                            ) : (
                              <StudioSelect
                                aria-label="按抽取策略筛选"
                                value={attrStrategyFilter}
                                onChange={setAttrStrategyFilter}
                                getPopupContainer={() => document.body}
                                style={{ width: 136 }}
                              >
                                <StudioSelect.Option value="all">全部策略</StudioSelect.Option>
                                <StudioSelect.Option value="standard_guided">标准词分批</StudioSelect.Option>
                                <StudioSelect.Option value="exact_code">精确编码</StudioSelect.Option>
                                <StudioSelect.Option value="raw_only">数值/纯文本</StudioSelect.Option>
                              </StudioSelect>
                            )}
                            <StudioSelect
                              aria-label="按数据形态筛选"
                              value={attrTypeFilter}
                              onChange={setAttrTypeFilter}
                              getPopupContainer={() => document.body}
                              style={{ width: 118 }}
                            >
                              <StudioSelect.Option value="all">全部形态</StudioSelect.Option>
                              {(Object.keys(VALUE_TYPE_LABELS) as PiValueType[]).map((k) => (
                                <StudioSelect.Option key={k} value={k}>
                                  {VALUE_TYPE_LABELS[k]}
                                </StudioSelect.Option>
                              ))}
                            </StudioSelect>
                            {hasAttrFilters && (
                              <StudioButton
                                className="studio-button"
                                onClick={() => {
                                  setAttrQuery("");
                                  setAttrTypeFilter("all");
                                  setAttrStrategyFilter("all");
                                  setAttrVisualFilter("all");
                                }}
                              >
                                <span>重置</span>
                              </StudioButton>
                            )}
                          </div>
                          <div className="pi-inline-actions">
                            {selectedNode.parentNodeId !== null && currentNodeInheritedAttrs.length > 0 && (
                              <label className="pi-switch-label">
                                <span>显示上级继承属性 ({currentNodeInheritedAttrs.length})</span>
                                <Switch size="small" checked={showInheritedAttrs} onChange={setShowInheritedAttrs} />
                              </label>
                            )}
                            <span className="pi-muted-line tabular-nums" style={{ marginTop: 0 }}>
                              本层 {formatPiCount(filteredOwnAttributes.length)} / {formatPiCount(currentNodeOwnAttrs.length)} 项
                            </span>
                          </div>
                        </div>

                        {currentNodeOwnAttrs.length === 0 && filteredInheritedAttributes.length === 0 ? (
                          <div className="cf-task-empty pi-empty-compact" role="status">
                            <p className="cf-task-empty-title">
                              {isSelectedNodeTerminal ? "非主品类终止分支" : "当前节点暂无专属属性"}
                            </p>
                            {!isV4Profile && (
                              <>
                                <p className="cf-task-empty-desc">
                                  {selectedNode.parentNodeId !== null
                                    ? "分支节点只需配置增量属性；也可打开「显示上级继承属性」屏蔽或覆写父层属性。"
                                    : "添加一级品类、品牌、型号等基础属性，再按标准词向下挂载子分支。"}
                                </p>
                                <StudioButton
                                  className="studio-button primary-button"
                                  onClick={() => {
                                    setAttrModalError(null);
                                    setAttrModal(emptyAttrDraft(selectedNode.id));
                                  }}
                                >
                                  <Plus size={13} aria-hidden="true" />
                                  <span>添加属性</span>
                                </StudioButton>
                              </>
                            )}
                          </div>
                        ) : filteredOwnAttributes.length === 0 && filteredInheritedAttributes.length === 0 ? (
                          <div className="cf-task-empty pi-empty-compact" role="status">
                            <p className="cf-task-empty-title">没有匹配的属性字段</p>
                            <StudioButton
                              className="studio-button"
                              onClick={() => {
                                setAttrQuery("");
                                setAttrTypeFilter("all");
                                setAttrStrategyFilter("all");
                                setAttrVisualFilter("all");
                              }}
                            >
                              <span>重置筛选</span>
                            </StudioButton>
                          </div>
                        ) : (
                          <div className="pi-table-wrap pi-table-scroll">
                            <table className="pi-table pi-table-sticky">
                              <thead>
                                <tr>
                                  <th>属性与编码</th>
                                  <th>{isV4Profile ? "归组与解析" : "抽取策略"}</th>
                                  <th>作用域与源字段</th>
                                  <th>{isV4Profile ? "视觉策略" : "看图策略"}</th>
                                  <th>状态</th>
                                  {!isV4Profile && <th className="pi-col-actions">操作</th>}
                                </tr>
                              </thead>
                              <tbody>
                                {filteredOwnAttributes.map((attr) => {
                                  const strat = resolveAttrStrategy(attr);
                                  const v4Mech = isV4Profile ? classifyV4Attribute(attr) : null;
                                  const v4Vis = isV4Profile
                                    ? resolveV4VisualPolicy(attr, selectedNode, profileTree, v4Meta)
                                    : null;
                                  const scopeInfo = formatScopeText(
                                    attr.scopeAttrCodes,
                                    attrLabelByCode,
                                    isV4Profile,
                                    v4Mech?.category,
                                    strat,
                                  );
                                  const hints = (attr.sourceFieldHints || [])
                                    .map((s) => String(s || "").trim())
                                    .filter(Boolean);
                                  const codeCopyId = `attr:${attr.id}`;
                                  const isDetailOpen =
                                    Boolean(detailAttr) &&
                                    !detailAttrState?.isInherited &&
                                    detailAttr?.id === attr.id;
                                  return (
                                    <tr
                                      key={attr.id}
                                      tabIndex={0}
                                      data-attr-code={attr.code}
                                      className={`pi-attr-row ${isDetailOpen ? "is-detail-open" : ""}`}
                                      onClick={() => handleOpenAttrDetail(attr, false)}
                                      onKeyDown={(e) => {
                                        if (e.target !== e.currentTarget) return;
                                        if (e.key === "Enter" || e.key === " ") {
                                          e.preventDefault();
                                          handleOpenAttrDetail(attr, false);
                                        }
                                      }}
                                    >
                                      <td>
                                        <div className="pi-cell-title">
                                          <strong>{attr.label}</strong>
                                          <button
                                            type="button"
                                            className="pi-code-quiet pi-code-copy-btn"
                                            title={`点击复制编码 ${attr.code}`}
                                            onClick={(e) => {
                                              e.stopPropagation();
                                              void handleCopyText(codeCopyId, attr.code, attr.code);
                                            }}
                                          >
                                            <span>{attr.code}</span>
                                            {copiedKey === codeCopyId ? (
                                              <Check size={10} aria-hidden="true" />
                                            ) : (
                                              <Copy size={10} aria-hidden="true" />
                                            )}
                                          </button>
                                          <span className="pi-chip">{VALUE_TYPE_LABELS[attr.valueType]}</span>
                                          {attr.overridesAncestor && <span className="pi-chip pi-chip-accent">覆写上级</span>}
                                          {attr.required && <span className="pi-chip pi-chip-warn">必填</span>}
                                          {attr.multiValue && <span className="pi-chip">多值</span>}
                                        </div>
                                      </td>
                                      <td>
                                        {isV4Profile && v4Mech ? (
                                          <div className="pi-cell-title">
                                            <span
                                              className={`pi-chip ${
                                                v4Mech.tone === "accent"
                                                  ? "pi-chip-accent"
                                                  : v4Mech.tone === "ok"
                                                    ? "pi-chip-ok"
                                                    : ""
                                              }`}
                                            >
                                              {v4Mech.label}
                                            </span>
                                            {v4Mech.subLabel && (
                                              <span className="pi-cell-sub pi-sub-inline">{v4Mech.subLabel}</span>
                                            )}
                                          </div>
                                        ) : (
                                          <>
                                            <div className="pi-cell-title">
                                              <span
                                                className={`pi-chip ${
                                                  strat === "standard_guided"
                                                    ? "pi-chip-accent"
                                                    : strat === "exact_code"
                                                      ? "pi-chip-ok"
                                                      : ""
                                                }`}
                                              >
                                                {STRATEGY_SHORT_LABELS[strat]}
                                              </span>
                                              {strat === "standard_guided" && (
                                                <span className="pi-cell-sub tabular-nums" style={{ marginTop: 0 }}>
                                                  {attr.maxGroupsPerCall ?? 40}组/批
                                                </span>
                                              )}
                                            </div>
                                            <div className="pi-cell-sub">
                                              {strat === "standard_guided" && (
                                                <>
                                                  {attr.autoAliasEnabled !== false ? `自动沉淀≤${attr.autoAliasMaxLen ?? 20}字` : "不自动沉淀"}
                                                  {attr.groupingConfig?.newGroupStatus === "pending" ? " · 新组待审" : ""}
                                                </>
                                              )}
                                              {strat === "exact_code" && (
                                                <>精确词典{attr.groupingConfig?.newGroupStatus === "pending" ? " · 新组待审" : ""}</>
                                              )}
                                              {strat === "raw_only" && (
                                                <>
                                                  {attr.valueType === "numeric" && attr.parseConfig?.targetUnit
                                                    ? `单位 ${attr.parseConfig.targetUnit}`
                                                    : attr.valueType === "composite" && Array.isArray(attr.parseConfig?.subFields)
                                                      ? attr.parseConfig.subFields.map((s: any) => s.label || s.key).join("/")
                                                      : "不归组"}
                                                </>
                                              )}
                                            </div>
                                          </>
                                        )}
                                      </td>
                                      <td>
                                        <div className="pi-scope-source-cell">
                                          <span className={scopeInfo.isScoped ? "pi-cell-primary" : "pi-cell-muted"}>
                                            {scopeInfo.text}
                                          </span>
                                          {hints.length === 1 && (
                                            <span className="pi-source-pill">{hints[0]}</span>
                                          )}
                                          {hints.length >= 2 && (
                                            <span className="pi-source-count tabular-nums" title={hints.join(", ")}>
                                              {hints.length} 个源字段
                                            </span>
                                          )}
                                        </div>
                                      </td>
                                      <td>
                                        {isV4Profile && v4Vis ? (
                                          <div className="pi-cell-title" title={v4Vis.title}>
                                            {v4Vis.kind === "enabled" ? (
                                              <span className="pi-chip pi-chip-ok">{v4Vis.label}</span>
                                            ) : v4Vis.kind === "abstained" ? (
                                              <span className="pi-chip pi-chip-warn">{v4Vis.label}</span>
                                            ) : v4Vis.kind === "route_visual" ? (
                                              <span className="pi-chip pi-chip-accent">{v4Vis.label}</span>
                                            ) : v4Vis.kind === "text_only" ? (
                                              <span className="pi-chip pi-chip-textonly">{v4Vis.label}</span>
                                            ) : (
                                              <span className="pi-cell-muted">{v4Vis.label}</span>
                                            )}
                                            {v4Vis.subLabel && (
                                              <span className="pi-cell-sub pi-sub-inline">{v4Vis.subLabel}</span>
                                            )}
                                          </div>
                                        ) : (
                                          <div className="pi-cell-title">
                                            <span className={attr.imagePolicy === "never" ? "pi-cell-muted" : "pi-cell-primary"}>
                                              {IMAGE_POLICY_LABELS[attr.imagePolicy]}
                                            </span>
                                            {attr.imagePolicy !== "never" && attr.imageConfig?.requiresOcr && (
                                              <span className="pi-chip pi-chip-accent">OCR</span>
                                            )}
                                          </div>
                                        )}
                                      </td>
                                      <td className="pi-col-status">
                                        <div className="pi-status-cell">
                                          <span className={`pi-status-dot ${attr.enabled ? "is-ok" : "is-muted"}`}>
                                            {attr.enabled ? "启用" : "停用"}
                                          </span>
                                          <ChevronRight size={14} className="pi-row-chevron" aria-hidden="true" />
                                        </div>
                                      </td>
                                      {!isV4Profile && (
                                        <td className="pi-col-actions">
                                          <div className="cf-task-row-actions">
                                            <StudioButton
                                              className="studio-icon-button cf-task-row-btn cf-task-row-detail"
                                              title="编辑属性"
                                              aria-label={`编辑属性 ${attr.label}`}
                                              onClick={(e) => {
                                                e.stopPropagation();
                                                setAttrModalError(null);
                                                setAttrModal(attrToDraft(attr));
                                              }}
                                            >
                                              <Pencil size={13} aria-hidden="true" />
                                            </StudioButton>
                                            <StudioButton
                                              className="studio-icon-button cf-task-row-btn cf-task-row-danger"
                                              title="删除属性"
                                              aria-label={`删除属性 ${attr.label}`}
                                              onClick={(e) => {
                                                e.stopPropagation();
                                                void handleDeleteAttribute(attr);
                                              }}
                                            >
                                              <Trash2 size={13} aria-hidden="true" />
                                            </StudioButton>
                                          </div>
                                        </td>
                                      )}
                                    </tr>
                                  );
                                })}

                                {filteredInheritedAttributes.map((attr) => {
                                  const strat = resolveAttrStrategy(attr);
                                  const isDisabledHere = Boolean(attr.disabledByThisNode);
                                  const isDisabledUp = Boolean(attr.disabledByAncestor);
                                  const v4Mech = isV4Profile ? classifyV4Attribute(attr) : null;
                                  const v4Vis = isV4Profile
                                    ? resolveV4VisualPolicy(attr, selectedNode, profileTree, v4Meta, {
                                        isDisabled: isDisabledHere || isDisabledUp,
                                      })
                                    : null;
                                  const scopeInfo = formatScopeText(
                                    attr.scopeAttrCodes,
                                    attrLabelByCode,
                                    isV4Profile,
                                    v4Mech?.category,
                                    strat,
                                  );
                                  const hints = (attr.sourceFieldHints || [])
                                    .map((s) => String(s || "").trim())
                                    .filter(Boolean);
                                  const inhCopyId = `inh:${attr.id}`;
                                  const isDetailOpen =
                                    Boolean(detailAttr) &&
                                    Boolean(detailAttrState?.isInherited) &&
                                    detailAttr?.id === attr.id;
                                  return (
                                    <tr
                                      key={`inh_${attr.id}`}
                                      tabIndex={0}
                                      data-attr-code={attr.code}
                                      className={`pi-attr-row is-inherited-row ${
                                        isDisabledHere || isDisabledUp ? "is-inherited-disabled" : ""
                                      } ${isDetailOpen ? "is-detail-open" : ""}`}
                                      onClick={() => handleOpenAttrDetail(attr, true)}
                                      onKeyDown={(e) => {
                                        if (e.target !== e.currentTarget) return;
                                        if (e.key === "Enter" || e.key === " ") {
                                          e.preventDefault();
                                          handleOpenAttrDetail(attr, true);
                                        }
                                      }}
                                    >
                                      <td>
                                        <div className="pi-cell-title">
                                          <strong>{attr.label}</strong>
                                          <button
                                            type="button"
                                            className="pi-code-quiet pi-code-copy-btn"
                                            title={`点击复制编码 ${attr.code}`}
                                            onClick={(e) => {
                                              e.stopPropagation();
                                              void handleCopyText(inhCopyId, attr.code, attr.code);
                                            }}
                                          >
                                            <span>{attr.code}</span>
                                            {copiedKey === inhCopyId ? (
                                              <Check size={10} aria-hidden="true" />
                                            ) : (
                                              <Copy size={10} aria-hidden="true" />
                                            )}
                                          </button>
                                          <span className="pi-chip">{VALUE_TYPE_LABELS[attr.valueType]}</span>
                                          <span className="pi-chip">继承自 {attr.sourceNodeName || "上级"}</span>
                                          {isDisabledHere && <span className="pi-chip pi-chip-warn">本分支已屏蔽</span>}
                                          {!isDisabledHere && isDisabledUp && <span className="pi-chip">上级已屏蔽</span>}
                                        </div>
                                      </td>
                                      <td>
                                        {isV4Profile && v4Mech ? (
                                          <div className="pi-cell-title">
                                            <span className="pi-chip">{v4Mech.label}</span>
                                            {v4Mech.subLabel && (
                                              <span className="pi-cell-sub pi-sub-inline">{v4Mech.subLabel}</span>
                                            )}
                                          </div>
                                        ) : (
                                          <span className="pi-chip">{STRATEGY_SHORT_LABELS[strat]}</span>
                                        )}
                                      </td>
                                      <td>
                                        <div className="pi-scope-source-cell">
                                          <span className={scopeInfo.isScoped ? "pi-cell-primary" : "pi-cell-muted"}>
                                            {scopeInfo.text}
                                          </span>
                                          {hints.length === 1 && (
                                            <span className="pi-source-pill">{hints[0]}</span>
                                          )}
                                          {hints.length >= 2 && (
                                            <span className="pi-source-count tabular-nums" title={hints.join(", ")}>
                                              {hints.length} 个源字段
                                            </span>
                                          )}
                                        </div>
                                      </td>
                                      <td>
                                        {isV4Profile && v4Vis ? (
                                          <div className="pi-cell-title" title={v4Vis.title}>
                                            {v4Vis.kind === "enabled" ? (
                                              <span className="pi-chip pi-chip-ok">{v4Vis.label}</span>
                                            ) : v4Vis.kind === "abstained" ? (
                                              <span className="pi-chip pi-chip-warn">{v4Vis.label}</span>
                                            ) : v4Vis.kind === "route_visual" ? (
                                              <span className="pi-chip pi-chip-accent">{v4Vis.label}</span>
                                            ) : v4Vis.kind === "text_only" ? (
                                              <span className="pi-chip pi-chip-textonly">{v4Vis.label}</span>
                                            ) : (
                                              <span className="pi-cell-muted">{v4Vis.label}</span>
                                            )}
                                            {v4Vis.subLabel && (
                                              <span className="pi-cell-sub pi-sub-inline">{v4Vis.subLabel}</span>
                                            )}
                                          </div>
                                        ) : (
                                          <span className="pi-cell-muted">{IMAGE_POLICY_LABELS[attr.imagePolicy]}</span>
                                        )}
                                      </td>
                                      <td className="pi-col-status">
                                        <div className="pi-status-cell">
                                          <span className="pi-status-dot is-muted">
                                            {isDisabledHere || isDisabledUp ? "已屏蔽" : "继承"}
                                          </span>
                                          <ChevronRight size={14} className="pi-row-chevron" aria-hidden="true" />
                                        </div>
                                      </td>
                                      {!isV4Profile && (
                                        <td className="pi-col-actions">
                                          <div className="cf-task-row-actions">
                                            {isDisabledHere ? (
                                              <StudioButton
                                                className="studio-button"
                                                onClick={(e) => {
                                                  e.stopPropagation();
                                                  void handleToggleDisableInherited(selectedNode, attr.code, false);
                                                }}
                                              >
                                                <RotateCcw size={12} aria-hidden="true" />
                                                <span>恢复</span>
                                              </StudioButton>
                                            ) : !isDisabledUp ? (
                                              <>
                                                <StudioButton
                                                  className="studio-button"
                                                  title="在本分支屏蔽此上级属性"
                                                  onClick={(e) => {
                                                    e.stopPropagation();
                                                    void handleToggleDisableInherited(selectedNode, attr.code, true);
                                                  }}
                                                >
                                                  <Ban size={12} aria-hidden="true" />
                                                  <span>屏蔽</span>
                                                </StudioButton>
                                                <StudioButton
                                                  className="studio-button"
                                                  title="在本分支覆写此属性配置"
                                                  onClick={(e) => {
                                                    e.stopPropagation();
                                                    setAttrModalError(null);
                                                    setAttrModal(attrToDraft(attr, selectedNode.id));
                                                  }}
                                                >
                                                  <Copy size={12} aria-hidden="true" />
                                                  <span>覆写</span>
                                                </StudioButton>
                                              </>
                                            ) : null}
                                          </div>
                                        </td>
                                      )}
                                    </tr>
                                  );
                                })}
                              </tbody>
                            </table>
                          </div>
                        )}
                      </>
                    )}
                  </div>
                </div>
              )}
            </>
          )}

          {/* ============================================================
              TAB 2: GROUPS & ALIASES GOVERNANCE
             ============================================================ */}
          {subTab === "groups" && (
            <div className="pi-card">
              <div className="pi-toolbar">
                <div className="pi-toolbar-left">
                  <StudioSelect
                    aria-label="按属性筛选"
                    value={groupAttrFilter}
                    onChange={setGroupAttrFilter}
                    showSearch
                    getPopupContainer={() => document.body}
                    filterOption={matchSelectOption}
                    style={{ width: 196 }}
                  >
                    <StudioSelect.Option value="all" extra="全部属性 all">
                      全部属性
                    </StudioSelect.Option>
                    {effectiveAttributes.map((a) => {
                      const cnt = groupAttrCounts[a.code];
                      const text = `${a.label} (${a.code})${typeof cnt === "number" ? ` · ${cnt}` : ""}`;
                      return (
                        <StudioSelect.Option key={a.code} value={a.code} extra={text}>
                          {text}
                        </StudioSelect.Option>
                      );
                    })}
                  </StudioSelect>
                  <StudioSelect
                    aria-label="按状态筛选"
                    value={groupStatusFilter}
                    onChange={setGroupStatusFilter}
                    getPopupContainer={() => document.body}
                    style={{ width: 120 }}
                  >
                    <StudioSelect.Option value="all">全部状态</StudioSelect.Option>
                    <StudioSelect.Option value="active">已生效</StudioSelect.Option>
                    <StudioSelect.Option value="pending">待审核</StudioSelect.Option>
                    <StudioSelect.Option value="merged">已合并</StudioSelect.Option>
                  </StudioSelect>
                  <div className="desktop-search-box pi-search-box-unified">
                    <Search size={14} aria-hidden="true" />
                    <input
                      type="text"
                      placeholder="搜索组编码、标准名或别名..."
                      aria-label="搜索属性组"
                      value={groupQuery}
                      onChange={(e) => setGroupQuery(e.target.value)}
                    />
                    {groupQuery && (
                      <button
                        type="button"
                        className="cf-search-clear"
                        aria-label="清空搜索"
                        title="清空搜索"
                        onClick={() => setGroupQuery("")}
                      >
                        <X size={12} aria-hidden="true" />
                      </button>
                    )}
                  </div>
                </div>
                <div className="pi-inline-actions pi-toolbar-right">
                  {selectedGroupIds.length > 0 && (
                    <StudioButton
                      className="studio-button pi-btn-danger-outline"
                      onClick={() =>
                        setDeleteGroupsModal({
                          groups: selectedGroupObjects,
                          deleting: false,
                        })
                      }
                    >
                      <Trash2 size={13} aria-hidden="true" />
                      <span className="tabular-nums">批量删除 ({selectedGroupIds.length})</span>
                    </StudioButton>
                  )}
                  <StudioButton
                    className="studio-button"
                    disabled={selectedMergeableGroupIds.length < 2}
                    title={
                      selectedMergeableGroupIds.length < 2
                        ? "请至少勾选 2 个未合并的属性组"
                        : `合并 ${selectedMergeableGroupIds.length} 个属性组`
                    }
                    onClick={() => {
                      setMergeModal({
                        sourceIds: selectedMergeableGroupIds,
                        targetGroupId: selectedMergeableGroupIds[0] ?? "",
                      });
                    }}
                  >
                    <GitMerge size={13} aria-hidden="true" />
                    <span className="tabular-nums">合并重定向 ({selectedMergeableGroupIds.length})</span>
                  </StudioButton>
                  <StudioButton
                    className="studio-button primary-button"
                    disabled={!selectedProfile || effectiveAttributes.length === 0}
                    onClick={() =>
                      setNewGroupModal({
                        attrCode: groupAttrFilter !== "all" ? groupAttrFilter : (effectiveAttributes[0]?.code ?? ""),
                        scopeKey: "",
                        canonicalName: "",
                        aliasesText: "",
                      })
                    }
                  >
                    <Plus size={13} aria-hidden="true" />
                    <span>新建属性组</span>
                  </StudioButton>
                </div>
              </div>

              {selectedGroupIds.length > 0 && (
                <div className="pi-selection-bar" role="status" aria-live="polite">
                  <div className="pi-selection-bar-info tabular-nums">
                    <span>
                      已勾选 <strong>{formatPiCount(selectedGroupIds.length)}</strong> / {formatPiCount(effectiveGroupTotal)} 个属性组
                      （支持跨页保留）
                    </span>
                    <button
                      type="button"
                      className="pi-link-btn pi-link-btn-muted"
                      onClick={() => {
                        setSelectedGroupIds([]);
                        setSelectedGroupsById({});
                      }}
                    >
                      清空勾选
                    </button>
                  </div>
                </div>
              )}

              {groupsLoading && groups.length === 0 ? (
                <div className="pi-empty-state" role="status">
                  <Loader2 size={18} className="desktop-studio-spin" aria-hidden="true" />
                  <span>正在加载属性组…</span>
                </div>
              ) : groups.length === 0 ? (
                <div className="cf-task-empty" role="status">
                  {hasGroupFilters ? (
                    <>
                      <p className="cf-task-empty-title">没有找到匹配的属性组</p>
                      <p className="cf-task-empty-desc">尝试更换关键词，或重置筛选查看全部标准属性组。</p>
                      <StudioButton
                        className="studio-button"
                        onClick={() => {
                          setGroupQuery("");
                          setGroupAttrFilter("all");
                          setGroupStatusFilter("all");
                        }}
                      >
                        <span>重置筛选</span>
                      </StudioButton>
                    </>
                  ) : (
                    <>
                      <p className="cf-task-empty-title">暂无属性组词典</p>
                      <p className="cf-task-empty-desc">手动新建标准属性组，或通过试跑与批跑自动沉淀归组词典。</p>
                    </>
                  )}
                </div>
              ) : (
                <>
                  <div className="pi-table-wrap">
                    <table className="pi-table pi-table-groups">
                      <thead>
                        <tr>
                          <th className="pi-col-check">
                            <input
                              ref={groupSelectAllRef}
                              type="checkbox"
                              aria-label="全选当前页属性组"
                              title="全选当前页属性组"
                              checked={allVisibleGroupsSelected}
                              onChange={(e) => toggleSelectAllVisibleGroups(e.target.checked)}
                            />
                          </th>
                          <th className="pi-col-attr">属性与作用域</th>
                          <th className="pi-col-canonical">标准名与编码</th>
                          <th className="pi-col-status">状态</th>
                          <th>别名词典</th>
                          <th className="pi-col-actions">操作</th>
                        </tr>
                      </thead>
                      <tbody>
                        {visibleGroups.map((g) => {
                          const checked = selectedGroupIdSet.has(g.id);
                          const allAliases = g.aliases || [];
                          const isExpanded = expandedAliasGroupIds.has(g.id);
                          const hasMoreAliases = allAliases.length > ALIAS_COLLAPSE_LIMIT;
                          const shownAliases =
                            hasMoreAliases && !isExpanded ? allAliases.slice(0, ALIAS_COLLAPSE_LIMIT) : allAliases;
                          const hiddenCount = allAliases.length - shownAliases.length;
                          const isAddingHere = addingAliasGroupId === g.id;
                          return (
                            <tr key={g.id} className={checked ? "is-selected" : undefined}>
                              <td className="pi-col-check">
                                <input
                                  type="checkbox"
                                  aria-label={`选择属性组 ${g.canonicalName}`}
                                  checked={checked}
                                  onChange={(e) => {
                                    const isChecked = e.target.checked;
                                    setSelectedGroupIds((prev) =>
                                      isChecked
                                        ? prev.includes(g.id)
                                          ? prev
                                          : [...prev, g.id]
                                        : prev.filter((id) => id !== g.id),
                                    );
                                    setSelectedGroupsById((prev) => {
                                      const next = { ...prev };
                                      if (isChecked) next[g.id] = g;
                                      else delete next[g.id];
                                      return next;
                                    });
                                  }}
                                />
                              </td>
                              <td className="pi-col-attr">
                                <span className="pi-code-quiet">{g.attrCode}</span>
                                {g.scopeKey && <div className="pi-cell-sub">{g.scopeKey}</div>}
                              </td>
                              <td className="pi-col-canonical">
                                <div className="pi-cell-title">
                                  <strong>{g.canonicalName}</strong>
                                  {Boolean(g.isProfileConcept) && <span className="review-badge">方案自定义</span>}
                                  <span className="pi-code-quiet">{g.groupCode}</span>
                                </div>
                                {g.status === "merged" && g.mergedIntoGroupCode && (
                                  <div className="pi-cell-sub">重定向至 {g.mergedIntoGroupCode}</div>
                                )}
                              </td>
                              <td className="pi-col-status">
                                <span
                                  className={`pi-chip ${
                                    g.status === "active"
                                      ? "pi-chip-ok"
                                      : g.status === "pending"
                                        ? "pi-chip-warn"
                                        : ""
                                  }`}
                                >
                                  {g.status === "active" ? "已生效" : g.status === "pending" ? "待审核" : "已合并"}
                                </span>
                              </td>
                              <td>
                                <div className="pi-alias-list">
                                  {shownAliases.map((a) => {
                                    const isCanon = a.rawAlias.trim() === g.canonicalName.trim();
                                    const isAuto = a.source !== "manual";
                                    const hitCount = typeof a.hitCount === "number" ? a.hitCount : 1;
                                    return (
                                      <span
                                        key={a.id}
                                        className={`pi-alias-chip ${isCanon ? "is-canonical" : ""} ${isAuto ? "is-auto" : ""}`}
                                        title={`${isCanon ? "当前标准词" : isAuto ? "自动沉淀近义词" : "手动别名"} · 命中 ${hitCount} 次`}
                                      >
                                        <span>{a.rawAlias}</span>
                                        <span className="pi-alias-hit tabular-nums">· {formatPiCount(hitCount)}</span>
                                        {isAuto && !isCanon && <span className="pi-alias-source-tag">自动</span>}
                                        {!isCanon && g.status !== "merged" && (
                                          <button
                                            type="button"
                                            className="pi-alias-promote-btn"
                                            title="设为标准词（保留原标准词与频次，树路由不断）"
                                            aria-label={`将 ${a.rawAlias} 设为标准词`}
                                            onClick={() =>
                                              setPromoteAliasModal({
                                                group: g,
                                                alias: a,
                                                promoting: false,
                                                error: null,
                                              })
                                            }
                                          >
                                            <Star size={10} aria-hidden="true" />
                                            <span>设为标准词</span>
                                          </button>
                                        )}
                                        {g.status !== "merged" && (
                                          <button
                                            type="button"
                                            className="pi-alias-del"
                                            title="删除别名"
                                            aria-label={`删除别名 ${a.rawAlias}`}
                                            onClick={() => void handleDeleteAlias(a.id)}
                                          >
                                            <X size={11} aria-hidden="true" />
                                          </button>
                                        )}
                                      </span>
                                    );
                                  })}
                                  {hasMoreAliases && (
                                    <button
                                      type="button"
                                      className="pi-alias-toggle-btn tabular-nums"
                                      onClick={() => toggleAliasExpanded(g.id)}
                                    >
                                      {isExpanded ? "收起" : `+${hiddenCount} 展开`}
                                    </button>
                                  )}
                                  {g.status !== "merged" && (
                                    isAddingHere ? (
                                      <div className="pi-alias-add">
                                        <input
                                          autoFocus
                                          className="desktop-field-input pi-alias-input"
                                          placeholder="输入别名回车"
                                          aria-label={`为 ${g.canonicalName} 新增别名`}
                                          value={aliasDraftByGroup[g.id] ?? ""}
                                          onChange={(e) =>
                                            setAliasDraftByGroup((prev) => ({ ...prev, [g.id]: e.target.value }))
                                          }
                                          onKeyDown={(e) => {
                                            if (e.key === "Enter") {
                                              e.preventDefault();
                                              void handleAddAlias(g);
                                            } else if (e.key === "Escape") {
                                              setAddingAliasGroupId(null);
                                            }
                                          }}
                                          onBlur={() => {
                                            if (!(aliasDraftByGroup[g.id] || "").trim()) {
                                              setAddingAliasGroupId(null);
                                            }
                                          }}
                                        />
                                        <StudioButton
                                          className="studio-icon-button cf-task-row-btn pi-alias-add-btn"
                                          title="确认添加别名"
                                          aria-label={`确认添加别名到 ${g.canonicalName}`}
                                          onClick={() => void handleAddAlias(g)}
                                        >
                                          <Check size={12} aria-hidden="true" />
                                        </StudioButton>
                                        <StudioButton
                                          className="studio-icon-button cf-task-row-btn pi-alias-add-btn"
                                          title="取消"
                                          aria-label="取消新增别名"
                                          onClick={() => setAddingAliasGroupId(null)}
                                        >
                                          <X size={12} aria-hidden="true" />
                                        </StudioButton>
                                      </div>
                                    ) : (
                                      <button
                                        type="button"
                                        className="pi-alias-trigger-btn"
                                        aria-label={`为 ${g.canonicalName} 添加别名`}
                                        onClick={() => setAddingAliasGroupId(g.id)}
                                      >
                                        <Plus size={11} aria-hidden="true" />
                                        <span>添加</span>
                                      </button>
                                    )
                                  )}
                                </div>
                              </td>
                              <td className="pi-col-actions">
                                <div className="cf-task-row-actions">
                                  {g.status === "pending" && (
                                    <StudioButton
                                      className="studio-button primary-button"
                                      onClick={() => void handleApproveGroup(g)}
                                    >
                                      <Check size={13} aria-hidden="true" />
                                      <span>转正</span>
                                    </StudioButton>
                                  )}
                                  {g.status !== "merged" && (
                                    <StudioButton
                                      className="studio-icon-button cf-task-row-btn cf-task-row-detail"
                                      title="编辑标准名与编码"
                                      aria-label={`编辑属性组 ${g.canonicalName}`}
                                      onClick={() =>
                                        setEditGroupModal({
                                          group: g,
                                          canonicalName: g.canonicalName,
                                          groupCode: g.groupCode,
                                          saving: false,
                                          error: null,
                                        })
                                      }
                                    >
                                      <Pencil size={13} aria-hidden="true" />
                                    </StudioButton>
                                  )}
                                  {g.status !== "merged" && activeGroupsForMerge.length > 1 && (
                                    <StudioButton
                                      className="studio-icon-button cf-task-row-btn"
                                      onClick={() => {
                                        const other = activeGroupsForMerge.find(
                                          (x) => x.id !== g.id && x.attrCode === g.attrCode && x.scopeKey === g.scopeKey,
                                        );
                                        setMergeModal({
                                          sourceIds: [g.id],
                                          targetGroupId: other?.id ?? "",
                                        });
                                      }}
                                      title="合并到其他组"
                                      aria-label={`合并属性组 ${g.canonicalName}`}
                                    >
                                      <GitMerge size={13} aria-hidden="true" />
                                    </StudioButton>
                                  )}
                                  <StudioButton
                                    className="studio-icon-button cf-task-row-btn cf-task-row-danger"
                                    title="删除属性组"
                                    aria-label={`删除属性组 ${g.canonicalName}`}
                                    onClick={() =>
                                      setDeleteGroupsModal({
                                        groups: [g],
                                        deleting: false,
                                      })
                                    }
                                  >
                                    <Trash2 size={13} aria-hidden="true" />
                                  </StudioButton>
                                </div>
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>

                  <StudioPagination
                    className="pi-groups-pagination"
                    page={visibleGroupPage}
                    totalPages={groupTotalPages}
                    totalItems={effectiveGroupTotal}
                    itemUnit="个属性组"
                    ariaLabel="属性组列表分页"
                    onPageChange={setGroupPage}
                    hideControlsWhenSinglePage
                  />
                </>
              )}
            </div>
          )}

          {/* ============================================================
              TAB 3: OPEN-SCHEMA DISCOVERY INBOX
             ============================================================ */}
          {subTab === "discoveries" && (
            <div className="pi-card">
              <div className="pi-toolbar">
                <div className="pi-toolbar-left">
                  <StudioSelect
                    aria-label="按发现状态筛选"
                    value={discoveryStatusFilter}
                    onChange={setDiscoveryStatusFilter}
                    getPopupContainer={() => document.body}
                    style={{ width: 140 }}
                  >
                    <StudioSelect.Option value="open">待处理</StudioSelect.Option>
                    <StudioSelect.Option value="adopted">已采纳</StudioSelect.Option>
                    <StudioSelect.Option value="ignored">已忽略</StudioSelect.Option>
                    <StudioSelect.Option value="all">全部状态</StudioSelect.Option>
                  </StudioSelect>
                </div>
                <span className="pi-muted-line tabular-nums">共 {formatPiCount(discoveries.length)} 条候选属性</span>
              </div>

              {discoveries.length === 0 ? (
                <div className="cf-task-empty" role="status">
                  <p className="cf-task-empty-title">
                    {discoveryStatusFilter === "open" ? "当前没有待处理的新属性" : "暂无该状态下的发现记录"}
                  </p>
                  <p className="cf-task-empty-desc">
                    {discoveryStatusFilter === "open"
                      ? "开启「开放新属性发现」并运行试跑或批跑后，未定义候选字段会自动汇总于此。"
                      : "切换状态筛选查看其他候选记录。"}
                  </p>
                  {discoveryStatusFilter !== "all" && (
                    <StudioButton className="studio-button" onClick={() => setDiscoveryStatusFilter("all")}>
                      <span>查看全部状态</span>
                    </StudioButton>
                  )}
                </div>
              ) : (
                <div className="pi-table-wrap">
                  <table className="pi-table">
                    <thead>
                      <tr>
                        <th>建议属性</th>
                        <th className="cf-th-num">出现频次</th>
                        <th>示例值</th>
                        <th>原文与视觉证据</th>
                        <th>状态</th>
                        <th className="pi-col-actions">操作</th>
                      </tr>
                    </thead>
                    <tbody>
                      {discoveries.map((d) => (
                        <tr key={d.id}>
                          <td>
                            <div className="pi-cell-title">
                              <strong>{d.suggestedLabel}</strong>
                              <span className="pi-code-quiet">{d.suggestedCode}</span>
                            </div>
                          </td>
                          <td className="cf-cell-num tabular-nums">
                            <span className="cf-task-rows-value">{formatPiCount(d.occurrenceCount)}</span>
                          </td>
                          <td>
                            <div className="pi-alias-list">
                              {d.sampleValues.slice(0, 6).map((v, idx) => (
                                <span key={idx} className="pi-alias-chip">{v}</span>
                              ))}
                            </div>
                          </td>
                          <td>
                            {d.sampleEvidences.slice(0, 2).map((ev, idx) => (
                              <div key={idx} className="pi-cell-sub">
                                [{ev.source === "image" ? "看图" : "文本"}] {ev.evidence || ev.rawValue}
                              </div>
                            ))}
                          </td>
                          <td>
                            <span
                              className={`pi-chip ${
                                d.status === "adopted" ? "pi-chip-ok" : d.status === "open" ? "pi-chip-warn" : ""
                              }`}
                            >
                              {d.status === "open"
                                ? "待处理"
                                : d.status === "adopted"
                                  ? `已采纳 (${d.adoptedAttrCode})`
                                  : "已忽略"}
                            </span>
                          </td>
                          <td className="pi-col-actions">
                            {d.status === "open" && (
                              <div className="cf-task-row-actions">
                                <StudioButton
                                  className="studio-button primary-button"
                                  onClick={() => openAdoptModal(d)}
                                >
                                  <CheckCircle2 size={13} aria-hidden="true" />
                                  <span>采纳并配置</span>
                                </StudioButton>
                                <StudioButton
                                  className="studio-button"
                                  onClick={() => void handleIgnoreDiscovery(d)}
                                >
                                  <span>忽略</span>
                                </StudioButton>
                              </div>
                            )}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </div>
          )}

          {/* ============================================================
              TAB 4: SINGLE DEBUG + BATCH BINDINGS + MODEL SETTINGS
             ============================================================ */}
          {subTab === "debug" && (
            <div className="pi-debug-stack">
              {/* 1. Single-item live test/debug */}
              <div className="pi-card">
                <div className="pi-card-header">
                  <h3>单条试跑调试</h3>
                  <div className="pi-inline-actions">
                    <label className="pi-switch-label">
                      <span>持久化结果</span>
                      <Switch size="small" checked={debugPersist} onChange={setDebugPersist} />
                    </label>
                    <label className="pi-switch-label">
                      <span>跳过缓存</span>
                      <Switch size="small" checked={debugBypassCache} onChange={setDebugBypassCache} />
                    </label>
                    <StudioButton
                      className="studio-button primary-button"
                      disabled={debugRunning || !selectedProfile}
                      onClick={() => void handleRunSingleDebug()}
                    >
                      {debugRunning ? <Loader2 size={13} className="desktop-studio-spin" aria-hidden="true" /> : <Play size={13} aria-hidden="true" />}
                      <span>{debugRunning ? "执行中…" : "开始试跑"}</span>
                    </StudioButton>
                  </div>
                </div>

                <div className="pi-grid-2">
                  <div className="pi-field">
                    <label>商品文本</label>
                    <textarea
                      rows={5}
                      className="desktop-field-input"
                      placeholder="粘贴商品标题、规格或详情文本"
                      value={debugText}
                      onChange={(e) => setDebugText(e.target.value)}
                    />
                  </div>
                  <div className="pi-field">
                    <label>商品图片（每行一个 URL、本地路径或 data URL）</label>
                    <textarea
                      rows={5}
                      className="desktop-field-input"
                      placeholder="https://example.com/item-front.jpg"
                      value={debugImagesText}
                      onChange={(e) => setDebugImagesText(e.target.value)}
                    />
                  </div>
                </div>

                <div style={{ marginTop: 8 }}>
                  <button
                    type="button"
                    className="pi-collapse-btn"
                    onClick={() => setShowDebugItemJson((v) => !v)}
                  >
                    {showDebugItemJson ? <ChevronDown size={13} aria-hidden="true" /> : <ChevronRight size={13} aria-hidden="true" />}
                    <span>源数据结构化 JSON（可选，测试 0 LLM 词典快车道）</span>
                  </button>
                  {showDebugItemJson && (
                    <div className="pi-field" style={{ marginTop: 6 }}>
                      <textarea
                        rows={3}
                        className="desktop-field-input"
                        placeholder='例如：{"category_name": "箱包", "brand_name": "爱马仕", "title": "爱马仕 Birkin 30"}'
                        value={debugItemJson}
                        onChange={(e) => setDebugItemJson(e.target.value)}
                      />
                    </div>
                  )}
                </div>

                {debugError && <div className="pi-error-banner" role="alert">{debugError}</div>}

                {debugResult && (() => {
                  const isV4Run = isV4SingleRunResult(debugResult);
                  const calls = debugResult.calls || debugResult.trace?.calls;
                  const visualTrace = debugResult.trace?.visual;
                  const visualSlots = visualTrace?.slots || {};
                  const visualAppliedCount = Object.values(visualSlots).filter((s) => s?.applied).length;
                  const routeTrace = debugResult.trace?.route;
                  const matchedPath = debugResult.matchedNodePath || debugResult.trace?.matchedNodePath || [];
                  const latencyMs =
                    typeof debugResult.latencyMs === "number"
                      ? debugResult.latencyMs
                      : typeof debugResult.trace?.totalLatencyMs === "number"
                        ? debugResult.trace.totalLatencyMs
                        : null;
                  const discovered = debugResult.discoveredAttributes || [];
                  const oovEvidences = debugResult.oovEvidences || [];
                  return (
                  <div className="pi-trace-stack">
                    {/* Matched Tree Route Trail Bar */}
                    {Array.isArray(matchedPath) && matchedPath.length > 0 && (
                        <div className="pi-route-trail" role="region" aria-label="路由命中路径">
                          <span className="pi-route-trail-label">路由命中路径</span>
                          {matchedPath.map((hop, idx) => {
                            const attrTraceMap = debugResult.trace?.attributes || debugResult.trace?.step3Grouping || {};
                            const hopAttrTrace = hop.routeAttrCode ? attrTraceMap[hop.routeAttrCode] : undefined;
                            const viaText = isV4Run
                              ? idx > 0
                                ? hop.terminal
                                  ? "终止分支"
                                  : routeTrace?.method
                                    ? formatV4RouteMethod(routeTrace.method)
                                    : ""
                                : ""
                              : formatHopVia(hop.matchedVia, hopAttrTrace?.chunkCount);
                            const hopLabel =
                              hop.routeCanonicalName || hop.routeGroupName || hop.nodeName || hop.name || hop.nodeId;
                            return (
                              <Fragment key={`${hop.nodeId}_${idx}`}>
                                {idx > 0 && <ArrowRight size={13} className="pi-route-arrow" aria-hidden="true" />}
                                <span className="pi-route-hop">
                                  <span>{hopLabel}</span>
                                  {viaText && <span className="pi-route-hop-via">({viaText})</span>}
                                </span>
                              </Fragment>
                            );
                          })}
                        </div>
                      )}

                    {/* Execution Summary */}
                    <div className="pi-trace-summary">
                      {isV4Run ? (
                        <>
                          <span className="pi-chip pi-chip-accent">{visualTrace ? "v4.2" : "v4"}</span>
                          {debugResult.category && <span className="pi-chip">品类：{debugResult.category}</span>}
                          {routeTrace?.method && (
                            <span className="pi-chip">
                              {formatV4RouteMethod(routeTrace.method)}
                              {(calls?.calls4b ?? 0) > 0 ? ` · ${calls?.calls4b}次` : ""}
                            </span>
                          )}
                          <span className="pi-chip tabular-nums">
                            {debugResult.trace?.extract?.terminal
                              ? "终止跳过 9B"
                              : `9B 文本 ${calls?.calls9bText ?? 0} 次`}
                          </span>
                          <span
                            className={`pi-chip ${
                              (calls?.calls9bVisual ?? 0) > 0 || visualAppliedCount > 0 ? "pi-chip-ok" : ""
                            }`}
                          >
                            <ImageIcon size={12} aria-hidden="true" />
                            {visualTrace
                              ? (calls?.calls9bVisual ?? 0) > 0 || visualTrace.stage === "completed"
                                ? `9B 联合视觉 · 补全 ${visualAppliedCount} 槽`
                                : formatV4VisualStage(visualTrace.stage)
                              : (calls?.calls4bImage ?? 0) > 0
                                ? `4B 选图 ${calls?.calls4bImage} 次`
                                : "未触发看图"}
                          </span>
                          {debugResult.m2ReleaseId && (
                            <span className="pi-chip pi-chip-ok" title={debugResult.m2ReleaseId}>
                              M2 投影 · {shortDigest(debugResult.m2ReleaseId, 10)}
                            </span>
                          )}
                          {oovEvidences.length > 0 && (
                            <span className="pi-chip pi-chip-warn tabular-nums">OOV {oovEvidences.length} 条</span>
                          )}
                          {latencyMs !== null && (
                            <span className="pi-chip tabular-nums">耗时 {Math.round(latencyMs)} ms</span>
                          )}
                        </>
                      ) : (
                        <>
                          {typeof debugResult.profileVersion === "number" && (
                            <span className="pi-chip tabular-nums">方案 v{debugResult.profileVersion}</span>
                          )}
                          <span className="pi-chip">{debugResult.cacheHit ? "命中内容缓存" : "实时推理"}</span>
                          {typeof debugResult.trace?.totalLlmCalls === "number" && (
                            <span className="pi-chip tabular-nums">模型调用 {debugResult.trace.totalLlmCalls} 次</span>
                          )}
                          {latencyMs !== null && (
                            <span className="pi-chip tabular-nums">耗时 {Math.round(latencyMs)} ms</span>
                          )}
                          <span className={`pi-chip ${debugResult.trace?.step2Image?.triggered ? "pi-chip-accent" : ""}`}>
                            <ImageIcon size={12} aria-hidden="true" />
                            {debugResult.trace?.step2Image?.triggered
                              ? `看图补抽 (${debugResult.trace.step2Image.budgetMode === "ocr" ? "OCR高预算" : "标准低预算"} · ${debugResult.trace.step2Image.imageCount}张 · 补全 ${debugResult.trace.step2Image.filledAttrCodes.length} 项)`
                              : "未触发看图"}
                          </span>
                        </>
                      )}
                    </div>

                    {/* Unified Attributes + Grouping + Per-Attribute Trace Table */}
                    <div className="pi-table-wrap">
                      <table className="pi-table">
                        <thead>
                          <tr>
                            <th>{isV4Run ? "属性" : "属性与层级"}</th>
                            <th>提取原值与标准化</th>
                            <th>来源与状态</th>
                            <th>{isV4Run ? "M2 投影与视觉轨迹" : "归组与执行轨迹"}</th>
                            <th className="pi-col-actions">详情</th>
                          </tr>
                        </thead>
                        <tbody>
                          {Object.values(debugResult.attributes || {}).map((attr) => {
                            const attrTraceMap = debugResult.trace?.attributes || debugResult.trace?.step3Grouping || {};
                            const gTrace = attrTraceMap[attr.code];
                            const grp = debugResult.groups?.[attr.code];
                            const vSlot = visualSlots[attr.code];
                            const isTraceOpen = expandedTraceCodes.has(attr.code);
                            const attrLabel = attr.label || attrLabelByCode.get(attr.code) || attr.code;
                            const rawDisplay = formatVal(attr.rawValue ?? attr.value);
                            const stdVal = isV4Run ? attr.value : attr.normalizedValue;
                            const stdDisplay = stdVal != null ? formatVal(stdVal) : "";
                            const evidenceText = attr.evidence || attr.span || "";
                            return (
                              <Fragment key={attr.code}>
                                <tr>
                                  <td>
                                    <div className="pi-cell-title">
                                      <strong>{attrLabel}</strong>
                                      <span className="pi-code-quiet">{attr.code}</span>
                                    </div>
                                    {!isV4Run && (gTrace?.nodeName || gTrace?.strategy) && (
                                      <div className="pi-cell-title" style={{ marginTop: 3 }}>
                                        {gTrace?.nodeName && <span className="pi-chip">{gTrace.nodeName}</span>}
                                        {gTrace?.strategy && (
                                          <span className="pi-chip">{STRATEGY_SHORT_LABELS[gTrace.strategy]}</span>
                                        )}
                                      </div>
                                    )}
                                  </td>
                                  <td>
                                    <div>{rawDisplay}</div>
                                    {stdDisplay && stdDisplay !== rawDisplay && (
                                      <div className="pi-cell-sub">标准：{stdDisplay}</div>
                                    )}
                                    {attr.parsedValue !== null &&
                                      attr.parsedValue !== undefined &&
                                      typeof attr.parsedValue === "object" && (
                                        <div className="pi-cell-sub">{formatVal(attr.parsedValue)}</div>
                                      )}
                                  </td>
                                  <td>
                                    <div className="pi-cell-title">
                                      <span
                                        className={`pi-chip ${
                                          attr.source === "image" ||
                                          attr.source === "source_field" ||
                                          attr.source === "structured" ||
                                          attr.m2RuleFilled
                                            ? "pi-chip-accent"
                                            : ""
                                        }`}
                                      >
                                        {isV4Run
                                          ? formatV4AttrSource(attr.source, attr.m2RuleFilled)
                                          : attr.source === "image"
                                            ? "看图"
                                            : attr.source === "source_field"
                                              ? "源字段"
                                              : "文本"}
                                      </span>
                                      <span
                                        className={`pi-chip ${
                                          attr.status === "ok"
                                            ? "pi-chip-ok"
                                            : attr.status === "unit_suspect" ||
                                                attr.status === "ambiguous" ||
                                                attr.status === "unverifiable"
                                              ? "pi-chip-warn"
                                              : ""
                                        }`}
                                      >
                                        {ATTR_STATUS_LABELS[attr.status] || attr.status}
                                      </span>
                                    </div>
                                    {(attr.warning || attr.abstainReason) && (
                                      <div className="pi-cell-sub">{attr.warning || attr.abstainReason}</div>
                                    )}
                                  </td>
                                  <td>
                                    {isV4Run ? (
                                      <>
                                        <div className="pi-cell-title">
                                          {grp ? (
                                            <span className={`pi-chip ${grp.isPendingOov ? "pi-chip-warn" : "pi-chip-ok"}`}>
                                              {grp.isPendingOov ? "待审 OOV" : "M2 归组"}
                                            </span>
                                          ) : null}
                                          {attr.m2RuleFilled && <span className="pi-chip pi-chip-ok">M2 规则补全</span>}
                                          {vSlot && (
                                            <span className={`pi-chip ${vSlot.applied ? "pi-chip-ok" : ""}`}>
                                              {vSlot.applied
                                                ? `视觉补全 · ${formatVisualPart(vSlot.part)}`
                                                : formatV4VisualReason(
                                                    vSlot.projectionReason || vSlot.visualReason || vSlot.reason,
                                                  )}
                                            </span>
                                          )}
                                          {!grp && !vSlot && !attr.m2RuleFilled && (
                                            <span className="cf-task-rows-empty">-</span>
                                          )}
                                        </div>
                                        {grp?.groupCode && (
                                          <div className="pi-cell-sub">
                                            {grp.canonicalName} · <span className="pi-code-quiet">{shortDigest(grp.groupCode, 14)}</span>
                                          </div>
                                        )}
                                      </>
                                    ) : gTrace ? (
                                      <>
                                        <div className="pi-cell-title">
                                          <span className="pi-cell-primary">{PATH_LABELS[gTrace.path] || gTrace.path}</span>
                                          {typeof gTrace.chunkCount === "number" && gTrace.chunkCount > 0 && (
                                            <span className="pi-chip tabular-nums">{gTrace.chunkCount} 批</span>
                                          )}
                                          {gTrace.tieBreakerCalled && (
                                            <span className="pi-chip pi-chip-warn">多批终审</span>
                                          )}
                                          {gTrace.autoAliasAdded && gTrace.autoAliasTerm && (
                                            <span className="pi-chip pi-chip-ok">+别名：{gTrace.autoAliasTerm}</span>
                                          )}
                                        </div>
                                        {grp?.groupCode && (
                                          <div className="pi-cell-sub">
                                            {grp.canonicalName} · <span className="pi-code-quiet">{grp.groupCode}</span>
                                            {typeof gTrace.latencyMs === "number" ? ` · ${Math.round(gTrace.latencyMs)}ms` : ""}
                                          </div>
                                        )}
                                        {!grp?.groupCode && typeof gTrace.latencyMs === "number" && (
                                          <div className="pi-cell-sub tabular-nums">{Math.round(gTrace.latencyMs)} ms</div>
                                        )}
                                      </>
                                    ) : (
                                      <span className="cf-task-rows-empty">-</span>
                                    )}
                                  </td>
                                  <td className="pi-col-actions">
                                    <StudioButton
                                      className="studio-button"
                                      onClick={() => toggleTraceRowExpanded(attr.code)}
                                    >
                                      <span>{isTraceOpen ? "收起" : "轨迹"}</span>
                                    </StudioButton>
                                  </td>
                                </tr>
                                {isTraceOpen && (isV4Run || gTrace) && (
                                  <tr className="pi-trace-detail-row">
                                    <td colSpan={5}>
                                      {isV4Run ? (
                                        <div className="pi-trace-kv-grid tabular-nums">
                                          <span>
                                            来源：<strong>{formatV4AttrSource(attr.source, attr.m2RuleFilled)}</strong>
                                          </span>
                                          {attr.sourceField && (
                                            <span>
                                              源字段：<strong>{attr.sourceField}</strong>
                                            </span>
                                          )}
                                          {attr.conceptId && (
                                            <span>
                                              概念：<strong>{attr.conceptId}</strong>
                                            </span>
                                          )}
                                          {grp?.groupCode && (
                                            <span>
                                              组编码：<strong>{grp.groupCode}</strong>
                                            </span>
                                          )}
                                          {grp?.scopeKey && (
                                            <span>
                                              作用域：<strong>{grp.scopeKey}</strong>
                                            </span>
                                          )}
                                          {attr.m2RuleId && (
                                            <span>
                                              M2 规则：<strong>{attr.m2RuleId}</strong>
                                            </span>
                                          )}
                                          {vSlot && (
                                            <span>
                                              视觉：
                                              <strong>
                                                {formatVisualPart(vSlot.part)} ·{" "}
                                                {formatV4VisualReason(
                                                  vSlot.projectionReason || vSlot.visualReason || vSlot.reason,
                                                )}
                                              </strong>
                                            </span>
                                          )}
                                          {attr.abstainReason && (
                                            <span>
                                              弃权原因：<strong>{attr.abstainReason}</strong>
                                            </span>
                                          )}
                                          {evidenceText && (
                                            <span>
                                              原文：<strong>{evidenceText}</strong>
                                            </span>
                                          )}
                                        </div>
                                      ) : gTrace ? (
                                        <div className="pi-trace-kv-grid tabular-nums">
                                          <span>
                                            策略：<strong>{gTrace.strategy ? STRATEGY_LABELS[gTrace.strategy] : "-"}</strong>
                                          </span>
                                          <span>
                                            路径：<strong>{PATH_LABELS[gTrace.path] || gTrace.path}</strong>
                                          </span>
                                          <span>
                                            分批数：<strong>{gTrace.chunkCount ?? 0}</strong>
                                          </span>
                                          <span>
                                            候选标准词：<strong>{gTrace.candidateGroupCount ?? 0}</strong>
                                          </span>
                                          <span>
                                            冲突终审：<strong>{gTrace.tieBreakerCalled ? "是" : "否"}</strong>
                                          </span>
                                          <span>
                                            自动沉淀别名：<strong>{gTrace.autoAliasAdded ? gTrace.autoAliasTerm || "是" : "否"}</strong>
                                          </span>
                                          {gTrace.scopeKey && (
                                            <span>
                                              作用域：<strong>{gTrace.scopeKey}</strong>
                                            </span>
                                          )}
                                          {gTrace.sourceField && (
                                            <span>
                                              源字段：<strong>{gTrace.sourceField}</strong>
                                            </span>
                                          )}
                                          <span>
                                            模型调用：<strong>{gTrace.llmCallCount ?? (gTrace.llmCalled ? 1 : 0)} 次</strong>
                                          </span>
                                          <span>
                                            耗时：<strong>{Math.round(gTrace.latencyMs ?? 0)} ms</strong>
                                          </span>
                                          {evidenceText && (
                                            <span>
                                              证据：<strong>{evidenceText}</strong>
                                            </span>
                                          )}
                                        </div>
                                      ) : null}
                                    </td>
                                  </tr>
                                )}
                              </Fragment>
                            );
                          })}
                        </tbody>
                      </table>
                    </div>

                    {/* V4 OOV Candidate Evidences */}
                    {isV4Run && oovEvidences.length > 0 && (
                      <div className="pi-discovered-box">
                        <h4>
                          <ClipboardCheck size={14} aria-hidden="true" /> OOV 候选证据 ({oovEvidences.length})
                        </h4>
                        <div className="pi-discovered-list">
                          {oovEvidences.map((ev, idx) => (
                            <div key={idx} className="pi-discovered-row">
                              <div className="pi-cell-title">
                                <strong>{attrLabelByCode.get(ev.attrCode) || ev.attrCode}</strong>
                                <span className="pi-code-quiet">{ev.attrCode}</span>
                                <span className="pi-alias-chip">{ev.rawValue || ev.normalizedSurface || "-"}</span>
                                {ev.sourceField && <span className="pi-cell-sub">{ev.sourceField}</span>}
                                {ev.missReason && <span className="pi-chip">{ev.missReason}</span>}
                              </div>
                            </div>
                          ))}
                        </div>
                      </div>
                    )}

                    {/* Legacy Step 4 Discovered attributes */}
                    {!isV4Run && discovered.length > 0 && (
                      <div className="pi-discovered-box">
                        <h4>
                          <Sparkles size={14} aria-hidden="true" /> 发现的未定义属性 ({discovered.length})
                        </h4>
                        <div className="pi-discovered-list">
                          {discovered.map((d, idx) => (
                            <div key={idx} className="pi-discovered-row">
                              <div className="pi-cell-title">
                                <strong>{d.suggestedLabel}</strong>
                                <span className="pi-code-quiet">{d.suggestedCode}</span>
                                <span className="pi-alias-chip">{formatVal(d.rawValue)}</span>
                                {d.evidence && <span className="pi-cell-sub">{d.evidence}</span>}
                              </div>
                              <StudioButton
                                className="studio-button primary-button"
                                onClick={() => openAdoptFromDebug(d)}
                              >
                                <Plus size={12} aria-hidden="true" />
                                <span>直接采纳</span>
                              </StudioButton>
                            </div>
                          ))}
                        </div>
                      </div>
                    )}
                  </div>
                  );
                })()}
              </div>

              {/* 2. Dataset Bindings & Batch Jobs */}
              <div className="pi-card">
                <div className="pi-card-header">
                  <div>
                    <h3>数据集绑定与批跑记录</h3>
                    {editingBindingId && (
                      <p className="pi-muted-line pi-text-accent">
                        正在编辑绑定「{bindingDataset}」，修改字段映射后点击保存即可生效。
                      </p>
                    )}
                  </div>
                  {editingBindingId && (
                    <StudioButton className="studio-button" onClick={resetBindingForm}>
                      <X size={13} aria-hidden="true" />
                      <span>取消编辑</span>
                    </StudioButton>
                  )}
                </div>

                <div className={`pi-binding-editor ${editingBindingId ? "is-editing" : ""}`}>
                  <div className="pi-binding-row-top">
                    <div className="pi-field">
                      <label>数据中心数据集</label>
                      <StudioSelect
                        aria-label="数据集名称"
                        placeholder="选择数据中心数据集（或输入名称回车创建）"
                        showSearch
                        allowCreate
                        allowClear
                        disabled={Boolean(editingBindingId)}
                        value={bindingDataset || undefined}
                        getPopupContainer={() => document.body}
                        renderFormat={(_option, value) => String(typeof value === "object" ? value.value : value)}
                        filterOption={matchSelectOption}
                        onChange={(val?: string) => {
                          const nextName = val ? String(val).trim() : "";
                          setBindingDataset(nextName);
                          if (!editingBindingId) {
                            setBindingTextFields([]);
                            setBindingImageFields([]);
                          }
                        }}
                        style={{ width: "100%" }}
                      >
                        {uniqueDatasetOptions.map((d) => (
                          <StudioSelect.Option key={d.datasetName} value={d.datasetName}>
                            <span className="pi-dataset-opt">
                              <span>{d.datasetName}</span>
                              {d.count > 0 && (
                                <span className="pi-dataset-opt-count tabular-nums">{formatPiCount(d.count)} 条</span>
                              )}
                            </span>
                          </StudioSelect.Option>
                        ))}
                      </StudioSelect>
                    </div>
                    <label className="pi-switch-label pi-binding-switch">
                      <span>入库自动触发</span>
                      <Switch size="small" checked={bindingAutoTrigger} onChange={setBindingAutoTrigger} />
                    </label>
                    <StudioButton
                      className="studio-button primary-button pi-binding-submit"
                      disabled={!selectedProfile || !bindingDataset.trim() || savingBinding}
                      onClick={() => void handleSaveBinding()}
                    >
                      {savingBinding ? (
                        <Loader2 size={13} className="desktop-studio-spin" aria-hidden="true" />
                      ) : editingBindingId ? (
                        <Check size={13} aria-hidden="true" />
                      ) : (
                        <Plus size={13} aria-hidden="true" />
                      )}
                      <span>{editingBindingId ? "保存绑定修改" : "绑定当前方案"}</span>
                    </StudioButton>
                  </div>

                  <div className="pi-binding-row-fields">
                    <div className="pi-field">
                      <div className="pi-field-head">
                        <label>文本字段（多选，留空自动推断）</label>
                        {bindingDataset.trim() && (
                          <span className="pi-field-meta tabular-nums">
                            {datasetFieldsLoading
                              ? "正在读取字段…"
                              : datasetFieldsError
                                ? datasetFieldsError
                                : datasetFieldOptions.length > 0
                                  ? `已识别 ${datasetFieldOptions.length} 个字段`
                                  : datasetFieldsSampleCount === 0
                                    ? "暂无样本，可直接输入回车"
                                    : "未识别到字段"}
                          </span>
                        )}
                      </div>
                      <StudioSelect
                        mode="multiple"
                        aria-label="文本字段"
                        placeholder={
                          bindingDataset.trim()
                            ? datasetFieldsLoading
                              ? "正在加载数据集字段…"
                              : "勾选文本字段，或输入自定义字段名回车（留空自动）"
                            : "请先选择数据集（也可直接输入字段名回车）"
                        }
                        showSearch
                        allowCreate
                        allowClear
                        maxTagCount="responsive"
                        value={bindingTextFields}
                        getPopupContainer={() => document.body}
                        renderFormat={(_option, value) => String(typeof value === "object" ? value.value : value)}
                        filterOption={matchSelectOption}
                        onChange={(vals: string[]) => setBindingTextFields(Array.isArray(vals) ? vals : [])}
                        style={{ width: "100%" }}
                      >
                        {textFieldSelectOptions.map((f) => (
                          <StudioSelect.Option key={f} value={f}>
                            {f}
                          </StudioSelect.Option>
                        ))}
                      </StudioSelect>
                    </div>

                    <div className="pi-field">
                      <div className="pi-field-head">
                        <label>图片字段（多选，留空自动推断）</label>
                        {datasetImageSuggestions.length > 0 && bindingImageFields.length === 0 && (
                          <button
                            type="button"
                            className="pi-link-btn"
                            onClick={() => setBindingImageFields([...datasetImageSuggestions])}
                          >
                            填入推荐 ({datasetImageSuggestions.slice(0, 2).join(", ")}{datasetImageSuggestions.length > 2 ? "…" : ""})
                          </button>
                        )}
                      </div>
                      <StudioSelect
                        mode="multiple"
                        aria-label="图片字段"
                        placeholder={
                          bindingDataset.trim()
                            ? datasetFieldsLoading
                              ? "正在加载数据集字段…"
                              : "勾选图片字段，或输入自定义字段名回车（留空自动）"
                            : "请先选择数据集（也可直接输入字段名回车）"
                        }
                        showSearch
                        allowCreate
                        allowClear
                        maxTagCount="responsive"
                        value={bindingImageFields}
                        getPopupContainer={() => document.body}
                        renderFormat={(_option, value) => String(typeof value === "object" ? value.value : value)}
                        filterOption={matchSelectOption}
                        onChange={(vals: string[]) => setBindingImageFields(Array.isArray(vals) ? vals : [])}
                        style={{ width: "100%" }}
                      >
                        {imageFieldSelectOptions.map((f) => {
                          const isSuggested = datasetImageSuggestions.includes(f);
                          return (
                            <StudioSelect.Option key={f} value={f}>
                              <span className="pi-dataset-opt">
                                <span>{f}</span>
                                {isSuggested && <span className="pi-chip pi-chip-accent">推荐</span>}
                              </span>
                            </StudioSelect.Option>
                          );
                        })}
                      </StudioSelect>
                    </div>
                  </div>
                </div>

                {bindings.length > 0 && (
                  <div className="pi-table-wrap" style={{ marginTop: 12 }}>
                    <table className="pi-table">
                      <thead>
                        <tr>
                          <th>数据集</th>
                          <th>绑定方案</th>
                          <th>字段映射</th>
                          <th>入库自动触发</th>
                          <th className="pi-col-actions">操作</th>
                        </tr>
                      </thead>
                      <tbody>
                        {bindings.map((b) => {
                          const prof = profiles.find((p) => p.id === b.profileId);
                          const isEditingRow = editingBindingId === b.id;
                          return (
                            <tr key={b.id} className={isEditingRow ? "is-selected" : undefined}>
                              <td><strong>{b.datasetName}</strong></td>
                              <td>{prof?.name || b.profileId}</td>
                              <td className="pi-cell-sub">
                                文本：{b.textFields.length ? b.textFields.join(", ") : "自动"} · 图片：
                                {b.imageFields.length ? b.imageFields.join(", ") : "自动"}
                              </td>
                              <td>
                                <Switch
                                  size="small"
                                  checked={b.autoTrigger}
                                  aria-label={`入库自动触发 ${b.datasetName}`}
                                  onChange={(v) => void handleToggleBindingAuto(b, v)}
                                />
                              </td>
                              <td className="pi-col-actions">
                                <div className="cf-task-row-actions">
                                  <StudioButton
                                    className="studio-button cf-card-btn-run"
                                    onClick={() => void handleRunBindingBatch(b)}
                                  >
                                    <Play size={12} aria-hidden="true" />
                                    <span>批跑</span>
                                  </StudioButton>
                                  <StudioButton
                                    className="studio-icon-button cf-task-row-btn cf-task-row-detail"
                                    title="编辑字段映射"
                                    aria-label={`编辑绑定 ${b.datasetName}`}
                                    onClick={() => handleStartEditBinding(b)}
                                  >
                                    <Pencil size={13} aria-hidden="true" />
                                  </StudioButton>
                                  <StudioButton
                                    className="studio-icon-button cf-task-row-btn cf-task-row-danger"
                                    title="解除绑定"
                                    aria-label={`解除绑定 ${b.datasetName}`}
                                    onClick={() => void handleDeleteBinding(b.id)}
                                  >
                                    <Trash2 size={13} aria-hidden="true" />
                                  </StudioButton>
                                </div>
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                )}

                {jobs.length > 0 && (
                  <div className="pi-table-wrap" style={{ marginTop: 14 }}>
                    <table className="pi-table">
                      <thead>
                        <tr>
                          <th>批跑数据集</th>
                          <th>任务类型</th>
                          <th>状态</th>
                          <th>进度</th>
                          <th>执行摘要</th>
                          <th className="pi-col-actions">操作</th>
                        </tr>
                      </thead>
                      <tbody>
                        {jobs.slice(0, 15).map((j) => {
                          const jobRatio = j.total > 0 ? Math.min(1, Math.max(0, j.processed / j.total)) : null;
                          const jobTone =
                            j.status === "completed"
                              ? "success"
                              : j.status === "failed"
                                ? "danger"
                                : j.status === "paused"
                                  ? "warning"
                                  : "accent";
                          const v4Job = isV4Job(j);
                          const resumable = canResumeJob(j);
                          const jobCopyId = `job:${j.id}`;
                          return (
                            <tr key={j.id}>
                              <td>
                                <strong>{j.datasetName || "手动清单"}</strong>
                                <div>
                                  <button
                                    type="button"
                                    className="pi-code-quiet pi-code-copy-btn"
                                    title={`点击复制任务 ID ${j.id}`}
                                    onClick={() => void handleCopyText(jobCopyId, j.id, "任务 ID")}
                                  >
                                    <span>{j.id}</span>
                                    {copiedKey === jobCopyId ? (
                                      <Check size={10} aria-hidden="true" />
                                    ) : (
                                      <Copy size={10} aria-hidden="true" />
                                    )}
                                  </button>
                                </div>
                              </td>
                              <td>
                                <span className={`pi-chip ${v4Job ? "pi-chip-accent" : ""}`}>
                                  {formatJobTriggerLabel(j)}
                                </span>
                              </td>
                              <td>
                                <div className="pi-cell-title">
                                  <span
                                    className={`pi-chip ${
                                      j.status === "completed"
                                        ? "pi-chip-ok"
                                        : j.status === "failed"
                                          ? "pi-chip-danger"
                                          : j.status === "paused"
                                            ? "pi-chip-warn"
                                            : j.status === "running"
                                              ? "pi-chip-accent"
                                              : ""
                                    }`}
                                  >
                                    {JOB_STATUS_LABELS[j.status] || j.status}
                                  </span>
                                  {j.waitingMaintenance && <span className="pi-chip">待维护</span>}
                                </div>
                                {j.errorMessage && (j.status === "paused" || j.status === "failed") && (
                                  <div className="pi-cell-sub pi-job-err-clamp" title={j.errorMessage}>
                                    {j.errorMessage}
                                  </div>
                                )}
                              </td>
                              <td>
                                <div className="cf-task-progress">
                                  <span className="cf-task-progress-text tabular-nums" data-tone={jobTone}>
                                    {formatPiCount(j.processed)} / {j.total > 0 ? formatPiCount(j.total) : "-"}
                                  </span>
                                  {jobRatio !== null && (
                                    <div className="cf-task-progress-track" aria-hidden="true">
                                      <div
                                        className="cf-task-progress-fill"
                                        data-tone={jobTone}
                                        style={{ width: `${Math.round(jobRatio * 100)}%` }}
                                      />
                                    </div>
                                  )}
                                </div>
                              </td>
                              <td className="pi-cell-sub tabular-nums">
                                <span>成功 {formatPiCount(j.succeeded)}</span>
                                {" · "}
                                <span>缓存 {formatPiCount(j.cacheHitCount)}</span>
                                {" · "}
                                <span className={j.failed > 0 ? "pi-text-danger" : undefined}>
                                  失败 {formatPiCount(j.failed)}
                                </span>
                                {(j.skippedCount ?? 0) > 0 && (
                                  <>
                                    {" · "}
                                    <span>跳过 {formatPiCount(j.skippedCount)}</span>
                                  </>
                                )}
                                {v4Job ? (
                                  j.imageTriggeredCount > 0 && (
                                    <>
                                      {" · "}
                                      <span>看图 {formatPiCount(j.imageTriggeredCount)}</span>
                                    </>
                                  )
                                ) : (
                                  <>
                                    {" · "}
                                    <span>看图 {formatPiCount(j.imageTriggeredCount)}</span>
                                    {" · "}
                                    <span>词典 {formatPiCount(j.dictHitCount)}</span>
                                    {" · "}
                                    <span>新组 {formatPiCount(j.newGroupsCreated)}</span>
                                  </>
                                )}
                              </td>
                              <td className="pi-col-actions">
                                {resumable ? (
                                  <StudioButton
                                    className="studio-button primary-button"
                                    disabled={resumingJobId === j.id}
                                    aria-label={`恢复任务 ${j.id}`}
                                    onClick={() => void handleResumeJob(j)}
                                  >
                                    {resumingJobId === j.id ? (
                                      <Loader2 size={12} className="desktop-studio-spin" aria-hidden="true" />
                                    ) : (
                                      <RotateCcw size={12} aria-hidden="true" />
                                    )}
                                    <span>{resumingJobId === j.id ? "恢复中…" : "续跑"}</span>
                                  </StudioButton>
                                ) : j.nextJobId ? (
                                  <span className="pi-cell-muted" title={`后继任务：${j.nextJobId}`}>
                                    已续跑
                                  </span>
                                ) : (
                                  <span className="pi-cell-muted">-</span>
                                )}
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>

              {/* 3. Current Model Summary (Managed in Settings -> 模型服务) */}
              {settings && (
                <div className="pi-card">
                  <div className="pi-card-header" style={{ marginBottom: 0 }}>
                    <div className="min-w-0">
                      <h3 className="pi-model-heading">
                        <Settings2 size={14} aria-hidden="true" />
                        <span>当前模型配置</span>
                        {settings.engineMode && (
                          <span className="pi-chip pi-chip-accent">引擎 {settings.engineMode}</span>
                        )}
                      </h3>
                      <div className="pi-cell-sub">
                        默认：{settings.defaultModel.model || "未配置"}（{settings.defaultModel.baseUrl || "未配置地址"}）
                        {settings.advancedModel.enabled ? ` · 进阶：${settings.advancedModel.model || "已启用"}` : ""}
                        {settings.embeddingModel.enabled ? ` · 向量：${settings.embeddingModel.model || "已启用"}` : ""}
                      </div>
                    </div>
                    {onOpenModelSettings && (
                      <StudioButton className="studio-button" onClick={onOpenModelSettings}>
                        <Settings2 size={13} aria-hidden="true" />
                        <span>前往设置配置模型</span>
                      </StudioButton>
                    )}
                  </div>
                </div>
              )}
            </div>
          )}
          </fieldset>
        </div>
      )}

      {/* ============================================================
          MODAL: CREATE / EDIT PROFILE
         ============================================================ */}
      {!locked && profileModal && (
        <Modal
          visible
          alignCenter
          className="workbench-modal"
          title={profileModal.mode === "create" ? "新建属性方案" : "编辑属性方案"}
          getChildrenPopupContainer={() => document.body}
          onCancel={() => setProfileModal(null)}
          footer={
            <div className="workflow-delete-actions">
              {profileModal.mode === "create" && (
                <StudioButton className="studio-button" onClick={() => void handleLoadExample()}>
                  <Wand2 size={12} aria-hidden="true" />
                  <span>载入示例</span>
                </StudioButton>
              )}
              <StudioButton className="studio-button" onClick={() => setProfileModal(null)}>
                取消
              </StudioButton>
              <StudioButton className="studio-button primary-button" onClick={() => void handleSaveProfile()}>
                保存
              </StudioButton>
            </div>
          }
        >
          <div className="pi-modal-form">
            <div className="pi-field">
              <label>方案名称 *</label>
              <input
                className="desktop-field-input"
                placeholder="例如：跨境消费电子属性方案"
                value={profileModal.name}
                onChange={(e) => setProfileModal({ ...profileModal, name: e.target.value })}
              />
            </div>
            <div className="pi-field">
              <label>说明</label>
              <textarea
                rows={2}
                className="desktop-field-input"
                placeholder="可选说明"
                value={profileModal.description}
                onChange={(e) => setProfileModal({ ...profileModal, description: e.target.value })}
              />
            </div>
            <label className="pi-switch-label">
              <span>开启开放新属性发现</span>
              <Switch
                size="small"
                checked={profileModal.discoverUndiscovered}
                onChange={(v) => setProfileModal({ ...profileModal, discoverUndiscovered: v })}
              />
            </label>
          </div>
        </Modal>
      )}

      {/* ============================================================
          MODAL: CREATE / EDIT / ADOPT ATTRIBUTE (V2 3-Strategy Form)
         ============================================================ */}
      {!locked && attrModal && (
        <Modal
          visible
          alignCenter
          style={{ width: 720, maxWidth: "calc(100vw - 32px)" }}
          className="workbench-modal"
          title={
            attrModal.adoptDiscoveryId
              ? "采纳为正式属性"
              : attrModal.isOverride
                ? "在当前分支覆写属性"
                : attrModal.id
                  ? "编辑属性定义"
                  : "新增属性定义"
          }
          getChildrenPopupContainer={() => document.body}
          onCancel={() => {
            if (!savingAttr) {
              setAttrModal(null);
              setAttrModalError(null);
            }
          }}
          footer={
            <div className="workflow-delete-actions">
              <StudioButton
                className="studio-button"
                disabled={savingAttr}
                onClick={() => {
                  setAttrModal(null);
                  setAttrModalError(null);
                }}
              >
                取消
              </StudioButton>
              <StudioButton
                className="studio-button primary-button"
                disabled={savingAttr}
                onClick={() => void handleSaveAttribute()}
              >
                {savingAttr ? "保存中…" : "保存属性"}
              </StudioButton>
            </div>
          }
        >
          {attrModalError && (
            <div className="pi-error-banner" role="alert" style={{ marginTop: 0, marginBottom: 10 }}>
              {attrModalError}
            </div>
          )}
          <div className="pi-modal-form pi-modal-scroll">
            <div className="pi-grid-2">
              <div className="pi-field">
                <label>属性编码 *</label>
                <input
                  className="desktop-field-input"
                  placeholder="例如：category / brand / case_diameter_mm"
                  disabled={Boolean(attrModal.isOverride)}
                  value={attrModal.code}
                  onChange={(e) => {
                    setAttrModalError(null);
                    setAttrModal({ ...attrModal, code: e.target.value });
                  }}
                />
              </div>
              <div className="pi-field">
                <label>显示名称 *</label>
                <input
                  className="desktop-field-input"
                  placeholder="例如：品牌"
                  value={attrModal.label}
                  onChange={(e) => {
                    setAttrModalError(null);
                    setAttrModal({ ...attrModal, label: e.target.value });
                  }}
                />
              </div>
            </div>

            <div className="pi-field">
              <label>抽取提示词</label>
              <input
                className="desktop-field-input"
                placeholder="例如：提取官方品牌名，忽略促销修饰词"
                value={attrModal.extractionHint}
                onChange={(e) => setAttrModal({ ...attrModal, extractionHint: e.target.value })}
              />
            </div>

            <div className="pi-inline-toggles">
              <label className="pi-switch-label">
                <span>启用</span>
                <Switch size="small" checked={attrModal.enabled} onChange={(v) => setAttrModal({ ...attrModal, enabled: v })} />
              </label>
              <label className="pi-switch-label">
                <span>必填</span>
                <Switch size="small" checked={attrModal.required} onChange={(v) => setAttrModal({ ...attrModal, required: v })} />
              </label>
              <label className="pi-switch-label">
                <span>多值数组</span>
                <Switch size="small" checked={attrModal.multiValue} onChange={(v) => setAttrModal({ ...attrModal, multiValue: v })} />
              </label>
              <label className="pi-switch-label" style={{ gap: 6 }}>
                <span>排序</span>
                <input
                  type="number"
                  className="desktop-field-input"
                  style={{ width: 80 }}
                  title="排序号（越小越先执行）"
                  aria-label="排序号"
                  value={attrModal.sortOrder}
                  onChange={(e) => setAttrModal({ ...attrModal, sortOrder: Number(e.target.value) || 0 })}
                />
              </label>
            </div>

            {/* Section: 3-Strategy Selection Cards */}
            <div className="pi-form-group">
              <h4>抽取与归组策略</h4>
              <div className="pi-strategy-cards" role="radiogroup" aria-label="抽取与归组策略">
                {STRATEGY_CARDS.map((card) => {
                  const selected = attrModal.extractionStrategy === card.id;
                  return (
                    <button
                      key={card.id}
                      type="button"
                      role="radio"
                      aria-checked={selected}
                      className={`pi-strategy-card ${selected ? "is-selected" : ""}`}
                      onClick={() => {
                        const nextValType: PiValueType =
                          card.id === "exact_code"
                            ? "identifier"
                            : card.id === "standard_guided" && attrModal.valueType === "identifier"
                              ? "enum"
                              : attrModal.valueType;
                        setAttrModal({
                          ...attrModal,
                          extractionStrategy: card.id,
                          valueType: nextValType,
                        });
                      }}
                    >
                      <span className="pi-strategy-card-title">{card.title}</span>
                      <span className="pi-strategy-card-desc">{card.desc}</span>
                    </button>
                  );
                })}
              </div>

              {attrModal.extractionStrategy === "standard_guided" && (
                <div className="pi-grid-3" style={{ marginTop: 10 }}>
                  <div className="pi-field">
                    <label>每批最多拼接组数 (5–200)</label>
                    <input
                      type="number"
                      min={5}
                      max={200}
                      className="desktop-field-input"
                      value={attrModal.maxGroupsPerCall}
                      onChange={(e) =>
                        setAttrModal({ ...attrModal, maxGroupsPerCall: Number(e.target.value) || 40 })
                      }
                    />
                  </div>
                  <div className="pi-field">
                    <label>新组默认状态</label>
                    <StudioSelect
                      value={attrModal.newGroupStatus}
                      getPopupContainer={() => document.body}
                      onChange={(v: PiNewGroupStatus) => setAttrModal({ ...attrModal, newGroupStatus: v })}
                      style={{ width: "100%" }}
                    >
                      <StudioSelect.Option value="active">立即生效</StudioSelect.Option>
                      <StudioSelect.Option value="pending">进入待审</StudioSelect.Option>
                    </StudioSelect>
                  </div>
                  <div className="pi-field">
                    <label>模型档位</label>
                    <StudioSelect
                      value={attrModal.modelTier}
                      getPopupContainer={() => document.body}
                      onChange={(v: PiModelTier) => setAttrModal({ ...attrModal, modelTier: v })}
                      style={{ width: "100%" }}
                    >
                      <StudioSelect.Option value="default">默认模型</StudioSelect.Option>
                      <StudioSelect.Option value="advanced">高级模型</StudioSelect.Option>
                    </StudioSelect>
                  </div>
                </div>
              )}

              {attrModal.extractionStrategy === "standard_guided" && (
                <div className="pi-inline-toggles" style={{ marginTop: 10 }}>
                  <label className="pi-switch-label">
                    <span>自动沉淀近义词</span>
                    <Switch
                      size="small"
                      checked={attrModal.autoAliasEnabled}
                      onChange={(v) => setAttrModal({ ...attrModal, autoAliasEnabled: v })}
                    />
                  </label>
                  {attrModal.autoAliasEnabled && (
                    <div className="pi-field" style={{ width: 170 }}>
                      <label>自动别名最大长度</label>
                      <input
                        type="number"
                        min={1}
                        max={200}
                        className="desktop-field-input"
                        value={attrModal.autoAliasMaxLen}
                        onChange={(e) =>
                          setAttrModal({ ...attrModal, autoAliasMaxLen: Number(e.target.value) || 20 })
                        }
                      />
                    </div>
                  )}
                </div>
              )}

              {attrModal.extractionStrategy === "exact_code" && (
                <div className="pi-grid-2" style={{ marginTop: 10 }}>
                  <div className="pi-field">
                    <label>新组默认状态</label>
                    <StudioSelect
                      value={attrModal.newGroupStatus}
                      getPopupContainer={() => document.body}
                      onChange={(v: PiNewGroupStatus) => setAttrModal({ ...attrModal, newGroupStatus: v })}
                      style={{ width: "100%" }}
                    >
                      <StudioSelect.Option value="active">立即生效</StudioSelect.Option>
                      <StudioSelect.Option value="pending">进入待审</StudioSelect.Option>
                    </StudioSelect>
                  </div>
                  <div className="pi-field">
                    <label>模型档位</label>
                    <StudioSelect
                      value={attrModal.modelTier}
                      getPopupContainer={() => document.body}
                      onChange={(v: PiModelTier) => setAttrModal({ ...attrModal, modelTier: v })}
                      style={{ width: "100%" }}
                    >
                      <StudioSelect.Option value="default">默认模型</StudioSelect.Option>
                      <StudioSelect.Option value="advanced">高级模型</StudioSelect.Option>
                    </StudioSelect>
                  </div>
                </div>
              )}

              <div
                className={attrModal.extractionStrategy === "raw_only" ? "pi-field" : "pi-grid-2"}
                style={{ marginTop: 10 }}
              >
                {attrModal.extractionStrategy !== "raw_only" && (
                  <div className="pi-field">
                    <label>联合作用域属性（多选）</label>
                    <StudioSelect
                      mode="multiple"
                      placeholder="留空表示全局共享"
                      showSearch
                      allowClear
                      maxTagCount="responsive"
                      value={attrModal.scopeAttrCodes}
                      getPopupContainer={() => document.body}
                      filterOption={matchSelectOption}
                      onChange={(vals: string[]) =>
                        setAttrModal({ ...attrModal, scopeAttrCodes: Array.isArray(vals) ? vals : [] })
                      }
                      style={{ width: "100%" }}
                    >
                      {attrScopeCandidates.map((a) => {
                        const text = `${a.label} (${a.code})`;
                        return (
                          <StudioSelect.Option key={a.code} value={a.code} extra={text}>
                            {text}
                          </StudioSelect.Option>
                        );
                      })}
                    </StudioSelect>
                  </div>
                )}
                <div className="pi-field">
                  <label>源数据直查字段（回车添加，词典命中 0 LLM）</label>
                  <StudioSelect
                    mode="multiple"
                    placeholder="例如：category_name, brand_name"
                    showSearch
                    allowCreate
                    allowClear
                    maxTagCount="responsive"
                    value={attrModal.sourceFieldHints}
                    getPopupContainer={() => document.body}
                    renderFormat={(_option, value) => String(typeof value === "object" ? value.value : value)}
                    onChange={(vals: string[]) =>
                      setAttrModal({ ...attrModal, sourceFieldHints: Array.isArray(vals) ? vals : [] })
                    }
                    style={{ width: "100%" }}
                  >
                    {Array.from(
                      new Set([
                        "category_name",
                        "brand_name",
                        "series_name",
                        "model",
                        "material_name",
                        ...attrModal.sourceFieldHints,
                      ]),
                    ).map((f) => (
                      <StudioSelect.Option key={f} value={f}>
                        {f}
                      </StudioSelect.Option>
                    ))}
                  </StudioSelect>
                </div>
              </div>
            </div>

            {/* Section: ValueType & ParseConfig */}
            <div className="pi-form-group">
              <h4>数据形态与解析规则</h4>
              <div className="pi-grid-2">
                <div className="pi-field">
                  <label>数据形态</label>
                  <StudioSelect
                    value={attrModal.valueType}
                    getPopupContainer={() => document.body}
                    onChange={(v: PiValueType) => setAttrModal({ ...attrModal, valueType: v })}
                    style={{ width: "100%" }}
                  >
                    {(Object.keys(VALUE_TYPE_LABELS) as PiValueType[]).map((k) => (
                      <StudioSelect.Option key={k} value={k}>
                        {VALUE_TYPE_LABELS[k]}
                      </StudioSelect.Option>
                    ))}
                  </StudioSelect>
                </div>
                {attrModal.valueType === "enum" && (
                  <div className="pi-field">
                    <label>限定枚举值（可选，逗号分隔）</label>
                    <input
                      className="desktop-field-input"
                      placeholder="留空表示开放枚举"
                      value={attrModal.allowedValuesText}
                      onChange={(e) => setAttrModal({ ...attrModal, allowedValuesText: e.target.value })}
                    />
                  </div>
                )}
              </div>

              {(attrModal.valueType === "numeric" || attrModal.valueType === "composite") && (
                <div className="pi-grid-2" style={{ marginTop: 8 }}>
                  <div className="pi-field">
                    <label>目标单位</label>
                    <input
                      className="desktop-field-input"
                      placeholder="例如：mm / g"
                      value={attrModal.targetUnit}
                      onChange={(e) => setAttrModal({ ...attrModal, targetUnit: e.target.value })}
                    />
                  </div>
                  <div className="pi-field">
                    <label>单位换算 JSON</label>
                    <input
                      className="desktop-field-input"
                      placeholder='{"cm": 10, "mm": 1}'
                      value={attrModal.unitConversionsText}
                      onChange={(e) => setAttrModal({ ...attrModal, unitConversionsText: e.target.value })}
                    />
                  </div>
                </div>
              )}

              {attrModal.valueType === "numeric" && (
                <div className="pi-grid-2" style={{ marginTop: 8 }}>
                  <div className="pi-field">
                    <label>最小值校验（超界标存疑）</label>
                    <input
                      type="number"
                      className="desktop-field-input"
                      value={attrModal.minValue}
                      onChange={(e) => setAttrModal({ ...attrModal, minValue: e.target.value })}
                    />
                  </div>
                  <div className="pi-field">
                    <label>最大值校验</label>
                    <input
                      type="number"
                      className="desktop-field-input"
                      value={attrModal.maxValue}
                      onChange={(e) => setAttrModal({ ...attrModal, maxValue: e.target.value })}
                    />
                  </div>
                </div>
              )}

              {attrModal.valueType === "composite" && (
                <div className="pi-subfields-box">
                  <div className="pi-settings-section-head">
                    <span>子字段定义</span>
                    <StudioButton
                      className="studio-button"
                      onClick={() =>
                        setAttrModal({
                          ...attrModal,
                          subFields: [
                            ...attrModal.subFields,
                            { key: "", label: "", valueType: "numeric", minValue: "", maxValue: "" },
                          ],
                        })
                      }
                    >
                      <Plus size={12} />
                      <span>添加子字段</span>
                    </StudioButton>
                  </div>
                  {attrModal.subFields.map((sf, idx) => (
                    <div key={idx} className="pi-subfield-row">
                      <input
                        className="desktop-field-input"
                        placeholder="key"
                        value={sf.key}
                        onChange={(e) => {
                          const next = [...attrModal.subFields];
                          next[idx] = { ...sf, key: e.target.value };
                          setAttrModal({ ...attrModal, subFields: next });
                        }}
                      />
                      <input
                        className="desktop-field-input"
                        placeholder="名称"
                        value={sf.label}
                        onChange={(e) => {
                          const next = [...attrModal.subFields];
                          next[idx] = { ...sf, label: e.target.value };
                          setAttrModal({ ...attrModal, subFields: next });
                        }}
                      />
                      <input
                        type="number"
                        className="desktop-field-input"
                        placeholder="最小"
                        value={sf.minValue}
                        onChange={(e) => {
                          const next = [...attrModal.subFields];
                          next[idx] = { ...sf, minValue: e.target.value };
                          setAttrModal({ ...attrModal, subFields: next });
                        }}
                      />
                      <input
                        type="number"
                        className="desktop-field-input"
                        placeholder="最大"
                        value={sf.maxValue}
                        onChange={(e) => {
                          const next = [...attrModal.subFields];
                          next[idx] = { ...sf, maxValue: e.target.value };
                          setAttrModal({ ...attrModal, subFields: next });
                        }}
                      />
                      <StudioButton
                        className="studio-button"
                        onClick={() =>
                          setAttrModal({
                            ...attrModal,
                            subFields: attrModal.subFields.filter((_, i) => i !== idx),
                          })
                        }
                      >
                        <X size={12} />
                      </StudioButton>
                    </div>
                  ))}
                </div>
              )}

              {attrModal.valueType === "identifier" && (
                <div style={{ marginTop: 8 }}>
                  <div className="pi-inline-toggles">
                    <label className="pi-switch-label">
                      <span>去空格</span>
                      <Switch
                        size="small"
                        checked={attrModal.stripSpaces}
                        onChange={(v) => setAttrModal({ ...attrModal, stripSpaces: v })}
                      />
                    </label>
                    <label className="pi-switch-label">
                      <span>去符号</span>
                      <Switch
                        size="small"
                        checked={attrModal.stripPunctuation}
                        onChange={(v) => setAttrModal({ ...attrModal, stripPunctuation: v })}
                      />
                    </label>
                    <label className="pi-switch-label">
                      <span>转大写</span>
                      <Switch
                        size="small"
                        checked={attrModal.uppercase}
                        onChange={(v) => setAttrModal({ ...attrModal, uppercase: v })}
                      />
                    </label>
                  </div>
                  <div className="pi-field" style={{ marginTop: 8 }}>
                    <label>格式校验正则（可选）</label>
                    <input
                      className="desktop-field-input"
                      placeholder="例如：^[A-Z0-9-]{4,20}$"
                      value={attrModal.regexPattern}
                      onChange={(e) => setAttrModal({ ...attrModal, regexPattern: e.target.value })}
                    />
                  </div>
                </div>
              )}
            </div>

            {/* Section: Image Supplement Policy */}
            <div className="pi-form-group">
              <h4>按需看图补抽策略</h4>
              <div className="pi-grid-2">
                <div className="pi-field">
                  <label>看图策略</label>
                  <StudioSelect
                    value={attrModal.imagePolicy}
                    getPopupContainer={() => document.body}
                    onChange={(v: PiImagePolicy) => setAttrModal({ ...attrModal, imagePolicy: v })}
                    style={{ width: "100%" }}
                  >
                    {(Object.keys(IMAGE_POLICY_LABELS) as PiImagePolicy[]).map((k) => (
                      <StudioSelect.Option key={k} value={k}>
                        {IMAGE_POLICY_LABELS[k]}
                      </StudioSelect.Option>
                    ))}
                  </StudioSelect>
                </div>
                {attrModal.imagePolicy !== "never" && !hasVisualContract(attrModal) && (
                  <div className="pi-field">
                    <label>视觉提示</label>
                    <input
                      className="desktop-field-input"
                      placeholder="例如：识别铭牌或表盘文字"
                      value={attrModal.visualHint}
                      onChange={(e) => setAttrModal({ ...attrModal, visualHint: e.target.value })}
                    />
                  </div>
                )}
              </div>
              {attrModal.imagePolicy !== "never" && !hasVisualContract(attrModal) && (
                <div className="pi-inline-toggles" style={{ marginTop: 8 }}>
                  <label className="pi-switch-label">
                    <span>需要 OCR 高像素预算</span>
                    <Switch
                      size="small"
                      checked={attrModal.requiresOcr}
                      onChange={(v) => setAttrModal({ ...attrModal, requiresOcr: v })}
                    />
                  </label>
                  {attrModal.imagePolicy === "on_ambiguous" && (
                    <div className="pi-field" style={{ width: 150 }}>
                      <input
                        type="number"
                        step="0.05"
                        min={0}
                        max={1}
                        className="desktop-field-input"
                        placeholder="置信度阈值 0.6"
                        value={attrModal.minConfidence}
                        onChange={(e) => setAttrModal({ ...attrModal, minConfidence: e.target.value })}
                      />
                    </div>
                  )}
                </div>
              )}
            </div>
          </div>
        </Modal>
      )}

      {/* ============================================================
          MODAL: CREATE / EDIT TREE BRANCH NODE
         ============================================================ */}
      {!locked && branchModal && (
        <Modal
          visible
          alignCenter
          style={{ width: 540, maxWidth: "calc(100vw - 32px)" }}
          className="workbench-modal"
          title={branchModal.mode === "create" ? "新增下级分支" : "编辑分支节点"}
          getChildrenPopupContainer={() => document.body}
          closable={!branchModal.saving}
          onCancel={() => !branchModal.saving && setBranchModal(null)}
          footer={
            <div className="workflow-delete-actions">
              <StudioButton
                className="studio-button"
                disabled={branchModal.saving}
                onClick={() => setBranchModal(null)}
              >
                取消
              </StudioButton>
              <StudioButton
                className="studio-button primary-button"
                disabled={branchModal.saving}
                onClick={() => void handleSaveBranchNode()}
              >
                {branchModal.saving ? "保存中…" : branchModal.mode === "create" ? "创建分支" : "保存修改"}
              </StudioButton>
            </div>
          }
        >
          {branchModal.error && (
            <div className="pi-error-banner" role="alert" style={{ marginTop: 0, marginBottom: 10 }}>
              {branchModal.error}
            </div>
          )}
          <div className="pi-modal-form">
            <div className="pi-field">
              <label>父节点路径</label>
              <div className="pi-cell-primary">
                {(branchModal.parentNode.path || [{ nodeId: branchModal.parentNode.id, name: branchModal.parentNode.name, depth: 0 }])
                  .map((h) => h.name)
                  .join(" › ")}
              </div>
            </div>

            {(() => {
              const triggerCandidates = getBranchTriggerAttrsForNode(branchModal.parentNode);
              return (
                <div className="pi-field">
                  <label>触发属性 *</label>
                  {triggerCandidates.length === 0 ? (
                    <div className="pi-error-banner" style={{ marginTop: 0 }}>
                      当前父节点及祖先节点还没有可归组的属性，请先添加「标准词分批」或「精确编码」属性。
                    </div>
                  ) : (
                    <StudioSelect
                      value={branchModal.routeAttrCode || undefined}
                      placeholder="选择触发下钻的属性"
                      showSearch
                      getPopupContainer={() => document.body}
                      filterOption={matchSelectOption}
                      onChange={(val: string) =>
                        setBranchModal((prev) =>
                          prev
                            ? {
                                ...prev,
                                routeAttrCode: val,
                                routeGroupId: "",
                                error: null,
                              }
                            : prev,
                        )
                      }
                      style={{ width: "100%" }}
                    >
                      {triggerCandidates.map((a) => {
                        const text = `${a.label} (${a.code})`;
                        return (
                          <StudioSelect.Option key={a.code} value={a.code} extra={text}>
                            {text}
                          </StudioSelect.Option>
                        );
                      })}
                    </StudioSelect>
                  )}
                </div>
              );
            })()}

            <div className="pi-field">
              <label>触发标准组 *</label>
              {branchModal.mode === "create" && (
                <div className="pi-branch-mode-switch" role="tablist" aria-label="标准组选择方式">
                  <button
                    type="button"
                    role="tab"
                    aria-selected={branchModal.groupMode === "existing"}
                    className={`pi-branch-mode-btn ${branchModal.groupMode === "existing" ? "is-active" : ""}`}
                    onClick={() =>
                      setBranchModal((prev) => (prev ? { ...prev, groupMode: "existing", error: null } : prev))
                    }
                  >
                    选择已有标准组
                  </button>
                  <button
                    type="button"
                    role="tab"
                    aria-selected={branchModal.groupMode === "new"}
                    className={`pi-branch-mode-btn ${branchModal.groupMode === "new" ? "is-active" : ""}`}
                    onClick={() =>
                      setBranchModal((prev) => (prev ? { ...prev, groupMode: "new", error: null } : prev))
                    }
                  >
                    当场新建标准词
                  </button>
                </div>
              )}

              {branchModal.groupMode === "existing" || branchModal.mode === "edit" ? (
                <StudioSelect
                  value={branchModal.routeGroupId || undefined}
                  placeholder={branchGroupsLoading ? "正在加载标准组…" : "搜索并选择标准组"}
                  showSearch
                  loading={branchGroupsLoading}
                  getPopupContainer={() => document.body}
                  filterOption={matchSelectOption}
                  onChange={(val: string) => {
                    const picked = branchGroupOptions.find((g) => g.id === val);
                    setBranchModal((prev) =>
                      prev
                        ? {
                            ...prev,
                            routeGroupId: val,
                            name: prev.nameTouched ? prev.name : (picked?.canonicalName || prev.name),
                            error: null,
                          }
                        : prev,
                    );
                  }}
                  style={{ width: "100%" }}
                >
                  {branchGroupOptions.map((g) => {
                    const label = `${g.canonicalName} (${g.groupCode})${g.scopeKey ? ` [${g.scopeKey}]` : ""}`;
                    return (
                      <StudioSelect.Option key={g.id} value={g.id} extra={label}>
                        {label}
                      </StudioSelect.Option>
                    );
                  })}
                </StudioSelect>
              ) : (
                <div className="pi-grid-2">
                  <input
                    className="desktop-field-input"
                    placeholder="新标准词，例如：箱包 / 爱马仕"
                    value={branchModal.newGroupCanonicalName}
                    onChange={(e) => {
                      const val = e.target.value;
                      setBranchModal((prev) =>
                        prev
                          ? {
                              ...prev,
                              newGroupCanonicalName: val,
                              name: prev.nameTouched ? prev.name : val,
                              error: null,
                            }
                          : prev,
                      );
                    }}
                  />
                  <input
                    className="desktop-field-input"
                    placeholder="作用域键（可选）"
                    value={branchModal.routeScopeKey}
                    onChange={(e) =>
                      setBranchModal((prev) => (prev ? { ...prev, routeScopeKey: e.target.value } : prev))
                    }
                  />
                </div>
              )}
            </div>

            <div className="pi-grid-2">
              <div className="pi-field">
                <label>节点显示名</label>
                <input
                  className="desktop-field-input"
                  placeholder="默认使用标准词名称"
                  value={branchModal.name}
                  onChange={(e) =>
                    setBranchModal((prev) =>
                      prev ? { ...prev, name: e.target.value, nameTouched: true, error: null } : prev,
                    )
                  }
                />
              </div>
              <div className="pi-field">
                <label>排序号</label>
                <input
                  type="number"
                  className="desktop-field-input"
                  value={branchModal.sortOrder}
                  onChange={(e) =>
                    setBranchModal((prev) =>
                      prev ? { ...prev, sortOrder: Number(e.target.value) || 0 } : prev,
                    )
                  }
                />
              </div>
            </div>

            <label className="pi-switch-label">
              <span>启用此分支</span>
              <Switch
                size="small"
                checked={branchModal.enabled}
                onChange={(v) => setBranchModal((prev) => (prev ? { ...prev, enabled: v } : prev))}
              />
            </label>
          </div>
        </Modal>
      )}

      {/* ============================================================
          MODAL: DELETE TREE BRANCH NODE CONFIRM
         ============================================================ */}
      {!locked && deleteNodeModal && (
        <Modal
          visible
          alignCenter
          className="workbench-modal workflow-delete-dialog"
          title="删除分支节点"
          getChildrenPopupContainer={() => document.body}
          closable={!deleteNodeModal.deleting}
          onCancel={() => !deleteNodeModal.deleting && setDeleteNodeModal(null)}
          footer={
            <div className="workflow-delete-actions">
              <StudioButton
                className="studio-button"
                disabled={deleteNodeModal.deleting}
                onClick={() => setDeleteNodeModal(null)}
              >
                取消
              </StudioButton>
              <StudioButton
                className="studio-button workflow-delete-confirm"
                disabled={deleteNodeModal.deleting}
                onClick={() => void handleConfirmDeleteNode()}
              >
                {deleteNodeModal.deleting ? "删除中…" : "确认删除"}
              </StudioButton>
            </div>
          }
        >
          <p className="break-words">
            确认删除分支节点「<strong>{deleteNodeModal.node.name}</strong>」？
          </p>
          <p className="pi-muted-line" style={{ marginTop: 8 }}>
            将级联删除 <strong>{formatPiCount(deleteNodeModal.nodeCount)}</strong> 个树节点及{" "}
            <strong>{formatPiCount(deleteNodeModal.attrCount)}</strong> 个挂接属性，标准词典组不会被删除。
          </p>
        </Modal>
      )}

      {/* ============================================================
          MODAL: PROMOTE ALIAS TO CANONICAL CONFIRM
         ============================================================ */}
      {!locked && promoteAliasModal && (
        <Modal
          visible
          alignCenter
          className="workbench-modal"
          title="切换组标准词"
          getChildrenPopupContainer={() => document.body}
          closable={!promoteAliasModal.promoting}
          onCancel={() => !promoteAliasModal.promoting && setPromoteAliasModal(null)}
          footer={
            <div className="workflow-delete-actions">
              <StudioButton
                className="studio-button"
                disabled={promoteAliasModal.promoting}
                onClick={() => setPromoteAliasModal(null)}
              >
                取消
              </StudioButton>
              <StudioButton
                className="studio-button primary-button"
                disabled={promoteAliasModal.promoting}
                onClick={() => void handleConfirmPromoteAlias()}
              >
                {promoteAliasModal.promoting ? "切换中…" : "确认设为标准词"}
              </StudioButton>
            </div>
          }
        >
          {promoteAliasModal.error && (
            <div className="pi-error-banner" role="alert" style={{ marginTop: 0, marginBottom: 10 }}>
              {promoteAliasModal.error}
            </div>
          )}
          <p className="break-words">
            确认将别名「<strong>{promoteAliasModal.alias.rawAlias}</strong>」（命中{" "}
            <strong className="tabular-nums">{formatPiCount(promoteAliasModal.alias.hitCount)}</strong> 次）设为属性组{" "}
            <span className="pi-code-quiet">{promoteAliasModal.group.groupCode}</span> 的新标准词？
          </p>
          <p className="pi-muted-line" style={{ marginTop: 8 }}>
            原标准词「{promoteAliasModal.group.canonicalName}」将保留在别名库及频次中；树上所有引用该组的路由分支自动更新并保持有效。
          </p>
        </Modal>
      )}

      {/* ============================================================
          MODAL: CREATE GROUP
         ============================================================ */}
      {!locked && newGroupModal && (
        <Modal
          visible
          alignCenter
          className="workbench-modal"
          title="新建属性组"
          getChildrenPopupContainer={() => document.body}
          onCancel={() => setNewGroupModal(null)}
          footer={
            <div className="workflow-delete-actions">
              <StudioButton className="studio-button" onClick={() => setNewGroupModal(null)}>
                取消
              </StudioButton>
              <StudioButton className="studio-button primary-button" onClick={() => void handleCreateGroup()}>
                创建
              </StudioButton>
            </div>
          }
        >
          <div className="pi-modal-form">
            <div className="pi-field">
              <label>所属属性 *</label>
              <StudioSelect
                value={newGroupModal.attrCode}
                showSearch
                getPopupContainer={() => document.body}
                filterOption={matchSelectOption}
                onChange={(v: string) => setNewGroupModal({ ...newGroupModal, attrCode: v })}
                style={{ width: "100%" }}
              >
                {effectiveAttributes.map((a) => {
                  const text = `${a.label} (${a.code})`;
                  return (
                    <StudioSelect.Option key={a.code} value={a.code} extra={text}>
                      {text}
                    </StudioSelect.Option>
                  );
                })}
              </StudioSelect>
            </div>
            <div className="pi-field">
              <label>标准名称 *</label>
              <input
                className="desktop-field-input"
                placeholder="例如：深海蓝"
                value={newGroupModal.canonicalName}
                onChange={(e) => setNewGroupModal({ ...newGroupModal, canonicalName: e.target.value })}
              />
            </div>
            <div className="pi-field">
              <label>作用域键（可选）</label>
              <input
                className="desktop-field-input"
                placeholder="例如：brand:BRAND_0001"
                value={newGroupModal.scopeKey}
                onChange={(e) => setNewGroupModal({ ...newGroupModal, scopeKey: e.target.value })}
              />
            </div>
            <div className="pi-field">
              <label>初始别名（逗号或换行分隔）</label>
              <textarea
                rows={2}
                className="desktop-field-input"
                placeholder="海蓝色, Navy Blue"
                value={newGroupModal.aliasesText}
                onChange={(e) => setNewGroupModal({ ...newGroupModal, aliasesText: e.target.value })}
              />
            </div>
          </div>
        </Modal>
      )}

      {/* ============================================================
          MODAL: EDIT GROUP CANONICAL NAME & CODE
         ============================================================ */}
      {!locked && editGroupModal && (
        <Modal
          visible
          alignCenter
          className="workbench-modal"
          title="编辑属性组标准名"
          getChildrenPopupContainer={() => document.body}
          closable={!editGroupModal.saving}
          onCancel={() => !editGroupModal.saving && setEditGroupModal(null)}
          footer={
            <div className="workflow-delete-actions">
              <StudioButton
                className="studio-button"
                disabled={editGroupModal.saving}
                onClick={() => setEditGroupModal(null)}
              >
                取消
              </StudioButton>
              <StudioButton
                className="studio-button primary-button"
                disabled={editGroupModal.saving || !editGroupModal.canonicalName.trim() || !editGroupModal.groupCode.trim()}
                onClick={() => void handleSaveEditGroup()}
              >
                {editGroupModal.saving ? "保存中…" : "保存修改"}
              </StudioButton>
            </div>
          }
        >
          <div className="pi-modal-form">
            {editGroupModal.error && (
              <div className="pi-error-banner" role="alert" style={{ marginTop: 0 }}>
                {editGroupModal.error}
              </div>
            )}
            <div className="pi-field">
              <label>所属属性与作用域</label>
              <div className="pi-cell-title">
                <span className="pi-code">{editGroupModal.group.attrCode}</span>
                {editGroupModal.group.scopeKey && (
                  <span className="pi-cell-sub">{editGroupModal.group.scopeKey}</span>
                )}
              </div>
            </div>
            <div className="pi-field">
              <label htmlFor="pi-edit-group-name">标准名称 (canonicalName) *</label>
              <input
                id="pi-edit-group-name"
                className="desktop-field-input"
                placeholder="例如：CELINE/思琳"
                value={editGroupModal.canonicalName}
                onChange={(e) =>
                  setEditGroupModal({ ...editGroupModal, canonicalName: e.target.value, error: null })
                }
                onKeyDown={(e) => {
                  if (e.key === "Enter") void handleSaveEditGroup();
                }}
              />
            </div>
            {(editGroupModal.group.aliases || []).length > 0 && (
              <div className="pi-field">
                <label>从已有别名快速设为标准名</label>
                <div className="pi-alias-list">
                  {(editGroupModal.group.aliases || []).map((a) => {
                    const active = editGroupModal.canonicalName.trim() === a.rawAlias.trim();
                    return (
                      <button
                        key={a.id}
                        type="button"
                        className={`pi-alias-pick-btn ${active ? "is-active" : ""}`}
                        onClick={() =>
                          setEditGroupModal({ ...editGroupModal, canonicalName: a.rawAlias, error: null })
                        }
                      >
                        <span>{a.rawAlias}</span>
                        <span className="pi-alias-hit tabular-nums" style={{ marginLeft: 4 }}>
                          · {formatPiCount(a.hitCount ?? 1)}
                        </span>
                      </button>
                    );
                  })}
                </div>
              </div>
            )}
            <div className="pi-field">
              <label htmlFor="pi-edit-group-code">组编码 (groupCode) *</label>
              <input
                id="pi-edit-group-code"
                className="desktop-field-input"
                placeholder="例如：BRAND_0001"
                value={editGroupModal.groupCode}
                onChange={(e) =>
                  setEditGroupModal({ ...editGroupModal, groupCode: e.target.value, error: null })
                }
              />
            </div>
          </div>
        </Modal>
      )}

      {/* ============================================================
          MODAL: DELETE GROUP(S) CONFIRM
         ============================================================ */}
      {!locked && deleteGroupsModal && (
        <Modal
          visible
          alignCenter
          className="workbench-modal workflow-delete-dialog"
          title={deleteGroupsModal.groups.length === 1 ? "删除属性组" : "批量删除属性组"}
          getChildrenPopupContainer={() => document.body}
          closable={!deleteGroupsModal.deleting}
          onCancel={() => !deleteGroupsModal.deleting && setDeleteGroupsModal(null)}
          footer={
            <div className="workflow-delete-actions">
              <StudioButton
                className="studio-button"
                disabled={deleteGroupsModal.deleting}
                onClick={() => setDeleteGroupsModal(null)}
              >
                取消
              </StudioButton>
              <StudioButton
                className="studio-button workflow-delete-confirm"
                disabled={deleteGroupsModal.deleting}
                onClick={() => void handleConfirmDeleteGroups()}
              >
                {deleteGroupsModal.deleting ? "删除中…" : "确认删除"}
              </StudioButton>
            </div>
          }
        >
          {deleteGroupsModal.groups.length === 1 ? (
            <p className="break-words">
              确认删除属性组「<strong>{deleteGroupsModal.groups[0].canonicalName}</strong>」
              （<span className="pi-code-quiet">{deleteGroupsModal.groups[0].groupCode}</span>）？
            </p>
          ) : (
            <div>
              <p className="break-words">
                确认永久删除已勾选的 <strong>{formatPiCount(deleteGroupsModal.groups.length)}</strong> 个属性组？
              </p>
              <div className="pi-alias-list" style={{ marginTop: 8 }}>
                {deleteGroupsModal.groups.slice(0, 8).map((g) => (
                  <span key={g.id} className="pi-alias-chip">{g.canonicalName}</span>
                ))}
                {deleteGroupsModal.groups.length > 8 && (
                  <span className="pi-muted-line">等 {formatPiCount(deleteGroupsModal.groups.length)} 项</span>
                )}
              </div>
            </div>
          )}
          <p className="pi-muted-line" style={{ marginTop: 8 }}>
            将同步清理这些属性组下的别名词典与缓存映射，删除后不可恢复。
          </p>
        </Modal>
      )}

      {/* ============================================================
          MODAL: MERGE GROUPS
         ============================================================ */}
      {!locked && mergeModal && (
        <Modal
          visible
          alignCenter
          className="workbench-modal"
          title="合并属性组并建立重定向"
          getChildrenPopupContainer={() => document.body}
          onCancel={() => setMergeModal(null)}
          footer={
            <div className="workflow-delete-actions">
              <StudioButton className="studio-button" onClick={() => setMergeModal(null)}>
                取消
              </StudioButton>
              <StudioButton className="studio-button primary-button" onClick={() => void handleMergeGroups()}>
                确认合并
              </StudioButton>
            </div>
          }
        >
          <div className="pi-modal-form">
            <div className="pi-field">
              <label>保留的目标主组</label>
              <StudioSelect
                value={mergeModal.targetGroupId}
                showSearch
                getPopupContainer={() => document.body}
                filterOption={matchSelectOption}
                onChange={(v: string) => setMergeModal({ ...mergeModal, targetGroupId: v })}
                style={{ width: "100%" }}
              >
                {activeGroupsForMerge.map((g) => {
                  const label = `${g.canonicalName} (${g.groupCode})${g.scopeKey ? ` [${g.scopeKey}]` : ""}`;
                  return (
                    <StudioSelect.Option key={g.id} value={g.id} extra={label}>
                      {label}
                    </StudioSelect.Option>
                  );
                })}
              </StudioSelect>
            </div>
            <div className="pi-cell-sub">
              将被合并重定向的源组数：{mergeModal.sourceIds.filter((id) => id !== mergeModal.targetGroupId).length} 个
            </div>
          </div>
        </Modal>
      )}
      {!locked && v4AttrModal && selectedNode && (
        <ProductIntelV4AttrModal
          draft={v4AttrModal}
          targetNode={
            (v4AttrModal.nodeId && profileTree?.root
              ? findTreeNodeById(profileTree.root, v4AttrModal.nodeId)
              : null) || selectedNode
          }
          profileTree={profileTree}
          knownSourceFields={knownSourceFields}
          error={v4AttrModalError}
          saving={savingAttr}
          onChange={setV4AttrModal}
          onClearError={() => setV4AttrModalError(null)}
          onCancel={() => {
            if (!savingAttr) {
              setV4AttrModal(null);
              setV4AttrModalError(null);
            }
          }}
          onSubmit={() => void handleSaveV4Attribute()}
        />
      )}

      {!locked && deleteAttrConfirmModal && (
        <Modal
          visible
          alignCenter
          className="workbench-modal workflow-delete-dialog"
          title={deleteAttrConfirmModal.attr.overridesAncestor ? "删除覆写" : "删除属性"}
          getChildrenPopupContainer={() => document.body}
          closable={!deleteAttrConfirmModal.deleting}
          onCancel={() => !deleteAttrConfirmModal.deleting && setDeleteAttrConfirmModal(null)}
          footer={
            <div className="workflow-delete-actions">
              <StudioButton
                className="studio-button"
                disabled={deleteAttrConfirmModal.deleting}
                onClick={() => setDeleteAttrConfirmModal(null)}
              >
                取消
              </StudioButton>
              <StudioButton
                className="studio-button workflow-delete-confirm"
                disabled={deleteAttrConfirmModal.deleting}
                onClick={() => void handleConfirmDeleteV4Attr()}
              >
                {deleteAttrConfirmModal.deleting ? "删除中…" : "确认删除"}
              </StudioButton>
            </div>
          }
        >
          <div data-testid="pi-delete-attr-confirm-modal">
            <p className="break-words">
              确认{deleteAttrConfirmModal.attr.overridesAncestor ? "删除本层覆写" : "删除属性"}「
              <strong>{deleteAttrConfirmModal.attr.label}</strong>」（
              <span className="pi-code-quiet">{deleteAttrConfirmModal.attr.code}</span>）？
            </p>
            {deleteAttrConfirmModal.attr.overridesAncestor && (
              <p className="pi-muted-line" style={{ marginTop: 8 }}>
                删除后将自动恢复继承父层定义。
              </p>
            )}
          </div>
        </Modal>
      )}

      {activeJobConfirmModal && (
        <Modal
          visible
          alignCenter
          style={{ width: 480, maxWidth: "calc(100vw - 32px)" }}
          wrapStyle={{ zIndex: 1080 }}
          maskStyle={{ zIndex: 1079 }}
          className="workbench-modal pi-active-job-confirm-dialog"
          title={
            <div className="pi-risk-modal-title">
              <AlertTriangle size={16} className="pi-risk-modal-icon" aria-hidden="true" />
              <span>存在运行或排队中的批跑任务</span>
            </div>
          }
          getChildrenPopupContainer={() => document.body}
          closable={!activeJobConfirmModal.executing}
          onCancel={() => !activeJobConfirmModal.executing && setActiveJobConfirmModal(null)}
          footer={
            <div className="workflow-delete-actions">
              <StudioButton
                className="studio-button"
                disabled={activeJobConfirmModal.executing}
                onClick={() => setActiveJobConfirmModal(null)}
              >
                取消
              </StudioButton>
              <StudioButton
                className="studio-button workflow-delete-confirm"
                disabled={activeJobConfirmModal.executing}
                onClick={() => void handleConfirmActiveJobMutation()}
              >
                {activeJobConfirmModal.executing ? "执行中…" : "确认变更并中断"}
              </StudioButton>
            </div>
          }
        >
          <div className="pi-risk-modal-body" data-testid="pi-active-job-confirm-modal">
            <p className="pi-risk-modal-lead">
              当前方案有 <strong className="tabular-nums">{activeJobConfirmModal.activeJobs.length}</strong>{" "}
              个批跑任务正在运行或排队。提交此变更会升级方案版本，并中断当前正在运行或排队的批跑任务。
            </p>
            <div className="pi-risk-job-list">
              {activeJobConfirmModal.activeJobs.slice(0, 5).map((job) => (
                <div key={job.id} className="pi-risk-job-row">
                  <span className="pi-risk-job-ds">{job.datasetName}</span>
                  <span className="pi-chip pi-chip-warn">
                    {JOB_STATUS_LABELS[job.status] || job.status}
                  </span>
                </div>
              ))}
              {activeJobConfirmModal.activeJobs.length > 5 && (
                <div className="pi-muted-line">
                  另有 {activeJobConfirmModal.activeJobs.length - 5} 个任务
                </div>
              )}
            </div>
            <p className="pi-risk-modal-action">待执行操作：{activeJobConfirmModal.actionLabel}</p>
          </div>
        </Modal>
      )}

      {subTab === "profiles" && detailAttr && (
        <ProductIntelAttrDrawer
          attr={detailAttr}
          isInherited={Boolean(detailAttrState?.isInherited)}
          selectedNode={selectedNode}
          profileTree={profileTree}
          isV4Profile={isV4Profile}
          v4Meta={v4Meta}
          isSelectedNodeTerminal={isSelectedNodeTerminal}
          locked={locked}
          actionBusy={drawerActionBusy}
          attrLabelByCode={attrLabelByCode}
          copiedKey={copiedKey}
          onCopy={(key, text, label) => void handleCopyText(key, text, label)}
          onEdit={isV4Profile ? openEditV4AttrModal : undefined}
          onToggleEnabled={isV4Profile ? (a) => void handleToggleV4AttrEnabled(a) : undefined}
          onDelete={isV4Profile ? (a) => void handleRequestDeleteV4Attr(a) : undefined}
          onOverrideInherited={isV4Profile ? openOverrideV4AttrModal : undefined}
          onToggleDisableInherited={
            isV4Profile && selectedNode
              ? (a, shouldDisable) => void handleToggleDisableInherited(selectedNode, a.code, shouldDisable, a)
              : undefined
          }
          onJumpToSourceNode={isV4Profile ? handleJumpToSourceNode : undefined}
          onClose={handleCloseAttrDetail}
        />
      )}
    </section>
  );
}
