import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Modal, Switch } from "@arco-design/web-react";
import {
  Check,
  CheckCircle2,
  GitMerge,
  Image as ImageIcon,
  Layers,
  Loader2,
  Pencil,
  Play,
  Plus,
  RefreshCw,
  Search,
  Settings2,
  Sparkles,
  Tag,
  Trash2,
  Wand2,
  X,
} from "lucide-react";
import { StudioButton } from "@/components/ui/StudioButton";
import { StudioPagination } from "@/components/ui/StudioPagination";
import { StudioSelect } from "@/components/ui/StudioSelect";
import { DesktopPageHeading } from "./DesktopPageHeading";
import type { OperationNotice } from "./DesktopNotice";
import type {
  PiAttributeDef,
  PiDatasetBinding,
  PiDatasetFieldsResponse,
  PiDatasetOption,
  PiDiscovery,
  PiGroup,
  PiGroupingMode,
  PiImagePolicy,
  PiJob,
  PiModelSettings,
  PiModelTier,
  PiNewGroupStatus,
  PiProfile,
  PiSingleRunResult,
  PiStrictness,
  PiValueType,
} from "./productIntelTypes";

type PiSubTab = "profiles" | "groups" | "discoveries" | "debug";

const API_BASE = "/api/actuator/desktop/product-intel";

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

const GROUPING_MODE_LABELS: Record<PiGroupingMode, string> = {
  none: "不归组",
  exact_dict: "纯词典精确归组",
  dict_then_llm_full: "词典 + 全量单选",
  dict_then_recall_llm: "词典 + 召回单选",
};

const PATH_LABELS: Record<string, string> = {
  skipped: "跳过",
  dict_hit: "词典命中",
  cache_hit: "缓存命中",
  llm_full: "全量模型匹配",
  llm_recall: "召回模型匹配",
  created_active: "新建生效组",
  created_pending: "新建待审组",
};

const ATTR_STATUS_LABELS: Record<string, string> = {
  ok: "已提取",
  missing: "未提取",
  unit_suspect: "单位存疑",
  ambiguous: "待确认",
  fallback: "回退值",
  error: "异常",
};

const JOB_STATUS_LABELS: Record<string, string> = {
  completed: "已完成",
  running: "运行中",
  queued: "排队中",
  failed: "执行失败",
  stopped: "已停止",
  cancelled: "已取消",
};

const JOB_TRIGGER_LABELS: Record<string, string> = {
  manual: "手动批跑",
  auto_emit: "入库自动",
  auto: "入库自动",
  backfill: "历史回填",
};

function formatPiCount(value: number | null | undefined): string {
  const safe = typeof value === "number" && Number.isFinite(value) ? value : 0;
  try {
    return new Intl.NumberFormat("zh-CN").format(safe);
  } catch {
    return String(safe);
  }
}

interface SubFieldDraft {
  key: string;
  label: string;
  valueType: "numeric" | "text";
  minValue: string;
  maxValue: string;
}

interface AttrFormDraft {
  id?: string;
  adoptDiscoveryId?: string;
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
  // groupingConfig
  groupingMode: PiGroupingMode;
  scopeAttrCode: string;
  strictness: PiStrictness;
  newGroupStatus: PiNewGroupStatus;
  topK: number;
  modelTier: PiModelTier;
}

function emptyAttrDraft(): AttrFormDraft {
  return {
    code: "",
    label: "",
    description: "",
    extractionHint: "",
    required: false,
    multiValue: false,
    enabled: true,
    sortOrder: 10,
    valueType: "text",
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
    groupingMode: "none",
    scopeAttrCode: "",
    strictness: "normal",
    newGroupStatus: "active",
    topK: 20,
    modelTier: "default",
  };
}

function attrToDraft(attr: PiAttributeDef): AttrFormDraft {
  const pc = attr.parseConfig || {};
  const ic = attr.imageConfig || {};
  const gc = attr.groupingConfig || {};
  const subFields: SubFieldDraft[] = Array.isArray(pc.subFields) && pc.subFields.length > 0
    ? pc.subFields.map((s: any) => ({
        key: String(s.key ?? ""),
        label: String(s.label ?? ""),
        valueType: s.valueType === "text" ? "text" : "numeric",
        minValue: s.minValue != null ? String(s.minValue) : "",
        maxValue: s.maxValue != null ? String(s.maxValue) : "",
      }))
    : emptyAttrDraft().subFields;

  return {
    id: attr.id,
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
    unitConversionsText: pc.unitConversions && Object.keys(pc.unitConversions).length > 0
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
    groupingMode: attr.groupingMode,
    scopeAttrCode: String(gc.scopeAttrCode ?? ""),
    strictness: gc.strictness === "strict" ? "strict" : "normal",
    newGroupStatus: gc.newGroupStatus === "pending" ? "pending" : "active",
    topK: typeof gc.topK === "number" ? gc.topK : 20,
    modelTier: gc.modelTier === "advanced" ? "advanced" : "default",
  };
}

