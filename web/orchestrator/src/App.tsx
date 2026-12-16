import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Input } from "@arco-design/web-react";
import {
  AudioLines, Check, CircleAlert, FilePlus2, Focus, LayoutDashboard, LoaderCircle, Monitor, PanelRight,
  Moon, Plus, Redo2, ScanLine, Square, Sun, Undo2, Waypoints, X,
} from "lucide-react";
import { FlowCanvas, type QuickNodeDrop } from "@/components/canvas/FlowCanvas";
import { LiveDebugDock } from "@/components/debugger/LiveDebugDock";
import { BrowserPreview } from "@/components/debugger/BrowserPreview";
import { CanvasRunPreview } from "@/components/debugger/CanvasRunPreview";
import { HumanCheckpointOverlay } from "@/components/debugger/HumanCheckpointOverlay";
import { NodeManagerModal } from "@/components/nodes/NodeManagerModal";
import { StudioButton } from "@/components/ui/StudioButton";
import { StudioTooltipLayer } from "@/components/ui/StudioTooltipLayer";
import { NodeInspector } from "@/components/inspector/NodeInspector";
import { NodePaletteSidebar } from "@/components/sidebar/NodePaletteSidebar";
import { WorkflowFiles, type WorkflowFilesHandle } from "@/components/WorkflowFiles";
import { WorkflowRunControls, type RunFeedback } from "@/components/WorkflowRunControls";
import { analyzeWorkflowDiagnostics } from "@/engine/diagnostics";
import { refreshNodeCatalog, useNodeCatalog } from "@/engine/nodePackages";
import { isAgentEditing, useWorkflowStore } from "@/store/useWorkflowStore";
import { readPreference, savePreference } from "@/engine/appearance";
import { useI18n } from "@/i18n";
import { csrfFetch } from "@desktop/csrfClient";

async function serviceOnline(signal: AbortSignal) {
  try {
    const response = await csrfFetch("/api/actuator/health", { signal, cache: "no-store" });
    return response.ok && (await response.json()).service === "geefox-actuator";
  } catch {
    return false;
  }
}

function ServiceStatus({ name, online }: { name: string; online: boolean }) {
  const { t } = useI18n();
  return (
    <span className="service-status" data-online={online}>
      <span className="service-light" aria-hidden="true" />
      <span>{name} {online ? t("在线") : t("离线")}</span>
    </span>
  );
}

