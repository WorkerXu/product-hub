import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { Checkbox, DatePicker, Modal, Switch } from "@arco-design/web-react";
import {
  AlertTriangle,
  Braces,
  CheckCircle2,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  Copy,
  Database,
  Download,
  ExternalLink,
  Eye,
  FileJson,
  FileSpreadsheet,
  FileText,
  LayoutList,
  Loader2,
  RefreshCw,
  Search,
  Send,
  Settings2,
  Table2,
  Trash2,
  X,
  XCircle,
} from "lucide-react";
import { StudioButton } from "@/components/ui/StudioButton";
import { StudioSelect } from "@/components/ui/StudioSelect";
import { StudioPagination } from "@/components/ui/StudioPagination";
import { JsonViewer } from "@/components/ui/JsonViewer";
import { useI18n } from "@/i18n";
import { DesktopPageHeading } from "./DesktopPageHeading";
import type { OperationNotice } from "./DesktopNotice";
import {
  EMPTY_DATA_STATS,
  OUTPUT_TARGET_KIND_LABELS,
  type DataCenterQueryResult,
  type DataCenterStats,
  type DeliveryReceipt,
  type EmittedRecord,
  type OutputTargetKind,
  type OutputTargetProfile,
} from "./dataCenterTypes";
import { csrfFetch } from "./csrfClient";

const PAGE_SIZE = 40;
const BOLD_TOKEN = "\u0000";
const EMPTY_RECORDS: EmittedRecord[] = [];

const DATE_TIME_FORMAT_OPTIONS: Intl.DateTimeFormatOptions = {
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hour12: false,
};

const TRIGGER_LABELS: Record<string, string> = {
  manual: "任务中心",
  schedule: "计划任务",
  studio: "编排器",
};

function formatDataCount(value: number, locale: string): string {
  const safe = Number.isFinite(value) ? value : 0;
  try {
    return new Intl.NumberFormat(locale).format(safe);
  } catch {
    return String(safe);
  }
}

function formatDataTimeCompact(value: string | null | undefined, locale: string): string {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  const sameYear = date.getFullYear() === new Date().getFullYear();
  try {
    return date.toLocaleString(
      locale,
      sameYear
        ? { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false }
        : { year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false },
    );
  } catch {
    return value;
  }
}

function renderBoldValue(templateResultWithToken: string, value: ReactNode): ReactNode {
  const idx = templateResultWithToken.indexOf(BOLD_TOKEN);
  if (idx === -1) return templateResultWithToken;
  return (
    <>
      {templateResultWithToken.slice(0, idx)}
      <strong>{value}</strong>
      {templateResultWithToken.slice(idx + BOLD_TOKEN.length)}
    </>
  );
}

function formatCellValue(val: unknown): string {
  if (val === null || val === undefined) return "—";
  if (typeof val === "string") return val;
  if (typeof val === "number" || typeof val === "boolean") return String(val);
  try {
    return JSON.stringify(val);
  } catch {
    return String(val);
  }
}

function summarizeDeliveries(deliveries: DeliveryReceipt[]) {
  const latest = new Map<string, DeliveryReceipt>();
  for (const d of deliveries) {
    const k = d.targetId ? `${d.kind}:id:${d.targetId}` : `${d.kind}:dest:${d.destination || ""}`;
    latest.set(k, d);
  }
  return Array.from(latest.values());
}

