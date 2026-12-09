import { useState } from "react";
import {
  AlertTriangle,
  ArrowLeft,
  CalendarClock,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Code2,
  Database,
  Globe,
  Loader2,
  Play,
  Square,
  Trash2,
  XCircle,
} from "lucide-react";
import { StudioButton } from "@/components/ui/StudioButton";
import { useI18n } from "@/i18n";
import {
  DesktopTaskStatusBadge,
  isActiveTaskStatus,
  type DesktopTaskAction,
  type DesktopTaskDetail,
  type DesktopTaskSummary,
} from "./DesktopViews";
import { isCodeFlowWorkflow } from "./codeFlowTypes";
import { formatDuration } from "./formatDuration";
import { StageTimeline } from "./StageTimeline";

export function TaskDetailView({
  task,
  loading = false,
  pendingAction,
  canOpenFlow,
  canRerun,
  onBack,
  onOpenFlow,
  onRerun,
  onTaskAction,
  onDeleteTask,
}: {
  task: DesktopTaskDetail | null;
  loading?: boolean;
  pendingAction: { runId: string; action: DesktopTaskAction } | null;
  canOpenFlow: boolean;
  canRerun: boolean;
  onBack: () => void;
  onOpenFlow?: () => void;
  onRerun?: () => void;
  onTaskAction: (task: DesktopTaskSummary, action: Exclude<DesktopTaskAction, "delete">) => void;
  onDeleteTask: (task: DesktopTaskSummary) => void;
}) {
  const { formatDateTime, translateRuntimeMessage } = useI18n();
  const [expandedTraceIdx, setExpandedTraceIdx] = useState<Record<number, boolean>>({});
  const [expandedDatasets, setExpandedDatasets] = useState<Record<string, boolean>>({});

  if (loading && !task) {
    return (
      <section className="desktop-page-view cf-detail-view" aria-label="任务执行详情">
        <div className="cf-state-card" role="status">
          <Loader2 size={18} className="animate-spin text-[var(--accent)]" />
          <span>正在读取任务详情…</span>
        </div>
      </section>
    );
  }

  if (!task) {
    return (
      <section className="desktop-page-view cf-detail-view" aria-label="任务执行详情">
        <header className="cf-detail-header">
          <StudioButton type="button" className="studio-button" onClick={onBack}>
            <ArrowLeft size={14} />
            <span>返回任务中心</span>
          </StudioButton>
        </header>
        <div className="cf-empty-box">未找到该任务记录。</div>
      </section>
    );
  }

  const active = isActiveTaskStatus(task.status);
  const isCodeFlow = task.flowKind === "code" || isCodeFlowWorkflow(task.workflowSnapshot);
  const stages = task.stages ?? [];
  const traces = task.traces ?? [];
  const datasetEntries = Object.entries(task.datasets ?? {});
  const stopping = pendingAction?.runId === task.runId && pendingAction.action === "stop";

  return (
    <section className="desktop-page-view cf-detail-view" aria-label={`任务详情 ${task.ruleName}`}>
      <header className="cf-detail-header">
        <div className="cf-detail-header-left">
          <StudioButton type="button" className="studio-button shrink-0" onClick={onBack}>
            <ArrowLeft size={14} />
            <span>返回任务中心</span>
          </StudioButton>
          <div className="min-w-0">
            <div className="flex items-center gap-2 flex-wrap">
              <h2 className="text-[16px] font-bold truncate m-0">{task.ruleName}</h2>
              <DesktopTaskStatusBadge task={task} />
              <span className={`desktop-badge ${isCodeFlow ? "desktop-badge-accent" : "desktop-badge-neutral"}`}>
                {isCodeFlow ? "代码流" : "旧版流"}
              </span>
              <code className="cf-chip-muted">#{task.runId}</code>
            </div>
            <div className="flex items-center gap-3 flex-wrap mt-1 cf-meta-text tabular-nums">
              <span>提交：{task.queuedAt ? formatDateTime(task.queuedAt) : "—"}</span>
              <span>耗时：{task.durationMs > 0 ? formatDuration(task.durationMs) : active ? "运行中" : "—"}</span>
              <span>采集：{task.totalRows} 条</span>
              {task.scheduleName && (
                <span className="inline-flex items-center gap-1">
                  <CalendarClock size={11} /> {task.scheduleName}
                </span>
              )}
              {task.proxyName && (
                <span className="inline-flex items-center gap-1">
                  <Globe size={11} /> {translateRuntimeMessage(task.proxyName)}
                </span>
              )}
            </div>
          </div>
        </div>

        <div className="cf-detail-header-actions">
          {canOpenFlow && onOpenFlow && (
            <StudioButton type="button" className="studio-button" onClick={onOpenFlow}>
              <Code2 size={14} />
              <span>打开流程</span>
            </StudioButton>
          )}
          {canRerun && onRerun && (
            <StudioButton type="button" className="studio-button primary-button" onClick={onRerun}>
              <Play size={14} />
              <span>再次运行</span>
            </StudioButton>
          )}
          {active ? (
            <StudioButton
              type="button"
              className="studio-button !text-[var(--danger)]"
              disabled={pendingAction !== null}
              onClick={() => onTaskAction(task, "stop")}
            >
              {stopping ? <Loader2 size={14} className="animate-spin" /> : <Square size={14} />}
              <span>{task.status === "queued" ? "取消排队" : "中断运行"}</span>
            </StudioButton>
          ) : (
            <StudioButton
              type="button"
              className="studio-button !text-[var(--danger)]"
              disabled={pendingAction !== null}
              onClick={() => onDeleteTask(task)}
            >
              <Trash2 size={14} />
              <span>删除</span>
            </StudioButton>
          )}
        </div>
      </header>

      <div className="desktop-surface-card p-5 space-y-4">
        {isCodeFlow ? (
          <StageTimeline
            stages={stages}
            running={active}
            status={task.status}
            durationMs={task.durationMs}
            error={task.errorMessage}
            datasets={task.datasets}
            emptyTitle={task.status === "queued" ? "任务排队中" : "暂无阶段记录"}
            emptyHint={task.status === "queued" ? "等待执行队列调度…" : "该任务未上报业务阶段。"}
          />
        ) : (
          <div className="space-y-4">
            {task.errorMessage && (
              <div className="cf-error-banner" role="alert">
                <AlertTriangle size={15} className="shrink-0 mt-0.5" />
                <div className="min-w-0 flex-1">
                  <strong>执行异常</strong>
                  <pre>{translateRuntimeMessage(task.errorMessage)}</pre>
                </div>
              </div>
            )}

            <div>
              <h3 className="text-sm font-semibold mb-2">执行步骤 ({traces.length})</h3>
              {traces.length === 0 ? (
                <div className="cf-inline-empty">{active ? "任务执行中…" : "暂无步骤记录。"}</div>
              ) : (
                <div className="space-y-2">
                  {traces.map((tr, idx) => {
                    const open = Boolean(expandedTraceIdx[idx]);
                    const ok = tr.status === "success" || tr.status === "skipped";
                    return (
                      <div key={`${tr.nodeId}_${idx}`} className="cf-snapshot-item">
                        <div className="cf-snapshot-head">
                          <button
                            type="button"
                            className="cf-disclosure-btn flex-1 min-w-0"
                            aria-expanded={open}
                            onClick={() => setExpandedTraceIdx((p) => ({ ...p, [idx]: !p[idx] }))}
                          >
                            {open ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
                            {ok ? (
                              <CheckCircle2 size={13} className="text-[var(--success)] shrink-0" />
                            ) : (
                              <XCircle size={13} className="text-[var(--danger)] shrink-0" />
                            )}
                            <strong className="truncate">{tr.slug || tr.nodeId}</strong>
                            <code className="cf-meta-text">{tr.nodeType}</code>
                          </button>
                          <span className="cf-meta-text tabular-nums shrink-0">{formatDuration(tr.durationMs)}</span>
                        </div>
                        {open && (
                          <div className="mt-2 space-y-2">
                            {tr.error && <pre className="cf-stage-error-pre">{translateRuntimeMessage(tr.error)}</pre>}
                            {tr.output !== undefined && (
                              <pre className="cf-stage-log-pre">{JSON.stringify(tr.output, null, 2)}</pre>
                            )}
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              )}
            </div>

            {datasetEntries.length > 0 && (
              <div>
                <h3 className="text-sm font-semibold mb-2 flex items-center gap-1.5">
                  <Database size={14} /> 输出数据集 ({datasetEntries.length})
                </h3>
                <div className="space-y-2">
                  {datasetEntries.map(([dsName, rows]) => {
                    const open = Boolean(expandedDatasets[dsName]);
                    const list = Array.isArray(rows) ? rows : [];
                    return (
                      <div key={dsName} className="cf-preview-card">
                        <button
                          type="button"
                          className="cf-disclosure-btn w-full justify-between"
                          aria-expanded={open}
                          onClick={() => setExpandedDatasets((p) => ({ ...p, [dsName]: !p[dsName] }))}
                        >
                          <span className="inline-flex items-center gap-1.5 min-w-0">
                            {open ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
                            <strong className="truncate">{dsName}</strong>
                          </span>
                          <span className="cf-meta-text tabular-nums">{list.length} 条</span>
                        </button>
                        {open && (
                          <pre className="cf-stage-log-pre mt-1.5">
                            {JSON.stringify(list.slice(0, 5), null, 2)}
                          </pre>
                        )}
                      </div>
                    );
                  })}
                </div>
              </div>
            )}
          </div>
        )}
      </div>
    </section>
  );
}
