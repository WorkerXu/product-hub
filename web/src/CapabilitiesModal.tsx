import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Input, InputNumber, Switch } from "@arco-design/web-react";
import {
  AlertCircle,
  BrainCircuit,
  Check,
  CheckCircle2,
  Database,
  DatabaseZap,
  Eye,
  EyeOff,
  FolderOpen,
  Globe,
  KeyRound,
  Loader2,
  Lock,
  Plus,
  RefreshCw,
  ScanText,
  Send,
  ShieldCheck,
  SlidersHorizontal,
  Trash2,
  Wifi,
  X,
  XCircle,
} from "lucide-react";
import { StudioButton } from "@/components/ui/StudioButton";
import { StudioSelect } from "@/components/ui/StudioSelect";
import {
  createCloakProfile,
  deleteCloakProfile,
  deleteConfigProfile,
  fetchCloakProfiles,
  fetchNodeManagerPackages,
  resetCloakProfileSeed,
  saveConfigProfile,
  setNodeEnabled,
  setPackageEnabled,
  testConfigProfile,
  useNodeCatalog,
  type CloakProfileRecord,
} from "@/engine/nodePackages";
import { t, translateRuntimeMessage } from "@/i18n";
import type { ConfigFieldSpec, ConfigProfileDetail, ConfigSchemaSpec, NodePackageMeta } from "@/protocol/types";
import { SecretProfilesPanel } from "./SecretProfilesPanel";

export type CapabilitiesModalTab = "secrets" | "capabilities";

interface CapabilityTargetItem {
  targetId: string;
  title: string;
  sdkHint: string;
  packageId: string;
  nodeType: string | null;
  status: string;
  enabled: boolean;
  schema: ConfigSchemaSpec;
  profiles: ConfigProfileDetail[];
  Icon: typeof Database;
}

const CAPABILITY_META: Record<string, { title: string; sdkHint: string; Icon: typeof Database; order: number }> = {
  "io.database": { title: "数据库", sdkHint: "ctx.db", Icon: Database, order: 1 },
  "ai.llm": { title: "大模型服务", sdkHint: "ctx.llm", Icon: BrainCircuit, order: 2 },
  "doc.ocr": { title: "文档 OCR", sdkHint: "ctx.ocr", Icon: ScanText, order: 3 },
  "builtin.cache": { title: "缓存与去重", sdkHint: "ctx.kv · ctx.dedupe", Icon: DatabaseZap, order: 4 },
  "io.file": { title: "本地目录文件", sdkHint: "ctx.file", Icon: FolderOpen, order: 5 },
  "net.notify": { title: "消息通知", sdkHint: "net.notify", Icon: Send, order: 6 },
  "net.http_request": { title: "HTTP 预设", sdkHint: "ctx.http", Icon: Globe, order: 7 },
  "builtin.cloakbrowser": { title: "CloakBrowser 指纹", sdkHint: "cloakbrowser", Icon: ShieldCheck, order: 8 },
};

const STATUS_TEXT: Record<string, { label: string; tone: string }> = {
  available: { label: "可用", tone: "success" },
  partial: { label: "部分待配置", tone: "warning" },
  needs_config: { label: "待配置", tone: "warning" },
  config_invalid: { label: "配置异常", tone: "danger" },
  disabled: { label: "已停用", tone: "neutral" },
  engine_missing: { label: "未安装引擎", tone: "neutral" },
};

function isFieldVisible(field: ConfigFieldSpec, values: Record<string, unknown>) {
  if (!field.showWhen) return true;
  return Object.entries(field.showWhen).every(([k, allowed]) =>
    allowed.map(String).includes(String(values[k] ?? "")),
  );
}

function defaultFormValues(schema: ConfigSchemaSpec) {
  const out: Record<string, unknown> = {};
  for (const field of schema.fields) {
    if (field.default !== undefined) out[field.key] = JSON.parse(JSON.stringify(field.default));
    else if (field.kind === "boolean") out[field.key] = false;
    else if (field.kind === "kv") out[field.key] = [];
    else out[field.key] = "";
  }
  return out;
}