export function DataCenterView({
  initialStats,
  outputTargets,
  onOpenTaskDetail,
  onOpenOutputTargets,
  onStatsChange,
  onNotice,
}: {
  initialStats: DataCenterStats;
  outputTargets: OutputTargetProfile[];
  onOpenTaskDetail: (runId: string) => void;
  onOpenOutputTargets: (kind?: OutputTargetKind) => void;
  onStatsChange: (stats: DataCenterStats) => void;
  onNotice: (notice: OperationNotice) => void;
}) {
  const { t, locale, formatDateTime, translateRuntimeMessage } = useI18n();
  const [query, setQuery] = useState("");
  const [debouncedQuery, setDebouncedQuery] = useState("");
  const [ruleFilter, setRuleFilter] = useState("all");
  const [datasetFilter, setDatasetFilter] = useState("all");
  const [triggerFilter, setTriggerFilter] = useState("all");
  const [errorOnly, setErrorOnly] = useState(false);
  const [dateFrom, setDateFrom] = useState("");
  const [dateTo, setDateTo] = useState("");
  const [page, setPage] = useState(1);
  const [viewMode, setViewMode] = useState<"summary" | "table">("summary");
  const [loading, setLoading] = useState(false);
  const [listResult, setListResult] = useState<{ query: string; failed: boolean } | null>(null);
  const [data, setData] = useState<DataCenterQueryResult>(() => ({
    records: [],
    total: initialStats.totalRecords ?? 0,
    columns: [],
    stats: initialStats ?? EMPTY_DATA_STATS,
    ruleOptions: [],
    datasetOptions: [],
  }));

  const [selectedIds, setSelectedIds] = useState<Set<string>>(() => new Set());
  const [detailRecord, setDetailRecord] = useState<EmittedRecord | null>(null);
  const [detailTab, setDetailTab] = useState<"fields" | "json">("fields");
  const [exportingFmt, setExportingFmt] = useState<string | null>(null);
  const [deleteConfirm, setDeleteConfirm] = useState<{ ids: string[]; label: string } | null>(null);
  const [deleteWithCache, setDeleteWithCache] = useState(true);
  const [deleting, setDeleting] = useState(false);
  const [redeliverTargetIds, setRedeliverTargetIds] = useState<string[] | null>(null);
  const [redeliverProfileId, setRedeliverProfileId] = useState<string>("");
  const [redeliverMode, setRedeliverMode] = useState<"per_record" | "batch">("per_record");
  const [redeliverEnvelope, setRedeliverEnvelope] = useState(true);
  const [redeliverDestOverride, setRedeliverDestOverride] = useState("");
  const [redeliverBusy, setRedeliverBusy] = useState(false);
  const [exportMenuOpen, setExportMenuOpen] = useState(false);
  const selectAllRef = useRef<HTMLInputElement>(null);
  const exportMenuRef = useRef<HTMLDivElement>(null);
  const reloadRecordsRef = useRef<(() => Promise<void>) | null>(null);

  useEffect(() => {
    if (selectedIds.size === 0) setExportMenuOpen(false);
  }, [selectedIds.size]);

  useEffect(() => {
    if (!exportMenuOpen) return;
    const onPointerDown = (e: PointerEvent) => {
      if (exportMenuRef.current && e.target instanceof Node && !exportMenuRef.current.contains(e.target)) {
        setExportMenuOpen(false);
      }
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") setExportMenuOpen(false);
    };
    window.addEventListener("pointerdown", onPointerDown);
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("pointerdown", onPointerDown);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [exportMenuOpen]);

  useEffect(() => {
    if (query === debouncedQuery) return;
    const timer = window.setTimeout(() => {
      setDebouncedQuery(query);
      setPage(1);
    }, 220);
    return () => window.clearTimeout(timer);
  }, [query, debouncedQuery]);

  const params = new URLSearchParams({
    limit: String(PAGE_SIZE),
    offset: String((page - 1) * PAGE_SIZE),
  });
  if (debouncedQuery.trim()) params.set("query", debouncedQuery.trim());
  if (ruleFilter !== "all") params.set("ruleId", ruleFilter);
  if (datasetFilter !== "all") params.set("datasetName", datasetFilter);
  if (triggerFilter !== "all") params.set("triggerSource", triggerFilter);
  if (errorOnly) params.set("hasDeliveryError", "true");
  if (dateFrom) params.set("dateFrom", dateFrom);
  if (dateTo) params.set("dateTo", dateTo);
  const recordsQuery = params.toString();

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    let inFlight = false;
    let refreshQueued = false;

    const reloadRecords = async () => {
      if (inFlight) {
        refreshQueued = true;
        return;
      }
      inFlight = true;
      setLoading(true);
      do {
        refreshQueued = false;
        try {
          const response = await csrfFetch(`/api/actuator/desktop/data/records?${recordsQuery}`, {
            cache: "no-store",
            signal,
          });
          if (!response.ok) throw new Error(`HTTP ${response.status}`);
          const next: DataCenterQueryResult = await response.json();
          if (signal.aborted) return;
          setData(next);
          setListResult({ query: recordsQuery, failed: false });
          onStatsChange(next.stats);
        } catch {
          if (signal.aborted) return;
          setListResult({ query: recordsQuery, failed: true });
        }
      } while (refreshQueued);
      inFlight = false;
      setLoading(false);
    };

    reloadRecordsRef.current = reloadRecords;
    void reloadRecords();
    const onDataChanged = () => void reloadRecords();
    window.addEventListener("product-hub:data-changed", onDataChanged);
    return () => {
      controller.abort();
      reloadRecordsRef.current = null;
      window.removeEventListener("product-hub:data-changed", onDataChanged);
    };
  }, [recordsQuery, onStatsChange]);

  const matchesQuery = listResult?.query === recordsQuery;
  const hasCurrentResult = matchesQuery && !listResult.failed;
  const loadFailed = matchesQuery && listResult.failed;
  const listLoading = loading || (!hasCurrentResult && !loadFailed);
  const records = hasCurrentResult ? data.records : EMPTY_RECORDS;
  const hasSchemaFilter = ruleFilter !== "all" || datasetFilter !== "all";
  const canUseTableView = hasCurrentResult && hasSchemaFilter && data.columns.length > 0;
  const activeViewMode = viewMode === "table" && canUseTableView ? "table" : "summary";

  useEffect(() => {
    if (!hasSchemaFilter && viewMode === "table") {
      setViewMode("summary");
    }
  }, [hasSchemaFilter, viewMode]);

  const filteredDatasetOptions = useMemo(() => {
    if (ruleFilter === "all") return data.datasetOptions;
    return data.datasetOptions.filter((d) => d.ruleId === ruleFilter);
  }, [data.datasetOptions, ruleFilter]);

  const pageIds = useMemo(() => records.map((r) => r.id), [records]);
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

  const buildFilterPayload = (explicitIds?: string[]) => ({
    ids: explicitIds && explicitIds.length > 0 ? explicitIds : null,
    query: debouncedQuery.trim(),
    ruleId: ruleFilter === "all" ? null : ruleFilter,
    datasetName: datasetFilter === "all" ? null : datasetFilter,
    triggerSource: triggerFilter === "all" ? null : triggerFilter,
    hasDeliveryError: errorOnly ? true : null,
    dateFrom: dateFrom || null,
    dateTo: dateTo || null,
  });

  const handleExport = async (format: "xlsx" | "csv" | "json" | "jsonl", idsOverride?: string[]) => {
    setExportingFmt(format);
    try {
      const chosenIds = idsOverride ?? Array.from(selectedIds);
      const resp = await csrfFetch("/api/actuator/desktop/data/records/export", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          ...buildFilterPayload(chosenIds),
          format,
        }),
      });
      if (!resp.ok) {
        const body = await resp.json().catch(() => null);
        throw new Error(body?.detail ? translateRuntimeMessage(body.detail) : t("导出数据失败"));
      }
      const blob = await resp.blob();
      const cd = resp.headers.get("content-disposition") || "";
      const matchUtf8 = /filename\*=UTF-8''([^;]+)/i.exec(cd);
      const matchPlain = /filename="([^"]+)"/i.exec(cd);
      const filename = matchUtf8 ? decodeURIComponent(matchUtf8[1]) : (matchPlain ? matchPlain[1] : `geefox_data.${format}`);
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = filename;
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      URL.revokeObjectURL(url);
      onNotice({ state: "success", title: t("已导出 {filename}", { filename }) });
    } catch (err) {
      onNotice({
        state: "error",
        title: t("导出数据失败"),
        detail: translateRuntimeMessage(err instanceof Error ? err.message : String(err)),
      });
    } finally {
      setExportingFmt(null);
    }
  };

  const deleteConfirmCacheCount = useMemo(() => {
    if (!deleteConfirm) return 0;
    const targetSet = new Set(deleteConfirm.ids);
    const seen = new Set<string>();
    for (const rec of data.records) {
      if (!targetSet.has(rec.id)) continue;
      for (const ref of rec.cacheRefs ?? []) {
        seen.add(`${ref.profileId || ""}:${ref.key}`);
      }
    }
    return seen.size;
  }, [deleteConfirm, data.records]);

  const openDeleteConfirm = (ids: string[], label: string) => {
    setDeleteWithCache(true);
    setDeleteConfirm({ ids, label });
  };

  const confirmDeleteRecords = async () => {
    if (!deleteConfirm) return;
    setDeleting(true);
    try {
      const resp = await csrfFetch("/api/actuator/desktop/data/records/delete", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ids: deleteConfirm.ids, deleteCache: deleteWithCache }),
      });
      const body = await resp.json().catch(() => null);
      if (!resp.ok) {
        throw new Error(body?.detail ? translateRuntimeMessage(body.detail) : t("删除记录失败"));
      }
      setSelectedIds((prev) => {
        const next = new Set(prev);
        for (const id of deleteConfirm.ids) next.delete(id);
        return next;
      });
      if (detailRecord && deleteConfirm.ids.includes(detailRecord.id)) {
        setDetailRecord(null);
      }
      const deletedCount = body?.deleted ?? deleteConfirm.ids.length;
      const cacheDeleted = Number(body?.cacheDeleted ?? 0);
      const cacheErrors = Array.isArray(body?.cacheErrors) ? (body.cacheErrors as string[]) : [];
      setDeleteConfirm(null);
      if (cacheErrors.length > 0) {
        onNotice({
          state: "warning",
          title: t("已删除 {count} 条数据记录（部分缓存清理失败）", { count: deletedCount }),
          detail: cacheErrors.map((e) => translateRuntimeMessage(e)).join(t("；")),
        });
      } else {
        onNotice({
          state: "success",
          title: cacheDeleted > 0
            ? t("已删除 {count} 条数据记录，并清理 {cacheCount} 条关联缓存", {
                count: deletedCount,
                cacheCount: cacheDeleted,
              })
            : t("已删除 {count} 条数据记录", { count: deletedCount }),
        });
      }
      void reloadRecordsRef.current?.();
    } catch (err) {
      onNotice({
        state: "error",
        title: t("删除记录失败"),
        detail: translateRuntimeMessage(err instanceof Error ? err.message : String(err)),
      });
    } finally {
      setDeleting(false);
    }
  };

  const openRedeliverModal = (ids: string[]) => {
    if (outputTargets.length === 0) {
      onNotice({
        state: "warning",
        title: t("尚未配置外部输出连接器"),
        detail: t("请先添加 Kafka、RabbitMQ、Redis Stream 或 Webhook 连接器。"),
      });
      onOpenOutputTargets("kafka");
      return;
    }
    setRedeliverTargetIds(ids);
    setRedeliverProfileId(outputTargets[0]?.id ?? "");
    setRedeliverDestOverride("");
  };

  const submitRedeliver = async () => {
    if (!redeliverTargetIds?.length || !redeliverProfileId) return;
    const profile = outputTargets.find((target) => target.id === redeliverProfileId);
    const overrides: Record<string, string> = {};
    const ov = redeliverDestOverride.trim();
    if (ov && profile) {
      if (profile.kind === "kafka") overrides.topic = ov;
      else if (profile.kind === "rabbitmq") overrides.routingKey = ov;
      else if (profile.kind === "redis_stream") overrides.streamKey = ov;
      else if (profile.kind === "webhook") overrides.url = ov;
    }
    setRedeliverBusy(true);
    try {
      const resp = await csrfFetch("/api/actuator/desktop/data/records/redeliver", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          ids: redeliverTargetIds,
          targetId: redeliverProfileId,
          deliveryMode: redeliverMode,
          wrapEnvelope: redeliverEnvelope,
          overrides,
        }),
      });
      const body = await resp.json().catch(() => null);
      if (!resp.ok) {
        throw new Error(body?.detail ? translateRuntimeMessage(body.detail) : t("补推外部目标失败"));
      }
      const failedCount = Number(body?.failed || 0);
      const okCount = Number(body?.succeeded || 0);
      if (failedCount > 0) {
        const firstError = body?.receipts?.find((r: DeliveryReceipt) => r.status === "error")?.error;
        onNotice({
          state: "error",
          title: t("补推完成：成功 {ok} 条，失败 {failed} 条", { ok: okCount, failed: failedCount }),
          detail: firstError ? translateRuntimeMessage(firstError) : undefined,
        });
      } else {
        onNotice({
          state: "success",
          title: t("已成功补推 {count} 条记录至 {target}", {
            count: okCount,
            target: profile?.name || t("外部连接器"),
          }),
        });
      }
      if (detailRecord && redeliverTargetIds.includes(detailRecord.id)) {
        const ref = await csrfFetch(`/api/actuator/desktop/data/records/${encodeURIComponent(detailRecord.id)}`);
        if (ref.ok) {
          const refBody = await ref.json();
          if (refBody?.record) setDetailRecord(refBody.record);
        }
      }
      setRedeliverTargetIds(null);
      void reloadRecordsRef.current?.();
    } catch (err) {
      onNotice({
        state: "error",
        title: t("补推失败"),
        detail: translateRuntimeMessage(err instanceof Error ? err.message : String(err)),
      });
    } finally {
      setRedeliverBusy(false);
    }
  };

  const totalPages = Math.max(1, Math.ceil(data.total / PAGE_SIZE));
  const safePage = Math.min(totalPages, Math.max(1, page));
  useEffect(() => {
    if (hasCurrentResult && page > totalPages) setPage(totalPages);
  }, [hasCurrentResult, page, totalPages]);
  const detailIndex = detailRecord ? data.records.findIndex((r) => r.id === detailRecord.id) : -1;
  const selectedProfile = outputTargets.find((target) => target.id === redeliverProfileId) ?? null;

  const hasFilters = Boolean(
    query.trim()
    || ruleFilter !== "all"
    || datasetFilter !== "all"
    || triggerFilter !== "all"
    || errorOnly
    || dateFrom
    || dateTo,
  );

  const resetAllFilters = () => {
    setQuery("");
    setDebouncedQuery("");
    setRuleFilter("all");
    setDatasetFilter("all");
    setTriggerFilter("all");
    setErrorOnly(false);
    setDateFrom("");
    setDateTo("");
    setPage(1);
  };

  return (
    <section className="desktop-page-view desktop-data-view" aria-label={t("数据中心")}>
      <div className="desktop-data-header-row">
        <DesktopPageHeading
          title={t("数据中心")}
          description={t("查看持久化采集数据，支持按字段展开、跨页勾选导出与外部连接器补推。")}
        />
        <div className="flex items-center gap-2 flex-wrap">
          <StudioButton className="studio-button" onClick={() => onOpenOutputTargets()}>
            <Settings2 size={14} aria-hidden="true" /><span>{t("连接器管理 ({count})", { count: outputTargets.length })}</span>
          </StudioButton>
          <StudioButton className="studio-button" disabled={listLoading} onClick={() => void reloadRecordsRef.current?.()}>
            <RefreshCw size={14} className={loading ? "animate-spin" : undefined} aria-hidden="true" /><span>{t("刷新")}</span>
          </StudioButton>
        </div>
      </div>

      {/* Compact 4-column Summary Strip */}
      <div className="desktop-surface-card cf-summary-strip" data-cols="4" role="region" aria-label={t("数据中心概览")}>
        <div className="cf-task-stat" data-tone={data.stats.totalRecords > 0 ? "default" : "muted"}>
          <span className="cf-task-stat-label">
            <span>{t("累计采集条数")}</span>
          </span>
          <strong className="cf-task-stat-value tabular-nums">{formatDataCount(data.stats.totalRecords, locale)}</strong>
        </div>

        <div className="cf-task-stat" data-tone={data.stats.todayRecords > 0 ? "success" : "muted"}>
          <span className="cf-task-stat-label">
            <span className="cf-task-stat-dot" data-tone={data.stats.todayRecords > 0 ? "success" : "idle"} aria-hidden="true" />
            <span>{t("今日新增")}</span>
          </span>
          <strong className="cf-task-stat-value tabular-nums">{formatDataCount(data.stats.todayRecords, locale)}</strong>
        </div>

        <div className="cf-task-stat" data-tone={data.stats.datasetCount > 0 ? "default" : "muted"}>
          <span className="cf-task-stat-label">
            <span>{t("数据集")}</span>
          </span>
          <strong className="cf-task-stat-value tabular-nums">{formatDataCount(data.stats.datasetCount, locale)}</strong>
        </div>

        <button
          type="button"
          className="cf-task-stat cf-task-stat-btn cf-task-stat-total"
          data-active={errorOnly || undefined}
          data-tone={data.stats.deliveryErrorCount > 0 ? "danger" : "muted"}
          aria-pressed={errorOnly}
          aria-label={errorOnly ? t("清除「推送异常」筛选") : t("仅查看推送异常记录")}
          title={t("点击切换仅看外部推送异常记录")}
          onClick={() => {
            setErrorOnly((v) => !v);
            setPage(1);
          }}
        >
          <span className="cf-task-stat-label">
            <span className="cf-task-stat-dot" data-tone={data.stats.deliveryErrorCount > 0 ? "danger" : "idle"} aria-hidden="true" />
            <span>{t("推送异常")}</span>
          </span>
          <strong className="cf-task-stat-value tabular-nums">{formatDataCount(data.stats.deliveryErrorCount, locale)}</strong>
        </button>
      </div>

      {/* Main Table Panel */}
      <div className="desktop-surface-card desktop-task-panel" aria-busy={listLoading}>
        <div className="desktop-data-toolbar">
          <div className="desktop-data-filters">
            <div className="desktop-search-box desktop-data-search">
              <Search size={14} aria-hidden="true" />
              <input
                type="text"
                placeholder={t("搜索内容、流程、数据集或 Run ID...")}
                aria-label={t("搜索采集数据")}
                value={query}
                onChange={(e) => setQuery(e.target.value)}
              />
              {query && (
                <button
                  type="button"
                  className="cf-search-clear"
                  aria-label={t("清空搜索")}
                  title={t("清空搜索")}
                  onClick={() => setQuery("")}
                >
                  <X size={12} aria-hidden="true" />
                </button>
              )}
            </div>

            <StudioSelect
              aria-label={t("按流程筛选")}
              className="desktop-data-filter-select"
              value={ruleFilter}
              onChange={(val: string) => {
                setRuleFilter(val);
                setDatasetFilter("all");
                setPage(1);
              }}
            >
              <StudioSelect.Option value="all">{t("全部流程")}</StudioSelect.Option>
              {data.ruleOptions.map((opt) => (
                <StudioSelect.Option key={opt.ruleId} value={opt.ruleId}>
                  {opt.ruleName} ({formatDataCount(opt.count, locale)})
                </StudioSelect.Option>
              ))}
            </StudioSelect>

            <StudioSelect
              aria-label={t("按数据集筛选")}
              className="desktop-data-filter-select"
              value={datasetFilter}
              onChange={(val: string) => {
                setDatasetFilter(val);
                setPage(1);
              }}
            >
              <StudioSelect.Option value="all">{t("全部数据集")}</StudioSelect.Option>
              {filteredDatasetOptions.map((opt) => (
                <StudioSelect.Option key={`${opt.ruleId}:${opt.datasetName}`} value={opt.datasetName}>
                  {opt.datasetName} ({formatDataCount(opt.count, locale)})
                </StudioSelect.Option>
              ))}
            </StudioSelect>

            <StudioSelect
              aria-label={t("按来源筛选")}
              className="desktop-task-status-filter"
              value={triggerFilter}
              onChange={(val: string) => {
                setTriggerFilter(val);
                setPage(1);
              }}
            >
              <StudioSelect.Option value="all">{t("全部来源")}</StudioSelect.Option>
              <StudioSelect.Option value="manual">{t("任务中心")}</StudioSelect.Option>
              <StudioSelect.Option value="schedule">{t("计划任务")}</StudioSelect.Option>
              <StudioSelect.Option value="studio">{t("编排器")}</StudioSelect.Option>
            </StudioSelect>

            <div className="desktop-data-date-group" aria-label={t("入库日期筛选")}>
              <DatePicker.RangePicker
                className="desktop-data-range-picker"
                format="YYYY-MM-DD"
                separator={t("至")}
                placeholder={[t("开始日期"), t("结束日期")]}
                value={dateFrom && dateTo ? [dateFrom, dateTo] : undefined}
                allowClear
                getPopupContainer={() => document.body}
                inputProps={[{ "aria-label": t("开始日期") }, { "aria-label": t("结束日期") }]}
                onChange={(dateStrings) => {
                  const [from = "", to = ""] = dateStrings ?? [];
                  setDateFrom(from);
                  setDateTo(to);
                  setPage(1);
                }}
              />
            </div>

            <button
              type="button"
              className={`desktop-data-chip ${errorOnly ? "is-active" : ""}`}
              aria-pressed={errorOnly}
              onClick={() => { setErrorOnly((v) => !v); setPage(1); }}
            >
              {t("仅看推送异常")}
            </button>
          </div>

          <div className="desktop-data-toolbar-right">
            <div className="desktop-data-view-toggle" role="group" aria-label={t("展示模式")}>
              <button
                type="button"
                className={activeViewMode === "summary" ? "is-active" : ""}
                aria-pressed={activeViewMode === "summary"}
                onClick={() => setViewMode("summary")}
              >
                <LayoutList size={13} aria-hidden="true" /><span>{t("摘要视图")}</span>
              </button>
              <button
                type="button"
                className={activeViewMode === "table" ? "is-active" : ""}
                aria-pressed={activeViewMode === "table"}
                aria-disabled={!canUseTableView}
                title={
                  !hasSchemaFilter
                    ? t("请先筛选具体流程或数据集以提取字段列")
                    : !canUseTableView
                      ? t("当前筛选结果暂无可展开的字段列")
                      : t("按采集字段展开为结构化表格")
                }
                onClick={() => {
                  if (!canUseTableView) {
                    onNotice({
                      state: "warning",
                      title: !hasSchemaFilter ? t("请先筛选流程或数据集") : t("当前筛选结果暂无可提取的字段列"),
                      detail: !hasSchemaFilter
                        ? t("筛选具体流程或数据集后才能提取字段列并切换至结构化表格。")
                        : undefined,
                    });
                    return;
                  }
                  setViewMode("table");
                }}
              >
                <Table2 size={13} aria-hidden="true" /><span>{t("结构化表格")}</span>
              </button>
            </div>
          </div>
        </div>

        {/* Batch Action Bar */}
        <div className="desktop-data-actionbar">
          <div className="flex items-center gap-2.5 flex-wrap">
            {selectedIds.size > 0 ? (
              <>
                <span className="text-xs tabular-nums">
                  {renderBoldValue(
                    t("已勾选 {count} 条数据（支持跨页保留）", { count: BOLD_TOKEN }),
                    formatDataCount(selectedIds.size, locale),
                  )}
                </span>
                <StudioButton
                  className="studio-button desktop-clear-selection-btn"
                  onClick={() => setSelectedIds(new Set())}
                >
                  <X size={13} aria-hidden="true" /><span>{t("清空勾选")}</span>
                </StudioButton>
              </>
            ) : hasCurrentResult ? (
              <span className="text-xs text-[var(--muted)] tabular-nums">
                {t("共 {total} 条记录 · 勾选后可导出、补推或删除", { total: formatDataCount(data.total, locale) })}
              </span>
            ) : null}
          </div>

          <div className="flex items-center gap-2 flex-wrap">
            <StudioButton
              className={`studio-button ${selectedIds.size === 0 ? "desktop-btn-soft-disabled" : ""}`}
              aria-disabled={selectedIds.size === 0}
              onClick={() => {
                if (selectedIds.size === 0) {
                  onNotice({ state: "warning", title: t("请先勾选要操作的目标") });
                  return;
                }
                openRedeliverModal(Array.from(selectedIds));
              }}
            >
              <Send size={13} aria-hidden="true" /><span>{t("批量补推")}</span>
            </StudioButton>

            <div className="desktop-export-dropdown" ref={exportMenuRef}>
              <StudioButton
                className={`studio-button ${selectedIds.size === 0 || Boolean(exportingFmt) ? "desktop-btn-soft-disabled" : ""}`}
                aria-disabled={selectedIds.size === 0 || Boolean(exportingFmt)}
                aria-haspopup="menu"
                aria-expanded={exportMenuOpen}
                onClick={() => {
                  if (selectedIds.size === 0) {
                    onNotice({ state: "warning", title: t("请先勾选要操作的目标") });
                    return;
                  }
                  if (!exportingFmt) setExportMenuOpen((open) => !open);
                }}
              >
                <Download size={13} aria-hidden="true" />
                <span>{exportingFmt ? t("导出 {format} 中…", { format: exportingFmt.toUpperCase() }) : t("导出")}</span>
                <ChevronDown size={13} aria-hidden="true" />
              </StudioButton>
              {exportMenuOpen && selectedIds.size > 0 && (
                <div className="desktop-export-menu" role="menu" aria-label={t("选择导出格式")}>
                  <button type="button" role="menuitem" onClick={() => { setExportMenuOpen(false); void handleExport("xlsx"); }}>
                    <FileSpreadsheet size={14} aria-hidden="true" /><span>{t("导出 Excel (.xlsx)")}</span>
                  </button>
                  <button type="button" role="menuitem" onClick={() => { setExportMenuOpen(false); void handleExport("csv"); }}>
                    <FileText size={14} aria-hidden="true" /><span>{t("导出 CSV (.csv)")}</span>
                  </button>
                  <button type="button" role="menuitem" onClick={() => { setExportMenuOpen(false); void handleExport("json"); }}>
                    <FileJson size={14} aria-hidden="true" /><span>{t("导出 JSON (.json)")}</span>
                  </button>
                  <button type="button" role="menuitem" onClick={() => { setExportMenuOpen(false); void handleExport("jsonl"); }}>
                    <Braces size={14} aria-hidden="true" /><span>{t("导出 JSONL (.jsonl)")}</span>
                  </button>
                </div>
              )}
            </div>

            <StudioButton
              className={`studio-button desktop-action-danger-btn ${selectedIds.size === 0 ? "desktop-btn-soft-disabled" : ""}`}
              aria-disabled={selectedIds.size === 0}
              onClick={() => {
                if (selectedIds.size === 0) {
                  onNotice({ state: "warning", title: t("请先勾选要操作的目标") });
                  return;
                }
                openDeleteConfirm(Array.from(selectedIds), t("已勾选的 {count} 条采集记录", { count: selectedIds.size }));
              }}
            >
              <Trash2 size={13} aria-hidden="true" /><span>{t("删除")}</span>
            </StudioButton>
          </div>
        </div>

        {/* Data Records Table */}
        <div className="desktop-task-table-scroll" tabIndex={0} role="region" aria-label={t("数据中心列表")} data-empty={records.length === 0}>
          <table className={`desktop-task-table desktop-data-table ${activeViewMode === "summary" ? "cf-data-summary-table" : ""}`}>
            {activeViewMode === "summary" && (
              <colgroup>
                <col className="cf-dc-col-check" />
                <col className="cf-dc-col-flow" />
                <col className="cf-dc-col-preview" />
                <col className="cf-dc-col-source" />
                <col className="cf-dc-col-delivery" />
                <col className="cf-dc-col-time" />
                <col className="cf-dc-col-actions" />
              </colgroup>
            )}
            <thead>
              <tr>
                <th style={{ width: 42 }}>
                  <input
                    ref={selectAllRef}
                    type="checkbox"
                    aria-label={t("全选当前页")}
                    checked={allPageSelected}
                    disabled={pageIds.length === 0}
                    onChange={(e) => toggleSelectAllPage(e.target.checked)}
                  />
                </th>
                {activeViewMode === "summary" ? (
                  <>
                    <th>{t("流程与数据集")}</th>
                    <th>{t("数据摘要")}</th>
                    <th>{t("来源")}</th>
                    <th>{t("外部投递")}</th>
                    <th>{t("入库时间")}</th>
                  </>
                ) : (
                  <>
                    {data.columns.map((col) => (
                      <th key={col}>{col}</th>
                    ))}
                    <th>{t("外部投递")}</th>
                    <th>{t("入库时间")}</th>
                  </>
                )}
                <th className="text-right">{t("操作")}</th>
              </tr>
            </thead>
            <tbody>
              {records.map((rec) => {
                const checked = selectedIds.has(rec.id);
                const latestDeliveries = summarizeDeliveries(rec.deliveries || []).filter((d) => d.kind !== "local_db");
                const payloadObj = rec.payload && typeof rec.payload === "object" && !Array.isArray(rec.payload)
                  ? (rec.payload as Record<string, unknown>)
                  : null;
                return (
                  <tr
                    key={rec.id}
                    onClick={() => {
                      setDetailRecord(rec);
                      setDetailTab("fields");
                    }}
                  >
                    <td onClick={(e) => e.stopPropagation()}>
                      <input
                        type="checkbox"
                        aria-label={t("选择记录 {id}", { id: rec.id })}
                        checked={checked}
                        onChange={(e) => toggleSelectRow(rec.id, e.target.checked)}
                      />
                    </td>

                    {activeViewMode === "summary" ? (
                      <>
                        <td className="cf-cell-task">
                          <div className="cf-task-primary-row">
                            <button
                              type="button"
                              className="cf-task-name-btn"
                              title={rec.ruleName}
                              onClick={(e) => {
                                e.stopPropagation();
                                setDetailRecord(rec);
                                setDetailTab("fields");
                              }}
                            >
                              {rec.ruleName}
                            </button>
                          </div>
                          <div className="cf-task-sub-row">
                            <span className="cf-dataset-token cf-dc-dataset-token" title={rec.datasetName}>
                              <Database size={10} aria-hidden="true" />
                              <span>{rec.datasetName}</span>
                            </span>
                            <span className="cf-task-run-id tabular-nums">#{formatDataCount(rec.recordIndex + 1, locale)}</span>
                          </div>
                        </td>
                        <td className="cf-cell-progress">
                          <div className="cf-dc-preview" title={rec.previewText}>{rec.previewText || "—"}</div>
                        </td>
                        <td>
                          <span className="cf-dc-source-text">
                            {TRIGGER_LABELS[rec.triggerSource] ? t(TRIGGER_LABELS[rec.triggerSource]) : rec.triggerSource}
                          </span>
                        </td>
                      </>
                    ) : (
                      <>
                        {data.columns.map((col) => {
                          const cellVal = payloadObj ? formatCellValue(payloadObj[col]) : "—";
                          return (
                            <td key={col}>
                              <div className="desktop-data-cell" title={cellVal}>{cellVal}</div>
                            </td>
                          );
                        })}
                      </>
                    )}

                    <td>
                      {latestDeliveries.length === 0 ? (
                        <span className="cf-task-rows-empty">{t("仅本地")}</span>
                      ) : (
                        <div className="flex items-center gap-1 flex-wrap">
                          {latestDeliveries.map((d, idx) => {
                            const kindLabel = OUTPUT_TARGET_KIND_LABELS[d.kind as OutputTargetKind];
                            const targetLabel = kindLabel ? t(kindLabel) : d.label || d.kind;
                            return (
                              <span
                                key={`${d.kind}:${idx}`}
                                className={`desktop-badge ${
                                  d.status === "ok"
                                    ? "desktop-badge-success"
                                    : d.status === "error"
                                      ? "desktop-badge-danger"
                                      : "desktop-badge-neutral"
                                }`}
                                title={d.error ? translateRuntimeMessage(d.error) : d.destination || undefined}
                              >
                                {d.status === "error" ? t("{target} 失败", { target: targetLabel }) : targetLabel}
                              </span>
                            );
                          })}
                        </div>
                      )}
                    </td>

                    <td className="cf-cell-time tabular-nums">
                      <time
                        className="cf-task-time-primary"
                        dateTime={rec.emittedAt || undefined}
                        title={formatDateTime(rec.emittedAt, DATE_TIME_FORMAT_OPTIONS)}
                      >
                        {formatDataTimeCompact(rec.emittedAt, locale)}
                      </time>
                    </td>

                    <td className="text-right cf-cell-actions" onClick={(e) => e.stopPropagation()}>
                      <div className="cf-task-row-actions">
                        <StudioButton
                          className="studio-icon-button cf-task-row-btn cf-task-row-detail"
                          title={t("查看详情")}
                          aria-label={t("查看详情 {id}", { id: rec.id })}
                          onClick={() => {
                            setDetailRecord(rec);
                            setDetailTab("fields");
                          }}
                        >
                          <Eye size={14} aria-hidden="true" />
                        </StudioButton>
                        <StudioButton
                          className="studio-icon-button cf-task-row-btn"
                          title={t("补推外部目标")}
                          aria-label={t("补推外部目标 {id}", { id: rec.id })}
                          onClick={() => openRedeliverModal([rec.id])}
                        >
                          <Send size={14} aria-hidden="true" />
                        </StudioButton>
                        <StudioButton
                          className="studio-icon-button cf-task-row-btn cf-task-row-danger"
                          title={t("删除记录")}
                          aria-label={t("删除记录 {id}", { id: rec.id })}
                          onClick={() => openDeleteConfirm([rec.id], t("该条采集记录 ({datasetName})", { datasetName: rec.datasetName }))}
                        >
                          <Trash2 size={14} aria-hidden="true" />
                        </StudioButton>
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>

          {records.length === 0 && (
            <div className="cf-task-empty" role="status">
              {listLoading ? (
                <div className="cf-task-empty-loading">
                  <Loader2 size={15} className="animate-spin" aria-hidden="true" />
                  <span>{t("正在读取采集数据…")}</span>
                </div>
              ) : loadFailed ? (
                <>
                  <p className="cf-task-empty-title">{t("加载数据中心失败")}</p>
                  <StudioButton className="studio-button" onClick={() => void reloadRecordsRef.current?.()}>
                    <span>{t("重试")}</span>
                  </StudioButton>
                </>
              ) : hasFilters || data.stats.totalRecords > 0 ? (
                <>
                  <p className="cf-task-empty-title">{t("没有找到匹配的采集记录")}</p>
                  <p className="cf-task-empty-desc">{t("尝试更换关键词，或重置筛选条件查看全部数据。")}</p>
                  <StudioButton className="studio-button" onClick={resetAllFilters}>
                    <span>{t("重置筛选")}</span>
                  </StudioButton>
                </>
              ) : (
                <>
                  <p className="cf-task-empty-title">{t("暂无采集数据")}</p>
                  <p className="cf-task-empty-desc">{t("运行代码流或计划任务产出结果后，数据会自动汇总到这里。")}</p>
                </>
              )}
            </div>
          )}
        </div>

        {/* Pagination */}
        {hasCurrentResult && data.total > PAGE_SIZE && (
          <StudioPagination
            as="footer"
            className="desktop-data-pagination"
            ariaLabel={t("数据中心分页")}
            page={page}
            totalPages={totalPages}
            totalItems={data.total}
            itemUnit={t("条记录")}
            summary={t("第 {page} / {totalPages} 页 · 共 {total} 条记录", {
              page: safePage,
              totalPages: formatDataCount(totalPages, locale),
              total: formatDataCount(data.total, locale),
            })}
            disabled={loading}
            onPageChange={setPage}
          />
        )}
      </div>

      {/* Record Detail Modal */}
      {detailRecord && (
        <Modal
          visible
          alignCenter
          className="workbench-modal desktop-data-detail-modal"
          title={t("采集数据详情 · {datasetName}", { datasetName: detailRecord.datasetName })}
          getChildrenPopupContainer={() => document.body}
          onCancel={() => setDetailRecord(null)}
          footer={
            <div className="desktop-data-detail-footer">
              <div className="flex items-center gap-1.5">
                <StudioButton
                  className="studio-button"
                  disabled={detailIndex <= 0}
                  onClick={() => {
                    if (detailIndex > 0) setDetailRecord(data.records[detailIndex - 1]);
                  }}
                >
                  <ChevronLeft size={14} /><span>{t("上一条")}</span>
                </StudioButton>
                <StudioButton
                  className="studio-button"
                  disabled={detailIndex < 0 || detailIndex >= data.records.length - 1}
                  onClick={() => {
                    if (detailIndex >= 0 && detailIndex < data.records.length - 1) {
                      setDetailRecord(data.records[detailIndex + 1]);
                    }
                  }}
                >
                  <span>{t("下一条")}</span><ChevronRight size={14} />
                </StudioButton>
              </div>
              <div className="flex items-center gap-1.5">
                <StudioButton
                  className="studio-button desktop-action-danger-btn"
                  onClick={() => openDeleteConfirm([detailRecord.id], t("该条采集记录 ({id})", { id: detailRecord.id }))}
                >
                  {t("删除")}
                </StudioButton>
                <StudioButton className="studio-button" onClick={() => openRedeliverModal([detailRecord.id])}>
                  <Send size={13} /><span>{t("补推外部目标")}</span>
                </StudioButton>
                <StudioButton className="studio-button primary-button" onClick={() => setDetailRecord(null)}>
                  {t("关闭")}
                </StudioButton>
              </div>
            </div>
          }
        >
          <div className="desktop-data-detail-shell">
            <div className="desktop-data-detail-meta">
              <span className="desktop-badge desktop-badge-neutral">{t("流程：{ruleName}", { ruleName: detailRecord.ruleName })}</span>
              <span className="desktop-badge desktop-badge-accent">{t("数据集：{datasetName}", { datasetName: detailRecord.datasetName })}</span>
              <span className="desktop-badge desktop-badge-neutral">
                {t("来源：{source}", {
                  source: TRIGGER_LABELS[detailRecord.triggerSource]
                    ? t(TRIGGER_LABELS[detailRecord.triggerSource])
                    : detailRecord.triggerSource,
                })}
              </span>
              <span className="desktop-badge desktop-badge-neutral tabular-nums">
                {t("入库：{time}", { time: formatDateTime(detailRecord.emittedAt, DATE_TIME_FORMAT_OPTIONS) })}
              </span>
              {detailRecord.triggerSource !== "studio" && (
                <StudioButton
                  className="studio-button"
                  onClick={() => {
                    const rid = detailRecord.runId;
                    setDetailRecord(null);
                    onOpenTaskDetail(rid);
                  }}
                >
                  <ExternalLink size={12} /><span>{t("查看所属任务")}</span>
                </StudioButton>
              )}
            </div>

            {detailRecord.deliveries && detailRecord.deliveries.length > 0 && (
              <div className="desktop-data-deliveries-box">
                <div className="text-xs font-semibold mb-1.5">{t("投递回执")}</div>
                <div className="grid gap-1.5">
                  {detailRecord.deliveries.map((d, idx) => {
                    const kindLabel = OUTPUT_TARGET_KIND_LABELS[d.kind as OutputTargetKind];
                    return (
                      <div key={`${d.kind}-${idx}`} className="desktop-data-delivery-row">
                        <div className="flex items-center gap-1.5 min-w-0">
                          {d.status === "ok"
                            ? <CheckCircle2 size={13} className="text-[var(--success)] shrink-0" />
                            : d.status === "error"
                              ? <XCircle size={13} className="text-[var(--danger)] shrink-0" />
                              : <AlertTriangle size={13} className="text-[var(--muted)] shrink-0" />}
                          <span className="text-xs font-medium">{d.label || (kindLabel ? t(kindLabel) : d.kind)}</span>
                          {d.targetName && <span className="text-xs text-[var(--muted)]">({d.targetName})</span>}
                          {d.destination && <span className="text-xs text-[var(--muted)] truncate">→ {d.destination}</span>}
                          {d.redelivery && <span className="desktop-badge desktop-badge-accent">{t("补推")}</span>}
                        </div>
                        <div className="flex items-center gap-2 shrink-0 text-[11px] tabular-nums text-[var(--muted)]">
                          {d.error && <span className="text-[var(--danger)]">{translateRuntimeMessage(d.error)}</span>}
                          <span>{formatDateTime(d.deliveredAt, DATE_TIME_FORMAT_OPTIONS)}</span>
                        </div>
                      </div>
                    );
                  })}
                </div>
              </div>
            )}

            {detailRecord.cacheRefs && detailRecord.cacheRefs.length > 0 && (
              <div className="desktop-data-deliveries-box">
                <div className="text-xs font-semibold mb-1.5">{t("关联缓存 ({count})", { count: detailRecord.cacheRefs.length })}</div>
                <div className="grid gap-1.5">
                  {detailRecord.cacheRefs.map((ref, idx) => (
                    <div key={`${ref.profileId}-${ref.key}-${idx}`} className="desktop-data-delivery-row">
                      <div className="flex items-center gap-1.5 min-w-0">
                        <span className="desktop-badge desktop-badge-neutral shrink-0">
                          {ref.namespace || "default"}
                        </span>
                        <span className="text-xs font-medium shrink-0">
                          {ref.profileName || ref.driver || t("缓存库")}
                        </span>
                        <code className="text-[11px] text-[var(--muted)] truncate" title={ref.rawKey || ref.key}>
                          {ref.rawKey || ref.key}
                        </code>
                      </div>
                    </div>
                  ))}
                </div>
              </div>
            )}

            <div className="desktop-data-detail-tabs">
              <div className="flex items-center gap-1.5">
                <button
                  type="button"
                  className={detailTab === "fields" ? "is-active" : ""}
                  onClick={() => setDetailTab("fields")}
                >
                  {t("字段视图")}
                </button>
                <button
                  type="button"
                  className={detailTab === "json" ? "is-active" : ""}
                  onClick={() => setDetailTab("json")}
                >
                  {t("原始 JSON")}
                </button>
              </div>
              {detailTab === "fields" && Boolean(detailRecord.payload) && typeof detailRecord.payload === "object" && !Array.isArray(detailRecord.payload) && (
                <StudioButton
                  className="studio-button"
                  onClick={() => {
                    void navigator.clipboard.writeText(JSON.stringify(detailRecord.payload, null, 2));
                    onNotice({ state: "success", title: t("已复制记录 JSON") });
                  }}
                >
                  <Copy size={12} /><span>{t("复制 JSON")}</span>
                </StudioButton>
              )}
            </div>

            {detailTab === "fields" ? (
              detailRecord.payload && typeof detailRecord.payload === "object" && !Array.isArray(detailRecord.payload) ? (
                <div className="desktop-data-fields-table-wrap">
                  <table className="desktop-data-fields-table">
                    <tbody>
                      {Object.entries(detailRecord.payload as Record<string, unknown>).map(([k, v]) => (
                        <tr key={k}>
                          <th>{k}</th>
                          <td>
                            {typeof v === "string" && /^https?:\/\//i.test(v) ? (
                              <a href={v} target="_blank" rel="noreferrer" className="text-[var(--accent-ink)] underline break-all">
                                {v}
                              </a>
                            ) : typeof v === "object" && v !== null ? (
                              <JsonViewer data={v} inline compact defaultExpandDepth={1} maxHeight={220} />
                            ) : (
                              <span className="break-words whitespace-pre-wrap">{formatCellValue(v)}</span>
                            )}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : (
                <JsonViewer
                  data={detailRecord.payload}
                  defaultExpandDepth={3}
                  maxHeight={380}
                  onCopy={() => onNotice({ state: "success", title: t("已复制记录 JSON") })}
                />
              )
            ) : (
              <JsonViewer
                data={detailRecord.payload}
                defaultExpandDepth={3}
                maxHeight={380}
                onCopy={() => onNotice({ state: "success", title: t("已复制记录 JSON") })}
              />
            )}
          </div>
        </Modal>
      )}

      {/* Redeliver Modal */}
      {redeliverTargetIds && (
        <Modal
          visible
          alignCenter
          className="workbench-modal"
          wrapStyle={{ zIndex: 1110 }}
          maskStyle={{ zIndex: 1109 }}
          title={t("补推至外部连接器 ({count} 条)", { count: redeliverTargetIds.length })}
          getChildrenPopupContainer={() => document.body}
          closable={!redeliverBusy}
          onCancel={() => { if (!redeliverBusy) setRedeliverTargetIds(null); }}
          footer={
            <div className="workflow-delete-actions">
              <StudioButton className="studio-button" disabled={redeliverBusy} onClick={() => setRedeliverTargetIds(null)}>
                {t("取消")}
              </StudioButton>
              <StudioButton
                className="studio-button primary-button"
                disabled={redeliverBusy || !redeliverProfileId}
                onClick={() => void submitRedeliver()}
              >
                {redeliverBusy ? <Loader2 size={13} className="animate-spin" /> : <Send size={13} />}
                <span>{redeliverBusy ? t("补推中…") : t("确认补推")}</span>
              </StudioButton>
            </div>
          }
        >
          <div className="grid gap-3">
            <div className="desktop-connector-field">
              <label>{t("目标连接器")}</label>
              <StudioSelect
                value={redeliverProfileId}
                onChange={(val: string) => setRedeliverProfileId(val)}
              >
                {outputTargets.map((target) => (
                  <StudioSelect.Option key={target.id} value={target.id}>
                    {target.name} ({t(OUTPUT_TARGET_KIND_LABELS[target.kind])}{target.summary ? ` · ${target.summary}` : ""})
                  </StudioSelect.Option>
                ))}
              </StudioSelect>
            </div>
            <div className="desktop-connector-field">
              <label>{t("投递粒度")}</label>
              <StudioSelect
                value={redeliverMode}
                onChange={(val: "per_record" | "batch") => setRedeliverMode(val)}
              >
                <StudioSelect.Option value="per_record">{t("逐条发送")}</StudioSelect.Option>
                <StudioSelect.Option value="batch">{t("按批打包发送")}</StudioSelect.Option>
              </StudioSelect>
            </div>
            {selectedProfile && (
              <div className="desktop-connector-field">
                <label>
                  {t("覆盖目标地址 (可选 · {field})", {
                    field:
                      selectedProfile.kind === "kafka"
                        ? "Topic"
                        : selectedProfile.kind === "rabbitmq"
                          ? "Routing Key"
                          : selectedProfile.kind === "redis_stream"
                            ? "Stream Key"
                            : "Webhook URL",
                  })}
                </label>
                <input
                  className="desktop-field-input"
                  placeholder={t("留空则使用连接器默认配置")}
                  value={redeliverDestOverride}
                  onChange={(e) => setRedeliverDestOverride(e.target.value)}
                />
              </div>
            )}
            <div className="desktop-schedule-toggle-row">
              <span>{t("附加任务元数据信封")}</span>
              <Switch size="small" checked={redeliverEnvelope} onChange={setRedeliverEnvelope} />
            </div>
          </div>
        </Modal>
      )}

      {/* Delete Confirmation Modal */}
      {deleteConfirm && (
        <Modal
          visible
          alignCenter
          className="workbench-modal"
          wrapStyle={{ zIndex: 1110 }}
          maskStyle={{ zIndex: 1109 }}
          title={t("删除采集数据")}
          getChildrenPopupContainer={() => document.body}
          closable={!deleting}
          onCancel={() => { if (!deleting) setDeleteConfirm(null); }}
          footer={
            <div className="workflow-delete-actions">
              <StudioButton className="studio-button" disabled={deleting} onClick={() => setDeleteConfirm(null)}>
                {t("取消")}
              </StudioButton>
              <StudioButton className="studio-button danger-button" disabled={deleting} onClick={() => void confirmDeleteRecords()}>
                {deleting ? t("正在删除…") : t("确认删除")}
              </StudioButton>
            </div>
          }
        >
          <p className="m-0">
            {renderBoldValue(
              t("确认永久删除 {target}？", { target: BOLD_TOKEN }),
              deleteConfirm.label,
            )}
          </p>
          <div className="desktop-delete-cache-option">
            <div className="flex items-center justify-between gap-2 flex-wrap">
              <Checkbox
                checked={deleteWithCache}
                disabled={deleting}
                onChange={(checked) => setDeleteWithCache(Boolean(checked))}
              >
                {t("一并删除该数据关联的缓存记录（去重标记）")}
              </Checkbox>
              {deleteConfirmCacheCount > 0 && (
                <span className="desktop-badge desktop-badge-accent">
                  {t("已关联 {count} 条缓存键", { count: deleteConfirmCacheCount })}
                </span>
              )}
            </div>
            <p className="desktop-delete-cache-hint">
              {deleteWithCache
                ? t("将同步清理对应的本地 SQLite / Redis / Memcached 去重缓存；清理后下次运行流程可重新采集这些记录。")
                : t("仅删除数据中心记录并保留去重缓存标记，下次增量运行流程时仍会跳过这些已采集过的条目。")}
            </p>
          </div>
          <p className="mt-2.5 text-xs text-[var(--muted)]">{t("此操作不会影响任务中心与计划任务历史运行记录。")}</p>
        </Modal>
      )}
    </section>
  );
}
