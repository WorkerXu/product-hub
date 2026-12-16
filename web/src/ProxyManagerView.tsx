import { useEffect, useMemo, useRef, useState } from "react";
import { Input, InputNumber, Modal, Switch } from "@arco-design/web-react";
import {
  Activity,
  AlertTriangle,
  Check,
  CheckCircle2,
  ClipboardPaste,
  Eraser,
  Globe,
  Info,
  Layers,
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
  DYNAMIC_PROVIDER_OPTIONS,
  formatDynamicProviderShort,
  formatProxyEndpointLabel,
  formatProxyGeo,
  isDynamicProxyPool,
  KDL_PROTOCOL_OPTIONS,
  parseSingleProxyLine,
  PROXY_PROTOCOL_OPTIONS,
  PROXY_ROTATION_POLICY_OPTIONS,
  PROXY_SOURCE_TYPE_OPTIONS,
  type DesktopProxyProfile,
  type DynamicProxyPoolConfig,
  type DynamicProxyProviderKind,
  type ProxyProtocol,
  type ProxyRotationPolicy,
  type ProxySourceType,
  type ProxyTestResult,
} from "./proxyTypes";
import { csrfFetch } from "./csrfClient";

interface ProxyFormDraft {
  id?: string;
  sourceType: ProxySourceType;
  providerKind: Exclude<DynamicProxyProviderKind, "">;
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
  // Dynamic pool config fields
  baseUrl: string;
  relayProxyUrl: string;
  poolSize: number;
  ttlMinutes: number;
  originalTtlSeconds: number;
  ttlTouched: boolean;
  refreshBufferSeconds: number;
  rotationPolicy: ProxyRotationPolicy;
  quotaWarnThreshold: number;
  // Generic HTTP API fields
  fetchUrl: string;
  method: "GET" | "POST";
  responseFormat: "json" | "text_lines";
  listJsonPath: string;
  quotaJsonPath: string;
  headersText: string;
  // Dynamic provider secrets (NEVER prefilled with plaintext defaults)
  secretId: string;
  secretKey: string;
  apiToken: string;
  authHeader: string;
  clearProviderSecrets: Record<string, boolean>;
  existingSecretsMasked: Record<string, string>;
  existingSecretFields: string[];
}

function serializeHeadersText(headers?: Record<string, string>): string {
  if (!headers) return "";
  return Object.entries(headers)
    .filter(([k]) => Boolean(k.trim()))
    .map(([k, v]) => `${k}: ${v}`)
    .join("\n");
}

function parseHeadersText(text: string): { headers: Record<string, string>; error?: string } {
  const out: Record<string, string> = {};
  const lines = text.split(/\r?\n/);
  for (let i = 0; i < lines.length; i += 1) {
    const line = lines[i].trim();
    if (!line) continue;
    const idx = line.indexOf(":");
    if (idx <= 0) {
      return { headers: out, error: `第 ${i + 1} 行请求头格式无效，请使用 "Header-Name: Value"` };
    }
    const key = line.slice(0, idx).trim();
    const val = line.slice(idx + 1).trim();
    if (!key) {
      return { headers: out, error: `第 ${i + 1} 行请求头名称不能为空` };
    }
    out[key] = val;
  }
  return { headers: out };
}

function emptyDraft(): ProxyFormDraft {
  return {
    sourceType: "static",
    providerKind: "kdl_dps",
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
    baseUrl: "https://dps.kdlapi.com",
    relayProxyUrl: "",
    poolSize: 5,
    ttlMinutes: 28,
    originalTtlSeconds: 1680,
    ttlTouched: false,
    refreshBufferSeconds: 30,
    rotationPolicy: "sticky_session",
    quotaWarnThreshold: 100,
    fetchUrl: "",
    method: "GET",
    responseFormat: "json",
    listJsonPath: "data.proxy_list",
    quotaJsonPath: "",
    headersText: "",
    secretId: "",
    secretKey: "",
    apiToken: "",
    authHeader: "",
    clearProviderSecrets: {},
    existingSecretsMasked: {},
    existingSecretFields: [],
  };
}