function KvEditor({
  value,
  onChange,
}: {
  value: Array<{ key: string; value: string }>;
  onChange: (next: Array<{ key: string; value: string }>) => void;
}) {
  const rows = Array.isArray(value) ? value : [];
  return (
    <div className="cf-kv-table">
      {rows.map((row, idx) => (
        <div key={idx} className="cf-kv-row">
          <Input
            size="small"
            value={row.key ?? ""}
            placeholder="参数名"
            onChange={(val) => onChange(rows.map((r, i) => (i === idx ? { ...r, key: val } : r)))}
          />
          <Input
            size="small"
            value={row.value ?? ""}
            placeholder="参数值"
            onChange={(val) => onChange(rows.map((r, i) => (i === idx ? { ...r, value: val } : r)))}
          />
          <StudioButton
            type="button"
            className="studio-icon-button !w-8 !h-8"
            aria-label="删除行"
            onClick={() => onChange(rows.filter((_, i) => i !== idx))}
          >
            <Trash2 size={13} />
          </StudioButton>
        </div>
      ))}
      <StudioButton
        type="button"
        className="studio-button !min-h-7 !px-2.5 self-start"
        onClick={() => onChange([...rows, { key: "", value: "" }])}
      >
        <Plus size={12} />
        <span>添加键值</span>
      </StudioButton>
    </div>
  );
}

