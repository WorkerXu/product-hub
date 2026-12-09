import { useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Database,
  FlaskConical,
  Globe,
  Loader2,
  SkipForward,
  Terminal,
  XCircle,
} from "lucide-react";
import { formatDuration } from "./formatDuration";
import type { CodeFlowHttpStats, CodeFlowStage, CodeFlowStageLog } from "./codeFlowTypes";

function stageStatusMeta(status: string) {
  switch (status) {
    case "completed":
      return { label: "已完成", tone: "success", Icon: CheckCircle2 };
    case "running":
      return { label: "运行中", tone: "accent", Icon: Loader2, spin: true };
    case "failed":
    case "error":
      return { label: "失败", tone: "danger", Icon: XCircle };
    case "skipped":
      return { label: "已跳过", tone: "neutral", Icon: SkipForward };
    default:
      return { label: status || "等待中", tone: "neutral", Icon: Loader2 };
  }
}

function formatMetricValue(val: unknown): string {
  if (val === null || val === undefined) return "—";
  if (typeof val === "number" || typeof val === "boolean" || typeof val === "string") return String(val);
  try {
    return JSON.stringify(val);
  } catch {
    return String(val);
  }
}

function formatLogLine(entry: CodeFlowStageLog): string {
  const ts = entry.timestamp ? entry.timestamp.replace(/^.*T/, "").replace(/\..*$/, "") : "";
  const lvl = (entry.level || "info").toUpperCase();
  const fields = entry.fields && Object.keys(entry.fields).length > 0
    ? " " + JSON.stringify(entry.fields)
    : "";
  return `${ts ? `[${ts}] ` : ""}[${lvl}] ${entry.message}${fields}`;
}

