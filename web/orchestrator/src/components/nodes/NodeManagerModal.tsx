import { useEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import { Input, InputNumber, Modal, Switch } from "@arco-design/web-react";
import {
  AlertCircle,
  Blocks,
  BrainCircuit,
  Check,
  CheckCircle2,
  Code2,
  DatabaseZap,
  Download,
  Eye,
  EyeOff,
  Globe,
  HardDrive,
  Loader2,
  Lock,
  Package,
  PackagePlus,
  PanelRight,
  Pencil,
  Plus,
  RefreshCw,
  Search,
  Send,
  Settings2,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
  Trash2,
  Wrench,
  X,
  XCircle,
} from "lucide-react";
import { Disclosure } from "@/components/ui/Disclosure";
import { StudioButton } from "@/components/ui/StudioButton";
import { StudioSelect as Select } from "@/components/ui/StudioSelect";
import { getNodeIcon } from "@/components/nodeVisuals";
import { CustomNodeWizardModal } from "@/components/nodes/CustomNodeWizardModal";
import {
  createCloakProfile,
  deleteCloakProfile,
  deleteConfigProfile,
  downloadInstalledPackageGfn,
  fetchCloakProfiles,
  fetchCustomBundleV2,
  fetchNodeManagerPackages,
  inspectNodePackage,
  installNodePackage,
  removeCustomBundle,
  removeNodePackage,
  resetCloakProfileSeed,
  saveConfigProfile,
  setNodeEnabled,
  setPackageEnabled,
  testConfigProfile,
  useNodeCatalog,
  type CloakProfileRecord,
} from "@/engine/nodePackages";
import { useI18n, t, translateRuntimeMessage } from "@/i18n";
import { localizeCategory, localizeNodeSpec } from "@/i18n/nodeSpecsI18n";
import {
  CATEGORY_MAP,
  NODE_SPEC_MAP,
  type ConfigFieldSpec,
  type ConfigProfileDetail,
  type ConfigSchemaSpec,
  type GFlowWorkflow,
  type NodeBundleV2,
  type NodePackageMeta,
  type NodeSpec,
  type PackageInspectResult,
} from "@/protocol/types";
import { useNodeManagerStore, type NodeManagerFilter } from "@/store/useNodeManagerStore";

const PACKAGE_ICONS: Record<string, typeof Blocks> = {
  Blocks,
  Send,
  DatabaseZap,
  BrainCircuit,
  HardDrive,
  ShieldCheck,
  Code2,
  Package,
};

const STATUS_LABEL_KEYS: Record<string, string> = {
  available: "可用",
  partial: "部分待配置",
  needs_config: "待配置",
  config_invalid: "配置异常",
  disabled: "已停用",
  missing_dependency: "缺少依赖",
  engine_missing: "缺少引擎",
};

function statusLabel(status: string) {
  const key = STATUS_LABEL_KEYS[status];
  return key ? t(key) : status;
}

const SOURCE_LABEL_KEYS: Record<NodePackageMeta["source"], string> = {
  builtin: "GeeFox 基础包",
  builtin_extension: "官方扩展包",
  local_custom: "本地自定义 (.gfn)",
  registry: "节点社区",
};

function sourceLabel(source: NodePackageMeta["source"]) {
  return t(SOURCE_LABEL_KEYS[source]);
}

function translatePkgText(text?: string | null): string {
  if (!text) return "";
  const direct = t(text);
  if (direct !== text) return direct;
  return translateRuntimeMessage(text);
}

function isFieldVisible(field: ConfigFieldSpec, values: Record<string, any>) {
  if (!field.showWhen) return true;
  return Object.entries(field.showWhen).every(([k, allowed]) =>
    allowed.map(String).includes(String(values[k] ?? "")),
  );
}

function defaultFormValues(schema: ConfigSchemaSpec) {
  const out: Record<string, any> = {};
  for (const field of schema.fields) {
    if (field.default !== undefined) out[field.key] = JSON.parse(JSON.stringify(field.default));
    else if (field.kind === "boolean") out[field.key] = false;
    else if (field.kind === "kv") out[field.key] = [];
    else out[field.key] = "";
  }
  return out;
}

function KvConfigEditor({
  value,
  onChange,
}: {
  value: Array<{ key: string; value: string }>;
  onChange: (next: Array<{ key: string; value: string }>) => void;
}) {
  useI18n();
  const rows = Array.isArray(value) ? value : [];
  return (
    <div className="nm-kv-list">
      {rows.map((row, idx) => (
        <div key={idx} className="nm-kv-row">
          <Input
            size="small"
            value={row.key ?? ""}
            placeholder={t("Header / 参数名")}
            onChange={(val) => onChange(rows.map((r, i) => (i === idx ? { ...r, key: val } : r)))}
          />
          <Input
            size="small"
            value={row.value ?? ""}
            placeholder={t("参数值")}
            onChange={(val) => onChange(rows.map((r, i) => (i === idx ? { ...r, value: val } : r)))}
          />
          <StudioButton
            type="button"
            className="studio-icon-button"
            aria-label={t("删除行")}
            onClick={() => onChange(rows.filter((_, i) => i !== idx))}
          >
            <Trash2 size={13} />
          </StudioButton>
        </div>
      ))}
      <StudioButton
        type="button"
        className="studio-button nm-kv-add"
        onClick={() => onChange([...rows, { key: "", value: "" }])}
      >
        <Plus size={12} /><span>{t("添加键值对")}</span>
      </StudioButton>
    </div>
  );
}

function formatVaultBytes(bytes?: number): string {
  if (!bytes || bytes <= 0) return "0 KB";
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function CloakProfileVaultPanel({
  actuatorOnline,
  onNotice,
  onError,
}: {
  actuatorOnline: boolean;
  onNotice: (msg: string) => void;
  onError: (msg: string) => void;
}) {
  const { t, formatDateTime, translateRuntimeMessage } = useI18n();
  const [profiles, setProfiles] = useState<CloakProfileRecord[]>([]);
  const [vaultDir, setVaultDir] = useState("");
  const [loading, setLoading] = useState(false);
  const [busySlug, setBusySlug] = useState<string | null>(null);
  const [newName, setNewName] = useState("");
  const [newSeed, setNewSeed] = useState("");
  const [newPlatform, setNewPlatform] = useState("inherit");
  const [newNote, setNewNote] = useState("");
  const [creating, setCreating] = useState(false);

  const loadProfiles = async () => {
    if (!actuatorOnline) return;
    setLoading(true);
    try {
      const res = await fetchCloakProfiles();
      setProfiles(res.profiles ?? []);
      setVaultDir(res.vaultDir ?? "");
    } catch (err) {
      onError(err instanceof Error ? translateRuntimeMessage(err.message) : t("无法加载 Cloak 指纹档案库。"));
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void loadProfiles();
  }, [actuatorOnline]);

  const handleCreate = async () => {
    const cleanName = newName.trim();
    if (!cleanName) {
      onError(t("请填写指纹档案名称。"));
      return;
    }
    let parsedSeed: number | undefined;
    if (newSeed.trim()) {
      const n = Number(newSeed.trim());
      if (!Number.isInteger(n) || n < 10000 || n > 99999) {
        onError(t("指纹种子必须是 10000 到 99999 之间的整数。"));
        return;
      }
      parsedSeed = n;
    }
    setCreating(true);
    onError("");
    try {
      const res = await createCloakProfile({
        name: cleanName,
        seed: parsedSeed,
        platform: newPlatform,
        note: newNote.trim(),
      });
      setProfiles(res.profiles ?? []);
      setVaultDir(res.vaultDir ?? vaultDir);
      setNewName("");
      setNewSeed("");
      setNewNote("");
      onNotice(t("已创建指纹档案「{name}」(#{seed})", { name: res.profile.name, seed: res.profile.seed }));
    } catch (err) {
      onError(err instanceof Error ? translateRuntimeMessage(err.message) : t("创建指纹档案失败"));
    } finally {
      setCreating(false);
    }
  };

  const handleResetSeed = async (prof: CloakProfileRecord) => {
    setBusySlug(prof.slug);
    onError("");
    try {
      const res = await resetCloakProfileSeed(prof.slug);
      setProfiles(res.profiles ?? []);
      onNotice(t("已重置「{name}」的新指纹种子：#{seed}", { name: prof.name, seed: res.profile.seed }));
    } catch (err) {
      onError(err instanceof Error ? translateRuntimeMessage(err.message) : t("重置种子失败"));
    } finally {
      setBusySlug(null);
    }
  };

  const handleDelete = async (prof: CloakProfileRecord) => {
    setBusySlug(prof.slug);
    onError("");
    try {
      const res = await deleteCloakProfile(prof.slug);
      setProfiles(res.profiles ?? []);
      onNotice(t("已删除指纹档案「{name}」", { name: prof.name }));
    } catch (err) {
      onError(err instanceof Error ? translateRuntimeMessage(err.message) : t("删除指纹档案失败"));
    } finally {
      setBusySlug(null);
    }
  };

  return (
    <div className="nm-vault-pane">
      <div className="nm-config-desc">
        <h4>{t("命名指纹档案库 (Profile Vault)")}</h4>
        <p>{t("在「独立指纹档案作用域」或「切换指纹身份」中填写相同档案名，即可跨任务持久复用同一设备指纹种子与登录态目录。")}</p>
      </div>

      {vaultDir && (
        <div className="nm-vault-meta">
          <span>{t("本地存储目录")}</span>
          <code>{vaultDir}</code>
        </div>
      )}

      <div className="nm-vault-create">
        <div className="nm-vault-create-grid">
          <Input
            size="small"
            value={newName}
            placeholder={t("输入档案名，例如：us_shop_01 或 美区店铺A")}
            onChange={setNewName}
          />
          <Input
            size="small"
            value={newSeed}
            placeholder={t("种子(可选)")}
            onChange={setNewSeed}
          />
        </div>
        <div className="nm-vault-create-grid">
          <Input
            size="small"
            value={newNote}
            placeholder={t("备注（可选，例如代理区域或用途）")}
            onChange={setNewNote}
          />
          <Select size="small" value={newPlatform} onChange={setNewPlatform} getPopupContainer={() => document.body}>
            <Select.Option value="inherit">{t("系统自动")}</Select.Option>
            <Select.Option value="windows">Windows</Select.Option>
            <Select.Option value="macos">macOS</Select.Option>
            <Select.Option value="linux">Linux</Select.Option>
          </Select>
        </div>
        <div className="flex justify-end">
          <StudioButton
            type="button"
            className="studio-button primary-button nm-btn"
            disabled={!actuatorOnline || creating}
            onClick={() => void handleCreate()}
          >
            {creating ? <Loader2 size={12} className="animate-spin" /> : <Plus size={12} />}
            <span>{t("创建档案")}</span>
          </StudioButton>
        </div>
      </div>

      {loading && profiles.length === 0 ? (
        <p className="text-[12px] text-[var(--muted)]">{t("正在读取档案列表…")}</p>
      ) : profiles.length === 0 ? (
        <div className="nm-empty">
          <ShieldCheck size={22} />
          <strong>{t("暂无命名指纹档案")}</strong>
          <p>{t("上方新建档案，或在流程节点中直接输入新档案名，首次运行将自动创建。")}</p>
        </div>
      ) : (
        <div className="nm-vault-list">
          {profiles.map((prof) => (
            <div key={prof.slug} className="nm-vault-row">
              <div className="nm-vault-row-head">
                <div className="min-w-0 flex items-center gap-1.5 flex-wrap">
                  <strong className="truncate">{prof.name}</strong>
                  <code>#{prof.seed}</code>
                  {prof.locked && (
                    <span className="nm-card-perm-badge inline-flex items-center gap-1">
                      <Lock size={10} /> {t("运行中")}
                    </span>
                  )}
                </div>
                <span className="text-[11px] text-[var(--muted)]">{prof.platform === "inherit" ? t("自动平台") : prof.platform}</span>
              </div>
              <div className="nm-vault-row-meta">
                <span>{t("标识")}: {prof.slug}</span>
                <span>{t("占用")}: {formatVaultBytes(prof.sizeBytes)}</span>
                <span>{prof.lastUsedAt ? t("最近使用: {time}", { time: formatDateTime(prof.lastUsedAt) }) : t("尚未使用")}</span>
              </div>
              {prof.note && <p className="text-[11.5px] text-[var(--muted)] m-0">{prof.note}</p>}
              <div className="nm-vault-row-actions">
                <StudioButton
                  type="button"
                  className="studio-button nm-btn"
                  disabled={!actuatorOnline || Boolean(prof.locked) || busySlug === prof.slug}
                  onClick={() => void handleResetSeed(prof)}
                >
                  <RefreshCw size={12} />
                  <span>{t("重置种子")}</span>
                </StudioButton>
                <StudioButton
                  type="button"
                  className="studio-button nm-btn"
                  disabled={!actuatorOnline || Boolean(prof.locked) || busySlug === prof.slug}
                  onClick={() => void handleDelete(prof)}
                >
                  <Trash2 size={12} />
                  <span>{t("删除")}</span>
                </StudioButton>
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

export function NodeManagerModal({
  workflowContext,
  actuatorOnline = true,
}: {
  workflowContext?: GFlowWorkflow | null;
  actuatorOnline?: boolean;
}) {
  const { locale } = useI18n();
  const open = useNodeManagerStore((s) => s.open);
  const viewMode = useNodeManagerStore((s) => s.viewMode);
  const filter = useNodeManagerStore((s) => s.filter);
  const selectedPackageId = useNodeManagerStore((s) => s.selectedPackageId);
  const selectedNodeType = useNodeManagerStore((s) => s.selectedNodeType);
  const drawerOpen = useNodeManagerStore((s) => s.drawerOpen);
  const drawerTab = useNodeManagerStore((s) => s.drawerTab);
  const guideMessage = useNodeManagerStore((s) => s.guideMessage);
  const storedWorkflow = useNodeManagerStore((s) => s.workflowContext);

  const closeNodeManager = useNodeManagerStore((s) => s.closeNodeManager);
  const setViewMode = useNodeManagerStore((s) => s.setViewMode);
  const setFilter = useNodeManagerStore((s) => s.setFilter);
  const selectPackage = useNodeManagerStore((s) => s.selectPackage);
  const setDrawerOpen = useNodeManagerStore((s) => s.setDrawerOpen);
  const setDrawerTab = useNodeManagerStore((s) => s.setDrawerTab);
  const setGuideMessage = useNodeManagerStore((s) => s.setGuideMessage);

  const catalog = useNodeCatalog();
  const activeWorkflow = workflowContext !== undefined ? workflowContext : storedWorkflow;

  const [search, setSearch] = useState("");
  const [busy, setBusy] = useState(false);
  const [errorMsg, setErrorMsg] = useState("");
  const [noticeMsg, setNoticeMsg] = useState("");
  const packageFileRef = useRef<HTMLInputElement>(null);
  const [pendingInstall, setPendingInstall] = useState<{ file: File; inspect: PackageInspectResult } | null>(null);
  const [pendingRemove, setPendingRemove] = useState<NodePackageMeta | null>(null);
  const [wizardOpen, setWizardOpen] = useState(false);
  const [editingBundle, setEditingBundle] = useState<NodeBundleV2 | null>(null);

  // Config drawer local editing state
  const [configTargetNode, setConfigTargetNode] = useState<string | null>(null);
  const [activeProfileId, setActiveProfileId] = useState<string>("new");
  const [profileName, setProfileName] = useState(() => t("默认配置"));
  const [profileDefault, setProfileDefault] = useState(true);
  const [formValues, setFormValues] = useState<Record<string, any>>({});
  const [clearSecrets, setClearSecrets] = useState<string[]>([]);
  const [revealedSecrets, setRevealedSecrets] = useState<Record<string, boolean>>({});
  const [testOutcome, setTestOutcome] = useState<{
    ok: boolean;
    status: "ok" | "error";
    detail: string;
    error?: string | null;
    latencyMs?: number;
  } | null>(null);

  useEffect(() => {
    if (!open || !actuatorOnline) return;
    const ctrl = new AbortController();
    void fetchNodeManagerPackages(ctrl.signal).catch((err) => {
      if (!ctrl.signal.aborted) setErrorMsg(err instanceof Error ? translateRuntimeMessage(err.message) : t("无法获取节点包列表。"));
    });
    return () => ctrl.abort();
  }, [open, actuatorOnline]);

  const packages: NodePackageMeta[] = useMemo(() => catalog?.packages ?? [], [catalog]);
  const rawNodes: NodeSpec[] = useMemo(() => catalog?.nodes ?? [], [catalog]);
  const allNodes: NodeSpec[] = useMemo(
    () => rawNodes.map((n) => localizeNodeSpec(n, locale)),
    [rawNodes, locale],
  );

  // Resolve selected package smoothly even if opened via nodeType only
  const activePackage = useMemo(() => {
    if (selectedPackageId) {
      const byId = packages.find((p) => p.id === selectedPackageId);
      if (byId) return byId;
    }
    if (selectedNodeType) {
      return packages.find((p) => p.nodeTypes.includes(selectedNodeType)) ?? null;
    }
    return packages[0] ?? null;
  }, [packages, selectedPackageId, selectedNodeType]);

  // Determine configurable entries for the active package
  const configurableTargets = useMemo(() => {
    if (!activePackage) return [] as Array<{ targetId: string; label: string; schema: ConfigSchemaSpec; profiles: ConfigProfileDetail[]; nodeType?: string }>;
    if (activePackage.configTargetId && activePackage.configSchema) {
      return [{
        targetId: activePackage.configTargetId,
        label: translatePkgText(activePackage.name),
        schema: activePackage.configSchema,
        profiles: activePackage.profiles ?? [],
        nodeType: activePackage.nodeTypes[0],
      }];
    }
    const entries: Array<{ targetId: string; label: string; schema: ConfigSchemaSpec; profiles: ConfigProfileDetail[]; nodeType?: string }> = [];
    const seenTarget = new Set<string>();
    for (const nt of activePackage.nodeTypes) {
      const nc = activePackage.nodeConfigs?.[nt];
      if (!nc?.configTargetId || !nc.configSchema || seenTarget.has(nc.configTargetId)) continue;
      seenTarget.add(nc.configTargetId);
      entries.push({
        targetId: nc.configTargetId,
        label: allNodes.find((n) => n.type === nt)?.label ?? translatePkgText(nc.label),
        schema: nc.configSchema,
        profiles: nc.profiles ?? [],
        nodeType: nt,
      });
    }
    return entries;
  }, [activePackage, allNodes, locale]);

  const activeSingleNode = useMemo(
    () => (viewMode === "nodes" && selectedNodeType ? allNodes.find((n) => n.type === selectedNodeType) ?? null : null),
    [viewMode, selectedNodeType, allNodes],
  );

  const singleNodeEntry = useMemo(
    () => (activeSingleNode && activePackage ? activePackage.nodeConfigs?.[activeSingleNode.type] ?? null : null),
    [activeSingleNode, activePackage],
  );

  const singleNodeTarget = useMemo(() => {
    if (!activeSingleNode) return null;
    const desiredTargetId = singleNodeEntry?.configTargetId || activeSingleNode.configTargetId || (activePackage?.configScope === "package" ? activePackage.configTargetId : null);
    if (!desiredTargetId) return null;
    return configurableTargets.find((target) => target.targetId === desiredTargetId || target.nodeType === activeSingleNode.type) ?? null;
  }, [activeSingleNode, singleNodeEntry, activePackage, configurableTargets]);

  const effectiveConfigTargets = useMemo(
    () => (activeSingleNode ? (singleNodeTarget ? [singleNodeTarget] : []) : configurableTargets),
    [activeSingleNode, singleNodeTarget, configurableTargets],
  );

  const prevSelectionKeyRef = useRef<string>("");
  const syncedProfileKeyRef = useRef<string | null>(null);
  const activeProfileIdRef = useRef(activeProfileId);
  activeProfileIdRef.current = activeProfileId;

  // Sync config target selection when selectedNodeType / activePackage changes
  useEffect(() => {
    const selectionKey = `${activePackage?.id ?? ""}::${selectedNodeType ?? ""}`;
    if (!effectiveConfigTargets.length) {
      prevSelectionKeyRef.current = selectionKey;
      setConfigTargetNode(null);
      return;
    }
    const selectionChanged = prevSelectionKeyRef.current !== selectionKey;
    prevSelectionKeyRef.current = selectionKey;
    setConfigTargetNode((current) => {
      if (!selectionChanged && current && effectiveConfigTargets.some((target) => target.targetId === current)) {
        return current;
      }
      const matchedByNode = selectedNodeType
        ? effectiveConfigTargets.find((target) => target.nodeType === selectedNodeType || target.targetId === selectedNodeType)
        : undefined;
      const firstRequired = effectiveConfigTargets.find((target) =>
        activePackage?.nodeConfigs?.[target.nodeType || ""]?.requiresConfig,
      );
      const chosen = matchedByNode ?? firstRequired ?? effectiveConfigTargets[0];
      return chosen.targetId;
    });
  }, [activePackage?.id, selectedNodeType, effectiveConfigTargets]);

  const activeConfigTarget = useMemo(
    () => effectiveConfigTargets.find((target) => target.targetId === configTargetNode) ?? effectiveConfigTargets[0] ?? null,
    [effectiveConfigTargets, configTargetNode],
  );

  const hydrateProfileIntoForm = (
    target: { targetId: string; schema: ConfigSchemaSpec },
    prof: ConfigProfileDetail,
    opts?: { preserveTestOutcome?: boolean },
  ) => {
    syncedProfileKeyRef.current = `${target.targetId}::${prof.id}`;
    activeProfileIdRef.current = prof.id;
    setActiveProfileId(prof.id);
    setProfileName(prof.name);
    setProfileDefault(prof.isDefault);
    setFormValues({ ...defaultFormValues(target.schema), ...prof.values });
    setClearSecrets([]);
    if (!opts?.preserveTestOutcome) {
      setTestOutcome(prof.lastTestStatus ? {
        ok: prof.lastTestStatus === "ok",
        status: prof.lastTestStatus,
        detail: prof.lastTestStatus === "ok" ? "上次测试连通正常" : "",
        error: prof.lastTestError,
      } : null);
    }
  };

  const hydrateBlankProfileIntoForm = (target: { targetId: string; schema: ConfigSchemaSpec }) => {
    syncedProfileKeyRef.current = `${target.targetId}::new`;
    activeProfileIdRef.current = "new";
    setActiveProfileId("new");
    setProfileName(t("默认配置"));
    setProfileDefault(true);
    setFormValues(defaultFormValues(target.schema));
    setClearSecrets([]);
    setTestOutcome(null);
  };

  // Sync profile form when opening modal, switching target, or losing active profile — never wipe unsaved edits on catalog refresh
  useEffect(() => {
    if (!open || !activeConfigTarget) {
      syncedProfileKeyRef.current = null;
      return;
    }
    const profiles = activeConfigTarget.profiles;
    const prevTargetId = syncedProfileKeyRef.current?.split("::")[0] ?? null;
    const targetSwitched = prevTargetId !== activeConfigTarget.targetId;
    const currentId = activeProfileIdRef.current;

    if (!targetSwitched) {
      if (currentId === "__creating__") {
        return;
      }
      if (currentId === "new" && profiles.length === 0) {
        return;
      }
      if (currentId !== "new" && profiles.some((p) => p.id === currentId)) {
        return;
      }
    }

    const fallback = profiles.find((p) => p.id === currentId)
      ?? profiles.find((p) => p.isDefault)
      ?? profiles[0];
    if (fallback) {
      hydrateProfileIntoForm(activeConfigTarget, fallback);
    } else {
      hydrateBlankProfileIntoForm(activeConfigTarget);
    }
  }, [open, activeConfigTarget?.targetId, activeConfigTarget?.profiles]);

  const loadProfileIntoForm = (prof: ConfigProfileDetail) => {
    if (!activeConfigTarget) return;
    hydrateProfileIntoForm(activeConfigTarget, prof);
  };

  const startNewProfile = () => {
    if (!activeConfigTarget) return;
    const idx = activeConfigTarget.profiles.length + 1;
    syncedProfileKeyRef.current = `${activeConfigTarget.targetId}::__creating__`;
    activeProfileIdRef.current = "__creating__";
    setActiveProfileId("__creating__");
    setProfileName(t("配置方案 {index}", { index: idx }));
    setProfileDefault(activeConfigTarget.profiles.length === 0);
    setFormValues(defaultFormValues(activeConfigTarget.schema));
    setClearSecrets([]);
    setTestOutcome(null);
  };

  const workflowUsedTypes = useMemo(
    () => new Set((activeWorkflow?.nodes ?? []).map((n) => n.type)),
    [activeWorkflow],
  );
  const workflowIssueTypes = useMemo(() => {
    const out = new Set<string>();
    for (const node of activeWorkflow?.nodes ?? []) {
      if (node.disabled) continue;
      const spec = NODE_SPEC_MAP[node.type];
      if (!spec || spec.available === false || spec.availability?.usable === false) {
        out.add(node.type);
      }
    }
    return out;
  }, [activeWorkflow]);

  const counts = useMemo(() => ({
    all: packages.length,
    needsConfigPkg: packages.filter((p) => p.status === "needs_config" || p.status === "partial").length,
    invalidPkg: packages.filter((p) => p.status === "config_invalid" || p.status === "missing_dependency" || p.status === "engine_missing").length,
    workflowIssues: workflowIssueTypes.size,
  }), [packages, workflowIssueTypes]);

  const filteredPackages = useMemo(() => {
    const terms = search.toLowerCase().split(/\s+/).filter(Boolean);
    return packages.filter((pkg) => {
      if (filter === "builtin" && pkg.source !== "builtin") return false;
      if (filter === "extension" && pkg.source !== "builtin_extension") return false;
      if (filter === "custom" && pkg.source !== "local_custom") return false;
      if (filter === "enabled" && !pkg.enabled) return false;
      if (filter === "needs_config" && pkg.status !== "needs_config" && pkg.status !== "partial") return false;
      if (filter === "disabled" && pkg.status !== "disabled") return false;
      if (filter === "config_invalid" && pkg.status !== "config_invalid" && pkg.status !== "missing_dependency" && pkg.status !== "engine_missing") return false;
      if (filter === "workflow_used" && !pkg.nodeTypes.some((nt) => workflowUsedTypes.has(nt))) return false;
      if (filter === "workflow_issues" && !pkg.nodeTypes.some((nt) => workflowIssueTypes.has(nt))) return false;
      if (!terms.length) return true;
      const nodeKeywords = pkg.nodeTypes.flatMap((nt) => {
        const rawSpec = rawNodes.find((n) => n.type === nt);
        const locSpec = allNodes.find((n) => n.type === nt);
        return [
          ...(rawSpec ? [rawSpec.label, rawSpec.type, rawSpec.description, ...(rawSpec.keywords ?? [])] : []),
          ...(locSpec ? [locSpec.label, locSpec.description, ...(locSpec.keywords ?? [])] : []),
          ...(!rawSpec && !locSpec ? [nt] : []),
        ];
      });
      const text = [
        pkg.name,
        translatePkgText(pkg.name),
        pkg.description,
        translatePkgText(pkg.description),
        pkg.id,
        ...nodeKeywords,
      ].join(" ").toLowerCase();
      return terms.every((term) => text.includes(term));
    });
  }, [packages, rawNodes, allNodes, filter, search, workflowUsedTypes, workflowIssueTypes, locale]);

  const filteredSingleNodes = useMemo(() => {
    const terms = search.toLowerCase().split(/\s+/).filter(Boolean);
    return allNodes.filter((node) => {
      const pkg = packages.find((p) => p.id === (node.managerPackageId || node.packageId));
      const st = node.availability?.status ?? "available";
      if (filter === "builtin" && pkg?.source !== "builtin") return false;
      if (filter === "extension" && pkg?.source !== "builtin_extension") return false;
      if (filter === "custom" && pkg?.source !== "local_custom" && !node.packageId) return false;
      if (filter === "enabled" && st !== "available") return false;
      if (filter === "needs_config" && st !== "needs_config") return false;
      if (filter === "disabled" && st !== "disabled") return false;
      if (filter === "config_invalid" && st !== "config_invalid" && st !== "missing_dependency" && st !== "engine_missing") return false;
      if (filter === "workflow_used" && !workflowUsedTypes.has(node.type)) return false;
      if (filter === "workflow_issues" && !workflowIssueTypes.has(node.type)) return false;
      if (!terms.length) return true;
      const rawSpec = rawNodes.find((n) => n.type === node.type);
      const text = [
        node.label,
        node.type,
        node.description,
        ...(node.keywords ?? []),
        ...(rawSpec ? [rawSpec.label, rawSpec.description, ...(rawSpec.keywords ?? [])] : []),
        pkg?.name ?? "",
        pkg ? translatePkgText(pkg.name) : "",
      ].join(" ").toLowerCase();
      return terms.every((term) => text.includes(term));
    });
  }, [allNodes, rawNodes, packages, filter, search, workflowUsedTypes, workflowIssueTypes, locale]);

  if (!open) return null;

  const handleTogglePackage = async (pkg: NodePackageMeta, nextEnabled: boolean) => {
    setErrorMsg("");
    setNoticeMsg("");
    if (pkg.lockEnabled) return;
    setBusy(true);
    try {
      await setPackageEnabled(pkg.id, nextEnabled);
      const pkgName = translatePkgText(pkg.name);
      setNoticeMsg(nextEnabled ? t("{name} 已启用", { name: pkgName }) : t("{name} 已停用", { name: pkgName }));
    } catch (err) {
      const msg = err instanceof Error ? translateRuntimeMessage(err.message) : t("操作失败");
      selectPackage(pkg.id, { drawerOpen: true, drawerTab: "config", guideMessage: msg });
      setErrorMsg(msg);
    } finally {
      setBusy(false);
    }
  };

  const handleToggleNode = async (nodeType: string, pkgId: string, nextEnabled: boolean) => {
    setErrorMsg("");
    setNoticeMsg("");
    setBusy(true);
    try {
      await setNodeEnabled(nodeType, nextEnabled);
      const spec = allNodes.find((n) => n.type === nodeType);
      const nodeName = spec?.label ?? nodeType;
      setNoticeMsg(nextEnabled ? t("{name} 已启用", { name: nodeName }) : t("{name} 已停用", { name: nodeName }));
    } catch (err) {
      const msg = err instanceof Error ? translateRuntimeMessage(err.message) : t("操作失败");
      selectPackage(pkgId, { nodeType, drawerOpen: true, drawerTab: "config", guideMessage: msg });
      setErrorMsg(msg);
    } finally {
      setBusy(false);
    }
  };

  const handleTestConfig = async () => {
    if (!activeConfigTarget) return;
    setBusy(true);
    setErrorMsg("");
    setNoticeMsg("");
    try {
      const pid = activeProfileId === "__creating__" || activeProfileId === "new" ? null : activeProfileId;
      const res = await testConfigProfile(activeConfigTarget.targetId, formValues, pid);
      setTestOutcome(res);
    } catch (err) {
      setTestOutcome({ ok: false, status: "error", detail: "", error: err instanceof Error ? translateRuntimeMessage(err.message) : "测试失败" });
    } finally {
      setBusy(false);
    }
  };

  const handleSaveProfile = async (enableAfterSave: boolean) => {
    if (!activeConfigTarget) return;
    setBusy(true);
    setErrorMsg("");
    setNoticeMsg("");
    try {
      const pid = activeProfileId === "__creating__" ? "new" : (activeProfileId || "new");
      const res = await saveConfigProfile(activeConfigTarget.targetId, pid, {
        name: profileName.trim() || t("默认配置"),
        values: formValues,
        isDefault: profileDefault,
        enableAfterSave,
        clearSecrets,
        testResult: testOutcome ? { status: testOutcome.status, error: testOutcome.error } : null,
      });
      hydrateProfileIntoForm(activeConfigTarget, res.profile, { preserveTestOutcome: Boolean(testOutcome) });
      setGuideMessage(null);
      setNoticeMsg(
        enableAfterSave
          ? t("已保存「{name}」并立即启用！", { name: t(res.profile.name) })
          : t("已保存「{name}」", { name: t(res.profile.name) }),
      );
    } catch (err) {
      setErrorMsg(err instanceof Error ? translateRuntimeMessage(err.message) : t("保存失败"));
    } finally {
      setBusy(false);
    }
  };

  const handleDeleteProfile = async () => {
    if (!activeConfigTarget || !activeProfileId || activeProfileId === "new" || activeProfileId === "__creating__") return;
    setBusy(true);
    setErrorMsg("");
    setNoticeMsg("");
    try {
      await deleteConfigProfile(activeConfigTarget.targetId, activeProfileId);
      syncedProfileKeyRef.current = null;
      activeProfileIdRef.current = "new";
      setActiveProfileId("new");
      setNoticeMsg(t("已删除配置方案"));
    } catch (err) {
      setErrorMsg(err instanceof Error ? translateRuntimeMessage(err.message) : t("删除失败"));
    } finally {
      setBusy(false);
    }
  };

  const handlePickPackageFile = async (file: File) => {
    setBusy(true);
    setErrorMsg("");
    try {
      setPendingInstall({ file, inspect: await inspectNodePackage(file) });
    } catch (err) {
      setErrorMsg(err instanceof Error ? translateRuntimeMessage(err.message) : t("无法读取 .gfn 节点包"));
    } finally {
      setBusy(false);
    }
  };

  const handleInstallConfirmed = async () => {
    if (!pendingInstall) return;
    setBusy(true);
    setErrorMsg("");
    try {
      const { inspect, file } = pendingInstall;
      const installedKey = await installNodePackage(file);
      await fetchNodeManagerPackages();
      const pkgLabel = translatePkgText(inspect.label);
      setNoticeMsg(
        inspect.nodes.length > 1
          ? t("已安装自定义节点包「{name}」", { name: pkgLabel })
          : t("已安装自定义节点「{name}」", { name: pkgLabel }),
      );
      const targetPkgId = inspect.packageId || installedKey.split("@")[0];
      const firstNodeType = inspect.nodes[0]?.type;
      if (targetPkgId) {
        selectPackage(targetPkgId, {
          nodeType: firstNodeType,
          drawerOpen: true,
          drawerTab: inspect.requiresConfig ? "config" : "nodes",
        });
      }
      setPendingInstall(null);
    } catch (err) {
      setErrorMsg(err instanceof Error ? translateRuntimeMessage(err.message) : t("安装失败"));
    } finally {
      setBusy(false);
    }
  };

  const handleConfirmRemove = async () => {
    if (!pendingRemove) return;
    setBusy(true);
    setErrorMsg("");
    try {
      if (pendingRemove.formatVersion === 2) {
        await removeCustomBundle(pendingRemove.id);
      } else {
        for (const nt of pendingRemove.nodeTypes) {
          await removeNodePackage(nt);
        }
      }
      await fetchNodeManagerPackages();
      const removedName = translatePkgText(pendingRemove.name);
      setPendingRemove(null);
      setNoticeMsg(t("已卸载 {name}", { name: removedName }));
      if (activePackage?.id === pendingRemove.id) selectPackage(null, { drawerOpen: false });
    } catch (err) {
      setErrorMsg(err instanceof Error ? translateRuntimeMessage(err.message) : t("卸载失败"));
    } finally {
      setBusy(false);
    }
  };

  const handleOpenEditBundle = async (packageId: string) => {
    setBusy(true);
    setErrorMsg("");
    try {
      const bundle = await fetchCustomBundleV2(packageId);
      setEditingBundle(bundle);
      setWizardOpen(true);
    } catch (err) {
      setErrorMsg(err instanceof Error ? translateRuntimeMessage(err.message) : t("无法加载自定义节点包源码"));
    } finally {
      setBusy(false);
    }
  };

  const handleExportInstalled = async (pkg: NodePackageMeta) => {
    setBusy(true);
    setErrorMsg("");
    try {
      await downloadInstalledPackageGfn(pkg.id, `${pkg.id}@${pkg.version}.gfn`);
      setNoticeMsg(t("已导出「{name}」为 .gfn 节点包", { name: translatePkgText(pkg.name) }));
    } catch (err) {
      setErrorMsg(err instanceof Error ? translateRuntimeMessage(err.message) : t("导出失败"));
    } finally {
      setBusy(false);
    }
  };

  const activeEditedProfile = activeConfigTarget?.profiles.find((p) => p.id === activeProfileId) ?? null;

  return (
    <Modal
      visible
      alignCenter
      footer={null}
      closable={false}
      maskClosable
      unmountOnExit
      className="workbench-modal node-manager-modal"
      onCancel={closeNodeManager}
    >
      <div className="nm-shell">
        {/* Top Toolbar */}
        <header className="nm-header">
          <div className="nm-brand">
            <span className="node-symbol"><Blocks size={17} /></span>
            <h2>{t("节点管理器")}</h2>
          </div>

          <div className="nm-controls">
            <Select
              size="small"
              className="nm-view-select"
              aria-label={t("管理视角")}
              value={viewMode}
              onChange={(v) => {
                setViewMode(v as "packages" | "nodes");
                if (filter === "community") setFilter("all");
              }}
            >
              <Select.Option value="packages">{t("节点包视图")}</Select.Option>
              <Select.Option value="nodes">{t("全部单节点")}</Select.Option>
            </Select>

            <div className="nm-search">
              <Search size={14} aria-hidden="true" />
              <input
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder={t("搜索节点包、Redis / OCR / HTTP 或关键字...")}
                aria-label={t("搜索节点包或节点")}
              />
              {search && (
                <StudioButton type="button" className="studio-icon-button" aria-label={t("清空搜索")} onClick={() => setSearch("")}>
                  <X size={13} />
                </StudioButton>
              )}
            </div>
          </div>

          <div className="nm-actions">
            <input
              ref={packageFileRef}
              type="file"
              accept=".gfn"
              hidden
              onChange={(e) => {
                const file = e.currentTarget.files?.[0];
                e.currentTarget.value = "";
                if (file) void handlePickPackageFile(file);
              }}
            />
            <StudioButton
              type="button"
              className="studio-button primary-button"
              disabled={!actuatorOnline || busy}
              onClick={() => {
                setEditingBundle(null);
                setWizardOpen(true);
              }}
            >
              <Plus size={14} /><span>{t("创建节点 / 包")}</span>
            </StudioButton>
            <StudioButton
              type="button"
              className="studio-button"
              disabled={!actuatorOnline || busy}
              onClick={() => packageFileRef.current?.click()}
            >
              <PackagePlus size={14} /><span>{t("安装节点")}</span>
            </StudioButton>
            <StudioButton
              type="button"
              className="studio-icon-button"
              aria-label={t("切换详情与配置面板")}
              title={t("切换详情与配置面板")}
              data-active={drawerOpen}
              onClick={() => setDrawerOpen(!drawerOpen)}
            >
              <PanelRight size={16} />
            </StudioButton>
            <StudioButton type="button" className="studio-icon-button" aria-label={t("关闭节点管理器")} onClick={closeNodeManager}>
              <X size={16} />
            </StudioButton>
          </div>
        </header>

        {/* Body Layout */}
        <div className="nm-body">
          {/* Left Navigation */}
          <aside className="nm-sidebar" aria-label={t("节点筛选导航")}>
            <div className="nm-nav-group">
              <h3>{t("本地管理")}</h3>
              <StudioButton type="button" className="nm-nav-item" data-active={filter === "all"} onClick={() => setFilter("all")}>
                <span>{t("全部节点包")}</span><small>{counts.all}</small>
              </StudioButton>
              <StudioButton type="button" className="nm-nav-item" data-active={filter === "builtin"} onClick={() => setFilter("builtin")}>
                <span>{t("基础节点包")}</span>
              </StudioButton>
              <StudioButton type="button" className="nm-nav-item" data-active={filter === "extension"} onClick={() => setFilter("extension")}>
                <span>{t("官方扩展包")}</span>
              </StudioButton>
              <StudioButton type="button" className="nm-nav-item" data-active={filter === "custom"} onClick={() => setFilter("custom")}>
                <span>{t("自定义节点 / 包")}</span>
              </StudioButton>
            </div>

            <div className="nm-nav-group">
              <h3>{t("按状态筛选")}</h3>
              <StudioButton type="button" className="nm-nav-item" data-active={filter === "enabled"} onClick={() => setFilter("enabled")}>
                <span>{t("已启用")}</span>
              </StudioButton>
              <StudioButton type="button" className="nm-nav-item" data-active={filter === "needs_config"} onClick={() => setFilter("needs_config")}>
                <span>{t("待配置")}</span>
                {counts.needsConfigPkg > 0 && <small className="nm-count-warn">{counts.needsConfigPkg}</small>}
              </StudioButton>
              <StudioButton type="button" className="nm-nav-item" data-active={filter === "disabled"} onClick={() => setFilter("disabled")}>
                <span>{t("已停用")}</span>
              </StudioButton>
              <StudioButton type="button" className="nm-nav-item" data-active={filter === "config_invalid"} onClick={() => setFilter("config_invalid")}>
                <span>{t("配置异常")}</span>
                {counts.invalidPkg > 0 && <small className="nm-count-danger">{counts.invalidPkg}</small>}
              </StudioButton>
            </div>

            {activeWorkflow && (
              <div className="nm-nav-group">
                <h3>{t("当前流程")}</h3>
                <StudioButton type="button" className="nm-nav-item" data-active={filter === "workflow_used"} onClick={() => setFilter("workflow_used")}>
                  <span>{t("本流程已使用")}</span>
                </StudioButton>
                <StudioButton type="button" className="nm-nav-item" data-active={filter === "workflow_issues"} onClick={() => setFilter("workflow_issues")}>
                  <span>{t("缺失 / 不可用节点")}</span>
                  {counts.workflowIssues > 0 && <small className="nm-count-danger">{counts.workflowIssues}</small>}
                </StudioButton>
              </div>
            )}

            <div className="nm-nav-group">
              <h3>{t("在线生态")}</h3>
              <StudioButton type="button" className="nm-nav-item" data-active={filter === "community"} onClick={() => setFilter("community")}>
                <span className="inline-flex items-center gap-1.5"><Globe size={13} /><span>{t("节点社区")}</span></span>
                <small className="nm-count-soon">{t("未上线")}</small>
              </StudioButton>
            </div>
          </aside>

          {/* Center Grid */}
          <main className="nm-main">
            {(errorMsg || noticeMsg) && (
              <div className={`nm-banner ${errorMsg ? "is-error" : "is-success"}`} role="status">
                {errorMsg ? <AlertCircle size={14} /> : <CheckCircle2 size={14} />}
                <span>{errorMsg || noticeMsg}</span>
              </div>
            )}

            {filter === "community" ? (
              <section className="nm-community-placeholder" aria-label={t("节点社区占位")}>
                <div className="nm-community-card">
                  <div className="nm-community-icon">
                    <Globe size={28} strokeWidth={1.6} />
                  </div>
                  <div className="nm-community-badge">{t("在线扩展中心")}</div>
                  <h3>{t("节点社区 · 功能暂未上线")}</h3>
                  <p>
                    {t("官方正在建设 GeeFox 在线节点社区，未来将支持在线浏览社区/官方节点包、一键安装更新与版本兼容检查。")}
                    {" "}
                    {t("当前您可通过向导创建本地自定义节点，或导入本地")} <code>.gfn</code> {t("节点包文件使用。")}
                  </p>
                  <div className="nm-community-actions">
                    <StudioButton
                      type="button"
                      className="studio-button primary-button"
                      disabled={!actuatorOnline || busy}
                      onClick={() => {
                        setEditingBundle(null);
                        setWizardOpen(true);
                      }}
                    >
                      <Sparkles size={14} /><span>{t("创建自定义节点 / 包")}</span>
                    </StudioButton>
                    <StudioButton
                      type="button"
                      className="studio-button"
                      disabled={!actuatorOnline || busy}
                      onClick={() => packageFileRef.current?.click()}
                    >
                      <PackagePlus size={14} /><span>{t("安装本地节点 (.gfn)")}</span>
                    </StudioButton>
                  </div>
                </div>
              </section>
            ) : viewMode === "packages" ? (
              filteredPackages.length === 0 ? (
                <div className="nm-empty">
                  <Package size={26} />
                  <strong>{t("没有匹配的节点包")}</strong>
                  <p>{t("可切换左侧筛选条件，或在右上角安装本地")} <code>.gfn</code> {t("自定义节点包。")}</p>
                </div>
              ) : (
                <div className="nm-grid">
                  {filteredPackages.map((pkg) => {
                    const PkgIcon = PACKAGE_ICONS[pkg.icon] ?? Package;
                    const pkgName = translatePkgText(pkg.name);
                    const pkgDesc = translatePkgText(pkg.description);
                    const hasAnyConfig = Boolean(pkg.configSchema || Object.values(pkg.nodeConfigs || {}).some((c) => Boolean(c.configSchema)));
                    const needsAttention = pkg.status === "needs_config" || pkg.status === "partial" || pkg.status === "config_invalid";
                    const selected = activePackage?.id === pkg.id && drawerOpen;
                    return (
                      <article
                        key={pkg.id}
                        className="nm-card"
                        data-selected={selected}
                        data-status={pkg.status}
                        style={{ "--pkg-accent": pkg.themeColor || "#4f7cff" } as CSSProperties}
                        onClick={() => selectPackage(pkg.id, { drawerOpen: true, drawerTab: needsAttention && hasAnyConfig ? "config" : "nodes" })}
                      >
                        <div className="nm-card-banner">
                          <span className="nm-card-icon"><PkgIcon size={20} strokeWidth={1.8} /></span>
                          <span className="nm-status-pill" data-status={pkg.status}>{statusLabel(pkg.status)}</span>
                        </div>

                        <div className="nm-card-body">
                          <div className="nm-card-title-row">
                            <h3>{pkgName}</h3>
                            <code>v{pkg.version}</code>
                          </div>
                          <p className="nm-card-desc">{pkgDesc}</p>
                          <div className="nm-card-meta">
                            <span>{pkg.nodeCount === 1 ? t("1 个节点") : t("{count} 个节点", { count: pkg.nodeCount })}</span>
                            <span>{sourceLabel(pkg.source)}</span>
                            {pkg.formatVersion === 2 && <span className="nm-card-format-badge">v2</span>}
                            {!!pkg.permissions?.length && (
                              <span className="nm-card-perm-badge" title={t("声明权限：{perms}", { perms: pkg.permissions.join(", ") })}>
                                {pkg.permissions.length === 1 ? t("1 项权限") : t("{count} 项权限", { count: pkg.permissions.length })}
                              </span>
                            )}
                          </div>
                        </div>

                        <footer className="nm-card-footer" onClick={(e) => e.stopPropagation()}>
                          <div className="nm-card-btns">
                            {pkg.status === "engine_missing" ? (
                              <StudioButton
                                type="button"
                                className="studio-button nm-btn primary-button"
                                onClick={() => {
                                  closeNodeManager();
                                  window.dispatchEvent(new CustomEvent("geefox:open-runtime", { detail: { runtimeId: "rt_cloakbrowser" } }));
                                }}
                              >
                                <Download size={13} />
                                <span>{t("安装引擎")}</span>
                              </StudioButton>
                            ) : hasAnyConfig ? (
                              <StudioButton
                                type="button"
                                className={`studio-button nm-btn ${needsAttention ? "primary-button" : ""}`}
                                onClick={() => selectPackage(pkg.id, { drawerOpen: true, drawerTab: "config" })}
                              >
                                <Settings2 size={13} />
                                <span>{needsAttention ? t("去配置") : t("配置")}</span>
                              </StudioButton>
                            ) : (
                              <StudioButton
                                type="button"
                                className="studio-button nm-btn"
                                onClick={() => selectPackage(pkg.id, { drawerOpen: true, drawerTab: "nodes" })}
                              >
                                <Wrench size={13} />
                                <span>{t("查看节点")}</span>
                              </StudioButton>
                            )}
                            {pkg.editable && (
                              <StudioButton
                                type="button"
                                className="studio-icon-button"
                                title={t("编辑 {name}", { name: pkgName })}
                                aria-label={t("编辑 {name}", { name: pkgName })}
                                disabled={busy || !actuatorOnline}
                                onClick={() => void handleOpenEditBundle(pkg.id)}
                              >
                                <Pencil size={13} />
                              </StudioButton>
                            )}
                            {pkg.exportable && (
                              <StudioButton
                                type="button"
                                className="studio-icon-button"
                                title={t("导出 {name}.gfn", { name: pkgName })}
                                aria-label={t("导出 {name}", { name: pkgName })}
                                disabled={busy || !actuatorOnline}
                                onClick={() => void handleExportInstalled(pkg)}
                              >
                                <Download size={13} />
                              </StudioButton>
                            )}
                            {pkg.removable && (
                              <StudioButton
                                type="button"
                                className="studio-icon-button"
                                title={t("卸载 {name}", { name: pkgName })}
                                aria-label={t("卸载 {name}", { name: pkgName })}
                                onClick={() => setPendingRemove(pkg)}
                              >
                                <Trash2 size={13} />
                              </StudioButton>
                            )}
                          </div>

                          <div
                            title={
                              pkg.lockEnabled
                                ? t("基础节点包不可停用")
                                : pkg.status === "engine_missing"
                                  ? t("请先在运行环境安装 CloakBrowser 引擎")
                                  : pkg.status === "needs_config"
                                    ? t("请先完成配置")
                                    : undefined
                            }
                          >
                            <Switch
                              size="small"
                              aria-label={t("{name} 启用开关", { name: pkgName })}
                              disabled={pkg.lockEnabled || pkg.status === "engine_missing" || busy || !actuatorOnline}
                              checked={pkg.enabled}
                              onChange={(val) => void handleTogglePackage(pkg, val)}
                            />
                          </div>
                        </footer>
                      </article>
                    );
                  })}
                </div>
              )
            ) : (
              filteredSingleNodes.length === 0 ? (
                <div className="nm-empty">
                  <Search size={24} />
                  <strong>{t("没有匹配的节点")}</strong>
                  <p>{t("试试更换关键词或重置左侧状态筛选。")}</p>
                </div>
              ) : (
                <div className="nm-grid">
                  {filteredSingleNodes.map((node) => {
                    const Icon = getNodeIcon(node.type, node.category);
                    const pkgId = node.managerPackageId || node.packageId || "builtin.core";
                    const pkg = packages.find((p) => p.id === pkgId);
                    const pkgName = pkg ? translatePkgText(pkg.name) : pkgId;
                    const st = node.availability?.status ?? "available";
                    const hasConfig = Boolean(node.configTargetId || (pkg?.nodeConfigs?.[node.type]?.configSchema));
                    return (
                      <article
                        key={node.type}
                        className="nm-card is-single-node"
                        data-selected={selectedNodeType === node.type && drawerOpen}
                        data-status={st}
                        style={{ "--pkg-accent": pkg?.themeColor || "#4f7cff" } as CSSProperties}
                        onClick={() => selectPackage(pkgId, { nodeType: node.type, drawerOpen: true, drawerTab: hasConfig ? "config" : "nodes" })}
                      >
                        <div className="nm-card-body">
                          <div className="nm-node-head">
                            <span className="node-symbol"><Icon size={16} /></span>
                            <div className="min-w-0 flex-1">
                              <h3>{node.label}</h3>
                              <code>{node.type}</code>
                            </div>
                            <span className="nm-status-pill" data-status={st}>{statusLabel(st)}</span>
                          </div>
                          <p className="nm-card-desc">{node.description}</p>
                          <div className="nm-card-meta">
                            <span>{t("所属：{name}", { name: pkgName })}</span>
                            {(node.profiles?.length ?? 0) > 0 && (
                              <span>{node.profiles!.length === 1 ? t("1 套配置") : t("{count} 套配置", { count: node.profiles!.length })}</span>
                            )}
                          </div>
                        </div>

                        <footer className="nm-card-footer" onClick={(e) => e.stopPropagation()}>
                          <StudioButton
                            type="button"
                            className={`studio-button nm-btn ${st === "needs_config" ? "primary-button" : ""}`}
                            onClick={() => selectPackage(pkgId, { nodeType: node.type, drawerOpen: true, drawerTab: hasConfig ? "config" : "nodes" })}
                          >
                            <Settings2 size={13} />
                            <span>{hasConfig ? (st === "needs_config" ? t("去配置") : t("配置")) : t("详情")}</span>
                          </StudioButton>
                          <Switch
                            size="small"
                            aria-label={t("{name} 启用开关", { name: node.label })}
                            disabled={pkgId === "builtin.core" || st === "engine_missing" || busy || !actuatorOnline}
                            checked={Boolean(node.availability?.enabled ?? true)}
                            onChange={(val) => void handleToggleNode(node.type, pkgId, val)}
                          />
                        </footer>
                      </article>
                    );
                  })}
                </div>
              )
            )}
          </main>

          {/* Right Slide-out Detail / Config Drawer */}
          {drawerOpen && filter !== "community" && activePackage && (() => {
            const activePkgName = translatePkgText(activePackage.name);
            const singleNodeStatus = activeSingleNode
              ? (singleNodeEntry?.availability?.status ?? activeSingleNode.availability?.status ?? "available")
              : undefined;
            const singleNodeReason = singleNodeEntry?.availability?.reason ?? activeSingleNode?.availability?.reason;
            const isCloakPackage = activePackage.id === "builtin.cloakbrowser";
            const effectiveDrawerTab =
              isCloakPackage && !activeSingleNode && drawerTab === "vault"
                ? "vault"
                : drawerTab === "config" && Boolean(activeConfigTarget)
                  ? "config"
                  : "nodes";
            const showSingleDetail = Boolean(activeSingleNode && (effectiveDrawerTab === "nodes" || !activeConfigTarget));
            const SingleIcon = activeSingleNode ? getNodeIcon(activeSingleNode.type, activeSingleNode.category) : null;
            return (
            <aside className="nm-drawer" aria-label={activeSingleNode ? t("单节点详情与配置") : t("节点包详情与配置")}>
              <header className="nm-drawer-header">
                <div className="min-w-0 flex items-center gap-2.5">
                  {SingleIcon && <span className="node-symbol"><SingleIcon size={17} /></span>}
                  <div className="min-w-0">
                    <h3>{activeSingleNode ? activeSingleNode.label : activePkgName}</h3>
                    {activeSingleNode ? (
                      <div className="flex items-center gap-1.5 flex-wrap">
                        <code>{activeSingleNode.type}</code>
                        <span className="text-[11.5px] text-[var(--muted)]">· {activePkgName}</span>
                      </div>
                    ) : (
                      <code>{activePackage.id} · v{activePackage.version}</code>
                    )}
                  </div>
                </div>
                <div className="flex items-center gap-1 shrink-0">
                  {activePackage.editable && (
                    <StudioButton
                      type="button"
                      className="studio-icon-button"
                      title={t("在向导中编辑")}
                      aria-label={t("在向导中编辑")}
                      disabled={busy || !actuatorOnline}
                      onClick={() => void handleOpenEditBundle(activePackage.id)}
                    >
                      <Pencil size={14} />
                    </StudioButton>
                  )}
                  {activePackage.exportable && (
                    <StudioButton
                      type="button"
                      className="studio-icon-button"
                      title={t("导出为 .gfn")}
                      aria-label={t("导出为 .gfn")}
                      disabled={busy || !actuatorOnline}
                      onClick={() => void handleExportInstalled(activePackage)}
                    >
                      <Download size={14} />
                    </StudioButton>
                  )}
                  <StudioButton type="button" className="studio-icon-button" aria-label={t("收起详情面板")} onClick={() => setDrawerOpen(false)}>
                    <X size={15} />
                  </StudioButton>
                </div>
              </header>

              <div className="nm-drawer-tabs" role="tablist">
                <StudioButton
                  type="button"
                  role="tab"
                  aria-selected={effectiveDrawerTab === "nodes"}
                  className="nm-drawer-tab"
                  data-active={effectiveDrawerTab === "nodes"}
                  onClick={() => setDrawerTab("nodes")}
                >
                  <span>{activeSingleNode ? t("节点详情") : t("节点清单 ({count})", { count: activePackage.nodeCount })}</span>
                </StudioButton>
                {effectiveConfigTargets.length > 0 && (
                  <StudioButton
                    type="button"
                    role="tab"
                    aria-selected={effectiveDrawerTab === "config"}
                    className="nm-drawer-tab"
                    data-active={effectiveDrawerTab === "config"}
                    onClick={() => setDrawerTab("config")}
                  >
                    <span>{t("配置管理")}</span>
                    {(activeSingleNode
                      ? Boolean(singleNodeStatus && singleNodeStatus !== "available")
                      : (activePackage.status === "needs_config" || activePackage.status === "partial" || activePackage.status === "config_invalid")) && (
                      <span className="nm-tab-dot" />
                    )}
                  </StudioButton>
                )}
                {isCloakPackage && !activeSingleNode && (
                  <StudioButton
                    type="button"
                    role="tab"
                    aria-selected={effectiveDrawerTab === "vault"}
                    className="nm-drawer-tab"
                    data-active={effectiveDrawerTab === "vault"}
                    onClick={() => setDrawerTab("vault")}
                  >
                    <span>{t("档案库")}</span>
                  </StudioButton>
                )}
              </div>

              <div className="nm-drawer-content">
                {isCloakPackage && activePackage.status === "engine_missing" && (
                  <div className="nm-guide-box nm-guide-box-col mb-3" role="status">
                    <div className="flex items-start gap-2">
                      <AlertCircle size={14} />
                      <span>{t("尚未安装开源 CloakBrowser 引擎。安装后方可启用本扩展包，并在运行时手动切换至 CloakBrowser 引擎执行。")}</span>
                    </div>
                    <StudioButton
                      type="button"
                      className="studio-button primary-button nm-btn self-start"
                      onClick={() => {
                        closeNodeManager();
                        window.dispatchEvent(new CustomEvent("geefox:open-runtime", { detail: { runtimeId: "rt_cloakbrowser" } }));
                      }}
                    >
                      <Download size={12} />
                      <span>{t("前往运行环境安装")}</span>
                    </StudioButton>
                  </div>
                )}
                {isCloakPackage && activePackage.engineStatus?.installed && !activePackage.engineStatus?.active && (
                  <div className="nm-guide-box nm-guide-box-col mb-3" role="status">
                    <div className="flex items-start gap-2">
                      <AlertCircle size={14} />
                      <span>
                        {t("当前默认运行环境为「{name}」；使用 cloak.* 节点的流程运行前，请手动将运行环境切换至 CloakBrowser。", {
                          name: activePackage.engineStatus.runtimeName ? translateRuntimeMessage(activePackage.engineStatus.runtimeName) : "Chrome/Edge",
                        })}
                      </span>
                    </div>
                  </div>
                )}
                {showSingleDetail && activeSingleNode && (
                  <div className="nm-node-detail">
                    <div className="nm-detail-bar">
                      <span className="nm-status-pill" data-status={singleNodeStatus || "available"}>
                        {statusLabel(singleNodeStatus || "available")}
                      </span>
                      <div className="nm-detail-bar-right">
                        <Switch
                          size="small"
                          aria-label={t("启用 {name}", { name: activeSingleNode.label })}
                          disabled={activePackage.id === "builtin.core" || singleNodeStatus === "engine_missing" || busy || !actuatorOnline}
                          checked={Boolean(singleNodeEntry?.availability?.enabled ?? activeSingleNode.availability?.enabled ?? true)}
                          onChange={(val) => void handleToggleNode(activeSingleNode.type, activePackage.id, val)}
                        />
                      </div>
                    </div>

                    {singleNodeReason && singleNodeStatus !== "available" && (
                      <div className={singleNodeStatus === "engine_missing" ? "nm-guide-box nm-guide-box-col" : "nm-guide-box"} role="status">
                        <div className="flex items-start gap-2">
                          <AlertCircle size={14} className="shrink-0 mt-0.5" />
                          <span>{translatePkgText(singleNodeReason)}</span>
                        </div>
                        {singleNodeStatus === "engine_missing" && (
                          <div className="flex justify-end">
                            <StudioButton
                              type="button"
                              className="studio-button nm-btn nm-btn-primary"
                              onClick={() => window.dispatchEvent(new CustomEvent("geefox:open-runtime"))}
                            >
                              <span>{t("前往运行环境安装")}</span>
                            </StudioButton>
                          </div>
                        )}
                      </div>
                    )}

                    <p className="nm-detail-desc">{activeSingleNode.description}</p>

                    <div className="nm-detail-actions">
                      {singleNodeTarget ? (
                        <StudioButton
                          type="button"
                          className={`studio-button nm-btn ${singleNodeStatus === "needs_config" ? "primary-button" : ""}`}
                          onClick={() => setDrawerTab("config")}
                        >
                          <Settings2 size={12} /><span>{singleNodeStatus === "needs_config" ? t("去配置") : t("编辑配置")}</span>
                        </StudioButton>
                      ) : (
                        <span className="text-[11px] text-[var(--muted)]">{t("免配置即用")}</span>
                      )}
                      <StudioButton
                        type="button"
                        className="studio-button nm-btn"
                        onClick={() => {
                          setViewMode("packages");
                          selectPackage(activePackage.id, { drawerOpen: true, drawerTab: "nodes" });
                        }}
                      >
                        <Package size={12} /><span>{t("查看所属节点包")}</span>
                      </StudioButton>
                    </div>

                    <dl className="nm-detail-meta">
                      <div><dt>{t("节点标识")}</dt><dd><code>{activeSingleNode.type}</code></dd></div>
                      <div><dt>{t("所属节点包")}</dt><dd>{activePkgName}</dd></div>
                      <div><dt>{t("节点分类")}</dt><dd>{CATEGORY_MAP[activeSingleNode.category] ? localizeCategory(CATEGORY_MAP[activeSingleNode.category], locale).label : activeSingleNode.category}</dd></div>
                      <div><dt>{t("配置方式")}</dt><dd>{singleNodeTarget ? t("需配置连接/鉴权") : t("无需单独配置")}</dd></div>
                    </dl>

                    <section className="nm-detail-section">
                      <h4>{t("输入参数 ({count})", { count: activeSingleNode.params?.length ?? 0 })}</h4>
                      {activeSingleNode.params?.length ? (
                        <div className="nm-detail-params">
                          {activeSingleNode.params.map((p) => (
                            <div key={p.key} className="nm-detail-param-row">
                              <div>
                                <strong>{p.label}{p.required ? " *" : ""}</strong>
                                <code>{p.key}</code>
                              </div>
                              <span className="nm-detail-kind">{p.kind}</span>
                            </div>
                          ))}
                        </div>
                      ) : <p className="text-[12px] text-[var(--muted)]">{t("该节点无额外配置参数。")}</p>}
                    </section>

                    {(activeSingleNode.outputSchema?.properties?.length ?? 0) > 0 && (
                      <section className="nm-detail-section">
                        <h4>{t("输出结构 ({count})", { count: activeSingleNode.outputSchema!.properties!.length })}</h4>
                        <div className="nm-detail-params">
                          {activeSingleNode.outputSchema!.properties!.map((prop) => (
                            <div key={prop.name} className="nm-detail-param-row">
                              <code>{prop.name}</code>
                              <span className="nm-detail-kind">{prop.type}</span>
                            </div>
                          ))}
                        </div>
                      </section>
                    )}
                  </div>
                )}

                {effectiveDrawerTab === "nodes" && !activeSingleNode && (
                  <div className="nm-node-list">
                    {activePackage.nodeTypes.map((nt) => {
                      const spec = allNodes.find((n) => n.type === nt);
                      const nc = activePackage.nodeConfigs?.[nt];
                      const st = nc?.availability?.status ?? spec?.availability?.status ?? "available";
                      const Icon = getNodeIcon(nt, spec?.category);
                      const nodeTitle = spec?.label ?? (nc?.label ? translatePkgText(nc.label) : nt);
                      return (
                        <div key={nt} className="nm-node-row" data-selected={selectedNodeType === nt}>
                          <div className="nm-node-row-top">
                            <span className="node-symbol"><Icon size={14} /></span>
                            <div className="nm-node-row-title">
                              <strong>{nodeTitle}</strong>
                              <code>{nt}</code>
                            </div>
                            <span className="nm-status-pill" data-status={st}>{statusLabel(st)}</span>
                          </div>
                          {spec?.description && <p className="nm-node-row-desc">{spec.description}</p>}
                          <div className="nm-node-row-actions">
                            {nc?.configSchema ? (
                              <StudioButton
                                type="button"
                                className="studio-button nm-btn"
                                onClick={() => {
                                  setConfigTargetNode(nc.configTargetId || nt);
                                  setDrawerTab("config");
                                }}
                              >
                                <Settings2 size={12} /><span>{st === "needs_config" ? t("去配置") : t("配置")}</span>
                              </StudioButton>
                            ) : <span className="text-[11px] text-[var(--muted)]">{t("免配置即用")}</span>}
                            <Switch
                              size="small"
                              aria-label={t("启用 {name}", { name: nodeTitle })}
                              disabled={activePackage.lockEnabled || st === "engine_missing" || busy || !actuatorOnline}
                              checked={Boolean(nc?.availability?.enabled ?? true)}
                              onChange={(val) => void handleToggleNode(nt, activePackage.id, val)}
                            />
                          </div>
                        </div>
                      );
                    })}
                  </div>
                )}

                {effectiveDrawerTab === "config" && activeConfigTarget && (
                  <div className="nm-config-pane">
                    {guideMessage && (
                      <div className="nm-guide-box" role="status">
                        <Sparkles size={14} />
                        <span>{translatePkgText(guideMessage)}</span>
                      </div>
                    )}

                    {effectiveConfigTargets.length > 1 && (
                      <div className="nm-target-pills" role="group" aria-label={t("选择配置项")}>
                        {effectiveConfigTargets.map((target) => {
                          const st = target.nodeType ? activePackage.nodeConfigs?.[target.nodeType]?.availability?.status : undefined;
                          return (
                            <StudioButton
                              key={target.targetId}
                              type="button"
                              className="studio-button nm-target-pill"
                              data-active={activeConfigTarget.targetId === target.targetId}
                              onClick={() => {
                                setConfigTargetNode(target.targetId);
                                setActiveProfileId("");
                              }}
                            >
                              <span>{target.label}</span>
                              {st && st !== "available" && <span className="nm-tab-dot" />}
                            </StudioButton>
                          );
                        })}
                      </div>
                    )}

                    <div className="nm-config-desc">
                      <h4>{translatePkgText(activeConfigTarget.schema.title)}</h4>
                      <p>{translatePkgText(activeConfigTarget.schema.description)}</p>
                    </div>

                    {/* Profile Switcher */}
                    <div className="nm-profile-bar">
                      <div className="nm-profile-chips">
                        {activeConfigTarget.profiles.map((prof) => (
                          <StudioButton
                            key={prof.id}
                            type="button"
                            className="studio-button nm-profile-chip"
                            data-active={activeProfileId === prof.id}
                            onClick={() => loadProfileIntoForm(prof)}
                          >
                            {prof.isDefault && <Check size={11} />}
                            <span>{t(prof.name)}</span>
                          </StudioButton>
                        ))}
                        <StudioButton type="button" className="studio-button nm-profile-chip" data-active={activeProfileId === "__creating__" || activeProfileId === "new"} onClick={startNewProfile}>
                          <Plus size={12} /><span>{t("新建配置")}</span>
                        </StudioButton>
                      </div>
                    </div>

                    <div className="nm-form">
                      <div className="nm-field-row-2">
                        <div className="nm-field">
                          <label>{t("配置方案名称 *")}</label>
                          <Input
                            size="small"
                            value={profileName}
                            onChange={setProfileName}
                            placeholder={t("例如：本地 SQLite 缓存 / 生产 Redis")}
                          />
                        </div>
                        <div className="nm-field nm-field-inline">
                          <label>{t("设为默认")}</label>
                          <Switch size="small" checked={profileDefault} onChange={setProfileDefault} />
                        </div>
                      </div>

                      {activeConfigTarget.schema.fields.map((field) => {
                        if (!isFieldVisible(field, formValues)) return null;
                        const val = formValues[field.key];
                        const isSecret = field.kind === "secret";
                        const hasSavedSecret = activeEditedProfile?.configuredSecrets?.includes(field.key) && !clearSecrets.includes(field.key);
                        const maskedSecret = activeEditedProfile?.maskedSecrets?.[field.key];
                        const fieldPlaceholder = field.placeholder ? translatePkgText(field.placeholder) : undefined;
                        return (
                          <div key={field.key} className="nm-field">
                            <div className="nm-field-label">
                              <label>
                                {translatePkgText(field.label)}
                                {field.required && <span className="text-rose-400"> *</span>}
                              </label>
                              {isSecret && hasSavedSecret && (
                                <button
                                  type="button"
                                  className="nm-clear-secret"
                                  onClick={() => {
                                    setClearSecrets((prev) => [...prev, field.key]);
                                    setFormValues((prev) => ({ ...prev, [field.key]: "" }));
                                  }}
                                >
                                  {t("清除已存密钥")}
                                </button>
                              )}
                            </div>

                            {field.kind === "select" && (
                              <Select
                                size="small"
                                className="w-full"
                                value={String(val ?? field.default ?? "")}
                                options={(field.options ?? []).map((opt: string | { label: string; value: string | number | boolean }) =>
                                  typeof opt === "string"
                                    ? { label: translatePkgText(opt), value: opt }
                                    : {
                                        ...opt,
                                        value: typeof opt.value === "boolean" ? String(opt.value) : opt.value,
                                        label: translatePkgText(String(opt.label)),
                                      },
                                )}
                                onChange={(nextVal) => setFormValues((prev) => ({ ...prev, [field.key]: nextVal }))}
                              />
                            )}

                            {field.kind === "boolean" && (
                              <div className="nm-bool-box">
                                <Switch
                                  size="small"
                                  checked={Boolean(val)}
                                  onChange={(checked) => setFormValues((prev) => ({ ...prev, [field.key]: checked }))}
                                />
                                <span>{val ? t("已开启") : t("未开启")}</span>
                              </div>
                            )}

                            {field.kind === "number" && (
                              <>
                                <InputNumber
                                  size="small"
                                  className="w-full"
                                  min={activePackage.id === "builtin.cloakbrowser" && field.key === "maxConcurrentInstances" ? 1 : undefined}
                                  max={activePackage.id === "builtin.cloakbrowser" && field.key === "maxConcurrentInstances" ? 16 : undefined}
                                  value={val === "" || val == null ? undefined : Number(val)}
                                  onChange={(nextNum) => setFormValues((prev) => ({ ...prev, [field.key]: nextNum ?? 0 }))}
                                />
                                {activePackage.id === "builtin.cloakbrowser" && field.key === "maxConcurrentInstances" && Number(val ?? 4) > 4 && (
                                  <div className="nm-ram-warn" role="status">
                                    {t("当前并发上限为 {count}，预计需约 {gb} GB 可用内存（建议预留充足系统内存）。", {
                                      count: Number(val),
                                      gb: Math.ceil(Number(val) * 0.45),
                                    })}
                                  </div>
                                )}
                              </>
                            )}

                            {(field.kind === "string" || field.kind === "json") && (
                              field.kind === "json" ? (
                                <textarea
                                  rows={3}
                                  className="nm-textarea font-mono"
                                  value={typeof val === "string" ? val : JSON.stringify(val ?? {}, null, 2)}
                                  placeholder={fieldPlaceholder}
                                  onChange={(e) => setFormValues((prev) => ({ ...prev, [field.key]: e.target.value }))}
                                />
                              ) : (
                                <Input
                                  size="small"
                                  value={String(val ?? "")}
                                  placeholder={fieldPlaceholder}
                                  onChange={(nextStr) => setFormValues((prev) => ({ ...prev, [field.key]: nextStr }))}
                                />
                              )
                            )}

                            {field.kind === "secret" && (
                              <div className="nm-secret-input">
                                <input
                                  type={revealedSecrets[field.key] ? "text" : "password"}
                                  value={String(val ?? "")}
                                  placeholder={hasSavedSecret ? t("已加密保存 ({masked})，留空保持不变", { masked: maskedSecret || "••••" }) : (fieldPlaceholder || t("输入密钥并加密保存"))}
                                  onChange={(e) => {
                                    const nextSecret = e.target.value;
                                    setFormValues((prev) => ({ ...prev, [field.key]: nextSecret }));
                                    setClearSecrets((prev) => prev.filter((k) => k !== field.key));
                                  }}
                                />
                                <StudioButton
                                  type="button"
                                  className="studio-icon-button"
                                  aria-label={t("显示/隐藏密钥")}
                                  onClick={() => setRevealedSecrets((p) => ({ ...p, [field.key]: !p[field.key] }))}
                                >
                                  {revealedSecrets[field.key] ? <EyeOff size={13} /> : <Eye size={13} />}
                                </StudioButton>
                              </div>
                            )}

                            {field.kind === "kv" && (
                              <KvConfigEditor
                                value={Array.isArray(val) ? val : []}
                                onChange={(nextKv) => setFormValues((prev) => ({ ...prev, [field.key]: nextKv }))}
                              />
                            )}
                          </div>
                        );
                      })}
                    </div>

                    {testOutcome && (
                      <div className={`nm-test-result ${testOutcome.ok ? "is-ok" : "is-fail"}`} role="status">
                        {testOutcome.ok ? <CheckCircle2 size={14} /> : <XCircle size={14} />}
                        <span>
                          {testOutcome.ok
                            ? `${t("连通成功")}${testOutcome.latencyMs != null ? ` (${testOutcome.latencyMs} ms)` : ""}${testOutcome.detail ? ` · ${translatePkgText(testOutcome.detail)}` : ""}`
                            : (testOutcome.error ? translatePkgText(testOutcome.error) : t("连接测试失败"))}
                        </span>
                      </div>
                    )}

                    <footer className="nm-drawer-footer">
                      {activeEditedProfile && (
                        <StudioButton
                          type="button"
                          className="studio-button"
                          disabled={busy}
                          onClick={() => void handleDeleteProfile()}
                        >
                          <Trash2 size={13} /><span>{t("删除")}</span>
                        </StudioButton>
                      )}
                      <div className="nm-drawer-footer-right">
                        {activeConfigTarget.schema.testable && (
                          <StudioButton type="button" className="studio-button" disabled={busy} onClick={() => void handleTestConfig()}>
                            {busy ? <Loader2 size={13} className="animate-spin" /> : null}
                            <span>{t("测试连接")}</span>
                          </StudioButton>
                        )}
                        <StudioButton type="button" className="studio-button" disabled={busy} onClick={() => void handleSaveProfile(false)}>
                          <span>{t("保存")}</span>
                        </StudioButton>
                        <StudioButton type="button" className="studio-button primary-button" disabled={busy} onClick={() => void handleSaveProfile(true)}>
                          <span>{t("保存并立即启用")}</span>
                        </StudioButton>
                      </div>
                    </footer>
                  </div>
                )}

                {effectiveDrawerTab === "vault" && isCloakPackage && !activeSingleNode && (
                  <CloakProfileVaultPanel
                    actuatorOnline={actuatorOnline}
                    onNotice={setNoticeMsg}
                    onError={setErrorMsg}
                  />
                )}
              </div>
            </aside>
            );
          })()}
        </div>
      </div>

      {pendingInstall && (() => {
        const { inspect } = pendingInstall;
        const pythonEntries = Object.entries(inspect.handlerPreviews ?? {});
        return (
        <Modal
          visible
          alignCenter
          title={t("安装本地节点包「{name}」", { name: translatePkgText(inspect.label) })}
          className="workbench-modal"
          okText={t("确认安装")}
          confirmLoading={busy}
          onOk={() => void handleInstallConfirmed()}
          onCancel={() => { if (!busy) setPendingInstall(null); }}
        >
          <div className="composite-form">
            <div className="nm-inspect-meta">
              <code>{inspect.packageId ? `${inspect.packageId}@${inspect.version || "1.0.0"}` : inspect.type}</code>
              <span>{t("格式 v{version}", { version: inspect.formatVersion })}</span>
              {inspect.author && <span>{t("作者：{author}", { author: translatePkgText(inspect.author) })}</span>}
            </div>
            {inspect.description && <p>{translatePkgText(inspect.description)}</p>}
            {!!inspect.nodes.length && (
              <section>
                <h3>{t("包含节点 ({count})", { count: inspect.nodes.length })}</h3>
                {inspect.nodes.map((nd) => {
                  const builtInSpec = NODE_SPEC_MAP[nd.type] ? localizeNodeSpec(NODE_SPEC_MAP[nd.type], locale) : null;
                  return (
                    <div key={nd.type} className="nm-inspect-node-row">
                      <strong>{builtInSpec?.label ?? translatePkgText(nd.label)}</strong>
                      <code>{nd.type}</code>
                    </div>
                  );
                })}
              </section>
            )}
            {!!inspect.permissions?.length && (
              <section>
                <h3>{t("声明权限")}</h3>
                <div className="nm-inspect-perms">
                  {inspect.permissions.map((perm) => (
                    <span key={perm} className="nm-card-perm-badge">{perm}</span>
                  ))}
                </div>
              </section>
            )}
            {inspect.requiresConfig && (
              <p className="nm-inspect-hint">{t("安装后需要前往「配置管理」填写必填连接参数并启用方可在流程中运行。")}</p>
            )}
            {inspect.hasPythonHandler && (
              <div className="nm-inspect-warning" role="alert">
                <div className="nm-inspect-warning-head">
                  <ShieldAlert size={15} />
                  <strong>{t("包含本地 Python 脚本代码 — 请确认来源可信后再安装")}</strong>
                </div>
                {pythonEntries.length > 0 && (
                  <Disclosure label={t("查看 Python 处理器源码 ({count})", { count: pythonEntries.length })}>
                    <div className="nm-inspect-code-list">
                      {pythonEntries.map(([slug, src]) => (
                        <div key={slug}>
                          <code>handlers/{slug}.py</code>
                          <pre className="nm-inspect-code">{src}</pre>
                        </div>
                      ))}
                    </div>
                  </Disclosure>
                )}
              </div>
            )}
            {!!inspect.dependencies?.length && (
              <section>
                <h3>{t("所需依赖")}</h3>
                {inspect.dependencies.map((dep) => (
                  <div key={dep}>
                    <code>{dep}</code>{!NODE_SPEC_MAP[dep] && <small> · {t("尚未安装")}</small>}
                  </div>
                ))}
              </section>
            )}
          </div>
        </Modal>
        );
      })()}

      {pendingRemove && (
        <Modal
          visible
          alignCenter
          title={t("卸载「{name}」", { name: translatePkgText(pendingRemove.name) })}
          className="workbench-modal"
          okText={t("确认卸载")}
          confirmLoading={busy}
          onOk={() => void handleConfirmRemove()}
          onCancel={() => { if (!busy) setPendingRemove(null); }}
        >
          <p>{t("将移除此自定义节点包的本地安装文件。已保存流程中若包含该节点，会在缺失列表提示重新安装。")}</p>
        </Modal>
      )}

      {wizardOpen && (
        <CustomNodeWizardModal
          initialBundle={editingBundle}
          onClose={() => {
            setWizardOpen(false);
            setEditingBundle(null);
          }}
          onInstalled={(result) => {
            setWizardOpen(false);
            setEditingBundle(null);
            void (async () => {
              const fresh = await fetchNodeManagerPackages();
              const installedPkg = fresh.packages?.find((p) => p.id === result.packageId);
              const needsSetup = Boolean(installedPkg && (installedPkg.status === "needs_config" || installedPkg.status === "config_invalid"));
              setNoticeMsg(
                t("已安装自定义节点包「{name}」v{version}", {
                  name: installedPkg ? translatePkgText(installedPkg.name) : result.packageId,
                  version: result.version,
                }),
              );
              if (filter === "community") setFilter("all");
              selectPackage(result.packageId, {
                nodeType: result.nodeTypes[0],
                drawerOpen: true,
                drawerTab: needsSetup ? "config" : "nodes",
              });
            })();
          }}
        />
      )}
    </Modal>
  );
}
