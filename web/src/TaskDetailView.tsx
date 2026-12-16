import { useEffect, useState } from "react";
import { Input } from "@arco-design/web-react";
import {
  AlertCircle,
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
  RefreshCw,
  ShieldAlert,
  Square,
  Trash2,
  X,
  XCircle,
} from "lucide-react";
import { StudioButton } from "@/components/ui/StudioButton";
import { useI18n } from "@/i18n";
import type { HumanCheckpointPrompt } from "@/protocol/types";
import {
  DesktopTaskStatusBadge,
  isActiveTaskStatus,
  type DesktopTaskAction,
  type DesktopTaskDetail,
  type DesktopTaskSummary,
} from "./DesktopViews";
import { isCodeFlowWorkflow } from "./codeFlowTypes";
import { formatDuration } from "./formatDuration";
import { LiveBrowserPreview } from "./LiveBrowserPreview";
import { StageTimeline } from "./StageTimeline";
import { csrfFetch } from "./csrfClient";

export function PendingCheckpointCard({
  checkpoint,
  onResolved,
}: {
  checkpoint: HumanCheckpointPrompt;
  onResolved?: () => void;
}) {
  const { t, translateRuntimeMessage } = useI18n();
  const [formValues, setFormValues] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    const defaults: Record<string, string> = {};
    for (const field of checkpoint.inputFields ?? []) {
      if (field.key) defaults[field.key] = String(field.default ?? "");
    }
    setFormValues(defaults);
    setError("");
    setBusy(false);
  }, [checkpoint.checkpointId, checkpoint.inputFields]);

  const resolve = async (action: "resume" | "cancel") => {
    if (action === "resume") {
      for (const field of checkpoint.inputFields ?? []) {
        if (field.required && !(formValues[field.key] ?? "").trim()) {
          setError(`请填写必填项「${field.label || field.key}」。`);
          return;
        }
      }
    }
    setBusy(true);
    setError("");
    try {
      const resp = await csrfFetch(
        `/api/actuator/human-checkpoints/${encodeURIComponent(checkpoint.checkpointId)}/resolve`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ action, userInputs: formValues }),
        },
      );
      if (!resp.ok) {
        const data = await resp.json().catch(() => null);
        throw new Error(
          typeof data?.detail === "string"
            ? translateRuntimeMessage(data.detail)
            : t("提交失败（HTTP {status}）", { status: resp.status }),
        );
      }
      window.dispatchEvent(
        new CustomEvent("geefox:human-checkpoint-resolved", {
          detail: { checkpointId: checkpoint.checkpointId, action },
        }),
      );
      onResolved?.();
    } catch (err) {
      setError(err instanceof Error ? translateRuntimeMessage(err.message) : t("无法联系执行器继续流程。"));
    } finally {
      setBusy(false);
    }
  };

  const title = checkpoint.title ? translateRuntimeMessage(checkpoint.title) : t("等待人工完成操作");
  const instructions = checkpoint.instructions ? translateRuntimeMessage(checkpoint.instructions) : "";
  const nodeLabel = checkpoint.nodeLabel ? translateRuntimeMessage(checkpoint.nodeLabel) : "";

  return (
    <section className="cf-checkpoint-card" role="region" aria-label={title}>
      <div className="cf-checkpoint-card-head">
        <div className="flex items-start gap-2 min-w-0">
          <ShieldAlert size={17} className="shrink-0 text-[var(--warning)] mt-0.5" />
          <div className="min-w-0 space-y-1">
            <strong className="text-[13.5px] block">{title}</strong>
            <div className="flex items-center gap-2 flex-wrap cf-meta-text">
              {nodeLabel && <span>当前节点：{nodeLabel}</span>}
              {checkpoint.pageUrl && <code className="cf-chip-muted truncate max-w-full">{checkpoint.pageUrl}</code>}
            </div>
          </div>
        </div>
        <span className="desktop-badge desktop-badge-warning shrink-0">等待人工介入</span>
      </div>

      {instructions && <p className="m-0 text-[12.5px] text-[var(--fg)] leading-relaxed">{instructions}</p>}

      {(checkpoint.inputFields?.length ?? 0) > 0 && (
        <div className="cf-form-grid-2">
          {checkpoint.inputFields.map((field) => (
            <label key={field.key} className="cf-field">
              <span>
                {field.label || field.key}
                {field.required && <span className="text-[var(--danger)]"> *</span>}
              </span>
              <Input
                size="small"
                value={formValues[field.key] ?? ""}
                placeholder={field.placeholder}
                disabled={busy}
                onChange={(val) => setFormValues((prev) => ({ ...prev, [field.key]: val }))}
              />
            </label>
          ))}
        </div>
      )}

      {error && (
        <div className="cf-alert-bar is-error" role="alert">
          <AlertCircle size={14} className="shrink-0" />
          <span>{error}</span>
        </div>
      )}

      <div className="cf-checkpoint-card-actions">
        <StudioButton
          type="button"
          className="studio-button"
          disabled={busy}
          onClick={() => void resolve("cancel")}
        >
          <X size={13} />
          <span>{t("中止流程")}</span>
        </StudioButton>
        <StudioButton
          type="button"
          className="studio-button primary-button"
          disabled={busy}
          onClick={() => void resolve("resume")}
        >
          {busy ? <Loader2 size={13} className="animate-spin" /> : <Play size={13} />}
          <span>{t("已完成操作，继续执行")}</span>
        </StudioButton>
      </div>
    </section>
  );
}

