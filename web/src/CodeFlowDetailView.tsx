import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Switch } from "@arco-design/web-react";
import {
  AlertCircle,
  AlertTriangle,
  ArrowLeft,
  CalendarClock,
  ChevronDown,
  ChevronRight,
  Clock,
  Code2,
  Copy,
  Database,
  Eye,
  EyeOff,
  FlaskConical,
  GitBranch,
  Globe,
  History,
  KeyRound,
  Loader2,
  Monitor,
  Play,
  Plus,
  RefreshCw,
  RotateCcw,
  Save,
  Trash2,
  X,
} from "lucide-react";
import { StudioButton } from "@/components/ui/StudioButton";
import { StudioSelect } from "@/components/ui/StudioSelect";
import { useI18n } from "@/i18n";
import type { HumanCheckpointPrompt } from "@/protocol/types";
import type { OperationNotice } from "./DesktopNotice";
import {
  DesktopTaskStatusBadge,
  isActiveTaskStatus,
  type DesktopRuleRecord,
  type DesktopRuntimeProfile,
  type DesktopTaskDetail,
  type DesktopTaskSummary,
} from "./DesktopViews";
import {
  isCodeFlowWorkflow,
  type CodeFlowInputSchema,
  type CodeFlowOutputSchema,
  type CodeFlowRunPayload,
  type CodeFlowSnapshot,
  type CodeFlowWorkflow,
  type SecretProfileRecord,
  type SharedModuleRecord,
} from "./codeFlowTypes";
import { formatDuration } from "./formatDuration";
import { LiveBrowserPreview } from "./LiveBrowserPreview";
import { StageTimeline } from "./StageTimeline";
import { PendingCheckpointCard } from "./TaskDetailView";
import { csrfFetch } from "./csrfClient";

type DetailTab = "execute" | "source" | "history";

const INPUT_TYPE_OPTIONS: ReadonlyArray<CodeFlowInputSchema["type"]> = [
  "string",
  "number",
  "boolean",
  "url",
  "array",
  "object",
  "any",
];

const MAX_POLL_RETRIES = 6;
const POLL_BACKOFF_MS = [1200, 2000, 3200, 5000, 5000, 5000];

function formatDefaultForEditor(inp: CodeFlowInputSchema): string {
  if (inp.secret) return "";
  if (inp.default === undefined || inp.default === null) return "";
  if (typeof inp.default === "string") return inp.default;
  if (typeof inp.default === "object") {
    try {
      return JSON.stringify(inp.default);
    } catch {
      return "";
    }
  }
  return String(inp.default);
}

function parseContractDefaultValue(
  type: CodeFlowInputSchema["type"],
  raw: string,
): { ok: true; value: unknown } | { ok: false; error: string } {
  const trimmed = raw.trim();
  if (!trimmed) return { ok: true, value: undefined };
  if (type === "number") {
    const n = Number(trimmed);
    if (!Number.isFinite(n)) return { ok: false, error: "默认值必须为有效数字" };
    return { ok: true, value: n };
  }
  if (type === "boolean") {
    const low = trimmed.toLowerCase();
    if (low === "true") return { ok: true, value: true };
    if (low === "false") return { ok: true, value: false };
    return { ok: false, error: "默认值须为 true 或 false" };
  }
  if (type === "array") {
    try {
      const parsed: unknown = JSON.parse(trimmed);
      if (!Array.isArray(parsed)) return { ok: false, error: "默认值须为 JSON 数组（如 [1, 2]）" };
      return { ok: true, value: parsed };
    } catch {
      return { ok: false, error: "默认值须为有效 JSON 数组" };
    }
  }
  if (type === "object") {
    try {
      const parsed: unknown = JSON.parse(trimmed);
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
        return { ok: false, error: "默认值须为 JSON 对象（如 {\"k\": 1}）" };
      }
      return { ok: true, value: parsed };
    } catch {
      return { ok: false, error: "默认值须为有效 JSON 对象" };
    }
  }
  if (type === "any") {
    try {
      return { ok: true, value: JSON.parse(trimmed) };
    } catch {
      return { ok: true, value: raw };
    }
  }
  return { ok: true, value: raw };
}

function initInputValues(inputs: CodeFlowInputSchema[]): Record<string, string> {
  const out: Record<string, string> = {};
  for (const field of inputs) {
    if (field.secret || field.default === undefined || field.default === null) {
      out[field.name] = field.type === "boolean" ? "false" : "";
    } else if (field.type === "object" || field.type === "array" || field.type === "any") {
      out[field.name] = typeof field.default === "string" ? field.default : JSON.stringify(field.default);
    } else {
      out[field.name] = String(field.default);
    }
  }
  return out;
}

function parseCodeFlowInputs(
  schemas: CodeFlowInputSchema[],
  values: Record<string, string>,
): Record<string, unknown> {
  const result: Record<string, unknown> = {};
  for (const field of schemas) {
    const raw = values[field.name] ?? "";
    if (!raw.trim()) {
      if (field.required) {
        throw new Error(`请填写必填参数「${field.label || field.name}」。`);
      }
      continue;
    }
    if (field.type === "boolean") {
      result[field.name] = raw === "true";
    } else if (field.type === "number") {
      const n = Number(raw);
      if (!Number.isFinite(n)) throw new Error(`参数「${field.label || field.name}」必须为有效数值。`);
      result[field.name] = n;
    } else if (field.type === "object" || field.type === "array" || field.type === "any") {
      try {
        const parsed: unknown = JSON.parse(raw);
        if (field.type === "array" && !Array.isArray(parsed)) throw new Error();
        if (field.type === "object" && (!parsed || typeof parsed !== "object" || Array.isArray(parsed))) throw new Error();
        result[field.name] = parsed;
      } catch {
        throw new Error(`参数「${field.label || field.name}」格式需为有效 JSON。`);
      }
    } else {
      result[field.name] = raw;
    }
  }
  return result;
}

function computeSimpleDiffSummary(prevCode: string, curCode: string): string {
  const a = prevCode.split("\n");
  const b = curCode.split("\n");
  const aSet = new Set(a);
  const bSet = new Set(b);
  let added = 0;
  let removed = 0;
  for (const line of b) if (!aSet.has(line)) added += 1;
  for (const line of a) if (!bSet.has(line)) removed += 1;
  if (added === 0 && removed === 0 && prevCode === curCode) return "与当前源码一致";
  return `相对当前：+${removed} / -${added} 行变动`;
}

function normalizeDraft(rule: DesktopRuleRecord): CodeFlowWorkflow {
  const wf = rule.workflow as unknown as Partial<CodeFlowWorkflow>;
  const browserMode = wf.browserMode === "managed" ? "managed" : "none";
  return {
    kind: "code_flow",
    version: wf.version || "1.0",
    id: rule.id,
    name: rule.name || wf.name || "未命名代码流",
    description: rule.description ?? wf.description ?? "",
    entryCode: typeof wf.entryCode === "string" ? wf.entryCode : "",
    inputs: Array.isArray(wf.inputs) ? wf.inputs : [],
    outputs: Array.isArray(wf.outputs) ? wf.outputs : [],
    requiredSecrets: Array.isArray(wf.requiredSecrets) ? wf.requiredSecrets : [],
    sharedModules: Array.isArray(wf.sharedModules) ? wf.sharedModules : [],
    dependsOn: Array.isArray(wf.dependsOn) ? wf.dependsOn : [],
    autoTriggerOnUpstream: Boolean(wf.autoTriggerOnUpstream),
    timeoutSeconds: typeof wf.timeoutSeconds === "number" ? wf.timeoutSeconds : 1800,
    browserMode,
    browserCdpEnabled: browserMode === "managed" && Boolean(wf.browserCdpEnabled),
  };
}

function runtimeStatusLabel(rt: DesktopRuntimeProfile): string {
  if (rt.kind === "extension-bridge") {
    return rt.probe?.extensionConnected ? "已连接" : "未连接";
  }
  if (rt.connectionMode === "connect") {
    return rt.probe?.status === "online" ? "在线" : "外部 CDP";
  }
  if (rt.installation && !rt.installation.installed) {
    return "未安装";
  }
  return rt.isDefault ? "默认" : "已就绪";
}

function generatePreviewSessionId(): string {
  const bytes = new Uint8Array(12);
  if (typeof crypto !== "undefined" && typeof crypto.getRandomValues === "function") {
    crypto.getRandomValues(bytes);
  } else {
    for (let i = 0; i < bytes.length; i += 1) bytes[i] = Math.floor(Math.random() * 256);
  }
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  return `dry_${hex.slice(0, 16)}`;
}

function resolveInitialRuntimeId(
  rule: DesktopRuleRecord,
  browserRuntimes: DesktopRuntimeProfile[],
  activeRuntime: DesktopRuntimeProfile | null | undefined,
): string {
  const draft = normalizeDraft(rule);
  if (draft.browserMode !== "managed") return "rt_none";
  if (rule.runtimeId && rule.runtimeId !== "rt_none") return rule.runtimeId;
  if (activeRuntime && activeRuntime.id !== "rt_none") return activeRuntime.id;
  const def = browserRuntimes.find((r) => r.isDefault);
  return def?.id ?? browserRuntimes[0]?.id ?? "";
}

