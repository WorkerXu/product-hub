import { useEffect, useMemo, useRef, useState } from "react";
import { Input, InputNumber, Modal, Switch } from "@arco-design/web-react";
import {
  Activity,
  Check,
  CheckCircle2,
  ClipboardPaste,
  Globe,
  Info,
  Loader2,
  Lock,
  PauseCircle,
  Pencil,
  Plus,
  RefreshCw,
  Search,
  Star,
  Trash2,
  Upload,
  Wifi,
  X,
  XCircle,
} from "lucide-react";
import { StudioButton } from "@/components/ui/StudioButton";
import { StudioSelect } from "@/components/ui/StudioSelect";
import { StudioPagination } from "@/components/ui/StudioPagination";
import { useI18n } from "@/i18n";
import { DesktopPageHeading } from "./DesktopPageHeading";
import type { OperationNotice } from "./DesktopNotice";
import {
  formatProxyGeo,
  parseSingleProxyLine,
  PROXY_PROTOCOL_OPTIONS,
  type DesktopProxyProfile,
  type ProxyProtocol,
  type ProxyTestResult,
} from "./proxyTypes";

interface ProxyFormDraft {
  id?: string;
  name: string;
  protocol: ProxyProtocol;
  host: string;
  port: number;
  username: string;
  password: string;
  clearPassword: boolean;
  hasExistingPassword: boolean;
  bypass: string;
  groupName: string;
  enabled: boolean;
  isDefault: boolean;
}

function emptyDraft(): ProxyFormDraft {
  return {
    name: "",
    protocol: "http",
    host: "",
    port: 7890,
    username: "",
    password: "",
    clearPassword: false,
    hasExistingPassword: false,
    bypass: "",
    groupName: "",
    enabled: true,
    isDefault: false,
  };
}

function draftFromProfile(item: DesktopProxyProfile): ProxyFormDraft {
  return {
    id: item.id,
    name: item.name,
    protocol: item.protocol,
    host: item.host,
    port: item.port,
    username: item.username,
    password: "",
    clearPassword: false,
    hasExistingPassword: item.hasPassword,
    bypass: item.bypass || "",
    groupName: item.groupName || "",
    enabled: item.enabled,
    isDefault: item.isDefault,
  };
}

function broadcastProxyUpdate() {
  window.dispatchEvent(new CustomEvent("geefox:proxies-updated"));
}

const PROXY_PAGE_SIZE = 20;

