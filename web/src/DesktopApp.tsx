import { Suspense, lazy, useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { Modal } from "@arco-design/web-react";
import { ArrowLeft, CalendarClock, ChevronsRight, Database, Globe, ListChecks, LoaderCircle, MonitorCog, Moon, Play, Settings, ShieldAlert, Sun, Tags, Waypoints } from "lucide-react";
import { StudioButton } from "@/components/ui/StudioButton";
import { StudioSelect } from "@/components/ui/StudioSelect";
import { StudioTooltipLayer } from "@/components/ui/StudioTooltipLayer";
import { DesktopNotice, SETTINGS_SAVED_TITLE, type OperationNotice } from "./DesktopNotice";
import { DesktopSystemStatus } from "./DesktopSystemStatus";
import { DesktopWorkflowList } from "./DesktopWorkflowList";
import { clearDataMigrationNotice, readDataMigrationNotice, readDesktopGeneralSettings, readLastDesktopPage, saveDesktopGeneralSettings,
  type DesktopGeneralSettings, type DesktopPage, type DesktopTheme } from "./desktopPreferences";
import { setActiveLanguagePreference, syncLocaleFromEnvironment, t, translateRuntimeMessage, useI18n, type LanguagePreference } from "@/i18n";
import type { WebSettingsTab } from "./DesktopSettingsView";
import type { RunFeedback } from "@/components/WorkflowRunControls";
import {
  RulesManagerView,
  RuntimeEnvView,
  TaskCenterView,
  EMPTY_TASK_STATS,
  isActiveTaskStatus,
  type DesktopRuleRecord,
  type DesktopRuntimeProfile,
  type DesktopTaskDetail,
  type DesktopTaskAction,
  type DesktopTaskPage,
  type DesktopTaskStatusFilter,
  type DesktopTaskSummary,
  type PendingTaskCheckpoint,
} from "./DesktopViews";
import { refreshNodeCatalog } from "@/engine/nodePackages";
import { NodeManagerModal } from "@/components/nodes/NodeManagerModal";
import { openNodeManager, useNodeManagerStore } from "@/store/useNodeManagerStore";
import { copyWorkflow, createWorkflow, parseWorkflow } from "@/engine/workflowDrafts";
import { readPreference, savePreference } from "@/engine/appearance";
import { useWorkflowStore, type NodeExecStatus } from "@/store/useWorkflowStore";
import type { FieldSchema, GFlowWorkflow, WorkflowOperation, WorkflowOperationResult } from "@/protocol/types";
import type { InitialBootstrapPayload } from "./boot";
import { ScheduleEditorModal } from "./ScheduleEditorModal";
import { ScheduleManagerView } from "./ScheduleManagerView";
import { DataCenterView } from "./DataCenterView";
import { ProductIntelView } from "./ProductIntelView";
import { OutputTargetsModal } from "./OutputTargetsModal";
import { ProxyManagerView } from "./ProxyManagerView";
import {
  PROXY_DISPATCH_MODE_OPTIONS,
  type DesktopProxyProfile,
  type ProxyDispatchMode,
} from "./proxyTypes";
import {
  EMPTY_DATA_STATS,
  type DataCenterStats,
  type OutputTargetKind,
  type OutputTargetProfile,
  type StorageStatus,
} from "./dataCenterTypes";
import {
  DEFAULT_SCHEDULER_SETTINGS,
  EMPTY_SCHEDULE_STATS,
  type DesktopScheduleRecord,
  type DesktopScheduleStats,
  type DesktopSchedulerSettings,
  type MissedScheduleAlert,
  type ScheduleDraftInput,
} from "./scheduleTypes";

// Load secondary workbench pages only when opened.
const CoreStudioHost = lazy(() => import("./CoreStudioHost"));
const DesktopSettingsView = lazy(() => import("./DesktopSettingsView"));

type DesktopNavTab = DesktopPage | "studio-edit" | "studio-readonly";
const DESKTOP_NAV_ITEMS = [
  { id: "rules", label: "流程管理", Icon: Waypoints },
  { id: "tasks", label: "任务中心", Icon: ListChecks },
  { id: "schedules", label: "计划任务", Icon: CalendarClock },
  { id: "data", label: "数据中心", Icon: Database },
  { id: "attributes", label: "属性中心", Icon: Tags },
  { id: "runtime", label: "运行环境", Icon: MonitorCog },
  { id: "proxies", label: "代理网络", Icon: Globe },
  { id: "settings", label: "设置", Icon: Settings },
] as const;
const TASK_PAGE_SIZE = 30;

function parseTaskInputs(fields: FieldSchema[], values: Record<string, string>): Record<string, unknown> {
  const result: Record<string, unknown> = {};
  for (const field of fields) {
    const raw = values[field.name] ?? "";
    if (!raw.trim()) {
      if (field.required && field.default == null) throw new Error(t("请填写「{name}」。", { name: field.name }));
      continue;
    }
    switch (field.type) {
      case "boolean": result[field.name] = raw === "true"; break;
      case "number": {
        const value = Number(raw);
        if (!Number.isFinite(value)) throw new Error(t("「{name}」需要有效的数值。", { name: field.name }));
        result[field.name] = value;
        break;
      }
      case "object": case "array": case "any": {
        try {
          const value: unknown = JSON.parse(raw);
          if (field.type === "array" && !Array.isArray(value)) throw new Error();
          if (field.type === "object" && (!value || typeof value !== "object" || Array.isArray(value))) throw new Error();
          result[field.name] = value;
        } catch {
          throw new Error(
            field.type === "array"
              ? t("「{name}」需要有效的 JSON 数组。", { name: field.name })
              : field.type === "object"
                ? t("「{name}」需要有效的 JSON 对象。", { name: field.name })
                : t("「{name}」需要有效的 JSON 值。", { name: field.name }),
          );
        }
        break;
      }
      default: result[field.name] = raw;
    }
  }
  return result;
}

function showTaskResult(detail: DesktopTaskDetail, options?: { initial?: boolean }) {
  const state = useWorkflowStore.getState();
  if (isActiveTaskStatus(detail.status)) {
    const expectedSession = detail.sessionId || `task_${detail.runId}`;
    const nextStatuses: Record<string, NodeExecStatus> = {};
    const nextDurations: Record<string, number> = {};
    const nextErrors: Record<string, string> = {};
    const nextSamples: Record<string, any> = options?.initial ? {} : { ...state.pinnedSamples };
    const traces = detail.traces ?? [];
    for (const trace of traces) {
      nextStatuses[trace.nodeId] = trace.status;
      nextDurations[trace.nodeId] = trace.durationMs;
      if (trace.output !== undefined && trace.output !== null) nextSamples[trace.nodeId] = trace.output;
      if (trace.error) nextErrors[trace.nodeId] = trace.error;
    }
    if (detail.liveState) {
      Object.assign(nextStatuses, detail.liveState.nodeStatuses);
      Object.assign(nextDurations, detail.liveState.nodeDurations);
      Object.assign(nextErrors, detail.liveState.nodeErrors);
    }
    const autoFollow = options?.initial ? true : state.traceAutoFollow;
    const nextSelectedTrace = autoFollow
      ? (traces.length ? traces.length - 1 : null)
      : (state.selectedTrace !== null && state.selectedTrace < traces.length
          ? state.selectedTrace
          : (traces.length ? traces.length - 1 : null));
    useWorkflowStore.setState({
      ...(state.sessionId !== expectedSession ? { sessionId: expectedSession } : {}),
      isRunning: detail.status === "running" || detail.status === "pausing",
      traces,
      datasets: detail.datasets ?? {},
      runSource: state.workflow,
      nodeStatuses: nextStatuses,
      nodeDurations: nextDurations,
      nodeErrors: nextErrors,
      loopIterations: detail.liveState?.loopIterations ?? state.loopIterations,
      pinnedSamples: nextSamples,
      activeHumanCheckpoint: detail.activeCheckpoint ?? null,
      selectedTrace: nextSelectedTrace,
      ...(options?.initial ? { traceAutoFollow: true } : {}),
    });
    return;
  }
  const keepManualTrace = state.traceAutoFollow === false;
  const selectedTrace = state.selectedTrace;
  state.applyRunResult({
    runId: detail.runId, workflowId: detail.workflowSnapshot.id,
    status: detail.status === "completed" ? "completed" : detail.status === "stopped" ? "stopped" : "failed",
    traces: detail.traces, datasets: detail.datasets,
  }, state.workflow, false);
  useWorkflowStore.setState((current) => ({
    ...(current.centerView === "browser" ? { centerView: "flow" as const, bottomDockOpen: true } : {}),
    ...(keepManualTrace && selectedTrace !== null && selectedTrace < detail.traces.length ? { selectedTrace } : {}),
  }));
}

async function requireSuccess(response: Response, fallback: string) {
  if (response.ok) return;
  const payload = await response.json().catch(() => null);
  const detail = typeof payload?.detail === "string" ? payload.detail : "";
  throw new Error(
    detail
      ? translateRuntimeMessage(detail)
      : t("{message}（HTTP {status}）", { message: t(fallback), status: response.status }),
  );
}

async function actuatorServiceOnline(signal: AbortSignal) {
  try {
    const response = await fetch("/api/actuator/health", { signal, cache: "no-store" });
    return response.ok && (await response.json()).service === "geefox-actuator";
  } catch {
    return false;
  }
}

export function DesktopApp({ initialBootstrap }: { initialBootstrap?: InitialBootstrapPayload | null }) {
  const { t, translateRuntimeMessage } = useI18n();
  const actuatorOnline = useWorkflowStore((s) => s.actuatorOnline);
  const activeWorkflowId = useWorkflowStore((s) => s.workflow.id);
  const currentWorkflow = useWorkflowStore((s) => s.workflow);
  const activeAgentWorkflowIds = useWorkflowStore((s) => s.activeAgentWorkflowIds);
  const [migrationNotice] = useState(readDataMigrationNotice);
  const [generalSettings, setGeneralSettings] = useState(readDesktopGeneralSettings);
  const [navTab, setNavTab] = useState<DesktopNavTab>(() => {
    if (migrationNotice) return "settings";
    return generalSettings.startupPage === "last" ? readLastDesktopPage() : generalSettings.startupPage;
  });
  const navTabRef = useRef(navTab);
  navTabRef.current = navTab;
  const [menuExpanded, setMenuExpanded] = useState(() =>
    generalSettings.rememberMenu && readPreference("desktop.menu-expanded") === "true");
  const menuToggle = useRef<HTMLButtonElement>(null);
  const [operationNotice, setOperationNotice] = useState<OperationNotice | null>(() => {
    if (!migrationNotice) return null;
    return migrationNotice.warning
      ? {
          state: "error",
          title: t("数据已迁移，旧目录未完全清理"),
          detail: translateRuntimeMessage(migrationNotice.warning),
        }
      : { state: "success", title: SETTINGS_SAVED_TITLE };
  });
  const [lastRunFeedback, setRunFeedback] = useState<RunFeedback | null>(null);
  useEffect(() => {
    if (migrationNotice) clearDataMigrationNotice();
  }, [migrationNotice]);
  useEffect(() => {
    const saved = () => setOperationNotice({ state: "success", title: SETTINGS_SAVED_TITLE });
    window.addEventListener("geefox:settings-saved", saved);
    return () => window.removeEventListener("geefox:settings-saved", saved);
  }, []);
  useEffect(() => {
    if (navTab !== "studio-edit") setRunFeedback(null);
  }, [navTab]);
  useEffect(() => {
    if (!operationNotice || operationNotice.state === "error") return;
    const timer = window.setTimeout(() => setOperationNotice(null), 3200);
    return () => window.clearTimeout(timer);
  }, [operationNotice]);
  const [rules, setRules] = useState<DesktopRuleRecord[]>(
    () => (initialBootstrap?.rules as DesktopRuleRecord[] | undefined) ?? [],
  );
  const rulesRef = useRef(rules);
  rulesRef.current = rules;
  const ruleVersionsRef = useRef<Map<string, number>>(
    new Map(
      ((initialBootstrap?.rules as DesktopRuleRecord[] | undefined) ?? [])
        .filter((r) => typeof r.version === "number")
        .map((r) => [r.id, r.version as number]),
    ),
  );
  const [taskResult, setTaskResult] = useState<DesktopTaskPage>(() => ({
    tasks: initialBootstrap?.tasks ?? [], stats: initialBootstrap?.taskStats ?? EMPTY_TASK_STATS,
    total: initialBootstrap?.taskTotal ?? 0, page: 1, pageSize: TASK_PAGE_SIZE,
    maxParallel: initialBootstrap?.taskMaxParallel ?? 3,
    captureStepScreenshots: initialBootstrap?.taskCaptureStepScreenshots ?? true,
    pendingCheckpoints: initialBootstrap?.pendingCheckpoints ?? [],
  }));
  const [settingsTabRequest, setSettingsTabRequest] = useState<{ tab: WebSettingsTab; seq: number } | null>(null);
  const [storageStatus, setStorageStatus] = useState<StorageStatus | null>(
    () => initialBootstrap?.storageStatus ?? null,
  );
  const [outputTargets, setOutputTargets] = useState<OutputTargetProfile[]>(
    () => initialBootstrap?.outputTargets ?? [],
  );
  const [proxies, setProxies] = useState<DesktopProxyProfile[]>(
    () => initialBootstrap?.proxies ?? [],
  );
  const [dataStats, setDataStats] = useState<DataCenterStats>(
    () => initialBootstrap?.dataStats ?? EMPTY_DATA_STATS,
  );
  const [outputTargetsModal, setOutputTargetsModal] = useState<{ open: boolean; kind?: OutputTargetKind }>({
    open: false,
  });
  useEffect(() => {
    const onOpenTargets = (evt: Event) => {
      const detail = (evt as CustomEvent<{ kind?: OutputTargetKind }>).detail;
      setOutputTargetsModal({ open: true, kind: detail?.kind });
    };
    const onOpenProxies = () => {
      setNavTab("proxies");
    };
    const onOpenRuntime = () => {
      useNodeManagerStore.getState().closeNodeManager();
      setNavTab("runtime");
    };
    window.addEventListener("geefox:open-output-targets", onOpenTargets);
    window.addEventListener("geefox:open-proxies", onOpenProxies);
    window.addEventListener("geefox:open-runtime", onOpenRuntime);
    return () => {
      window.removeEventListener("geefox:open-output-targets", onOpenTargets);
      window.removeEventListener("geefox:open-proxies", onOpenProxies);
      window.removeEventListener("geefox:open-runtime", onOpenRuntime);
    };
  }, []);
  const [taskPage, setTaskPage] = useState(1);
  const [taskQuery, setTaskQuery] = useState("");
  const [taskStatus, setTaskStatus] = useState<DesktopTaskStatusFilter>("all");
  const [taskRevision, reloadTasks] = useState(0);
  const [taskLoading, setTaskLoading] = useState(false);
  const [taskListUnavailable, setTaskListUnavailable] = useState(false);
  const [taskDetailUnavailable, setTaskDetailUnavailable] = useState(false);
  const [pendingTaskAction, setPendingTaskAction] = useState<{ runId: string; action: DesktopTaskAction } | null>(null);
  const [pendingTaskDelete, setPendingTaskDelete] = useState<DesktopTaskSummary | null>(null);
  const taskLimitEpoch = useRef(0);
  const [pendingRuleDelete, setPendingRuleDelete] = useState<DesktopRuleRecord | null>(null);
  const [deletingRule, setDeletingRule] = useState(false);
  const [schedules, setSchedules] = useState<DesktopScheduleRecord[]>(
    () => initialBootstrap?.schedules ?? [],
  );
  const [scheduleStats, setScheduleStats] = useState<DesktopScheduleStats>(
    () => initialBootstrap?.scheduleStats ?? EMPTY_SCHEDULE_STATS,
  );
  const [schedulerSettings, setSchedulerSettings] = useState<DesktopSchedulerSettings>(
    () => initialBootstrap?.schedulerSettings ?? DEFAULT_SCHEDULER_SETTINGS,
  );
  const [missedSchedules, setMissedSchedules] = useState<MissedScheduleAlert[]>(
    () => initialBootstrap?.missedSchedules ?? [],
  );
  const [missedActionBusy, setMissedActionBusy] = useState(false);
  const [scheduleLoading, setScheduleLoading] = useState(false);
  const [pendingScheduleActionId, setPendingScheduleActionId] = useState<string | null>(null);
  const [pendingScheduleDelete, setPendingScheduleDelete] = useState<DesktopScheduleRecord | null>(null);
  const [deletingSchedule, setDeletingSchedule] = useState(false);
  const [scheduleModal, setScheduleModal] = useState<{
    editing?: DesktopScheduleRecord | null;
    ruleId?: string | null;
    initialDraft?: ScheduleDraftInput | null;
  } | null>(null);
  const replayRequest = useRef(0);
  const ruleWriteEpoch = useRef(0);
  useLayoutEffect(() => {
    if (navTab !== "tasks" && navTab !== "studio-readonly") replayRequest.current += 1;
  }, [navTab]);
  const [runtimes, setRuntimes] = useState<DesktopRuntimeProfile[]>(
    () => (initialBootstrap?.runtimes as DesktopRuntimeProfile[] | undefined) ?? [],
  );
  const [activeRuntime, setActiveRuntime] = useState<DesktopRuntimeProfile | null>(() => {
    const active = initialBootstrap?.activeRuntime as DesktopRuntimeProfile | undefined;
    if (active) return active;
    const list = initialBootstrap?.runtimes as DesktopRuntimeProfile[] | undefined;
    return list?.[0] ?? null;
  });
  const [activeTaskDetail, setActiveTaskDetail] = useState<DesktopTaskDetail | null>(null);
  const [taskRule, setTaskRule] = useState<DesktopRuleRecord | null>(null);
  const [taskPickerOpen, setTaskPickerOpen] = useState(false);
  const [taskRuntimeId, setTaskRuntimeId] = useState("");
  const [taskProxyMode, setTaskProxyMode] = useState<ProxyDispatchMode>("inherit");
  const [taskProxyId, setTaskProxyId] = useState("");
  const [taskInputs, setTaskInputs] = useState<Record<string, string>>({});
  const [submittingTask, setSubmittingTask] = useState(false);
  const taskSubmission = useRef(false);
  const ruleWrites = useRef<Promise<boolean>>(Promise.resolve(true));

  const [bootstrapLive, setBootstrapLive] = useState(() => Boolean(initialBootstrap?.fromLive));
  const [dataDir, setDataDir] = useState(migrationNotice?.dataDir ?? initialBootstrap?.dataDir);
  const [themePreview, setThemePreview] = useState<DesktopTheme | null>(null);
  const [systemTheme, setSystemTheme] = useState<"light" | "dark">(() =>
    matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
  const themeChoice = (navTab === "settings" ? themePreview : null) ?? generalSettings.theme;
  const theme = themeChoice === "system" ? systemTheme : themeChoice;

  useEffect(() => {
    const media = matchMedia("(prefers-color-scheme: dark)");
    const update = () => setSystemTheme(media.matches ? "dark" : "light");
    media.addEventListener("change", update);
    update();
    return () => media.removeEventListener("change", update);
  }, []);

  useLayoutEffect(() => {
    document.body.dataset.theme = theme;
    if (theme === "dark") document.body.setAttribute("arco-theme", "dark");
    else document.body.removeAttribute("arco-theme");
  }, [theme]);

  useEffect(() => {
    syncLocaleFromEnvironment();
  }, [generalSettings.language]);

  useEffect(() => {
    if (navTab !== "studio-edit" && navTab !== "studio-readonly") savePreference("desktop.last-page", navTab);
  }, [navTab]);

  useEffect(() => {
    if (generalSettings.rememberMenu) savePreference("desktop.menu-expanded", String(menuExpanded));
  }, [generalSettings.rememberMenu, menuExpanded]);

  useEffect(() => {
    if (initialBootstrap?.fromLive || initialBootstrap?.actuatorOnline) {
      const state = useWorkflowStore.getState();
      state.setServiceHealth(
        initialBootstrap.actuatorOnline ?? (Boolean(initialBootstrap.fromLive) || state.actuatorOnline),
        false,
      );
    }
  }, [initialBootstrap]);

  const toggleTheme = useCallback(() => {
    const next: DesktopGeneralSettings = { ...generalSettings, theme: theme === "dark" ? "light" : "dark" };
    saveDesktopGeneralSettings(next);
    setThemePreview(null);
    setGeneralSettings(next);
  }, [generalSettings, theme]);

  const handleSaveGeneral = (settings: DesktopGeneralSettings) => {
    if (!saveDesktopGeneralSettings(settings)) {
      throw new Error(t("无法写入通用设置，请重试。"));
    }
    setGeneralSettings(settings);
    setActiveLanguagePreference(settings.language);
  };

  const handleChangeLanguage = useCallback((language: LanguagePreference) => {
    const next: DesktopGeneralSettings = { ...generalSettings, language };
    saveDesktopGeneralSettings(next);
    setGeneralSettings(next);
    setActiveLanguagePreference(language);
  }, [generalSettings]);

  const fetchBootstrap = useCallback(async () => {
    const epoch = ruleWriteEpoch.current;
    const limitEpoch = taskLimitEpoch.current;
    try {
      const resp = await fetch("/api/actuator/desktop/bootstrap", {
        cache: "no-store",
        signal: AbortSignal.timeout(3000),
      });
      if (!resp.ok) return false;
      const fromCache = resp.headers.get("X-Geefox-Source") === "cache";
      if (fromCache) return false;
      const data = await resp.json();
      if (epoch === ruleWriteEpoch.current) {
        const nextRules: DesktopRuleRecord[] = data.rules ?? [];
        setRules(nextRules);
        const editingId = navTabRef.current === "studio-edit" ? useWorkflowStore.getState().workflow.id : null;
        for (const r of nextRules) {
          if (typeof r.version === "number" && (r.id !== editingId || !ruleVersionsRef.current.has(r.id))) {
            ruleVersionsRef.current.set(r.id, r.version);
          }
        }
      }
      if (data.taskStats) setTaskResult((current) => ({
        ...current, stats: data.taskStats,
        ...(Array.isArray(data.pendingCheckpoints) ? { pendingCheckpoints: data.pendingCheckpoints } : {}),
        maxParallel: limitEpoch === taskLimitEpoch.current ? data.taskMaxParallel ?? current.maxParallel : current.maxParallel,
        captureStepScreenshots: limitEpoch === taskLimitEpoch.current
          ? (data.taskCaptureStepScreenshots ?? current.captureStepScreenshots ?? true)
          : current.captureStepScreenshots,
      }));
      if (typeof data.dataDir === "string") setDataDir(data.dataDir);
      if (Array.isArray(data.schedules)) setSchedules(data.schedules);
      if (data.scheduleStats) setScheduleStats(data.scheduleStats);
      if (limitEpoch === taskLimitEpoch.current && data.schedulerSettings) {
        setSchedulerSettings(data.schedulerSettings);
      }
      if (Array.isArray(data.missedSchedules)) setMissedSchedules(data.missedSchedules);
      if (data.storageStatus) setStorageStatus(data.storageStatus);
      if (Array.isArray(data.outputTargets)) setOutputTargets(data.outputTargets);
      if (Array.isArray(data.proxies)) setProxies(data.proxies);
      if (data.dataStats) setDataStats(data.dataStats);
      setRuntimes(data.runtimes ?? []);
      setActiveRuntime(data.activeRuntime ?? data.runtimes?.[0] ?? null);
      if (!fromCache) {
        setBootstrapLive(true);
        useWorkflowStore.getState().setServiceHealth(true, false);
      }
      return !fromCache;
    } catch {
      return false;
    }
  }, []);

  // Poll until live Python sidecar responds (cached fallback populates UI immediately in <1ms)
  useEffect(() => {
    if (bootstrapLive) return;
    let cancelled = false;
    let timer: number;
    const poll = async () => {
      const isLive = await fetchBootstrap();
      if (!isLive && !cancelled) {
        timer = window.setTimeout(poll, 450);
      }
    };
    void poll();
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [bootstrapLive, fetchBootstrap]);

  useEffect(() => {
    if (actuatorOnline) void fetchBootstrap();
  }, [fetchBootstrap, actuatorOnline]);

  const hasActiveTasks = taskResult.stats.running > 0
    || taskResult.stats.queued > 0
    || (taskResult.stats.paused ?? 0) > 0
    || (taskResult.stats.waitingHuman ?? 0) > 0
    || (taskResult.pendingCheckpoints?.length ?? 0) > 0;
  const refreshTaskRows = navTab === "tasks";
  const refreshTaskTotals = !refreshTaskRows && hasActiveTasks;
  useEffect(() => {
    const onResolved = () => reloadTasks((revision) => revision + 1);
    window.addEventListener("geefox:human-checkpoint-resolved", onResolved);
    return () => window.removeEventListener("geefox:human-checkpoint-resolved", onResolved);
  }, []);
  useEffect(() => {
    if (!refreshTaskRows && !refreshTaskTotals) return;
    const controller = new AbortController();
    let timer: number;
    const pollMs = hasActiveTasks ? 1200 : 2000;
    const refresh = async () => {
      const limitEpoch = taskLimitEpoch.current;
      try {
        const params = new URLSearchParams(refreshTaskRows
          ? { page: String(taskPage), pageSize: String(TASK_PAGE_SIZE), q: taskQuery.trim() }
          : { pageSize: "1" });
        if (refreshTaskRows && taskStatus !== "all") params.set("status", taskStatus);
        const response = await fetch(`/api/actuator/desktop/tasks?${params}`, {
          signal: AbortSignal.any([controller.signal, AbortSignal.timeout(4500)]), cache: "no-store",
        });
        await requireSuccess(response, t("任务列表读取失败"));
        const result: DesktopTaskPage = await response.json();
        if (!controller.signal.aborted) {
          setTaskResult((current) => ({
            ...(refreshTaskRows ? result : current), stats: result.stats,
            pendingCheckpoints: result.pendingCheckpoints ?? [],
            maxParallel: limitEpoch === taskLimitEpoch.current ? result.maxParallel : current.maxParallel,
            captureStepScreenshots: limitEpoch === taskLimitEpoch.current
              ? (result.captureStepScreenshots ?? current.captureStepScreenshots ?? true)
              : current.captureStepScreenshots,
          }));
          if (refreshTaskRows) setTaskListUnavailable(false);
        }
      } catch {
        if (!controller.signal.aborted && refreshTaskRows) setTaskListUnavailable(true);
      } finally {
        if (!controller.signal.aborted) {
          setTaskLoading(false);
          timer = window.setTimeout(refresh, pollMs);
        }
      }
    };
    setTaskLoading(refreshTaskRows);
    timer = window.setTimeout(refresh, refreshTaskRows && taskQuery ? 200 : 0);
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [refreshTaskRows, refreshTaskTotals, hasActiveTasks, taskPage, taskQuery, taskStatus, taskRevision]);

  useEffect(() => {
    const controller = new AbortController();
    let timer: number;
    const check = async () => {
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(4000)]);
      const actuator = await actuatorServiceOnline(signal);
      if (!controller.signal.aborted) {
        useWorkflowStore.getState().setServiceHealth(actuator, false);
        timer = window.setTimeout(check, actuator ? 4500 : 1000);
      }
    };
    void check();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, []);

  useEffect(() => {
    if (!actuatorOnline) return;
    const controller = new AbortController();
    const refresh = () => void refreshNodeCatalog(controller.signal).catch(() => {});
    refresh();
    const timer = window.setInterval(refresh, 12000);
    return () => {
      controller.abort();
      window.clearInterval(timer);
    };
  }, [actuatorOnline]);

  const openRuleInEditor = (rule: DesktopRuleRecord) => {
    const state = useWorkflowStore.getState();
    const fromTaskView = navTab === "studio-readonly" || state.sessionId.startsWith("task_");
    if (typeof rule.version === "number") {
      ruleVersionsRef.current.set(rule.id, rule.version);
    }
    if (state.workflow.id !== rule.id || fromTaskView) {
      state.loadWorkflow(rule.workflow, false);
    }
    setNavTab("studio-edit");
  };

  const handleCreateRule = async () => {
    const wf = createWorkflow(t("新建流程"), true);
    if (!await writeRule(wf)) {
      setOperationNotice({ state: "error", title: t("流程创建失败，请检查后台服务后重试。") });
      return;
    }
    const state = useWorkflowStore.getState();
    state.loadWorkflow(wf, false);
    state.setCenterView("flow");
    setNavTab("studio-edit");
    setOperationNotice({ state: "success", title: t("已创建「{name}」。", { name: wf.name }) });
  };

  const writeRule = useCallback((workflow: GFlowWorkflow) => {
    const pending = ruleWrites.current.then(async () => {
      try {
        const expectedVersion = ruleVersionsRef.current.get(workflow.id);
        const payload: { workflow: GFlowWorkflow; expectedVersion?: number } = expectedVersion !== undefined
          ? { workflow, expectedVersion }
          : { workflow };
        const response = await fetch(`/api/actuator/desktop/rules/${encodeURIComponent(workflow.id)}`, {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        if (response.status === 409) {
          let detail = t("该流程已在其他位置更新，请重新打开最新版本后再保存。");
          try {
            const conflict = await response.json();
            if (typeof conflict?.detail === "string" && conflict.detail.trim()) {
              detail = conflict.detail;
            }
            if (typeof conflict?.currentVersion === "number") {
              ruleVersionsRef.current.set(workflow.id, conflict.currentVersion);
            }
          } catch {
            // keep default message
          }
          setOperationNotice({ state: "error", title: t("流程版本冲突"), detail });
          void fetchBootstrap();
          return false;
        }
        if (!response.ok) return false;
        const saved: DesktopRuleRecord = await response.json();
        if (typeof saved.version === "number") {
          ruleVersionsRef.current.set(saved.id, saved.version);
        }
        ruleWriteEpoch.current += 1;
        setRules((current) => [saved, ...current.filter(({ id }) => id !== saved.id)]);
        return true;
      } catch {
        return false;
      }
    });
    ruleWrites.current = pending;
    return pending;
  }, [fetchBootstrap, t]);

  useEffect(() => {
    const pendingMap = new Map<string, { wf: GFlowWorkflow; timer: number }>();
    const flushOne = (workflowId: string) => {
      const entry = pendingMap.get(workflowId);
      if (!entry) return;
      window.clearTimeout(entry.timer);
      pendingMap.delete(workflowId);
      void writeRule(entry.wf);
    };
    const onAgentWorkflowUpdated = (event: Event) => {
      const detail = (event as CustomEvent<{ workflow?: GFlowWorkflow; immediate?: boolean }>).detail;
      const wf = detail?.workflow;
      if (!wf?.id) return;
      ruleWriteEpoch.current += 1;
      setRules((current) => {
        if (!current.some((r) => r.id === wf.id)) return current;
        return current.map((r) =>
          r.id === wf.id
            ? { ...r, name: wf.name, description: wf.description ?? r.description, nodeCount: wf.nodes.length, workflow: wf }
            : r,
        );
      });
      const prev = pendingMap.get(wf.id);
      if (prev) window.clearTimeout(prev.timer);
      if (detail?.immediate) {
        pendingMap.delete(wf.id);
        void writeRule(wf);
        return;
      }
      const timer = window.setTimeout(() => flushOne(wf.id), 350);
      pendingMap.set(wf.id, { wf, timer });
    };
    window.addEventListener("geefox:agent-workflow-updated", onAgentWorkflowUpdated);
    return () => {
      window.removeEventListener("geefox:agent-workflow-updated", onAgentWorkflowUpdated);
      for (const workflowId of Array.from(pendingMap.keys())) {
        flushOne(workflowId);
      }
    };
  }, [writeRule]);

  const handleImportRule = async (file: File) => {
    try {
      const imported = parseWorkflow(JSON.parse(await file.text()));
      const wf = rules.some((r) => r.id === imported.id) ? copyWorkflow(imported) : imported;
      const response = await fetch("/api/actuator/desktop/rules", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ workflow: wf }),
      });
      await requireSuccess(response, t("导入流程失败"));
      const saved: DesktopRuleRecord = await response.json();
      if (typeof saved.version === "number") {
        ruleVersionsRef.current.set(saved.id, saved.version);
      }
      ruleWriteEpoch.current += 1;
      setRules((current) => [saved, ...current.filter(({ id }) => id !== saved.id)]);
      setOperationNotice({ state: "success", title: t("已导入「{name}」。", { name: wf.name }) });
    } catch (error) {
      setOperationNotice({
        state: "error",
        title: error instanceof SyntaxError
          ? t("文件不是有效的 JSON。")
          : error instanceof Error
            ? translateRuntimeMessage(error.message)
            : t("导入流程失败。"),
      });
    }
  };

  const handleDuplicateRule = async (rule: DesktopRuleRecord) => {
    const copy = copyWorkflow(rule.workflow);
    copy.name = t("{name} (副本)", { name: rule.name });
    const saved = await writeRule(copy);
    setOperationNotice(saved ? { state: "success", title: t("已复制「{name}」。", { name: rule.name }) }
      : { state: "error", title: t("流程复制失败，请重试。") });
  };

  const fetchSchedules = useCallback(async () => {
    setScheduleLoading(true);
    try {
      const resp = await fetch("/api/actuator/desktop/schedules", {
        cache: "no-store",
        signal: AbortSignal.timeout(4500),
      });
      if (!resp.ok) return;
      const data = await resp.json();
      if (Array.isArray(data.schedules)) setSchedules(data.schedules);
      if (data.stats) setScheduleStats(data.stats);
      if (Array.isArray(data.missedSchedules)) setMissedSchedules(data.missedSchedules);
    } catch {
      // Keep existing schedules on transient failure.
    } finally {
      setScheduleLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!bootstrapLive) return;
    if (navTab !== "schedules" && scheduleStats.active === 0) return;
    if (navTab === "schedules") void fetchSchedules();
    const timer = window.setInterval(() => {
      void fetchSchedules();
      if (navTab === "rules") void fetchBootstrap();
    }, 15000);
    return () => window.clearInterval(timer);
  }, [bootstrapLive, navTab, scheduleStats.active, fetchSchedules, fetchBootstrap]);

  // Subscribe to backend SSE change notifications so external MCP/API mutations sync live
  useEffect(() => {
    if (!actuatorOnline || typeof EventSource === "undefined") return;
    let disposed = false;
    let debounceTimer: number | null = null;
    const pendingTopics = new Set<string>();
    const source = new EventSource("/api/actuator/desktop/events");

    const flush = () => {
      debounceTimer = null;
      if (disposed) return;
      const topics = new Set(pendingTopics);
      pendingTopics.clear();
      void fetchBootstrap();
      if (topics.has("tasks")) {
        reloadTasks((rev) => rev + 1);
      }
      if (topics.has("schedules")) {
        void fetchSchedules();
      }
      if (topics.has("data")) {
        window.dispatchEvent(new CustomEvent("product-hub:data-changed"));
      }
      if (topics.has("product_intel")) {
        window.dispatchEvent(new CustomEvent("product-hub:product-intel-changed"));
      }
    };

    const onChange = (event: MessageEvent) => {
      try {
        const parsed = JSON.parse(String(event.data || "{}")) as { topic?: string };
        pendingTopics.add(parsed.topic || "all");
      } catch {
        pendingTopics.add("all");
      }
      if (debounceTimer !== null) window.clearTimeout(debounceTimer);
      debounceTimer = window.setTimeout(flush, 250);
    };

    source.addEventListener("change", onChange as EventListener);
    return () => {
      disposed = true;
      if (debounceTimer !== null) window.clearTimeout(debounceTimer);
      source.removeEventListener("change", onChange as EventListener);
      source.close();
    };
  }, [actuatorOnline, fetchBootstrap, fetchSchedules]);

  useEffect(() => {
    const onSchedulesChanged = () => {
      void fetchSchedules();
      void fetchBootstrap();
    };
    const onNavigate = (event: Event) => {
      const detail = (event as CustomEvent<{ page?: DesktopPage }>).detail;
      if (detail?.page) setNavTab(detail.page);
    };
    const onOpenScheduleModal = (event: Event) => {
      const detail = (event as CustomEvent<{
        scheduleId?: string;
        ruleId?: string;
        initialDraft?: ScheduleDraftInput;
      }>).detail ?? {};
      void (async () => {
        const wfState = useWorkflowStore.getState();
        if (detail.ruleId && wfState.workflow.id === detail.ruleId) {
          await writeRule(wfState.workflow);
        }
        if (detail.scheduleId) {
          let target = schedules.find((s) => s.id === detail.scheduleId) ?? null;
          if (!target) {
            try {
              const resp = await fetch(`/api/actuator/desktop/schedules/${encodeURIComponent(detail.scheduleId)}`, {
                cache: "no-store",
              });
              if (resp.ok) target = await resp.json();
            } catch {
              // ignore
            }
          }
          if (target) {
            setScheduleModal({ editing: target, ruleId: target.ruleId });
            return;
          }
        }
        setScheduleModal({
          editing: null,
          ruleId: detail.ruleId ?? wfState.workflow.id ?? null,
          initialDraft: detail.initialDraft ?? null,
        });
      })();
    };
    window.addEventListener("geefox:schedules-changed", onSchedulesChanged);
    window.addEventListener("geefox:navigate", onNavigate);
    window.addEventListener("geefox:open-schedule-modal", onOpenScheduleModal);
    return () => {
      window.removeEventListener("geefox:schedules-changed", onSchedulesChanged);
      window.removeEventListener("geefox:navigate", onNavigate);
      window.removeEventListener("geefox:open-schedule-modal", onOpenScheduleModal);
    };
  }, [fetchSchedules, fetchBootstrap, schedules, writeRule]);

  const handleDeleteRule = useCallback((rule: DesktopRuleRecord) => {
    const pending = ruleWrites.current.then(async () => {
      try {
        const response = await fetch(`/api/actuator/desktop/rules/${encodeURIComponent(rule.id)}`, { method: "DELETE" });
        await requireSuccess(response, t("流程删除失败"));
        ruleWriteEpoch.current += 1;
        useWorkflowStore.getState().clearWorkflowRunState(rule.id);
        setRules((current) => current.filter(({ id }) => id !== rule.id));
        void fetchSchedules();
        setOperationNotice({ state: "success", title: t("已删除「{name}」。", { name: rule.name }) });
        return true;
      } catch (error) {
        setOperationNotice({
          state: "error",
          title: error instanceof Error ? translateRuntimeMessage(error.message) : t("流程删除失败，请重试。"),
        });
        return false;
      }
    });
    ruleWrites.current = pending;
    return pending;
  }, [fetchSchedules, t, translateRuntimeMessage]);

  const handleOpenScheduleForRule = useCallback((rule: DesktopRuleRecord) => {
    const linked = schedules.filter((s) => s.ruleId === rule.id);
    if (linked.length === 1) {
      setScheduleModal({ editing: linked[0], ruleId: rule.id });
    } else if (linked.length > 1) {
      setNavTab("schedules");
    } else {
      setScheduleModal({ editing: null, ruleId: rule.id });
    }
  }, [schedules]);

  const handleOpenScheduleForStudioWorkflow = useCallback((workflow: GFlowWorkflow) => {
    void (async () => {
      const ok = await writeRule(workflow);
      if (!ok) {
        setOperationNotice({ state: "error", title: t("保存当前流程失败，无法打开计划任务配置。") });
        return;
      }
      const linked = schedules.filter((s) => s.ruleId === workflow.id);
      if (linked.length === 1) {
        setScheduleModal({ editing: linked[0], ruleId: workflow.id });
      } else {
        setScheduleModal({ editing: null, ruleId: workflow.id });
      }
    })();
  }, [schedules, writeRule, t]);

  const handleToggleSchedule = async (schedule: DesktopScheduleRecord, enabled: boolean) => {
    if (pendingScheduleActionId) return;
    setPendingScheduleActionId(schedule.id);
    try {
      const resp = await fetch(`/api/actuator/desktop/schedules/${encodeURIComponent(schedule.id)}/enabled`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled }),
      });
      await requireSuccess(resp, enabled ? t("启用计划任务失败") : t("暂停计划任务失败"));
      await Promise.all([fetchSchedules(), fetchBootstrap()]);
      setOperationNotice({
        state: "success",
        title: enabled ? t("已启用「{name}」。", { name: schedule.name }) : t("已暂停「{name}」。", { name: schedule.name }),
      });
    } catch (error) {
      setOperationNotice({
        state: "error",
        title: error instanceof Error ? translateRuntimeMessage(error.message) : t("更新计划状态失败"),
      });
    } finally {
      setPendingScheduleActionId(null);
    }
  };

  const handleRunScheduleNow = async (schedule: DesktopScheduleRecord) => {
    if (pendingScheduleActionId) return;
    setPendingScheduleActionId(schedule.id);
    try {
      const resp = await fetch(`/api/actuator/desktop/schedules/${encodeURIComponent(schedule.id)}/run-now`, {
        method: "POST",
      });
      await requireSuccess(resp, t("立即触发失败"));
      reloadTasks((revision) => revision + 1);
      await Promise.all([fetchSchedules(), fetchBootstrap()]);
      setOperationNotice({
        state: "success",
        title: t("已立即下发「{name}」，可在任务中心查看进度。", { name: schedule.name }),
      });
    } catch (error) {
      setOperationNotice({
        state: "error",
        title: error instanceof Error ? translateRuntimeMessage(error.message) : t("立即触发失败"),
      });
    } finally {
      setPendingScheduleActionId(null);
    }
  };

  const handleDeleteSchedule = async (schedule: DesktopScheduleRecord) => {
    if (deletingSchedule) return;
    setDeletingSchedule(true);
    try {
      const resp = await fetch(`/api/actuator/desktop/schedules/${encodeURIComponent(schedule.id)}`, {
        method: "DELETE",
      });
      await requireSuccess(resp, t("删除计划任务失败"));
      setPendingScheduleDelete(null);
      setSchedules((current) => current.filter((item) => item.id !== schedule.id));
      setMissedSchedules((current) => current.filter((item) => item.scheduleId !== schedule.id));
      await Promise.all([fetchSchedules(), fetchBootstrap()]);
      setOperationNotice({ state: "success", title: t("已删除计划「{name}」。", { name: schedule.name }) });
    } catch (error) {
      setOperationNotice({
        state: "error",
        title: error instanceof Error ? translateRuntimeMessage(error.message) : t("删除计划任务失败"),
      });
    } finally {
      setDeletingSchedule(false);
    }
  };

  const handleRunMissedSchedules = async (scheduleIds?: string[]) => {
    if (missedActionBusy) return;
    setMissedActionBusy(true);
    try {
      const resp = await fetch("/api/actuator/desktop/schedules/missed/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(scheduleIds ? { scheduleIds } : {}),
      });
      await requireSuccess(resp, t("补跑计划任务失败"));
      const data = await resp.json();
      if (Array.isArray(data.missedSchedules)) setMissedSchedules(data.missedSchedules);
      reloadTasks((revision) => revision + 1);
      await Promise.all([fetchSchedules(), fetchBootstrap()]);
      const count = Array.isArray(data.dispatched) ? data.dispatched.length : 0;
      const errCount = Array.isArray(data.errors) ? data.errors.length : 0;
      if (errCount > 0 && count === 0) {
        setOperationNotice({
          state: "error",
          title: t("补跑计划任务失败"),
          detail: data.errors[0]?.error ? translateRuntimeMessage(String(data.errors[0].error)) : undefined,
        });
      } else {
        setOperationNotice({
          state: "success",
          title: errCount > 0
            ? t("已补跑 {count} 个计划（{errCount} 个失败）", { count, errCount })
            : count === 1
              ? t("已入队补跑 1 个错过计划")
              : t("已入队补跑 {count} 个错过计划", { count }),
        });
      }
    } catch (error) {
      setOperationNotice({
        state: "error",
        title: error instanceof Error ? translateRuntimeMessage(error.message) : t("补跑计划任务失败"),
      });
    } finally {
      setMissedActionBusy(false);
    }
  };

  const handleDismissMissedSchedules = async (scheduleIds?: string[]) => {
    if (missedActionBusy) return;
    setMissedActionBusy(true);
    try {
      const resp = await fetch("/api/actuator/desktop/schedules/missed/dismiss", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(scheduleIds ? { scheduleIds } : {}),
      });
      await requireSuccess(resp, t("忽略错过提醒失败"));
      const data = await resp.json();
      if (Array.isArray(data.missedSchedules)) setMissedSchedules(data.missedSchedules);
    } catch (error) {
      setOperationNotice({
        state: "error",
        title: error instanceof Error ? translateRuntimeMessage(error.message) : t("忽略错过提醒失败"),
      });
    } finally {
      setMissedActionBusy(false);
    }
  };

  const runDesktopWorkflowOperation = useCallback(
    async (operation: WorkflowOperation, originWorkflowId: string): Promise<WorkflowOperationResult> => {
      const state = useWorkflowStore.getState();
      if (state.manualRunWorkflowId === originWorkflowId || (state.isRunning && state.workflow.id === originWorkflowId)) {
        return { ok: false, error: t("请等待当前流程运行结束。") };
      }
      const resolveLatest = (rule: DesktopRuleRecord): GFlowWorkflow => {
        if (state.workflow.id === rule.id) return state.workflow;
        return rule.workflow;
      };
      const summaryOf = (wf: GFlowWorkflow) => ({ id: wf.id, name: wf.name, nodeCount: wf.nodes.length });
      const currentActive = state.workflow;
      const currentRules = rulesRef.current;

      if (operation.action === "list") {
        return {
          ok: true,
          activeWorkflowId: originWorkflowId,
          workflows: currentRules.map((rule) => summaryOf(resolveLatest(rule))),
        };
      }
      if (operation.action === "create") {
        const workflow = createWorkflow(operation.name?.trim() || undefined, true);
        if (!await writeRule(workflow)) {
          return { ok: false, error: t("新流程保存失败，请重试。") };
        }
        const latestState = useWorkflowStore.getState();
        if (navTabRef.current === "studio-edit" && latestState.workflow.id === originWorkflowId) {
          latestState.loadWorkflow(workflow, false);
          latestState.setCenterView("flow");
        }
        return { ok: true, activeWorkflowId: workflow.id, target: summaryOf(workflow), workflow };
      }

      const rule = currentRules.find(({ id }) => id === operation.workflowId);
      if (!rule) return { ok: false, error: t("没有找到指定流程，请重新查看流程列表。") };
      const target = resolveLatest(rule);

      if (operation.action === "open") {
        if ((state.activeAgentWorkflowIds[target.id] && target.id !== originWorkflowId) || target.id === state.manualRunWorkflowId) {
          return { ok: false, error: t("目标流程当前正在编排或运行中，请稍后再试。") };
        }
        const latestState = useWorkflowStore.getState();
        if (navTabRef.current === "studio-edit" && latestState.workflow.id === originWorkflowId) {
          if (latestState.workflow.id !== target.id) {
            latestState.loadWorkflow(target, false);
          }
          latestState.setCenterView("flow");
        }
        return { ok: true, activeWorkflowId: target.id, target: summaryOf(target), workflow: target };
      }

      if (operation.action === "rename") {
        const name = operation.name.trim();
        if (!name) return { ok: false, error: t("请填写新的流程名称。") };
        const renamed = { ...target, name };
        if (!await writeRule(renamed)) return { ok: false, error: t("流程重命名失败，请重试。") };
        const latestState = useWorkflowStore.getState();
        if (renamed.id === latestState.workflow.id) {
          latestState.updateWorkflowMeta({ name });
        }
        return { ok: true, activeWorkflowId: currentActive.id, target: summaryOf(renamed) };
      }

      if (rule.id === state.manualRunWorkflowId || (state.activeAgentWorkflowIds[rule.id] && rule.id !== originWorkflowId)) {
        return { ok: false, error: t("请等待目标流程编排或运行结束。") };
      }
      const deletingActive = rule.id === useWorkflowStore.getState().workflow.id && navTabRef.current === "studio-edit";
      if (!await handleDeleteRule(rule)) {
        return { ok: false, error: t("流程删除失败，请重试。") };
      }
      if (deletingActive) {
        const latestState = useWorkflowStore.getState();
        const nextRule = rulesRef.current.find((entry) => entry.id !== rule.id);
        if (nextRule) {
          latestState.loadWorkflow(nextRule.workflow, false);
          latestState.setCenterView("flow");
        } else {
          latestState.clearCanvas();
          latestState.setCenterView("flow");
        }
      }
      const replacement = useWorkflowStore.getState().workflow;
      return { ok: true, activeWorkflowId: replacement.id, target: summaryOf(target), workflow: replacement };
    },
    [writeRule, handleDeleteRule, t],
  );

  const chooseTaskRuntime = (rule: DesktopRuleRecord) => {
    setTaskPickerOpen(false);
    setTaskRuntimeId("");
    setTaskProxyMode("inherit");
    setTaskProxyId("");
    setTaskInputs(Object.fromEntries((rule.workflow.inputs ?? []).map((field) => [field.name,
      field.default == null ? "" : ["object", "array", "any"].includes(field.type)
        ? JSON.stringify(field.default) : String(field.default),
    ])));
    setTaskRule(rule);
  };

  const submitTask = async () => {
    if (!taskRule || taskSubmission.current) return;
    taskSubmission.current = true;
    setSubmittingTask(true);
    try {
      const inputs = parseTaskInputs(taskRule.workflow.inputs ?? [], taskInputs);
      if (taskProxyMode === "profile" && !taskProxyId) {
        throw new Error(t("请选择要使用的代理网络配置。"));
      }
      const response = await fetch("/api/actuator/desktop/tasks/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          ruleId: taskRule.id,
          runtimeId: taskRuntimeId || undefined,
          inputs,
          proxyMode: taskProxyMode,
          proxyId: taskProxyMode === "profile" ? taskProxyId : undefined,
        }),
      });
      await requireSuccess(response, t("任务发起失败"));
      setTaskRule(null);
      setOperationNotice({ state: "success", title: t("任务已提交。") });
      setTaskQuery("");
      setTaskStatus("all");
      setTaskPage(1);
      reloadTasks((revision) => revision + 1);
      setNavTab("tasks");
    } catch (error) {
      setOperationNotice({
        state: "error",
        title: error instanceof Error ? translateRuntimeMessage(error.message) : t("任务发起失败，请重试。"),
      });
    } finally {
      taskSubmission.current = false;
      setSubmittingTask(false);
    }
  };

  const openTaskReplayDetail = async (runId: string, options?: { focusCheckpoint?: boolean }) => {
    const request = ++replayRequest.current;
    setTaskDetailUnavailable(false);
    try {
      const resp = await fetch(`/api/actuator/desktop/tasks/${encodeURIComponent(runId)}`, {
        signal: AbortSignal.timeout(4500), cache: "no-store",
      });
      await requireSuccess(resp, t("任务详情读取失败"));
      const detail: DesktopTaskDetail = await resp.json();
      if (request !== replayRequest.current) return;
      setActiveTaskDetail(detail);

      const live = isActiveTaskStatus(detail.status);
      const state = useWorkflowStore.getState();
      state.loadWorkflow(detail.workflowSnapshot, false, {
        sessionId: live ? (detail.sessionId || `task_${detail.runId}`) : undefined,
      });
      showTaskResult(detail, { initial: true });
      const traces = detail.traces ?? [];
      const firstErr = traces.findIndex((t) => t.status === "error");
      const openBrowser = Boolean(
        live && detail.activeCheckpoint && (options?.focusCheckpoint || detail.activeCheckpoint.openBrowserView),
      );
      useWorkflowStore.setState({
        centerView: openBrowser ? "browser" : "flow",
        bottomDockOpen: !openBrowser,
        bottomDockTab: "traces",
        traceAutoFollow: live,
        selectedTrace: live
          ? (traces.length ? traces.length - 1 : null)
          : (firstErr >= 0 ? firstErr : traces.length ? traces.length - 1 : null),
      });
      setNavTab("studio-readonly");
    } catch (error) {
      if (request === replayRequest.current) {
        setOperationNotice({
          state: "error",
          title: error instanceof Error ? translateRuntimeMessage(error.message) : t("任务详情读取失败。"),
        });
      }
    }
  };

  useEffect(() => {
    if (navTab === "studio-readonly") return;
    const state = useWorkflowStore.getState();
    if (state.sessionId.startsWith("task_")) {
      state.restoreWorkflowSession();
    }
  }, [navTab]);

  const pendingReplay = navTab === "studio-readonly" && activeTaskDetail
    && isActiveTaskStatus(activeTaskDetail.status) ? activeTaskDetail.runId : null;
  useEffect(() => {
    if (!pendingReplay) return;
    const controller = new AbortController();
    let timer: number;
    const poll = async () => {
      try {
        const response = await fetch(`/api/actuator/desktop/tasks/${encodeURIComponent(pendingReplay)}`, {
          signal: AbortSignal.any([controller.signal, AbortSignal.timeout(4500)]), cache: "no-store",
        });
        await requireSuccess(response, t("任务详情刷新失败"));
        const detail: DesktopTaskDetail = await response.json();
        if (controller.signal.aborted) return;
        setActiveTaskDetail(detail);
        setTaskDetailUnavailable(false);
        showTaskResult(detail);
        if (!isActiveTaskStatus(detail.status)) {
          reloadTasks((revision) => revision + 1);
          void fetchBootstrap();
          return;
        }
      } catch {
        if (!controller.signal.aborted) setTaskDetailUnavailable(true);
      }
      if (!controller.signal.aborted) timer = window.setTimeout(poll, 1000);
    };
    const onResolved = () => {
      window.clearTimeout(timer);
      void poll();
    };
    window.addEventListener("geefox:human-checkpoint-resolved", onResolved);
    timer = window.setTimeout(poll, 800);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
      window.removeEventListener("geefox:human-checkpoint-resolved", onResolved);
    };
  }, [pendingReplay, fetchBootstrap]);

  const handleTaskAction = async (task: DesktopTaskSummary, action: DesktopTaskAction) => {
    if (pendingTaskAction !== null) return;
    setPendingTaskAction({ runId: task.runId, action });
    const failure = {
      stop: t("任务中断失败"),
      pause: t("任务暂停失败"),
      resume: t("任务恢复失败"),
      delete: t("任务删除失败"),
    }[action];
    try {
      const url = `/api/actuator/desktop/tasks/${encodeURIComponent(task.runId)}`;
      const response = await fetch(action === "delete" ? url : `${url}/${action}`, {
        method: action === "delete" ? "DELETE" : "POST", signal: AbortSignal.timeout(8000),
      });
      await requireSuccess(response, failure);
      if (action === "stop") {
        const { stopping } = await response.json();
        setOperationNotice({ state: "stopped", title: stopping
          ? task.status === "queued" ? t("已取消排队") : t("已请求中断运行")
          : t("任务已结束或当前无法中断。") });
      } else if (action === "delete") {
        setPendingTaskDelete(null);
        if (taskResult.tasks.length === 1 && taskResult.page > 1) setTaskPage(taskResult.page - 1);
        void fetchBootstrap();
        setOperationNotice({ state: "success", title: t("已删除任务记录") });
      } else {
        setOperationNotice({ state: "success", title: action === "pause" ? t("当前节点结束后暂停") : t("任务已继续运行") });
      }
    } catch (error) {
      setOperationNotice({ state: "error", title: error instanceof Error ? translateRuntimeMessage(error.message) : failure });
    } finally {
      setPendingTaskAction(null);
      reloadTasks((revision) => revision + 1);
    }
  };

  const handleSaveTaskSettings = async (settings: {
    maxParallel?: number;
    captureStepScreenshots?: boolean;
    schedulerSettings?: Partial<DesktopSchedulerSettings>;
  }) => {
    const response = await fetch("/api/actuator/desktop/tasks/settings", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(settings),
    });
    await requireSuccess(response, t("保存任务设置失败"));
    const saved = await response.json();
    taskLimitEpoch.current += 1;
    setTaskResult((current) => ({
      ...current,
      maxParallel: typeof saved.maxParallel === "number" ? saved.maxParallel : current.maxParallel,
      captureStepScreenshots: typeof saved.captureStepScreenshots === "boolean"
        ? saved.captureStepScreenshots
        : current.captureStepScreenshots,
    }));
    if (saved.schedulerSettings) {
      setSchedulerSettings(saved.schedulerSettings);
    }
    reloadTasks((revision) => revision + 1);
  };

  const openSettingsPage = (tab: WebSettingsTab = "general") => {
    setSettingsTabRequest((prev) => ({ tab, seq: (prev?.seq ?? 0) + 1 }));
    setNavTab("settings");
  };

  const handleSetDefaultRuntime = async (runtimeId: string) => {
    const resp = await fetch(`/api/actuator/desktop/runtimes/${encodeURIComponent(runtimeId)}/default`, {
      method: "POST",
    });
    await requireSuccess(resp, t("设置默认环境失败"));
    const data = await resp.json();
    setRuntimes(data.runtimes ?? []);
    setActiveRuntime(data.activeRuntime ?? null);
    await fetchBootstrap();
  };

  const handleUpdateRuntime = async (runtimeId: string, patch: Partial<DesktopRuntimeProfile>) => {
    const resp = await fetch(`/api/actuator/desktop/runtimes/${encodeURIComponent(runtimeId)}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    });
    await requireSuccess(resp, t("保存浏览器配置失败"));
    const updated: DesktopRuntimeProfile = await resp.json();
    setRuntimes((current) => current.map((runtime) => runtime.id === updated.id ? updated : runtime));
    setActiveRuntime((current) => current?.id === updated.id ? updated : current);
  };

  const handleProbeRuntime = async (runtimeId: string): Promise<DesktopRuntimeProfile> => {
    const resp = await fetch(`/api/actuator/desktop/runtimes/${encodeURIComponent(runtimeId)}/probe`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ liveLaunch: true }),
    });
    await requireSuccess(resp, t("检测浏览器失败"));
    const updated: DesktopRuntimeProfile = await resp.json();
    setRuntimes((current) => current.map((runtime) => runtime.id === updated.id ? updated : runtime));
    setActiveRuntime((current) => current?.id === updated.id ? updated : current);
    setOperationNotice(updated.probe.status === "error"
      ? {
          state: "error",
          title: t("{name}检测失败", { name: translateRuntimeMessage(updated.name) }),
          detail: updated.probe.error ? translateRuntimeMessage(updated.probe.error) : undefined,
        }
      : { state: "success", title: t("{name}检测完成。", { name: translateRuntimeMessage(updated.name) }) });
    return updated;
  };

  const inStudio = navTab === "studio-edit" || navTab === "studio-readonly";
  const runFeedback = navTab === "studio-edit" && lastRunFeedback?.workflowId === activeWorkflowId ? lastRunFeedback : null;
  const retryMessage = navTab === "tasks" && taskListUnavailable ? t("任务列表读取失败，正在重试。")
    : navTab === "studio-readonly" && taskDetailUnavailable ? t("任务详情暂时无法刷新，正在重试。") : "";
  const waitingHumanCount = Math.max(taskResult.stats.waitingHuman ?? 0, taskResult.pendingCheckpoints?.length ?? 0);
  const activeTaskCount = taskResult.stats.running + (taskResult.stats.queued ?? 0) + (taskResult.stats.paused ?? 0);
  const queuedCount = taskResult.stats.queued ?? 0;
  const pausedCount = taskResult.stats.paused ?? 0;
  const taskCountHint = waitingHumanCount > 0
    ? t("{running} 个运行中（{waiting} 待人工介入），{queued} 个排队，{paused} 个已暂停", {
        running: taskResult.stats.running,
        waiting: waitingHumanCount,
        queued: queuedCount,
        paused: pausedCount,
      })
    : t("{running} 个运行中，{queued} 个排队，{paused} 个已暂停", {
        running: taskResult.stats.running,
        queued: queuedCount,
        paused: pausedCount,
      });
  const visibleHumanAlerts = (taskResult.pendingCheckpoints ?? []).filter((item: PendingTaskCheckpoint) => {
    if (navTab === "tasks") return false;
    if (navTab === "studio-readonly" && activeTaskDetail?.runId === item.runId) return false;
    return true;
  });
  const menuToggleLabel = menuExpanded ? t("收起菜单") : t("展开菜单");
  const runtimeStatus = !actuatorOnline || !bootstrapLive || !activeRuntime ? "pending"
    : activeRuntime.probe?.status === "error" && activeRuntime.probe.mode === activeRuntime.connectionMode ? "probe_error"
    : activeRuntime.connectionMode === "connect" ? (activeRuntime.probe?.status === "online" ? "connected" : "connecting")
    : activeRuntime.installation?.configuredPathMissing ? "path_missing"
    : activeRuntime.installation?.installed ? "installed" : "not_installed";
  const runtimeReady = runtimeStatus === "connected" || runtimeStatus === "installed";
  const runtimeAvailability = {
    pending: t("等待检测"),
    probe_error: t("环境检测未通过"),
    connected: t("已连接"),
    connecting: t("等待连接"),
    path_missing: t("浏览器路径失效"),
    installed: t("浏览器已安装"),
    not_installed: t("未检测到浏览器"),
  }[runtimeStatus];

  const displayRules = rules;

  const pageSubtitle = {
    rules: t("流程管理"),
    tasks: t("任务中心"),
    schedules: t("计划任务"),
    data: t("数据中心"),
    attributes: t("属性中心"),
    runtime: t("运行环境"),
    proxies: t("代理网络"),
    settings: t("设置"),
    "studio-edit": t("流程编排"),
    "studio-readonly": t("任务执行详情"),
  }[navTab];

  return (
    <>
      {inStudio ? (
        <Suspense
          fallback={
            <div className="workbench desktop-studio-loading">
              <header className="workbench-header">
                <div className="workbench-identity">
                  <div className="workbench-brand cursor-pointer" onClick={() => setNavTab(navTab === "studio-readonly" ? "tasks" : "rules")}>
                    <span className="brand-mark">
                      <img src={`${import.meta.env.BASE_URL}logo.svg`} alt="" />
                    </span>
                    <h1>Product Hub <span className="desktop-brand-edition">Web</span></h1>
                  </div>
                  <span className="h-4 w-px bg-[var(--line)] mx-1" aria-hidden="true" />
                  <span className="text-xs font-semibold text-[var(--muted)]">{pageSubtitle}</span>
                </div>
                <div />
                <div className="header-actions">
                  <StudioButton
                    className="studio-button"
                    onClick={() => setNavTab(navTab === "studio-readonly" ? "tasks" : "rules")}
                    title={navTab === "studio-readonly" ? t("返回任务中心") : t("返回流程管理")}
                  >
                    <ArrowLeft size={14} />
                    <span>{navTab === "studio-readonly" ? t("返回任务中心") : t("返回流程管理")}</span>
                  </StudioButton>
                  <StudioButton
                    className="studio-icon-button theme-switch"
                    aria-label={theme === "dark" ? t("切换到亮色模式") : t("切换到深色模式")}
                    title={theme === "dark" ? t("切换到亮色模式") : t("切换到深色模式")}
                    onClick={toggleTheme}
                  >
                    {theme === "dark" ? <Sun size={17} /> : <Moon size={17} />}
                  </StudioButton>
                </div>
              </header>
              <main className="studio-workspace desktop-studio-loading-stage" role="status" aria-live="polite" aria-busy="true">
                <div className="desktop-studio-loading-card">
                  <div className="desktop-studio-loading-spinner" aria-hidden="true">
                    <LoaderCircle size={24} className="desktop-studio-spin" />
                  </div>
                  <strong className="desktop-studio-loading-title">
                    {navTab === "studio-readonly" ? t("正在加载任务执行详情") : t("正在加载流程编排画布")}
                  </strong>
                  <p className="desktop-studio-loading-desc">{t("正在初始化画布引擎与节点组件…")}</p>
                  <div className="desktop-studio-loading-track" aria-hidden="true">
                    <div className="desktop-studio-loading-bar" />
                  </div>
                </div>
              </main>
            </div>
          }
        >
          <CoreStudioHost
            mode={navTab === "studio-readonly" ? "readonly" : "edit"}
            theme={theme}
            onToggleTheme={toggleTheme}
            onBack={() => {
              setNavTab(navTab === "studio-readonly" ? "tasks" : "rules");
            }}
            rules={displayRules}
            onSaveRule={writeRule}
            onDeleteRule={handleDeleteRule}
            onWorkflowOperation={runDesktopWorkflowOperation}
            onNotice={setOperationNotice}
            onRunFeedback={setRunFeedback}
            onTaskAction={navTab === "studio-readonly" ? (task, action) => void handleTaskAction(task, action) : undefined}
            pendingTaskAction={pendingTaskAction}
            taskMeta={navTab === "studio-readonly" ? activeTaskDetail : null}
            stepScreenshotsEnabled={taskResult.captureStepScreenshots ?? true}
            autoSaveWorkflow={generalSettings.autoSaveWorkflow}
            onOpenScreenshotSettings={() => openSettingsPage("task")}
            onOpenScheduleForWorkflow={navTab === "studio-edit" ? handleOpenScheduleForStudioWorkflow : undefined}
            activeRuntime={activeRuntime ? { id: activeRuntime.id, kind: activeRuntime.kind, name: translateRuntimeMessage(activeRuntime.name) } : null}
            onOpenRuntime={() => setNavTab("runtime")}
            onOpenRuleEdit={
              navTab === "studio-readonly" && activeTaskDetail
                ? () => {
                    const rule = rules.find((r) => r.id === activeTaskDetail.ruleId);
                    if (rule) openRuleInEditor(rule);
                    else {
                      const state = useWorkflowStore.getState();
                      state.loadWorkflow(activeTaskDetail.workflowSnapshot, false);
                      setNavTab("studio-edit");
                    }
                  }
                : undefined
            }
            onTriggerTaskRun={
              navTab === "studio-readonly" && activeTaskDetail && rules.some(({ id }) => id === activeTaskDetail.ruleId)
                ? async () => {
                    const rule = rules.find((r) => r.id === activeTaskDetail.ruleId);
                    if (rule) chooseTaskRuntime(rule);
                  }
                : undefined
            }
          />
        </Suspense>
      ) : (
        <div className="workbench desktop-workbench" data-menu-expanded={menuExpanded}
          data-menu-position={generalSettings.menuPosition}>
          <header className="workbench-header">
            <div className="workbench-identity">
              <div className="workbench-brand cursor-pointer" onClick={() => setNavTab("rules")}>
                <span className="brand-mark">
                  <img src={`${import.meta.env.BASE_URL}logo.svg`} alt="" />
                </span>
                <h1>Product Hub <span className="desktop-brand-edition">Web</span></h1>
              </div>
              <span className="h-4 w-px bg-[var(--line)] mx-1" aria-hidden="true" />
              <span className="text-xs font-semibold text-[var(--muted)]">{pageSubtitle}</span>
            </div>

            <div />

            <div className="header-actions">
              <DesktopSystemStatus actuatorOnline={actuatorOnline} runtimeReady={runtimeReady}
                runtimeName={activeRuntime?.name || t("未选择")} runtimeAvailability={runtimeAvailability} onSwitchRuntime={() => setNavTab("runtime")} />
              <StudioButton
                className="studio-icon-button theme-switch"
                aria-label={theme === "dark" ? t("切换到亮色模式") : t("切换到深色模式")}
                title={theme === "dark" ? t("切换到亮色模式") : t("切换到深色模式")}
                onClick={toggleTheme}
              >
                {theme === "dark" ? <Sun size={17} /> : <Moon size={17} />}
              </StudioButton>
            </div>
          </header>

          <nav className="desktop-floating-island" aria-label={t("桌面导航")} onKeyDown={(event) => {
            if (event.key !== "Escape" || !menuExpanded) return;
            event.preventDefault();
            setMenuExpanded(false);
            menuToggle.current?.focus();
          }}>
            <div id="desktop-nav-destinations" className="desktop-island-items">
              {DESKTOP_NAV_ITEMS.map(({ id, label: rawLabel, Icon }) => {
                const label = t(rawLabel);
                const hasTasks = id === "tasks" && activeTaskCount > 0;
                const hasMissedSchedules = id === "schedules" && missedSchedules.length > 0;
                const hasSchedules = id === "schedules" && (scheduleStats.active > 0 || hasMissedSchedules);
                return <StudioButton key={id}
                  className="desktop-island-btn"
                  aria-label={label}
                  aria-current={navTab === id ? "page" : undefined}
                  data-tooltip={
                    hasTasks ? `${label} · ${taskCountHint}`
                      : hasMissedSchedules ? t("{label} · {count} 个待确认补跑", { label, count: missedSchedules.length })
                        : hasSchedules ? t("{label} · {count} 个生效中", { label, count: scheduleStats.active })
                          : menuExpanded ? undefined : label
                  }
                  onClick={() => {
                    if (id === "settings") setSettingsTabRequest(null);
                    setNavTab(id);
                  }}
                >
                  <span className="desktop-island-icon" aria-hidden="true">
                    <Icon size={18} strokeWidth={1.75} />
                    {hasTasks && <span className="desktop-island-task-dot" data-attention={waitingHumanCount > 0 ? "human" : undefined} />}
                    {hasSchedules && <span className="desktop-island-task-dot" data-attention={hasMissedSchedules ? "human" : "schedule"} />}
                  </span>
                  <span className="desktop-island-label" aria-hidden="true">{label}</span>
                </StudioButton>;
              })}
            </div>
            <div className="desktop-island-divider" aria-hidden="true" />
            <StudioButton ref={menuToggle} className="desktop-island-btn desktop-island-toggle"
              aria-label={menuToggleLabel} title={menuExpanded ? undefined : menuToggleLabel}
              aria-expanded={menuExpanded} aria-controls="desktop-nav-destinations"
              onClick={() => setMenuExpanded((expanded) => !expanded)}>
              <span className="desktop-island-icon" aria-hidden="true"><ChevronsRight size={17} /></span>
              <span className="desktop-island-label" aria-hidden="true">{menuToggleLabel}</span>
            </StudioButton>
          </nav>

          <main className="studio-workspace desktop-shell">
            {navTab === "rules" && (
              <RulesManagerView
                rules={displayRules}
                activeAgentWorkflowIds={activeAgentWorkflowIds}
                onEditRule={openRuleInEditor}
                onRunRule={chooseTaskRuntime}
                onScheduleRule={handleOpenScheduleForRule}
                onCreateRule={() => void handleCreateRule()}
                onImportRule={(f) => void handleImportRule(f)}
                onOpenNodeManager={() => openNodeManager({ workflowContext: null })}
                onDuplicateRule={(r) => void handleDuplicateRule(r)}
                onDeleteRule={setPendingRuleDelete}
                onNotice={setOperationNotice}
              />
            )}

            {navTab === "schedules" && (
              <ScheduleManagerView
                schedules={schedules}
                stats={scheduleStats}
                missedSchedules={missedSchedules}
                loading={scheduleLoading}
                closeBehavior={generalSettings.closeBehavior}
                pendingActionId={pendingScheduleActionId}
                missedActionBusy={missedActionBusy}
                onCreateSchedule={() => {
                  if (!rules.length) {
                    setOperationNotice({ state: "error", title: t("请先在流程管理中创建至少一个流程，再设置计划任务。") });
                    return;
                  }
                  setScheduleModal({ editing: null, ruleId: rules[0]?.id ?? null });
                }}
                onEditSchedule={(sch) => setScheduleModal({ editing: sch, ruleId: sch.ruleId })}
                onToggleEnabled={(sch, enabled) => void handleToggleSchedule(sch, enabled)}
                onRunNow={(sch) => void handleRunScheduleNow(sch)}
                onDeleteSchedule={setPendingScheduleDelete}
                onRunMissedSchedules={(ids) => void handleRunMissedSchedules(ids)}
                onDismissMissedSchedules={(ids) => void handleDismissMissedSchedules(ids)}
                onOpenTaskDetail={(runId) => void openTaskReplayDetail(runId)}
                onOpenGeneralSettings={() => openSettingsPage("general")}
                onOpenScheduleSettings={() => openSettingsPage("task")}
              />
            )}

            {navTab === "tasks" && (
              <TaskCenterView
                result={taskResult}
                query={taskQuery}
                status={taskStatus}
                onSearch={(query) => { setTaskQuery(query); setTaskPage(1); }}
                onStatusChange={(status) => { setTaskStatus(status); setTaskPage(1); }}
                onPage={setTaskPage}
                loading={taskLoading}
                onOpenTaskDetail={(runId, options) => void openTaskReplayDetail(runId, options)}
                onTaskAction={(task, action) => void handleTaskAction(task, action)}
                onDeleteTask={setPendingTaskDelete}
                pendingAction={pendingTaskAction}
                onCreateTask={() => setTaskPickerOpen(true)}
              />
            )}

            {navTab === "data" && (
              <DataCenterView
                initialStats={dataStats}
                outputTargets={outputTargets}
                onOpenTaskDetail={(runId) => void openTaskReplayDetail(runId)}
                onOpenOutputTargets={(kind) => setOutputTargetsModal({ open: true, kind })}
                onStatsChange={setDataStats}
                onNotice={setOperationNotice}
              />
            )}

            {navTab === "attributes" && (
              <ProductIntelView
                onNotice={setOperationNotice}
                onOpenModelSettings={() => openSettingsPage("models")}
              />
            )}

            {navTab === "runtime" && (
              <RuntimeEnvView
                runtimes={runtimes}
                bootstrapLive={bootstrapLive}
                onSetDefault={handleSetDefaultRuntime}
                onUpdateRuntime={handleUpdateRuntime}
                onProbeRuntime={handleProbeRuntime}
                onRefreshBootstrap={fetchBootstrap}
                onNotice={setOperationNotice}
              />
            )}
            {navTab === "proxies" && (
              <ProxyManagerView
                proxies={proxies}
                onProxiesChange={setProxies}
                onRefreshBootstrap={fetchBootstrap}
                onNotice={setOperationNotice}
              />
            )}
            {navTab === "settings" && (
              <Suspense
                fallback={
                  <div className="desktop-view-loading" role="status" aria-live="polite">
                    <LoaderCircle size={18} className="desktop-studio-spin" aria-hidden="true" />
                    <span>{t("正在加载设置…")}</span>
                  </div>
                }
              >
                <DesktopSettingsView general={generalSettings} startupMenus={DESKTOP_NAV_ITEMS.map((item) => ({ ...item, label: t(item.label) }))} dataDir={dataDir}
                  maxParallel={taskResult.maxParallel}
                  captureStepScreenshots={taskResult.captureStepScreenshots ?? true}
                  schedulerSettings={schedulerSettings}
                  storageStatus={storageStatus}
                  outputTargets={outputTargets}
                  initialTab={settingsTabRequest}
                  onChangeLanguage={handleChangeLanguage}
                  onSaveGeneral={handleSaveGeneral} onSaveTaskSettings={handleSaveTaskSettings} onPreviewTheme={setThemePreview}
                  onStorageUpdated={(nextStatus) => {
                    setStorageStatus(nextStatus);
                    void fetchBootstrap();
                  }}
                  onOpenOutputTargets={(kind) => setOutputTargetsModal({ open: true, kind })}
                  onNotice={setOperationNotice} />
              </Suspense>
            )}
          </main>
        </div>
      )}

      {(taskPickerOpen || taskRule) && <Modal
        visible
        alignCenter
        className={`workbench-modal ${taskRule ? "desktop-task-run-modal" : "desktop-task-picker-modal"}`}
        title={taskRule ? t("运行流程") : t("创建新任务")}
        getChildrenPopupContainer={() => document.body}
        onCancel={() => { if (!submittingTask) { setTaskRule(null); setTaskPickerOpen(false); } }}
        focusLock
        autoFocus
        footer={taskRule ? <div className="workflow-delete-actions">
          <StudioButton className="studio-button" disabled={submittingTask} onClick={() => setTaskRule(null)}>{t("取消")}</StudioButton>
          <StudioButton className="studio-button primary-button" disabled={submittingTask} onClick={() => void submitTask()}>
            {submittingTask ? t("正在发起…") : t("运行")}
          </StudioButton>
        </div> : null}
      >
        {!taskRule ? <DesktopWorkflowList rules={rules} theme={theme} onSelect={chooseTaskRuntime}
          renderAction={(rule) => (
            <StudioButton className="studio-button" aria-label={t("运行 {name}", { name: rule.name })} onClick={() => chooseTaskRuntime(rule)}>
              <Play size={13} aria-hidden="true" /><span>{t("运行")}</span>
            </StudioButton>
          )} /> : <>
        <dl className="desktop-task-selected-workflow">
          <dt>{t("所选流程")}</dt><dd>{taskRule.name}</dd>
        </dl>
        <div className="space-y-1.5">
          <label className="block" htmlFor="desktop-task-runtime">{t("本次浏览器运行环境")}</label>
          <StudioSelect id="desktop-task-runtime" aria-label={t("本次浏览器运行环境")} value={taskRuntimeId} onChange={setTaskRuntimeId}
            disabled={submittingTask} style={{ width: "100%" }}>
            <StudioSelect.Option value="">{activeRuntime ? t("跟随默认 · {name}", { name: translateRuntimeMessage(activeRuntime.name) }) : t("跟随默认")}</StudioSelect.Option>
            {runtimes.map((runtime) => <StudioSelect.Option value={runtime.id} key={runtime.id}>{translateRuntimeMessage(runtime.name)}</StudioSelect.Option>)}
          </StudioSelect>
          {(() => {
            const hasCloakNodes = (taskRule.workflow.nodes ?? []).some(
              (node) => node.type.startsWith("cloak.") && !node.disabled,
            );
            const selectedRuntime = (taskRuntimeId ? runtimes.find((rt) => rt.id === taskRuntimeId) : null) ?? activeRuntime;
            if (!hasCloakNodes || !selectedRuntime || selectedRuntime.kind === "cloakbrowser") {
              return null;
            }
            const cloakReady = runtimes.some(
              (rt) => rt.kind === "cloakbrowser" && (rt.installation?.installed ?? true),
            );
            return (
              <div className="desktop-cloak-task-hint" role="alert">
                <ShieldAlert size={14} className="shrink-0 mt-0.5 text-[var(--warning)]" />
                <div className="min-w-0 flex-1 space-y-1.5">
                  <p className="m-0">
                    {cloakReady
                      ? t("此流程使用了 CloakBrowser 专属节点，当前目标运行环境为「{name}」，启动将被拦截。请在上方选择 CloakBrowser 环境。", {
                          name: translateRuntimeMessage(selectedRuntime.name),
                        })
                      : t("此流程使用了 CloakBrowser 专属节点，需使用开源版 CloakBrowser 引擎。请前往运行环境安装并启用后再运行。")}
                  </p>
                  {!cloakReady && (
                    <StudioButton
                      type="button"
                      className="studio-button"
                      onClick={() => {
                        setTaskRule(null);
                        setNavTab("runtime");
                      }}
                    >
                      {t("前往运行环境")}
                    </StudioButton>
                  )}
                </div>
              </div>
            );
          })()}
        </div>
        <div className="space-y-1.5 mt-3">
          <label className="block" htmlFor="desktop-task-proxy-mode">{t("本次代理网络策略")}</label>
          <StudioSelect
            id="desktop-task-proxy-mode"
            aria-label={t("本次代理网络策略")}
            value={taskProxyMode}
            onChange={(val: ProxyDispatchMode) => {
              setTaskProxyMode(val);
              if (val !== "profile") setTaskProxyId("");
            }}
            disabled={submittingTask}
            style={{ width: "100%" }}
          >
            {PROXY_DISPATCH_MODE_OPTIONS.map((opt) => (
              <StudioSelect.Option key={opt.value} value={opt.value}>{t(opt.label)}</StudioSelect.Option>
            ))}
          </StudioSelect>
        </div>
        {taskProxyMode === "profile" && (
          <div className="space-y-1.5 mt-2">
            <label className="block" htmlFor="desktop-task-proxy-profile">{t("选择代理配置 *")}</label>
            <StudioSelect
              id="desktop-task-proxy-profile"
              aria-label={t("选择代理配置")}
              value={taskProxyId || undefined}
              placeholder={t("请选择已启用的代理网络")}
              onChange={setTaskProxyId}
              disabled={submittingTask}
              showSearch
              style={{ width: "100%" }}
            >
              {proxies.filter((p) => p.enabled).map((p) => (
                <StudioSelect.Option key={p.id} value={p.id}>
                  {p.name} ({p.protocol.toUpperCase()} {p.host}:{p.port}){p.isDefault ? t(" · 默认") : ""}
                </StudioSelect.Option>
              ))}
            </StudioSelect>
          </div>
        )}
        {(taskRule.workflow.inputs?.length ?? 0) > 0 && <div className="desktop-task-inputs">
          <h3>{t("流程输入")}</h3>
          {taskRule.workflow.inputs.map((field, index) => {
            const id = `desktop-task-input-${index}`;
            const value = taskInputs[field.name] ?? "";
            const update = (input: string) => setTaskInputs((current) => ({ ...current, [field.name]: input }));
            return <div key={id} className="desktop-task-field">
              <label htmlFor={id}>{field.name}{field.required && <span aria-hidden="true"> *</span>}</label>
              {field.description && <p id={`${id}-description`}>{field.description}</p>}
              {field.type === "boolean" ? <StudioSelect id={id} aria-label={field.name} value={value} onChange={update}
                disabled={submittingTask} style={{ width: "100%" }}>
                <StudioSelect.Option value="">{field.required ? t("请选择") : t("使用流程默认值")}</StudioSelect.Option>
                <StudioSelect.Option value="true">{t("是")}</StudioSelect.Option>
                <StudioSelect.Option value="false">{t("否")}</StudioSelect.Option>
              </StudioSelect> : ["object", "array", "any"].includes(field.type) ? <textarea id={id} value={value} rows={2}
                aria-required={field.required} onChange={(event) => update(event.target.value)}
                aria-describedby={field.description ? `${id}-description` : undefined} disabled={submittingTask}
                className="desktop-field-input desktop-task-json" /> : <input id={id} value={value}
                aria-required={field.required} type={field.type === "number" ? "number" : "text"} step="any"
                aria-describedby={field.description ? `${id}-description` : undefined} disabled={submittingTask}
                onChange={(event) => update(event.target.value)} className="desktop-field-input" />}
            </div>;
          })}
        </div>}
        </>}
      </Modal>}
      {pendingTaskDelete && <Modal visible title={t("删除任务记录")} className="workbench-modal workflow-delete-dialog"
        onCancel={() => { if (!pendingTaskAction) setPendingTaskDelete(null); }} focusLock autoFocus
        footer={<div className="workflow-delete-actions">
          <StudioButton className="studio-button" disabled={pendingTaskAction !== null} onClick={() => setPendingTaskDelete(null)}>{t("取消")}</StudioButton>
          <StudioButton className="studio-button workflow-delete-confirm" disabled={pendingTaskAction !== null}
            onClick={() => void handleTaskAction(pendingTaskDelete, "delete")}>
            {pendingTaskAction ? t("删除中…") : t("删除")}
          </StudioButton>
        </div>}>
        <p className="break-words">{t("删除「{name}」的本次执行记录？对应的执行轨迹和采集数据集也会移除。", { name: pendingTaskDelete.ruleName })}</p>
      </Modal>}
      {pendingRuleDelete && <Modal visible title={t("删除流程")} className="workbench-modal workflow-delete-dialog"
        onCancel={() => { if (!deletingRule) setPendingRuleDelete(null); }} focusLock autoFocus
        footer={<div className="workflow-delete-actions">
          <StudioButton className="studio-button" disabled={deletingRule} onClick={() => setPendingRuleDelete(null)}>{t("取消")}</StudioButton>
          <StudioButton className="studio-button workflow-delete-confirm" disabled={deletingRule || Boolean(activeAgentWorkflowIds[pendingRuleDelete.id])} onClick={async () => {
            if (activeAgentWorkflowIds[pendingRuleDelete.id]) return;
            setDeletingRule(true);
            await handleDeleteRule(pendingRuleDelete);
            setDeletingRule(false);
            setPendingRuleDelete(null);
          }}>{deletingRule ? t("删除中…") : t("删除流程")}</StudioButton>
        </div>}>
        <p className="break-words">
          {(pendingRuleDelete.totalScheduleCount ?? 0) > 0
            ? t("确认删除「{name}」？关联的 {count} 个计划任务也将一并删除；已提交的任务和历史记录会保留。", {
                name: pendingRuleDelete.name,
                count: pendingRuleDelete.totalScheduleCount ?? 0,
              })
            : t("确认删除「{name}」？已提交的任务和历史记录会保留。", {
                name: pendingRuleDelete.name,
              })}
        </p>
      </Modal>}
      {pendingScheduleDelete && <Modal visible title={t("删除计划任务")} className="workbench-modal workflow-delete-dialog"
        onCancel={() => { if (!deletingSchedule) setPendingScheduleDelete(null); }} focusLock autoFocus
        footer={<div className="workflow-delete-actions">
          <StudioButton className="studio-button" disabled={deletingSchedule} onClick={() => setPendingScheduleDelete(null)}>{t("取消")}</StudioButton>
          <StudioButton className="studio-button workflow-delete-confirm" disabled={deletingSchedule}
            onClick={() => void handleDeleteSchedule(pendingScheduleDelete)}>
            {deletingSchedule ? t("删除中…") : t("删除计划")}
          </StudioButton>
        </div>}>
        <p className="break-words">{t("确认删除计划任务「{name}」？后续将不再按此计划自动下发，已产生的历史执行记录会保留。", { name: pendingScheduleDelete.name })}</p>
      </Modal>}
      <ScheduleEditorModal
        visible={Boolean(scheduleModal)}
        rules={rules}
        runtimes={runtimes}
        activeRuntime={activeRuntime}
        proxies={proxies}
        editingSchedule={scheduleModal?.editing ?? null}
        initialRuleId={scheduleModal?.ruleId ?? null}
        initialDraft={scheduleModal?.initialDraft ?? null}
        misfireGraceMinutes={schedulerSettings.misfireGraceMinutes}
        onCancel={() => setScheduleModal(null)}
        onSaved={(record, created) => {
          setScheduleModal(null);
          void fetchSchedules();
          void fetchBootstrap();
          setOperationNotice({
            state: "success",
            title: created ? t("已创建计划「{name}」。", { name: record.name }) : t("已更新计划「{name}」。", { name: record.name }),
          });
        }}
      />
      {(operationNotice || runFeedback || retryMessage) && <div className="desktop-notice-stack"
        data-menu-position={inStudio ? undefined : generalSettings.menuPosition}>
        {operationNotice && <DesktopNotice feedback={operationNotice} onDismiss={() => setOperationNotice(null)} />}
        {runFeedback && <DesktopNotice feedback={runFeedback} onDismiss={() => setRunFeedback(null)} />}
        {retryMessage && <DesktopNotice feedback={{ state: "error", title: retryMessage }} />}
      </div>}
      {(visibleHumanAlerts.length > 0 || (missedSchedules.length > 0 && navTab !== "schedules")) && (
        <div className="desktop-human-alert-stack" data-in-studio={inStudio ? "true" : undefined} role="region" aria-label={t("桌面运行提醒")}>
          {visibleHumanAlerts.map((item) => (
            <div key={`${item.runId}:${item.checkpoint.checkpointId}`} className="desktop-human-alert-card" role="alert">
              <div className="desktop-human-alert-copy">
                <ShieldAlert size={16} className="shrink-0 text-[var(--warning)] mt-0.5" />
                <div className="min-w-0">
                  <strong title={item.ruleName}>{t("{name} · 等待人工介入", { name: item.ruleName })}</strong>
                  <span title={item.checkpoint.instructions || item.checkpoint.title}>
                    {item.checkpoint.title || item.checkpoint.nodeLabel || t("请在实时浏览器中操作后继续")}
                  </span>
                </div>
              </div>
              <StudioButton
                className="studio-button primary-button"
                onClick={() => void openTaskReplayDetail(item.runId, { focusCheckpoint: true })}
              >
                <span>{t("立即处理")}</span>
              </StudioButton>
            </div>
          ))}
          {missedSchedules.length > 0 && navTab !== "schedules" && (
            <div className="desktop-human-alert-card" role="status">
              <div className="desktop-human-alert-copy">
                <CalendarClock size={16} className="shrink-0 text-[var(--warning)] mt-0.5" />
                <div className="min-w-0">
                  <strong>
                    {missedSchedules.length === 1
                      ? t("离线期间有 1 个计划错过触发")
                      : t("离线期间有 {count} 个计划错过触发", { count: missedSchedules.length })}
                  </strong>
                  <span title={missedSchedules[0]?.scheduleName}>
                    {missedSchedules.length > 1
                      ? t("{name} 等 {count} 项", {
                          name: missedSchedules[0]?.scheduleName ?? "",
                          count: missedSchedules.length,
                        })
                      : missedSchedules[0]?.scheduleName}
                  </span>
                </div>
              </div>
              <div className="flex items-center gap-1.5 shrink-0">
                <StudioButton className="studio-button" disabled={missedActionBusy} onClick={() => setNavTab("schedules")}>
                  <span>{t("查看")}</span>
                </StudioButton>
                <StudioButton
                  className="studio-button primary-button"
                  disabled={missedActionBusy}
                  onClick={() => void handleRunMissedSchedules()}
                >
                  <span>{missedActionBusy ? t("处理中") : t("补跑")}</span>
                </StudioButton>
              </div>
            </div>
          )}
        </div>
      )}
      <OutputTargetsModal
        visible={outputTargetsModal.open}
        initialKind={outputTargetsModal.kind}
        targets={outputTargets}
        onClose={() => setOutputTargetsModal({ open: false })}
        onTargetsChange={setOutputTargets}
        onNotice={setOperationNotice}
      />
      <NodeManagerModal
        workflowContext={navTab === "studio-edit" || navTab === "studio-readonly" ? currentWorkflow : null}
        actuatorOnline={actuatorOnline}
      />
      <StudioTooltipLayer />
    </>
  );
}
