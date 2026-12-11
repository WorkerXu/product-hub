import { create } from "zustand";
import {
  BrowserElement,
  GFlowEdge,
  GFlowNode,
  GFlowWorkflow,
  GraphPatchOp,
  HumanCheckpointPrompt,
  NODE_LIBRARY_MAP,
  NODE_SPEC_MAP,
  PickerSelectorStrategy,
  RunReceipt,
  StepTrace,
} from "@/protocol/types";
import { layoutGFlowNodes } from "@/engine/autoLayout";
import { createWorkflow, restoreDraft } from "@/engine/workflowDrafts";

export type NodeExecStatus = "idle" | "running" | "success" | "error" | "skipped";
export type ElementPickerOptions = {
  label?: string;
  collection?: boolean;
  strategy?: PickerSelectorStrategy;
  relativeTo?: string;
  relativeStrategy?: PickerSelectorStrategy;
  frameChain?: string[];
  nodeId?: string;
};
type ApplyPickedElement = (element: BrowserElement, choice: "element" | "collection", strategy: PickerSelectorStrategy) => string | void;
export type NodeConnection = { sourceId: string; handle?: string } | { targetId: string; handle?: string };

interface WorkflowState {
  workflow: GFlowWorkflow;
  past: GFlowWorkflow[];
  future: GFlowWorkflow[];
  selectedNodeId: string | null;
  nodeFocus: { id: string; automatic?: boolean; creation?: boolean } | null;
  agentNodeCreatedAt: Readonly<Record<string, number>>;
  autoFollow: boolean;
  inspectorOpen: boolean;
  collapsedContainers: ReadonlySet<string>;
  centerView: "flow" | "browser";
  layoutRevision: number;
  bottomDockOpen: boolean;
  bottomDockTab: "traces" | "datasets";

  // Live Actuator session & execution state
  sessionId: string;
  actuatorOnline: boolean;
  agentOnline: boolean;
  agentStreaming: boolean;
  agentWorkflowId: string | null;
  activeAgentWorkflowIds: Readonly<Record<string, boolean>>;
  manualRunWorkflowId: string | null;
  manualRun: { id: string; workflowId: string; mode: "sample" | "full"; ready: boolean; stopping?: boolean } | null;
  isRunning: boolean;
  nodeStatuses: Record<string, NodeExecStatus>;
  loopIterations: Record<string, number>;
  nodeDurations: Record<string, number>;
  nodeErrors: Record<string, string>;
  pinnedSamples: Record<string, any>;
  traces: StepTrace[];
  datasets: Record<string, any[]>;
  runSource: GFlowWorkflow | null;
  runFromAgent: boolean;
  activeAgentRunId: string | null;
  selectedTrace: number | null;
  traceAutoFollow: boolean;
  liveFrameBase64: string | null;
  livePageUrl: string;
  livePageVersion: string | null;
  activeHumanCheckpoint: HumanCheckpointPrompt | null;
  elementPickerActive: boolean;
  elementPickerOptions: ElementPickerOptions | null;
  onElementPicked: ApplyPickedElement | null;

  // Actions
  setSelectedNodeId: (id: string | null, inspect?: boolean) => void;
  focusNode: (id: string, inspect?: boolean) => void;
  followBrowser: () => void;
  setAutoFollow: (follow: boolean) => void;
  selectTrace: (index: number, options?: { manual?: boolean }) => void;
  setTraceAutoFollow: (follow: boolean) => void;
  setInspectorOpen: (open: boolean) => void;
  toggleContainer: (id: string) => void;
  setCenterView: (view: "flow" | "browser") => void;
  setBottomDockOpen: (open: boolean) => void;
  setBottomDockTab: (tab: "traces" | "datasets") => void;
  setServiceHealth: (actuator: boolean, agent: boolean) => void;
  setAgentStreaming: (streaming: boolean, workflowId?: string) => void;

  loadWorkflow: (wf: GFlowWorkflow, keepHistory?: boolean, options?: { sessionId?: string }) => void;
  restoreWorkflowSession: () => void;
  clearWorkflowRunState: (workflowId: string) => void;
  clearCanvas: () => void;
  checkpointWorkflow: () => void;
  undo: () => void;
  redo: () => void;
  autoLayout: () => void;
  applyCanvasEdit: (edit: { positions: Map<string, GFlowNode["position"]>; edges: GFlowEdge[] }) => void;

  addNode: (
    type: string,
    position: { x: number; y: number },
    parentId?: string | null,
    connection?: NodeConnection,
    spliceEdgeId?: string,
  ) => string;
  updateNodeDimensions: (id: string, width: number, height: number) => void;
  updateNodeLabel: (id: string, label: string) => void;
  renameNodeSlug: (id: string, newSlug: string) => void;
  updateNodeConfig: (id: string, patch: Record<string, any>) => void;
  updateNodePolicy: (id: string, patch: Record<string, any>) => void;
  removeNode: (id: string) => void;

  addEdge: (source: string, target: string, sourceHandle?: string, targetHandle?: string) => void;
  removeEdge: (edgeId: string) => void;
  updateWorkflowMeta: (patch: Partial<Pick<GFlowWorkflow, "name" | "description" | "inputs" | "stateSchema">>) => void;

  applyGraphPatches: (patches: GraphPatchOp[], options?: { checkpoint?: boolean; fresh?: boolean; focusId?: string }) => void;

