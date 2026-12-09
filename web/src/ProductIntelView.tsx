import { useCallback, useEffect, useMemo, useState } from "react";
import { Modal, Switch } from "@arco-design/web-react";
import {
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Eye,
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
import { StudioSelect } from "@/components/ui/StudioSelect";
import { DesktopPageHeading } from "./DesktopPageHeading";
import type { OperationNotice } from "./DesktopNotice";
import type {
  PiAttributeDef,
  PiDatasetBinding,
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

export function ProductIntelView({
  onNotice,
}: {
  onNotice: (notice: OperationNotice) => void;
}) {
  const [subTab, setSubTab] = useState<PiSubTab>("profiles");
  const [loading, setLoading] = useState(true);
  const [profiles, setProfiles] = useState<PiProfile[]>([]);
  const [selectedProfileId, setSelectedProfileId] = useState<string>("");

  // Groups state
  const [groups, setGroups] = useState<PiGroup[]>([]);
  const [groupAttrFilter, setGroupAttrFilter] = useState<string>("all");
  const [groupStatusFilter, setGroupStatusFilter] = useState<string>("all");
  const [groupQuery, setGroupQuery] = useState("");
  const [selectedGroupIds, setSelectedGroupIds] = useState<string[]>([]);
  const [aliasDraftByGroup, setAliasDraftByGroup] = useState<Record<string, string>>({});

  // Discoveries state
  const [discoveries, setDiscoveries] = useState<PiDiscovery[]>([]);
  const [discoveryStatusFilter, setDiscoveryStatusFilter] = useState<string>("open");

  // Debug & batch & model settings state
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
  const [bindingDataset, setBindingDataset] = useState("");
  const [bindingTextFields, setBindingTextFields] = useState("");
  const [bindingImageFields, setBindingImageFields] = useState("");
  const [bindingAutoTrigger, setBindingAutoTrigger] = useState(false);

  const [settings, setSettings] = useState<PiModelSettings | null>(null);
  const [defaultApiKeyInput, setDefaultApiKeyInput] = useState("");
  const [advApiKeyInput, setAdvApiKeyInput] = useState("");
  const [embApiKeyInput, setEmbApiKeyInput] = useState("");
  const [showAdvancedModelConfig, setShowAdvancedModelConfig] = useState(false);
  const [savingSettings, setSavingSettings] = useState(false);
  const [testingTarget, setTestingTarget] = useState<string | null>(null);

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
    if (!pid) {
      setGroups([]);
      return;
    }
    const params = new URLSearchParams({ profileId: pid });
    if (groupAttrFilter !== "all") params.set("attrCode", groupAttrFilter);
    if (groupStatusFilter !== "all") params.set("status", groupStatusFilter);
    if (groupQuery.trim()) params.set("q", groupQuery.trim());
    const res = await apiJson<{ groups: PiGroup[] }>(`/groups?${params.toString()}`);
    setGroups(res.groups);
  }, [groupAttrFilter, groupStatusFilter, groupQuery]);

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
      if (selectedProfile) await fetchGroups(selectedProfile.id);
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "添加别名失败" });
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

  const handleCreateBinding = async () => {
    if (!selectedProfile || !bindingDataset.trim()) {
      onNotice({ state: "error", title: "请选择或输入数据集名称" });
      return;
    }
    try {
      await apiJson("/bindings", {
        method: "POST",
        body: JSON.stringify({
          datasetName: bindingDataset.trim(),
          profileId: selectedProfile.id,
          textFields: bindingTextFields.split(/[,，]/).map((s) => s.trim()).filter(Boolean),
          imageFields: bindingImageFields.split(/[,，]/).map((s) => s.trim()).filter(Boolean),
          autoTrigger: bindingAutoTrigger,
          enabled: true,
        }),
      });
      setBindingDataset("");
      setBindingTextFields("");
      setBindingImageFields("");
      await fetchDebugPanelData();
      onNotice({ state: "success", title: "数据集绑定已保存" });
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "保存绑定失败" });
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
      await fetchDebugPanelData();
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "删除绑定失败" });
    }
  };

  const handleSaveSettings = async () => {
    if (!settings) return;
    setSavingSettings(true);
    try {
      const updated = await apiJson<PiModelSettings>("/settings", {
        method: "PUT",
        body: JSON.stringify({
          defaultModel: {
            baseUrl: settings.defaultModel.baseUrl,
            ...(defaultApiKeyInput.trim() ? { apiKey: defaultApiKeyInput.trim() } : {}),
            model: settings.defaultModel.model,
            maxCompletionTokens: Number(settings.defaultModel.maxCompletionTokens) || 4096,
            enablePrefixCacheOrdering: settings.defaultModel.enablePrefixCacheOrdering !== false,
          },
          advancedModel: {
            enabled: Boolean(settings.advancedModel.enabled),
            baseUrl: settings.advancedModel.baseUrl,
            ...(advApiKeyInput.trim() ? { apiKey: advApiKeyInput.trim() } : {}),
            model: settings.advancedModel.model,
            enableThinking: settings.advancedModel.enableThinking !== false,
            maxCompletionTokens: Number(settings.advancedModel.maxCompletionTokens) || 8192,
          },
          embeddingModel: {
            enabled: Boolean(settings.embeddingModel.enabled),
            baseUrl: settings.embeddingModel.baseUrl,
            ...(embApiKeyInput.trim() ? { apiKey: embApiKeyInput.trim() } : {}),
            model: settings.embeddingModel.model,
            dimensions: settings.embeddingModel.dimensions ? Number(settings.embeddingModel.dimensions) : 512,
          },
          imageBudget: settings.imageBudget,
        }),
      });
      setSettings(updated);
      setDefaultApiKeyInput("");
      setAdvApiKeyInput("");
      setEmbApiKeyInput("");
      onNotice({ state: "success", title: "模型与图像预算配置已保存" });
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "保存配置失败" });
    } finally {
      setSavingSettings(false);
    }
  };

  const handleTestModel = async (target: "default" | "advanced" | "embedding") => {
    if (!settings) return;
    setTestingTarget(target);
    try {
      const override = target === "default"
        ? {
            baseUrl: settings.defaultModel.baseUrl,
            model: settings.defaultModel.model,
            ...(defaultApiKeyInput.trim() ? { apiKey: defaultApiKeyInput.trim() } : {}),
          }
        : target === "advanced"
          ? {
              enabled: true,
              baseUrl: settings.advancedModel.baseUrl,
              model: settings.advancedModel.model,
              ...(advApiKeyInput.trim() ? { apiKey: advApiKeyInput.trim() } : {}),
            }
          : {
              enabled: true,
              baseUrl: settings.embeddingModel.baseUrl,
              model: settings.embeddingModel.model,
              dimensions: settings.embeddingModel.dimensions ? Number(settings.embeddingModel.dimensions) : 512,
              ...(embApiKeyInput.trim() ? { apiKey: embApiKeyInput.trim() } : {}),
            };
      const res = await apiJson<{ ok: boolean; message: string }>("/settings/test", {
        method: "POST",
        body: JSON.stringify({ target, override }),
      });
      onNotice({ state: res.ok ? "success" : "error", title: res.message });
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "连接测试失败" });
    } finally {
      setTestingTarget(null);
    }
  };

  // ------------------------------------------------------------------
  // Render
  // ------------------------------------------------------------------

  const activeGroupsForMerge = useMemo(
    () => groups.filter((g) => g.status !== "merged"),
    [groups],
  );

  return (
    <section className="desktop-page-view pi-page">
      <DesktopPageHeading
        title="属性中心"
        description="全可配置商品属性方案、按需看图补抽、属性归组治理与新属性发现"
      >
        <div className="pi-heading-actions">
          {profiles.length > 0 && (
            <StudioSelect
              value={selectedProfile?.id ?? ""}
              onChange={(val: string) => {
                setSelectedProfileId(val);
                setGroupAttrFilter("all");
                setSelectedGroupIds([]);
              }}
              style={{ minWidth: 200 }}
            >
              {profiles.map((p) => (
                <StudioSelect.Option key={p.id} value={p.id}>
                  {p.name} (v{p.version})
                </StudioSelect.Option>
              ))}
            </StudioSelect>
          )}
          <StudioButton className="studio-button" onClick={() => void refreshAll()}>
            <RefreshCw size={14} />
            <span>刷新</span>
          </StudioButton>
        </div>
      </DesktopPageHeading>

      <div className="pi-subtabs" role="tablist" aria-label="属性中心功能区">
        {(
          [
            { id: "profiles", label: "属性方案与字段配置", Icon: Layers },
            { id: "groups", label: "属性组与别名管理", Icon: Tag },
            { id: "discoveries", label: "新属性发现池", Icon: Sparkles, badge: totalOpenDiscoveries },
            { id: "debug", label: "试跑调试与批跑设置", Icon: Play },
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
              <Icon size={14} />
              <span>{label}</span>
              {badge > 0 && <span className="pi-tab-badge">{badge}</span>}
            </button>
          );
        })}
      </div>

      {loading ? (
        <div className="pi-empty-state">
          <Loader2 size={18} className="desktop-studio-spin" />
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
                      <Wand2 size={13} />
                      <span>示例模板</span>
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
                      <Plus size={13} />
                      <span>新建</span>
                    </StudioButton>
                  </div>
                </div>

                {profiles.length === 0 ? (
                  <div className="pi-empty-state">
                    <p>暂无属性方案</p>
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
                        <Plus size={13} />
                        <span>新建属性方案</span>
                      </StudioButton>
                      <StudioButton className="studio-button" onClick={() => void handleLoadExample()}>
                        <Wand2 size={13} />
                        <span>载入示例方案</span>
                      </StudioButton>
                    </div>
                  </div>
                ) : (
                  <ul className="pi-profile-list">
                    {profiles.map((p) => (
                      <li
                        key={p.id}
                        className={`pi-profile-item ${selectedProfile?.id === p.id ? "is-selected" : ""}`}
                        onClick={() => setSelectedProfileId(p.id)}
                      >
                        <div className="pi-profile-item-top">
                          <strong>{p.name}</strong>
                          <span className="pi-chip">v{p.version}</span>
                        </div>
                        <div className="pi-profile-item-meta">
                          <span>{p.stats.ownAttributeCount} 字段</span>
                          <span>{p.stats.groupCount} 组</span>
                          {p.stats.openDiscoveryCount > 0 && (
                            <span className="pi-text-accent">{p.stats.openDiscoveryCount} 新发现</span>
                          )}
                        </div>
                      </li>
                    ))}
                  </ul>
                )}
              </aside>

              <div className="pi-card pi-profile-detail">
                {!selectedProfile ? (
                  <div className="pi-empty-state">请选择或新建一个属性方案</div>
                ) : (
                  <>
                    <div className="pi-card-header">
                      <div>
                        <h3>{selectedProfile.name}</h3>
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
                          <Pencil size={13} />
                          <span>编辑方案</span>
                        </StudioButton>
                        <StudioButton
                          className="studio-button"
                          onClick={() => void handleDeleteProfile(selectedProfile)}
                        >
                          <Trash2 size={13} />
                        </StudioButton>
                        <StudioButton
                          className="studio-button primary-button"
                          onClick={() => setAttrModal(emptyAttrDraft())}
                        >
                          <Plus size={13} />
                          <span>新增属性</span>
                        </StudioButton>
                      </div>
                    </div>

                    {effectiveAttributes.length === 0 ? (
                      <div className="pi-empty-state">
                        <p>当前方案尚无属性字段</p>
                        <StudioButton
                          className="studio-button primary-button"
                          onClick={() => setAttrModal(emptyAttrDraft())}
                        >
                          <Plus size={13} />
                          <span>添加第一个属性</span>
                        </StudioButton>
                      </div>
                    ) : (
                      <div className="pi-table-wrap">
                        <table className="pi-table">
                          <thead>
                            <tr>
                              <th>属性编码 / 名称</th>
                              <th>数据形态与解析</th>
                              <th>看图补抽</th>
                              <th>归组策略</th>
                              <th>状态</th>
                              <th className="pi-col-actions">操作</th>
                            </tr>
                          </thead>
                          <tbody>
                            {effectiveAttributes.map((attr) => (
                              <tr key={attr.id}>
                                <td>
                                  <div className="pi-cell-title">
                                    <strong>{attr.label}</strong>
                                    <span className="pi-code">{attr.code}</span>
                                    {attr.required && <span className="pi-chip pi-chip-warn">必填</span>}
                                    {attr.multiValue && <span className="pi-chip">多值</span>}
                                  </div>
                                  {attr.extractionHint && (
                                    <div className="pi-cell-sub">{attr.extractionHint}</div>
                                  )}
                                </td>
                                <td>
                                  <span className="pi-chip">{VALUE_TYPE_LABELS[attr.valueType]}</span>
                                  {attr.valueType === "numeric" && attr.parseConfig?.targetUnit && (
                                    <div className="pi-cell-sub">
                                      单位 {attr.parseConfig.targetUnit}
                                      {attr.parseConfig.minValue != null || attr.parseConfig.maxValue != null
                                        ? ` · ${attr.parseConfig.minValue ?? "-∞"}~${attr.parseConfig.maxValue ?? "+∞"}`
                                        : ""}
                                    </div>
                                  )}
                                  {attr.valueType === "composite" && Array.isArray(attr.parseConfig?.subFields) && (
                                    <div className="pi-cell-sub">
                                      子字段：{attr.parseConfig.subFields.map((s: any) => s.label || s.key).join(" / ")}
                                    </div>
                                  )}
                                </td>
                                <td>
                                  <span>{IMAGE_POLICY_LABELS[attr.imagePolicy]}</span>
                                  {attr.imagePolicy !== "never" && attr.imageConfig?.requiresOcr && (
                                    <span className="pi-chip pi-chip-accent" style={{ marginLeft: 6 }}>OCR</span>
                                  )}
                                </td>
                                <td>
                                  <span>{GROUPING_MODE_LABELS[attr.groupingMode]}</span>
                                  {attr.groupingMode !== "none" && (
                                    <div className="pi-cell-sub">
                                      {attr.groupingConfig?.scopeAttrCode ? `作用域:${attr.groupingConfig.scopeAttrCode} · ` : ""}
                                      {attr.groupingConfig?.strictness === "strict" ? "严格" : "常规"}
                                      {attr.groupingConfig?.newGroupStatus === "pending" ? " · 新组待审" : ""}
                                    </div>
                                  )}
                                </td>
                                <td>
                                  <span className={`pi-status-dot ${attr.enabled ? "is-ok" : "is-muted"}`}>
                                    {attr.enabled ? "启用" : "停用"}
                                  </span>
                                </td>
                                <td className="pi-col-actions">
                                  <StudioButton
                                    className="studio-button"
                                    onClick={() => setAttrModal(attrToDraft(attr))}
                                  >
                                    <Pencil size={13} />
                                  </StudioButton>
                                  <StudioButton
                                    className="studio-button"
                                    onClick={() => void handleDeleteAttribute(attr)}
                                  >
                                    <Trash2 size={13} />
                                  </StudioButton>
                                </td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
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
                    value={groupAttrFilter}
                    onChange={setGroupAttrFilter}
                    style={{ width: 160 }}
                  >
                    <StudioSelect.Option value="all">全部属性</StudioSelect.Option>
                    {effectiveAttributes.map((a) => (
                      <StudioSelect.Option key={a.code} value={a.code}>
                        {a.label} ({a.code})
                      </StudioSelect.Option>
                    ))}
                  </StudioSelect>
                  <StudioSelect
                    value={groupStatusFilter}
                    onChange={setGroupStatusFilter}
                    style={{ width: 130 }}
                  >
                    <StudioSelect.Option value="all">全部状态</StudioSelect.Option>
                    <StudioSelect.Option value="active">已生效</StudioSelect.Option>
                    <StudioSelect.Option value="pending">待审核</StudioSelect.Option>
                    <StudioSelect.Option value="merged">已合并</StudioSelect.Option>
                  </StudioSelect>
                  <div className="pi-search-box">
                    <Search size={14} />
                    <input
                      className="desktop-field-input"
                      placeholder="搜索组编码、标准名或别名"
                      value={groupQuery}
                      onChange={(e) => setGroupQuery(e.target.value)}
                    />
                  </div>
                </div>
                <div className="pi-inline-actions">
                  <StudioButton
                    className="studio-button"
                    disabled={selectedGroupIds.length < 2}
                    onClick={() => {
                      setMergeModal({
                        sourceIds: selectedGroupIds,
                        targetGroupId: selectedGroupIds[0] ?? "",
                      });
                    }}
                  >
                    <GitMerge size={13} />
                    <span>合并重定向 ({selectedGroupIds.length})</span>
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
                    <Plus size={13} />
                    <span>新建属性组</span>
                  </StudioButton>
                </div>
              </div>

              {groups.length === 0 ? (
                <div className="pi-empty-state">暂无属性组记录</div>
              ) : (
                <div className="pi-table-wrap">
                  <table className="pi-table">
                    <thead>
                      <tr>
                        <th style={{ width: 36 }} />
                        <th>属性 / 作用域</th>
                        <th>组编码 / 标准名</th>
                        <th>状态</th>
                        <th>别名词典</th>
                        <th className="pi-col-actions">操作</th>
                      </tr>
                    </thead>
                    <tbody>
                      {groups.map((g) => {
                        const checked = selectedGroupIds.includes(g.id);
                        return (
                          <tr key={g.id}>
                            <td>
                              {g.status !== "merged" && (
                                <input
                                  type="checkbox"
                                  checked={checked}
                                  onChange={(e) => {
                                    setSelectedGroupIds((prev) =>
                                      e.target.checked
                                        ? [...prev, g.id]
                                        : prev.filter((id) => id !== g.id),
                                    );
                                  }}
                                />
                              )}
                            </td>
                            <td>
                              <span className="pi-code">{g.attrCode}</span>
                              {g.scopeKey && <div className="pi-cell-sub">{g.scopeKey}</div>}
                            </td>
                            <td>
                              <div className="pi-cell-title">
                                <strong>{g.canonicalName}</strong>
                                <span className="pi-code">{g.groupCode}</span>
                              </div>
                              {g.status === "merged" && g.mergedIntoGroupCode && (
                                <div className="pi-cell-sub">重定向至 {g.mergedIntoGroupCode}</div>
                              )}
                            </td>
                            <td>
                              <span
                                className={`pi-chip ${
                                  g.status === "active"
                                    ? "pi-chip-ok"
                                    : g.status === "pending"
                                      ? "pi-chip-warn"
                                      : ""
                                }`}
                              >
                                {g.status === "active" ? "生效" : g.status === "pending" ? "待审" : "已合并"}
                              </span>
                            </td>
                            <td>
                              <div className="pi-alias-list">
                                {(g.aliases || []).map((a) => (
                                  <span key={a.id} className="pi-alias-chip">
                                    {a.rawAlias}
                                    {g.status !== "merged" && (
                                      <button
                                        type="button"
                                        className="pi-alias-del"
                                        title="删除别名"
                                        onClick={() => void handleDeleteAlias(a.id)}
                                      >
                                        <X size={11} />
                                      </button>
                                    )}
                                  </span>
                                ))}
                                {g.status !== "merged" && (
                                  <div className="pi-alias-add">
                                    <input
                                      className="desktop-field-input pi-alias-input"
                                      placeholder="新增别名"
                                      value={aliasDraftByGroup[g.id] ?? ""}
                                      onChange={(e) =>
                                        setAliasDraftByGroup((prev) => ({ ...prev, [g.id]: e.target.value }))
                                      }
                                      onKeyDown={(e) => {
                                        if (e.key === "Enter") void handleAddAlias(g);
                                      }}
                                    />
                                    <StudioButton className="studio-button" onClick={() => void handleAddAlias(g)}>
                                      <Plus size={12} />
                                    </StudioButton>
                                  </div>
                                )}
                              </div>
                            </td>
                            <td className="pi-col-actions">
                              {g.status === "pending" && (
                                <StudioButton
                                  className="studio-button primary-button"
                                  onClick={() => void handleApproveGroup(g)}
                                >
                                  <Check size={13} />
                                  <span>转正</span>
                                </StudioButton>
                              )}
                              {g.status !== "merged" && activeGroupsForMerge.length > 1 && (
                                <StudioButton
                                  className="studio-button"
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
                                >
                                  <GitMerge size={13} />
                                </StudioButton>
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
          )}

          {/* ============================================================
              TAB 3: OPEN-SCHEMA DISCOVERY INBOX
             ============================================================ */}
          {subTab === "discoveries" && (
            <div className="pi-card">
              <div className="pi-toolbar">
                <div className="pi-toolbar-left">
                  <StudioSelect
                    value={discoveryStatusFilter}
                    onChange={setDiscoveryStatusFilter}
                    style={{ width: 140 }}
                  >
                    <StudioSelect.Option value="open">待处理</StudioSelect.Option>
                    <StudioSelect.Option value="adopted">已采纳</StudioSelect.Option>
                    <StudioSelect.Option value="ignored">已忽略</StudioSelect.Option>
                    <StudioSelect.Option value="all">全部状态</StudioSelect.Option>
                  </StudioSelect>
                </div>
                <span className="pi-muted-line">共 {discoveries.length} 条新属性候选</span>
              </div>

              {discoveries.length === 0 ? (
                <div className="pi-empty-state">暂无未定义属性发现</div>
              ) : (
                <div className="pi-table-wrap">
                  <table className="pi-table">
                    <thead>
                      <tr>
                        <th>建议属性</th>
                        <th>频次</th>
                        <th>示例值</th>
                        <th>原文 / 视觉证据</th>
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
                              <span className="pi-code">{d.suggestedCode}</span>
                            </div>
                          </td>
                          <td>
                            <span className="pi-chip pi-chip-accent">{d.occurrenceCount} 次</span>
                          </td>
                          <td>
                            <div className="pi-alias-list">
                              {d.sampleValues.slice(0, 6).map((v, idx) => (
                                <span key={idx} className="pi-chip">{v}</span>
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
                              <>
                                <StudioButton
                                  className="studio-button primary-button"
                                  onClick={() => openAdoptModal(d)}
                                >
                                  <CheckCircle2 size={13} />
                                  <span>采纳并配置</span>
                                </StudioButton>
                                <StudioButton
                                  className="studio-button"
                                  onClick={() => void handleIgnoreDiscovery(d)}
                                >
                                  <span>忽略</span>
                                </StudioButton>
                              </>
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
                      {debugRunning ? <Loader2 size={13} className="desktop-studio-spin" /> : <Play size={13} />}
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

                {debugError && <div className="pi-error-banner">{debugError}</div>}

                {debugResult && (
                  <div className="pi-trace-stack">
                    {/* Step 1 + 2 Summary */}
                    <div className="pi-trace-summary">
                      <span className="pi-chip">方案 v{debugResult.profileVersion}</span>
                      <span className="pi-chip">{debugResult.cacheHit ? "命中内容缓存" : "实时推理"}</span>
                      <span className={`pi-chip ${debugResult.trace.step2Image?.triggered ? "pi-chip-accent" : ""}`}>
                        <ImageIcon size={12} />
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
                            <th>提取原值 / 标准化</th>
                            <th>来源 / 状态</th>
                            <th>归组路径 / 组编码</th>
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
                                  <div className="pi-code">{attr.code}</div>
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
                                  <span className={`pi-chip ${attr.source === "image" ? "pi-chip-accent" : ""}`}>
                                    {attr.source === "image" ? "看图" : "文本"}
                                  </span>{" "}
                                  <span
                                    className={`pi-chip ${
                                      attr.status === "ok"
                                        ? "pi-chip-ok"
                                        : attr.status === "unit_suspect" || attr.status === "ambiguous"
                                          ? "pi-chip-warn"
                                          : ""
                                    }`}
                                  >
                                    {attr.status}
                                  </span>
                                  {attr.warning && <div className="pi-cell-sub">{attr.warning}</div>}
                                </td>
                                <td>
                                  {gTrace ? (
                                    <>
                                      <span className="pi-chip">{PATH_LABELS[gTrace.path] || gTrace.path}</span>
                                      {grp?.groupCode && (
                                        <div className="pi-cell-sub">
                                          {grp.groupCode} · {grp.canonicalName}
                                          {gTrace.candidatesCount > 0 ? ` (候选 ${gTrace.candidatesCount})` : ""}
                                        </div>
                                      )}
                                    </>
                                  ) : (
                                    "—"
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
                          <Sparkles size={14} /> 发现的未定义属性 ({debugResult.discoveredAttributes.length})
                        </h4>
                        <div className="pi-discovered-list">
                          {debugResult.discoveredAttributes.map((d, idx) => (
                            <div key={idx} className="pi-discovered-row">
                              <div>
                                <strong>{d.suggestedLabel}</strong>{" "}
                                <span className="pi-code">{d.suggestedCode}</span>
                                <span className="pi-chip" style={{ marginLeft: 8 }}>{formatVal(d.rawValue)}</span>
                                {d.evidence && <span className="pi-cell-sub" style={{ marginLeft: 8 }}>{d.evidence}</span>}
                              </div>
                              <StudioButton
                                className="studio-button primary-button"
                                onClick={() => openAdoptFromDebug(d)}
                              >
                                <Plus size={12} />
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
                  <h3>数据集绑定与批跑记录</h3>
                </div>
                <div className="pi-binding-form">
                  <input
                    className="desktop-field-input"
                    list="pi-dataset-options"
                    placeholder="数据中心数据集名称"
                    value={bindingDataset}
                    onChange={(e) => setBindingDataset(e.target.value)}
                  />
                  <datalist id="pi-dataset-options">
                    {datasets.map((d) => (
                      <option key={`${d.ruleId || ""}:${d.datasetName}`} value={d.datasetName} />
                    ))}
                  </datalist>
                  <input
                    className="desktop-field-input"
                    placeholder="文本字段（逗号分隔，留空自动提取）"
                    value={bindingTextFields}
                    onChange={(e) => setBindingTextFields(e.target.value)}
                  />
                  <input
                    className="desktop-field-input"
                    placeholder="图片字段（逗号分隔，留空自动识别）"
                    value={bindingImageFields}
                    onChange={(e) => setBindingImageFields(e.target.value)}
                  />
                  <label className="pi-switch-label">
                    <span>入库自动触发</span>
                    <Switch size="small" checked={bindingAutoTrigger} onChange={setBindingAutoTrigger} />
                  </label>
                  <StudioButton
                    className="studio-button primary-button"
                    disabled={!selectedProfile}
                    onClick={() => void handleCreateBinding()}
                  >
                    <Plus size={13} />
                    <span>绑定当前方案</span>
                  </StudioButton>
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
                          return (
                            <tr key={b.id}>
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
                                  onChange={(v) => void handleToggleBindingAuto(b, v)}
                                />
                              </td>
                              <td className="pi-col-actions">
                                <StudioButton
                                  className="studio-button"
                                  onClick={() => void handleRunBindingBatch(b)}
                                >
                                  <Play size={12} />
                                  <span>批跑</span>
                                </StudioButton>
                                <StudioButton
                                  className="studio-button"
                                  onClick={() => void handleDeleteBinding(b.id)}
                                >
                                  <Trash2 size={12} />
                                </StudioButton>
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
                          <th>看图 / 词典命中 / 模型归组 / 新组 / 新发现</th>
                        </tr>
                      </thead>
                      <tbody>
                        {jobs.slice(0, 15).map((j) => (
                          <tr key={j.id}>
                            <td>
                              <strong>{j.datasetName}</strong>
                              <div className="pi-code">{j.id}</div>
                            </td>
                            <td>{j.triggerSource}</td>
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
                                {j.status}
                              </span>
                            </td>
                            <td>{j.processed}/{j.total}</td>
                            <td className="pi-cell-sub">
                              看图 {j.imageTriggeredCount} · 词典 {j.dictHitCount} · LLM归组 {j.llmGroupCalls} · 新组{" "}
                              {j.newGroupsCreated} · 发现 {j.discoveriesFound}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>

              {/* 3. Model & Embedding Settings */}
              {settings && (
                <div className="pi-card">
                  <div className="pi-card-header">
                    <h3>
                      <Settings2 size={15} style={{ display: "inline", marginRight: 6 }} />
                      模型与向量服务配置
                    </h3>
                    <StudioButton
                      className="studio-button primary-button"
                      disabled={savingSettings}
                      onClick={() => void handleSaveSettings()}
                    >
                      {savingSettings ? <Loader2 size={13} className="desktop-studio-spin" /> : <Check size={13} />}
                      <span>保存配置</span>
                    </StudioButton>
                  </div>

                  {/* Default WeMM-Ecom Model */}
                  <div className="pi-settings-section">
                    <div className="pi-settings-section-head">
                      <strong>默认多模态模型（WeMM-Ecom Instruct）</strong>
                      <StudioButton
                        className="studio-button"
                        disabled={testingTarget !== null}
                        onClick={() => void handleTestModel("default")}
                      >
                        {testingTarget === "default" ? <Loader2 size={12} className="desktop-studio-spin" /> : <Eye size={12} />}
                        <span>连通性测试</span>
                      </StudioButton>
                    </div>
                    <div className="pi-grid-3">
                      <div className="pi-field">
                        <label>Base URL</label>
                        <input
                          className="desktop-field-input"
                          placeholder="http://127.0.0.1:8000/v1"
                          value={settings.defaultModel.baseUrl}
                          onChange={(e) =>
                            setSettings({
                              ...settings,
                              defaultModel: { ...settings.defaultModel, baseUrl: e.target.value },
                            })
                          }
                        />
                      </div>
                      <div className="pi-field">
                        <label>Model</label>
                        <input
                          className="desktop-field-input"
                          placeholder="tencent/WeMM-Ecom-2B"
                          value={settings.defaultModel.model}
                          onChange={(e) =>
                            setSettings({
                              ...settings,
                              defaultModel: { ...settings.defaultModel, model: e.target.value },
                            })
                          }
                        />
                      </div>
                      <div className="pi-field">
                        <label>
                          API Key {settings.defaultModel.hasApiKey ? `（已保存 ${settings.defaultModel.apiKeyMasked}）` : ""}
                        </label>
                        <input
                          type="password"
                          className="desktop-field-input"
                          placeholder={settings.defaultModel.hasApiKey ? "留空保持不变" : "EMPTY 或密钥"}
                          value={defaultApiKeyInput}
                          onChange={(e) => setDefaultApiKeyInput(e.target.value)}
                        />
                      </div>
                    </div>
                  </div>

                  {/* Optional Advanced Thinking Model */}
                  <div className="pi-settings-section">
                    <div className="pi-settings-section-head">
                      <label className="pi-switch-label">
                        <Switch
                          size="small"
                          checked={Boolean(settings.advancedModel.enabled)}
                          onChange={(v) =>
                            setSettings({
                              ...settings,
                              advancedModel: { ...settings.advancedModel, enabled: v },
                            })
                          }
                        />
                        <strong>可选高级模型（Thinking / OCR / 疑难归组）</strong>
                      </label>
                      {settings.advancedModel.enabled && (
                        <StudioButton
                          className="studio-button"
                          disabled={testingTarget !== null}
                          onClick={() => void handleTestModel("advanced")}
                        >
                          {testingTarget === "advanced" ? <Loader2 size={12} className="desktop-studio-spin" /> : <Eye size={12} />}
                          <span>连通性测试</span>
                        </StudioButton>
                      )}
                    </div>
                    {settings.advancedModel.enabled && (
                      <div className="pi-grid-3">
                        <div className="pi-field">
                          <label>Base URL</label>
                          <input
                            className="desktop-field-input"
                            placeholder="http://127.0.0.1:8001/v1"
                            value={settings.advancedModel.baseUrl}
                            onChange={(e) =>
                              setSettings({
                                ...settings,
                                advancedModel: { ...settings.advancedModel, baseUrl: e.target.value },
                              })
                            }
                          />
                        </div>
                        <div className="pi-field">
                          <label>Model</label>
                          <input
                            className="desktop-field-input"
                            placeholder="tencent/WeMM-Ecom-9B"
                            value={settings.advancedModel.model}
                            onChange={(e) =>
                              setSettings({
                                ...settings,
                                advancedModel: { ...settings.advancedModel, model: e.target.value },
                              })
                            }
                          />
                        </div>
                        <div className="pi-field">
                          <label>API Key</label>
                          <input
                            type="password"
                            className="desktop-field-input"
                            placeholder={settings.advancedModel.hasApiKey ? "留空保持不变" : "EMPTY 或密钥"}
                            value={advApiKeyInput}
                            onChange={(e) => setAdvApiKeyInput(e.target.value)}
                          />
                        </div>
                      </div>
                    )}
                  </div>

                  {/* Optional Embedding Model */}
                  <div className="pi-settings-section">
                    <div className="pi-settings-section-head">
                      <label className="pi-switch-label">
                        <Switch
                          size="small"
                          checked={Boolean(settings.embeddingModel.enabled)}
                          onChange={(v) =>
                            setSettings({
                              ...settings,
                              embeddingModel: { ...settings.embeddingModel, enabled: v },
                            })
                          }
                        />
                        <strong>可选向量召回模型（WeMM-Embedding，支持 64~2048 维）</strong>
                      </label>
                      {settings.embeddingModel.enabled && (
                        <StudioButton
                          className="studio-button"
                          disabled={testingTarget !== null}
                          onClick={() => void handleTestModel("embedding")}
                        >
                          {testingTarget === "embedding" ? <Loader2 size={12} className="desktop-studio-spin" /> : <Eye size={12} />}
                          <span>连通性测试</span>
                        </StudioButton>
                      )}
                    </div>
                    {settings.embeddingModel.enabled && (
                      <div className="pi-grid-4">
                        <div className="pi-field">
                          <label>Base URL</label>
                          <input
                            className="desktop-field-input"
                            placeholder="http://127.0.0.1:8002/v1"
                            value={settings.embeddingModel.baseUrl}
                            onChange={(e) =>
                              setSettings({
                                ...settings,
                                embeddingModel: { ...settings.embeddingModel, baseUrl: e.target.value },
                              })
                            }
                          />
                        </div>
                        <div className="pi-field">
                          <label>Model</label>
                          <input
                            className="desktop-field-input"
                            placeholder="tencent/WeMM-Embedding"
                            value={settings.embeddingModel.model}
                            onChange={(e) =>
                              setSettings({
                                ...settings,
                                embeddingModel: { ...settings.embeddingModel, model: e.target.value },
                              })
                            }
                          />
                        </div>
                        <div className="pi-field">
                          <label>Matryoshka 维度 (64~2048)</label>
                          <input
                            type="number"
                            min={64}
                            max={2048}
                            className="desktop-field-input"
                            value={settings.embeddingModel.dimensions ?? 512}
                            onChange={(e) =>
                              setSettings({
                                ...settings,
                                embeddingModel: {
                                  ...settings.embeddingModel,
                                  dimensions: Number(e.target.value) || 512,
                                },
                              })
                            }
                          />
                        </div>
                        <div className="pi-field">
                          <label>API Key</label>
                          <input
                            type="password"
                            className="desktop-field-input"
                            placeholder={settings.embeddingModel.hasApiKey ? "留空保持不变" : "EMPTY 或密钥"}
                            value={embApiKeyInput}
                            onChange={(e) => setEmbApiKeyInput(e.target.value)}
                          />
                        </div>
                      </div>
                    )}
                  </div>

                  {/* Collapsible Advanced Image Budget & Prefix Cache */}
                  <div className="pi-settings-section">
                    <button
                      type="button"
                      className="pi-collapse-btn"
                      onClick={() => setShowAdvancedModelConfig((v) => !v)}
                    >
                      {showAdvancedModelConfig ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                      <span>高级：图像像素预算与前缀缓存</span>
                    </button>
                    {showAdvancedModelConfig && (
                      <div className="pi-grid-4" style={{ marginTop: 10 }}>
                        <div className="pi-field">
                          <label>最大多图数</label>
                          <input
                            type="number"
                            min={1}
                            max={16}
                            className="desktop-field-input"
                            value={settings.imageBudget.maxImages}
                            onChange={(e) =>
                              setSettings({
                                ...settings,
                                imageBudget: { ...settings.imageBudget, maxImages: Number(e.target.value) || 4 },
                              })
                            }
                          />
                        </div>
                        <div className="pi-field">
                          <label>标准视觉像素上限</label>
                          <input
                            type="number"
                            className="desktop-field-input"
                            value={settings.imageBudget.standardMaxPixels}
                            onChange={(e) =>
                              setSettings({
                                ...settings,
                                imageBudget: {
                                  ...settings.imageBudget,
                                  standardMaxPixels: Number(e.target.value) || 200704,
                                },
                              })
                            }
                          />
                        </div>
                        <div className="pi-field">
                          <label>OCR 像素上限</label>
                          <input
                            type="number"
                            className="desktop-field-input"
                            value={settings.imageBudget.ocrMaxPixels}
                            onChange={(e) =>
                              setSettings({
                                ...settings,
                                imageBudget: {
                                  ...settings.imageBudget,
                                  ocrMaxPixels: Number(e.target.value) || 1003520,
                                },
                              })
                            }
                          />
                        </div>
                        <div className="pi-field">
                          <label>Max Completion Tokens</label>
                          <input
                            type="number"
                            min={256}
                            max={32768}
                            className="desktop-field-input"
                            value={settings.defaultModel.maxCompletionTokens ?? 4096}
                            onChange={(e) =>
                              setSettings({
                                ...settings,
                                defaultModel: {
                                  ...settings.defaultModel,
                                  maxCompletionTokens: Number(e.target.value) || 4096,
                                },
                              })
                            }
                          />
                        </div>
                      </div>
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
                      onChange={(v: string) => setAttrModal({ ...attrModal, scopeAttrCode: v })}
                      style={{ width: "100%" }}
                    >
                      <StudioSelect.Option value="">全局（不依赖其他属性）</StudioSelect.Option>
                      {effectiveAttributes
                        .filter((a) => a.code !== attrModal.code)
                        .map((a) => (
                          <StudioSelect.Option key={a.code} value={a.code}>
                            {a.label} ({a.code})
                          </StudioSelect.Option>
                        ))}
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
                onChange={(v: string) => setNewGroupModal({ ...newGroupModal, attrCode: v })}
                style={{ width: "100%" }}
              >
                {effectiveAttributes.map((a) => (
                  <StudioSelect.Option key={a.code} value={a.code}>
                    {a.label} ({a.code})
                  </StudioSelect.Option>
                ))}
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
                onChange={(v: string) => setMergeModal({ ...mergeModal, targetGroupId: v })}
                style={{ width: "100%" }}
              >
                {activeGroupsForMerge.map((g) => (
                  <StudioSelect.Option key={g.id} value={g.id}>
                    {g.canonicalName} ({g.groupCode}) {g.scopeKey ? `[${g.scopeKey}]` : ""}
                  </StudioSelect.Option>
                ))}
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