export function StageTimeline({
  stages,
  running = false,
  loading = false,
  dryRun = false,
  status,
  durationMs,
  error,
  httpStats,
  datasets,
  runLogs,
  emptyTitle = "暂无执行记录",
  emptyHint = "点击「试跑」或「运行任务」查看业务阶段进度。",
}: {
  stages: CodeFlowStage[];
  running?: boolean;
  loading?: boolean;
  dryRun?: boolean;
  status?: string;
  durationMs?: number;
  error?: string | null;
  httpStats?: CodeFlowHttpStats | null;
  datasets?: Record<string, unknown[]> | null;
  runLogs?: CodeFlowStageLog[] | null;
  emptyTitle?: string;
  emptyHint?: string;
}) {
  const [expandedStageIds, setExpandedStageIds] = useState<Record<string, boolean>>({});
  const [expandedDatasets, setExpandedDatasets] = useState<Record<string, boolean>>({});
  const [showRunLogs, setShowRunLogs] = useState(false);

  const toggleStage = (id: string) => {
    setExpandedStageIds((prev) => ({ ...prev, [id]: !prev[id] }));
  };

  const toggleDataset = (name: string) => {
    setExpandedDatasets((prev) => ({ ...prev, [name]: !prev[name] }));
  };

  const hasHttpStats = Boolean(
    httpStats
    && ((httpStats.requests ?? 0) > 0 || (httpStats.retries ?? 0) > 0 || (httpStats.errors ?? 0) > 0),
  );
  const datasetEntries = Object.entries(datasets ?? {});

  if (loading && !running && stages.length === 0) {
    return (
      <div className="cf-state-card" role="status" aria-live="polite">
        <Loader2 size={18} className="animate-spin text-[var(--accent)]" />
        <span>正在读取执行阶段…</span>
      </div>
    );
  }

  return (
    <div className="cf-timeline-wrap">
      {(dryRun || hasHttpStats || (status && !running)) && (
        <div className="cf-timeline-summary">
          <div className="cf-timeline-summary-left">
            {dryRun && (
              <span className="cf-pill cf-pill-warning" role="status">
                <FlaskConical size={12} />
                <span>{running ? "试跑中…" : "试跑完成（未写入生产库）"}</span>
              </span>
            )}
            {status && !running && (
              <span
                className={`desktop-badge ${
                  status === "completed"
                    ? "desktop-badge-success"
                    : status === "failed"
                      ? "desktop-badge-danger"
                      : "desktop-badge-neutral"
                }`}
              >
                {status === "completed"
                  ? "执行完成"
                  : status === "failed"
                    ? "执行失败"
                    : status === "stopped"
                      ? "已停止"
                      : status}
              </span>
            )}
            {typeof durationMs === "number" && durationMs > 0 && (
              <span className="cf-meta-text tabular-nums">耗时 {formatDuration(durationMs)}</span>
            )}
          </div>
          {hasHttpStats && (
            <div className="cf-http-stats tabular-nums" aria-label="HTTP 请求统计">
              <Globe size={12} />
              <span>请求 {httpStats?.requests ?? 0}</span>
              <span>重试 {httpStats?.retries ?? 0}</span>
              <span className={(httpStats?.errors ?? 0) > 0 ? "text-[var(--danger)] font-semibold" : undefined}>
                异常 {httpStats?.errors ?? 0}
              </span>
            </div>
          )}
        </div>
      )}

      {running && (
        <div className="cf-running-banner" role="status" aria-live="polite">
          <Loader2 size={15} className="animate-spin shrink-0 text-[var(--accent)]" />
          <span>
            {dryRun
              ? "试跑中… 等待代码流执行完毕（不写入生产库）"
              : status === "queued"
                ? "任务排队中，等待调度执行…"
                : "任务执行中，实时同步阶段状态…"}
          </span>
        </div>
      )}

      {error && (
        <div className="cf-error-banner" role="alert">
          <AlertTriangle size={15} className="shrink-0 mt-0.5" />
          <div className="min-w-0 flex-1">
            <strong>执行异常</strong>
            <pre>{error}</pre>
          </div>
        </div>
      )}

      {stages.length === 0 ? (
        running ? null : (
          <div className="cf-empty-box" role="status">
            <strong>{emptyTitle}</strong>
            <p>{emptyHint}</p>
          </div>
        )
      ) : (
        <ol className="cf-stage-list" aria-label="业务阶段时间线">
          {stages.map((stage, idx) => {
            const meta = stageStatusMeta(stage.status);
            const StatusIcon = meta.Icon;
            const stageKey = stage.id || `${stage.name}_${idx}`;
            const dsEntries = Object.entries(stage.datasets ?? {});
            const metricEntries = Object.entries(stage.metrics ?? {});
            const logs = stage.logs ?? [];
            const hasDetails = logs.length > 0 || Boolean(stage.error);
            const isOpen = expandedStageIds[stageKey] ?? Boolean(stage.error);

            return (
              <li key={stageKey} className="cf-stage-item" data-status={stage.status}>
                <div className="cf-stage-rail" aria-hidden="true">
                  <span className="cf-stage-dot" data-tone={meta.tone}>
                    <StatusIcon size={12} className={meta.spin ? "animate-spin" : undefined} />
                  </span>
                  {idx < stages.length - 1 && <span className="cf-stage-line" />}
                </div>
                <div className="cf-stage-card">
                  <div className="cf-stage-head">
                    <div className="cf-stage-title-group">
                      <strong>{stage.label || stage.name}</strong>
                      {stage.name && stage.name !== stage.label && (
                        <code className="cf-stage-name">{stage.name}</code>
                      )}
                    </div>
                    <div className="cf-stage-head-right">
                      {stage.durationMs > 0 && (
                        <span className="cf-meta-text tabular-nums">{formatDuration(stage.durationMs)}</span>
                      )}
                      <span className={`desktop-badge desktop-badge-${meta.tone}`}>
                        <StatusIcon size={11} className={meta.spin ? "animate-spin" : undefined} />
                        <span>{meta.label}</span>
                      </span>
                    </div>
                  </div>

                  {(dsEntries.length > 0 || metricEntries.length > 0) && (
                    <div className="cf-stage-chips">
                      {dsEntries.map(([dsName, ds]) => (
                        <span key={dsName} className="cf-dataset-chip tabular-nums">
                          <Database size={11} />
                          <strong>{dsName}</strong>
                          <span>
                            写入 {ds.inserted} · 去重 {ds.deduped} · 跳过 {ds.skipped}
                          </span>
                        </span>
                      ))}
                      {metricEntries.map(([mk, mv]) => (
                        <span key={mk} className="cf-metric-chip tabular-nums">
                          {mk}: {formatMetricValue(mv)}
                        </span>
                      ))}
                    </div>
                  )}

                  {hasDetails && (
                    <div className="cf-stage-details">
                      <button
                        type="button"
                        className="cf-disclosure-btn"
                        aria-expanded={isOpen}
                        onClick={() => toggleStage(stageKey)}
                      >
                        {isOpen ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
                        <Terminal size={12} />
                        <span>
                          {stage.error
                            ? `错误详情${logs.length ? `与日志 (${logs.length})` : ""}`
                            : `阶段日志 (${logs.length})`}
                        </span>
                      </button>
                      {isOpen && (
                        <div className="cf-stage-details-body">
                          {stage.error && (
                            <pre className="cf-stage-error-pre">{stage.error}</pre>
                          )}
                          {logs.length > 0 && (
                            <pre className="cf-stage-log-pre">
                              {logs.map((entry) => formatLogLine(entry)).join("\n")}
                            </pre>
                          )}
                        </div>
                      )}
                    </div>
                  )}
                </div>
              </li>
            );
          })}
        </ol>
      )}

      {datasetEntries.length > 0 && (
        <div className="cf-preview-section">
          <div className="cf-preview-section-head">
            <Database size={13} />
            <span>输出数据预览</span>
          </div>
          <div className="cf-preview-list">
            {datasetEntries.map(([dsName, rows]) => {
              const list = Array.isArray(rows) ? rows : [];
              const open = Boolean(expandedDatasets[dsName]);
              return (
                <div key={dsName} className="cf-preview-card">
                  <button
                    type="button"
                    className="cf-disclosure-btn w-full justify-between"
                    aria-expanded={open}
                    onClick={() => toggleDataset(dsName)}
                  >
                    <span className="inline-flex items-center gap-1.5 min-w-0">
                      {open ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
                      <strong className="truncate">{dsName}</strong>
                    </span>
                    <span className="cf-meta-text tabular-nums">{list.length} 条</span>
                  </button>
                  {open && (
                    <pre className="cf-stage-log-pre mt-1.5">
                      {list.length > 0
                        ? JSON.stringify(list.slice(0, 5), null, 2)
                        : "[]"}
                    </pre>
                  )}
                </div>
              );
            })}
          </div>
        </div>
      )}

      {(runLogs?.length ?? 0) > 0 && stages.length === 0 && (
        <div className="cf-preview-section">
          <button
            type="button"
            className="cf-disclosure-btn"
            aria-expanded={showRunLogs}
            onClick={() => setShowRunLogs((v) => !v)}
          >
            {showRunLogs ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
            <Terminal size={12} />
            <span>运行日志 ({runLogs!.length})</span>
          </button>
          {showRunLogs && (
            <pre className="cf-stage-log-pre mt-1.5">
              {runLogs!.map((entry) => formatLogLine(entry)).join("\n")}
            </pre>
          )}
        </div>
      )}
    </div>
  );
}