function buildAttributePayload(draft: AttrFormDraft): Record<string, unknown> {
  const parseConfig: Record<string, unknown> = {};
  const parseUnitConversions = () => {
    const raw = draft.unitConversionsText.trim();
    if (!raw) return undefined;
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      throw new Error("单位换算需填写 JSON 对象，例如 {\"cm\": 10, \"mm\": 1}");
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

  const groupingConfig: Record<string, unknown> = {};
  if (draft.groupingMode !== "none") {
    if (draft.scopeAttrCode.trim()) groupingConfig.scopeAttrCode = draft.scopeAttrCode.trim();
    groupingConfig.strictness = draft.strictness;
    groupingConfig.newGroupStatus = draft.newGroupStatus;
    groupingConfig.modelTier = draft.modelTier;
    if (draft.groupingMode === "dict_then_recall_llm") {
      groupingConfig.topK = Math.max(1, Number(draft.topK) || 20);
    }
  }

  return {
    ...(draft.id ? { id: draft.id } : {}),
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
    groupingMode: draft.groupingMode,
    groupingConfig,
  };
}

async function apiJson<T>(path: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(`${API_BASE}${path}`, {
    cache: "no-store",
    ...init,
    headers: {
      ...(init?.body ? { "Content-Type": "application/json" } : {}),
      ...(init?.headers || {}),
    },
  });
  const body = await resp.json().catch(() => null);
  if (!resp.ok) {
    throw new Error(body?.detail || `请求失败（HTTP ${resp.status}）`);
  }
  return body as T;
}

function formatVal(val: unknown): string {
  if (val === null || val === undefined || val === "") return "—";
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
  const [loading, setLoading] = useState(true);
  const [profiles, setProfiles] = useState<PiProfile[]>([]);
  const [selectedProfileId, setSelectedProfileId] = useState<string>("");

  // Tab 1: Attribute filters (for 40-50+ attributes)
  const [attrQuery, setAttrQuery] = useState("");
  const [attrTypeFilter, setAttrTypeFilter] = useState<string>("all");
  const [attrPolicyFilter, setAttrPolicyFilter] = useState<string>("all");

  // Tab 2: Groups state
  const [groups, setGroups] = useState<PiGroup[]>([]);
  const [groupsLoading, setGroupsLoading] = useState(false);
  const [groupAttrCounts, setGroupAttrCounts] = useState<Record<string, number>>({});
  const [groupAttrFilter, setGroupAttrFilter] = useState<string>("all");
  const [groupStatusFilter, setGroupStatusFilter] = useState<string>("all");
  const [groupQuery, setGroupQuery] = useState("");
  const [groupPage, setGroupPage] = useState(1);
  const [selectedGroupIds, setSelectedGroupIds] = useState<string[]>([]);
  const [expandedAliasGroupIds, setExpandedAliasGroupIds] = useState<Set<string>>(() => new Set());
  const [addingAliasGroupId, setAddingAliasGroupId] = useState<string | null>(null);
  const [aliasDraftByGroup, setAliasDraftByGroup] = useState<Record<string, string>>({});
  const groupSelectAllRef = useRef<HTMLInputElement>(null);
  const groupsFetchSeqRef = useRef(0);
  const groupsAbortRef = useRef<AbortController | null>(null);

  // Tab 3: Discoveries state
  const [discoveries, setDiscoveries] = useState<PiDiscovery[]>([]);
  const [discoveryStatusFilter, setDiscoveryStatusFilter] = useState<string>("open");

  // Tab 4: Debug & batch & dataset bindings & model settings state
  const [debugText, setDebugText] = useState("");
  const [debugImagesText, setDebugImagesText] = useState("");
  const [debugPersist, setDebugPersist] = useState(true);
  const [debugBypassCache, setDebugBypassCache] = useState(true);
  const [debugRunning, setDebugRunning] = useState(false);
  const [debugResult, setDebugResult] = useState<PiSingleRunResult | null>(null);
  const [debugError, setDebugError] = useState<string | null>(null);

  const [datasets, setDatasets] = useState<PiDatasetOption[]>([]);
  const [bindings, setBindings] = useState<PiDatasetBinding[]>([]);
  const [jobs, setJobs] = useState<PiJob[]>([]);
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
  const [savingAttr, setSavingAttr] = useState(false);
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

  const totalOpenDiscoveries = useMemo(
    () => profiles.reduce((acc, p) => acc + (p.stats?.openDiscoveryCount ?? 0), 0),
    [profiles],
  );

  const fetchProfiles = useCallback(async () => {
    const res = await apiJson<{ profiles: PiProfile[] }>("/profiles");
    setProfiles(res.profiles);
    setSelectedProfileId((prev) => {
      if (prev && res.profiles.some((p) => p.id === prev)) return prev;
      return res.profiles[0]?.id ?? "";
    });
  }, []);

  const fetchGroups = useCallback(async (pid: string) => {
    groupsAbortRef.current?.abort();
    if (!pid) {
      setGroups([]);
      setGroupsLoading(false);
      return;
    }
    const ctrl = new AbortController();
    groupsAbortRef.current = ctrl;
    const seq = ++groupsFetchSeqRef.current;
    setGroupsLoading(true);
    try {
      const params = new URLSearchParams({ profileId: pid });
      if (groupAttrFilter !== "all") params.set("attrCode", groupAttrFilter);
      if (groupStatusFilter !== "all") params.set("status", groupStatusFilter);
      if (groupQuery.trim()) params.set("q", groupQuery.trim());
      const res = await apiJson<{ groups: PiGroup[] }>(`/groups?${params.toString()}`, {
        signal: ctrl.signal,
      });
      if (seq !== groupsFetchSeqRef.current) return;
      const nextGroups = res.groups || [];
      setGroups(nextGroups);
      if (groupAttrFilter === "all" && groupStatusFilter === "all" && !groupQuery.trim()) {
        const counts: Record<string, number> = {};
        for (const g of nextGroups) {
          counts[g.attrCode] = (counts[g.attrCode] || 0) + 1;
        }
        setGroupAttrCounts(counts);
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
  }, [groupAttrFilter, groupStatusFilter, groupQuery, onNotice]);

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
      await fetchProfiles();
      await fetchDebugPanelData();
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "加载属性中心失败" });
    } finally {
      setLoading(false);
    }
  }, [fetchProfiles, fetchDebugPanelData, onNotice]);

  useEffect(() => {
    void refreshAll();
  }, [refreshAll]);

  useEffect(() => {
    const pid = selectedProfile?.id ?? "";
    if (subTab === "groups") void fetchGroups(pid);
    if (subTab === "discoveries") void fetchDiscoveries(pid);
    if (subTab === "debug") void fetchDebugPanelData();
  }, [subTab, selectedProfile?.id, fetchGroups, fetchDiscoveries, fetchDebugPanelData]);

  useEffect(() => {
    const onChanged = () => {
      void fetchProfiles();
      const pid = selectedProfile?.id ?? "";
      if (subTab === "groups") void fetchGroups(pid);
      if (subTab === "discoveries") void fetchDiscoveries(pid);
      if (subTab === "debug") void fetchDebugPanelData();
    };
    window.addEventListener("product-hub:product-intel-changed", onChanged);
    return () => window.removeEventListener("product-hub:product-intel-changed", onChanged);
  }, [fetchProfiles, fetchGroups, fetchDiscoveries, fetchDebugPanelData, subTab, selectedProfile?.id]);

  // Cleanup in-flight aborts on unmount
  useEffect(() => {
    return () => {
      groupsAbortRef.current?.abort();
      datasetFieldsAbortRef.current?.abort();
    };
  }, []);

  // Reset group pagination when filters or profile change
  useEffect(() => {
    setGroupPage(1);
  }, [selectedProfile?.id, groupAttrFilter, groupStatusFilter, groupQuery]);

  // Prune stale selectedGroupIds when groups list updates
  useEffect(() => {
    const validIds = new Set(groups.map((g) => g.id));
    setSelectedGroupIds((prev) => {
      const next = prev.filter((id) => validIds.has(id));
      return next.length === prev.length ? prev : next;
    });
  }, [groups]);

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
  // Handlers: Profiles & Attributes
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
      await fetchProfiles();
      setSelectedProfileId(created.id);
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

  const handleSaveAttribute = async () => {
    if (!attrModal || !selectedProfile) return;
    if (!attrModal.code.trim() || !attrModal.label.trim()) {
      onNotice({ state: "error", title: "请填写属性编码与名称" });
      return;
    }
    setSavingAttr(true);
    try {
      const payload = buildAttributePayload(attrModal);
      if (attrModal.adoptDiscoveryId) {
        await apiJson(`/discoveries/${encodeURIComponent(attrModal.adoptDiscoveryId)}/adopt`, {
          method: "POST",
          body: JSON.stringify(payload),
        });
        onNotice({ state: "success", title: `已采纳并新增属性「${attrModal.label}」` });
        await fetchDiscoveries(selectedProfile.id);
      } else {
        await apiJson(`/profiles/${encodeURIComponent(selectedProfile.id)}/attributes`, {
          method: "POST",
          body: JSON.stringify(payload),
        });
        onNotice({ state: "success", title: attrModal.id ? "属性定义已更新" : "属性定义已添加" });
      }
      setAttrModal(null);
      await fetchProfiles();
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "保存属性失败" });
    } finally {
      setSavingAttr(false);
    }
  };

  const handleDeleteAttribute = async (attr: PiAttributeDef) => {
    if (!selectedProfile) return;
    try {
      await apiJson(
        `/profiles/${encodeURIComponent(selectedProfile.id)}/attributes/${encodeURIComponent(attr.id)}`,
        { method: "DELETE" },
      );
      onNotice({ state: "success", title: `已删除属性「${attr.label}」` });
      await fetchProfiles();
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "删除属性失败" });
    }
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
      await fetchGroups(selectedProfile.id);
      await fetchProfiles();
      onNotice({ state: "success", title: "属性组已创建" });
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "创建属性组失败" });
    }
  };

  const handleApproveGroup = async (group: PiGroup) => {
    try {
      await apiJson(`/groups/${encodeURIComponent(group.id)}/approve`, { method: "POST" });
      if (selectedProfile) await fetchGroups(selectedProfile.id);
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
      if (selectedProfile) await fetchGroups(selectedProfile.id);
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
      setDeleteGroupsModal(null);
      if (selectedProfile) await fetchGroups(selectedProfile.id);
      await fetchProfiles();
      onNotice({
        state: "success",
        title: targets.length === 1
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
      if (selectedProfile) await fetchGroups(selectedProfile.id);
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
    setAttrModal({
      ...emptyAttrDraft(),
      adoptDiscoveryId: disc.id,
      code: disc.suggestedCode,
      label: disc.suggestedLabel,
      extractionHint: disc.sampleValues.length > 0 ? `示例值：${disc.sampleValues.slice(0, 4).join("、")}` : "",
    });
  };

  const openAdoptFromDebug = (item: { suggestedCode: string; suggestedLabel: string; rawValue: unknown }) => {
    setAttrModal({
      ...emptyAttrDraft(),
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
    if (!debugText.trim() && imgs.length === 0) {
      onNotice({ state: "error", title: "请输入商品文本或图片地址" });
      return;
    }
    setDebugRunning(true);
    setDebugError(null);
    try {
      const res = await apiJson<PiSingleRunResult>("/run-single", {
        method: "POST",
        body: JSON.stringify({
          profileId: selectedProfile.id,
          text: debugText,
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

  // ------------------------------------------------------------------
  // Derived views (Tab 1 filters, Tab 2 pagination & selection, Tab 4 options)
  // ------------------------------------------------------------------

  const filteredAttributes = useMemo(() => {
    const q = attrQuery.trim().toLowerCase();
    return effectiveAttributes.filter((attr) => {
      if (attrTypeFilter !== "all" && attr.valueType !== attrTypeFilter) return false;
      if (attrPolicyFilter === "grouped" && attr.groupingMode === "none") return false;
      if (attrPolicyFilter === "image" && attr.imagePolicy === "never") return false;
      if (attrPolicyFilter === "required" && !attr.required) return false;
      if (attrPolicyFilter === "disabled" && attr.enabled) return false;
      if (q) {
        const hay = `${attr.label} ${attr.code} ${attr.extractionHint || ""} ${attr.description || ""}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }, [effectiveAttributes, attrQuery, attrTypeFilter, attrPolicyFilter]);

  const hasAttrFilters = Boolean(attrQuery.trim()) || attrTypeFilter !== "all" || attrPolicyFilter !== "all";

  const GROUP_PAGE_SIZE = 25;
  const ALIAS_COLLAPSE_LIMIT = 5;

  const groupById = useMemo(() => {
    const map = new Map<string, PiGroup>();
    for (const g of groups) map.set(g.id, g);
    return map;
  }, [groups]);

  const groupTotalPages = Math.max(1, Math.ceil(groups.length / GROUP_PAGE_SIZE));
  const visibleGroupPage = Math.min(groupPage, groupTotalPages);
  const visibleGroups = useMemo(
    () => groups.slice((visibleGroupPage - 1) * GROUP_PAGE_SIZE, visibleGroupPage * GROUP_PAGE_SIZE),
    [groups, visibleGroupPage],
  );

  const selectedGroupIdSet = useMemo(() => new Set(selectedGroupIds), [selectedGroupIds]);
  const visibleGroupIds = useMemo(() => visibleGroups.map((g) => g.id), [visibleGroups]);
  const allVisibleGroupsSelected = visibleGroupIds.length > 0 && visibleGroupIds.every((id) => selectedGroupIdSet.has(id));
  const someVisibleGroupsSelected = visibleGroupIds.some((id) => selectedGroupIdSet.has(id)) && !allVisibleGroupsSelected;
  const allFilteredGroupsSelected = groups.length > 0 && groups.every((g) => selectedGroupIdSet.has(g.id));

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

  const activeGroupsForMerge = useMemo(
    () => groups.filter((g) => g.status !== "merged"),
    [groups],
  );

  const toggleSelectAllVisibleGroups = (checked: boolean) => {
    setSelectedGroupIds((prev) => {
      const next = new Set(prev);
      for (const id of visibleGroupIds) {
        if (checked) next.add(id);
        else next.delete(id);
      }
      return Array.from(next);
    });
  };

  const selectAllFilteredGroups = () => {
    setSelectedGroupIds(groups.map((g) => g.id));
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
    <section className="desktop-page-view pi-page" aria-label="属性中心">
      <div className="desktop-data-header-row">
        <DesktopPageHeading
          title="属性中心"
          description="配置商品属性提取方案、归组别名词典、新属性发现与批跑调试。"
        />
        <div className="pi-heading-actions">
          {profiles.length > 0 && (
            <StudioSelect
              aria-label="当前属性方案"
              value={selectedProfile?.id ?? ""}
              getPopupContainer={() => document.body}
              onChange={(val: string) => {
                setSelectedProfileId(val);
                setGroupAttrFilter("all");
                setSelectedGroupIds([]);
                setGroupAttrCounts({});
              }}
              style={{ width: 230 }}
            >
              {profiles.map((p) => (
                <StudioSelect.Option key={p.id} value={p.id}>
                  {p.name} · v{p.version}
                </StudioSelect.Option>
              ))}
            </StudioSelect>
          )}
          <StudioButton className="studio-button" disabled={loading} onClick={() => void refreshAll()}>
            <RefreshCw size={14} className={loading ? "animate-spin" : undefined} aria-hidden="true" />
            <span>刷新</span>
          </StudioButton>
        </div>
      </div>

      {!loading && selectedProfile && (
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
              <span className="cf-task-stat-sub tabular-nums">v{selectedProfile.version}</span>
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

      <div className="pi-subtabs" role="tablist" aria-label="属性中心功能区">
        {(
          [
            { id: "profiles", label: "方案与字段", Icon: Layers },
            { id: "groups", label: "属性组与别名", Icon: Tag },
            { id: "discoveries", label: "新属性发现", Icon: Sparkles, badge: totalOpenDiscoveries },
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

      {loading ? (
        <div className="pi-empty-state" role="status">
          <Loader2 size={18} className="desktop-studio-spin" aria-hidden="true" />
          <span>正在加载属性中心…</span>
        </div>
      ) : (
        <div className="pi-content">
          {/* ============================================================
              TAB 1: PROFILES & ATTRIBUTES
             ============================================================ */}
          {subTab === "profiles" && (
            <div className="pi-profiles-layout">
              <aside className="pi-card pi-profile-sidebar">
                <div className="pi-card-header">
                  <h3>属性方案</h3>
                  <div className="pi-inline-actions">
                    <StudioButton
                      className="studio-button"
                      onClick={() => void handleLoadExample()}
                      title="创建一个可选的演示方案"
                    >
                      <Wand2 size={13} aria-hidden="true" />
                      <span>示例</span>
                    </StudioButton>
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
                      <span>新建</span>
                    </StudioButton>
                  </div>
                </div>

                {profiles.length === 0 ? (
                  <div className="cf-task-empty pi-empty-compact" role="status">
                    <p className="cf-task-empty-title">暂无属性方案</p>
                    <p className="cf-task-empty-desc">新建空白方案，或载入示例模板快速开始。</p>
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
                ) : (
                  <ul className="pi-profile-list">
                    {profiles.map((p) => {
                      const active = selectedProfile?.id === p.id;
                      return (
                        <li key={p.id}>
                          <button
                            type="button"
                            className={`pi-profile-item ${active ? "is-selected" : ""}`}
                            aria-current={active ? "true" : undefined}
                            onClick={() => setSelectedProfileId(p.id)}
                          >
                            <div className="pi-profile-item-top">
                              <strong className="truncate">{p.name}</strong>
                              <span className="pi-profile-ver tabular-nums">v{p.version}</span>
                            </div>
                            <div className="pi-profile-item-meta tabular-nums">
                              <span>{formatPiCount(p.stats.ownAttributeCount)} 字段</span>
                              <span>{formatPiCount(p.stats.groupCount)} 组</span>
                              {p.stats.openDiscoveryCount > 0 && (
                                <span className="pi-text-accent">{formatPiCount(p.stats.openDiscoveryCount)} 新发现</span>
                              )}
                            </div>
                          </button>
                        </li>
                      );
                    })}
                  </ul>
                )}
              </aside>

              <div className="pi-card pi-profile-detail">
                {!selectedProfile ? (
                  <div className="cf-task-empty">
                    <p className="cf-task-empty-title">尚未选择属性方案</p>
                    <p className="cf-task-empty-desc">从左侧选择一个已有方案，或点击「新建」创建新方案。</p>
                  </div>
                ) : (
                  <>
                    <div className="pi-card-header">
                      <div className="min-w-0">
                        <div className="pi-detail-title-row">
                          <h3>{selectedProfile.name}</h3>
                          <span className="pi-profile-ver tabular-nums">v{selectedProfile.version}</span>
                        </div>
                        {selectedProfile.description && (
                          <p className="pi-muted-line">{selectedProfile.description}</p>
                        )}
                      </div>
                      <div className="pi-inline-actions">
                        <label className="pi-switch-label">
                          <span>开放新属性发现</span>
                          <Switch
                            size="small"
                            checked={selectedProfile.discoverUndiscovered}
                            onChange={(v) => void handleToggleProfileDiscovery(selectedProfile, v)}
                          />
                        </label>
                        <StudioButton
                          className="studio-button"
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
                          <span>编辑方案</span>
                        </StudioButton>
                        <StudioButton
                          className="studio-icon-button cf-task-row-btn cf-task-row-danger"
                          title="删除方案"
                          aria-label={`删除方案 ${selectedProfile.name}`}
                          onClick={() => void handleDeleteProfile(selectedProfile)}
                        >
                          <Trash2 size={14} aria-hidden="true" />
                        </StudioButton>
                        <StudioButton
                          className="studio-button primary-button"
                          onClick={() => setAttrModal(emptyAttrDraft())}
                        >
                          <Plus size={13} aria-hidden="true" />
                          <span>新增属性</span>
                        </StudioButton>
                      </div>
                    </div>

                    {effectiveAttributes.length === 0 ? (
                      <div className="cf-task-empty">
                        <p className="cf-task-empty-title">当前方案尚无属性字段</p>
                        <p className="cf-task-empty-desc">添加品牌、类目、材质或尺寸等字段，定义提取与归组规则。</p>
                        <StudioButton
                          className="studio-button primary-button"
                          onClick={() => setAttrModal(emptyAttrDraft())}
                        >
                          <Plus size={13} aria-hidden="true" />
                          <span>添加第一个属性</span>
                        </StudioButton>
                      </div>
                    ) : (
                      <>
                        <div className="pi-toolbar pi-attr-filter-bar">
                          <div className="pi-toolbar-left">
                            <div className="desktop-search-box pi-search-box-unified">
                              <Search size={14} aria-hidden="true" />
                              <input
                                type="text"
                                placeholder="搜索属性名、编码或提示词..."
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
                            <StudioSelect
                              aria-label="按数据形态筛选"
                              value={attrTypeFilter}
                              onChange={setAttrTypeFilter}
                              getPopupContainer={() => document.body}
                              style={{ width: 128 }}
                            >
                              <StudioSelect.Option value="all">全部形态</StudioSelect.Option>
                              {(Object.keys(VALUE_TYPE_LABELS) as PiValueType[]).map((k) => (
                                <StudioSelect.Option key={k} value={k}>
                                  {VALUE_TYPE_LABELS[k]}
                                </StudioSelect.Option>
                              ))}
                            </StudioSelect>
                            <StudioSelect
                              aria-label="按策略筛选"
                              value={attrPolicyFilter}
                              onChange={setAttrPolicyFilter}
                              getPopupContainer={() => document.body}
                              style={{ width: 128 }}
                            >
                              <StudioSelect.Option value="all">全部策略</StudioSelect.Option>
                              <StudioSelect.Option value="grouped">启用归组</StudioSelect.Option>
                              <StudioSelect.Option value="image">启用看图</StudioSelect.Option>
                              <StudioSelect.Option value="required">必填字段</StudioSelect.Option>
                              <StudioSelect.Option value="disabled">已停用</StudioSelect.Option>
                            </StudioSelect>
                            {hasAttrFilters && (
                              <StudioButton
                                className="studio-button"
                                onClick={() => {
                                  setAttrQuery("");
                                  setAttrTypeFilter("all");
                                  setAttrPolicyFilter("all");
                                }}
                              >
                                <span>重置</span>
                              </StudioButton>
                            )}
                          </div>
                          <span className="pi-muted-line tabular-nums">
                            显示 {formatPiCount(filteredAttributes.length)} / {formatPiCount(effectiveAttributes.length)} 项
                          </span>
                        </div>

                        {filteredAttributes.length === 0 ? (
                          <div className="cf-task-empty pi-empty-compact" role="status">
                            <p className="cf-task-empty-title">没有匹配的属性字段</p>
                            <p className="cf-task-empty-desc">尝试调整搜索词或形态/策略筛选条件。</p>
                            <StudioButton
                              className="studio-button"
                              onClick={() => {
                                setAttrQuery("");
                                setAttrTypeFilter("all");
                                setAttrPolicyFilter("all");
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
                                  <th>类型与解析</th>
                                  <th>看图策略</th>
                                  <th>归组策略</th>
                                  <th>状态</th>
                                  <th className="pi-col-actions">操作</th>
                                </tr>
                              </thead>
                              <tbody>
                                {filteredAttributes.map((attr) => (
                                  <tr key={attr.id}>
                                    <td>
                                      <div className="pi-cell-title">
                                        <strong>{attr.label}</strong>
                                        <span className="pi-code-quiet">{attr.code}</span>
                                        {attr.required && <span className="pi-chip pi-chip-warn">必填</span>}
                                        {attr.multiValue && <span className="pi-chip">多值</span>}
                                      </div>
                                      {attr.extractionHint && (
                                        <div className="pi-cell-sub pi-hint-clamp" title={attr.extractionHint}>{attr.extractionHint}</div>
                                      )}
                                    </td>
                                    <td>
                                      <div className="pi-cell-primary">{VALUE_TYPE_LABELS[attr.valueType]}</div>
                                      {attr.valueType === "numeric" && attr.parseConfig?.targetUnit && (
                                        <div className="pi-cell-sub tabular-nums">
                                          单位 {attr.parseConfig.targetUnit}
                                          {attr.parseConfig.minValue != null || attr.parseConfig.maxValue != null
                                            ? ` · ${attr.parseConfig.minValue ?? "-∞"}~${attr.parseConfig.maxValue ?? "+∞"}`
                                            : ""}
                                        </div>
                                      )}
                                      {attr.valueType === "composite" && Array.isArray(attr.parseConfig?.subFields) && (
                                        <div className="pi-cell-sub">
                                          {attr.parseConfig.subFields.map((s: any) => s.label || s.key).join(" / ")}
                                        </div>
                                      )}
                                    </td>
                                    <td>
                                      <div className="pi-cell-title">
                                        <span className={attr.imagePolicy === "never" ? "pi-cell-muted" : "pi-cell-primary"}>
                                          {IMAGE_POLICY_LABELS[attr.imagePolicy]}
                                        </span>
                                        {attr.imagePolicy !== "never" && attr.imageConfig?.requiresOcr && (
                                          <span className="pi-chip pi-chip-accent">OCR</span>
                                        )}
                                      </div>
                                    </td>
                                    <td>
                                      <div className={attr.groupingMode === "none" ? "pi-cell-muted" : "pi-cell-primary"}>
                                        {GROUPING_MODE_LABELS[attr.groupingMode]}
                                      </div>
                                      {attr.groupingMode !== "none" && (
                                        <div className="pi-cell-sub">
                                          {attr.groupingConfig?.scopeAttrCode ? `作用域 ${attr.groupingConfig.scopeAttrCode} · ` : ""}
                                          {attr.groupingConfig?.strictness === "strict" ? "严格" : "常规"}
                                          {attr.groupingConfig?.newGroupStatus === "pending" ? " · 新组待审" : ""}
                                        </div>
                                      )}
                                    </td>
                                    <td className="pi-col-status">
                                      <span className={`pi-status-dot ${attr.enabled ? "is-ok" : "is-muted"}`}>
                                        {attr.enabled ? "启用" : "停用"}
                                      </span>
                                    </td>
                                    <td className="pi-col-actions">
                                      <div className="cf-task-row-actions">
                                        <StudioButton
                                          className="studio-icon-button cf-task-row-btn cf-task-row-detail"
                                          title="编辑属性"
                                          aria-label={`编辑属性 ${attr.label}`}
                                          onClick={() => setAttrModal(attrToDraft(attr))}
                                        >
                                          <Pencil size={13} aria-hidden="true" />
                                        </StudioButton>
                                        <StudioButton
                                          className="studio-icon-button cf-task-row-btn cf-task-row-danger"
                                          title="删除属性"
                                          aria-label={`删除属性 ${attr.label}`}
                                          onClick={() => void handleDeleteAttribute(attr)}
                                        >
                                          <Trash2 size={13} aria-hidden="true" />
                                        </StudioButton>
                                      </div>
                                    </td>
                                  </tr>
                                ))}
                              </tbody>
                            </table>
                          </div>
                        )}
                      </>
                    )}
                  </>
                )}
              </div>
            </div>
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
                      已勾选 <strong>{formatPiCount(selectedGroupIds.length)}</strong> / {formatPiCount(groups.length)} 个属性组
                      （支持跨页保留）
                    </span>
                    {!allFilteredGroupsSelected && groups.length > visibleGroups.length && (
                      <button
                        type="button"
                        className="pi-link-btn"
                        onClick={selectAllFilteredGroups}
                      >
                        全选当前筛选的全部 {formatPiCount(groups.length)} 项
                      </button>
                    )}
                    <button
                      type="button"
                      className="pi-link-btn pi-link-btn-muted"
                      onClick={() => setSelectedGroupIds([])}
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
                                    setSelectedGroupIds((prev) =>
                                      e.target.checked
                                        ? prev.includes(g.id)
                                          ? prev
                                          : [...prev, g.id]
                                        : prev.filter((id) => id !== g.id),
                                    );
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
                                    return (
                                      <span
                                        key={a.id}
                                        className={`pi-alias-chip ${isCanon ? "is-canonical" : ""}`}
                                        title={isCanon ? "当前标准名" : a.rawAlias}
                                      >
                                        <span>{a.rawAlias}</span>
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
                    totalItems={groups.length}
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

                {debugError && <div className="pi-error-banner" role="alert">{debugError}</div>}

                {debugResult && (
                  <div className="pi-trace-stack">
                    {/* Step 1 + 2 Summary */}
                    <div className="pi-trace-summary">
                      <span className="pi-chip tabular-nums">方案 v{debugResult.profileVersion}</span>
                      <span className="pi-chip">{debugResult.cacheHit ? "命中内容缓存" : "实时推理"}</span>
                      <span className={`pi-chip ${debugResult.trace.step2Image?.triggered ? "pi-chip-accent" : ""}`}>
                        <ImageIcon size={12} aria-hidden="true" />
                        {debugResult.trace.step2Image?.triggered
                          ? `触发看图补抽 (${debugResult.trace.step2Image.budgetMode === "ocr" ? "OCR高预算" : "标准低预算"} · ${debugResult.trace.step2Image.imageCount}张 · 补全 ${debugResult.trace.step2Image.filledAttrCodes.length} 项)`
                          : `未触发看图 (${debugResult.trace.step2Image?.reason || "无需看图"})`}
                      </span>
                    </div>

                    {/* Step 1 & 2 Attributes + Step 3 Grouping unified view */}
                    <div className="pi-table-wrap">
                      <table className="pi-table">
                        <thead>
                          <tr>
                            <th>属性</th>
                            <th>提取原值与标准化</th>
                            <th>来源与状态</th>
                            <th>归组结果</th>
                            <th>证据</th>
                          </tr>
                        </thead>
                        <tbody>
                          {Object.values(debugResult.attributes).map((attr) => {
                            const gTrace = debugResult.trace.step3Grouping?.[attr.code];
                            const grp = debugResult.groups?.[attr.code];
                            return (
                              <tr key={attr.code}>
                                <td>
                                  <strong>{attr.label}</strong>
                                  <div className="pi-code-quiet">{attr.code}</div>
                                </td>
                                <td>
                                  <div>{formatVal(attr.rawValue)}</div>
                                  {attr.normalizedValue != null &&
                                    formatVal(attr.normalizedValue) !== formatVal(attr.rawValue) && (
                                      <div className="pi-cell-sub">标准：{formatVal(attr.normalizedValue)}</div>
                                    )}
                                  {attr.parsedValue !== null && typeof attr.parsedValue === "object" && (
                                    <div className="pi-cell-sub">{formatVal(attr.parsedValue)}</div>
                                  )}
                                </td>
                                <td>
                                  <div className="pi-cell-title">
                                    <span className={`pi-chip ${attr.source === "image" ? "pi-chip-accent" : ""}`}>
                                      {attr.source === "image" ? "看图" : "文本"}
                                    </span>
                                    <span
                                      className={`pi-chip ${
                                        attr.status === "ok"
                                          ? "pi-chip-ok"
                                          : attr.status === "unit_suspect" || attr.status === "ambiguous"
                                            ? "pi-chip-warn"
                                            : ""
                                      }`}
                                    >
                                      {ATTR_STATUS_LABELS[attr.status] || attr.status}
                                    </span>
                                  </div>
                                  {attr.warning && <div className="pi-cell-sub">{attr.warning}</div>}
                                </td>
                                <td>
                                  {gTrace ? (
                                    <>
                                      <div className="pi-cell-primary">{PATH_LABELS[gTrace.path] || gTrace.path}</div>
                                      {grp?.groupCode && (
                                        <div className="pi-cell-sub">
                                          {grp.canonicalName} · <span className="pi-code-quiet">{grp.groupCode}</span>
                                          {gTrace.candidatesCount > 0 ? ` (候选 ${gTrace.candidatesCount})` : ""}
                                        </div>
                                      )}
                                    </>
                                  ) : (
                                    <span className="cf-task-rows-empty">—</span>
                                  )}
                                </td>
                                <td className="pi-cell-sub">{attr.evidence || "—"}</td>
                              </tr>
                            );
                          })}
                        </tbody>
                      </table>
                    </div>

                    {/* Step 4 Discovered attributes */}
                    {debugResult.discoveredAttributes.length > 0 && (
                      <div className="pi-discovered-box">
                        <h4>
                          <Sparkles size={14} aria-hidden="true" /> 发现的未定义属性 ({debugResult.discoveredAttributes.length})
                        </h4>
                        <div className="pi-discovered-list">
                          {debugResult.discoveredAttributes.map((d, idx) => (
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
                )}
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
                          <th>触发方式</th>
                          <th>状态</th>
                          <th>进度</th>
                          <th>命中与产出摘要</th>
                        </tr>
                      </thead>
                      <tbody>
                        {jobs.slice(0, 15).map((j) => {
                          const jobRatio = j.total > 0 ? Math.min(1, Math.max(0, j.processed / j.total)) : null;
                          const jobTone = j.status === "completed" ? "success" : j.status === "failed" ? "danger" : "accent";
                          return (
                            <tr key={j.id}>
                              <td>
                                <strong>{j.datasetName}</strong>
                                <div className="pi-code-quiet">{j.id}</div>
                              </td>
                              <td className="pi-cell-muted">{JOB_TRIGGER_LABELS[j.triggerSource] || j.triggerSource}</td>
                              <td>
                                <span
                                  className={`pi-chip ${
                                    j.status === "completed"
                                      ? "pi-chip-ok"
                                      : j.status === "failed"
                                        ? "pi-chip-danger"
                                        : "pi-chip-warn"
                                  }`}
                                >
                                  {JOB_STATUS_LABELS[j.status] || j.status}
                                </span>
                              </td>
                              <td>
                                <div className="cf-task-progress">
                                  <span className="cf-task-progress-text tabular-nums" data-tone={jobTone}>
                                    {formatPiCount(j.processed)} / {formatPiCount(j.total)}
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
                                看图 {formatPiCount(j.imageTriggeredCount)} · 词典 {formatPiCount(j.dictHitCount)} · 模型归组 {formatPiCount(j.llmGroupCalls)} · 新组 {formatPiCount(j.newGroupsCreated)} · 新发现 {formatPiCount(j.discoveriesFound)}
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
        </div>
      )}

      {/* ============================================================
          MODAL: CREATE / EDIT PROFILE
         ============================================================ */}
      {profileModal && (
        <Modal
          visible
          alignCenter
          className="workbench-modal"
          title={profileModal.mode === "create" ? "新建属性方案" : "编辑属性方案"}
          getChildrenPopupContainer={() => document.body}
          onCancel={() => setProfileModal(null)}
          footer={
            <div className="workflow-delete-actions">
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
          MODAL: CREATE / EDIT / ADOPT ATTRIBUTE
         ============================================================ */}
      {attrModal && (
        <Modal
          visible
          alignCenter
          style={{ width: 680 }}
          className="workbench-modal"
          title={
            attrModal.adoptDiscoveryId
              ? "采纳为正式属性"
              : attrModal.id
                ? "编辑属性定义"
                : "新增属性定义"
          }
          getChildrenPopupContainer={() => document.body}
          onCancel={() => !savingAttr && setAttrModal(null)}
          footer={
            <div className="workflow-delete-actions">
              <StudioButton className="studio-button" disabled={savingAttr} onClick={() => setAttrModal(null)}>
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
          <div className="pi-modal-form pi-modal-scroll">
            <div className="pi-grid-2">
              <div className="pi-field">
                <label>属性编码 (code) *</label>
                <input
                  className="desktop-field-input"
                  placeholder="例如：brand / dimensions"
                  value={attrModal.code}
                  onChange={(e) => setAttrModal({ ...attrModal, code: e.target.value })}
                />
              </div>
              <div className="pi-field">
                <label>显示名称 (label) *</label>
                <input
                  className="desktop-field-input"
                  placeholder="例如：品牌"
                  value={attrModal.label}
                  onChange={(e) => setAttrModal({ ...attrModal, label: e.target.value })}
                />
              </div>
            </div>

            <div className="pi-field">
              <label>抽取提示词 (extractionHint)</label>
              <input
                className="desktop-field-input"
                placeholder="例如：优先提取官方品牌名，忽略促销修饰词"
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
              <div className="pi-field" style={{ width: 90 }}>
                <input
                  type="number"
                  className="desktop-field-input"
                  title="排序号"
                  value={attrModal.sortOrder}
                  onChange={(e) => setAttrModal({ ...attrModal, sortOrder: Number(e.target.value) || 0 })}
                />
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
                    onChange={(v: PiValueType) => setAttrModal({ ...attrModal, valueType: v })}
                    style={{ width: "100%" }}
                  >
                    {(Object.keys(VALUE_TYPE_LABELS) as PiValueType[]).map((k) => (
                      <StudioSelect.Option key={k} value={k}>
                        {VALUE_TYPE_LABELS[k]} ({k})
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
                    <label>最小值校验（超界标记 unit_suspect）</label>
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
                {attrModal.imagePolicy !== "never" && (
                  <div className="pi-field">
                    <label>视觉提示 (visualHint)</label>
                    <input
                      className="desktop-field-input"
                      placeholder="例如：识别铭牌或表盘文字"
                      value={attrModal.visualHint}
                      onChange={(e) => setAttrModal({ ...attrModal, visualHint: e.target.value })}
                    />
                  </div>
                )}
              </div>
              {attrModal.imagePolicy !== "never" && (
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

            {/* Section: Grouping Policy */}
            <div className="pi-form-group">
              <h4>归组模式与作用域依赖</h4>
              <div className="pi-grid-2">
                <div className="pi-field">
                  <label>归组模式</label>
                  <StudioSelect
                    value={attrModal.groupingMode}
                    onChange={(v: PiGroupingMode) => setAttrModal({ ...attrModal, groupingMode: v })}
                    style={{ width: "100%" }}
                  >
                    {(Object.keys(GROUPING_MODE_LABELS) as PiGroupingMode[]).map((k) => (
                      <StudioSelect.Option key={k} value={k}>
                        {GROUPING_MODE_LABELS[k]}
                      </StudioSelect.Option>
                    ))}
                  </StudioSelect>
                </div>
                {attrModal.groupingMode !== "none" && (
                  <div className="pi-field">
                    <label>作用域依赖属性 (scopeAttrCode)</label>
                    <StudioSelect
                      value={attrModal.scopeAttrCode}
                      showSearch
                      getPopupContainer={() => document.body}
                      filterOption={matchSelectOption}
                      onChange={(v: string) => setAttrModal({ ...attrModal, scopeAttrCode: v })}
                      style={{ width: "100%" }}
                    >
                      <StudioSelect.Option value="" extra="全局 global">全局（不依赖其他属性）</StudioSelect.Option>
                      {effectiveAttributes
                        .filter((a) => a.code !== attrModal.code)
                        .map((a) => {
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
              </div>
              {attrModal.groupingMode !== "none" && (
                <div className="pi-grid-4" style={{ marginTop: 8 }}>
                  <div className="pi-field">
                    <label>严格度</label>
                    <StudioSelect
                      value={attrModal.strictness}
                      onChange={(v: PiStrictness) => setAttrModal({ ...attrModal, strictness: v })}
                      style={{ width: "100%" }}
                    >
                      <StudioSelect.Option value="normal">常规 (normal)</StudioSelect.Option>
                      <StudioSelect.Option value="strict">严格 (strict)</StudioSelect.Option>
                    </StudioSelect>
                  </div>
                  <div className="pi-field">
                    <label>新组初始状态</label>
                    <StudioSelect
                      value={attrModal.newGroupStatus}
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
                      onChange={(v: PiModelTier) => setAttrModal({ ...attrModal, modelTier: v })}
                      style={{ width: "100%" }}
                    >
                      <StudioSelect.Option value="default">默认模型</StudioSelect.Option>
                      <StudioSelect.Option value="advanced">高级模型</StudioSelect.Option>
                    </StudioSelect>
                  </div>
                  {attrModal.groupingMode === "dict_then_recall_llm" && (
                    <div className="pi-field">
                      <label>召回 Top-K</label>
                      <input
                        type="number"
                        min={1}
                        max={100}
                        className="desktop-field-input"
                        value={attrModal.topK}
                        onChange={(e) => setAttrModal({ ...attrModal, topK: Number(e.target.value) || 20 })}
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
          MODAL: CREATE GROUP
         ============================================================ */}
      {newGroupModal && (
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
      {editGroupModal && (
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
                        {a.rawAlias}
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
      {deleteGroupsModal && (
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
      {mergeModal && (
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
    </section>
  );
}