export function CodeFlowDetailView({
  rule,
  allRules,
  sharedModules,
  secretProfiles,
  runtimes = [],
  activeRuntime = null,
  onBack,
  onRuleSaved,
  onRunLegacyRule,
  onScheduleRule,
  onDeleteRule,
  onOpenSharedModules,
  onOpenCapabilities,
  onOpenTaskDetail,
  onRefreshBootstrap,
  onNotice,
  onDirtyChange,
}: {
  rule: DesktopRuleRecord;
  allRules: DesktopRuleRecord[];
  sharedModules: SharedModuleRecord[];
  secretProfiles: SecretProfileRecord[];
  runtimes?: DesktopRuntimeProfile[];
  activeRuntime?: DesktopRuntimeProfile | null;
  onBack: () => void;
  onRuleSaved: (saved: DesktopRuleRecord) => void;
  onRunLegacyRule: (rule: DesktopRuleRecord) => void;
  onScheduleRule: (rule: DesktopRuleRecord) => void;
  onDeleteRule: (rule: DesktopRuleRecord) => void;
  onOpenSharedModules: (moduleName?: string) => void;
  onOpenCapabilities: (tab?: "secrets" | "capabilities") => void;
  onOpenTaskDetail: (runId: string) => void;
  onRefreshBootstrap: () => Promise<boolean>;
  onNotice: (notice: OperationNotice) => void;
  onDirtyChange?: (dirty: boolean) => void;
}) {
  const { formatDateTime } = useI18n();
  const isCodeFlow = rule.flowKind === "code" || isCodeFlowWorkflow(rule.workflow);
  const browserRuntimes = useMemo(
    () => runtimes.filter((r) => r.id !== "rt_none" && r.kind !== "none"),
    [runtimes],
  );
  const defaultBrowserRuntimeId = useMemo(() => {
    if (activeRuntime && activeRuntime.id !== "rt_none") return activeRuntime.id;
    const def = browserRuntimes.find((r) => r.isDefault);
    return def?.id ?? browserRuntimes[0]?.id ?? "";
  }, [activeRuntime, browserRuntimes]);

  const [tab, setTab] = useState<DetailTab>("execute");
  const [draft, setDraft] = useState<CodeFlowWorkflow>(() => normalizeDraft(rule));
  const [selectedRuntimeId, setSelectedRuntimeId] = useState<string>(() =>
    resolveInitialRuntimeId(rule, browserRuntimes, activeRuntime),
  );
  const [savedSnapshotJson, setSavedSnapshotJson] = useState<string>(() =>
    JSON.stringify({
      draft: normalizeDraft(rule),
      runtimeId: resolveInitialRuntimeId(rule, browserRuntimes, activeRuntime),
    }),
  );
  const [loadedVersion, setLoadedVersion] = useState<number>(rule.version ?? 1);
  const [browserAdvOpen, setBrowserAdvOpen] = useState(false);

  // Live preview & dry-run checkpoint state
  const [livePreviewSessionId, setLivePreviewSessionId] = useState<string | null>(null);
  const [liveCheckpoint, setLiveCheckpoint] = useState<HumanCheckpointPrompt | null>(null);

  // Raw text buffer & inline errors for input schema default values (so typing JSON never breaks)
  const [defaultDraftTexts, setDefaultDraftTexts] = useState<Record<number, string>>({});
  const [defaultDraftErrors, setDefaultDraftErrors] = useState<Record<number, string>>({});

  const [inputValues, setInputValues] = useState<Record<string, string>>(() =>
    initInputValues(normalizeDraft(rule).inputs),
  );
  const [revealedInputKeys, setRevealedInputKeys] = useState<Record<string, boolean>>({});

  // Save state
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [conflictVersion, setConflictVersion] = useState<number | null>(null);
  const [pendingLeaveAction, setPendingLeaveAction] = useState<{ label: string; run: () => void } | null>(null);

  // Execution & Stage timeline state
  const [runLoading, setRunLoading] = useState(false);
  const [dryRunning, setDryRunning] = useState(false);
  const [submittingTask, setSubmittingTask] = useState(false);
  const [activeRun, setActiveRun] = useState<CodeFlowRunPayload | null>(null);
  const [pollingTaskId, setPollingTaskId] = useState<string | null>(null);
  const [pollRetryNotice, setPollRetryNotice] = useState<string | null>(null);
  const [execError, setExecError] = useState<string | null>(null);

  // Contract collapsible panels
  const [contractOpen, setContractOpen] = useState<Record<string, boolean>>({
    deps: true,
    inputs: false,
    outputs: false,
  });

  // Snapshots & recent runs state
  const [snapshots, setSnapshots] = useState<CodeFlowSnapshot[]>([]);
  const [snapshotsLoading, setSnapshotsLoading] = useState(false);
  const [snapshotsError, setSnapshotsError] = useState<string | null>(null);
  const [expandedSnapVer, setExpandedSnapVer] = useState<number | null>(null);
  const [rollbackTarget, setRollbackTarget] = useState<CodeFlowSnapshot | null>(null);
  const [rollingBack, setRollingBack] = useState(false);

  const [recentRuns, setRecentRuns] = useState<DesktopTaskSummary[]>([]);
  const [recentRunsLoading, setRecentRunsLoading] = useState(false);
  const [recentRunsError, setRecentRunsError] = useState<string | null>(null);

  // Unified timeline & draft anti-race refs
  const timelineCtrlRef = useRef<AbortController | null>(null);
  const timelineSeqRef = useRef(0);
  const activeTimelineRunIdRef = useRef<string | null>(null);
  const historySeqRef = useRef(0);
  const draftRevRef = useRef(0);
  const prevRuleIdRef = useRef(rule.id);
  const activeRuleIdRef = useRef(rule.id);
  activeRuleIdRef.current = rule.id;

  const updateDraft = useCallback((updater: (prev: CodeFlowWorkflow) => CodeFlowWorkflow) => {
    draftRevRef.current += 1;
    setDraft(updater);
  }, []);

  // Reset local editor when switching to a different rule ID
  useEffect(() => {
    if (prevRuleIdRef.current === rule.id) return;
    prevRuleIdRef.current = rule.id;
    timelineCtrlRef.current?.abort();
    timelineSeqRef.current += 1;
    activeTimelineRunIdRef.current = null;
    draftRevRef.current += 1;

    const fresh = normalizeDraft(rule);
    const freshRtId = resolveInitialRuntimeId(rule, browserRuntimes, activeRuntime);
    setDraft(fresh);
    setSelectedRuntimeId(freshRtId);
    setSavedSnapshotJson(JSON.stringify({ draft: fresh, runtimeId: freshRtId }));
    setLoadedVersion(rule.version ?? 1);
    setBrowserAdvOpen(Boolean(fresh.browserCdpEnabled));
    setLivePreviewSessionId(null);
    setLiveCheckpoint(null);
    setDefaultDraftTexts({});
    setDefaultDraftErrors({});
    setInputValues(initInputValues(fresh.inputs));
    setSaveError(null);
    setConflictVersion(null);
    setPendingLeaveAction(null);
    setExecError(null);
    setPollRetryNotice(null);
    setActiveRun(null);
    setPollingTaskId(null);
    setDryRunning(false);
    setRunLoading(false);
    setTab("execute");
  }, [rule, browserRuntimes, activeRuntime]);

  // Abort in-flight timeline requests on unmount
  useEffect(() => {
    return () => {
      timelineCtrlRef.current?.abort();
      onDirtyChange?.(false);
    };
  }, [onDirtyChange]);

  const effectiveRuntimeId =
    draft.browserMode === "managed"
      ? (selectedRuntimeId && selectedRuntimeId !== "rt_none" ? selectedRuntimeId : defaultBrowserRuntimeId)
      : "rt_none";
  const selectedRuntimeObj = useMemo(
    () => browserRuntimes.find((r) => r.id === effectiveRuntimeId) ?? null,
    [browserRuntimes, effectiveRuntimeId],
  );
  const cdpUnsupportedReason = useMemo(() => {
    if (draft.browserMode !== "managed") return null;
    if (selectedRuntimeObj?.kind === "extension-bridge") {
      return "Product Hub 插件连接不支持原生 Playwright CDP，请使用 ctx.browser.* API。";
    }
    if (selectedRuntimeObj?.connectionMode === "connect") {
      return "外部 CDP 连接模式不支持原生 Playwright CDP 逃生舱。";
    }
    return null;
  }, [draft.browserMode, selectedRuntimeObj]);

  const hasInvalidDefaults = Object.values(defaultDraftErrors).some(Boolean);
  const isDirty = useMemo(
    () =>
      isCodeFlow
      && (JSON.stringify({ draft, runtimeId: effectiveRuntimeId }) !== savedSnapshotJson
        || Object.keys(defaultDraftTexts).length > 0),
    [isCodeFlow, draft, effectiveRuntimeId, savedSnapshotJson, defaultDraftTexts],
  );

  useEffect(() => {
    onDirtyChange?.(isDirty);
  }, [isDirty, onDirtyChange]);

  // Protect against accidental browser reload/tab close when unsaved edits exist
  useEffect(() => {
    if (!isDirty) return;
    const handleBeforeUnload = (e: BeforeUnloadEvent) => {
      e.preventDefault();
      e.returnValue = "";
    };
    window.addEventListener("beforeunload", handleBeforeUnload);
    return () => window.removeEventListener("beforeunload", handleBeforeUnload);
  }, [isDirty]);

  // Rollback modal Escape key with Chinese IME safety
  useEffect(() => {
    if (!rollbackTarget) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (e.key === "Escape" && !rollingBack) {
        e.preventDefault();
        setRollbackTarget(null);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [rollbackTarget, rollingBack]);

  const guardDirtyAction = useCallback(
    (label: string, action: () => void) => {
      if (!isDirty) {
        setPendingLeaveAction(null);
        action();
        return;
      }
      setPendingLeaveAction({ label, run: action });
    },
    [isDirty],
  );

  const loadTaskIntoTimeline = useCallback(async (runId: string) => {
    timelineCtrlRef.current?.abort();
    const ctrl = new AbortController();
    timelineCtrlRef.current = ctrl;
    const seq = ++timelineSeqRef.current;
    activeTimelineRunIdRef.current = runId;

    setPollingTaskId(null);
    setDryRunning(false);
    setPollRetryNotice(null);
    setRunLoading(true);
    setExecError(null);

    try {
      const resp = await csrfFetch(`/api/actuator/desktop/tasks/${encodeURIComponent(runId)}`, {
        cache: "no-store",
        signal: ctrl.signal,
      });
      if (!resp.ok) throw new Error(`读取运行详情失败（HTTP ${resp.status}）`);
      const detail: DesktopTaskDetail = await resp.json();
      if (ctrl.signal.aborted || seq !== timelineSeqRef.current || activeTimelineRunIdRef.current !== runId) return;
      setActiveRun({
        ok: detail.status === "completed",
        runId: detail.runId,
        ruleId: detail.ruleId,
        status: detail.status,
        durationMs: detail.durationMs,
        error: detail.errorMessage,
        stages: detail.stages ?? [],
        datasets: detail.datasets ?? {},
        dryRun: false,
        sessionId: detail.sessionId ?? null,
        startedAt: detail.startedAt,
        finishedAt: detail.finishedAt,
      });
      if (isActiveTaskStatus(detail.status)) {
        if (detail.sessionId && detail.runtimeId !== "rt_none") {
          setLivePreviewSessionId(detail.sessionId);
        }
        setLiveCheckpoint(detail.activeCheckpoint ?? null);
        setPollingTaskId(detail.runId);
      } else {
        setLiveCheckpoint(null);
      }
    } catch (err) {
      if (ctrl.signal.aborted || seq !== timelineSeqRef.current) return;
      setExecError(err instanceof Error ? err.message : "读取运行详情失败");
    } finally {
      if (seq === timelineSeqRef.current && !ctrl.signal.aborted) {
        setRunLoading(false);
      }
    }
  }, []);

  // Load latest persisted task run once when entering a Code Flow that has history
  useEffect(() => {
    if (!isCodeFlow || !rule.lastRunId) return;
    void loadTaskIntoTimeline(rule.lastRunId);
    return () => {
      timelineCtrlRef.current?.abort();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [rule.id, isCodeFlow]);

  const fetchHistoryData = useCallback(async (signal?: AbortSignal) => {
    const seq = ++historySeqRef.current;
    setSnapshotsLoading(true);
    setRecentRunsLoading(true);
    setSnapshotsError(null);
    setRecentRunsError(null);

    const [snapOutcome, taskOutcome] = await Promise.allSettled([
      csrfFetch(`/api/actuator/desktop/rules/${encodeURIComponent(rule.id)}/snapshots`, { cache: "no-store", signal }),
      csrfFetch(`/api/actuator/desktop/tasks?page=1&pageSize=15&ruleId=${encodeURIComponent(rule.id)}`, { cache: "no-store", signal }),
    ]);

    if (signal?.aborted || seq !== historySeqRef.current) return;

    if (snapOutcome.status === "fulfilled") {
      try {
        const resp = snapOutcome.value;
        if (!resp.ok) {
          const body = await resp.json().catch(() => null);
          throw new Error(typeof body?.detail === "string" ? body.detail : `加载快照失败（HTTP ${resp.status}）`);
        }
        const snapData = await resp.json();
        if (!signal?.aborted && seq === historySeqRef.current) {
          setSnapshots(Array.isArray(snapData?.snapshots) ? snapData.snapshots : []);
        }
      } catch (err) {
        if (!signal?.aborted && seq === historySeqRef.current) {
          setSnapshotsError(err instanceof Error ? err.message : "无法读取版本快照。");
        }
      }
    } else if (!signal?.aborted) {
      setSnapshotsError(snapOutcome.reason instanceof Error ? snapOutcome.reason.message : "无法读取版本快照。");
    }

    if (taskOutcome.status === "fulfilled") {
      try {
        const resp = taskOutcome.value;
        if (!resp.ok) {
          const body = await resp.json().catch(() => null);
          throw new Error(typeof body?.detail === "string" ? body.detail : `加载执行记录失败（HTTP ${resp.status}）`);
        }
        const taskData = await resp.json();
        if (!signal?.aborted && seq === historySeqRef.current) {
          setRecentRuns(Array.isArray(taskData?.tasks) ? taskData.tasks : []);
        }
      } catch (err) {
        if (!signal?.aborted && seq === historySeqRef.current) {
          setRecentRunsError(err instanceof Error ? err.message : "无法读取近期执行记录。");
        }
      }
    } else if (!signal?.aborted) {
      setRecentRunsError(taskOutcome.reason instanceof Error ? taskOutcome.reason.message : "无法读取近期执行记录。");
    }

    if (!signal?.aborted && seq === historySeqRef.current) {
      setSnapshotsLoading(false);
      setRecentRunsLoading(false);
    }
  }, [rule.id]);

  useEffect(() => {
    if (!isCodeFlow || tab !== "history") return;
    const ctrl = new AbortController();
    void fetchHistoryData(ctrl.signal);
    return () => ctrl.abort();
  }, [isCodeFlow, tab, fetchHistoryData]);

  // Poll active live task run with unified timeline seq guard, 404 stop, and bounded 5xx/network backoff
  useEffect(() => {
    if (!pollingTaskId) return;
    const targetRunId = pollingTaskId;
    const startTimelineSeq = timelineSeqRef.current;
    let stopped = false;
    let timer: number | undefined;
    let consecutiveErrors = 0;

    const scheduleNext = (delayMs: number) => {
      if (!stopped) {
        timer = window.setTimeout(() => void poll(), delayMs);
      }
    };

    const poll = async () => {
      if (stopped || activeTimelineRunIdRef.current !== targetRunId || timelineSeqRef.current !== startTimelineSeq) {
        return;
      }
      try {
        const resp = await csrfFetch(`/api/actuator/desktop/tasks/${encodeURIComponent(targetRunId)}`, {
          cache: "no-store",
        });
        if (stopped || activeTimelineRunIdRef.current !== targetRunId || timelineSeqRef.current !== startTimelineSeq) {
          return;
        }
        if (resp.status === 404) {
          setPollingTaskId(null);
          setPollRetryNotice(null);
          setExecError("任务记录不存在或已被删除，已停止状态轮询。");
          return;
        }
        if (!resp.ok) {
          throw new Error(`HTTP ${resp.status}`);
        }
        const detail: DesktopTaskDetail = await resp.json();
        if (stopped || activeTimelineRunIdRef.current !== targetRunId || timelineSeqRef.current !== startTimelineSeq) {
          return;
        }
        consecutiveErrors = 0;
        setPollRetryNotice(null);
        setActiveRun({
          ok: detail.status === "completed",
          runId: detail.runId,
          ruleId: detail.ruleId,
          status: detail.status,
          durationMs: detail.durationMs,
          error: detail.errorMessage,
          stages: detail.stages ?? [],
          datasets: detail.datasets ?? {},
          dryRun: false,
          sessionId: detail.sessionId ?? null,
          startedAt: detail.startedAt,
          finishedAt: detail.finishedAt,
        });
        if (detail.sessionId && detail.runtimeId !== "rt_none" && isActiveTaskStatus(detail.status)) {
          setLivePreviewSessionId(detail.sessionId);
        }
        setLiveCheckpoint(detail.activeCheckpoint ?? null);
        if (!isActiveTaskStatus(detail.status)) {
          setPollingTaskId(null);
          setLiveCheckpoint(null);
          // Final completion refresh must not be aborted by clearing pollingTaskId
          void onRefreshBootstrap();
          void fetchHistoryData();
          return;
        }
        scheduleNext(900);
      } catch (err) {
        if (stopped || activeTimelineRunIdRef.current !== targetRunId || timelineSeqRef.current !== startTimelineSeq) {
          return;
        }
        consecutiveErrors += 1;
        const reason = err instanceof Error ? err.message : "网络异常";
        if (consecutiveErrors >= MAX_POLL_RETRIES) {
          setPollingTaskId(null);
          setPollRetryNotice(null);
          setExecError(`任务状态轮询连续失败（${reason}），已停止自动轮询，请点击重新查询。`);
          return;
        }
        const backoff = POLL_BACKOFF_MS[Math.min(consecutiveErrors - 1, POLL_BACKOFF_MS.length - 1)];
        setPollRetryNotice(
          `状态轮询遇到临时异常（${reason}），${(backoff / 1000).toFixed(1)}s 后重试（${consecutiveErrors}/${MAX_POLL_RETRIES}）…`,
        );
        scheduleNext(backoff);
      }
    };

    timer = window.setTimeout(() => void poll(), 600);
    return () => {
      stopped = true;
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [pollingTaskId, onRefreshBootstrap, fetchHistoryData]);

  const reloadLatestRule = async () => {
    try {
      const resp = await csrfFetch(`/api/actuator/desktop/rules/${encodeURIComponent(rule.id)}`, { cache: "no-store" });
      if (!resp.ok) throw new Error(`加载失败（HTTP ${resp.status}）`);
      const freshRule: DesktopRuleRecord = await resp.json();
      if (activeRuleIdRef.current !== freshRule.id) return;
      draftRevRef.current += 1;
      const next = normalizeDraft(freshRule);
      const nextRtId = resolveInitialRuntimeId(freshRule, browserRuntimes, activeRuntime);
      setDraft(next);
      setSelectedRuntimeId(nextRtId);
      setSavedSnapshotJson(JSON.stringify({ draft: next, runtimeId: nextRtId }));
      setLoadedVersion(freshRule.version ?? 1);
      setDefaultDraftTexts({});
      setDefaultDraftErrors({});
      setSaveError(null);
      setConflictVersion(null);
      setPendingLeaveAction(null);
      onRuleSaved(freshRule);
      onNotice({ state: "success", title: `已加载最新版本 v${freshRule.version ?? 1}。` });
    } catch (err) {
      setSaveError(err instanceof Error ? err.message : "重新加载失败。");
    }
  };

  const handleCopyLocalCode = async () => {
    try {
      await navigator.clipboard.writeText(draft.entryCode);
      onNotice({ state: "success", title: "已复制本地代码到剪贴板。" });
    } catch {
      setSaveError("浏览器拒绝访问剪贴板，请手动全选复制源码。");
    }
  };

  const handleSave = async (): Promise<boolean> => {
    if (saving) return false;
    if (hasInvalidDefaults) {
      setTab("source");
      setContractOpen((p) => ({ ...p, inputs: true }));
      setSaveError("输入参数默认值格式有误，请修正后再保存。");
      return false;
    }
    for (const inp of draft.inputs) {
      if (inp.secret && inp.default !== undefined && inp.default !== null && inp.default !== "") {
        setTab("source");
        setContractOpen((p) => ({ ...p, inputs: true }));
        setSaveError(`敏感参数「${inp.name || "未命名"}」不支持明文默认值，请使用凭据配置。`);
        return false;
      }
    }

    const saveRuleId = rule.id;
    const saveDraftRev = draftRevRef.current;

    setSaving(true);
    setSaveError(null);
    setConflictVersion(null);
    setPendingLeaveAction(null);
    try {
      const resp = await csrfFetch(`/api/actuator/desktop/rules/${encodeURIComponent(saveRuleId)}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          workflow: draft,
          runtimeId: draft.browserMode === "managed" ? (effectiveRuntimeId || null) : "rt_none",
          expectedVersion: loadedVersion,
        }),
      });
      if (resp.status === 409) {
        const body = await resp.json().catch(() => null);
        if (activeRuleIdRef.current === saveRuleId) {
          setConflictVersion(typeof body?.currentVersion === "number" ? body.currentVersion : loadedVersion + 1);
          setSaveError(typeof body?.detail === "string" ? body.detail : "流程版本冲突，请先复制本地代码或加载最新版本。");
        }
        return false;
      }
      if (!resp.ok) {
        const body = await resp.json().catch(() => null);
        const msg = typeof body?.detail === "string" ? body.detail : `保存失败（HTTP ${resp.status}）`;
        if (activeRuleIdRef.current === saveRuleId) {
          setSaveError(msg);
        }
        return false;
      }
      const saved: DesktopRuleRecord = await resp.json();
      onRuleSaved(saved);

      // Anti-race guard: do not overwrite if user switched rules or kept typing during save
      if (activeRuleIdRef.current !== saveRuleId) {
        return true;
      }
      const nextDraft = normalizeDraft(saved);
      const nextRtId = resolveInitialRuntimeId(saved, browserRuntimes, activeRuntime);
      const nextJson = JSON.stringify({ draft: nextDraft, runtimeId: nextRtId });
      setSavedSnapshotJson(nextJson);
      setLoadedVersion(saved.version ?? loadedVersion + 1);
      if (draftRevRef.current === saveDraftRev) {
        setDraft(nextDraft);
        setSelectedRuntimeId(nextRtId);
        setDefaultDraftTexts({});
        setDefaultDraftErrors({});
        onNotice({ state: "success", title: `已保存「${saved.name}」(v${saved.version ?? 1})。` });
      } else {
        onNotice({
          state: "success",
          title: `已保存「${saved.name}」(v${saved.version ?? 1})，检测到保存期间有新编辑，请再次保存。`,
        });
      }
      return true;
    } catch (err) {
      if (activeRuleIdRef.current === saveRuleId) {
        setSaveError(err instanceof Error ? err.message : "保存失败。");
      }
      return false;
    } finally {
      setSaving(false);
    }
  };

  const handleDryRun = async () => {
    setExecError(null);
    setPollRetryNotice(null);
    const requiredSecrets = Array.isArray(draft.requiredSecrets) ? draft.requiredSecrets.filter(Boolean) : [];
    if (isDirty && requiredSecrets.length > 0) {
      setTab("execute");
      setExecError(
        `当前代码流有未保存修改；为保护加密凭据安全，未保存草稿的试跑不会读取已存凭据（${requiredSecrets.join("、")}）。请先点击「保存」后再试跑。`
      );
      return;
    }

    let parsedInputs: Record<string, unknown>;
    try {
      parsedInputs = parseCodeFlowInputs(draft.inputs, inputValues);
    } catch (err) {
      setTab("execute");
      setExecError(err instanceof Error ? err.message : "输入参数无效。");
      return;
    }

    timelineCtrlRef.current?.abort();
    const ctrl = new AbortController();
    timelineCtrlRef.current = ctrl;
    const seq = ++timelineSeqRef.current;
    activeTimelineRunIdRef.current = "dry_pending";

    const isManaged = draft.browserMode === "managed";
    const previewSessionId = isManaged ? generatePreviewSessionId() : null;

    setTab("execute");
    setPollingTaskId(null);
    setRunLoading(false);
    setDryRunning(true);
    setLiveCheckpoint(null);
    setLivePreviewSessionId(previewSessionId);
    setActiveRun({
      runId: "dry_pending",
      ruleId: rule.id,
      status: "running",
      stages: [],
      datasets: {},
      dryRun: true,
      sessionId: previewSessionId,
    });

    try {
      const endpoint = isDirty
        ? "/api/actuator/desktop/code-flows/dry-run"
        : `/api/actuator/desktop/rules/${encodeURIComponent(rule.id)}/dry-run`;
      const payload = isDirty
        ? {
            workflow: draft,
            inputs: parsedInputs,
            ...(isManaged ? { runtimeId: effectiveRuntimeId || undefined, previewSessionId, autoSkipHuman: false } : {}),
          }
        : {
            inputs: parsedInputs,
            ...(isManaged ? { runtimeId: effectiveRuntimeId || undefined, previewSessionId, autoSkipHuman: false } : {}),
          };
      const resp = await csrfFetch(endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        signal: ctrl.signal,
        body: JSON.stringify(payload),
      });
      const body = await resp.json().catch(() => null);
      if (ctrl.signal.aborted || seq !== timelineSeqRef.current) return;
      if (!resp.ok) {
        const msg = typeof body?.detail === "string" ? body.detail : `试跑失败（HTTP ${resp.status}）`;
        setExecError(msg);
        setActiveRun(null);
        setLivePreviewSessionId(null);
        setLiveCheckpoint(null);
        activeTimelineRunIdRef.current = null;
        return;
      }
      const nextRunId = String(body?.runId || "dry");
      activeTimelineRunIdRef.current = nextRunId;
      setLiveCheckpoint(null);
      setActiveRun({
        ok: Boolean(body?.ok ?? body?.status === "completed"),
        runId: nextRunId,
        ruleId: rule.id,
        status: String(body?.status || "completed"),
        durationMs: typeof body?.durationMs === "number" ? body.durationMs : undefined,
        error: body?.error ?? null,
        result: body?.result,
        stages: Array.isArray(body?.stages) ? body.stages : [],
        datasets: body?.datasets ?? {},
        logs: Array.isArray(body?.logs) ? body.logs : [],
        dryRun: true,
        sessionId: typeof body?.sessionId === "string" ? body.sessionId : previewSessionId,
        httpStats: body?.httpStats ?? undefined,
      });
    } catch (err) {
      if (ctrl.signal.aborted || seq !== timelineSeqRef.current) return;
      setExecError(err instanceof Error ? err.message : "试跑请求失败。");
      setActiveRun(null);
      activeTimelineRunIdRef.current = null;
    } finally {
      if (seq === timelineSeqRef.current) {
        setDryRunning(false);
      }
    }
  };

  const handleRunProductionTask = async () => {
    if (submittingTask) return;
    setExecError(null);
    setPollRetryNotice(null);
    if (isDirty) {
      const savedOk = await handleSave();
      if (!savedOk) return;
    }
    let parsedInputs: Record<string, unknown>;
    try {
      parsedInputs = parseCodeFlowInputs(draft.inputs, inputValues);
    } catch (err) {
      setTab("execute");
      setExecError(err instanceof Error ? err.message : "输入参数无效。");
      return;
    }

    timelineCtrlRef.current?.abort();
    const seq = ++timelineSeqRef.current;

    setTab("execute");
    setPollingTaskId(null);
    setDryRunning(false);
    setLiveCheckpoint(null);
    setLivePreviewSessionId(null);
    setSubmittingTask(true);
    try {
      const resp = await csrfFetch("/api/actuator/desktop/tasks/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          ruleId: rule.id,
          runtimeId: draft.browserMode === "managed" ? (effectiveRuntimeId || undefined) : "rt_none",
          inputs: parsedInputs,
          proxyMode: "inherit",
        }),
      });
      const body = await resp.json().catch(() => null);
      if (seq !== timelineSeqRef.current) return;
      if (!resp.ok) {
        throw new Error(typeof body?.detail === "string" ? body.detail : `任务发起失败（HTTP ${resp.status}）`);
      }
      const runId = String(body?.runId || "");
      if (runId) {
        const taskSessionId = draft.browserMode === "managed" ? `task_${runId}` : null;
        activeTimelineRunIdRef.current = runId;
        if (taskSessionId) {
          setLivePreviewSessionId(taskSessionId);
        }
        setActiveRun({
          runId,
          ruleId: rule.id,
          status: String(body?.status || "queued"),
          stages: [],
          datasets: {},
          dryRun: false,
          sessionId: taskSessionId,
        });
        setPollingTaskId(runId);
      }
      onNotice({ state: "success", title: "任务已提交，正在跟踪执行阶段。" });
    } catch (err) {
      if (seq === timelineSeqRef.current) {
        setExecError(err instanceof Error ? err.message : "任务发起失败。");
      }
    } finally {
      setSubmittingTask(false);
    }
  };

  const handleConfirmRollback = async () => {
    if (!rollbackTarget || rollingBack) return;
    setRollingBack(true);
    setSaveError(null);
    try {
      const resp = await csrfFetch(
        `/api/actuator/desktop/rules/${encodeURIComponent(rule.id)}/snapshots/${rollbackTarget.version}/rollback`,
        { method: "POST" },
      );
      const body = await resp.json().catch(() => null);
      if (!resp.ok) {
        throw new Error(typeof body?.detail === "string" ? body.detail : `回滚失败（HTTP ${resp.status}）`);
      }
      const rolled: DesktopRuleRecord = body;
      draftRevRef.current += 1;
      const next = normalizeDraft(rolled);
      const nextRtId = resolveInitialRuntimeId(rolled, browserRuntimes, activeRuntime);
      setDraft(next);
      setSelectedRuntimeId(nextRtId);
      setSavedSnapshotJson(JSON.stringify({ draft: next, runtimeId: nextRtId }));
      setLoadedVersion(rolled.version ?? loadedVersion + 1);
      setDefaultDraftTexts({});
      setDefaultDraftErrors({});
      setRollbackTarget(null);
      setPendingLeaveAction(null);
      onRuleSaved(rolled);
      void fetchHistoryData();
      onNotice({
        state: "success",
        title: `已回滚至 v${rollbackTarget.version}（新版本 v${rolled.version ?? ""}）。`,
      });
    } catch (err) {
      setSaveError(err instanceof Error ? err.message : "回滚版本失败。");
    } finally {
      setRollingBack(false);
    }
  };

  const toggleStringArray = (key: "requiredSecrets" | "sharedModules" | "dependsOn", value: string) => {
    updateDraft((prev) => {
      const current = prev[key];
      const next = current.includes(value) ? current.filter((v) => v !== value) : [...current, value];
      return { ...prev, [key]: next };
    });
  };

  const handleCodeKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Tab") {
      e.preventDefault();
      const target = e.currentTarget;
      const start = target.selectionStart;
      const end = target.selectionEnd;
      const next = draft.entryCode.slice(0, start) + "    " + draft.entryCode.slice(end);
      updateDraft((prev) => ({ ...prev, entryCode: next }));
      window.requestAnimationFrame(() => {
        target.selectionStart = target.selectionEnd = start + 4;
      });
    } else if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "s") {
      e.preventDefault();
      if (isDirty && !saving) void handleSave();
    }
  };

  // Legacy "graph" rule read-only summary view (zero crash, zero canvas!)
  if (!isCodeFlow) {
    return (
      <section className="desktop-page-view cf-detail-view" aria-label={rule.name}>
        <header className="cf-detail-header">
          <div className="cf-detail-header-left">
            <StudioButton type="button" className="studio-button" onClick={onBack}>
              <ArrowLeft size={14} />
              <span>返回</span>
            </StudioButton>
            <div className="min-w-0">
              <div className="flex items-center gap-2 flex-wrap">
                <h2 className="text-[16px] font-bold truncate m-0">{rule.name}</h2>
                <span className="desktop-badge desktop-badge-warning">旧版流</span>
                <span className="cf-chip-muted tabular-nums">v{rule.version ?? 1}</span>
              </div>
              {rule.description && <p className="cf-meta-text mt-0.5 truncate">{rule.description}</p>}
            </div>
          </div>
          <div className="cf-detail-header-actions">
            <StudioButton type="button" className="studio-button" onClick={() => onScheduleRule(rule)}>
              <CalendarClock size={14} />
              <span>计划</span>
            </StudioButton>
            <StudioButton type="button" className="studio-button primary-button" onClick={() => onRunLegacyRule(rule)}>
              <Play size={14} />
              <span>运行任务</span>
            </StudioButton>
            <StudioButton type="button" className="studio-button !text-[var(--danger)]" onClick={() => onDeleteRule(rule)}>
              <Trash2 size={14} />
              <span>删除</span>
            </StudioButton>
          </div>
        </header>

        <div className="cf-legacy-banner" role="status">
          <AlertTriangle size={18} className="shrink-0 text-[var(--warning)] mt-0.5" />
          <div className="min-w-0 flex-1 space-y-1">
            <strong>该流程为旧版节点流，请迁移为代码流</strong>
            <p>旧版可视化节点画布已下线。您仍可直接运行、查看历史任务记录或删除此流程，或通过 MCP 工具将其迁移为 Code Flow。</p>
          </div>
        </div>

        <div className="desktop-surface-card p-5 grid grid-cols-1 sm:grid-cols-3 gap-4 text-xs">
          <div>
            <div className="cf-meta-text">目标域</div>
            <div className="font-semibold mt-1">{rule.targetDomain || "—"}</div>
          </div>
          <div>
            <div className="cf-meta-text">节点数量</div>
            <div className="font-semibold mt-1 tabular-nums">{rule.nodeCount}</div>
          </div>
          <div>
            <div className="cf-meta-text">最近执行</div>
            <div className="font-semibold mt-1">{rule.lastRunAt ? formatDateTime(rule.lastRunAt) : "尚未执行"}</div>
          </div>
        </div>
      </section>
    );
  }

  const isRunningNow = dryRunning || Boolean(pollingTaskId);
  const upstreamCandidates = allRules.filter((r) => r.id !== rule.id);

  return (
    <section className="desktop-page-view cf-detail-view" aria-label={`代码流 ${draft.name}`}>
      <header className="cf-detail-header">
        <div className="cf-detail-header-left">
          <StudioButton
            type="button"
            className="studio-button shrink-0"
            onClick={() => guardDirtyAction("放弃未保存更改并返回流程列表", onBack)}
          >
            <ArrowLeft size={14} />
            <span>返回</span>
          </StudioButton>
          <div className="cf-detail-title-edit">
            <div className="cf-detail-title-row">
              <input
                type="text"
                className="cf-title-input"
                aria-label="代码流名称"
                value={draft.name}
                placeholder="输入流程名称"
                onChange={(e) => updateDraft((prev) => ({ ...prev, name: e.target.value }))}
              />
              <span className="desktop-badge desktop-badge-accent shrink-0">代码流</span>
              <span className="cf-chip-muted tabular-nums shrink-0">v{loadedVersion}</span>
              {isDirty && <span className="cf-pill cf-pill-warning shrink-0">未保存</span>}
            </div>
            <input
              type="text"
              className="cf-desc-input"
              aria-label="代码流简介"
              value={draft.description}
              placeholder="添加流程简介…"
              onChange={(e) => updateDraft((prev) => ({ ...prev, description: e.target.value }))}
            />
          </div>
        </div>

        <div className="cf-detail-header-actions">
          <StudioButton
            type="button"
            className="studio-button"
            disabled={dryRunning}
            onClick={() => void handleDryRun()}
          >
            {dryRunning ? <Loader2 size={14} className="animate-spin" /> : <FlaskConical size={14} />}
            <span>{dryRunning ? "试跑中…" : "试跑"}</span>
          </StudioButton>
          <StudioButton
            type="button"
            className="studio-button primary-button"
            disabled={submittingTask || dryRunning}
            onClick={() => void handleRunProductionTask()}
          >
            {submittingTask ? <Loader2 size={14} className="animate-spin" /> : <Play size={14} />}
            <span>运行任务</span>
          </StudioButton>
          <StudioButton
            type="button"
            className={`studio-button ${isDirty ? "primary-button" : ""}`}
            disabled={!isDirty || saving}
            onClick={() => void handleSave()}
          >
            {saving ? <Loader2 size={14} className="animate-spin" /> : <Save size={14} />}
            <span>{saving ? "保存中…" : "保存"}</span>
          </StudioButton>
        </div>
      </header>

      {pendingLeaveAction && (
        <div className="cf-confirm-inline" role="alert">
          <span>当前代码流存在未保存修改，确认{pendingLeaveAction.label}？</span>
          <div className="flex items-center gap-2 shrink-0">
            <StudioButton type="button" className="studio-button !min-h-7 !px-2.5" onClick={() => setPendingLeaveAction(null)}>
              继续编辑
            </StudioButton>
            <StudioButton
              type="button"
              className="studio-button workflow-delete-confirm !min-h-7 !px-2.5"
              onClick={() => {
                const fn = pendingLeaveAction.run;
                setPendingLeaveAction(null);
                fn();
              }}
            >
              放弃修改
            </StudioButton>
          </div>
        </div>
      )}

      {saveError && (
        <div className="cf-alert-bar is-error" role="alert">
          <AlertCircle size={14} className="shrink-0" />
          <span className="flex-1 min-w-0 whitespace-pre-wrap">{saveError}</span>
          {conflictVersion !== null && (
            <div className="flex items-center gap-1.5 shrink-0">
              <StudioButton
                type="button"
                className="studio-button !min-h-7 !px-2.5"
                onClick={() => void handleCopyLocalCode()}
              >
                <Copy size={12} />
                <span>复制本地代码</span>
              </StudioButton>
              <StudioButton
                type="button"
                className="studio-button !min-h-7 !px-2.5"
                onClick={() =>
                  guardDirtyAction(`覆盖本地修改并加载最新版本 v${conflictVersion}`, () => {
                    void reloadLatestRule();
                  })
                }
              >
                <RefreshCw size={12} />
                <span>加载 v{conflictVersion}</span>
              </StudioButton>
            </div>
          )}
        </div>
      )}

      <div className="cf-detail-tabs-bar" role="tablist" aria-label="代码流视图切换">
        <button
          type="button"
          role="tab"
          aria-selected={tab === "execute"}
          className="cf-tab-btn"
          data-active={tab === "execute"}
          onClick={() => setTab("execute")}
        >
          <Play size={13} />
          <span>执行与阶段</span>
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={tab === "source"}
          className="cf-tab-btn"
          data-active={tab === "source"}
          onClick={() => setTab("source")}
        >
          <Code2 size={13} />
          <span>源码与契约</span>
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={tab === "history"}
          className="cf-tab-btn"
          data-active={tab === "history"}
          onClick={() => setTab("history")}
        >
          <History size={13} />
          <span>版本与记录</span>
        </button>
      </div>

      {/* TAB 1: 执行与阶段 */}
      {tab === "execute" && (
        <div className="cf-exec-layout">
          <aside className="desktop-surface-card cf-exec-inputs-card">
            <div className="cf-card-head">
              <h3>运行参数</h3>
              {draft.requiredSecrets.length > 0 && (
                <span className="cf-chip-muted">
                  <KeyRound size={11} /> {draft.requiredSecrets.length} 凭据
                </span>
              )}
            </div>

            {draft.inputs.length === 0 ? (
              <p className="cf-meta-text my-2">该流程无需运行参数，可直接试跑或运行。</p>
            ) : (
              <div className="space-y-3 mt-3">
                {draft.inputs.map((field, idx) => {
                  const id = `cf-input-${idx}`;
                  const val = inputValues[field.name] ?? "";
                  const setVal = (next: string) => setInputValues((prev) => ({ ...prev, [field.name]: next }));
                  const options = Array.isArray(field.options) && field.options.length > 0 ? field.options : null;

                  return (
                    <div key={field.name || idx} className="cf-field">
                      <label htmlFor={id}>
                        {field.label || field.name}
                        {field.required && <span className="text-[var(--danger)]"> *</span>}
                      </label>
                      {field.description && <p className="cf-meta-text">{field.description}</p>}

                      {field.type === "boolean" ? (
                        <div className="flex items-center gap-2">
                          <Switch
                            size="small"
                            checked={val === "true"}
                            disabled={isRunningNow}
                            onChange={(checked) => setVal(checked ? "true" : "false")}
                          />
                          <span className="cf-meta-text">{val === "true" ? "是" : "否"}</span>
                        </div>
                      ) : options ? (
                        <StudioSelect
                          id={id}
                          value={val}
                          disabled={isRunningNow}
                          style={{ width: "100%" }}
                          onChange={setVal}
                        >
                          {options.map((opt) => (
                            <StudioSelect.Option key={String(opt)} value={String(opt)}>
                              {String(opt)}
                            </StudioSelect.Option>
                          ))}
                        </StudioSelect>
                      ) : field.secret ? (
                        <div className="cf-secret-input-wrap">
                          <input
                            id={id}
                            type={revealedInputKeys[field.name] ? "text" : "password"}
                            className="desktop-field-input font-mono"
                            value={val}
                            disabled={isRunningNow}
                            placeholder="输入敏感参数"
                            onChange={(e) => setVal(e.target.value)}
                          />
                          <StudioButton
                            type="button"
                            className="studio-icon-button !w-7 !h-7"
                            aria-label="显示/隐藏"
                            onClick={() =>
                              setRevealedInputKeys((prev) => ({ ...prev, [field.name]: !prev[field.name] }))
                            }
                          >
                            {revealedInputKeys[field.name] ? <EyeOff size={13} /> : <Eye size={13} />}
                          </StudioButton>
                        </div>
                      ) : ["object", "array", "any"].includes(field.type) ? (
                        <textarea
                          id={id}
                          rows={2}
                          className="desktop-field-input font-mono !h-auto py-1.5"
                          value={val}
                          disabled={isRunningNow}
                          placeholder="输入 JSON"
                          onChange={(e) => setVal(e.target.value)}
                        />
                      ) : (
                        <input
                          id={id}
                          type={field.type === "number" ? "number" : "text"}
                          step="any"
                          className="desktop-field-input"
                          value={val}
                          disabled={isRunningNow}
                          placeholder={field.default != null ? String(field.default) : ""}
                          onChange={(e) => setVal(e.target.value)}
                        />
                      )}
                    </div>
                  );
                })}
              </div>
            )}
          </aside>

          <div className="desktop-surface-card cf-exec-timeline-card">
            <div className="cf-card-head">
              <div className="flex items-center gap-2 min-w-0">
                <h3>业务阶段时间线</h3>
                {activeRun?.runId && activeRun.runId !== "dry_pending" && (
                  <code className="cf-chip-muted">#{activeRun.runId}</code>
                )}
              </div>
              {activeRun && !activeRun.dryRun && activeRun.runId && activeRun.runId !== "dry_pending" && (
                <StudioButton
                  type="button"
                  className="studio-button !min-h-7 !px-2.5"
                  onClick={() =>
                    guardDirtyAction("放弃未保存更改并在任务中心打开该任务", () => {
                      onOpenTaskDetail(activeRun.runId);
                    })
                  }
                >
                  <span>在任务中心打开</span>
                </StudioButton>
              )}
            </div>

            {pollRetryNotice && (
              <div className="cf-alert-bar mt-3" role="status">
                <Loader2 size={14} className="animate-spin shrink-0" />
                <span className="flex-1 min-w-0">{pollRetryNotice}</span>
              </div>
            )}

            {execError && (
              <div className="cf-alert-bar is-error mt-3" role="alert">
                <AlertCircle size={14} className="shrink-0" />
                <span className="flex-1 min-w-0 whitespace-pre-wrap">{execError}</span>
                {activeRun && !activeRun.dryRun && activeRun.runId && activeRun.runId !== "dry_pending" && !pollingTaskId && (
                  <StudioButton
                    type="button"
                    className="studio-button !min-h-6 !px-2 shrink-0"
                    onClick={() => void loadTaskIntoTimeline(activeRun.runId)}
                  >
                    <RefreshCw size={12} />
                    <span>重新查询</span>
                  </StudioButton>
                )}
              </div>
            )}

            {liveCheckpoint && (
              <div className="mt-3">
                <PendingCheckpointCard
                  checkpoint={liveCheckpoint}
                  onResolved={() => setLiveCheckpoint(null)}
                />
              </div>
            )}

            {livePreviewSessionId && (
              <div className="mt-3">
                <LiveBrowserPreview
                  sessionId={livePreviewSessionId}
                  active={isRunningNow}
                  awaitingHuman={Boolean(liveCheckpoint)}
                  title={activeRun?.dryRun ? "试跑实时画面" : "实时浏览器画面"}
                  onCheckpointChange={(cp) => setLiveCheckpoint(cp)}
                />
              </div>
            )}

            <div className="mt-3">
              <StageTimeline
                stages={activeRun?.stages ?? []}
                running={isRunningNow}
                loading={runLoading}
                dryRun={Boolean(activeRun?.dryRun)}
                status={activeRun?.status}
                durationMs={activeRun?.durationMs}
                error={activeRun?.error}
                httpStats={activeRun?.httpStats}
                datasets={activeRun?.datasets}
                runLogs={activeRun?.logs}
              />
            </div>
          </div>
        </div>
      )}

      {/* TAB 2: 源码与契约 */}
      {tab === "source" && (
        <div className="cf-source-layout">
          <div className="desktop-surface-card cf-source-editor-card">
            <div className="cf-card-head">
              <div className="flex items-center gap-2">
                <Code2 size={14} className="text-[var(--accent-ink)]" />
                <h3>入口源码</h3>
                <code className="cf-chip-muted">def run(ctx):</code>
              </div>
              <span className="cf-meta-text tabular-nums">{draft.entryCode.split("\n").length} 行 · Ctrl+S 保存</span>
            </div>
            <textarea
              aria-label="Code Flow Python 源码"
              className="cf-code-editor cf-code-editor-main"
              spellCheck={false}
              value={draft.entryCode}
              onKeyDown={handleCodeKeyDown}
              onChange={(e) => updateDraft((prev) => ({ ...prev, entryCode: e.target.value }))}
            />
          </div>

          <aside className="desktop-surface-card cf-contract-card" aria-label="契约配置">
            <div className="cf-card-head">
              <h3>契约配置</h3>
            </div>

            <div className="cf-contract-scroll">
              {/* Browser Runtime Mode */}
              <div className="cf-contract-group">
                <div className="cf-contract-group-head">
                  <span className="inline-flex items-center gap-1.5 font-semibold text-xs">
                    <Monitor size={12} /> 浏览器配置
                  </span>
                  <span className="cf-meta-text">
                    {draft.browserMode === "managed" ? "托管浏览器" : "无浏览器"}
                  </span>
                </div>

                <div className="cf-field">
                  <label>浏览器模式</label>
                  <div className="cf-segmented-control" role="radiogroup" aria-label="浏览器模式">
                    <button
                      type="button"
                      role="radio"
                      aria-checked={draft.browserMode === "none"}
                      className="cf-segmented-btn"
                      data-active={draft.browserMode === "none"}
                      onClick={() => {
                        setSelectedRuntimeId("rt_none");
                        updateDraft((prev) => ({
                          ...prev,
                          browserMode: "none",
                          browserCdpEnabled: false,
                        }));
                      }}
                    >
                      无浏览器
                    </button>
                    <button
                      type="button"
                      role="radio"
                      aria-checked={draft.browserMode === "managed"}
                      className="cf-segmented-btn"
                      data-active={draft.browserMode === "managed"}
                      onClick={() => {
                        const nextRt =
                          (selectedRuntimeId && selectedRuntimeId !== "rt_none" ? selectedRuntimeId : "")
                          || (rule.runtimeId && rule.runtimeId !== "rt_none" ? rule.runtimeId : "")
                          || defaultBrowserRuntimeId;
                        setSelectedRuntimeId(nextRt);
                        updateDraft((prev) => ({ ...prev, browserMode: "managed" }));
                      }}
                    >
                      托管浏览器
                    </button>
                  </div>
                </div>

                {draft.browserMode === "managed" && (
                  <div className="space-y-2.5 mt-2">
                    <div className="cf-field">
                      <label htmlFor="cf-browser-runtime">运行环境</label>
                      {browserRuntimes.length === 0 ? (
                        <p className="cf-meta-text">暂无可用浏览器运行环境。</p>
                      ) : (
                        <StudioSelect
                          id="cf-browser-runtime"
                          size="small"
                          value={effectiveRuntimeId}
                          style={{ width: "100%" }}
                          onChange={(val) => {
                            const nextId = String(val);
                            setSelectedRuntimeId(nextId);
                            const nextRt = browserRuntimes.find((r) => r.id === nextId);
                            const blocksCdp = nextRt?.kind === "extension-bridge" || nextRt?.connectionMode === "connect";
                            if (blocksCdp && draft.browserCdpEnabled) {
                              updateDraft((prev) => ({ ...prev, browserCdpEnabled: false }));
                            }
                          }}
                        >
                          {browserRuntimes.map((rt) => (
                            <StudioSelect.Option key={rt.id} value={rt.id}>
                              <span className="cf-rt-option">
                                <span className="truncate">{rt.name}</span>
                                <span className="cf-rt-option-tag">{runtimeStatusLabel(rt)}</span>
                              </span>
                            </StudioSelect.Option>
                          ))}
                        </StudioSelect>
                      )}
                    </div>

                    <div className="cf-browser-adv">
                      <button
                        type="button"
                        className="cf-disclosure-btn w-full justify-between"
                        aria-expanded={browserAdvOpen}
                        onClick={() => setBrowserAdvOpen((o) => !o)}
                      >
                        <span className="inline-flex items-center gap-1 text-xs text-[var(--muted)]">
                          {browserAdvOpen ? <ChevronDown size={12} /> : <ChevronRight size={12} />}
                          <Globe size={11} />
                          <span>高级选项</span>
                        </span>
                        {draft.browserCdpEnabled && <span className="cf-chip-muted">CDP</span>}
                      </button>

                      {browserAdvOpen && (
                        <div className="mt-2 space-y-1.5">
                          <div className="flex items-center justify-between gap-2">
                            <span className="text-xs text-[var(--fg)]">允许原生 Playwright CDP 逃生舱</span>
                            <Switch
                              size="small"
                              checked={Boolean(draft.browserCdpEnabled)}
                              disabled={Boolean(cdpUnsupportedReason)}
                              onChange={(checked) =>
                                updateDraft((prev) => ({ ...prev, browserCdpEnabled: checked }))
                              }
                            />
                          </div>
                          {cdpUnsupportedReason && (
                            <p className="cf-meta-text m-0">{cdpUnsupportedReason}</p>
                          )}
                          {!cdpUnsupportedReason && draft.browserCdpEnabled && (
                            <p className="cf-meta-text m-0">
                              将启动独立调试端口，仅本机回环可连，会略微增加指纹暴露面。
                            </p>
                          )}
                        </div>
                      )}
                    </div>
                  </div>
                )}
              </div>

              {/* Required Secrets & Shared Modules */}
              <div className="cf-contract-group">
                <div className="cf-contract-group-head">
                  <span className="inline-flex items-center gap-1.5 font-semibold text-xs">
                    <KeyRound size={12} /> 所需 API 凭据
                  </span>
                  <button type="button" className="cf-link-btn" onClick={() => onOpenCapabilities("secrets")}>
                    管理凭据
                  </button>
                </div>
                {secretProfiles.length === 0 ? (
                  <p className="cf-meta-text">暂无已存凭据。</p>
                ) : (
                  <div className="cf-picker-chips">
                    {secretProfiles.map((sp) => {
                      const active = draft.requiredSecrets.includes(sp.name);
                      return (
                        <button
                          key={sp.id}
                          type="button"
                          className="cf-toggle-chip"
                          data-active={active}
                          onClick={() => toggleStringArray("requiredSecrets", sp.name)}
                        >
                          {sp.name}
                        </button>
                      );
                    })}
                  </div>
                )}
              </div>

              <div className="cf-contract-group">
                <div className="cf-contract-group-head">
                  <span className="inline-flex items-center gap-1.5 font-semibold text-xs">
                    <Code2 size={12} /> 共享模块
                  </span>
                  <button type="button" className="cf-link-btn" onClick={() => onOpenSharedModules()}>
                    管理模块
                  </button>
                </div>
                {sharedModules.length === 0 ? (
                  <p className="cf-meta-text">暂无共享模块。</p>
                ) : (
                  <div className="cf-picker-chips">
                    {sharedModules.map((mod) => {
                      const active = draft.sharedModules.includes(mod.name);
                      return (
                        <button
                          key={mod.name}
                          type="button"
                          className="cf-toggle-chip font-mono"
                          data-active={active}
                          onClick={() => toggleStringArray("sharedModules", mod.name)}
                        >
                          {mod.name}
                        </button>
                      );
                    })}
                  </div>
                )}
              </div>

              {/* Upstream Dependencies & Timeout */}
              <div className="cf-contract-group">
                <button
                  type="button"
                  className="cf-disclosure-btn w-full justify-between"
                  aria-expanded={contractOpen.deps}
                  onClick={() => setContractOpen((p) => ({ ...p, deps: !p.deps }))}
                >
                  <span className="inline-flex items-center gap-1.5 font-semibold text-xs">
                    {contractOpen.deps ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
                    <GitBranch size={12} /> 上游依赖与超时
                  </span>
                  <span className="cf-meta-text tabular-nums">{draft.timeoutSeconds}s</span>
                </button>
                {contractOpen.deps && (
                  <div className="space-y-3 mt-2">
                    <div className="cf-field">
                      <label htmlFor="cf-timeout-sec">超时时间（秒）</label>
                      <input
                        id="cf-timeout-sec"
                        type="number"
                        min={1}
                        max={86400}
                        className="desktop-field-input"
                        value={draft.timeoutSeconds}
                        onChange={(e) =>
                          updateDraft((prev) => ({
                            ...prev,
                            timeoutSeconds: Math.max(1, Math.min(86400, Number(e.target.value) || 1800)),
                          }))
                        }
                      />
                    </div>
                    <div className="cf-field">
                      <label>上游流程</label>
                      {upstreamCandidates.length === 0 ? (
                        <p className="cf-meta-text">无其他可选流程。</p>
                      ) : (
                        <div className="cf-picker-chips">
                          {upstreamCandidates.map((cand) => {
                            const active = draft.dependsOn.includes(cand.id);
                            return (
                              <button
                                key={cand.id}
                                type="button"
                                className="cf-toggle-chip"
                                data-active={active}
                                onClick={() => toggleStringArray("dependsOn", cand.id)}
                              >
                                {cand.name}
                              </button>
                            );
                          })}
                        </div>
                      )}
                    </div>
                    <div className="flex items-center justify-between gap-2">
                      <span className="text-xs text-[var(--fg)]">上游成功后自动触发</span>
                      <Switch
                        size="small"
                        checked={draft.autoTriggerOnUpstream}
                        onChange={(checked) => updateDraft((prev) => ({ ...prev, autoTriggerOnUpstream: checked }))}
                      />
                    </div>
                  </div>
                )}
              </div>

              {/* Declared Inputs */}
              <div className="cf-contract-group">
                <button
                  type="button"
                  className="cf-disclosure-btn w-full justify-between"
                  aria-expanded={contractOpen.inputs}
                  onClick={() => setContractOpen((p) => ({ ...p, inputs: !p.inputs }))}
                >
                  <span className="inline-flex items-center gap-1.5 font-semibold text-xs">
                    {contractOpen.inputs ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
                    <span>输入参数定义 ({draft.inputs.length})</span>
                  </span>
                </button>
                {contractOpen.inputs && (
                  <div className="space-y-2 mt-2">
                    {draft.inputs.map((inp, idx) => {
                      const isSecret = Boolean(inp.secret);
                      const defaultInputText = isSecret
                        ? ""
                        : (defaultDraftTexts[idx] ?? formatDefaultForEditor(inp));
                      const defaultErr = isSecret ? "" : (defaultDraftErrors[idx] ?? "");

                      return (
                        <div key={idx} className="cf-schema-row">
                          <div className="cf-form-grid-2">
                            <input
                              type="text"
                              className="desktop-field-input font-mono"
                              placeholder="参数名"
                              value={inp.name}
                              onChange={(e) =>
                                updateDraft((prev) => ({
                                  ...prev,
                                  inputs: prev.inputs.map((it, i) => (i === idx ? { ...it, name: e.target.value } : it)),
                                }))
                              }
                            />
                            <StudioSelect
                              size="small"
                              value={inp.type}
                              style={{ width: "100%" }}
                              onChange={(val) => {
                                const nextType = val as CodeFlowInputSchema["type"];
                                const curText = defaultDraftTexts[idx] ?? formatDefaultForEditor(inp);
                                if (!isSecret && curText.trim()) {
                                  const parsed = parseContractDefaultValue(nextType, curText);
                                  if (parsed.ok) {
                                    setDefaultDraftErrors((p) => {
                                      const n = { ...p };
                                      delete n[idx];
                                      return n;
                                    });
                                    setDefaultDraftTexts((p) => {
                                      const n = { ...p };
                                      delete n[idx];
                                      return n;
                                    });
                                    updateDraft((prev) => ({
                                      ...prev,
                                      inputs: prev.inputs.map((it, i) =>
                                        i === idx ? { ...it, type: nextType, default: parsed.value } : it,
                                      ),
                                    }));
                                  } else {
                                    setDefaultDraftTexts((p) => ({ ...p, [idx]: curText }));
                                    setDefaultDraftErrors((p) => ({ ...p, [idx]: parsed.error }));
                                    updateDraft((prev) => ({
                                      ...prev,
                                      inputs: prev.inputs.map((it, i) => (i === idx ? { ...it, type: nextType } : it)),
                                    }));
                                  }
                                } else {
                                  updateDraft((prev) => ({
                                    ...prev,
                                    inputs: prev.inputs.map((it, i) => (i === idx ? { ...it, type: nextType } : it)),
                                  }));
                                }
                              }}
                            >
                              {INPUT_TYPE_OPTIONS.map((tp) => (
                                <StudioSelect.Option key={tp} value={tp}>{tp}</StudioSelect.Option>
                              ))}
                            </StudioSelect>
                          </div>
                          <div className="cf-form-grid-2 mt-1.5">
                            <input
                              type="text"
                              className="desktop-field-input"
                              placeholder="显示名（可选）"
                              value={inp.label ?? ""}
                              onChange={(e) =>
                                updateDraft((prev) => ({
                                  ...prev,
                                  inputs: prev.inputs.map((it, i) => (i === idx ? { ...it, label: e.target.value } : it)),
                                }))
                              }
                            />
                            <input
                              type="text"
                              className="desktop-field-input"
                              disabled={isSecret}
                              title={isSecret ? "敏感参数不支持明文默认值，可复用密钥请使用凭据配置" : undefined}
                              placeholder={
                                isSecret
                                  ? "敏感参数不支持明文默认值，可复用密钥请使用凭据配置"
                                  : (inp.type === "array" ? "JSON 数组，如 [1,2]" : inp.type === "object" ? "JSON 对象，如 {}" : "默认值")
                              }
                              value={defaultInputText}
                              onChange={(e) => {
                                if (isSecret) return;
                                const rawVal = e.target.value;
                                const parsed = parseContractDefaultValue(inp.type, rawVal);
                                if (parsed.ok) {
                                  setDefaultDraftErrors((p) => {
                                    const n = { ...p };
                                    delete n[idx];
                                    return n;
                                  });
                                  setDefaultDraftTexts((p) => {
                                    const n = { ...p };
                                    delete n[idx];
                                    return n;
                                  });
                                  updateDraft((prev) => ({
                                    ...prev,
                                    inputs: prev.inputs.map((it, i) =>
                                      i === idx ? { ...it, default: parsed.value } : it,
                                    ),
                                  }));
                                } else {
                                  setDefaultDraftTexts((p) => ({ ...p, [idx]: rawVal }));
                                  setDefaultDraftErrors((p) => ({ ...p, [idx]: parsed.error }));
                                }
                              }}
                            />
                          </div>
                          {isSecret && (
                            <p className="cf-meta-text mt-1">
                              敏感参数不支持明文默认值，可复用密钥请使用凭据配置。
                            </p>
                          )}
                          {defaultErr && <span className="cf-field-error mt-1 block">{defaultErr}</span>}
                          <div className="flex items-center justify-between gap-2 mt-1.5">
                            <div className="flex items-center gap-3 text-[11px] text-[var(--muted)]">
                              <label className="inline-flex items-center gap-1">
                                <input
                                  type="checkbox"
                                  checked={Boolean(inp.required)}
                                  onChange={(e) =>
                                    updateDraft((prev) => ({
                                      ...prev,
                                      inputs: prev.inputs.map((it, i) => (i === idx ? { ...it, required: e.target.checked } : it)),
                                    }))
                                  }
                                />
                                必填
                              </label>
                              <label className="inline-flex items-center gap-1">
                                <input
                                  type="checkbox"
                                  checked={isSecret}
                                  onChange={(e) => {
                                    const nextSecret = e.target.checked;
                                    if (nextSecret) {
                                      setDefaultDraftTexts((p) => {
                                        const n = { ...p };
                                        delete n[idx];
                                        return n;
                                      });
                                      setDefaultDraftErrors((p) => {
                                        const n = { ...p };
                                        delete n[idx];
                                        return n;
                                      });
                                    }
                                    updateDraft((prev) => ({
                                      ...prev,
                                      inputs: prev.inputs.map((it, i) =>
                                        i === idx
                                          ? {
                                              ...it,
                                              secret: nextSecret,
                                              ...(nextSecret ? { default: undefined } : {}),
                                            }
                                          : it,
                                      ),
                                    }));
                                  }}
                                />
                                脱敏
                              </label>
                            </div>
                            <StudioButton
                              type="button"
                              className="studio-icon-button !w-6 !h-6 hover:!text-[var(--danger)]"
                              aria-label="删除输入参数"
                              onClick={() => {
                                setDefaultDraftTexts({});
                                setDefaultDraftErrors({});
                                updateDraft((prev) => ({
                                  ...prev,
                                  inputs: prev.inputs.filter((_, i) => i !== idx),
                                }));
                              }}
                            >
                              <Trash2 size={12} />
                            </StudioButton>
                          </div>
                        </div>
                      );
                    })}
                    <StudioButton
                      type="button"
                      className="studio-button !min-h-7 !px-2.5"
                      onClick={() =>
                        updateDraft((prev) => ({
                          ...prev,
                          inputs: [...prev.inputs, { name: "", label: "", type: "string", required: false, secret: false }],
                        }))
                      }
                    >
                      <Plus size={12} />
                      <span>添加参数</span>
                    </StudioButton>
                  </div>
                )}
              </div>

              {/* Declared Outputs */}
              <div className="cf-contract-group">
                <button
                  type="button"
                  className="cf-disclosure-btn w-full justify-between"
                  aria-expanded={contractOpen.outputs}
                  onClick={() => setContractOpen((p) => ({ ...p, outputs: !p.outputs }))}
                >
                  <span className="inline-flex items-center gap-1.5 font-semibold text-xs">
                    {contractOpen.outputs ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
                    <Database size={12} /> 输出数据集 ({draft.outputs.length})
                  </span>
                </button>
                {contractOpen.outputs && (
                  <div className="space-y-2 mt-2">
                    {draft.outputs.map((outItem: CodeFlowOutputSchema, idx: number) => (
                      <div key={idx} className="cf-schema-row">
                        <div className="cf-form-grid-2">
                          <input
                            type="text"
                            className="desktop-field-input font-mono"
                            placeholder="数据集名"
                            value={outItem.datasetName}
                            onChange={(e) =>
                              updateDraft((prev) => ({
                                ...prev,
                                outputs: prev.outputs.map((it, i) => (i === idx ? { ...it, datasetName: e.target.value } : it)),
                              }))
                            }
                          />
                          <input
                            type="text"
                            className="desktop-field-input font-mono"
                            placeholder="业务主键字段"
                            value={outItem.businessKeyField ?? ""}
                            onChange={(e) =>
                              updateDraft((prev) => ({
                                ...prev,
                                outputs: prev.outputs.map((it, i) => (i === idx ? { ...it, businessKeyField: e.target.value } : it)),
                              }))
                            }
                          />
                        </div>
                        <div className="flex items-center justify-between gap-2 mt-1.5">
                          <input
                            type="text"
                            className="desktop-field-input flex-1"
                            placeholder="中文说明（可选）"
                            value={outItem.label ?? ""}
                            onChange={(e) =>
                              updateDraft((prev) => ({
                                ...prev,
                                outputs: prev.outputs.map((it, i) => (i === idx ? { ...it, label: e.target.value } : it)),
                              }))
                            }
                          />
                          <StudioButton
                            type="button"
                            className="studio-icon-button !w-7 !h-7 hover:!text-[var(--danger)]"
                            aria-label="删除输出数据集"
                            onClick={() =>
                              updateDraft((prev) => ({
                                ...prev,
                                outputs: prev.outputs.filter((_, i) => i !== idx),
                              }))
                            }
                          >
                            <Trash2 size={12} />
                          </StudioButton>
                        </div>
                      </div>
                    ))}
                    <StudioButton
                      type="button"
                      className="studio-button !min-h-7 !px-2.5"
                      onClick={() =>
                        updateDraft((prev) => ({
                          ...prev,
                          outputs: [...prev.outputs, { datasetName: "", businessKeyField: "record_key", label: "" }],
                        }))
                      }
                    >
                      <Plus size={12} />
                      <span>添加数据集</span>
                    </StudioButton>
                  </div>
                )}
              </div>
            </div>
          </aside>
        </div>
      )}

      {/* TAB 3: 版本与记录 */}
      {tab === "history" && (
        <div className="cf-history-layout">
          <div className="desktop-surface-card cf-history-card">
            <div className="cf-card-head">
              <h3>版本快照 ({snapshots.length})</h3>
              <StudioButton type="button" className="studio-icon-button !w-7 !h-7" aria-label="刷新快照" onClick={() => void fetchHistoryData()}>
                <RefreshCw size={13} className={snapshotsLoading ? "animate-spin" : undefined} />
              </StudioButton>
            </div>

            {snapshotsLoading && snapshots.length === 0 ? (
              <div className="cf-inline-state mt-3" role="status">
                <Loader2 size={14} className="animate-spin" />
                <span>读取版本快照…</span>
              </div>
            ) : snapshotsError ? (
              <div className="cf-inline-error flex-col mt-3" role="alert">
                <div className="flex items-center gap-1.5">
                  <AlertCircle size={14} />
                  <span>{snapshotsError}</span>
                </div>
                <StudioButton type="button" className="studio-button !min-h-7 !px-2.5 mt-1" onClick={() => void fetchHistoryData()}>
                  <RefreshCw size={12} />
                  <span>重试</span>
                </StudioButton>
              </div>
            ) : snapshots.length === 0 ? (
              <div className="cf-inline-empty mt-3">暂无版本快照。</div>
            ) : (
              <div className="cf-history-list mt-3">
                {snapshots.map((snap) => {
                  const open = expandedSnapVer === snap.version;
                  const isCurrent = snap.version === loadedVersion;
                  const snapCode = snap.workflow?.entryCode || "";
                  return (
                    <div key={snap.id} className="cf-snapshot-item">
                      <div className="cf-snapshot-head">
                        <div className="flex items-center gap-2 min-w-0 flex-wrap">
                          <span className="cf-chip-accent tabular-nums">v{snap.version}</span>
                          {isCurrent && <span className="desktop-badge desktop-badge-success">当前</span>}
                          <span className="cf-meta-text tabular-nums">{formatDateTime(snap.createdAt)}</span>
                          {snap.note && <span className="cf-meta-text truncate">{snap.note}</span>}
                        </div>
                        <div className="flex items-center gap-1.5 shrink-0">
                          <StudioButton
                            type="button"
                            className="studio-button !min-h-7 !px-2"
                            onClick={() => setExpandedSnapVer(open ? null : snap.version)}
                          >
                            <span>{open ? "收起源码" : "查看源码"}</span>
                          </StudioButton>
                          {!isCurrent && (
                            <StudioButton
                              type="button"
                              className="studio-button !min-h-7 !px-2"
                              onClick={() => setRollbackTarget(snap)}
                            >
                              <RotateCcw size={12} />
                              <span>回滚此版本</span>
                            </StudioButton>
                          )}
                        </div>
                      </div>
                      {open && (
                        <div className="mt-2 space-y-1.5">
                          <div className="cf-meta-text">{computeSimpleDiffSummary(snapCode, draft.entryCode)}</div>
                          <pre className="cf-stage-log-pre">{snapCode}</pre>
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            )}
          </div>

          <div className="desktop-surface-card cf-history-card">
            <div className="cf-card-head">
              <h3>近期执行记录 ({recentRuns.length})</h3>
              <StudioButton type="button" className="studio-icon-button !w-7 !h-7" aria-label="刷新执行记录" onClick={() => void fetchHistoryData()}>
                <RefreshCw size={13} className={recentRunsLoading ? "animate-spin" : undefined} />
              </StudioButton>
            </div>

            {recentRunsLoading && recentRuns.length === 0 ? (
              <div className="cf-inline-state mt-3" role="status">
                <Loader2 size={14} className="animate-spin" />
                <span>读取执行记录…</span>
              </div>
            ) : recentRunsError ? (
              <div className="cf-inline-error flex-col mt-3" role="alert">
                <div className="flex items-center gap-1.5">
                  <AlertCircle size={14} />
                  <span>{recentRunsError}</span>
                </div>
                <StudioButton type="button" className="studio-button !min-h-7 !px-2.5 mt-1" onClick={() => void fetchHistoryData()}>
                  <RefreshCw size={12} />
                  <span>重试</span>
                </StudioButton>
              </div>
            ) : recentRuns.length === 0 ? (
              <div className="cf-inline-empty mt-3">暂无执行记录。</div>
            ) : (
              <div className="cf-history-list mt-3">
                {recentRuns.map((run) => (
                  <button
                    key={run.runId}
                    type="button"
                    className="cf-run-row"
                    onClick={() => {
                      setTab("execute");
                      void loadTaskIntoTimeline(run.runId);
                    }}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <div className="flex items-center gap-2 min-w-0">
                        <DesktopTaskStatusBadge task={run} />
                        <code className="cf-meta-text truncate">#{run.runId}</code>
                      </div>
                      <span className="text-xs font-semibold tabular-nums">{run.totalRows} 条</span>
                    </div>
                    <div className="flex items-center justify-between gap-2 mt-1.5 cf-meta-text tabular-nums">
                      <span className="inline-flex items-center gap-1">
                        <Clock size={11} />
                        {run.queuedAt ? formatDateTime(run.queuedAt) : "—"}
                      </span>
                      <span>{run.durationMs > 0 ? formatDuration(run.durationMs) : "—"}</span>
                    </div>
                  </button>
                ))}
              </div>
            )}
          </div>
        </div>
      )}

      {/* Rollback Confirmation Modal (Portal-mounted) */}
      {rollbackTarget && createPortal(
        <div
          className="cf-portal-backdrop"
          role="presentation"
          onMouseDown={(e) => {
            if (e.target === e.currentTarget && !rollingBack) setRollbackTarget(null);
          }}
        >
          <div className="cf-portal-modal cf-portal-modal-sm" role="dialog" aria-modal="true" aria-label="确认回滚版本">
            <header className="cf-portal-header">
              <div className="cf-portal-title">
                <span className="cf-portal-icon"><RotateCcw size={16} /></span>
                <h2>回滚版本</h2>
              </div>
              <StudioButton
                type="button"
                className="studio-icon-button"
                disabled={rollingBack}
                aria-label="取消"
                onClick={() => setRollbackTarget(null)}
              >
                <X size={15} />
              </StudioButton>
            </header>
            <div className="p-4 text-[13px] leading-relaxed text-[var(--fg)] space-y-3">
              <p className="m-0">
                确认将「{draft.name}」回滚至 <strong>v{rollbackTarget.version}</strong>？系统会基于该快照创建一个新的版本号，历史快照不会丢失。
              </p>
              {isDirty && (
                <div className="cf-confirm-inline" role="alert">
                  <span>当前编辑器中存在未保存修改，确认回滚将覆盖本地草稿。</span>
                </div>
              )}
            </div>
            <footer className="cf-portal-footer">
              <StudioButton type="button" className="studio-button" disabled={rollingBack} onClick={() => setRollbackTarget(null)}>
                取消
              </StudioButton>
              <StudioButton type="button" className="studio-button primary-button" disabled={rollingBack} onClick={() => void handleConfirmRollback()}>
                {rollingBack ? "回滚中…" : "确认回滚"}
              </StudioButton>
            </footer>
          </div>
        </div>,
        document.body,
      )}
    </section>
  );
}