export function ProxyManagerView({
  proxies,
  onProxiesChange,
  onRefreshBootstrap,
  onNotice,
}: {
  proxies: DesktopProxyProfile[];
  onProxiesChange: (next: DesktopProxyProfile[]) => void;
  onRefreshBootstrap: () => Promise<boolean>;
  onNotice: (notice: OperationNotice) => void;
}) {
  const { t, formatDateTime, translateRuntimeMessage } = useI18n();
  const [query, setQuery] = useState("");
  const [protocolFilter, setProtocolFilter] = useState<string>("all");
  const [groupFilter, setGroupFilter] = useState<string>("all");
  const [statusFilter, setStatusFilter] = useState<string>("all");
  const [page, setPage] = useState(1);

  const [busyId, setBusyId] = useState<string | null>(null);
  const [testingAll, setTestingAll] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [selectedIds, setSelectedIds] = useState<Set<string>>(() => new Set());
  const [batchBusy, setBatchBusy] = useState<null | "test" | "enable" | "disable" | "delete">(null);
  const [pendingBulkDeleteIds, setPendingBulkDeleteIds] = useState<string[] | null>(null);
  const selectAllRef = useRef<HTMLInputElement>(null);

  // Single add / edit modal
  const [editorDraft, setEditorDraft] = useState<ProxyFormDraft | null>(null);
  const [quickPasteText, setQuickPasteText] = useState("");
  const [editorSaving, setEditorSaving] = useState(false);
  const [editorTesting, setEditorTesting] = useState(false);
  const [editorTestResult, setEditorTestResult] = useState<ProxyTestResult | null>(null);

  // Bulk import modal
  const [importOpen, setImportOpen] = useState(false);
  const [importProtocol, setImportProtocol] = useState<ProxyProtocol>("http");
  const [importGroup, setImportGroup] = useState("");
  const [importEnabled, setImportEnabled] = useState(true);
  const [importText, setImportText] = useState("");
  const [importBusy, setImportBusy] = useState(false);
  const [importErrors, setImportErrors] = useState<Array<{ line: number; text: string; error: string }>>([]);

  // Delete modal
  const [pendingDelete, setPendingDelete] = useState<DesktopProxyProfile | null>(null);
  const [deleting, setDeleting] = useState(false);

  const groups = useMemo(
    () => Array.from(new Set(proxies.map((p) => p.groupName).filter(Boolean))).sort(),
    [proxies],
  );

  const stats = useMemo(() => {
    const enabledCount = proxies.filter((p) => p.enabled).length;
    const healthyCount = proxies.filter((p) => p.lastTest?.ok === true).length;
    const latencies = proxies
      .filter((p) => p.lastTest?.ok && typeof p.lastTest.latencyMs === "number")
      .map((p) => p.lastTest!.latencyMs as number);
    const avgLatency = latencies.length > 0
      ? Math.round(latencies.reduce((acc, v) => acc + v, 0) / latencies.length)
      : null;
    return {
      total: proxies.length,
      enabled: enabledCount,
      healthy: healthyCount,
      avgLatency,
    };
  }, [proxies]);

  const filteredProxies = useMemo(() => {
    const q = query.trim().toLowerCase();
    return proxies.filter((p) => {
      if (protocolFilter !== "all" && p.protocol !== protocolFilter) return false;
      if (groupFilter !== "all" && (p.groupName || "") !== groupFilter) return false;
      if (statusFilter === "enabled" && !p.enabled) return false;
      if (statusFilter === "disabled" && p.enabled) return false;
      if (statusFilter === "ok" && p.lastTest?.ok !== true) return false;
      if (statusFilter === "error" && p.lastTest?.ok !== false) return false;
      if (q) {
        const hay = [
          p.name,
          p.host,
          String(p.port),
          p.protocol,
          p.groupName,
          p.lastTest?.ipv4 || "",
          p.lastTest?.ipv6 || "",
          p.lastTest?.countryCode || "",
          p.lastTest?.city || "",
        ].join(" ").toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }, [proxies, protocolFilter, groupFilter, statusFilter, query]);

  useEffect(() => {
    setPage(1);
  }, [query, protocolFilter, groupFilter, statusFilter]);

  const totalPages = Math.max(1, Math.ceil(filteredProxies.length / PROXY_PAGE_SIZE));
  const visiblePage = Math.min(page, totalPages);
  const visibleProxies = filteredProxies.slice((visiblePage - 1) * PROXY_PAGE_SIZE, visiblePage * PROXY_PAGE_SIZE);

  useEffect(() => {
    const validIds = new Set(proxies.map((p) => p.id));
    setSelectedIds((prev) => {
      let changed = false;
      const next = new Set<string>();
      for (const id of prev) {
        if (validIds.has(id)) next.add(id);
        else changed = true;
      }
      return changed ? next : prev;
    });
  }, [proxies]);

  const pageIds = useMemo(() => visibleProxies.map((p) => p.id), [visibleProxies]);
  const allPageSelected = pageIds.length > 0 && pageIds.every((id) => selectedIds.has(id));
  const somePageSelected = pageIds.some((id) => selectedIds.has(id)) && !allPageSelected;

  useEffect(() => {
    if (selectAllRef.current) {
      selectAllRef.current.indeterminate = somePageSelected;
    }
  }, [somePageSelected]);

  const toggleSelectAllPage = (checked: boolean) => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      for (const id of pageIds) {
        if (checked) next.add(id);
        else next.delete(id);
      }
      return next;
    });
  };

  const toggleSelectRow = (id: string, checked: boolean) => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (checked) next.add(id);
      else next.delete(id);
      return next;
    });
  };

  const refreshList = async () => {
    setRefreshing(true);
    try {
      const resp = await fetch("/api/actuator/desktop/proxies", { cache: "no-store" });
      if (!resp.ok) throw new Error(t("获取代理列表失败"));
      const data = await resp.json();
      if (Array.isArray(data?.proxies)) {
        onProxiesChange(data.proxies);
      }
      await onRefreshBootstrap();
    } catch (err) {
      onNotice({ state: "error", title: t("刷新代理列表失败"), detail: err instanceof Error ? translateRuntimeMessage(err.message) : undefined });
    } finally {
      setRefreshing(false);
    }
  };

  const openCreateModal = () => {
    setQuickPasteText("");
    setEditorTestResult(null);
    setEditorDraft(emptyDraft());
  };

  const openEditModal = (item: DesktopProxyProfile) => {
    setQuickPasteText("");
    setEditorTestResult(item.lastTest ?? null);
    setEditorDraft(draftFromProfile(item));
  };

  const applyQuickPaste = (rawValue: string) => {
    if (!editorDraft) return;
    try {
      const parsed = parseSingleProxyLine(rawValue, editorDraft.protocol);
      setEditorDraft((prev) => prev ? {
        ...prev,
        name: prev.name.trim() ? prev.name : (parsed.name || `${parsed.host}:${parsed.port}`),
        protocol: parsed.protocol,
        host: parsed.host,
        port: parsed.port,
        username: parsed.username,
        password: parsed.password,
        clearPassword: false,
      } : prev);
      setEditorTestResult(null);
      onNotice({ state: "success", title: t("已解析代理地址并填充字段") });
    } catch (err) {
      onNotice({ state: "error", title: t("解析代理地址失败"), detail: err instanceof Error ? translateRuntimeMessage(err.message) : undefined });
    }
  };

  const handleTestDraft = async () => {
    if (!editorDraft || editorTesting) return;
    if (!editorDraft.host.trim() || !editorDraft.port) {
      onNotice({ state: "error", title: t("请先填写代理主机与端口") });
      return;
    }
    setEditorTesting(true);
    try {
      const resp = await fetch("/api/actuator/desktop/proxies/test", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          proxyId: editorDraft.id || null,
          protocol: editorDraft.protocol,
          host: editorDraft.host.trim(),
          port: Number(editorDraft.port),
          username: editorDraft.username.trim(),
          password: editorDraft.password || undefined,
          clearPassword: editorDraft.clearPassword,
        }),
      });
      const data = await resp.json().catch(() => null);
      if (!resp.ok) {
        throw new Error(typeof data?.detail === "string" && data.detail ? translateRuntimeMessage(data.detail) : t("测试代理失败"));
      }
      const res: ProxyTestResult = data.result;
      setEditorTestResult(res);
      onNotice(res.ok
        ? {
            state: "success",
            title: t("出口连通：{ip}").replace("{ip}", () => res.ipv4 || res.ipv6 || t("已连通")),
            detail: `${res.latencyMs ?? "—"} ms`,
          }
        : { state: "error", title: t("代理连通测试失败"), detail: res.error ? translateRuntimeMessage(res.error) : undefined });
    } catch (err) {
      onNotice({ state: "error", title: t("测试失败"), detail: err instanceof Error ? translateRuntimeMessage(err.message) : undefined });
    } finally {
      setEditorTesting(false);
    }
  };

  const handleSaveDraft = async () => {
    if (!editorDraft || editorSaving) return;
    if (!editorDraft.host.trim()) {
      onNotice({ state: "error", title: t("代理主机地址不能为空") });
      return;
    }
    if (!Number.isInteger(Number(editorDraft.port)) || Number(editorDraft.port) < 1 || Number(editorDraft.port) > 65535) {
      onNotice({ state: "error", title: t("代理端口必须在 1–65535 之间") });
      return;
    }
    setEditorSaving(true);
    try {
      const isEdit = Boolean(editorDraft.id);
      const url = isEdit
        ? `/api/actuator/desktop/proxies/${encodeURIComponent(editorDraft.id!)}`
        : "/api/actuator/desktop/proxies";
      const resp = await fetch(url, {
        method: isEdit ? "PUT" : "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          name: editorDraft.name.trim(),
          protocol: editorDraft.protocol,
          host: editorDraft.host.trim(),
          port: Number(editorDraft.port),
          username: editorDraft.username.trim(),
          password: editorDraft.password || undefined,
          clearPassword: editorDraft.clearPassword,
          bypass: editorDraft.bypass.trim(),
          groupName: editorDraft.groupName.trim(),
          enabled: editorDraft.enabled,
          isDefault: editorDraft.isDefault,
        }),
      });
      const data = await resp.json().catch(() => null);
      if (!resp.ok) {
        throw new Error(typeof data?.detail === "string" && data.detail ? translateRuntimeMessage(data.detail) : t("保存代理失败"));
      }
      if (Array.isArray(data?.proxies)) {
        onProxiesChange(data.proxies);
      }
      broadcastProxyUpdate();
      setEditorDraft(null);
      onNotice({ state: "success", title: isEdit ? t("代理配置已更新") : t("已新增代理配置") });
    } catch (err) {
      onNotice({ state: "error", title: t("保存代理失败"), detail: err instanceof Error ? translateRuntimeMessage(err.message) : undefined });
    } finally {
      setEditorSaving(false);
    }
  };

  const handleTestSaved = async (item: DesktopProxyProfile) => {
    setBusyId(item.id);
    try {
      const resp = await fetch(`/api/actuator/desktop/proxies/${encodeURIComponent(item.id)}/test`, {
        method: "POST",
      });
      const data = await resp.json().catch(() => null);
      if (!resp.ok) {
        throw new Error(typeof data?.detail === "string" && data.detail ? translateRuntimeMessage(data.detail) : t("测试代理失败"));
      }
      const updated: DesktopProxyProfile = data.proxy;
      const res: ProxyTestResult = data.result;
      onProxiesChange(proxies.map((p) => (p.id === updated.id ? updated : p)));
      broadcastProxyUpdate();
      onNotice(res.ok
        ? {
            state: "success",
            title: t("{name} 出口可用（{latency} ms）")
              .replace("{name}", () => item.name)
              .replace("{latency}", () => String(res.latencyMs ?? "—")),
            detail: [res.ipv4 || res.ipv6, formatProxyGeo(res)].filter((x) => x && x !== "—").join(" · "),
          }
        : {
            state: "error",
            title: t("{name} 测试失败").replace("{name}", () => item.name),
            detail: res.error ? translateRuntimeMessage(res.error) : undefined,
          });
    } catch (err) {
      onNotice({ state: "error", title: t("代理测试失败"), detail: err instanceof Error ? translateRuntimeMessage(err.message) : undefined });
    } finally {
      setBusyId(null);
    }
  };

  const handleTestAll = async () => {
    if (testingAll || proxies.length === 0) return;
    setTestingAll(true);
    try {
      const resp = await fetch("/api/actuator/desktop/proxies/test-all", { method: "POST" });
      const data = await resp.json().catch(() => null);
      if (!resp.ok) {
        throw new Error(typeof data?.detail === "string" && data.detail ? translateRuntimeMessage(data.detail) : t("批量测试失败"));
      }
      if (Array.isArray(data?.proxies)) {
        onProxiesChange(data.proxies);
        broadcastProxyUpdate();
        const okCount = data.proxies.filter((p: DesktopProxyProfile) => p.lastTest?.ok).length;
        onNotice({
          state: "success",
          title: t("全部测试完成：{ok} / {total} 条可用")
            .replace("{ok}", () => String(okCount))
            .replace("{total}", () => String(data.proxies.length)),
        });
      }
    } catch (err) {
      onNotice({ state: "error", title: t("批量测速失败"), detail: err instanceof Error ? translateRuntimeMessage(err.message) : undefined });
    } finally {
      setTestingAll(false);
    }
  };

  const handleToggleEnabled = async (item: DesktopProxyProfile, checked: boolean) => {
    setBusyId(item.id);
    try {
      const resp = await fetch(`/api/actuator/desktop/proxies/${encodeURIComponent(item.id)}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: checked }),
      });
      const data = await resp.json().catch(() => null);
      if (!resp.ok) {
        throw new Error(typeof data?.detail === "string" && data.detail ? translateRuntimeMessage(data.detail) : t("更新状态失败"));
      }
      if (Array.isArray(data?.proxies)) {
        onProxiesChange(data.proxies);
      }
      broadcastProxyUpdate();
    } catch (err) {
      onNotice({ state: "error", title: t("切换启用状态失败"), detail: err instanceof Error ? translateRuntimeMessage(err.message) : undefined });
    } finally {
      setBusyId(null);
    }
  };

  const handleSetDefault = async (item: DesktopProxyProfile) => {
    setBusyId(item.id);
    try {
      const resp = await fetch(`/api/actuator/desktop/proxies/${encodeURIComponent(item.id)}/default`, {
        method: "POST",
      });
      const data = await resp.json().catch(() => null);
      if (!resp.ok) {
        throw new Error(typeof data?.detail === "string" && data.detail ? translateRuntimeMessage(data.detail) : t("设置默认代理失败"));
      }
      if (Array.isArray(data?.proxies)) {
        onProxiesChange(data.proxies);
      }
      broadcastProxyUpdate();
      onNotice({ state: "success", title: t("已将「{name}」设为默认代理").replace("{name}", () => item.name) });
    } catch (err) {
      onNotice({ state: "error", title: t("设置默认代理失败"), detail: err instanceof Error ? translateRuntimeMessage(err.message) : undefined });
    } finally {
      setBusyId(null);
    }
  };

  const confirmDelete = async () => {
    if (!pendingDelete || deleting) return;
    setDeleting(true);
    try {
      const resp = await fetch(`/api/actuator/desktop/proxies/${encodeURIComponent(pendingDelete.id)}`, {
        method: "DELETE",
      });
      const data = await resp.json().catch(() => null);
      if (!resp.ok) {
        throw new Error(typeof data?.detail === "string" && data.detail ? translateRuntimeMessage(data.detail) : t("删除失败"));
      }
      if (Array.isArray(data?.proxies)) {
        onProxiesChange(data.proxies);
      }
      broadcastProxyUpdate();
      onNotice({ state: "success", title: t("已删除代理「{name}」").replace("{name}", () => pendingDelete.name) });
      setPendingDelete(null);
    } catch (err) {
      onNotice({ state: "error", title: t("删除代理失败"), detail: err instanceof Error ? translateRuntimeMessage(err.message) : undefined });
    } finally {
      setDeleting(false);
    }
  };

  const handleBatchTest = async () => {
    const ids = Array.from(selectedIds);
    if (ids.length === 0) {
      onNotice({ state: "warning", title: t("请先勾选要操作的代理") });
      return;
    }
    if (batchBusy || testingAll) return;
    setBatchBusy("test");
    try {
      const resp = await fetch("/api/actuator/desktop/proxies/batch/test", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ids }),
      });
      const data = await resp.json().catch(() => null);
      if (!resp.ok) {
        throw new Error(typeof data?.detail === "string" && data.detail ? translateRuntimeMessage(data.detail) : t("批量测试失败"));
      }
      if (Array.isArray(data?.proxies)) {
        onProxiesChange(data.proxies);
      }
      broadcastProxyUpdate();
      onNotice({
        state: "success",
        title: t("批量测试完成：{ok} / {total} 条可用")
          .replace("{ok}", () => String(data?.okCount ?? 0))
          .replace("{total}", () => String(data?.tested ?? ids.length)),
      });
    } catch (err) {
      onNotice({ state: "error", title: t("批量测试失败"), detail: err instanceof Error ? translateRuntimeMessage(err.message) : undefined });
    } finally {
      setBatchBusy(null);
    }
  };

  const handleBatchEnabled = async (enabled: boolean) => {
    const ids = Array.from(selectedIds);
    if (ids.length === 0) {
      onNotice({ state: "warning", title: t("请先勾选要操作的代理") });
      return;
    }
    if (batchBusy || testingAll) return;
    setBatchBusy(enabled ? "enable" : "disable");
    try {
      const resp = await fetch("/api/actuator/desktop/proxies/batch/enabled", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ids, enabled }),
      });
      const data = await resp.json().catch(() => null);
      if (!resp.ok) {
        throw new Error(typeof data?.detail === "string" && data.detail ? translateRuntimeMessage(data.detail) : t("批量更新状态失败"));
      }
      if (Array.isArray(data?.proxies)) {
        onProxiesChange(data.proxies);
      }
      broadcastProxyUpdate();
      onNotice({
        state: "success",
        title: (enabled ? t("已批量启用 {count} 个代理") : t("已批量禁用 {count} 个代理"))
          .replace("{count}", () => String(data?.updated ?? ids.length)),
      });
    } catch (err) {
      onNotice({
        state: "error",
        title: enabled ? t("批量启用失败") : t("批量禁用失败"),
        detail: err instanceof Error ? translateRuntimeMessage(err.message) : undefined,
      });
    } finally {
      setBatchBusy(null);
    }
  };

  const confirmBulkDelete = async () => {
    if (!pendingBulkDeleteIds?.length || batchBusy) return;
    setBatchBusy("delete");
    try {
      const resp = await fetch("/api/actuator/desktop/proxies/batch/delete", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ids: pendingBulkDeleteIds }),
      });
      const data = await resp.json().catch(() => null);
      if (!resp.ok) {
        throw new Error(typeof data?.detail === "string" && data.detail ? translateRuntimeMessage(data.detail) : t("批量删除失败"));
      }
      const removedSet = new Set(pendingBulkDeleteIds);
      setSelectedIds((prev) => {
        const next = new Set(prev);
        for (const id of removedSet) next.delete(id);
        return next;
      });
      if (Array.isArray(data?.proxies)) {
        onProxiesChange(data.proxies);
      }
      broadcastProxyUpdate();
      setPendingBulkDeleteIds(null);
      onNotice({
        state: "success",
        title: t("已批量删除 {count} 个代理").replace("{count}", () => String(data?.deleted ?? removedSet.size)),
      });
    } catch (err) {
      onNotice({ state: "error", title: t("批量删除失败"), detail: err instanceof Error ? translateRuntimeMessage(err.message) : undefined });
    } finally {
      setBatchBusy(null);
    }
  };

  const handleBulkImport = async () => {
    if (!importText.trim() || importBusy) {
      onNotice({ state: "error", title: t("请粘贴至少一条代理配置") });
      return;
    }
    setImportBusy(true);
    setImportErrors([]);
    try {
      const resp = await fetch("/api/actuator/desktop/proxies/import", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          text: importText,
          defaultProtocol: importProtocol,
          groupName: importGroup.trim(),
          enabled: importEnabled,
        }),
      });
      const data = await resp.json().catch(() => null);
      if (!resp.ok) {
        throw new Error(typeof data?.detail === "string" && data.detail ? translateRuntimeMessage(data.detail) : t("批量导入失败"));
      }
      if (Array.isArray(data?.proxies)) {
        onProxiesChange(data.proxies);
      }
      broadcastProxyUpdate();
      const createdCount = Array.isArray(data?.created) ? data.created.length : 0;
      const errList = Array.isArray(data?.errors) ? data.errors : [];
      setImportErrors(errList);
      if (errList.length === 0) {
        setImportOpen(false);
        setImportText("");
        onNotice({
          state: "success",
          title: t("已成功导入 {count} 条代理").replace("{count}", () => String(createdCount)),
        });
      } else {
        onNotice({
          state: createdCount > 0 ? "warning" : "error",
          title: t("已导入 {ok} 条，{err} 行格式无效")
            .replace("{ok}", () => String(createdCount))
            .replace("{err}", () => String(errList.length)),
        });
      }
    } catch (err) {
      onNotice({ state: "error", title: t("批量导入失败"), detail: err instanceof Error ? translateRuntimeMessage(err.message) : undefined });
    } finally {
      setImportBusy(false);
    }
  };

  return (
    <section className="desktop-page-view desktop-proxy-view" aria-label={t("代理网络")}>
      <div className="desktop-data-header-row">
        <DesktopPageHeading
          title={t("代理网络")}
          description={t("集中管理 HTTP / HTTPS / SOCKS 代理与出口测试；默认保持本机直连，按需选用或由 Agent 自动切换。")}
        />
        <div className="flex items-center gap-2 flex-wrap">
          <StudioButton className="studio-button primary-button" onClick={openCreateModal}>
            <Plus size={14} /><span>{t("新建代理")}</span>
          </StudioButton>
          <StudioButton className="studio-button" onClick={() => { setImportErrors([]); setImportOpen(true); }}>
            <Upload size={14} /><span>{t("批量导入")}</span>
          </StudioButton>
          <StudioButton className="studio-button" disabled={testingAll || proxies.length === 0} onClick={() => void handleTestAll()}>
            {testingAll ? <Loader2 size={14} className="animate-spin" /> : <Activity size={14} />}
            <span>{testingAll ? t("测速中…") : t("全部测试")}</span>
          </StudioButton>
          <StudioButton className="studio-button" disabled={refreshing} onClick={() => void refreshList()}>
            <RefreshCw size={14} className={refreshing ? "animate-spin" : undefined} /><span>{t("刷新")}</span>
          </StudioButton>
        </div>
      </div>

      {/* 4 KPI Summary Cards */}
      <div className="desktop-kpi-grid">
        <div className="desktop-surface-card desktop-kpi-card">
          <div className="desktop-kpi-body">
            <div className="desktop-kpi-label">{t("代理总数")}</div>
            <div className="desktop-kpi-value text-[var(--accent-ink)]">{stats.total}</div>
          </div>
          <span className="desktop-kpi-icon" data-tone="accent" aria-hidden="true">
            <Globe size={18} />
          </span>
        </div>
        <div className="desktop-surface-card desktop-kpi-card">
          <div className="desktop-kpi-body">
            <div className="desktop-kpi-label">{t("已启用配置")}</div>
            <div className="desktop-kpi-value text-[var(--fg)]">{stats.enabled}</div>
          </div>
          <span className="desktop-kpi-icon" data-tone="neutral" aria-hidden="true">
            <Wifi size={18} />
          </span>
        </div>
        <div className="desktop-surface-card desktop-kpi-card">
          <div className="desktop-kpi-body">
            <div className="desktop-kpi-label">{t("最近测通可用")}</div>
            <div className="desktop-kpi-value text-[var(--success)]">{stats.healthy}</div>
          </div>
          <span className="desktop-kpi-icon" data-tone="success" aria-hidden="true">
            <CheckCircle2 size={18} />
          </span>
        </div>
        <div className="desktop-surface-card desktop-kpi-card">
          <div className="desktop-kpi-body">
            <div className="desktop-kpi-label">{t("平均出口延迟")}</div>
            <div className="desktop-kpi-value text-[var(--fg)]">
              {stats.avgLatency !== null ? `${stats.avgLatency} ms` : "—"}
            </div>
          </div>
          <span className="desktop-kpi-icon" data-tone="warning" aria-hidden="true">
            <Activity size={18} />
          </span>
        </div>
      </div>

      {/* Main Proxy Table Card */}
      <div className="desktop-surface-card desktop-task-panel">
        <div className="desktop-data-toolbar">
          <div className="desktop-data-filters">
            <div className="desktop-search-box desktop-data-search">
              <Search size={14} />
              <input
                type="text"
                placeholder={t("搜索代理名称、主机或出口 IP...")}
                aria-label={t("搜索代理网络")}
                value={query}
                onChange={(e) => setQuery(e.target.value)}
              />
            </div>

            <StudioSelect
              aria-label={t("按协议筛选")}
              className="desktop-data-filter-select"
              value={protocolFilter}
              onChange={setProtocolFilter}
            >
              <StudioSelect.Option value="all">{t("全部协议")}</StudioSelect.Option>
              {PROXY_PROTOCOL_OPTIONS.map((opt) => (
                <StudioSelect.Option key={opt.value} value={opt.value}>{t(opt.label)}</StudioSelect.Option>
              ))}
            </StudioSelect>

            <StudioSelect
              aria-label={t("按分组筛选")}
              className="desktop-data-filter-select"
              value={groupFilter}
              onChange={setGroupFilter}
            >
              <StudioSelect.Option value="all">{t("全部分组")}</StudioSelect.Option>
              {groups.map((grp) => (
                <StudioSelect.Option key={grp} value={grp}>{grp}</StudioSelect.Option>
              ))}
            </StudioSelect>

            <StudioSelect
              aria-label={t("按状态筛选")}
              className="desktop-task-status-filter"
              value={statusFilter}
              onChange={setStatusFilter}
            >
              <StudioSelect.Option value="all">{t("全部状态")}</StudioSelect.Option>
              <StudioSelect.Option value="enabled">{t("已启用")}</StudioSelect.Option>
              <StudioSelect.Option value="disabled">{t("已停用")}</StudioSelect.Option>
              <StudioSelect.Option value="ok">{t("最近可用")}</StudioSelect.Option>
              <StudioSelect.Option value="error">{t("检测异常")}</StudioSelect.Option>
            </StudioSelect>
          </div>
        </div>

        {/* Batch Action Bar */}
        <div className="desktop-data-actionbar">
          <div className="flex items-center gap-2.5 flex-wrap">
            {selectedIds.size > 0 ? (
              <>
                <span className="text-xs">
                  {t("已勾选")} <strong>{selectedIds.size}</strong> {t("个代理（支持跨页保留）")}
                </span>
                <StudioButton
                  className="studio-button desktop-clear-selection-btn"
                  onClick={() => setSelectedIds(new Set())}
                >
                  <X size={13} /><span>{t("清空勾选")}</span>
                </StudioButton>
              </>
            ) : (
              <span className="text-xs text-[var(--muted)]">
                {t("共 {count} 条记录 · 勾选代理后可执行批量测试、启用、禁用或删除").replace("{count}", () => String(filteredProxies.length))}
              </span>
            )}
          </div>

          <div className="flex items-center gap-2 flex-wrap">
            <StudioButton
              className={`studio-button ${selectedIds.size === 0 ? "desktop-btn-soft-disabled" : ""}`}
              aria-disabled={selectedIds.size === 0 || Boolean(batchBusy) || testingAll}
              onClick={() => void handleBatchTest()}
            >
              {batchBusy === "test" ? <Loader2 size={13} className="animate-spin" /> : <Activity size={13} />}
              <span>{batchBusy === "test" ? t("测试中…") : t("批量测试")}</span>
            </StudioButton>

            <StudioButton
              className={`studio-button ${selectedIds.size === 0 ? "desktop-btn-soft-disabled" : ""}`}
              aria-disabled={selectedIds.size === 0 || Boolean(batchBusy) || testingAll}
              onClick={() => void handleBatchEnabled(true)}
            >
              {batchBusy === "enable" ? <Loader2 size={13} className="animate-spin" /> : <Check size={13} />}
              <span>{t("批量启用")}</span>
            </StudioButton>

            <StudioButton
              className={`studio-button ${selectedIds.size === 0 ? "desktop-btn-soft-disabled" : ""}`}
              aria-disabled={selectedIds.size === 0 || Boolean(batchBusy) || testingAll}
              onClick={() => void handleBatchEnabled(false)}
            >
              {batchBusy === "disable" ? <Loader2 size={13} className="animate-spin" /> : <PauseCircle size={13} />}
              <span>{t("批量禁用")}</span>
            </StudioButton>

            <StudioButton
              className={`studio-button desktop-action-danger-btn ${selectedIds.size === 0 ? "desktop-btn-soft-disabled" : ""}`}
              aria-disabled={selectedIds.size === 0 || Boolean(batchBusy) || testingAll}
              onClick={() => {
                if (selectedIds.size === 0) {
                  onNotice({ state: "warning", title: t("请先勾选要操作的代理") });
                  return;
                }
                if (!batchBusy && !testingAll) {
                  setPendingBulkDeleteIds(Array.from(selectedIds));
                }
              }}
            >
              <Trash2 size={13} /><span>{t("批量删除")}</span>
            </StudioButton>
          </div>
        </div>

        <div className="desktop-task-table-scroll" tabIndex={0} role="region" aria-label={t("代理网络列表")} data-empty={filteredProxies.length === 0}>
          <table className="desktop-task-table desktop-proxy-table">
            <thead>
              <tr>
                <th style={{ width: 42 }}>
                  <input
                    ref={selectAllRef}
                    type="checkbox"
                    aria-label={t("全选当前页代理")}
                    checked={allPageSelected}
                    disabled={pageIds.length === 0}
                    onChange={(e) => toggleSelectAllPage(e.target.checked)}
                  />
                </th>
                <th>{t("名称 / 分组")}</th>
                <th>{t("协议与节点")}</th>
                <th>{t("启用")}</th>
                <th>{t("出口 IP / 地理位置")}</th>
                <th>{t("连通与延迟")}</th>
                <th className="text-right">{t("操作")}</th>
              </tr>
            </thead>
            <tbody>
              {visibleProxies.map((item) => {
                const lt = item.lastTest;
                const busy = busyId === item.id || Boolean(batchBusy);
                const checked = selectedIds.has(item.id);
                const hasAuth = Boolean(item.username || item.hasPassword);
                return (
                  <tr key={item.id}>
                    <td onClick={(e) => e.stopPropagation()}>
                      <input
                        type="checkbox"
                        aria-label={t("选择代理 {name}").replace("{name}", () => item.name)}
                        checked={checked}
                        onChange={(e) => toggleSelectRow(item.id, e.target.checked)}
                      />
                    </td>
                    <td>
                      <div className="flex items-center gap-1.5 flex-wrap">
                        <span className="desktop-task-title" title={item.name}>{item.name}</span>
                        {item.isDefault && (
                          <span className="desktop-badge desktop-badge-accent">
                            <Star size={10} /><span>{t("默认代理")}</span>
                          </span>
                        )}
                      </div>
                      {item.groupName && (
                        <div className="mt-0.5">
                          <span className="desktop-badge desktop-badge-neutral">{item.groupName}</span>
                        </div>
                      )}
                    </td>
                    <td>
                      <div className="flex items-center gap-1.5 flex-wrap">
                        <span className="desktop-badge desktop-badge-neutral uppercase">{item.protocol}</span>
                        <code className="text-xs text-[var(--fg)]">{item.host}:{item.port}</code>
                        {hasAuth && (
                          <span
                            className="desktop-badge desktop-badge-neutral"
                            title={item.username ? t("认证用户: {username}").replace("{username}", () => item.username) : t("已配置认证密码")}
                          >
                            <Lock size={10} />
                            <span>{item.username || t("认证")}</span>
                          </span>
                        )}
                      </div>
                    </td>
                    <td>
                      <Switch
                        size="small"
                        checked={item.enabled}
                        disabled={busy || testingAll}
                        aria-label={t("启用代理 {name}").replace("{name}", () => item.name)}
                        onChange={(checked) => void handleToggleEnabled(item, checked)}
                      />
                    </td>
                    <td>
                      {lt?.ipv4 || lt?.ipv6 ? (
                        <div>
                          <div className="flex items-center gap-1.5 flex-wrap tabular-nums">
                            {lt.ipv4 && <span className="text-xs font-medium text-[var(--fg)]">{lt.ipv4}</span>}
                            {lt.ipv6 && (
                              <span className="desktop-badge desktop-badge-neutral" title={lt.ipv6}>
                                IPv6: {lt.ipv6.slice(0, 18)}{lt.ipv6.length > 18 ? "…" : ""}
                              </span>
                            )}
                          </div>
                          <div className="text-[11px] text-[var(--muted)] mt-0.5">
                            {formatProxyGeo(lt)}
                            {lt.timezone ? ` · ${lt.timezone}` : ""}
                          </div>
                        </div>
                      ) : (
                        <span className="text-[var(--muted)]">{t("未检测")}</span>
                      )}
                    </td>
                    <td>
                      {lt ? (
                        lt.ok ? (
                          <span
                            className="desktop-badge desktop-badge-success tabular-nums"
                            title={lt.checkedAt ? t("检测于 {time}").replace("{time}", () => formatDateTime(lt.checkedAt ?? "")) : undefined}
                          >
                            <CheckCircle2 size={11} />
                            <span>{lt.latencyMs != null ? `${lt.latencyMs} ms` : t("可用")}</span>
                          </span>
                        ) : (
                          <span
                            className="desktop-badge desktop-badge-danger"
                            title={lt.error ? translateRuntimeMessage(lt.error) : t("出口检测失败")}
                          >
                            <XCircle size={11} />
                            <span>{t("连接失败")}</span>
                          </span>
                        )
                      ) : (
                        <span className="desktop-badge desktop-badge-neutral">{t("待测试")}</span>
                      )}
                    </td>
                    <td className="text-right">
                      <div className="inline-flex items-center justify-end gap-1">
                        <StudioButton
                          className="studio-icon-button desktop-action-accent"
                          title={t("测试 IP 出口")}
                          aria-label={t("测试代理 {name}").replace("{name}", () => item.name)}
                          disabled={busy || testingAll}
                          onClick={() => void handleTestSaved(item)}
                        >
                          {busy ? <Loader2 size={14} className="animate-spin" /> : <Activity size={14} />}
                        </StudioButton>
                        <StudioButton
                          className={`studio-icon-button ${item.isDefault ? "desktop-action-accent" : ""}`}
                          title={item.isDefault ? t("当前默认代理") : t("设为默认代理")}
                          aria-label={t("设为默认代理 {name}").replace("{name}", () => item.name)}
                          disabled={busy || item.isDefault}
                          onClick={() => void handleSetDefault(item)}
                        >
                          <Star size={14} />
                        </StudioButton>
                        <StudioButton
                          className="studio-icon-button"
                          title={t("编辑代理")}
                          aria-label={t("编辑代理 {name}").replace("{name}", () => item.name)}
                          disabled={busy}
                          onClick={() => openEditModal(item)}
                        >
                          <Pencil size={14} />
                        </StudioButton>
                        <StudioButton
                          className="studio-icon-button desktop-action-danger"
                          title={t("删除代理")}
                          aria-label={t("删除代理 {name}").replace("{name}", () => item.name)}
                          disabled={busy}
                          onClick={() => setPendingDelete(item)}
                        >
                          <Trash2 size={14} />
                        </StudioButton>
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
          {filteredProxies.length === 0 && (
            <p className="desktop-task-empty" role="status">
              {proxies.length ? t("没有匹配的代理网络配置。") : t("暂无代理网络配置，点击右上角「新建代理」或「批量导入」添加。")}
            </p>
          )}
        </div>

        <StudioPagination
          as="footer"
          className="desktop-pagination"
          ariaLabel={t("代理网络分页")}
          page={visiblePage}
          totalPages={totalPages}
          hideControlsWhenSinglePage
          onPageChange={setPage}
          summary={(
            <div className="flex items-center gap-3 flex-wrap">
              <span className="inline-flex items-center gap-1.5 text-[var(--muted)]">
                <Info size={13} />
                <span>{t("默认代理不会全局接管直连流程，仅在选择「使用默认代理」或 Agent 探测遇阻自动回退时启用。")}</span>
              </span>
              <span>
                {t("共 {filtered} / {total} 条")
                  .replace("{filtered}", () => String(filteredProxies.length))
                  .replace("{total}", () => String(proxies.length))}
              </span>
            </div>
          )}
        />
      </div>

      {/* Add / Edit Single Proxy Modal */}
      {editorDraft && (
        <Modal
          visible
          alignCenter
          className="workbench-modal desktop-proxy-modal"
          title={editorDraft.id ? t("编辑代理网络") : t("新建代理网络")}
          getChildrenPopupContainer={() => document.body}
          onCancel={() => { if (!editorSaving) setEditorDraft(null); }}
          focusLock
          autoFocus
          footer={(
            <div className="desktop-proxy-modal-footer">
              <StudioButton
                className="studio-button"
                disabled={editorSaving || editorTesting}
                onClick={() => void handleTestDraft()}
              >
                {editorTesting ? <Loader2 size={14} className="animate-spin" /> : <Activity size={14} />}
                <span>{editorTesting ? t("正在探测…") : t("测试连通性")}</span>
              </StudioButton>
              <div className="flex items-center gap-2">
                <StudioButton className="studio-button" disabled={editorSaving} onClick={() => setEditorDraft(null)}>
                  {t("取消")}
                </StudioButton>
                <StudioButton
                  className="studio-button primary-button"
                  disabled={editorSaving}
                  onClick={() => void handleSaveDraft()}
                >
                  {editorSaving ? t("保存中…") : t("保存")}
                </StudioButton>
              </div>
            </div>
          )}
        >
          <div className="desktop-proxy-form">
            <div className="desktop-proxy-quick-paste">
              <label htmlFor="proxy-quick-paste">
                <ClipboardPaste size={13} />
                <span>{t("快捷导入一行")}</span>
              </label>
              <div className="desktop-proxy-quick-paste-row">
                <Input
                  id="proxy-quick-paste"
                  value={quickPasteText}
                  placeholder={t("粘贴 socks5://user:pass@1.2.3.4:1080 或 host:port:user:pass 自动填充")}
                  onChange={setQuickPasteText}
                  onPressEnter={() => applyQuickPaste(quickPasteText)}
                />
                <StudioButton
                  className="studio-button"
                  disabled={!quickPasteText.trim()}
                  onClick={() => applyQuickPaste(quickPasteText)}
                >
                  {t("解析填充")}
                </StudioButton>
              </div>
            </div>

            <div className="desktop-connector-two-col">
              <div className="desktop-connector-field">
                <label htmlFor="proxy-name-input">{t("名称（可选）")}</label>
                <Input
                  id="proxy-name-input"
                  value={editorDraft.name}
                  placeholder={t("留空则按主机:端口命名")}
                  onChange={(v) => setEditorDraft((p) => p ? { ...p, name: v } : p)}
                />
              </div>
              <div className="desktop-connector-field">
                <label htmlFor="proxy-protocol-select">{t("协议 *")}</label>
                <StudioSelect
                  id="proxy-protocol-select"
                  value={editorDraft.protocol}
                  style={{ width: "100%" }}
                  getPopupContainer={() => document.body}
                  onChange={(v: ProxyProtocol) => setEditorDraft((p) => p ? { ...p, protocol: v } : p)}
                >
                  {PROXY_PROTOCOL_OPTIONS.map((opt) => (
                    <StudioSelect.Option key={opt.value} value={opt.value}>{t(opt.label)}</StudioSelect.Option>
                  ))}
                </StudioSelect>
              </div>
            </div>

            <div className="desktop-connector-two-col">
              <div className="desktop-connector-field">
                <label htmlFor="proxy-host-input">{t("主机 / IP *")}</label>
                <Input
                  id="proxy-host-input"
                  value={editorDraft.host}
                  placeholder={t("127.0.0.1 或 proxy.example.com")}
                  onChange={(v) => setEditorDraft((p) => p ? { ...p, host: v } : p)}
                />
              </div>
              <div className="desktop-connector-field">
                <label htmlFor="proxy-port-input">{t("端口 *")}</label>
                <InputNumber
                  id="proxy-port-input"
                  min={1}
                  max={65535}
                  precision={0}
                  style={{ width: "100%" }}
                  value={editorDraft.port}
                  onChange={(v) => setEditorDraft((p) => p ? { ...p, port: Number(v || 0) } : p)}
                />
              </div>
            </div>

            <div className="desktop-connector-two-col">
              <div className="desktop-connector-field">
                <label htmlFor="proxy-user-input">{t("用户名（可选）")}</label>
                <Input
                  id="proxy-user-input"
                  value={editorDraft.username}
                  placeholder={t("留空表示免认证")}
                  onChange={(v) => setEditorDraft((p) => p ? { ...p, username: v } : p)}
                />
              </div>
              <div className="desktop-connector-field">
                <div className="flex items-center justify-between gap-2">
                  <label htmlFor="proxy-pass-input">{t("密码（可选）")}</label>
                  {editorDraft.hasExistingPassword && (
                    <label className="inline-flex items-center gap-1 text-[11px] cursor-pointer">
                      <input
                        type="checkbox"
                        checked={editorDraft.clearPassword}
                        onChange={(e) => setEditorDraft((p) => p ? {
                          ...p,
                          clearPassword: e.target.checked,
                          password: e.target.checked ? "" : p.password,
                        } : p)}
                      />
                      <span>{t("清空已有密码")}</span>
                    </label>
                  )}
                </div>
                <Input.Password
                  id="proxy-pass-input"
                  value={editorDraft.password}
                  disabled={editorDraft.clearPassword}
                  placeholder={editorDraft.hasExistingPassword && !editorDraft.clearPassword ? t("已保存密码（留空则保留）") : t("输入密码")}
                  onChange={(v) => setEditorDraft((p) => p ? { ...p, password: v } : p)}
                />
              </div>
            </div>

            <div className="desktop-connector-two-col">
              <div className="desktop-connector-field">
                <label htmlFor="proxy-group-input">{t("分组（可选，用于代理池轮换）")}</label>
                <Input
                  id="proxy-group-input"
                  value={editorDraft.groupName}
                  placeholder={t("例如：美西住宅 / 香港节点")}
                  onChange={(v) => setEditorDraft((p) => p ? { ...p, groupName: v } : p)}
                />
              </div>
              <div className="desktop-connector-field">
                <label htmlFor="proxy-bypass-input">{t("绕过地址 Bypass（可选）")}</label>
                <Input
                  id="proxy-bypass-input"
                  value={editorDraft.bypass}
                  placeholder="localhost,127.0.0.1,.local"
                  onChange={(v) => setEditorDraft((p) => p ? { ...p, bypass: v } : p)}
                />
              </div>
            </div>

            <div className="desktop-proxy-switches">
              <div className="desktop-proxy-switch-item">
                <span>{t("启用此代理")}</span>
                <Switch
                  size="small"
                  checked={editorDraft.enabled}
                  onChange={(checked) => setEditorDraft((p) => p ? { ...p, enabled: checked } : p)}
                />
              </div>
              <div className="desktop-proxy-switch-item">
                <span>{t("设为默认代理")}</span>
                <Switch
                  size="small"
                  checked={editorDraft.isDefault}
                  onChange={(checked) => setEditorDraft((p) => p ? { ...p, isDefault: checked } : p)}
                />
              </div>
            </div>

            {editorTestResult && (
              <div className={`desktop-connector-test-banner ${editorTestResult.ok ? "is-ok" : "is-error"}`}>
                {editorTestResult.ok ? <CheckCircle2 size={14} /> : <XCircle size={14} />}
                <div className="min-w-0 flex-1">
                  {editorTestResult.ok ? (
                    <div>
                      <strong>{t("出口已连通")}</strong>
                      <span className="ml-2">
                        {[
                          editorTestResult.ipv4 ? `IPv4: ${editorTestResult.ipv4}` : null,
                          editorTestResult.ipv6 ? `IPv6: ${editorTestResult.ipv6}` : null,
                          formatProxyGeo(editorTestResult) !== "—" ? formatProxyGeo(editorTestResult) : null,
                          editorTestResult.timezone ? t("时区: {tz}").replace("{tz}", () => editorTestResult.timezone ?? "") : null,
                          editorTestResult.latencyMs != null ? `${editorTestResult.latencyMs} ms` : null,
                        ].filter(Boolean).join(" · ")}
                      </span>
                    </div>
                  ) : (
                    <span>
                      {t("测试失败：{error}").replace("{error}", () => (
                        editorTestResult.error ? translateRuntimeMessage(editorTestResult.error) : t("无法连接目标检测接口")
                      ))}
                    </span>
                  )}
                </div>
              </div>
            )}
          </div>
        </Modal>
      )}

      {/* Bulk Import Modal */}
      {importOpen && (
        <Modal
          visible
          alignCenter
          className="workbench-modal desktop-proxy-modal"
          title={t("批量导入代理网络")}
          getChildrenPopupContainer={() => document.body}
          onCancel={() => { if (!importBusy) setImportOpen(false); }}
          focusLock
          autoFocus
          footer={(
            <div className="workflow-delete-actions">
              <StudioButton className="studio-button" disabled={importBusy} onClick={() => setImportOpen(false)}>
                {t("取消")}
              </StudioButton>
              <StudioButton
                className="studio-button primary-button"
                disabled={importBusy || !importText.trim()}
                onClick={() => void handleBulkImport()}
              >
                {importBusy ? t("导入中…") : t("确认导入")}
              </StudioButton>
            </div>
          )}
        >
          <div className="desktop-proxy-form">
            <div className="desktop-connector-two-col">
              <div className="desktop-connector-field">
                <label htmlFor="proxy-import-proto">{t("无协议前缀时默认协议")}</label>
                <StudioSelect
                  id="proxy-import-proto"
                  value={importProtocol}
                  style={{ width: "100%" }}
                  getPopupContainer={() => document.body}
                  onChange={setImportProtocol}
                >
                  {PROXY_PROTOCOL_OPTIONS.map((opt) => (
                    <StudioSelect.Option key={opt.value} value={opt.value}>{t(opt.label)}</StudioSelect.Option>
                  ))}
                </StudioSelect>
              </div>
              <div className="desktop-connector-field">
                <label htmlFor="proxy-import-group">{t("统一分组名称（可选）")}</label>
                <Input
                  id="proxy-import-group"
                  value={importGroup}
                  placeholder={t("例如：住宅代理池")}
                  onChange={setImportGroup}
                />
              </div>
            </div>

            <div className="desktop-connector-field">
              <div className="flex items-center justify-between">
                <label htmlFor="proxy-import-textarea">{t("代理清单（每行一条）")}</label>
                <span className="inline-flex items-center gap-2 text-xs text-[var(--muted)]">
                  <span>{t("导入后立即启用")}</span>
                  <Switch size="small" checked={importEnabled} onChange={setImportEnabled} />
                </span>
              </div>
              <textarea
                id="proxy-import-textarea"
                rows={7}
                className="desktop-field-input desktop-proxy-bulk-textarea"
                placeholder={t("每行一条，支持以下格式：\nhttp://127.0.0.1:7890\nsocks5://user:pass@1.2.3.4:1080\n192.168.1.10:8080:myuser:mypass\n日本节点|socks5h://10.0.0.2:1080")}
                value={importText}
                onChange={(e) => setImportText(e.target.value)}
              />
            </div>

            {importErrors.length > 0 && (
              <div className="desktop-connector-test-banner is-error">
                <XCircle size={14} className="shrink-0" />
                <div className="text-xs space-y-1">
                  <div className="font-semibold">{t("以下行格式无效，未导入：")}</div>
                  {importErrors.slice(0, 5).map((e) => (
                    <div key={e.line}>
                      {t("第 {line} 行（{text}）：{error}")
                        .replace("{line}", () => String(e.line))
                        .replace("{text}", () => e.text)
                        .replace("{error}", () => translateRuntimeMessage(e.error))}
                    </div>
                  ))}
                </div>
              </div>
            )}
          </div>
        </Modal>
      )}

      {/* Delete Confirm Modal */}
      {pendingDelete && (
        <Modal
          visible
          title={t("删除代理配置")}
          className="workbench-modal workflow-delete-dialog"
          onCancel={() => { if (!deleting) setPendingDelete(null); }}
          focusLock
          autoFocus
          footer={(
            <div className="workflow-delete-actions">
              <StudioButton className="studio-button" disabled={deleting} onClick={() => setPendingDelete(null)}>
                {t("取消")}
              </StudioButton>
              <StudioButton
                className="studio-button workflow-delete-confirm"
                disabled={deleting}
                onClick={() => void confirmDelete()}
              >
                {deleting ? t("删除中…") : t("确认删除")}
              </StudioButton>
            </div>
          )}
        >
          <p className="break-words">
            {t("确认删除代理「{name}」（{endpoint}）？")
              .replace("{name}", () => pendingDelete.name)
              .replace("{endpoint}", () => `${pendingDelete.protocol.toUpperCase()} ${pendingDelete.host}:${pendingDelete.port}`)}
          </p>
        </Modal>
      )}

      {/* Bulk Delete Confirm Modal */}
      {pendingBulkDeleteIds && (
        <Modal
          visible
          alignCenter
          title={t("批量删除代理配置")}
          className="workbench-modal workflow-delete-dialog"
          getChildrenPopupContainer={() => document.body}
          closable={batchBusy !== "delete"}
          onCancel={() => { if (batchBusy !== "delete") setPendingBulkDeleteIds(null); }}
          focusLock
          autoFocus
          footer={(
            <div className="workflow-delete-actions">
              <StudioButton
                className="studio-button"
                disabled={batchBusy === "delete"}
                onClick={() => setPendingBulkDeleteIds(null)}
              >
                {t("取消")}
              </StudioButton>
              <StudioButton
                className="studio-button workflow-delete-confirm"
                disabled={batchBusy === "delete"}
                onClick={() => void confirmBulkDelete()}
              >
                {batchBusy === "delete" ? t("删除中…") : t("确认删除")}
              </StudioButton>
            </div>
          )}
        >
          <p className="break-words">
            {t("确认永久删除已勾选的")} <strong>{pendingBulkDeleteIds.length}</strong> {t("个代理网络配置？")}
          </p>
          <p className="mt-2 text-xs text-[var(--muted)]">
            {t("若任务、计划任务或流程节点正引用被删除的代理，执行前需重新选择可用代理或切换为直连。")}
          </p>
        </Modal>
      )}
    </section>
  );
}