  // Execution & Viewport mutations
  resetRunState: () => void;
  setIsRunning: (running: boolean) => void;
  setManualRun: (workflowId: string | null) => void;
  setManualRunState: (run: WorkflowState["manualRun"]) => void;
  handleActuatorEvent: (evt: any) => void;
  applyRunResult: (res: RunReceipt, runSource?: GFlowWorkflow, fromAgent?: boolean) => void;
  recordStepTraces: (traces: StepTrace[]) => void;
  setLiveViewport: (frameBase64: string | null, url?: string, pageVersion?: string | null) => void;
  startElementPicker: (cb: ApplyPickedElement, options?: ElementPickerOptions) => void;
  cancelElementPicker: () => void;
}

function cloneWf(wf: GFlowWorkflow): GFlowWorkflow {
  return JSON.parse(JSON.stringify(wf));
}

function makeUniqueSlug(base: string, identifiers: string[]): string {
  const clean = base.replace(/[^a-zA-Z0-9_]/g, "_") || "step";
  const used = new Set(identifiers);
  if (!used.has(clean)) return clean;
  let idx = 2;
  while (used.has(`${clean}_${idx}`)) idx++;
  return `${clean}_${idx}`;
}

function refactorSlugInValue(val: any, oldSlug: string, newSlug: string): any {
  if (typeof val === "string") {
    const tokenRe = new RegExp(`(\\{\\{\\s*)${oldSlug}(?=\\.|\\s|\\}\\})`, "g");
    return val.replace(tokenRe, `$1${newSlug}`);
  }
  if (Array.isArray(val)) {
    return val.map((item) => refactorSlugInValue(item, oldSlug, newSlug));
  }
  if (val && typeof val === "object") {
    const next: Record<string, any> = {};
    for (const [k, v] of Object.entries(val)) {
      if (val.$kind === "ref" && k === "path" && typeof v === "string") {
        if (v === oldSlug) next[k] = newSlug;
        else if (v.startsWith(`${oldSlug}.`)) next[k] = `${newSlug}.${v.slice(oldSlug.length + 1)}`;
        else next[k] = v;
      } else if (val.$kind === "expr" && k === "expr" && typeof v === "string") {
        const wordRe = new RegExp(`\\b${oldSlug}\\b`, "g");
        next[k] = v.replace(wordRe, newSlug);
      } else {
        next[k] = refactorSlugInValue(v, oldSlug, newSlug);
      }
    }
    return next;
  }
  return val;
}

const initialWorkflow = restoreDraft() ?? createWorkflow();

function subtreeIds(nodes: GFlowNode[], rootId: string) {
  const children = new Map<string, string[]>();
  for (const node of nodes) {
    if (!node.parentId) continue;
    const siblings = children.get(node.parentId) ?? [];
    siblings.push(node.id);
    children.set(node.parentId, siblings);
  }
  const ids = new Set<string>();
  const pending = [rootId];
  while (pending.length) {
    const id = pending.pop()!;
    if (ids.has(id)) continue;
    ids.add(id);
    pending.push(...(children.get(id) ?? []));
  }
  return ids;
}

export function isAgentEditing(state: Pick<WorkflowState, "workflow" | "activeAgentWorkflowIds">) {
  return Boolean(state.activeAgentWorkflowIds[state.workflow.id]);
}

function getWorkspaceSessionId() {
  const id = crypto.randomUUID();
  try {
    const key = "geefox.workspace-session";
    const saved = sessionStorage.getItem(key);
    if (saved && /^[a-f0-9-]{36}$/.test(saved)) return saved;
    sessionStorage.setItem(key, id);
  } catch { /* The current document can still use the workbench. */ }
  return id;
}

export const workspaceSessionId = getWorkspaceSessionId();
export function workflowSessionId(id: string) {
  const encoded = Array.from(new TextEncoder().encode(id), (byte) => byte.toString(16).padStart(2, "0")).join("");
  return workspaceSessionId + "_" + encoded;
}

const runStates = new Map<string, Partial<WorkflowState>>();

function storeRunState(id: string, result: Partial<WorkflowState>) {
  const { isRunning: _, ...run } = result;
  runStates.delete(id);
  runStates.set(id, run);
  if (runStates.size > 12) runStates.delete(runStates.keys().next().value!);
}

function changeWorkflow(state: WorkflowState, id: string, nextSessionId?: string): Partial<WorkflowState> {
  const targetSessionId = nextSessionId ?? workflowSessionId(id);
  const enteringTask = Boolean(nextSessionId?.startsWith("task_"));
  const leavingTask = state.sessionId.startsWith("task_");
  if (state.workflow.id === id && !enteringTask && !leavingTask) {
    return state.sessionId === targetSessionId ? {} : {
      sessionId: targetSessionId,
      liveFrameBase64: null, livePageUrl: "", livePageVersion: null,
    };
  }
  const {
    traces, datasets, runSource, runFromAgent, pinnedSamples, nodeStatuses,
    loopIterations, nodeDurations, nodeErrors, selectedTrace, traceAutoFollow,
    bottomDockOpen, bottomDockTab, centerView, liveFrameBase64, livePageUrl, livePageVersion,
  } = state;
  if (!leavingTask && (traces.length || Object.keys(datasets).length || Object.keys(nodeStatuses).length || Boolean(liveFrameBase64))) {
    storeRunState(state.workflow.id, {
      traces, datasets, runSource, runFromAgent, pinnedSamples, nodeStatuses,
      loopIterations, nodeDurations, nodeErrors, selectedTrace, traceAutoFollow,
      bottomDockOpen, bottomDockTab, centerView, liveFrameBase64, livePageUrl, livePageVersion,
    });
  }
  const saved = enteringTask ? undefined : runStates.get(id);
  return {
    ...workflowRunState(),
    ...saved,
    sessionId: targetSessionId,
    isRunning: !enteringTask && state.manualRunWorkflowId === id,
    liveFrameBase64: enteringTask ? null : (saved?.liveFrameBase64 ?? null),
    livePageUrl: enteringTask ? "" : (saved?.livePageUrl ?? ""),
    livePageVersion: enteringTask ? null : (saved?.livePageVersion ?? null),
    bottomDockOpen: enteringTask ? false : (saved?.bottomDockOpen ?? false),
    bottomDockTab: enteringTask ? "traces" : (saved?.bottomDockTab ?? "traces"),
    elementPickerActive: false, elementPickerOptions: null, onElementPicked: null,
    ...(!enteringTask && !saved?.centerView ? { centerView: "flow" as const } : {}),
  };
}