export function App() {
  const { t, locale } = useI18n();
  const workflow = useWorkflowStore((s) => s.workflow);
  const inspectorOpen = useWorkflowStore((s) => s.inspectorOpen);
  const selectedId = useWorkflowStore((s) => s.selectedNodeId);
  const selectedNode = workflow.nodes.find((node) => node.id === selectedId);
  const centerView = useWorkflowStore((s) => s.centerView);
  const setCenterView = useWorkflowStore((s) => s.setCenterView);
  const autoFollow = useWorkflowStore((s) => s.autoFollow);
  const setAutoFollow = useWorkflowStore((s) => s.setAutoFollow);
  const actuatorOnline = useWorkflowStore((s) => s.actuatorOnline);
  const catalog = useNodeCatalog();
  useEffect(() => {
    if (!actuatorOnline) return;
    const controller = new AbortController();
    const refresh = () => void refreshNodeCatalog(controller.signal).catch(() => {});
    refresh();
    const timer = window.setInterval(refresh, 12000);
    return () => { controller.abort(); window.clearInterval(timer); };
  }, [actuatorOnline]);
  const isRunning = useWorkflowStore((s) => s.isRunning);
  const switchingBlocked = useWorkflowStore((s) => s.isRunning && s.manualRunWorkflowId !== s.workflow.id);
  const activeAgentWorkflowIds = useWorkflowStore((s) => s.activeAgentWorkflowIds);
  const canUndo = useWorkflowStore((s) => s.past.length > 0);
  const canRedo = useWorkflowStore((s) => s.future.length > 0);
  const [lastRunFeedback, setRunFeedback] = useState<RunFeedback | null>(null);
  const runFeedback = lastRunFeedback?.workflowId === workflow.id ? lastRunFeedback : null;
  const [saveFeedback, setSaveFeedback] = useState<Omit<RunFeedback, "workflowId"> | null>(null);
  const showSaveFeedback = useCallback((saved: boolean) => {
    setSaveFeedback(saved ? { state: "success", title: t("流程保存成功") }
      : { state: "error", title: t("流程保存失败"), detail: t("请重试或导出 JSON。") });
  }, [t]);
  useEffect(() => {
    if (saveFeedback?.state !== "success") return;
    const timer = window.setTimeout(() => setSaveFeedback(null), 2600);
    return () => window.clearTimeout(timer);
  }, [saveFeedback]);
  const [saveAnchor, setSaveAnchor] = useState<HTMLSpanElement | null>(null);
  const workflowFiles = useRef<WorkflowFilesHandle>(null);
  const [libraryOpen, setLibraryOpen] = useState(false);
  const [insertEdgeId, setInsertEdgeId] = useState<string | null>(null);
  const [quickDrop, setQuickDrop] = useState<QuickNodeDrop | null>(null);
  const [focused, setFocused] = useState(false);
  const [diagnosticsOpen, setDiagnosticsOpen] = useState(false);
  const workspace = useRef<HTMLElement>(null);
  const libraryButton = useRef<HTMLButtonElement>(null);
  const showLibrary = useCallback(() => {
    useWorkflowStore.getState().setCenterView("flow");
    setFocused(false);
    setInsertEdgeId(null);
    setQuickDrop(null);
    setLibraryOpen(true);
  }, []);
  const hideLibrary = () => {
    setLibraryOpen(false);
    setInsertEdgeId(null);
    setQuickDrop(null);
    libraryButton.current?.focus();
  };
  const showInspector = centerView === "flow" && Boolean(selectedNode && inspectorOpen) && !focused;
  const closeInspector = () => useWorkflowStore.getState().setInspectorOpen(false);
  const showPalette = centerView === "flow" && libraryOpen && !focused;
  const issues = useMemo(() => analyzeWorkflowDiagnostics(workflow), [workflow, catalog, locale]);
  const busy = isRunning;
  const [themePreference, setThemePreference] = useState<"system" | "light" | "dark">(() => {
    const saved = readPreference("theme");
    return saved === "dark" || saved === "light" ? saved : "system";
  });
  const [systemTheme, setSystemTheme] = useState<"light" | "dark">(() =>
    matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
  const theme = themePreference === "system" ? systemTheme : themePreference;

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
    const controller = new AbortController();
    let timer: number;
    const check = async () => {
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(4000)]);
      const actuator = await serviceOnline(signal);
      if (!controller.signal.aborted) {
        useWorkflowStore.getState().setServiceHealth(actuator, false);
        timer = window.setTimeout(check, 5000);
      }
    };
    void check();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, []);

  return (
    <div className="workbench">
      <header className="workbench-header">
        <div className="workbench-identity">
          <div className="workbench-brand"><span className="brand-mark"><img src={`${import.meta.env.BASE_URL}logo.svg`} alt="" /></span><h1>GeeFox</h1></div>
          <label className="workflow-name">
            <span className="sr-only">{t("工作流名称")}</span>
            <Input value={workflow.name} disabled={busy} spellCheck={false}
              onChange={(name) => useWorkflowStore.getState().updateWorkflowMeta({ name })} />
          </label>
          <span className="workflow-save-anchor" ref={setSaveAnchor} />
        </div>
        <nav className="canvas-view-tabs" aria-label={t("工作区视图")}>
          <StudioButton className="canvas-view-tab" aria-label={t("流程画布")} aria-pressed={centerView === "flow"}
            onClick={() => setCenterView("flow")}><Waypoints size={15} /><span>{t("流程画布")}</span></StudioButton>
          <StudioButton className="canvas-view-tab" aria-label={t("浏览器预览")} aria-pressed={centerView === "browser"}
            onClick={() => setCenterView("browser")}><Monitor size={15} /><span>{t("浏览器预览")}</span></StudioButton>
        </nav>
        <div className="header-actions">
          <StudioButton className="studio-button new-workflow-button" aria-label={t("新建流程")} title={t("新建流程")} disabled={busy}
            onClick={() => {
              useWorkflowStore.getState().clearCanvas();
              setCenterView("flow");
              setLibraryOpen(false);
              setQuickDrop(null);
              setInsertEdgeId(null);
            }}><FilePlus2 size={16} /><span>{t("新建流程")}</span></StudioButton>
          <WorkflowFiles busy={busy} activeAgentWorkflowIds={activeAgentWorkflowIds} switchingBlocked={switchingBlocked} saveAnchor={saveAnchor} operationsRef={workflowFiles} onSaveFeedback={showSaveFeedback} />
          <WorkflowRunControls onFeedback={setRunFeedback} />
          <StudioButton className="studio-icon-button theme-switch" aria-label={theme === "dark" ? t("切换到亮色模式") : t("切换到深色模式")}
            title={theme === "dark" ? t("切换到亮色模式") : t("切换到深色模式")} onClick={() => {
              const next = theme === "dark" ? "light" : "dark";
              setThemePreference(next);
              savePreference("theme", next);
            }}>
            {theme === "dark" ? <Sun size={17} /> : <Moon size={17} />}
          </StudioButton>
        </div>
      </header>
      <main ref={workspace} className="studio-workspace"
        data-agent-open={false} data-view={centerView} data-focused={focused} onPointerDownCapture={(event) => {
          if (quickDrop && event.target instanceof Element && !event.target.closest("#workflow-library")) hideLibrary();
        }}>
        <div className="canvas-view" data-inactive={centerView !== "flow"} inert={centerView !== "flow"}>
          <FlowCanvas editingLocked={busy || centerView !== "flow"} workspace={workspace} inspectorVisible={showInspector} agentVisible={false} theme={theme}
            onInsertEdge={(id) => { setQuickDrop(null); setInsertEdgeId(id); setLibraryOpen(true); setFocused(false); }}
            onDropConnection={(drop) => { setInsertEdgeId(null); setQuickDrop(drop); setLibraryOpen(true); setFocused(false); }} />
        </div>
        {centerView === "browser" && <div className="canvas-view browser-workspace"><BrowserPreview /></div>}

        {centerView === "flow" && <div className="canvas-tool-rail floating-panel" data-canvas-obstacle aria-label={t("画布工具")}>
          <StudioButton ref={libraryButton} className="studio-icon-button" aria-label={t("节点库")} title={t("节点库（/）")}
            aria-controls="workflow-library" aria-expanded={showPalette} disabled={busy}
            onClick={() => showPalette ? hideLibrary() : showLibrary()}><Plus size={20} /></StudioButton>
          <StudioButton className="studio-icon-button" aria-label={t("撤销")} title={t("撤销")} disabled={busy || !canUndo}
            onClick={() => useWorkflowStore.getState().undo()}><Undo2 size={16} /></StudioButton>
          <StudioButton className="studio-icon-button" aria-label={t("重做")} title={t("重做")} disabled={busy || !canRedo}
            onClick={() => useWorkflowStore.getState().redo()}><Redo2 size={16} /></StudioButton>
          <span className="rail-divider" aria-hidden="true" />
          <StudioButton className="studio-icon-button" aria-label={t("自动排版")} title={t("自动排版")} disabled={busy || !workflow.nodes.length}
            onClick={() => useWorkflowStore.getState().autoLayout()}><LayoutDashboard size={16} /></StudioButton>
          <StudioButton className="studio-icon-button follow-control" aria-label={t("自动跟随")} aria-pressed={autoFollow}
            title={autoFollow ? t("暂停自动跟随") : t("开启自动跟随")} onClick={() => setAutoFollow(!autoFollow)}><ScanLine size={16} /></StudioButton>
        </div>}

        <section id="workflow-library" className="floating-panel library-panel" data-quick={Boolean(quickDrop)}
          style={quickDrop ? {
            left: `clamp(8px, ${quickDrop.menu.x}px, calc(100% - min(285px, 100% - 16px) - 8px))`,
            top: `clamp(8px, ${quickDrop.menu.y}px, calc(100% - min(380px, 100% - 16px) - 8px))`,
          } : undefined} data-canvas-obstacle hidden={!showPalette}
          inert={busy} aria-label={t("节点库")} onKeyDown={(event) => { if (event.key === "Escape" && !event.defaultPrevented) hideLibrary(); }}>
          <NodePaletteSidebar onInsert={hideLibrary} onSearch={showLibrary} onClose={hideLibrary}
            edgeId={insertEdgeId} quickDrop={quickDrop} />
        </section>

        {selectedNode && inspectorOpen && <aside className="floating-panel inspector-panel" data-canvas-obstacle
          hidden={!showInspector} aria-label={t("节点检查器")} onFocusCapture={(event) => {
            const state = useWorkflowStore.getState();
            if (state.autoFollow && busy && event.target.matches("input, textarea, select, [contenteditable=true]")) {
              state.setAutoFollow(false);
            }
          }} onKeyDown={(event) => {
            if (event.key === "Escape" && !event.defaultPrevented) closeInspector();
          }}>
          <NodeInspector onClose={closeInspector} />
        </aside>}

        <CanvasRunPreview workspace={workspace} suppressed={focused} />
        <LiveDebugDock visible={!focused} />

        <div className="workspace-tools floating-panel" data-canvas-obstacle>
          <div className="workspace-info" onBlur={(event) => {
            if (!event.currentTarget.contains(event.relatedTarget)) setDiagnosticsOpen(false);
          }} onKeyDown={(event) => {
            if (event.key !== "Escape" || !diagnosticsOpen) return;
            setDiagnosticsOpen(false);
            event.currentTarget.querySelector("button")?.focus();
          }}>
            <StudioButton className="workspace-info-trigger" title={t("流程诊断")} aria-label={t("流程诊断")}
              aria-expanded={diagnosticsOpen} aria-controls="workflow-diagnostics"
              onClick={() => setDiagnosticsOpen(!diagnosticsOpen)}>
              <AudioLines size={15} />{issues.length > 0 && <span className="text-amber-300">{issues.length}</span>}
            </StudioButton>
            <section id="workflow-diagnostics" className="floating-panel diagnostic-popover" aria-label={t("流程诊断")}
              data-open={diagnosticsOpen} inert={!diagnosticsOpen}>
              <div className="flex flex-wrap gap-3"><ServiceStatus name="Actuator" online={actuatorOnline} /></div>
              <ul>
                {!issues.length && <li>{t("未发现静态问题")}</li>}
                {issues.map((issue, index) => (
                  <li key={index} className={issue.severity === "error" ? "text-rose-300" : "text-amber-300"}>
                    <StudioButton type="button" disabled={!issue.nodeId} onClick={() => {
                      if (issue.nodeId) useWorkflowStore.getState().focusNode(issue.nodeId);
                      setDiagnosticsOpen(false);
                      setFocused(false);
                    }}>{issue.message}</StudioButton>
                  </li>
                ))}
              </ul>
            </section>
          </div>
          <StudioButton className="studio-icon-button" aria-pressed={focused} aria-label={focused ? t("恢复工作区面板") : t("专注画布")}
            title={focused ? t("恢复工作区面板") : t("专注画布")} onClick={() => setFocused(!focused)}>{focused ? <PanelRight size={16} /> : <Focus size={16} />}</StudioButton>
        </div>
        {(runFeedback || saveFeedback) && <div className="workspace-notices">
          {runFeedback && <WorkspaceNotice feedback={runFeedback} dismissLabel={t("关闭运行提示")} onDismiss={() => setRunFeedback(null)} />}
          {saveFeedback && <WorkspaceNotice feedback={saveFeedback} dismissLabel={t("关闭保存提示")} onDismiss={() => setSaveFeedback(null)} />}
        </div>}
      </main>
      <NodeManagerModal workflowContext={workflow} actuatorOnline={actuatorOnline} />
      <HumanCheckpointOverlay />
      <StudioTooltipLayer />
    </div>
  );
}

function WorkspaceNotice({ feedback, dismissLabel, onDismiss }: { feedback: Omit<RunFeedback, "workflowId">; dismissLabel: string; onDismiss: () => void }) {
  const { t, translateRuntimeMessage } = useI18n();
  const Icon = { running: LoaderCircle, success: Check, stopped: Square, error: CircleAlert }[feedback.state];
  const metadata = [feedback.rows == null ? null : t("{count} 条数据", { count: feedback.rows }),
    feedback.durationMs == null ? null : `${feedback.durationMs} ms`].filter(Boolean).join(" · ");
  return <div className="floating-panel run-feedback" data-state={feedback.state}>
    <span className="run-feedback-icon"><Icon size={15} aria-hidden="true" /></span>
    <div className="run-feedback-copy" role={feedback.state === "error" ? "alert" : "status"}>
      <strong>{translateRuntimeMessage(feedback.title)}</strong>
      {(feedback.detail || metadata) && <span>{feedback.detail ? translateRuntimeMessage(feedback.detail) : metadata}</span>}
    </div>
    <StudioButton className="studio-icon-button" aria-label={dismissLabel} onClick={onDismiss}><X size={14} /></StudioButton>
  </div>;
}