export function TaskDetailView({
  task,
  targetRunId,
  loading = false,
  error = null,
  pendingCheckpoint = null,
  pendingAction,
  canOpenFlow,
  canRerun,
  onBack,
  onRetry,
  onOpenFlow,
  onRerun,
  onTaskAction,
  onDeleteTask,
  onCheckpointResolved,
}: {
  task: DesktopTaskDetail | null;
  targetRunId?: string | null;
  loading?: boolean;
  error?: string | null;
  pendingCheckpoint?: HumanCheckpointPrompt | null;
  pendingAction: { runId: string; action: DesktopTaskAction } | null;
  canOpenFlow: boolean;
  canRerun: boolean;
  onBack: () => void;
  onRetry?: () => void;
  onOpenFlow?: () => void;
  onRerun?: () => void;
  onTaskAction: (task: DesktopTaskSummary, action: Exclude<DesktopTaskAction, "delete">) => void;
  onDeleteTask: (task: DesktopTaskSummary) => void;
  onCheckpointResolved?: () => void;
}) {
  const { formatDateTime, translateRuntimeMessage } = useI18n();
  const [expandedTraceIdx, setExpandedTraceIdx] = useState<Record<number, boolean>>({});
  const [expandedDatasets, setExpandedDatasets] = useState<Record<string, boolean>>({});
  const [retainedSessionId, setRetainedSessionId] = useState<string | null>(null);

  // Strictly block rendering or acting on stale Task A when targetRunId points to Task B
  const matchedTask = task && (!targetRunId || task.runId === targetRunId) ? task : null;

  useEffect(() => {
    setExpandedTraceIdx({});
    setExpandedDatasets({});
    setRetainedSessionId(null);
  }, [targetRunId]);

  useEffect(() => {
    if (matchedTask?.sessionId && matchedTask.runtimeId !== "rt_none" && isActiveTaskStatus(matchedTask.status)) {
      setRetainedSessionId(matchedTask.sessionId);
    }
  }, [matchedTask?.sessionId, matchedTask?.runtimeId, matchedTask?.status]);

  if (loading && !matchedTask) {
    return (
      <section className="desktop-page-view cf-detail-view" aria-label="任务执行详情">
        <header className="cf-detail-header">
          <StudioButton type="button" className="studio-button" onClick={onBack}>
            <ArrowLeft size={14} />
            <span>返回任务中心</span>
          </StudioButton>
          {targetRunId && <code className="cf-chip-muted">#{targetRunId}</code>}
        </header>
        <div className="cf-state-card" role="status">
          <Loader2 size={18} className="animate-spin text-[var(--accent)]" />
          <span>正在读取任务详情…</span>
        </div>
      </section>
    );
  }

  if (!matchedTask && error) {
    return (
      <section className="desktop-page-view cf-detail-view" aria-label="任务执行详情">
        <header className="cf-detail-header">
          <StudioButton type="button" className="studio-button" onClick={onBack}>
            <ArrowLeft size={14} />
            <span>返回任务中心</span>
          </StudioButton>
          {targetRunId && <code className="cf-chip-muted">#{targetRunId}</code>}
        </header>
        <div className="desktop-surface-card p-6 flex flex-col items-center gap-3 text-center" role="alert">
          <AlertCircle size={22} className="text-[var(--danger)]" />
          <strong className="text-sm">任务详情加载失败</strong>
          <p className="cf-meta-text m-0 max-w-md">{error}</p>
          <div className="flex items-center gap-2 mt-1">
            <StudioButton type="button" className="studio-button" onClick={onBack}>
              <span>返回任务中心</span>
            </StudioButton>
            {onRetry && (
              <StudioButton type="button" className="studio-button primary-button" onClick={onRetry}>
                <RefreshCw size={13} />
                <span>重试</span>
              </StudioButton>
            )}
          </div>
        </div>
      </section>
    );
  }

  if (!matchedTask) {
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

  const active = isActiveTaskStatus(matchedTask.status);
  const isCodeFlow = matchedTask.flowKind === "code" || isCodeFlowWorkflow(matchedTask.workflowSnapshot);
  const stages = matchedTask.stages ?? [];
  const traces = matchedTask.traces ?? [];
  const datasetEntries = Object.entries(matchedTask.datasets ?? {});
  const stopping = pendingAction?.runId === matchedTask.runId && pendingAction.action === "stop";
  const effectiveCheckpoint = matchedTask.activeCheckpoint ?? pendingCheckpoint ?? null;
  const previewSessionId =
    matchedTask.runtimeId !== "rt_none"
      ? (active ? (matchedTask.sessionId || retainedSessionId) : retainedSessionId)
      : null;
  const showLivePreview = Boolean(previewSessionId && matchedTask.runtimeId !== "rt_none");

  const durationLabel =
    matchedTask.durationMs > 0
      ? formatDuration(matchedTask.durationMs)
      : matchedTask.status === "queued"
        ? "排队中"
        : active
          ? "运行中"
          : "—";

  return (
    <section className="desktop-page-view cf-detail-view" aria-label={`任务详情 ${matchedTask.ruleName}`}>
      <header className="cf-detail-header">
        <div className="cf-detail-header-left">
          <StudioButton type="button" className="studio-button shrink-0" onClick={onBack}>
            <ArrowLeft size={14} />
            <span>返回任务中心</span>
          </StudioButton>
          <div className="min-w-0">
            <div className="flex items-center gap-2 flex-wrap">
              <h2 className="text-[16px] font-bold truncate m-0">{matchedTask.ruleName}</h2>
              <DesktopTaskStatusBadge task={matchedTask} />
              <span className={`desktop-badge ${isCodeFlow ? "desktop-badge-accent" : "desktop-badge-neutral"}`}>
                {isCodeFlow ? "代码流" : "旧版流"}
              </span>
              <code className="cf-chip-muted">#{matchedTask.runId}</code>
            </div>
            <div className="flex items-center gap-3 flex-wrap mt-1 cf-meta-text tabular-nums">
              <span>提交：{matchedTask.queuedAt ? formatDateTime(matchedTask.queuedAt) : "—"}</span>
              <span>耗时：{durationLabel}</span>
              <span>采集：{matchedTask.totalRows} 条</span>
              {matchedTask.scheduleName && (
                <span className="inline-flex items-center gap-1">
                  <CalendarClock size={11} /> {matchedTask.scheduleName}
                </span>
              )}
              {matchedTask.proxyName && (
                <span className="inline-flex items-center gap-1">
                  <Globe size={11} /> {translateRuntimeMessage(matchedTask.proxyName)}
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
              onClick={() => onTaskAction(matchedTask, "stop")}
            >
              {stopping ? <Loader2 size={14} className="animate-spin" /> : <Square size={14} />}
              <span>{matchedTask.status === "queued" ? "取消排队" : "中断运行"}</span>
            </StudioButton>
          ) : (
            <StudioButton
              type="button"
              className="studio-button !text-[var(--danger)]"
              disabled={pendingAction !== null}
              onClick={() => onDeleteTask(matchedTask)}
            >
              <Trash2 size={14} />
              <span>删除</span>
            </StudioButton>
          )}
        </div>
      </header>

      {effectiveCheckpoint && (
        <PendingCheckpointCard
          checkpoint={effectiveCheckpoint}
          onResolved={onCheckpointResolved}
        />
      )}

      <div className={showLivePreview ? "cf-task-live-grid" : undefined}>
        {showLivePreview && previewSessionId && (
          <div className="cf-task-live-preview-col">
            <LiveBrowserPreview
              sessionId={previewSessionId}
              active={active}
              awaitingHuman={Boolean(effectiveCheckpoint)}
              title={`实时浏览器画面 · ${matchedTask.runtimeName || matchedTask.runtimeId}`}
            />
          </div>
        )}

        <div className="desktop-surface-card p-5 space-y-4 min-w-0">
          {isCodeFlow ? (
            <StageTimeline
              stages={stages}
              running={active}
              status={matchedTask.status}
              durationMs={matchedTask.durationMs}
              error={matchedTask.errorMessage}
              datasets={matchedTask.datasets}
              emptyTitle={matchedTask.status === "queued" ? "任务排队中" : "暂无阶段记录"}
              emptyHint={matchedTask.status === "queued" ? "等待执行队列调度…" : "该任务未上报业务阶段。"}
            />
          ) : (
            <div className="space-y-4">
              {matchedTask.errorMessage && (
                <div className="cf-error-banner" role="alert">
                  <AlertTriangle size={15} className="shrink-0 mt-0.5" />
                  <div className="min-w-0 flex-1">
                    <strong>执行异常</strong>
                    <pre>{translateRuntimeMessage(matchedTask.errorMessage)}</pre>
                  </div>
                </div>
              )}

              <div>
                <h3 className="text-sm font-semibold mb-2">执行步骤 ({traces.length})</h3>
                {traces.length === 0 ? (
                  <div className="cf-inline-empty">
                    {matchedTask.status === "queued"
                      ? "任务排队中，等待调度…"
                      : active
                        ? "任务执行中…"
                        : "暂无步骤记录。"}
                  </div>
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
      </div>
    </section>
  );
}