function workflowRunState() {
  return {
    nodeFocus: null,
    agentNodeCreatedAt: {},
    nodeStatuses: {},
    loopIterations: {},
    nodeDurations: {},
    nodeErrors: {},
    pinnedSamples: {},
    traces: [],
    datasets: {},
    runSource: null,
    runFromAgent: false,
    activeAgentRunId: null,
    selectedTrace: null,
    traceAutoFollow: true,
    activeHumanCheckpoint: null,
  };
}

export function patchWorkflow(workflow: GFlowWorkflow, patches: GraphPatchOp[]) {
  const wf = patches.some((patch) => patch.op !== "pin_sample_output") ? cloneWf(workflow) : workflow;
  const introduced = new Set<string>();
  let shouldLayout = false;

  for (const p of patches) {
    if (p.op === "reset_workflow") {
      wf.nodes = [];
      wf.edges = [];
      introduced.clear();
    } else if (p.op === "set_workflow_meta" && p.meta) {
      if (p.meta.name) wf.name = p.meta.name;
      if (p.meta.description !== undefined) wf.description = p.meta.description;
    } else if (p.op === "add_node" && p.node) {
      const idx = wf.nodes.findIndex((n) => n.id === p.node!.id);
      if (idx >= 0) wf.nodes[idx] = p.node;
      else {
        wf.nodes.push(p.node);
        introduced.add(p.node.id);
      }
    } else if (p.op === "update_node" && p.node) {
      wf.nodes = wf.nodes.map((n) => (n.id === p.node!.id ? p.node! : n));
    } else if (p.op === "remove_node" && p.nodeId) {
      const removed = subtreeIds(wf.nodes, p.nodeId);
      wf.nodes = wf.nodes.filter((n) => !removed.has(n.id));
      wf.edges = wf.edges.filter((e) => !removed.has(e.source) && !removed.has(e.target));
    } else if (p.op === "add_edge" && p.edge) {
      if (!wf.edges.some((e) => e.id === p.edge!.id)) {
        wf.edges.push(p.edge);
      }
    } else if (p.op === "remove_edge" && p.edgeId) {
      wf.edges = wf.edges.filter((e) => e.id !== p.edgeId);
    } else if (p.op === "auto_layout") {
      shouldLayout = true;
    }
  }

  if (shouldLayout) {
    wf.nodes = layoutGFlowNodes(wf.nodes, wf.edges);
  }
  return { workflow: wf, introduced };
}

let lastFormEdit: { key: string; at: number; workflow: GFlowWorkflow } | null = null;

function editForm(state: WorkflowState, key: string, workflow: GFlowWorkflow): Partial<WorkflowState> {
  const now = Date.now();
  const sameEdit = lastFormEdit?.key === key && lastFormEdit.workflow === state.workflow
    && now - lastFormEdit.at < 800;
  lastFormEdit = { key, at: now, workflow };
  return { workflow, future: [], ...(sameEdit ? {} : { past: [...state.past.slice(-30), state.workflow] }) };
}

