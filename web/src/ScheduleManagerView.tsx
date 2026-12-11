import { useEffect, useState } from "react";
import { Switch } from "@arco-design/web-react";
import {
  AlertTriangle,
  CheckCircle2,
  Clock,
  Globe,
  Loader2,
  Pencil,
  Play,
  Plus,
  Search,
  Trash2,
  X,
  XCircle,
} from "lucide-react";
import { StudioButton } from "@/components/ui/StudioButton";
import { StudioSelect } from "@/components/ui/StudioSelect";
import { StudioPagination } from "@/components/ui/StudioPagination";
import { useI18n } from "@/i18n";
import { DesktopPageHeading } from "./DesktopPageHeading";
import type { DesktopCloseBehavior } from "./desktopPreferences";
import {
  SCHEDULE_MODE_LABELS,
  formatCountdown,
  formatScheduleDateTime,
  type DesktopScheduleRecord,
  type DesktopScheduleStats,
  type MissedScheduleAlert,
  type ScheduleStatus,
} from "./scheduleTypes";

type ScheduleStatusFilter = "all" | ScheduleStatus;

const SCHEDULE_PAGE_SIZE = 20;

const STATUS_OPTIONS: ReadonlyArray<{ value: ScheduleStatusFilter; label: string }> = [
  { value: "all", label: "全部状态" },
  { value: "active", label: "生效中" },
  { value: "paused", label: "已暂停" },
  { value: "completed", label: "已完成" },
  { value: "missed", label: "已错过" },
];

function formatScheduleCount(value: number, locale: string): string {
  const safe = Number.isFinite(value) ? value : 0;
  try {
    return new Intl.NumberFormat(locale).format(safe);
  } catch {
    return String(safe);
  }
}

function ScheduleStatusTag({ status }: { status: ScheduleStatus }) {
  const { t } = useI18n();
  switch (status) {
    case "active":
      return <span className="desktop-badge desktop-badge-success"><Clock size={11} aria-hidden="true" />{t("生效中")}</span>;
    case "paused":
      return <span className="desktop-badge desktop-badge-neutral">{t("已暂停")}</span>;
    case "completed":
      return <span className="desktop-badge desktop-badge-accent"><CheckCircle2 size={11} aria-hidden="true" />{t("已完成")}</span>;
    case "missed":
      return <span className="desktop-badge desktop-badge-warning"><AlertTriangle size={11} aria-hidden="true" />{t("已错过")}</span>;
  }
}