function draftFromProfile(item: DesktopProxyProfile): ProxyFormDraft {
  const src: ProxySourceType = item.sourceType === "dynamic_pool" ? "dynamic_pool" : "static";
  const provider: Exclude<DynamicProxyProviderKind, ""> =
    item.providerKind === "generic_http_api" ? "generic_http_api" : "kdl_dps";
  const cfg: DynamicProxyPoolConfig = item.poolConfig ?? {};
  const ttlSec = typeof cfg.ttlSeconds === "number" && cfg.ttlSeconds >= 60 ? cfg.ttlSeconds : 1680;
  return {
    id: item.id,
    sourceType: src,
    providerKind: provider,
    name: item.name,
    protocol: item.protocol,
    host: item.host,
    port: item.port || 7890,
    username: item.username,
    password: "",
    clearPassword: false,
    hasExistingPassword: item.hasPassword,
    bypass: item.bypass || "",
    groupName: item.groupName || "",
    enabled: item.enabled,
    isDefault: item.isDefault,
    baseUrl: cfg.baseUrl || "https://dps.kdlapi.com",
    relayProxyUrl: cfg.relayProxyUrl || "",
    poolSize: typeof cfg.poolSize === "number" ? cfg.poolSize : 5,
    ttlMinutes: Math.max(1, Math.round(ttlSec / 60)),
    originalTtlSeconds: ttlSec,
    ttlTouched: false,
    refreshBufferSeconds: typeof cfg.refreshBufferSeconds === "number" ? cfg.refreshBufferSeconds : 30,
    rotationPolicy: cfg.rotationPolicy || "sticky_session",
    quotaWarnThreshold: typeof cfg.quotaWarnThreshold === "number" ? cfg.quotaWarnThreshold : 100,
    fetchUrl: cfg.fetchUrl || "",
    method: cfg.method === "POST" ? "POST" : "GET",
    responseFormat: cfg.responseFormat === "text_lines" ? "text_lines" : "json",
    listJsonPath: cfg.listJsonPath || "",
    quotaJsonPath: cfg.quotaJsonPath || "",
    headersText: serializeHeadersText(cfg.headers),
    secretId: "",
    secretKey: "",
    apiToken: "",
    authHeader: "",
    clearProviderSecrets: {},
    existingSecretsMasked: { ...(item.providerSecretsMasked ?? {}) },
    existingSecretFields: [...(item.configuredSecretFields ?? [])],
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
  const [busyAction, setBusyAction] = useState<null | "test" | "refresh" | "clear" | "toggle" | "default">(null);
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
  const [editorError, setEditorError] = useState<string | null>(null);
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
          p.sourceType || "static",
          p.providerKind || "",
          isDynamicProxyPool(p) ? "动态池 dynamic" : "静态 static",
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
      const resp = await csrfFetch("/api/actuator/desktop/proxies", { cache: "no-store" });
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
    setEditorError(null);
    setEditorTestResult(null);
    setEditorDraft(emptyDraft());
  };

  const openEditModal = (item: DesktopProxyProfile) => {
    setQuickPasteText("");
    setEditorError(null);
    setEditorTestResult(item.lastTest ?? null);
    setEditorDraft(draftFromProfile(item));
  };

  const buildDynamicPayload = (draft: ProxyFormDraft): {
    poolConfig: DynamicProxyPoolConfig;
    providerSecrets: Record<string, string>;
    clearProviderSecrets: string[];
    error?: string;
  } => {
    const ttlSeconds = draft.ttlTouched
      ? Math.max(60, Math.min(86400, Math.round(Number(draft.ttlMinutes || 28) * 60)))
      : draft.originalTtlSeconds;
    const poolSize = Math.round(Number(draft.poolSize || 5));
    const refreshBufferSeconds = Math.round(Number(draft.refreshBufferSeconds ?? 30));
    const quotaWarnThreshold = Math.max(0, Math.round(Number(draft.quotaWarnThreshold ?? 100)));

    if (!Number.isInteger(poolSize) || poolSize < 1 || poolSize > 50) {
      return { poolConfig: {}, providerSecrets: {}, clearProviderSecrets: [], error: t("代理池容量必须在 1–50 之间") };
    }
    if (!Number.isInteger(ttlSeconds) || ttlSeconds < 60 || ttlSeconds > 86400) {
      return { poolConfig: {}, providerSecrets: {}, clearProviderSecrets: [], error: t("IP 有效期必须在 1–1440 分钟之间") };
    }
    if (!Number.isInteger(refreshBufferSeconds) || refreshBufferSeconds < 0 || refreshBufferSeconds > 600 || refreshBufferSeconds >= ttlSeconds) {
      return { poolConfig: {}, providerSecrets: {}, clearProviderSecrets: [], error: t("提前刷新缓冲必须在 0–600 秒之间且小于 IP 有效期") };
    }

    const providerSecrets: Record<string, string> = {};
    const clearProviderSecrets: string[] = [];

    if (draft.providerKind === "kdl_dps") {
      if (draft.clearProviderSecrets.secretId) {
        clearProviderSecrets.push("secretId");
      } else if (draft.secretId.trim()) {
        providerSecrets.secretId = draft.secretId.trim();
      }
      if (draft.clearProviderSecrets.secretKey) {
        clearProviderSecrets.push("secretKey");
      } else if (draft.secretKey.trim()) {
        providerSecrets.secretKey = draft.secretKey.trim();
      }

      const hasSecretId = Boolean(providerSecrets.secretId)
        || (draft.existingSecretFields.includes("secretId") && !draft.clearProviderSecrets.secretId);
      const hasSecretKey = Boolean(providerSecrets.secretKey)
        || (draft.existingSecretFields.includes("secretKey") && !draft.clearProviderSecrets.secretKey);
      if (!hasSecretId || !hasSecretKey) {
        return {
          poolConfig: {},
          providerSecrets,
          clearProviderSecrets,
          error: t("请填写快代理 Secret ID 与 Secret Key"),
        };
      }

      const kdlPt: 1 | 2 = draft.protocol === "http" || draft.protocol === "https" ? 1 : 2;
      return {
        poolConfig: {
          baseUrl: draft.baseUrl.trim() || "https://dps.kdlapi.com",
          relayProxyUrl: draft.relayProxyUrl.trim(),
          poolSize,
          ttlSeconds,
          refreshBufferSeconds,
          rotationPolicy: draft.rotationPolicy,
          quotaWarnThreshold,
          kdlPt,
        },
        providerSecrets,
        clearProviderSecrets,
      };
    }

    // generic_http_api
    const fetchUrl = draft.fetchUrl.trim();
    if (!fetchUrl || !/^https?:\/\//i.test(fetchUrl)) {
      return {
        poolConfig: {},
        providerSecrets,
        clearProviderSecrets,
        error: t("请填写有效的提取 URL（以 http:// 或 https:// 开头）"),
      };
    }
    const parsedHeaders = parseHeadersText(draft.headersText);
    if (parsedHeaders.error) {
      return { poolConfig: {}, providerSecrets, clearProviderSecrets, error: parsedHeaders.error };
    }
    if (draft.clearProviderSecrets.apiToken) {
      clearProviderSecrets.push("apiToken");
    } else if (draft.apiToken.trim()) {
      providerSecrets.apiToken = draft.apiToken.trim();
    }
    if (draft.clearProviderSecrets.authHeader) {
      clearProviderSecrets.push("authHeader");
    } else if (draft.authHeader.trim()) {
      providerSecrets.authHeader = draft.authHeader.trim();
    }
    return {
      poolConfig: {
        fetchUrl,
        relayProxyUrl: draft.relayProxyUrl.trim(),
        method: draft.method,
        headers: parsedHeaders.headers,
        responseFormat: draft.responseFormat,
        listJsonPath: draft.responseFormat === "json" ? draft.listJsonPath.trim() : "",
        quotaJsonPath: draft.responseFormat === "json" ? draft.quotaJsonPath.trim() : "",
        defaultProtocol: draft.protocol,
        poolSize,
        ttlSeconds,
        refreshBufferSeconds,
        rotationPolicy: draft.rotationPolicy,
        quotaWarnThreshold,
      },
      providerSecrets,
      clearProviderSecrets,
    };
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
      setEditorError(null);
      setEditorTestResult(null);
      onNotice({ state: "success", title: t("已解析代理地址并填充字段") });
    } catch (err) {
      onNotice({ state: "error", title: t("解析代理地址失败"), detail: err instanceof Error ? translateRuntimeMessage(err.message) : undefined });
    }
  };

  const handleTestDraft = async () => {
    if (!editorDraft || editorTesting) return;
    setEditorError(null);
    let bodyPayload: Record<string, unknown>;
    if (editorDraft.sourceType === "dynamic_pool") {
      const built = buildDynamicPayload(editorDraft);
      if (built.error) {
        setEditorError(built.error);
        return;
      }
      bodyPayload = {
        proxyId: editorDraft.id || null,
        sourceType: "dynamic_pool",
        providerKind: editorDraft.providerKind,
        protocol: editorDraft.protocol,
        username: editorDraft.username.trim(),
        password: editorDraft.password || undefined,
        clearPassword: editorDraft.clearPassword,
        bypass: editorDraft.bypass.trim(),
        poolConfig: built.poolConfig,
        providerSecrets: built.providerSecrets,
        clearProviderSecrets: built.clearProviderSecrets,
      };
    } else {
      if (!editorDraft.host.trim() || !editorDraft.port) {
        setEditorError(t("请先填写代理主机与端口"));
        return;
      }
      bodyPayload = {
        proxyId: editorDraft.id || null,
        sourceType: "static",
        protocol: editorDraft.protocol,
        host: editorDraft.host.trim(),
        port: Number(editorDraft.port),
        username: editorDraft.username.trim(),
        password: editorDraft.password || undefined,
        clearPassword: editorDraft.clearPassword,
      };
    }

    setEditorTesting(true);
    try {
      const resp = await csrfFetch("/api/actuator/desktop/proxies/test", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(bodyPayload),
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
      const msg = err instanceof Error ? translateRuntimeMessage(err.message) : t("测试失败");
      setEditorError(msg);
      onNotice({ state: "error", title: t("测试失败"), detail: msg });
    } finally {
      setEditorTesting(false);
    }
  };

  const handleSaveDraft = async () => {
    if (!editorDraft || editorSaving) return;
    setEditorError(null);
    let bodyPayload: Record<string, unknown>;
    if (editorDraft.sourceType === "dynamic_pool") {
      const built = buildDynamicPayload(editorDraft);
      if (built.error) {
        setEditorError(built.error);
        return;
      }
      bodyPayload = {
        name: editorDraft.name.trim(),
        sourceType: "dynamic_pool",
        providerKind: editorDraft.providerKind,
        protocol: editorDraft.protocol,
        host: "",
        port: 0,
        username: editorDraft.username.trim(),
        password: editorDraft.password || undefined,
        clearPassword: editorDraft.clearPassword,
        bypass: editorDraft.bypass.trim(),
        groupName: editorDraft.groupName.trim(),
        enabled: editorDraft.enabled,
        isDefault: editorDraft.isDefault,
        poolConfig: built.poolConfig,
        providerSecrets: built.providerSecrets,
        clearProviderSecrets: built.clearProviderSecrets,
      };
    } else {
      if (!editorDraft.host.trim()) {
        setEditorError(t("代理主机地址不能为空"));
        return;
      }
      if (!Number.isInteger(Number(editorDraft.port)) || Number(editorDraft.port) < 1 || Number(editorDraft.port) > 65535) {
        setEditorError(t("代理端口必须在 1–65535 之间"));
        return;
      }
      bodyPayload = {
        name: editorDraft.name.trim(),
        sourceType: "static",
        providerKind: "",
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
      };
    }

    setEditorSaving(true);
    try {
      const isEdit = Boolean(editorDraft.id);
      const url = isEdit
        ? `/api/actuator/desktop/proxies/${encodeURIComponent(editorDraft.id!)}`
        : "/api/actuator/desktop/proxies";
      const resp = await csrfFetch(url, {
        method: isEdit ? "PUT" : "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(bodyPayload),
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
      setEditorError(null);
      onNotice({ state: "success", title: isEdit ? t("代理配置已更新") : t("已新增代理配置") });
    } catch (err) {
      const msg = err instanceof Error ? translateRuntimeMessage(err.message) : t("保存代理失败");
      setEditorError(msg);
      onNotice({ state: "error", title: t("保存代理失败"), detail: msg });
    } finally {
      setEditorSaving(false);
    }
  };

  const handleRefreshPool = async (item: DesktopProxyProfile) => {
    setBusyId(item.id);
    setBusyAction("refresh");
    try {
      const resp = await csrfFetch(`/api/actuator/desktop/proxies/${encodeURIComponent(item.id)}/pool/refresh`, {
        method: "POST",
      });
      const data = await resp.json().catch(() => null);
      if (!resp.ok) {
        throw new Error(typeof data?.detail === "string" && data.detail ? translateRuntimeMessage(data.detail) : t("刷新代理池失败"));
      }
      if (Array.isArray(data?.proxies)) {
        onProxiesChange(data.proxies);
      } else if (data?.proxy) {
        onProxiesChange(proxies.map((p) => (p.id === data.proxy.id ? data.proxy : p)));
      }
      broadcastProxyUpdate();
      const st = data?.poolStatus;
      onNotice({
        state: "success",
        title: t("{name} 代理池已刷新").replace("{name}", () => item.name),
        detail: st
          ? [
              t("在线 {active}/{size}")
                .replace("{active}", () => String(st.activeCount ?? 0))
                .replace("{size}", () => String(st.poolSize ?? 0)),
              st.orderLeftCount != null
                ? t("剩余额度 {count}").replace("{count}", () => String(st.orderLeftCount))
                : null,
            ].filter(Boolean).join(" · ")
          : undefined,
      });
    } catch (err) {
      onNotice({ state: "error", title: t("刷新代理池失败"), detail: err instanceof Error ? translateRuntimeMessage(err.message) : undefined });
    } finally {
      setBusyId(null);
      setBusyAction(null);
    }
  };

  const handleClearPool = async (item: DesktopProxyProfile) => {
    setBusyId(item.id);
    setBusyAction("clear");
    try {
      const resp = await csrfFetch(`/api/actuator/desktop/proxies/${encodeURIComponent(item.id)}/pool/clear`, {
        method: "POST",
      });
      const data = await resp.json().catch(() => null);
      if (!resp.ok) {
        throw new Error(typeof data?.detail === "string" && data.detail ? translateRuntimeMessage(data.detail) : t("清空代理池失败"));
      }
      if (Array.isArray(data?.proxies)) {
        onProxiesChange(data.proxies);
      } else if (data?.proxy) {
        onProxiesChange(proxies.map((p) => (p.id === data.proxy.id ? data.proxy : p)));
      }
      broadcastProxyUpdate();
      onNotice({
        state: "success",
        title: t("已清空「{name}」在线缓存节点").replace("{name}", () => item.name),
      });
    } catch (err) {
      onNotice({ state: "error", title: t("清空代理池失败"), detail: err instanceof Error ? translateRuntimeMessage(err.message) : undefined });
    } finally {
      setBusyId(null);
      setBusyAction(null);
    }
  };

  const handleTestSaved = async (item: DesktopProxyProfile) => {
    setBusyId(item.id);
    setBusyAction("test");
    try {
      const resp = await csrfFetch(`/api/actuator/desktop/proxies/${encodeURIComponent(item.id)}/test`, {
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
            detail: [
              res.ipv4 || res.ipv6,
              formatProxyGeo(res),
              res.orderLeftCount != null
                ? t("剩余额度 {count}").replace("{count}", () => String(res.orderLeftCount))
                : null,
            ].filter((x) => x && x !== "—").join(" · "),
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
      setBusyAction(null);
    }
  };

  const handleTestAll = async () => {
    if (testingAll || proxies.length === 0) return;
    setTestingAll(true);
    try {
      const resp = await csrfFetch("/api/actuator/desktop/proxies/test-all", { method: "POST" });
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
      const resp = await csrfFetch(`/api/actuator/desktop/proxies/${encodeURIComponent(item.id)}`, {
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
      const resp = await csrfFetch(`/api/actuator/desktop/proxies/${encodeURIComponent(item.id)}/default`, {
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
      const resp = await csrfFetch(`/api/actuator/desktop/proxies/${encodeURIComponent(pendingDelete.id)}`, {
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
      const resp = await csrfFetch("/api/actuator/desktop/proxies/batch/test", {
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
      const resp = await csrfFetch("/api/actuator/desktop/proxies/batch/enabled", {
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
      const resp = await csrfFetch("/api/actuator/desktop/proxies/batch/delete", {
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
      const resp = await csrfFetch("/api/actuator/desktop/proxies/import", {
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
                const isDynamic = isDynamicProxyPool(item);
                const ps = item.poolStatus;
                const rowBusy = busyId === item.id;
                const busy = rowBusy || Boolean(batchBusy);
                const checked = selectedIds.has(item.id);
                const hasAuth = Boolean(item.username || item.hasPassword);
                const activeCount = ps?.activeCount ?? 0;
                const poolSize = ps?.poolSize ?? item.poolConfig?.poolSize ?? 5;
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
                        {isDynamic && (
                          <span className="desktop-badge desktop-badge-info">
                            <Layers size={10} /><span>{t("动态池")}</span>
                          </span>
                        )}
                        {isDynamic && (
                          <span className="desktop-badge desktop-badge-neutral">
                            {formatDynamicProviderShort(item.providerKind)}
                          </span>
                        )}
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
                      {isDynamic ? (
                        <div className="flex items-center gap-1.5 flex-wrap">
                          <span className="desktop-badge desktop-badge-neutral uppercase">{item.protocol}</span>
                          <span
                            className={`desktop-badge tabular-nums ${activeCount > 0 ? "desktop-badge-success" : "desktop-badge-neutral"}`}
                            title={
                              ps?.leases?.length
                                ? ps.leases.map((l) => l.endpoint).join(", ")
                                : t("当前无在线缓存节点，执行或刷新时自动提取")
                            }
                          >
                            {t("在线 {active}/{size}")
                              .replace("{active}", () => String(activeCount))
                              .replace("{size}", () => String(poolSize))}
                          </span>
                          {ps?.orderLeftCount != null && (
                            <span
                              className={`desktop-badge tabular-nums ${ps.lowQuotaWarning ? "desktop-badge-warning" : "desktop-badge-neutral"}`}
                              title={ps.lowQuotaWarning ? t("剩余额度低于预警阈值") : undefined}
                            >
                              {ps.lowQuotaWarning && <AlertTriangle size={10} />}
                              <span>{t("剩余额度 {count}").replace("{count}", () => String(ps.orderLeftCount))}</span>
                            </span>
                          )}
                          {ps?.lastError && (
                            <span
                              className="desktop-badge desktop-badge-danger"
                              title={translateRuntimeMessage(ps.lastError)}
                            >
                              <XCircle size={10} />
                              <span>{t("提取异常")}</span>
                            </span>
                          )}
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
                      ) : (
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
                      )}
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
                        {isDynamic && (
                          <>
                            <StudioButton
                              className="studio-icon-button"
                              title={t("刷新池")}
                              aria-label={t("刷新池 {name}").replace("{name}", () => item.name)}
                              disabled={busy || testingAll}
                              onClick={() => void handleRefreshPool(item)}
                            >
                              <RefreshCw size={14} className={rowBusy && busyAction === "refresh" ? "animate-spin" : undefined} />
                            </StudioButton>
                            <StudioButton
                              className="studio-icon-button"
                              title={t("清空池")}
                              aria-label={t("清空池 {name}").replace("{name}", () => item.name)}
                              disabled={busy || testingAll}
                              onClick={() => void handleClearPool(item)}
                            >
                              {rowBusy && busyAction === "clear" ? <Loader2 size={14} className="animate-spin" /> : <Eraser size={14} />}
                            </StudioButton>
                          </>
                        )}
                        <StudioButton
                          className="studio-icon-button desktop-action-accent"
                          title={t("测试 IP 出口")}
                          aria-label={t("测试代理 {name}").replace("{name}", () => item.name)}
                          disabled={busy || testingAll}
                          onClick={() => void handleTestSaved(item)}
                        >
                          {rowBusy && busyAction === "test" ? <Loader2 size={14} className="animate-spin" /> : <Activity size={14} />}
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
            <div className="desktop-proxy-modal-footer-wrap">
              {editorError && (
                <div className="desktop-connector-test-banner is-error text-left" role="alert">
                  <XCircle size={14} className="shrink-0" />
                  <div className="min-w-0 flex-1">{editorError}</div>
                </div>
              )}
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
            </div>
          )}
        >
          <div className="desktop-proxy-form">
            <div className="desktop-connector-field">
              <label>{t("来源类型")}</label>
              <div className="desktop-proxy-source-tabs" role="radiogroup" aria-label={t("来源类型")}>
                {PROXY_SOURCE_TYPE_OPTIONS.map((opt) => {
                  const active = editorDraft.sourceType === opt.value;
                  return (
                    <button
                      key={opt.value}
                      type="button"
                      role="radio"
                      aria-checked={active}
                      className={`desktop-proxy-source-tab ${active ? "is-active" : ""}`}
                      onClick={() => {
                        setEditorError(null);
                        setEditorTestResult(null);
                        setEditorDraft((p) => {
                          if (!p || p.sourceType === opt.value) return p;
                          const nextProto: ProxyProtocol =
                            opt.value === "dynamic_pool" && p.providerKind === "kdl_dps" && p.protocol === "socks4"
                              ? "socks5"
                              : opt.value === "dynamic_pool" && p.providerKind === "kdl_dps" && !p.id && p.protocol === "http"
                                ? "socks5"
                                : p.protocol;
                          return { ...p, sourceType: opt.value, protocol: nextProto };
                        });
                      }}
                    >
                      {opt.value === "dynamic_pool" ? <Layers size={13} /> : <Globe size={13} />}
                      <span>{t(opt.label)}</span>
                    </button>
                  );
                })}
              </div>
            </div>

            {editorDraft.sourceType === "static" ? (
              <>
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
              </>
            ) : (
              <>
                <div className="desktop-connector-two-col">
                  <div className="desktop-connector-field">
                    <label htmlFor="proxy-name-input">{t("名称（可选）")}</label>
                    <Input
                      id="proxy-name-input"
                      value={editorDraft.name}
                      placeholder={t("例如：快代理私密池")}
                      onChange={(v) => setEditorDraft((p) => p ? { ...p, name: v } : p)}
                    />
                  </div>
                  <div className="desktop-connector-field">
                    <label htmlFor="proxy-provider-select">{t("动态代理提供商 *")}</label>
                    <StudioSelect
                      id="proxy-provider-select"
                      value={editorDraft.providerKind}
                      style={{ width: "100%" }}
                      getPopupContainer={() => document.body}
                      onChange={(v: Exclude<DynamicProxyProviderKind, "">) => {
                        setEditorError(null);
                        setEditorDraft((p) => {
                          if (!p) return p;
                          const nextProto: ProxyProtocol =
                            v === "kdl_dps" && p.protocol === "socks4" ? "socks5" : p.protocol;
                          return { ...p, providerKind: v, protocol: nextProto };
                        });
                      }}
                    >
                      {DYNAMIC_PROVIDER_OPTIONS.map((opt) => (
                        <StudioSelect.Option key={opt.value} value={opt.value}>{t(opt.label)}</StudioSelect.Option>
                      ))}
                    </StudioSelect>
                  </div>
                </div>

                {editorDraft.providerKind === "kdl_dps" ? (
                  <>
                    <div className="desktop-connector-two-col">
                      <div className="desktop-connector-field">
                        <label htmlFor="proxy-kdl-proto-select">{t("协议 *")}</label>
                        <StudioSelect
                          id="proxy-kdl-proto-select"
                          value={editorDraft.protocol === "socks4" ? "socks5" : editorDraft.protocol}
                          style={{ width: "100%" }}
                          getPopupContainer={() => document.body}
                          onChange={(v: ProxyProtocol) => setEditorDraft((p) => p ? { ...p, protocol: v } : p)}
                        >
                          {KDL_PROTOCOL_OPTIONS.map((opt) => (
                            <StudioSelect.Option key={opt.value} value={opt.value}>{t(opt.label)}</StudioSelect.Option>
                          ))}
                        </StudioSelect>
                      </div>
                      <div className="desktop-connector-field">
                        <label htmlFor="proxy-kdl-base-url">{t("API 地址")}</label>
                        <Input
                          id="proxy-kdl-base-url"
                          value={editorDraft.baseUrl}
                          placeholder="https://dps.kdlapi.com"
                          onChange={(v) => setEditorDraft((p) => p ? { ...p, baseUrl: v } : p)}
                        />
                      </div>
                    </div>

                    <div className="desktop-connector-two-col">
                      <div className="desktop-connector-field">
                        <div className="flex items-center justify-between gap-2">
                          <label htmlFor="proxy-kdl-secret-id">{t("Secret ID *")}</label>
                          {editorDraft.existingSecretFields.includes("secretId") && (
                            <label className="inline-flex items-center gap-1 text-[11px] cursor-pointer">
                              <input
                                type="checkbox"
                                checked={Boolean(editorDraft.clearProviderSecrets.secretId)}
                                onChange={(e) => setEditorDraft((p) => p ? {
                                  ...p,
                                  clearProviderSecrets: { ...p.clearProviderSecrets, secretId: e.target.checked },
                                  secretId: e.target.checked ? "" : p.secretId,
                                } : p)}
                              />
                              <span>{t("清空")}</span>
                            </label>
                          )}
                        </div>
                        <Input.Password
                          id="proxy-kdl-secret-id"
                          autoComplete="off"
                          value={editorDraft.secretId}
                          disabled={Boolean(editorDraft.clearProviderSecrets.secretId)}
                          placeholder={
                            editorDraft.existingSecretFields.includes("secretId") && !editorDraft.clearProviderSecrets.secretId
                              ? t("已保存 {mask}（留空保留）").replace("{mask}", () => editorDraft.existingSecretsMasked.secretId || "••••")
                              : t("输入 Secret ID")
                          }
                          onChange={(v) => setEditorDraft((p) => p ? { ...p, secretId: v } : p)}
                        />
                      </div>
                      <div className="desktop-connector-field">
                        <div className="flex items-center justify-between gap-2">
                          <label htmlFor="proxy-kdl-secret-key">{t("Secret Key *")}</label>
                          {editorDraft.existingSecretFields.includes("secretKey") && (
                            <label className="inline-flex items-center gap-1 text-[11px] cursor-pointer">
                              <input
                                type="checkbox"
                                checked={Boolean(editorDraft.clearProviderSecrets.secretKey)}
                                onChange={(e) => setEditorDraft((p) => p ? {
                                  ...p,
                                  clearProviderSecrets: { ...p.clearProviderSecrets, secretKey: e.target.checked },
                                  secretKey: e.target.checked ? "" : p.secretKey,
                                } : p)}
                              />
                              <span>{t("清空")}</span>
                            </label>
                          )}
                        </div>
                        <Input.Password
                          id="proxy-kdl-secret-key"
                          autoComplete="off"
                          value={editorDraft.secretKey}
                          disabled={Boolean(editorDraft.clearProviderSecrets.secretKey)}
                          placeholder={
                            editorDraft.existingSecretFields.includes("secretKey") && !editorDraft.clearProviderSecrets.secretKey
                              ? t("已保存 {mask}（留空保留）").replace("{mask}", () => editorDraft.existingSecretsMasked.secretKey || "••••")
                              : t("输入 Secret Key")
                          }
                          onChange={(v) => setEditorDraft((p) => p ? { ...p, secretKey: v } : p)}
                        />
                      </div>
                    </div>
                  </>
                ) : (
                  <>
                    <div className="desktop-connector-two-col">
                      <div className="desktop-connector-field">
                        <label htmlFor="proxy-generic-fetch-url">{t("提取 URL *")}</label>
                        <Input
                          id="proxy-generic-fetch-url"
                          value={editorDraft.fetchUrl}
                          placeholder="https://api.example.com/proxies?num={num}"
                          onChange={(v) => setEditorDraft((p) => p ? { ...p, fetchUrl: v } : p)}
                        />
                      </div>
                      <div className="desktop-connector-field">
                        <label htmlFor="proxy-generic-method">{t("请求方法")}</label>
                        <StudioSelect
                          id="proxy-generic-method"
                          value={editorDraft.method}
                          style={{ width: "100%" }}
                          getPopupContainer={() => document.body}
                          onChange={(v: "GET" | "POST") => setEditorDraft((p) => p ? { ...p, method: v } : p)}
                        >
                          <StudioSelect.Option value="GET">GET</StudioSelect.Option>
                          <StudioSelect.Option value="POST">POST</StudioSelect.Option>
                        </StudioSelect>
                      </div>
                    </div>

                    <div className="desktop-connector-two-col">
                      <div className="desktop-connector-field">
                        <label htmlFor="proxy-generic-format">{t("响应格式")}</label>
                        <StudioSelect
                          id="proxy-generic-format"
                          value={editorDraft.responseFormat}
                          style={{ width: "100%" }}
                          getPopupContainer={() => document.body}
                          onChange={(v: "json" | "text_lines") => setEditorDraft((p) => p ? { ...p, responseFormat: v } : p)}
                        >
                          <StudioSelect.Option value="json">JSON</StudioSelect.Option>
                          <StudioSelect.Option value="text_lines">{t("纯文本（每行一条）")}</StudioSelect.Option>
                        </StudioSelect>
                      </div>
                      <div className="desktop-connector-field">
                        <label htmlFor="proxy-generic-proto">{t("默认协议")}</label>
                        <StudioSelect
                          id="proxy-generic-proto"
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

                    {editorDraft.responseFormat === "json" && (
                      <div className="desktop-connector-two-col">
                        <div className="desktop-connector-field">
                          <label htmlFor="proxy-generic-list-path">{t("代理列表 JSON 路径")}</label>
                          <Input
                            id="proxy-generic-list-path"
                            value={editorDraft.listJsonPath}
                            placeholder="data.proxy_list"
                            onChange={(v) => setEditorDraft((p) => p ? { ...p, listJsonPath: v } : p)}
                          />
                        </div>
                        <div className="desktop-connector-field">
                          <label htmlFor="proxy-generic-quota-path">{t("剩余额度 JSON 路径（可选）")}</label>
                          <Input
                            id="proxy-generic-quota-path"
                            value={editorDraft.quotaJsonPath}
                            placeholder="data.order_left_count"
                            onChange={(v) => setEditorDraft((p) => p ? { ...p, quotaJsonPath: v } : p)}
                          />
                        </div>
                      </div>
                    )}

                    <div className="desktop-connector-two-col">
                      <div className="desktop-connector-field">
                        <div className="flex items-center justify-between gap-2">
                          <label htmlFor="proxy-generic-api-token">{t("API Token（可选）")}</label>
                          {editorDraft.existingSecretFields.includes("apiToken") && (
                            <label className="inline-flex items-center gap-1 text-[11px] cursor-pointer">
                              <input
                                type="checkbox"
                                checked={Boolean(editorDraft.clearProviderSecrets.apiToken)}
                                onChange={(e) => setEditorDraft((p) => p ? {
                                  ...p,
                                  clearProviderSecrets: { ...p.clearProviderSecrets, apiToken: e.target.checked },
                                  apiToken: e.target.checked ? "" : p.apiToken,
                                } : p)}
                              />
                              <span>{t("清空")}</span>
                            </label>
                          )}
                        </div>
                        <Input.Password
                          id="proxy-generic-api-token"
                          autoComplete="off"
                          value={editorDraft.apiToken}
                          disabled={Boolean(editorDraft.clearProviderSecrets.apiToken)}
                          placeholder={
                            editorDraft.existingSecretFields.includes("apiToken") && !editorDraft.clearProviderSecrets.apiToken
                              ? t("已保存 {mask}（留空保留）").replace("{mask}", () => editorDraft.existingSecretsMasked.apiToken || "••••")
                              : t("输入 Token")
                          }
                          onChange={(v) => setEditorDraft((p) => p ? { ...p, apiToken: v } : p)}
                        />
                      </div>
                      <div className="desktop-connector-field">
                        <div className="flex items-center justify-between gap-2">
                          <label htmlFor="proxy-generic-auth-header">{t("认证请求头（可选）")}</label>
                          {editorDraft.existingSecretFields.includes("authHeader") && (
                            <label className="inline-flex items-center gap-1 text-[11px] cursor-pointer">
                              <input
                                type="checkbox"
                                checked={Boolean(editorDraft.clearProviderSecrets.authHeader)}
                                onChange={(e) => setEditorDraft((p) => p ? {
                                  ...p,
                                  clearProviderSecrets: { ...p.clearProviderSecrets, authHeader: e.target.checked },
                                  authHeader: e.target.checked ? "" : p.authHeader,
                                } : p)}
                              />
                              <span>{t("清空")}</span>
                            </label>
                          )}
                        </div>
                        <Input.Password
                          id="proxy-generic-auth-header"
                          autoComplete="off"
                          value={editorDraft.authHeader}
                          disabled={Boolean(editorDraft.clearProviderSecrets.authHeader)}
                          placeholder={
                            editorDraft.existingSecretFields.includes("authHeader") && !editorDraft.clearProviderSecrets.authHeader
                              ? t("已保存 {mask}（留空保留）").replace("{mask}", () => editorDraft.existingSecretsMasked.authHeader || "••••")
                              : "X-API-Key: ..."
                          }
                          onChange={(v) => setEditorDraft((p) => p ? { ...p, authHeader: v } : p)}
                        />
                      </div>
                    </div>

                    <div className="desktop-connector-field">
                      <label htmlFor="proxy-generic-headers">{t("自定义请求头（可选，每行 Key: Value）")}</label>
                      <textarea
                        id="proxy-generic-headers"
                        rows={2}
                        className="desktop-field-input desktop-proxy-headers-textarea"
                        placeholder="Accept: application/json"
                        value={editorDraft.headersText}
                        onChange={(e) => setEditorDraft((p) => p ? { ...p, headersText: e.target.value } : p)}
                      />
                    </div>
                  </>
                )}

                <div className="desktop-connector-two-col">
                  <div className="desktop-connector-field">
                    <label htmlFor="proxy-user-input">{t("代理认证用户名（可选）")}</label>
                    <Input
                      id="proxy-user-input"
                      value={editorDraft.username}
                      placeholder={t("留空表示免认证")}
                      onChange={(v) => setEditorDraft((p) => p ? { ...p, username: v } : p)}
                    />
                  </div>
                  <div className="desktop-connector-field">
                    <div className="flex items-center justify-between gap-2">
                      <label htmlFor="proxy-pass-input">{t("代理认证密码（可选）")}</label>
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
                      autoComplete="off"
                      value={editorDraft.password}
                      disabled={editorDraft.clearPassword}
                      placeholder={editorDraft.hasExistingPassword && !editorDraft.clearPassword ? t("已保存密码（留空则保留）") : t("输入密码")}
                      onChange={(v) => setEditorDraft((p) => p ? { ...p, password: v } : p)}
                    />
                  </div>
                </div>

                <div className="desktop-proxy-pool-grid">
                  <div className="desktop-connector-field">
                    <label htmlFor="proxy-pool-size">{t("池容量 (1–50)")}</label>
                    <InputNumber
                      id="proxy-pool-size"
                      min={1}
                      max={50}
                      precision={0}
                      style={{ width: "100%" }}
                      value={editorDraft.poolSize}
                      onChange={(v) => setEditorDraft((p) => p ? { ...p, poolSize: Number(v || 1) } : p)}
                    />
                  </div>
                  <div className="desktop-connector-field">
                    <label htmlFor="proxy-pool-ttl">{t("IP 有效期（分钟）")}</label>
                    <InputNumber
                      id="proxy-pool-ttl"
                      min={1}
                      max={1440}
                      precision={0}
                      style={{ width: "100%" }}
                      value={editorDraft.ttlMinutes}
                      onChange={(v) => setEditorDraft((p) => p ? { ...p, ttlMinutes: Number(v || 1), ttlTouched: true } : p)}
                    />
                  </div>
                  <div className="desktop-connector-field">
                    <label htmlFor="proxy-pool-buffer">{t("提前刷新缓冲（秒）")}</label>
                    <InputNumber
                      id="proxy-pool-buffer"
                      min={0}
                      max={600}
                      precision={0}
                      style={{ width: "100%" }}
                      value={editorDraft.refreshBufferSeconds}
                      onChange={(v) => setEditorDraft((p) => p ? { ...p, refreshBufferSeconds: Number(v ?? 0) } : p)}
                    />
                  </div>
                </div>

                <div className="desktop-connector-field">
                  <label htmlFor="proxy-relay-url">{t("前置中转代理（可选）")}</label>
                  <Input
                    id="proxy-relay-url"
                    value={editorDraft.relayProxyUrl}
                    placeholder={t("例如：socks5h://127.0.0.1:18081（海外服务器经境内中转访问代理商与节点）")}
                    onChange={(v) => setEditorDraft((p) => p ? { ...p, relayProxyUrl: v } : p)}
                  />
                </div>

                <div className="desktop-connector-two-col">
                  <div className="desktop-connector-field">
                    <label htmlFor="proxy-rotation-policy">{t("轮换策略")}</label>
                    <StudioSelect
                      id="proxy-rotation-policy"
                      value={editorDraft.rotationPolicy}
                      style={{ width: "100%" }}
                      getPopupContainer={() => document.body}
                      onChange={(v: ProxyRotationPolicy) => setEditorDraft((p) => p ? { ...p, rotationPolicy: v } : p)}
                    >
                      {PROXY_ROTATION_POLICY_OPTIONS.map((opt) => (
                        <StudioSelect.Option key={opt.value} value={opt.value}>{t(opt.label)}</StudioSelect.Option>
                      ))}
                    </StudioSelect>
                  </div>
                  <div className="desktop-connector-field">
                    <label htmlFor="proxy-quota-warn">{t("低额度预警阈值")}</label>
                    <InputNumber
                      id="proxy-quota-warn"
                      min={0}
                      max={10000000}
                      precision={0}
                      style={{ width: "100%" }}
                      value={editorDraft.quotaWarnThreshold}
                      onChange={(v) => setEditorDraft((p) => p ? { ...p, quotaWarnThreshold: Number(v ?? 0) } : p)}
                    />
                  </div>
                </div>
              </>
            )}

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
                          editorTestResult.leasedEndpoint ? `${t("节点")}: ${editorTestResult.leasedEndpoint}` : null,
                          editorTestResult.ipv4 ? `IPv4: ${editorTestResult.ipv4}` : null,
                          editorTestResult.ipv6 ? `IPv6: ${editorTestResult.ipv6}` : null,
                          formatProxyGeo(editorTestResult) !== "—" ? formatProxyGeo(editorTestResult) : null,
                          editorTestResult.timezone ? t("时区: {tz}").replace("{tz}", () => editorTestResult.timezone ?? "") : null,
                          editorTestResult.latencyMs != null ? `${editorTestResult.latencyMs} ms` : null,
                          editorTestResult.orderLeftCount != null
                            ? t("剩余额度 {count}").replace("{count}", () => String(editorTestResult.orderLeftCount))
                            : null,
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
              .replace("{endpoint}", () => formatProxyEndpointLabel(pendingDelete))}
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