export const useWorkflowStore = create<WorkflowState>((set, get) => ({
  workflow: initialWorkflow,
  past: [],
  future: [],
  selectedNodeId: initialWorkflow.nodes.find((node) => !NODE_SPEC_MAP[node.type]?.isEntry)?.id ?? initialWorkflow.nodes[0]?.id ?? null,
  nodeFocus: null,
  agentNodeCreatedAt: {},
  autoFollow: true,
  inspectorOpen: false,
  collapsedContainers: new Set(),
  centerView: "flow",
  layoutRevision: 0,
  bottomDockOpen: false,
  bottomDockTab: "traces",

  sessionId: workflowSessionId(initialWorkflow.id),
  actuatorOnline: false,
  agentOnline: false,
  agentStreaming: false,
  agentWorkflowId: null,
  activeAgentWorkflowIds: {},
  manualRunWorkflowId: null,
  manualRun: null,
  isRunning: false,
  nodeStatuses: {},
  loopIterations: {},
  nodeDurations: {},
  nodeErrors: {},
  pinnedSamples: {},
  traces: [],
  datasets: {},
  activeHumanCheckpoint: null,
  runSource: null,
  runFromAgent: false,
  activeAgentRunId: null,
  selectedTrace: null,
  traceAutoFollow: true,
  liveFrameBase64: null,
  livePageUrl: "",
  livePageVersion: null,
  elementPickerActive: false,
  elementPickerOptions: null,
  onElementPicked: null,

  setSelectedNodeId: (id, inspect = true) =>
    set((s) => ({
      selectedNodeId: id,
      inspectorOpen: Boolean(id && inspect),
      nodeFocus: null,
      ...(id !== s.selectedNodeId ? { elementPickerActive: false, elementPickerOptions: null, onElementPicked: null } : {}),
    })),
  focusNode: (id, inspect = false) => {
    const state = get();
    const nodes = new Map(state.workflow.nodes.map((node) => [node.id, node]));
    const node = nodes.get(id);
    if (!node) return;
    const collapsed = new Set(state.collapsedContainers);
    for (let parent = node.parentId; parent; parent = nodes.get(parent)?.parentId) collapsed.delete(parent);
    if (collapsed.size !== state.collapsedContainers.size) set({ collapsedContainers: collapsed });
    get().setCenterView("flow");
    get().setSelectedNodeId(id, inspect);
    set({ nodeFocus: { id } });
  },
  followBrowser: () => set((s) => s.autoFollow ? {
    centerView: "browser", bottomDockOpen: false, nodeFocus: null,
  } : s),
  setAutoFollow: (autoFollow) => set((s) => ({
    autoFollow, ...(autoFollow || !s.nodeFocus?.automatic ? {} : { nodeFocus: null }),
  })),
  selectTrace: (index, options) => {
    const state = get();
    const trace = state.traces[index];
    if (!trace) return;
    const manual = options?.manual !== false;
    const isLast = index === state.traces.length - 1;
    set({
      selectedTrace: index,
      bottomDockTab: "traces",
      bottomDockOpen: true,
      ...(manual ? { traceAutoFollow: isLast } : {}),
    });
    get().focusNode(trace.nodeId);
  },
  setTraceAutoFollow: (follow) => set((s) => ({
    traceAutoFollow: follow,
    ...(follow && s.traces.length ? { selectedTrace: s.traces.length - 1 } : {}),
  })),
  setInspectorOpen: (inspectorOpen) => set({ inspectorOpen }),
  toggleContainer: (id) => set((s) => {
    const collapsedContainers = new Set(s.collapsedContainers);
    if (!collapsedContainers.delete(id)) collapsedContainers.add(id);
    return { collapsedContainers };
  }),
  setCenterView: (view) => set((state) => ({
    centerView: view,
    ...(view === "browser" && view !== state.centerView ? { bottomDockOpen: false, nodeFocus: null } : {}),
    ...(view === "flow" ? { elementPickerActive: false, elementPickerOptions: null, onElementPicked: null } : {}),
  })),
  setBottomDockOpen: (open) => set({ bottomDockOpen: open }),
  setBottomDockTab: (tab) => set({ bottomDockTab: tab, bottomDockOpen: true }),
  setServiceHealth: (actuator, agent) => set({ actuatorOnline: actuator, agentOnline: agent }),
  setAgentStreaming: (streaming, workflowId) => set((s) => {
    const targetId = workflowId ?? s.workflow.id;
    const nextActive = { ...s.activeAgentWorkflowIds };
    if (streaming) nextActive[targetId] = true;
    else delete nextActive[targetId];
    const activeIds = Object.keys(nextActive);
    return {
      activeAgentWorkflowIds: nextActive,
      agentStreaming: activeIds.length > 0,
      agentWorkflowId: nextActive[s.workflow.id] ? s.workflow.id : (activeIds[0] ?? null),
      ...(!streaming && targetId === s.workflow.id ? { activeAgentRunId: null } : {}),
    };
  }),

  loadWorkflow: (wf, keepHistory = true, options) =>
    set((s) => ({
      past: keepHistory ? [...s.past.slice(-30), cloneWf(s.workflow)] : [],
      future: [],
      workflow: cloneWf(wf),
      selectedNodeId: wf.nodes[0]?.id || null,
      inspectorOpen: false,
      collapsedContainers: new Set(),
      elementPickerActive: false,
      elementPickerOptions: null,
      onElementPicked: null,
      ...workflowRunState(),
      ...changeWorkflow(s, wf.id, options?.sessionId),
    })),

  restoreWorkflowSession: () =>
    set((s) => {
      const target = workflowSessionId(s.workflow.id);
      const isTaskSession = s.sessionId.startsWith("task_");
      if (!isTaskSession && s.sessionId === target && !s.activeHumanCheckpoint) return s;
      const saved = runStates.get(s.workflow.id);
      return {
        ...workflowRunState(),
        ...saved,
        sessionId: target,
        isRunning: s.manualRunWorkflowId === s.workflow.id,
        liveFrameBase64: saved?.liveFrameBase64 ?? null,
        livePageUrl: saved?.livePageUrl ?? "",
        livePageVersion: saved?.livePageVersion ?? null,
        ...(!saved?.centerView ? { centerView: "flow" as const } : {}),
      };
    }),

  clearWorkflowRunState: (workflowId) => {
    runStates.delete(workflowId);
    set((s) => {
      if (s.workflow.id !== workflowId || s.sessionId.startsWith("task_")) return s;
      return workflowRunState();
    });
  },

  clearCanvas: () => get().loadWorkflow(createWorkflow(undefined, true)),

  checkpointWorkflow: () =>
    set((s) => ({ past: [...s.past.slice(-30), s.workflow], future: [] })),

  undo: () =>
    set((s) => {
      if (s.past.length === 0) return s;
      const prev = s.past[s.past.length - 1];
      return {
        workflow: prev,
        ...changeWorkflow(s, prev.id),
        selectedNodeId: prev.nodes.some((n) => n.id === s.selectedNodeId) ? s.selectedNodeId : null,
        past: s.past.slice(0, -1),
        future: [cloneWf(s.workflow), ...s.future.slice(0, 30)],
      };
    }),

  redo: () =>
    set((s) => {
      if (s.future.length === 0) return s;
      const nxt = s.future[0];
      return {
        workflow: nxt,
        ...changeWorkflow(s, nxt.id),
        selectedNodeId: nxt.nodes.some((n) => n.id === s.selectedNodeId) ? s.selectedNodeId : null,
        past: [...s.past.slice(-30), cloneWf(s.workflow)],
        future: s.future.slice(1),
      };
    }),

  autoLayout: () =>
    set((s) => ({
      layoutRevision: s.layoutRevision + 1,
      past: [...s.past.slice(-30), cloneWf(s.workflow)],
      future: [],
      workflow: {
        ...s.workflow,
        nodes: layoutGFlowNodes(s.workflow.nodes, s.workflow.edges),
      },
    })),

  applyCanvasEdit: ({ positions, edges }) => set((s) => {
    const nodes = s.workflow.nodes.flatMap((node) => {
      const position = positions.get(node.id);
      if (!position) return [];
      const next = node.parentId ? { x: Math.max(0, position.x), y: Math.max(45, position.y) } : position;
      return [next.x === node.position.x && next.y === node.position.y ? node : { ...node, position: next }];
    });
    const ids = new Set(nodes.map(({ id }) => id));
    const connected = edges.filter((edge) => ids.has(edge.source) && ids.has(edge.target));
    if (nodes.length === s.workflow.nodes.length && nodes.every((node, index) => node === s.workflow.nodes[index])
      && connected.length === s.workflow.edges.length && connected.every((edge, index) => edge === s.workflow.edges[index])) return s;
    return {
      workflow: { ...s.workflow, nodes, edges: connected },
      selectedNodeId: s.selectedNodeId && ids.has(s.selectedNodeId) ? s.selectedNodeId : null,
      past: [...s.past.slice(-30), s.workflow], future: [],
    };
  }),

  addNode: (libraryId, position, parentId = null, connection, spliceEdgeId) => {
    const entry = NODE_LIBRARY_MAP[libraryId];
    const type = entry?.type ?? libraryId;
    const spec = NODE_SPEC_MAP[type];
    if (!spec || spec.available === false || spec.availability?.usable === false) return "";
    const state = get();
    const replacement = spliceEdgeId ? state.workflow.edges.find(({ id }) => id === spliceEdgeId) : undefined;
    if (spliceEdgeId && (!replacement || !spec.hasInput || !spec.outputHandles.some(({ id }) => id === "out"))) return "";
    const slug = makeUniqueSlug(spec.defaultSlug, state.workflow.nodes.map((n) => n.slug));
    const id = makeUniqueSlug(slug, state.workflow.nodes.map((n) => n.id));
    const isContainer = Boolean(spec.isContainer);

    const newNode: GFlowNode = {
      id,
      slug,
      type,
      ...(spec.digest && { packageDigest: spec.digest }),
      label: spec.label,
      parentId,
      position,
      width: isContainer ? 480 : undefined,
      height: isContainer ? 240 : undefined,
      config: { ...JSON.parse(JSON.stringify(spec.defaultConfig)), ...entry?.preset },
      policy: {
        timeoutMs: 30000,
        retryCount: 0,
        retryBackoffMs: 1000,
        onError: "fail",
      },
    };

    const nextEdges = [...state.workflow.edges];
    if (replacement) {
      nextEdges.splice(nextEdges.indexOf(replacement), 1,
        { ...replacement, target: id, targetHandle: "in" },
        { id: `e_${id}_${replacement.target}_out`, source: id, sourceHandle: "out",
          target: replacement.target, targetHandle: replacement.targetHandle });
    } else if (connection && "sourceId" in connection) {
      const handle = connection.handle || "out";
      nextEdges.push({
        id: `e_${connection.sourceId}_${id}_${handle}`,
        source: connection.sourceId,
        target: id,
        sourceHandle: handle,
        targetHandle: "in",
      });
    } else if (connection) {
      const output = spec.outputHandles.find(({ id }) => id === "out") ?? spec.outputHandles[0];
      if (!output) return "";
      nextEdges.push({
        id: `e_${id}_${connection.targetId}_${output.id}`, source: id, target: connection.targetId,
        sourceHandle: output.id, targetHandle: connection.handle || "in",
      });
    }

    let nextNodes = [...state.workflow.nodes, newNode];
    if (parentId) {
      // Expand parent container if needed
      nextNodes = nextNodes.map((n) => {
        if (n.id !== parentId) return n;
        const children = nextNodes.filter((c) => c.parentId === parentId);
        const maxX = Math.max(...children.map((c) => c.position.x + (c.width ?? 264)), 440);
        const maxY = Math.max(...children.map((c) => c.position.y + (c.height ?? 136)), 220);
        return { ...n, width: Math.max(n.width || 480, maxX + 36), height: Math.max(n.height || 240, maxY + 32) };
      });
    }

    set({
      past: [...state.past.slice(-30), cloneWf(state.workflow)],
      future: [],
      workflow: { ...state.workflow, nodes: nextNodes, edges: nextEdges },
      selectedNodeId: id,
      inspectorOpen: false,
    });
    return id;
  },

  updateNodeDimensions: (id, width, height) =>
    set((s) => ({
      workflow: {
        ...s.workflow,
        nodes: s.workflow.nodes.map((n) => (n.id === id ? { ...n, width, height } : n)),
      },
    })),

  updateNodeLabel: (id, label) =>
    set((s) => editForm(s, `label:${id}`, {
        ...s.workflow,
        nodes: s.workflow.nodes.map((n) => (n.id === id ? { ...n, label } : n)),
    })),

  renameNodeSlug: (id, rawSlug) =>
    set((s) => {
      const cleaned = rawSlug.trim().replace(/[^a-zA-Z0-9_]/g, "_");
      if (!cleaned || /^[0-9]/.test(cleaned)) return s;
      const target = s.workflow.nodes.find((n) => n.id === id);
      if (!target || target.slug === cleaned) return s;
      if (s.workflow.nodes.some((n) => n.id !== id && n.slug === cleaned)) return s;

      const oldSlug = target.slug;
      const updatedNodes = s.workflow.nodes.map((n) => {
        if (n.id === id) return { ...n, slug: cleaned };
        return {
          ...n,
          config: refactorSlugInValue(n.config, oldSlug, cleaned),
        };
      });

      return {
        past: [...s.past.slice(-30), cloneWf(s.workflow)],
        future: [],
        workflow: { ...s.workflow, nodes: updatedNodes },
      };
    }),

  updateNodeConfig: (id, patch) =>
    set((s) => editForm(s, `config:${id}:${Object.keys(patch).join(",")}`, {
        ...s.workflow,
        nodes: s.workflow.nodes.map((n) =>
          n.id === id ? { ...n, config: { ...n.config, ...patch } } : n
        ),
    })),

  updateNodePolicy: (id, patch) =>
    set((s) => editForm(s, `policy:${id}:${Object.keys(patch).join(",")}`, {
        ...s.workflow,
        nodes: s.workflow.nodes.map((n) =>
          n.id === id
            ? {
                ...n,
                policy: {
                  timeoutMs: 30000,
                  retryCount: 0,
                  retryBackoffMs: 1000,
                  onError: "fail",
                  ...(n.policy || {}),
                  ...patch,
                },
              }
            : n
        ),
    })),

  removeNode: (id) =>
    set((s) => {
      const toRemove = subtreeIds(s.workflow.nodes, id);
      return {
        past: [...s.past.slice(-30), cloneWf(s.workflow)],
        future: [],
        selectedNodeId: s.selectedNodeId && toRemove.has(s.selectedNodeId) ? null : s.selectedNodeId,
        workflow: {
          ...s.workflow,
          nodes: s.workflow.nodes.filter((n) => !toRemove.has(n.id)),
          edges: s.workflow.edges.filter((e) => !toRemove.has(e.source) && !toRemove.has(e.target)),
        },
      };
    }),

  addEdge: (source, target, sourceHandle = "out", targetHandle = "in") =>
    set((s) => {
      if (source === target) return s;
      const exists = s.workflow.edges.some(
        (e) => e.source === source && e.target === target && (e.sourceHandle || "out") === sourceHandle
      );
      if (exists) return s;
      const edge: GFlowEdge = {
        id: `e_${source}_${target}_${sourceHandle}`,
        source,
        target,
        sourceHandle,
        targetHandle,
      };
      return {
        past: [...s.past.slice(-30), cloneWf(s.workflow)],
        future: [],
        workflow: { ...s.workflow, edges: [...s.workflow.edges, edge] },
      };
    }),

  removeEdge: (edgeId) =>
    set((s) => ({
      past: [...s.past.slice(-30), cloneWf(s.workflow)],
      future: [],
      workflow: {
        ...s.workflow,
        edges: s.workflow.edges.filter((e) => e.id !== edgeId),
      },
    })),

  updateWorkflowMeta: (patch) =>
    set((s) => editForm(s, `meta:${Object.keys(patch).join(",")}`, { ...s.workflow, ...patch })),

  applyGraphPatches: (patches, { checkpoint = false, fresh = false, focusId } = {}) =>
    set((s) => {
      const { workflow: wf, introduced } = patchWorkflow(fresh ? createWorkflow() : s.workflow, patches);
      const nextSamples = fresh ? {} : { ...s.pinnedSamples };
      const nextStatuses: Record<string, NodeExecStatus> = fresh ? {} : { ...s.nodeStatuses };
      const createdAt = Date.now();
      const agentNodeCreatedAt = fresh ? {} : Object.fromEntries(
        Object.entries(s.agentNodeCreatedAt).filter(([, time]) => createdAt - time < 500));
      for (const patch of patches) {
        if (patch.op === "pin_sample_output" && patch.nodeId) {
          nextSamples[patch.nodeId] = patch.sampleOutput;
          nextStatuses[patch.nodeId] = "success";
        }
      }

      const nodeIds = new Set(wf.nodes.map((node) => node.id));
      for (const id of introduced) {
        if (nodeIds.has(id)) agentNodeCreatedAt[id] = createdAt;
      }
      const collapsedContainers = fresh ? new Set<string>() : new Set(s.collapsedContainers);
      if (s.autoFollow && focusId && introduced.has(focusId) && collapsedContainers.size) {
        const byId = new Map(wf.nodes.map((node) => [node.id, node]));
        const seen = new Set<string>();
        let parentId = byId.get(focusId)?.parentId;
        while (parentId && !seen.has(parentId)) {
          seen.add(parentId);
          collapsedContainers.delete(parentId);
          parentId = byId.get(parentId)?.parentId;
        }
      }
      for (const id of Object.keys(nextSamples)) {
        if (!nodeIds.has(id)) delete nextSamples[id];
      }
      for (const id of Object.keys(nextStatuses)) {
        if (!nodeIds.has(id)) delete nextStatuses[id];
      }
      return {
        ...(fresh ? changeWorkflow(s, wf.id) : {}),
        ...(s.autoFollow && focusId && nodeIds.has(focusId) ? {
          centerView: "flow" as const, nodeFocus: { id: focusId, automatic: true, creation: introduced.has(focusId) },
        } : s.nodeFocus && !nodeIds.has(s.nodeFocus.id) ? { nodeFocus: null } : {}),
        ...(checkpoint ? { past: [...s.past.slice(-30), cloneWf(s.workflow)], future: [] } : {}),
        workflow: wf,
        agentNodeCreatedAt,
        collapsedContainers: fresh || collapsedContainers.size !== s.collapsedContainers.size
          ? collapsedContainers : s.collapsedContainers,
        selectedNodeId: !fresh && s.selectedNodeId && nodeIds.has(s.selectedNodeId) ? s.selectedNodeId : null,
        pinnedSamples: nextSamples,
        nodeStatuses: nextStatuses,
      };
    }),

  resetRunState: () =>
    set((s) => {
      runStates.delete(s.workflow.id);
      return workflowRunState();
    }),

  setIsRunning: (running) => set({ isRunning: running }),

  setManualRun: (workflowId) => set((s) => ({
    manualRunWorkflowId: workflowId,
    ...(s.workflow.id === (workflowId ?? s.manualRunWorkflowId) ? { isRunning: Boolean(workflowId) } : {}),
  })),

  setManualRunState: (manualRun) => set({ manualRun }),

  handleActuatorEvent: (evt) =>
    set((s) => {
      if (evt.sessionId && evt.sessionId !== s.sessionId) return s;
      if (evt.event === "browser.snapshot") {
        return { liveFrameBase64: evt.screenshotBase64, livePageUrl: evt.url || s.livePageUrl, livePageVersion: evt.pageVersion };
      }
      if (evt.event === "browser.reclaimed") {
        if (s.livePageVersion && !s.livePageVersion.startsWith(evt.generation + ":")) return s;
        return { liveFrameBase64: null, livePageVersion: null };
      }
      const inTaskSession = s.sessionId.startsWith("task_");
      const isManualRun = !inTaskSession && s.manualRunWorkflowId === s.workflow.id && s.isRunning;
      const isAgentRunStart = !inTaskSession && isAgentEditing(s) && !s.isRunning && Boolean(evt.runId);
      if (evt.event === "run.started" && (isManualRun || isAgentRunStart)) {
        return {
          ...(isAgentRunStart ? { activeAgentRunId: evt.runId, runFromAgent: true } : { activeAgentRunId: null, runFromAgent: false }),
          runSource: s.workflow,
          traces: [], datasets: {}, selectedTrace: null, traceAutoFollow: true,
          ...(s.centerView === "flow" ? { bottomDockOpen: true } : {}),
          bottomDockTab: "traces",
          nodeStatuses: {}, nodeDurations: {}, nodeErrors: {}, loopIterations: {},
        };
      }
      if (evt.event === "loop.iteration" && evt.nodeId && Number.isInteger(evt.output?.index)) {
        const iteration = evt.output.index + 1;
        return { loopIterations: { ...s.loopIterations, [evt.nodeId]: Math.max(s.loopIterations[evt.nodeId] ?? 0, iteration) } };
      }
      const followingNode = evt.event === "node.started" && s.autoFollow && (s.isRunning || isAgentEditing(s))
        && !s.activeHumanCheckpoint
        && (inTaskSession ? s.centerView === "flow" && s.nodeFocus?.id !== evt.nodeId : (s.centerView !== "flow" || s.nodeFocus?.id !== evt.nodeId))
        && s.workflow.nodes.some((node) => node.id === evt.nodeId);
      const nextStatuses = { ...s.nodeStatuses };
      const nextDurations = { ...s.nodeDurations };
      const nextErrors = { ...s.nodeErrors };
      const nextSamples = { ...s.pinnedSamples };
      let frame = s.liveFrameBase64;
      let url = s.livePageUrl;

      if (evt.screenshotBase64) frame = evt.screenshotBase64;
      if (evt.pageUrl) url = evt.pageUrl;

      if (evt.event === "node.started" && evt.nodeId) {
        nextStatuses[evt.nodeId] = "running";
        delete nextErrors[evt.nodeId];
      } else if (evt.event === "node.completed" && evt.nodeId) {
        nextStatuses[evt.nodeId] = "success";
        if (typeof evt.durationMs === "number") nextDurations[evt.nodeId] = evt.durationMs;
        if (evt.output !== undefined) nextSamples[evt.nodeId] = evt.output;
      } else if (evt.event === "node.failed" && evt.nodeId) {
        nextStatuses[evt.nodeId] = "error";
        nextErrors[evt.nodeId] = evt.error || "Execution failed";
      } else if (evt.event === "node.skipped" && evt.nodeId) {
        nextStatuses[evt.nodeId] = "skipped";
        if (evt.error) nextErrors[evt.nodeId] = evt.error;
      } else if (evt.event === "node.paused" && evt.nodeId) {
        nextStatuses[evt.nodeId] = "idle";
      } else if ((evt.event === "node.waiting_human" || evt.event === "node.resumed") && evt.nodeId) {
        nextStatuses[evt.nodeId] = "running";
      }

      let traces = s.traces;
      const status = evt.nodeId ? nextStatuses[evt.nodeId] : "idle";
      const trackLiveTraces = isManualRun || Boolean(s.activeAgentRunId && s.activeAgentRunId === evt.runId) || inTaskSession;
      if (trackLiveTraces && evt.event.startsWith("node.") && status !== "idle") {
        const node = s.workflow.nodes.find(({ id }) => id === evt.nodeId);
        if (node && status) {
          traces = [...traces];
          const waitingEvent = evt.event === "node.waiting_human" || evt.event === "node.resumed";
          let lastRunning = -1;
          for (let i = traces.length - 1; i >= 0; i--) {
            if (traces[i].nodeId === node.id && traces[i].status === "running") {
              lastRunning = i;
              break;
            }
          }
          const index = evt.event === "node.started" ? (inTaskSession ? lastRunning : -1) : lastRunning;
          if (!waitingEvent || index >= 0) {
            const existing = index >= 0 ? traces[index] : undefined;
            const iterCount = node.parentId ? s.loopIterations[node.parentId] : undefined;
            const iteration = existing?.iteration ?? (typeof iterCount === "number" && iterCount > 0 ? iterCount - 1 : undefined);
            const record: StepTrace = {
              nodeId: node.id, slug: evt.slug ?? node.slug, nodeType: evt.nodeType ?? node.type,
              label: evt.label ?? node.label, status, durationMs: evt.durationMs ?? existing?.durationMs ?? 0,
              startedAt: existing?.startedAt ?? evt.timestamp,
              output: evt.output !== undefined ? evt.output : existing?.output,
              error: evt.error !== undefined ? evt.error : existing?.error,
              pageUrl: evt.pageUrl ?? existing?.pageUrl,
              ...(iteration !== undefined ? { iteration } : {}),
            };
            if (index < 0) traces.push(record);
            else traces[index] = record;
          }
        }
      }
      const nextSelectedTrace = traces !== s.traces && s.traceAutoFollow && traces.length
        ? traces.length - 1 : s.selectedTrace;
      return {
        ...(followingNode ? { centerView: "flow" as const, nodeFocus: { id: evt.nodeId, automatic: true } } : {}),
        ...(evt.event === "node.started" && evt.nodeId && s.loopIterations[evt.nodeId] !== undefined
          ? { loopIterations: { ...s.loopIterations, [evt.nodeId]: 0 } } : {}),
        ...(evt.event === "node.waiting_human" && evt.checkpointPrompt
          ? { activeHumanCheckpoint: evt.checkpointPrompt }
          : (evt.event === "node.resumed" || evt.event === "run.started" || evt.event === "run.completed" || evt.event === "run.failed" || evt.event === "run.stopped")
            ? { activeHumanCheckpoint: null }
            : {}),
        nodeStatuses: nextStatuses,
        nodeDurations: nextDurations,
        nodeErrors: nextErrors,
        pinnedSamples: nextSamples,
        traces,
        selectedTrace: nextSelectedTrace,
        liveFrameBase64: frame,
        livePageUrl: url,
        livePageVersion: evt.screenshotBase64 ? evt.pageVersion ?? null : s.livePageVersion,
      };
    }),

  applyRunResult: (res, runSource, fromAgent = false) =>
    set((s) => {
      const workflowId = res.workflowId ?? runSource?.id ?? s.workflow.id;
      const background = workflowId !== s.workflow.id;
      const previous = background ? runStates.get(workflowId) : s;
      const nextSamples = { ...previous?.pinnedSamples };
      const nextStatuses = { ...previous?.nodeStatuses };
      const nextDurations = { ...previous?.nodeDurations };
      const nextErrors = { ...previous?.nodeErrors };

      const traces = res.traces ?? [];
      const datasets = res.datasets ?? {};
      for (const t of traces) {
        nextStatuses[t.nodeId] = t.status;
        nextDurations[t.nodeId] = t.durationMs;
        if (t.output !== undefined && t.output !== null) {
          nextSamples[t.nodeId] = t.output;
        }
        if (t.error) nextErrors[t.nodeId] = t.error;
        else delete nextErrors[t.nodeId];
      }

      const keepManualSelection = previous?.traceAutoFollow === false
        && previous?.selectedTrace !== null && previous?.selectedTrace !== undefined
        && previous.selectedTrace < traces.length;
      const nextSelectedTrace = keepManualSelection
        ? previous!.selectedTrace!
        : traces.length > 0 ? traces.length - 1 : null;

      const result: Partial<WorkflowState> = {
        isRunning: false,
        activeHumanCheckpoint: null,
        traces, datasets,
        runSource: runSource ?? s.workflow,
        runFromAgent: fromAgent,
        activeAgentRunId: null,
        ...(fromAgent ? {
          bottomDockOpen: true,
          bottomDockTab: res.status === "completed" && Object.values(datasets).some((rows) => rows.length)
            ? "datasets" as const : "traces" as const,
        } : {}),
        selectedTrace: nextSelectedTrace,
        traceAutoFollow: previous?.traceAutoFollow ?? true,
        pinnedSamples: nextSamples,
        nodeStatuses: nextStatuses,
        nodeDurations: nextDurations,
        nodeErrors: nextErrors,
      };
      if (background) {
        storeRunState(workflowId, { ...previous, ...result });
        return s;
      }
      return result;
    }),

  recordStepTraces: (traces) => set((state) => {
    const all = [...state.traces, ...traces];
    const dropped = Math.max(0, all.length - 300);
    return {
      traces: all.slice(dropped),
      selectedTrace: state.selectedTrace !== null && state.selectedTrace >= dropped ? state.selectedTrace - dropped : null,
    };
  }),

  setLiveViewport: (frameBase64, url, pageVersion = null) =>
    set((s) => ({
      liveFrameBase64: frameBase64,
      livePageVersion: pageVersion,
      livePageUrl: url !== undefined ? url : s.livePageUrl,
    })),

  startElementPicker: (cb, options = {}) =>
    set((state) => ({
      elementPickerActive: true,
      elementPickerOptions: { ...options, nodeId: options.nodeId ?? state.selectedNodeId ?? undefined },
      centerView: "browser",
      bottomDockOpen: false,
      onElementPicked: cb,
    })),

  cancelElementPicker: () =>
    set({
      elementPickerActive: false,
      elementPickerOptions: null,
      onElementPicked: null,
    }),
}));