function CloakVaultSection({
  actuatorOnline,
  onNotice,
  onError,
}: {
  actuatorOnline: boolean;
  onNotice: (msg: string) => void;
  onError: (msg: string) => void;
}) {
  const [profiles, setProfiles] = useState<CloakProfileRecord[]>([]);
  const [loading, setLoading] = useState(false);
  const [busySlug, setBusySlug] = useState<string | null>(null);
  const [newName, setNewName] = useState("");
  const [newNote, setNewNote] = useState("");
  const [creating, setCreating] = useState(false);

  const loadProfiles = useCallback(async (signal?: AbortSignal) => {
    if (!actuatorOnline) return;
    setLoading(true);
    try {
      const res = await fetchCloakProfiles(signal);
      if (!signal?.aborted) setProfiles(res.profiles ?? []);
    } catch (err) {
      if (!signal?.aborted) onError(err instanceof Error ? translateRuntimeMessage(err.message) : "无法读取指纹档案库。");
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, [actuatorOnline, onError]);

  useEffect(() => {
    const ctrl = new AbortController();
    void loadProfiles(ctrl.signal);
    return () => ctrl.abort();
  }, [loadProfiles]);

  const handleCreate = async () => {
    const clean = newName.trim();
    if (!clean) {
      onError("请填写档案名。");
      return;
    }
    setCreating(true);
    onError("");
    try {
      const res = await createCloakProfile({ name: clean, platform: "inherit", note: newNote.trim() });
      setProfiles(res.profiles ?? []);
      setNewName("");
      setNewNote("");
      onNotice(`已创建指纹档案「${res.profile.name}」(#${res.profile.seed})`);
    } catch (err) {
      onError(err instanceof Error ? translateRuntimeMessage(err.message) : "创建档案失败。");
    } finally {
      setCreating(false);
    }
  };

  return (
    <div className="cf-vault-box">
      <div className="flex items-center justify-between gap-2 mb-2">
        <strong className="text-[13px]">指纹档案库 ({profiles.length})</strong>
      </div>
      <div className="cf-form-grid-2 mb-2">
        <Input size="small" value={newName} placeholder="新档案名" onChange={setNewName} />
        <div className="flex items-center gap-2">
          <Input size="small" value={newNote} placeholder="备注（可选）" onChange={setNewNote} />
          <StudioButton type="button" className="studio-button primary-button shrink-0" disabled={!actuatorOnline || creating} onClick={() => void handleCreate()}>
            {creating ? <Loader2 size={12} className="animate-spin" /> : <Plus size={12} />}
            <span>新建</span>
          </StudioButton>
        </div>
      </div>
      {loading && profiles.length === 0 ? (
        <p className="cf-meta-text">读取档案中…</p>
      ) : profiles.length === 0 ? (
        <p className="cf-meta-text">暂无命名指纹档案。</p>
      ) : (
        <div className="space-y-1.5">
          {profiles.map((prof) => (
            <div key={prof.slug} className="cf-vault-row">
              <div className="min-w-0 flex items-center gap-2 flex-wrap">
                <strong className="truncate">{prof.name}</strong>
                <code className="cf-chip-muted">#{prof.seed}</code>
                {prof.locked && <span className="cf-chip-muted"><Lock size={10} /> 运行中</span>}
              </div>
              <div className="flex items-center gap-1.5 shrink-0">
                <StudioButton
                  type="button"
                  className="studio-button !min-h-7 !px-2"
                  disabled={!actuatorOnline || Boolean(prof.locked) || busySlug === prof.slug}
                  onClick={async () => {
                    setBusySlug(prof.slug);
                    try {
                      const res = await resetCloakProfileSeed(prof.slug);
                      setProfiles(res.profiles ?? []);
                      onNotice(`已重置「${prof.name}」种子 #${res.profile.seed}`);
                    } catch (err) {
                      onError(err instanceof Error ? translateRuntimeMessage(err.message) : "重置失败");
                    } finally {
                      setBusySlug(null);
                    }
                  }}
                >
                  <RefreshCw size={11} />
                  <span>重置种子</span>
                </StudioButton>
                <StudioButton
                  type="button"
                  className="studio-icon-button !w-7 !h-7 hover:!text-[var(--danger)]"
                  disabled={!actuatorOnline || Boolean(prof.locked) || busySlug === prof.slug}
                  aria-label={`删除档案 ${prof.name}`}
                  onClick={async () => {
                    setBusySlug(prof.slug);
                    try {
                      const res = await deleteCloakProfile(prof.slug);
                      setProfiles(res.profiles ?? []);
                      onNotice(`已删除档案「${prof.name}」`);
                    } catch (err) {
                      onError(err instanceof Error ? translateRuntimeMessage(err.message) : "删除失败");
                    } finally {
                      setBusySlug(null);
                    }
                  }}
                >
                  <Trash2 size={12} />
                </StudioButton>
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

export function CapabilitiesModal({
  visible,
  initialTab = "secrets",
  actuatorOnline = true,
  onClose,
  onSecretsChanged,
}: {
  visible: boolean;
  initialTab?: CapabilitiesModalTab;
  actuatorOnline?: boolean;
  onClose: () => void;
  onSecretsChanged?: () => void;
}) {
  const catalog = useNodeCatalog();
  const [activeTab, setActiveTab] = useState<CapabilitiesModalTab>(initialTab);
  const [selectedTargetId, setSelectedTargetId] = useState<string>("io.database");

  const [activeProfileId, setActiveProfileId] = useState<string>("new");
  const [profileName, setProfileName] = useState("默认配置");
  const [profileDefault, setProfileDefault] = useState(true);
  const [formValues, setFormValues] = useState<Record<string, any>>({});
  const [clearSecrets, setClearSecrets] = useState<string[]>([]);
  const [revealedSecrets, setRevealedSecrets] = useState<Record<string, boolean>>({});
  const [busy, setBusy] = useState(false);
  const [errorMsg, setErrorMsg] = useState("");
  const [noticeMsg, setNoticeMsg] = useState("");
  const [testOutcome, setTestOutcome] = useState<{
    ok: boolean;
    status: "ok" | "error";
    detail: string;
    error?: string | null;
    latencyMs?: number;
  } | null>(null);

  const syncedKeyRef = useRef<string | null>(null);
  const activeProfileIdRef = useRef(activeProfileId);
  activeProfileIdRef.current = activeProfileId;

  useEffect(() => {
    if (visible) setActiveTab(initialTab);
  }, [visible, initialTab]);

  useEffect(() => {
    if (!visible || !actuatorOnline) return;
    const ctrl = new AbortController();
    void fetchNodeManagerPackages(ctrl.signal).catch((err) => {
      if (!ctrl.signal.aborted) {
        setErrorMsg(err instanceof Error ? translateRuntimeMessage(err.message) : "无法读取平台能力配置。");
      }
    });
    return () => ctrl.abort();
  }, [visible, actuatorOnline]);

  useEffect(() => {
    if (!visible) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [visible, onClose]);

  const capabilityTargets = useMemo<CapabilityTargetItem[]>(() => {
    const packages: NodePackageMeta[] = catalog?.packages ?? [];
    const items: CapabilityTargetItem[] = [];
    const seen = new Set<string>();

    for (const pkg of packages) {
      // Strictly exclude legacy visual drag-and-drop core package and custom visual .gfn packages
      if (pkg.id === "builtin.core" || pkg.source === "local_custom" || pkg.source === "registry") continue;

      if (pkg.configTargetId && pkg.configSchema && CAPABILITY_META[pkg.configTargetId] && !seen.has(pkg.configTargetId)) {
        seen.add(pkg.configTargetId);
        const meta = CAPABILITY_META[pkg.configTargetId];
        items.push({
          targetId: pkg.configTargetId,
          title: meta.title,
          sdkHint: meta.sdkHint,
          packageId: pkg.id,
          nodeType: null,
          status: pkg.status,
          enabled: pkg.enabled,
          schema: pkg.configSchema,
          profiles: pkg.profiles ?? [],
          Icon: meta.Icon,
        });
      }

      for (const nt of pkg.nodeTypes) {
        const nc = pkg.nodeConfigs?.[nt];
        const tid = nc?.configTargetId;
        if (!tid || !nc?.configSchema || !CAPABILITY_META[tid] || seen.has(tid)) continue;
        seen.add(tid);
        const meta = CAPABILITY_META[tid];
        items.push({
          targetId: tid,
          title: meta.title,
          sdkHint: meta.sdkHint,
          packageId: pkg.id,
          nodeType: nt,
          status: nc.availability?.status ?? pkg.status,
          enabled: Boolean(nc.availability?.enabled ?? pkg.enabled),
          schema: nc.configSchema,
          profiles: nc.profiles ?? [],
          Icon: meta.Icon,
        });
      }
    }

    items.sort((a, b) => (CAPABILITY_META[a.targetId]?.order ?? 99) - (CAPABILITY_META[b.targetId]?.order ?? 99));
    return items;
  }, [catalog]);

  const activeTarget = useMemo(
    () => capabilityTargets.find((c) => c.targetId === selectedTargetId) ?? capabilityTargets[0] ?? null,
    [capabilityTargets, selectedTargetId],
  );

  const hydrateProfile = useCallback(
    (target: CapabilityTargetItem, prof: ConfigProfileDetail, preserveTest = false) => {
      syncedKeyRef.current = `${target.targetId}::${prof.id}`;
      activeProfileIdRef.current = prof.id;
      setActiveProfileId(prof.id);
      setProfileName(prof.name);
      setProfileDefault(prof.isDefault);
      setFormValues({ ...defaultFormValues(target.schema), ...prof.values });
      setClearSecrets([]);
      if (!preserveTest) {
        setTestOutcome(
          prof.lastTestStatus
            ? {
                ok: prof.lastTestStatus === "ok",
                status: prof.lastTestStatus,
                detail: prof.lastTestStatus === "ok" ? "上次连通测试通过" : "",
                error: prof.lastTestError,
              }
            : null,
        );
      }
    },
    [],
  );

  const hydrateBlank = useCallback((target: CapabilityTargetItem) => {
    syncedKeyRef.current = `${target.targetId}::new`;
    activeProfileIdRef.current = "new";
    setActiveProfileId("new");
    setProfileName("默认配置");
    setProfileDefault(target.profiles.length === 0);
    setFormValues(defaultFormValues(target.schema));
    setClearSecrets([]);
    setTestOutcome(null);
  }, []);

  useEffect(() => {
    if (!visible || activeTab !== "capabilities" || !activeTarget) {
      syncedKeyRef.current = null;
      return;
    }
    const prevTarget = syncedKeyRef.current?.split("::")[0] ?? null;
    const switched = prevTarget !== activeTarget.targetId;
    const currentId = activeProfileIdRef.current;

    if (!switched) {
      if (currentId === "__creating__") return;
      if (currentId === "new" && activeTarget.profiles.length === 0) return;
      if (currentId !== "new" && activeTarget.profiles.some((p) => p.id === currentId)) return;
    }

    const fallback = activeTarget.profiles.find((p) => p.id === currentId)
      ?? activeTarget.profiles.find((p) => p.isDefault)
      ?? activeTarget.profiles[0];
    if (fallback) {
      hydrateProfile(activeTarget, fallback);
    } else {
      hydrateBlank(activeTarget);
    }
  }, [visible, activeTab, activeTarget, hydrateProfile, hydrateBlank]);

  if (!visible) return null;

  const activeEditedProfile = activeTarget?.profiles.find((p) => p.id === activeProfileId) ?? null;

  const handleToggleCapability = async (target: CapabilityTargetItem, nextEnabled: boolean) => {
    setBusy(true);
    setErrorMsg("");
    setNoticeMsg("");
    try {
      if (target.nodeType) {
        await setNodeEnabled(target.nodeType, nextEnabled);
      } else {
        await setPackageEnabled(target.packageId, nextEnabled);
      }
      setNoticeMsg(`${target.title} 已${nextEnabled ? "启用" : "停用"}`);
    } catch (err) {
      setErrorMsg(err instanceof Error ? translateRuntimeMessage(err.message) : "状态切换失败");
    } finally {
      setBusy(false);
    }
  };

  const handleTest = async () => {
    if (!activeTarget) return;
    setBusy(true);
    setErrorMsg("");
    setNoticeMsg("");
    try {
      const pid = activeProfileId === "__creating__" || activeProfileId === "new" ? null : activeProfileId;
      const res = await testConfigProfile(activeTarget.targetId, formValues, pid);
      setTestOutcome(res);
    } catch (err) {
      setTestOutcome({
        ok: false,
        status: "error",
        detail: "",
        error: err instanceof Error ? translateRuntimeMessage(err.message) : "连接测试失败",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleSave = async (enableAfterSave: boolean) => {
    if (!activeTarget) return;
    setBusy(true);
    setErrorMsg("");
    setNoticeMsg("");
    try {
      const pid = activeProfileId === "__creating__" ? "new" : (activeProfileId || "new");
      const res = await saveConfigProfile(activeTarget.targetId, pid, {
        name: profileName.trim() || "默认配置",
        values: formValues,
        isDefault: profileDefault,
        enableAfterSave,
        clearSecrets,
        testResult: testOutcome ? { status: testOutcome.status, error: testOutcome.error } : null,
      });
      hydrateProfile(activeTarget, res.profile, Boolean(testOutcome));
      setNoticeMsg(enableAfterSave ? `已保存「${res.profile.name}」并启用` : `已保存「${res.profile.name}」`);
    } catch (err) {
      setErrorMsg(err instanceof Error ? translateRuntimeMessage(err.message) : "保存配置失败");
    } finally {
      setBusy(false);
    }
  };

  const handleDeleteProfile = async () => {
    if (!activeTarget || !activeProfileId || activeProfileId === "new" || activeProfileId === "__creating__") return;
    setBusy(true);
    setErrorMsg("");
    setNoticeMsg("");
    try {
      await deleteConfigProfile(activeTarget.targetId, activeProfileId);
      syncedKeyRef.current = null;
      activeProfileIdRef.current = "new";
      setActiveProfileId("new");
      setNoticeMsg("已删除配置方案");
    } catch (err) {
      setErrorMsg(err instanceof Error ? translateRuntimeMessage(err.message) : "删除配置失败");
    } finally {
      setBusy(false);
    }
  };

  return createPortal(
    <div
      className="cf-portal-backdrop"
      role="presentation"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="cf-portal-modal cf-portal-modal-xl" role="dialog" aria-modal="true" aria-label="能力与凭据">
        <header className="cf-portal-header">
          <div className="cf-portal-title">
            <span className="cf-portal-icon"><SlidersHorizontal size={17} /></span>
            <h2>能力与凭据</h2>
            <div className="cf-seg-tabs" role="tablist" aria-label="能力与凭据切换">
              <button
                type="button"
                role="tab"
                aria-selected={activeTab === "secrets"}
                className="cf-seg-tab"
                data-active={activeTab === "secrets"}
                onClick={() => setActiveTab("secrets")}
              >
                <KeyRound size={13} />
                <span>API 凭据</span>
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={activeTab === "capabilities"}
                className="cf-seg-tab"
                data-active={activeTab === "capabilities"}
                onClick={() => setActiveTab("capabilities")}
              >
                <Database size={13} />
                <span>平台能力</span>
              </button>
            </div>
          </div>
          <StudioButton type="button" className="studio-icon-button" aria-label="关闭能力与凭据" onClick={onClose}>
            <X size={16} />
          </StudioButton>
        </header>

        <div className="cf-portal-body">
          {activeTab === "secrets" ? (
            <SecretProfilesPanel onChanged={onSecretsChanged} />
          ) : (
            <div className="cf-split-pane">
              <aside className="cf-split-sidebar" aria-label="平台能力列表">
                <div className="cf-split-sidebar-head">
                  <span className="cf-section-label">内置托管能力 ({capabilityTargets.length})</span>
                </div>
                <div className="cf-split-list">
                  {capabilityTargets.length === 0 ? (
                    <div className="cf-inline-state" role="status">
                      <Loader2 size={14} className="animate-spin" />
                      <span>正在加载能力配置…</span>
                    </div>
                  ) : (
                    capabilityTargets.map((item) => {
                      const st = STATUS_TEXT[item.status] ?? { label: item.status, tone: "neutral" };
                      const Icon = item.Icon;
                      return (
                        <button
                          key={item.targetId}
                          type="button"
                          className="cf-list-item"
                          data-active={activeTarget?.targetId === item.targetId}
                          onClick={() => {
                            setSelectedTargetId(item.targetId);
                            setErrorMsg("");
                            setNoticeMsg("");
                          }}
                        >
                          <div className="cf-list-item-top">
                            <span className="inline-flex items-center gap-1.5 min-w-0">
                              <Icon size={14} className="shrink-0 text-[var(--accent-ink)]" />
                              <strong className="truncate">{item.title}</strong>
                            </span>
                            <span className={`desktop-badge desktop-badge-${st.tone}`}>{st.label}</span>
                          </div>
                          <div className="cf-list-item-meta">
                            <code>{item.sdkHint}</code>
                            <span>{item.profiles.length} 套方案</span>
                          </div>
                        </button>
                      );
                    })
                  )}
                </div>
              </aside>

              <section className="cf-split-editor" aria-label="能力方案配置">
                {!activeTarget ? (
                  <div className="cf-inline-empty">请选择左侧能力进行配置。</div>
                ) : (
                  <>
                    <div className="cf-editor-head">
                      <div className="min-w-0">
                        <div className="flex items-center gap-2 flex-wrap">
                          <h3>{activeTarget.title}</h3>
                          <code className="cf-usage-code">{activeTarget.sdkHint}</code>
                        </div>
                      </div>
                      <div className="flex items-center gap-3 shrink-0">
                        <label className="inline-flex items-center gap-1.5 text-xs text-[var(--muted)]">
                          <span>启用</span>
                          <Switch
                            size="small"
                            disabled={!actuatorOnline || busy || activeTarget.status === "engine_missing"}
                            checked={activeTarget.enabled}
                            onChange={(val) => void handleToggleCapability(activeTarget, val)}
                          />
                        </label>
                      </div>
                    </div>

                    {(errorMsg || noticeMsg) && (
                      <div className={`cf-alert-bar ${errorMsg ? "is-error" : "is-success"}`} role="status">
                        {errorMsg ? <AlertCircle size={14} /> : <CheckCircle2 size={14} />}
                        <span>{errorMsg || noticeMsg}</span>
                      </div>
                    )}

                    <div className="cf-form-scroll">
                      <div className="cf-profile-pills">
                        {activeTarget.profiles.map((prof) => (
                          <StudioButton
                            key={prof.id}
                            type="button"
                            className={`studio-button !min-h-7 !px-2.5 ${activeProfileId === prof.id ? "primary-button" : ""}`}
                            onClick={() => hydrateProfile(activeTarget, prof)}
                          >
                            {prof.isDefault && <Check size={11} />}
                            <span>{prof.name}</span>
                          </StudioButton>
                        ))}
                        <StudioButton
                          type="button"
                          className={`studio-button !min-h-7 !px-2.5 ${activeProfileId === "__creating__" || activeProfileId === "new" ? "primary-button" : ""}`}
                          onClick={() => {
                            const idx = activeTarget.profiles.length + 1;
                            syncedKeyRef.current = `${activeTarget.targetId}::__creating__`;
                            activeProfileIdRef.current = "__creating__";
                            setActiveProfileId("__creating__");
                            setProfileName(`配置方案 ${idx}`);
                            setProfileDefault(activeTarget.profiles.length === 0);
                            setFormValues(defaultFormValues(activeTarget.schema));
                            setClearSecrets([]);
                            setTestOutcome(null);
                          }}
                        >
                          <Plus size={12} />
                          <span>新建方案</span>
                        </StudioButton>
                      </div>

                      <div className="cf-form-grid-2 mt-3">
                        <div className="cf-field">
                          <label>方案名称 *</label>
                          <Input size="small" value={profileName} onChange={setProfileName} placeholder="如：生产 MySQL" />
                        </div>
                        <div className="cf-field cf-field-switch">
                          <label>设为默认方案</label>
                          <Switch size="small" checked={profileDefault} onChange={setProfileDefault} />
                        </div>
                      </div>

                      <div className="space-y-3 mt-3">
                        {activeTarget.schema.fields.map((field) => {
                          if (!isFieldVisible(field, formValues)) return null;
                          const val = formValues[field.key];
                          const isSecret = field.kind === "secret";
                          const hasSavedSecret = Boolean(
                            activeEditedProfile?.configuredSecrets?.includes(field.key)
                            && !clearSecrets.includes(field.key),
                          );
                          const maskedSecret = activeEditedProfile?.maskedSecrets?.[field.key];
                          const fieldPlaceholder = field.placeholder ? t(field.placeholder) : undefined;
                          return (
                            <div key={field.key} className="cf-field">
                              <div className="flex items-center justify-between gap-2">
                                <label>
                                  {t(field.label)}
                                  {field.required && <span className="text-[var(--danger)]"> *</span>}
                                </label>
                                {isSecret && hasSavedSecret && (
                                  <button
                                    type="button"
                                    className="cf-link-btn"
                                    onClick={() => {
                                      setClearSecrets((prev) => [...prev, field.key]);
                                      setFormValues((prev) => ({ ...prev, [field.key]: "" }));
                                    }}
                                  >
                                    清除已存密钥
                                  </button>
                                )}
                              </div>

                              {field.kind === "select" && (
                                <StudioSelect
                                  size="small"
                                  className="w-full"
                                  value={String(val ?? field.default ?? "")}
                                  options={(field.options ?? []).map((opt) =>
                                    typeof opt === "string"
                                      ? { label: t(opt), value: opt }
                                      : {
                                          ...opt,
                                          value: typeof opt.value === "boolean" ? String(opt.value) : opt.value,
                                          label: t(String(opt.label)),
                                        },
                                  )}
                                  onChange={(nextVal) => setFormValues((prev) => ({ ...prev, [field.key]: nextVal }))}
                                />
                              )}

                              {field.kind === "boolean" && (
                                <div className="flex items-center gap-2">
                                  <Switch
                                    size="small"
                                    checked={Boolean(val)}
                                    onChange={(checked) => setFormValues((prev) => ({ ...prev, [field.key]: checked }))}
                                  />
                                  <span className="cf-meta-text">{val ? "已开启" : "未开启"}</span>
                                </div>
                              )}

                              {field.kind === "number" && (
                                <InputNumber
                                  size="small"
                                  className="w-full"
                                  value={val === "" || val == null ? undefined : Number(val)}
                                  onChange={(nextNum) => setFormValues((prev) => ({ ...prev, [field.key]: nextNum ?? 0 }))}
                                />
                              )}

                              {(field.kind === "string" || field.kind === "json") && (
                                field.kind === "json" ? (
                                  <textarea
                                    rows={3}
                                    className="desktop-field-input font-mono !h-auto py-2"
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
                                <div className="cf-secret-input-wrap">
                                  <input
                                    type={revealedSecrets[field.key] ? "text" : "password"}
                                    className="desktop-field-input font-mono"
                                    value={String(val ?? "")}
                                    placeholder={
                                      hasSavedSecret
                                        ? `已加密保存 (${maskedSecret || "••••"})，留空不变`
                                        : (fieldPlaceholder || "输入密钥并加密保存")
                                    }
                                    onChange={(e) => {
                                      const nextSecret = e.target.value;
                                      setFormValues((prev) => ({ ...prev, [field.key]: nextSecret }));
                                      setClearSecrets((prev) => prev.filter((k) => k !== field.key));
                                    }}
                                  />
                                  <StudioButton
                                    type="button"
                                    className="studio-icon-button !w-7 !h-7"
                                    aria-label="显示/隐藏密钥"
                                    onClick={() => setRevealedSecrets((p) => ({ ...p, [field.key]: !p[field.key] }))}
                                  >
                                    {revealedSecrets[field.key] ? <EyeOff size={13} /> : <Eye size={13} />}
                                  </StudioButton>
                                </div>
                              )}

                              {field.kind === "kv" && (
                                <KvEditor
                                  value={Array.isArray(val) ? val : []}
                                  onChange={(nextKv) => setFormValues((prev) => ({ ...prev, [field.key]: nextKv }))}
                                />
                              )}
                            </div>
                          );
                        })}
                      </div>

                      {testOutcome && (
                        <div className={`cf-alert-bar mt-3 ${testOutcome.ok ? "is-success" : "is-error"}`} role="status">
                          {testOutcome.ok ? <CheckCircle2 size={14} /> : <XCircle size={14} />}
                          <span>{testOutcome.ok ? (testOutcome.detail || "连通测试通过") : (testOutcome.error || "连接测试失败")}</span>
                        </div>
                      )}

                      <div className="cf-cap-footer-actions">
                        <div className="flex items-center gap-2 flex-wrap">
                          {activeTarget.schema.testable && (
                            <StudioButton
                              type="button"
                              className="studio-button"
                              disabled={busy || !actuatorOnline}
                              onClick={() => void handleTest()}
                            >
                              {busy ? <Loader2 size={13} className="animate-spin" /> : <Wifi size={13} />}
                              <span>测试连接</span>
                            </StudioButton>
                          )}
                          {activeEditedProfile && (
                            <StudioButton
                              type="button"
                              className="studio-button !text-[var(--danger)]"
                              disabled={busy || !actuatorOnline}
                              onClick={() => void handleDeleteProfile()}
                            >
                              <Trash2 size={13} />
                              <span>删除方案</span>
                            </StudioButton>
                          )}
                        </div>
                        <div className="flex items-center gap-2 flex-wrap">
                          <StudioButton
                            type="button"
                            className="studio-button"
                            disabled={busy || !actuatorOnline}
                            onClick={() => void handleSave(false)}
                          >
                            <span>仅保存</span>
                          </StudioButton>
                          <StudioButton
                            type="button"
                            className="studio-button primary-button"
                            disabled={busy || !actuatorOnline}
                            onClick={() => void handleSave(true)}
                          >
                            <span>保存并启用</span>
                          </StudioButton>
                        </div>
                      </div>

                      {activeTarget.targetId === "builtin.cloakbrowser" && (
                        <CloakVaultSection
                          actuatorOnline={actuatorOnline}
                          onNotice={(m) => { setErrorMsg(""); setNoticeMsg(m); }}
                          onError={(m) => { setNoticeMsg(""); setErrorMsg(m); }}
                        />
                      )}
                    </div>
                  </>
                )}
              </section>
            </div>
          )}
        </div>
      </div>
    </div>,
    document.body,
  );
}