export function ScheduleManagerView({
  schedules,
  stats,
  missedSchedules,
  loading,
  closeBehavior,
  pendingActionId,
  missedActionBusy,
  onCreateSchedule,
  onEditSchedule,
  onToggleEnabled,
  onRunNow,
  onDeleteSchedule,
  onRunMissedSchedules,
  onDismissMissedSchedules,
  onOpenTaskDetail,
  onOpenGeneralSettings,
  onOpenScheduleSettings,
}: {
  schedules: DesktopScheduleRecord[];
  stats: DesktopScheduleStats;
  missedSchedules: MissedScheduleAlert[];
  loading: boolean;
  closeBehavior: DesktopCloseBehavior;
  pendingActionId: string | null;
  missedActionBusy?: boolean;
  onCreateSchedule: () => void;
  onEditSchedule: (schedule: DesktopScheduleRecord) => void;
  onToggleEnabled: (schedule: DesktopScheduleRecord, enabled: boolean) => void;
  onRunNow: (schedule: DesktopScheduleRecord) => void;
  onDeleteSchedule: (schedule: DesktopScheduleRecord) => void;
  onRunMissedSchedules: (scheduleIds?: string[]) => void;
  onDismissMissedSchedules: (scheduleIds?: string[]) => void;
  onOpenTaskDetail: (runId: string) => void;
  onOpenGeneralSettings: () => void;
  onOpenScheduleSettings: () => void;
}) {
  const { t, locale, translateRuntimeMessage } = useI18n();
  const [query, setQuery] = useState("");
  const [statusFilter, setStatusFilter] = useState<ScheduleStatusFilter>("all");
  const [page, setPage] = useState(1);
  const [nowMs, setNowMs] = useState(() => Date.now());

  useEffect(() => {
    const timer = window.setInterval(() => setNowMs(Date.now()), 30000);
    return () => window.clearInterval(timer);
  }, []);

  useEffect(() => {
    setPage(1);
  }, [query, statusFilter]);

  const q = query.trim().toLowerCase();
  const filtered = schedules.filter((sch) => {
    if (statusFilter !== "all" && sch.status !== statusFilter) return false;
    if (!q) return true;
    return (
      sch.name.toLowerCase().includes(q)
      || sch.ruleName.toLowerCase().includes(q)
      || sch.summary.toLowerCase().includes(q)
      || sch.id.toLowerCase().includes(q)
    );
  });

  const totalPages = Math.max(1, Math.ceil(filtered.length / SCHEDULE_PAGE_SIZE));
  const visiblePage = Math.min(page, totalPages);
  const visibleSchedules = filtered.slice((visiblePage - 1) * SCHEDULE_PAGE_SIZE, visiblePage * SCHEDULE_PAGE_SIZE);

  const nextSchedule = schedules.find((s) => s.enabled && s.status === "active" && s.nextRunAt) ?? null;
  const inactiveCount = stats.paused + stats.completed + stats.missed;
  const hasFilters = Boolean(q) || statusFilter !== "all";

  const toggleStatusFilter = (target: ScheduleStatus) => {
    setStatusFilter((prev) => (prev === target ? "all" : target));
  };

  return (
    <section className="desktop-page-view desktop-schedule-view" aria-label={t("计划任务")}>
      <DesktopPageHeading
        title={t("计划任务")}
        description={t("按单次定时、固定间隔、时段窗口或 Cron 自动调度采集流程。")}
      />

      <div className="desktop-surface-card cf-summary-strip" data-cols="4" role="region" aria-label={t("计划任务概览")}>
        <button
          type="button"
          className="cf-task-stat cf-task-stat-btn"
          data-active={statusFilter === "active" || undefined}
          data-tone={stats.active > 0 ? "accent" : "muted"}
          aria-pressed={statusFilter === "active"}
          aria-label={statusFilter === "active" ? t("清除「生效中」筛选") : t("仅查看生效中计划")}
          onClick={() => toggleStatusFilter("active")}
        >
          <span className="cf-task-stat-label">
            <span className="cf-task-stat-dot" data-tone={stats.active > 0 ? "success" : "idle"} aria-hidden="true" />
            <span>{t("生效中")}</span>
          </span>
          <strong className="cf-task-stat-value tabular-nums">{formatScheduleCount(stats.active, locale)}</strong>
        </button>

        <button
          type="button"
          className="cf-task-stat cf-task-stat-btn"
          data-active={statusFilter === "paused" || undefined}
          data-tone={inactiveCount > 0 ? "default" : "muted"}
          aria-pressed={statusFilter === "paused"}
          aria-label={statusFilter === "paused" ? t("清除「已暂停」筛选") : t("仅查看已暂停计划")}
          onClick={() => toggleStatusFilter("paused")}
        >
          <span className="cf-task-stat-label">
            <span className="cf-task-stat-dot" data-tone="idle" aria-hidden="true" />
            <span>{t("暂停 / 结束")}</span>
          </span>
          <strong className="cf-task-stat-value tabular-nums">{formatScheduleCount(inactiveCount, locale)}</strong>
        </button>

        <div className="cf-task-stat" data-tone={stats.totalRuns > 0 ? "default" : "muted"}>
          <span className="cf-task-stat-label">
            <span>{t("累计下发次数")}</span>
          </span>
          <strong className="cf-task-stat-value tabular-nums">{formatScheduleCount(stats.totalRuns, locale)}</strong>
        </div>

        <div className="cf-task-stat cf-task-stat-total" data-tone={nextSchedule?.nextRunAt ? "accent" : "muted"}>
          <span className="cf-task-stat-label">
            <span>{t("下次触发")}</span>
            {nextSchedule?.nextRunAt && (
              <span className="cf-task-stat-sub tabular-nums" title={nextSchedule.name}>
                {formatScheduleDateTime(nextSchedule.nextRunAt)}
              </span>
            )}
          </span>
          <strong
            className="cf-task-stat-value cf-task-stat-value-compact tabular-nums"
            title={nextSchedule?.nextRunAt ? `${nextSchedule.name} · ${formatScheduleDateTime(nextSchedule.nextRunAt)}` : undefined}
          >
            {nextSchedule?.nextRunAt ? formatCountdown(nextSchedule.nextRunAt, nowMs) : t("暂无待触发")}
          </strong>
        </div>
      </div>

      {missedSchedules.length > 0 && (
        <div className="desktop-schedule-missed-alert" role="region" aria-label={t("离线错过计划提醒")}>
          <div className="desktop-schedule-missed-head">
            <div className="flex items-center gap-2 min-w-0">
              <AlertTriangle size={15} className="shrink-0 text-[var(--warning)]" />
              <span className="text-xs font-semibold">
                {t("离线或休眠期间有 {count} 个计划任务错过触发，是否立即补跑 1 次？").replace("{count}", () => String(missedSchedules.length))}
              </span>
            </div>
            <div className="flex items-center gap-1.5 shrink-0">
              <StudioButton className="studio-button" disabled={missedActionBusy} onClick={onOpenScheduleSettings}>
                {t("调度设置")}
              </StudioButton>
              <StudioButton className="studio-button" disabled={missedActionBusy} onClick={() => onDismissMissedSchedules()}>
                {t("全部忽略")}
              </StudioButton>
              <StudioButton
                className="studio-button primary-button"
                disabled={missedActionBusy}
                onClick={() => onRunMissedSchedules()}
              >
                {missedActionBusy ? t("处理中…") : t("全部补跑")}
              </StudioButton>
            </div>
          </div>
          <div className="desktop-schedule-missed-list">
            {missedSchedules.map((item) => (
              <div key={item.scheduleId} className="desktop-schedule-missed-item">
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-1.5 min-w-0">
                    <strong className="text-xs truncate">{item.scheduleName}</strong>
                    {item.reason === "sleep_wake" && <span className="desktop-badge desktop-badge-neutral">{t("休眠唤醒")}</span>}
                    {item.missedCount > 1 && (
                      <span className="desktop-badge desktop-badge-warning">
                        {t("错过 {count} 次").replace("{count}", () => String(item.missedCount))}
                      </span>
                    )}
                  </div>
                  <div className="text-[11px] text-[var(--muted)] truncate">
                    {item.ruleName} · {t("应触发：{time}").replace("{time}", () => formatScheduleDateTime(item.scheduledAt))}
                  </div>
                </div>
                <div className="flex items-center gap-1.5 shrink-0">
                  <StudioButton
                    className="studio-button"
                    disabled={missedActionBusy}
                    onClick={() => onDismissMissedSchedules([item.scheduleId])}
                  >
                    {t("忽略")}
                  </StudioButton>
                  <StudioButton
                    className="studio-button"
                    disabled={missedActionBusy}
                    onClick={() => onRunMissedSchedules([item.scheduleId])}
                  >
                    {t("补跑 1 次")}
                  </StudioButton>
                </div>
              </div>
            ))}
          </div>
        </div>
      )}

      {stats.active > 0 && closeBehavior === "quit" && (
        <div className="desktop-schedule-tray-alert" role="status">
          <div className="flex items-center gap-2 min-w-0">
            <AlertTriangle size={15} className="shrink-0 text-[var(--warning)]" />
            <span className="text-xs">
              {t("当前退出默认行为为「退出程序」，关闭主窗口后计划任务将停止计时；建议改为「最小化程序」保持后台托盘运行。")}
            </span>
          </div>
          <StudioButton className="studio-button shrink-0" onClick={onOpenGeneralSettings}>
            {t("前往设置")}
          </StudioButton>
        </div>
      )}

      <div className="desktop-surface-card desktop-task-panel" aria-busy={loading}>
        <div className="desktop-panel-toolbar">
          <div className="desktop-task-filters">
            <div className="desktop-search-box desktop-task-search">
              <Search size={14} aria-hidden="true" />
              <input
                type="text"
                placeholder={t("搜索计划名称、关联流程或触发规则...")}
                aria-label={t("搜索计划任务")}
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
              aria-label={t("计划状态")}
              className="desktop-task-status-filter"
              value={statusFilter}
              onChange={(val: ScheduleStatusFilter) => setStatusFilter(val)}
            >
              {STATUS_OPTIONS.map((opt) => (
                <StudioSelect.Option key={opt.value} value={opt.value}>{t(opt.label)}</StudioSelect.Option>
              ))}
            </StudioSelect>
          </div>
          <StudioButton className="studio-button primary-button" aria-haspopup="dialog" onClick={onCreateSchedule}>
            <Plus size={14} aria-hidden="true" /><span>{t("新建计划任务")}</span>
          </StudioButton>
        </div>

        <div className="desktop-task-table-scroll" tabIndex={0} role="region" aria-label={t("计划任务列表")} data-empty={filtered.length === 0}>
          <table className="desktop-task-table cf-schedule-table">
            <colgroup>
              <col className="cf-sch-col-status" />
              <col className="cf-sch-col-name" />
              <col className="cf-sch-col-rule" />
              <col className="cf-sch-col-next" />
              <col className="cf-sch-col-last" />
              <col className="cf-sch-col-stats" />
              <col className="cf-sch-col-actions" />
            </colgroup>
            <thead>
              <tr>
                <th>{t("状态")}</th>
                <th>{t("计划与流程")}</th>
                <th>{t("触发规则")}</th>
                <th>{t("下次触发")}</th>
                <th>{t("最近结果")}</th>
                <th className="cf-th-num">{t("触发统计")}</th>
                <th className="text-right">{t("操作")}</th>
              </tr>
            </thead>
            <tbody>
              {visibleSchedules.map((sch) => {
                const busy = pendingActionId === sch.id;
                const toggleDisabled = busy || (sch.status === "completed" && !sch.enabled && sch.mode === "once");
                const customRuntime = sch.runtimeName ? translateRuntimeMessage(sch.runtimeName) : "";
                const showRuntime = Boolean(
                  customRuntime
                  && !customRuntime.includes("无浏览器引擎")
                  && !customRuntime.toLowerCase().includes("http/python"),
                );
                const formattedRuns = formatScheduleCount(sch.runCount, locale);
                const formattedSkips = formatScheduleCount(sch.skipCount, locale);
                const formattedLastRows = formatScheduleCount(sch.lastRunRows ?? 0, locale);

                return (
                  <tr key={sch.id} onClick={() => onEditSchedule(sch)}>
                    <td className="cf-cell-status" onClick={(e) => e.stopPropagation()}>
                      <div className="cf-sch-toggle-cell">
                        <Switch
                          size="small"
                          checked={sch.enabled}
                          disabled={toggleDisabled}
                          aria-label={t("启用计划 {name}").replace("{name}", () => sch.name)}
                          onChange={(checked) => onToggleEnabled(sch, checked)}
                        />
                        <ScheduleStatusTag status={sch.status} />
                      </div>
                    </td>
                    <td className="cf-cell-task">
                      <div className="cf-task-primary-row">
                        <button
                          type="button"
                          className="cf-task-name-btn"
                          title={sch.name}
                          onClick={(e) => {
                            e.stopPropagation();
                            onEditSchedule(sch);
                          }}
                        >
                          {sch.name}
                        </button>
                        {sch.createdBy === "agent" && (
                          <span className="cf-legacy-badge cf-agent-tag">{t("Agent")}</span>
                        )}
                      </div>
                      <div className="cf-task-sub-row">
                        <span className="cf-sch-rule-name" title={sch.ruleName}>{sch.ruleName}</span>
                        {showRuntime && (
                          <span className="cf-task-meta-item" title={customRuntime}>
                            <span>{customRuntime}</span>
                          </span>
                        )}
                        {sch.proxyMode && sch.proxyMode !== "inherit" && (
                          <span className="cf-task-meta-item" title={sch.proxyName || sch.proxyMode}>
                            <Globe size={11} aria-hidden="true" />
                            <span>{sch.proxyName || sch.proxyMode}</span>
                          </span>
                        )}
                      </div>
                    </td>
                    <td className="cf-cell-progress">
                      <div className="cf-sch-summary" title={sch.summary ? translateRuntimeMessage(sch.summary) : sch.summary}>
                        {sch.summary ? translateRuntimeMessage(sch.summary) : sch.summary}
                      </div>
                      <div className="cf-task-time-duration">
                        {t(SCHEDULE_MODE_LABELS[sch.mode])} · {sch.overlapPolicy === "queue" ? t("重叠排队") : t("重叠跳过")}
                      </div>
                    </td>
                    <td className="cf-cell-time tabular-nums">
                      {sch.nextRunAt ? (
                        <>
                          <div className="cf-task-time-primary">{formatScheduleDateTime(sch.nextRunAt)}</div>
                          <div className="cf-task-time-duration" data-active="true">{formatCountdown(sch.nextRunAt, nowMs)}</div>
                        </>
                      ) : (
                        <span className="cf-task-rows-empty">—</span>
                      )}
                    </td>
                    <td className="cf-cell-status" onClick={(e) => e.stopPropagation()}>
                      {sch.lastTriggerStatus === "skipped_overlap" ? (
                        <span className="desktop-badge desktop-badge-warning" title={sch.lastError ? translateRuntimeMessage(sch.lastError) : undefined}>
                          {t("重叠跳过")}
                        </span>
                      ) : sch.lastTriggerStatus === "error" ? (
                        <span className="desktop-badge desktop-badge-danger" title={sch.lastError ? translateRuntimeMessage(sch.lastError) : undefined}>
                          <XCircle size={11} aria-hidden="true" />{t("触发失败")}
                        </span>
                      ) : sch.lastTriggerStatus === "missed" ? (
                        <span className="desktop-badge desktop-badge-warning" title={sch.lastError ? translateRuntimeMessage(sch.lastError) : undefined}>
                          {t("已错过")}
                        </span>
                      ) : sch.lastRunId ? (
                        <button
                          type="button"
                          className="desktop-schedule-run-link"
                          title={t("点击查看最近一次执行任务详情")}
                          onClick={() => onOpenTaskDetail(sch.lastRunId!)}
                        >
                          <span className={`desktop-badge tabular-nums ${
                            sch.lastRunStatus === "completed" ? "desktop-badge-success"
                              : sch.lastRunStatus === "failed" ? "desktop-badge-danger"
                                : "desktop-badge-accent"
                          }`}>
                            {sch.lastRunStatus === "completed"
                              ? t("已完成 · {count} 条").replace("{count}", () => formattedLastRows)
                              : sch.lastRunStatus === "failed"
                                ? t("执行失败")
                                : sch.lastRunStatus
                                  ? translateRuntimeMessage(sch.lastRunStatus)
                                  : t("已下发")}
                          </span>
                        </button>
                      ) : (
                        <span className="cf-task-rows-empty">{t("尚未触发")}</span>
                      )}
                    </td>
                    <td className="cf-cell-num tabular-nums">
                      <div className={sch.runCount > 0 ? "cf-task-rows-value" : "cf-task-rows-zero"}>
                        {sch.runCount === 1 && locale === "en-US"
                          ? t("1 次")
                          : t("{count} 次").replace("{count}", () => formattedRuns)}
                      </div>
                      {sch.skipCount > 0 && (
                        <div className="cf-task-time-duration">
                          {t("跳过 {count} 次").replace("{count}", () => formattedSkips)}
                        </div>
                      )}
                    </td>
                    <td className="text-right cf-cell-actions" onClick={(e) => e.stopPropagation()}>
                      <div className="cf-task-row-actions">
                        <StudioButton
                          className="studio-icon-button cf-task-row-btn cf-task-row-detail"
                          title={t("立即执行")}
                          aria-label={t("立即执行 {name}").replace("{name}", () => sch.name)}
                          disabled={busy}
                          onClick={() => onRunNow(sch)}
                        >
                          {busy ? <Loader2 size={14} className="animate-spin" aria-hidden="true" /> : <Play size={14} aria-hidden="true" />}
                        </StudioButton>
                        <StudioButton
                          className="studio-icon-button cf-task-row-btn"
                          title={t("编辑计划")}
                          aria-label={t("编辑计划 {name}").replace("{name}", () => sch.name)}
                          disabled={busy}
                          onClick={() => onEditSchedule(sch)}
                        >
                          <Pencil size={14} aria-hidden="true" />
                        </StudioButton>
                        <StudioButton
                          className="studio-icon-button cf-task-row-btn cf-task-row-danger"
                          title={t("删除计划")}
                          aria-label={t("删除计划 {name}").replace("{name}", () => sch.name)}
                          disabled={busy}
                          onClick={() => onDeleteSchedule(sch)}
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

          {filtered.length === 0 && (
            <div className="cf-task-empty" role="status">
              {loading ? (
                <div className="cf-task-empty-loading">
                  <Loader2 size={15} className="animate-spin" aria-hidden="true" />
                  <span>{t("正在加载计划任务…")}</span>
                </div>
              ) : hasFilters ? (
                <>
                  <p className="cf-task-empty-title">{t("没有找到匹配的计划任务")}</p>
                  <p className="cf-task-empty-desc">{t("尝试更换关键词，或清除状态筛选查看全部计划。")}</p>
                  <StudioButton
                    className="studio-button"
                    onClick={() => {
                      setQuery("");
                      setStatusFilter("all");
                    }}
                  >
                    <span>{t("重置筛选")}</span>
                  </StudioButton>
                </>
              ) : (
                <>
                  <p className="cf-task-empty-title">{t("暂无计划任务")}</p>
                  <p className="cf-task-empty-desc">{t("新建定时或周期计划，让采集流程按时自动运行。")}</p>
                  <StudioButton className="studio-button primary-button" onClick={onCreateSchedule}>
                    <Plus size={14} aria-hidden="true" /><span>{t("新建计划任务")}</span>
                  </StudioButton>
                </>
              )}
            </div>
          )}
        </div>
        {totalPages > 1 && (
          <StudioPagination
            as="footer"
            className="desktop-pagination"
            ariaLabel={t("计划任务分页")}
            page={visiblePage}
            totalPages={totalPages}
            totalItems={filtered.length}
            itemUnit={t("条计划")}
            onPageChange={setPage}
          />
        )}
      </div>
    </section>
  );
}
