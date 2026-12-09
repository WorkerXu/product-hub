import { useEffect, useLayoutEffect, useMemo, useRef, useState, type CSSProperties, type DragEvent, type RefObject } from "react";
import {
  EditorRenderer, FlowNodeTransformData, FreeLayoutEditorProvider, LineType, useClientContext, WorkflowDragService,
  WorkflowHoverService, WorkflowLineEntity, WorkflowLineRenderData,
  usePlaygroundTools, WorkflowNodeRenderer, type FreeLayoutPluginContext, type FreeLayoutProps,
  type WorkflowNodeProps, type WorkflowNodeRegistry,
} from "@flowgram.ai/free-layout-editor";
import { createContainerNodePlugin } from "@flowgram.ai/free-container-plugin";
import { createMinimapPlugin, FlowMinimapService, MinimapRender } from "@flowgram.ai/minimap-plugin";
import { Modal } from "@arco-design/web-react";
import { LayoutDashboard, LoaderCircle, Maximize, Minus, PackagePlus, Plus, Redo2, Undo2 } from "lucide-react";
import { NODE_LIBRARY_MAP, NODE_SPEC_MAP } from "@/protocol/types";
import { isAgentEditing, useWorkflowStore, type NodeConnection } from "@/store/useWorkflowStore";
import { StudioButton } from "@/components/ui/StudioButton";
import { ActionNodeCard, ContainerNodeCard, branchPortY, nodeCardHeight, NODE_CARD_WIDTH } from "./NodeCards";
import { fromFlowgram, scopeSize, sourcePort, toFlowgram } from "./flowgramDocument";
import { prepareComposite, type CompositeDraft } from "@/engine/compositeDraft";
import { CompositeNodeDialog } from "./CompositeNodeDialog";
import { useI18n } from "@/i18n";

const MIN_ZOOM = 0.08;
const MAX_ZOOM = 1.8;
const MINIMAP_STYLE = {
  canvasWidth: 132, canvasHeight: 76, canvasBackground: "transparent", canvasBorderRadius: 8,
  viewportBorderWidth: 1, nodeBorderRadius: 2,
};
const DARK_MINIMAP_STYLE = {
  ...MINIMAP_STYLE,
  viewportBackground: "rgba(71, 116, 231, .11)", viewportBorderColor: "rgba(86, 136, 248, .84)",
  nodeColor: "rgba(112, 141, 185, .85)", nodeBorderWidth: 0, overlayColor: "rgba(41, 59, 93, .10)",
};

type Area = { left: number; top: number; right: number; bottom: number };
export interface QuickNodeDrop {
  connection?: NodeConnection;
  parentId: string | null;
  position: { x: number; y: number };
  menu: { x: number; y: number };
}
type CanvasLayout = {
  workspace: RefObject<HTMLElement | null>;
  inspectorVisible: boolean;
  agentVisible: boolean;
  theme: "light" | "dark";
  onInsertEdge: (edgeId: string) => void;
  onQuickAdd: (placement: QuickNodeDrop) => void;
};

function canvasSpace(workspace: HTMLElement | null, view: Area) {
  const overlaps = (a: Area, b: Area) => a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top;
  const panels = Array.from(workspace?.querySelectorAll<HTMLElement>("[data-canvas-obstacle]") ?? [])
    .map((element) => element.getBoundingClientRect()).filter((rect) => rect.width && rect.height);
  let regions = [{ left: view.left, top: view.top, right: view.right, bottom: view.bottom }];
  for (const panel of panels) {
    regions = regions.flatMap((area) => {
      if (!overlaps(area, panel)) return [area];
      return [
        { ...area, right: panel.left - 8 }, { ...area, left: panel.right + 8 },
        { ...area, bottom: panel.top - 8 }, { ...area, top: panel.bottom + 8 },
      ].filter((region) => region.right - region.left > 48 && region.bottom - region.top > 48);
    });
    // Discard regions entirely contained by a larger one.
    regions = regions.filter((area, index) => !regions.some((other, i) => i < index
      && other.left <= area.left && other.right >= area.right && other.top <= area.top && other.bottom >= area.bottom));
  }
  const size = ({ left, right, top, bottom }: Area) => (right - left) * (bottom - top);
  const available = regions.reduce<Area | null>((best, area) => !best || size(area) > size(best) ? area : best, null) ?? view;
  return { available, obstructs: (rect: Area) => panels.some((panel) => overlaps(panel, rect)) };
}

function moveViewport(ctx: FreeLayoutPluginContext, position: { x: number; y: number }, zoom: number, easing: boolean, easingDuration = 180) {
  void ctx.document.playgroundConfig.scrollToView({ position, zoom, scrollToCenter: true, easing, easingDuration });
}

function refreshLines(ctx: FreeLayoutPluginContext) {
  const { linesManager } = ctx.document;
  // Imported lines can mount before their port positions have been measured.
  for (const line of linesManager.getAllLines()) {
    line.getData<WorkflowLineRenderData>(WorkflowLineRenderData).update();
  }
  linesManager.forceUpdate();
}

function fitWorkflow(ctx: FreeLayoutPluginContext, easing: boolean, workspace: HTMLElement | null) {
  const config = ctx.document.playgroundConfig;
  const view = config.getClientBounds();
  const visible = canvasSpace(workspace, view).available;
  const width = visible.right - visible.left;
  const height = visible.bottom - visible.top;
  if (width <= 0 || height <= 0) return;

  const bounds = ctx.document.getAllNodes()
    .map((node) => node.getData<FlowNodeTransformData>(FlowNodeTransformData).bounds)
    .filter((node) => node.width > 0 && node.height > 0);
  if (!bounds.length) return;

  const left = Math.min(...bounds.map(({ x }) => x));
  const top = Math.min(...bounds.map(({ y }) => y));
  const right = Math.max(...bounds.map(({ x, width }) => x + width));
  const bottom = Math.max(...bounds.map(({ y, height }) => y + height));
  const gutter = Math.min(48, width * 0.09, height * 0.12);
  const zoom = Math.max(MIN_ZOOM, Math.min(1,
    (width - 2 * gutter) / (right - left), (height - 2 * gutter) / (bottom - top)));
  moveViewport(ctx, {
    x: (left + right) / 2 + (view.left + view.right - visible.left - visible.right) / (2 * zoom),
    y: (top + bottom) / 2 + (view.top + view.bottom - visible.top - visible.bottom) / (2 * zoom),
  }, zoom, easing);
}

function revealNode(ctx: FreeLayoutPluginContext, workspace: HTMLElement | null, id: string, creation = false) {
  const element = workspace?.querySelector(`[data-workflow-node="${CSS.escape(id)}"]`);
  if (!element) return false;
  const config = ctx.document.playgroundConfig;
  const view = config.getClientBounds();
  const { available, obstructs } = canvasSpace(workspace, view);
  const rect = element.getBoundingClientRect();
  if (!rect.width || !rect.height) return false;
  const easing = !matchMedia("(prefers-reduced-motion: reduce)").matches;
  const node = { left: rect.left, top: rect.top,
    right: rect.left + Math.min(rect.width, 260 * config.zoom),
    bottom: rect.top + Math.min(rect.height, 120 * config.zoom) };
  if (creation) {
    const fit = Math.min(
      (available.right - available.left - 48) / (node.right - node.left),
      (available.bottom - available.top - 48) / (node.bottom - node.top));
    if (fit > 0) {
      const zoom = Math.max(MIN_ZOOM, Math.min(fit * config.zoom, Math.max(config.zoom, 1.06)));
      const center = config.getPosFromMouseEvent({
        clientX: (node.left + node.right) / 2, clientY: (node.top + node.bottom) / 2,
      });
      moveViewport(ctx, {
        x: center.x + (view.left + view.right - available.left - available.right) / (2 * zoom),
        y: center.y + (view.top + view.bottom - available.top - available.bottom) / (2 * zoom),
      }, zoom, easing, 340);
      return true;
    }
  }
  if (node.left >= view.left && node.right <= view.right && node.top >= view.top && node.bottom <= view.bottom
    && !obstructs(node)) return true;
  const dx = Math.max(available.left + 8 - node.left, Math.min(0, available.right - 8 - node.right));
  const dy = Math.max(available.top + 8 - node.top, Math.min(0, available.bottom - 8 - node.bottom));
  const center = config.getPosFromMouseEvent({ clientX: (view.left + view.right) / 2, clientY: (view.top + view.bottom) / 2 });
  moveViewport(ctx, { x: center.x - dx / config.zoom, y: center.y - dy / config.zoom },
    config.zoom, easing);
  return true;
}

function scopePadding(transform: FlowNodeTransformData) {
  const children = transform.children.map((child) => child.localBounds);
  if (!children.length) return { top: 0, right: 0, bottom: 0, left: 0 };
  const scope = useWorkflowStore.getState().workflow.nodes.find((node) => node.id === transform.entity.id);
  return {
    left: Math.max(0, Math.min(...children.map((bounds) => bounds.x))),
    top: Math.max(0, Math.min(...children.map((bounds) => bounds.y))),
    right: Math.max(0, (scope?.width ?? 480) - Math.max(...children.map((bounds) => bounds.x + bounds.width))),
    bottom: Math.max(0, (scope?.height ?? 240) - Math.max(...children.map((bounds) => bounds.y + bounds.height))),
  };
}

function registry(type: string | number): WorkflowNodeRegistry {
  const spec = NODE_SPEC_MAP[String(type)];
  const outputs = spec?.outputHandles ?? [{ id: "out" }];
  return {
    type,
    getOrigin: () => ({ x: 0, y: 0 }),
    meta: {
      defaultExpanded: true,
      expandable: false,
      isContainer: Boolean(spec?.isContainer),
      size: spec?.isContainer ? { width: 480, height: 240 } : { width: NODE_CARD_WIDTH, height: nodeCardHeight(outputs.length) },
      autoResizeDisable: Boolean(spec?.isContainer),
      padding: spec?.isContainer ? scopePadding : { top: 0, right: 0, bottom: 0, left: 0 },
      deleteDisable: Boolean(spec?.isEntry),
      defaultPorts: [
        ...(spec?.hasInput === false ? [] : [{ type: "input" as const, portID: "in", location: "left" as const,
          locationConfig: { left: 0, top: spec?.isContainer ? 28 : "50%" } }]),
        ...outputs.map((port, index) => ({
          type: "output" as const, portID: port.id, location: "right" as const,
          locationConfig: { right: 0, top: spec?.isContainer ? 28 + 24 * index
            : outputs.length === 1 ? "50%" : branchPortY(index) },
        })),
      ],
    },
  };
}

const NODE_DRAG_THRESHOLD_PX = 5;
const DRAG_CLICK_SUPPRESS_MS = 250;
let lastNodeDragAt = 0;

function WorkflowCard({ node }: WorkflowNodeProps) {
  useI18n();
  const data = useWorkflowStore((s) => s.workflow.nodes.find((entry) => entry.id === node.id));
  const selected = useWorkflowStore((s) => s.selectedNodeId === node.id);
  const collapsed = useWorkflowStore((s) => s.collapsedContainers.has(node.id));
  const followed = useWorkflowStore((s) => s.nodeFocus?.automatic && s.nodeFocus.id === node.id);
  const createdAt = useWorkflowStore((s) => s.agentNodeCreatedAt[node.id]);
  const [creation, setCreation] = useState<{ time: number; elapsed: number } | null>(null);
  const pointerDown = useRef<{ x: number; y: number } | null>(null);
  const dragMoved = useRef(false);
  useEffect(() => {
    setCreation((current) => {
      if (!createdAt) return null;
      if (current?.time === createdAt) return current;
      const elapsed = Date.now() - createdAt;
      return elapsed < 480 ? { time: createdAt, elapsed } : null;
    });
  }, [createdAt]);
  if (!data) return null;
  const isContainer = NODE_SPEC_MAP[data.type]?.isContainer;
  const Card = isContainer ? ContainerNodeCard : ActionNodeCard;
  return <WorkflowNodeRenderer node={node} className={"geefox-flow-node" + (followed ? " flow-follow-target" : "")}
    portPrimaryColor="var(--accent)" portSecondaryColor="var(--diagram-line)" portBackgroundColor="var(--surface)"
    portErrorColor="var(--danger)">
    <div data-workflow-node={node.id} data-agent-creating={creation ? true : undefined}
      style={{
        ...(isContainer ? scopeSize(data, collapsed) : {}),
        ...(creation ? { "--node-appearance-delay": `-${creation.elapsed}ms` } : {}),
      } as CSSProperties}
      onPointerDownCapture={(event) => {
        // A new primary pointer gesture supersedes any completed drag timestamp so quick clicks still inspect.
        lastNodeDragAt = 0;
        dragMoved.current = false;
        pointerDown.current = event.button === 0 ? { x: event.clientX, y: event.clientY } : null;
      }}
      onPointerMoveCapture={(event) => {
        if (!pointerDown.current || dragMoved.current) return;
        if (Math.hypot(event.clientX - pointerDown.current.x, event.clientY - pointerDown.current.y) >= NODE_DRAG_THRESHOLD_PX) {
          dragMoved.current = true;
        }
      }}
      onClick={(event) => {
        const start = pointerDown.current;
        const wasDragged = dragMoved.current
          || (start !== null && Math.hypot(event.clientX - start.x, event.clientY - start.y) >= NODE_DRAG_THRESHOLD_PX)
          || Date.now() - lastNodeDragAt < DRAG_CLICK_SUPPRESS_MS;
        pointerDown.current = null;
        dragMoved.current = false;
        lastNodeDragAt = 0;
        const store = useWorkflowStore.getState();
        if (wasDragged) {
          // Select without opening/stealing focus unless the inspector is already showing this node.
          if (!store.inspectorOpen || store.selectedNodeId !== node.id) {
            store.setSelectedNodeId(node.id, false);
          }
          return;
        }
        store.setSelectedNodeId(node.id);
      }}>
      <Card node={data} selected={selected} />
    </div>
  </WorkflowNodeRenderer>;
}

interface SyncState { signature: string; rendering: boolean; commit?: number }

function CanvasContent({ editingLocked, ready, sync, workspace, inspectorVisible, agentVisible, theme, onInsertEdge, onQuickAdd }: CanvasLayout & {
  editingLocked: boolean; ready: boolean; sync: { current: SyncState };
}) {
  const { t, translateRuntimeMessage } = useI18n();
  const ctx = useClientContext();
  const tools = usePlaygroundTools({ minZoom: MIN_ZOOM, maxZoom: MAX_ZOOM });
  const workflow = useWorkflowStore((s) => s.workflow);
  const nodeFocus = useWorkflowStore((s) => s.nodeFocus);
  const centerView = useWorkflowStore((s) => s.centerView);
  const layoutRevision = useWorkflowStore((s) => s.layoutRevision);
  const selectedNode = useWorkflowStore((s) => s.selectedNodeId);
  const collapsedContainers = useWorkflowStore((s) => s.collapsedContainers);
  const projected = useMemo(() => toFlowgram(workflow, collapsedContainers), [workflow.nodes, workflow.edges, collapsedContainers]);
  const workflowId = useRef(workflow.id);
  const fittedLayout = useRef(layoutRevision);
  const pointerStart = useRef<{ x: number; y: number } | null>(null);
  const contextSelection = useRef<string[]>([]);
  const menuRef = useRef<HTMLDivElement>(null);
  const [contextMenu, setContextMenu] = useState<(QuickNodeDrop & { selection: string[] }) | null>(null);
  const [draft, setDraft] = useState<CompositeDraft | null>(null);
  const [draftError, setDraftError] = useState("");
  const canUndo = useWorkflowStore((s) => s.past.length > 0);
  const canRedo = useWorkflowStore((s) => s.future.length > 0);
  const [insert, setInsert] = useState<{ id: string; x: number; y: number } | null>(null);

  useLayoutEffect(() => {
    if (!ready || ctx.document.disposed) return;
    const service = ctx.get(FlowMinimapService);
    service.init({ canvasStyle: theme === "dark" ? DARK_MINIMAP_STYLE : MINIMAP_STYLE });
    service.render();
  }, [ctx, ready, theme]);

  useEffect(() => {
    if (!ready || editingLocked) {
      setInsert(null);
      return;
    }
    const hover = ctx.get(WorkflowHoverService);
    const config = ctx.document.playgroundConfig;
    let timer = 0;
    const update = () => {
      window.clearTimeout(timer);
      const selected = ctx.selection.selection.find((entity) => entity instanceof WorkflowLineEntity);
      const line = selected ?? hover.someHovered;
      const edge = line instanceof WorkflowLineEntity && workflow.edges.find((entry) =>
        entry.source === line.from?.id && entry.target === line.to?.id
        && sourcePort(entry.sourceHandle) === String(line.fromPort?.portID)
        && (entry.targetHandle || "in") === String(line.toPort?.portID));
      if (!edge || !(line instanceof WorkflowLineEntity)) {
        timer = window.setTimeout(() => setInsert(null), 180);
        return;
      }
      const center = config.toFixedPos({ x: line.center.x * config.zoom, y: line.center.y * config.zoom });
      const view = config.getClientBounds();
      setInsert({ id: edge.id, x: center.x - view.left, y: center.y - view.top });
    };
    const subscriptions = [hover.onHoveredChange(update), ctx.selection.onSelectionChanged(update), config.onConfigChanged(update)];
    update();
    return () => {
      window.clearTimeout(timer);
      subscriptions.forEach((subscription) => subscription.dispose());
    };
  }, [ctx, ready, editingLocked, workflow.edges]);

  useEffect(() => {
    if (!ready || ctx.document.disposed) return;
    ctx.document.playgroundConfig.readonly = editingLocked;
  }, [ctx, ready, editingLocked]);

  useEffect(() => {
    if (!ready) return;
    let dragOrigin: { id: string; x: number; y: number } | null = null;
    let dragMoved = false;
    const drag = ctx.get(WorkflowDragService).onNodesDrag((event) => {
      const primary = event.nodes[0];
      if (event.type === "onDragStart") {
        dragMoved = false;
        dragOrigin = primary
          ? { id: primary.id, x: primary.transform.position.x, y: primary.transform.position.y }
          : null;
        return;
      }
      if (event.type === "onDragging") {
        if (dragOrigin && primary?.id === dragOrigin.id
          && Math.hypot(primary.transform.position.x - dragOrigin.x, primary.transform.position.y - dragOrigin.y) >= NODE_DRAG_THRESHOLD_PX) {
          dragMoved = true;
          lastNodeDragAt = Date.now();
        }
        return;
      }
      if (event.type !== "onDragEnd") return;
      if (dragMoved || (dragOrigin && primary?.id === dragOrigin.id
        && Math.hypot(primary.transform.position.x - dragOrigin.x, primary.transform.position.y - dragOrigin.y) >= NODE_DRAG_THRESHOLD_PX)) {
        lastNodeDragAt = Date.now();
      }
      dragOrigin = null;
      dragMoved = false;
      const parent = primary?.parent;
      if (!parent || !NODE_SPEC_MAP[String(parent.flowNodeType)]?.isContainer
        || !event.nodes.every((node) => node.parent === parent)) return;

      // FlowGram normalizes child coordinates and moves their parent on drop.
      // GFlow uses a fixed container origin, so preserve the positions from the drag itself.
      const positions = [parent, ...parent.blocks].map((node) => ({
        node, position: { x: node.transform.position.x, y: node.transform.position.y },
      }));
      queueMicrotask(() => {
        if (ctx.document.disposed || ctx.document.getNode(parent.id) !== parent) return;
        for (const { node, position } of positions) {
          ctx.operation.updateNodePosition(node, position);
        }
        requestAnimationFrame(() => {
          if (!ctx.document.disposed) refreshLines(ctx);
        });
      });
    });
    return () => drag.dispose();
  }, [ctx, ready]);

  useEffect(() => {
    if (!ready || ctx.document.disposed) return;
    const signature = JSON.stringify(projected);
    if (signature === sync.current.signature) return;
    window.clearTimeout(sync.current.commit);
    sync.current.rendering = true;
    try {
      ctx.document.clear();
      ctx.document.fromJSON(projected);
      sync.current.signature = signature;
    } finally {
      sync.current.rendering = false;
    }
    const changedWorkflow = workflowId.current !== workflow.id;
    workflowId.current = workflow.id;
    const frame = requestAnimationFrame(() => {
      if (ctx.document.disposed) return;
      refreshLines(ctx);
      if (changedWorkflow && !useWorkflowStore.getState().nodeFocus) fitWorkflow(ctx, false, workspace.current);
    });
    return () => cancelAnimationFrame(frame);
  }, [ctx, projected, ready, sync, workflow.id, workspace]);

  useEffect(() => {
    const id = nodeFocus?.id ?? (inspectorVisible ? selectedNode : null);
    if (!ready || !id || centerView !== "flow") return;
    let frame = 0;
    let attempts = 0;
    const focus = () => {
      if (ctx.document.disposed) return;
      if (!revealNode(ctx, workspace.current, id, nodeFocus?.creation) && ++attempts < 10) frame = requestAnimationFrame(focus);
    };
    frame = requestAnimationFrame(focus);
    return () => cancelAnimationFrame(frame);
  }, [ctx, centerView, nodeFocus, ready, inspectorVisible, selectedNode, agentVisible, workspace]);

  useEffect(() => {
    if (!ready || centerView !== "flow" || fittedLayout.current === layoutRevision) return;
    // Fit the FlowGram document after it has received the new node positions.
    const frame = requestAnimationFrame(() => {
      if (ctx.document.disposed) return;
      fittedLayout.current = layoutRevision;
      fitWorkflow(ctx, !matchMedia("(prefers-reduced-motion: reduce)").matches, workspace.current);
    });
    return () => cancelAnimationFrame(frame);
  }, [ctx, centerView, layoutRevision, ready, workspace]);

  const pauseFollow = () => {
    const state = useWorkflowStore.getState();
    if (state.autoFollow && (state.isRunning || isAgentEditing(state))) state.setAutoFollow(false);
  };

  useEffect(() => {
    if (!contextMenu) return;
    const menu = menuRef.current;
    (menu?.querySelector<HTMLButtonElement>("button:not(:disabled)") ?? menu)?.focus();
    const dismiss = (event: PointerEvent) => {
      if (event.target instanceof Node && !menu?.contains(event.target)) setContextMenu(null);
    };
    window.addEventListener("pointerdown", dismiss, true);
    return () => window.removeEventListener("pointerdown", dismiss, true);
  }, [contextMenu]);

  useEffect(() => { if (centerView !== "flow") setContextMenu(null); }, [centerView]);

  const nodePlacement = (event: { clientX: number; clientY: number }, rootOnly = false) => {
    const point = ctx.document.playgroundConfig.getPosFromMouseEvent(event);
    const parent = rootOnly ? undefined : ctx.document.getAllNodes().filter((node) => {
      if (!NODE_SPEC_MAP[String(node.flowNodeType)]?.isContainer) return false;
      if (collapsedContainers.has(node.id)) return false;
      const bounds = node.getData<FlowNodeTransformData>(FlowNodeTransformData).bounds;
      return bounds.contains(point.x, point.y);
    }).sort((a, b) => {
      const aBounds = a.getData<FlowNodeTransformData>(FlowNodeTransformData).bounds;
      const bBounds = b.getData<FlowNodeTransformData>(FlowNodeTransformData).bounds;
      return aBounds.width * aBounds.height - bBounds.width * bBounds.height;
    })[0];
    const bounds = parent?.getData<FlowNodeTransformData>(FlowNodeTransformData).bounds;
    const position = bounds ? {
      x: Math.max(14, Math.round(point.x - bounds.x - 65)),
      y: Math.max(55, Math.round(point.y - bounds.y - 25)),
    } : { x: Math.round(point.x - 105), y: Math.round(point.y - 34) };
    return { parentId: parent?.id ?? null, position };
  };

  const allowNodeDrop = (event: DragEvent<HTMLElement>) => {
    if (!editingLocked && event.dataTransfer.types.includes("application/geefox-node")) {
      event.preventDefault();
      event.dataTransfer.dropEffect = "copy";
    }
  };

  const dropNode = (event: DragEvent<HTMLElement>) => {
    const id = event.dataTransfer.getData("application/geefox-node") || event.dataTransfer.getData("text/plain");
    if (editingLocked || !id || !ready) return;
    const spec = NODE_SPEC_MAP[NODE_LIBRARY_MAP[id]?.type ?? id];
    if (!spec) return;
    event.preventDefault();
    event.stopPropagation();
    const { position, parentId } = nodePlacement(event, spec.isEntry);
    useWorkflowStore.getState().addNode(id, position, parentId);
  };

  const animateZoom = () => !matchMedia("(prefers-reduced-motion: reduce)").matches;
  const runMenuAction = (action: () => void) => { setContextMenu(null); action(); };
  const readSelection = () => ctx.selection.selection.map(item => item.id).filter(id => workflow.nodes.some(node => node.id === id));
  return <div className="flow-surface" data-editor="flowgram"
    onWheelCapture={pauseFollow}
    onContextMenuCapture={(event) => {
      event.preventDefault();
      event.stopPropagation();
      if (!ready || (event.target instanceof Element && event.target.closest(".canvas-context-menu"))) return;
      const area = event.currentTarget.getBoundingClientRect();
      const cursor = { x: event.clientX - area.left, y: event.clientY - area.top };
      const hit = event.target instanceof Element
        ? event.target.closest<HTMLElement>("[data-workflow-node]")?.dataset.workflowNode : undefined;
      const selected = contextSelection.current.length ? contextSelection.current : readSelection();
      contextSelection.current = [];
      const selection = hit && !selected.includes(hit) ? [hit] : selected;
      setContextMenu({ ...nodePlacement(event), menu: cursor, selection });
    }}
    onDragEnter={allowNodeDrop} onDragOver={allowNodeDrop} onDrop={dropNode}
    onPointerDownCapture={(event) => {
      const target = event.target;
      contextSelection.current = event.button === 2 ? readSelection() : [];
      pointerStart.current = event.button === 0 && !event.shiftKey
        && target instanceof Element && !target.closest(".geefox-flow-node, .canvas-controls, .canvas-minimap")
        ? { x: event.clientX, y: event.clientY } : null;
    }}
    onPointerMoveCapture={(event) => {
      const start = pointerStart.current;
      if (start && event.buttons === 1 && Math.hypot(event.clientX - start.x, event.clientY - start.y) >= 5) pauseFollow();
    }}
    onClick={(event) => {
      const start = pointerStart.current;
      pointerStart.current = null;
      if (start && Math.hypot(event.clientX - start.x, event.clientY - start.y) < 5
        && event.target instanceof Element && !event.target.closest(".geefox-flow-node, .canvas-controls, .canvas-minimap")) {
        useWorkflowStore.getState().setSelectedNodeId(null);
      }
    }}>
    <EditorRenderer className="flowgram-editor" />
    {!ready && <div className="canvas-loading-overlay" role="status" aria-live="polite" aria-busy="true">
      <div className="canvas-loading-card">
        <span className="canvas-loading-spinner" aria-hidden="true">
          <LoaderCircle size={22} className="canvas-loading-spin" />
        </span>
        <strong>{t("正在准备编排画布")}</strong>
        <span>{t("正在渲染流程图节点…")}</span>
      </div>
    </div>}
    {contextMenu && <div className="canvas-context-menu floating-panel" role="menu" aria-label={t("画布操作")}
      data-canvas-obstacle tabIndex={-1} ref={menuRef}
      style={{ left: `clamp(8px, ${contextMenu.menu.x}px, calc(100% - 176px))`, top: `clamp(8px, ${contextMenu.menu.y}px, calc(100% - 184px))` }}
      onBlur={(event) => { if (!event.currentTarget.contains(event.relatedTarget)) setContextMenu(null); }}
      onKeyDown={(event) => {
        if (event.key === "Escape") { event.preventDefault(); setContextMenu(null); return; }
        const items = [...event.currentTarget.querySelectorAll<HTMLButtonElement>("button:not(:disabled)")];
        if (!items.length) return;
        const index = items.indexOf(document.activeElement as HTMLButtonElement);
        const next = event.key === "ArrowDown" ? (index + 1) % items.length
          : event.key === "ArrowUp" ? (index + items.length - 1) % items.length
          : event.key === "Home" ? 0 : event.key === "End" ? items.length - 1 : -1;
        if (next >= 0) { event.preventDefault(); items[next]?.focus(); }
      }}>
      <StudioButton role="menuitem" disabled={editingLocked} onClick={() => runMenuAction(() => onQuickAdd(contextMenu))}>
        <Plus size={15} /> {t("新增节点")}
      </StudioButton>
      {contextMenu.selection.length > 0 && <StudioButton role="menuitem" disabled={editingLocked}
        onClick={() => runMenuAction(() => {
          try { setDraft(prepareComposite(workflow, contextMenu.selection)); }
          catch (cause) { setDraftError(cause instanceof Error ? translateRuntimeMessage(cause.message) : t("无法封装此选区。")); }
        })}><PackagePlus size={15} /> {t("封装为节点")}</StudioButton>}
      <StudioButton role="menuitem" disabled={editingLocked || !canUndo} onClick={() => runMenuAction(useWorkflowStore.getState().undo)}>
        <Undo2 size={15} /> {t("撤销")}
      </StudioButton>
      <StudioButton role="menuitem" disabled={editingLocked || !canRedo} onClick={() => runMenuAction(useWorkflowStore.getState().redo)}>
        <Redo2 size={15} /> {t("重做")}
      </StudioButton>
      <StudioButton role="menuitem" disabled={editingLocked || !workflow.nodes.length} onClick={() => runMenuAction(useWorkflowStore.getState().autoLayout)}>
        <LayoutDashboard size={15} /> {t("自动排版")}
      </StudioButton>
    </div>}
    {insert && !editingLocked && <StudioButton className="edge-insert" aria-label={t("在连线上插入节点")}
      title={t("在连线上插入节点")} style={{ left: insert.x, top: insert.y }}
      onPointerDown={(event) => event.stopPropagation()}
      onClick={(event) => { event.stopPropagation(); onInsertEdge(insert.id); }}>
      <Plus size={15} />
    </StudioButton>}
    <div className="canvas-controls" aria-label={t("画布缩放")} data-canvas-obstacle>
      <StudioButton aria-label={t("缩小")} title={t("缩小")} onClick={() => tools.zoomout(animateZoom())}><Minus size={16} /></StudioButton>
      <StudioButton className="canvas-zoom-value" aria-label={t("当前缩放 {percent}%，恢复到 100%", { percent: Math.round(tools.zoom * 100) })}
        title={t("恢复到 100%")} onClick={() => ctx.document.playgroundConfig.updateZoom(1, animateZoom())}>
        {Math.round(tools.zoom * 100)}%
      </StudioButton>
      <StudioButton aria-label={t("放大")} title={t("放大")} onClick={() => tools.zoomin(animateZoom())}><Plus size={16} /></StudioButton>
      <span className="toolbar-divider" aria-hidden="true" />
      <StudioButton aria-label={t("适应画布")} title={t("适应画布")} onClick={() => fitWorkflow(ctx, animateZoom(), workspace.current)}><Maximize size={15} /></StudioButton>
    </div>
    {ready && workflow.nodes.length > 5 && <div className="canvas-minimap" data-canvas-obstacle>
      <MinimapRender containerStyles={{ position: "relative", pointerEvents: "auto", right: "unset", bottom: "unset", top: "unset", left: "unset" }}
        panelStyles={theme === "dark" ? { backgroundColor: "transparent", border: "none", boxShadow: "none" } : undefined}
        inactiveStyle={{ opacity: 1, scale: 1, translateX: 0, translateY: 0 }} />
    </div>}
    {draft && <CompositeNodeDialog draft={draft} close={() => setDraft(null)} />}
    {draftError && <Modal visible title={t("无法封装此选区")} className="workbench-modal"
      cancelButtonProps={{ style: { display: "none" } }} onOk={() => setDraftError("")} onCancel={() => setDraftError("")}>
      <p role="alert">{translateRuntimeMessage(draftError)}</p>
    </Modal>}
  </div>;
}

export function FlowCanvas({ editingLocked, workspace, inspectorVisible, agentVisible, theme, onInsertEdge, onDropConnection }: Omit<CanvasLayout, "onQuickAdd"> & {
  editingLocked: boolean;
  onDropConnection: (drop: QuickNodeDrop) => void;
}) {
  const [ready, setReady] = useState(false);
  const sync = useRef<SyncState>({ signature: "", rendering: false });
  const openQuickAdd = useRef(onDropConnection);
  openQuickAdd.current = onDropConnection;
  const options = useMemo<FreeLayoutProps>(() => {
    const state = useWorkflowStore.getState();
    const initialData = toFlowgram(state.workflow, state.collapsedContainers);
    return {
      initialData,
      background: { gridSize: 24, dotSize: 1, dotOpacity: 1, dotColor: "var(--grid-dot)" },
      playground: { ineractiveType: "MOUSE" },
      scroll: { disableScrollBar: true },
      nodeEngine: { enable: false },
      history: { enable: true, enableChangeNode: false, disableShortcuts: true },
      getNodeDefaultRegistry: registry,
      fromNodeJSON(node, json) {
        // GFlow stores upper-left coordinates. FlowGram's free layout defaults to a top-center anchor.
        node.transform.transform.update({ origin: { x: 0, y: 0 } });
        return json;
      },
      materials: { renderDefaultNode: WorkflowCard },
      canAddLine: (_ctx, from, to) => from.node.id !== to.node.id && from.node.parent?.id === to.node.parent?.id
        && !from.node.lines.allInputNodes.includes(to.node),
      async onDragLineEnd(ctx, { event, fromPort, toPort, mousePos, line, originLine }) {
        const state = useWorkflowStore.getState();
        if (!line || originLine || fromPort && toPort || state.centerView !== "flow" || state.isRunning || isAgentEditing(state)) return;
        if (Math.hypot(event.endPos.x - event.startPos.x, event.endPos.y - event.startPos.y) < 9) return;
        const area = workspace.current;
        const hit = document.elementFromPoint(event.clientX, event.clientY);
        if (!hit?.closest(".flowgram-editor") || hit.closest(".workflow-port-render")) return;
        const port = fromPort ?? toPort ?? line.fromPort ?? line.toPort;
        if (!port) return;
        const source = state.workflow.nodes.find(({ id }) => id === port.node.id);
        if (!source) return;
        const parentId = source.parentId ?? null;
        const hitNode = hit.closest<HTMLElement>("[data-workflow-node]")?.dataset.workflowNode;
        if (hitNode && hitNode !== parentId) return;
        const parentBounds = parentId && ctx.document.getNode(parentId)?.getData<FlowNodeTransformData>(FlowNodeTransformData).bounds;
        if (parentBounds && !parentBounds.contains(mousePos.x, mousePos.y)) return;
        const view = area?.getBoundingClientRect();
        if (!view) return;
        const output = port.portType === "output";
        const x = mousePos.x - (output ? 0 : NODE_CARD_WIDTH);
        openQuickAdd.current({
          parentId,
          connection: output ? { sourceId: source.id, handle: String(port.portID) } : { targetId: source.id, handle: String(port.portID) },
          position: parentBounds ? { x: Math.max(14, x - parentBounds.x), y: Math.max(65, mousePos.y - parentBounds.y - 38) }
            : { x, y: mousePos.y - 38 },
          menu: { x: event.clientX - view.left, y: event.clientY - view.top },
        });
      },
      canDeleteNode: (_ctx, node) => !NODE_SPEC_MAP[String(node.flowNodeType)]?.isEntry,
      isFlowingLine: (_ctx, line) => Boolean(line.from && useWorkflowStore.getState().nodeStatuses[line.from.id] === "running"),
      setLineRenderType: (_ctx, line) => {
        const from = line.drawingFrom ?? line.fromPort?.point;
        const to = line.drawingTo ?? line.toPort?.point;
        return from && to && from.x > to.x ? LineType.LINE_CHART : LineType.BEZIER;
      },
      lineColor: { hidden: "transparent", default: "var(--diagram-line)", drawing: "var(--accent)", hovered: "var(--accent)",
        selected: "var(--accent)", flowing: "var(--accent)", error: "var(--danger)" },
      plugins: () => [
        createContainerNodePlugin({ disableNodeIntoContainer: true }),
        createMinimapPlugin({ disableLayer: true, canvasStyle: MINIMAP_STYLE }),
      ],
      onInit(ctx) {
        sync.current.signature = JSON.stringify(initialData);
        ctx.document.playgroundConfig.updateConfig({
          minZoom: MIN_ZOOM, maxZoom: MAX_ZOOM, mouseScrollDelta: (zoom) => zoom * 0.075,
        });
      },
      onAllLayersRendered(ctx) {
        setReady(true);
        fitWorkflow(ctx, false, workspace.current);
        requestAnimationFrame(() => {
          if (!ctx.document.disposed) refreshLines(ctx);
        });
      },
      onContentChange(ctx: FreeLayoutPluginContext) {
        if (sync.current.rendering || ctx.document.loading || ctx.document.playgroundConfig.readonly) return;
        window.clearTimeout(sync.current.commit);
        sync.current.commit = window.setTimeout(() => {
          const state = useWorkflowStore.getState();
          if (ctx.document.disposed || ctx.document.playgroundConfig.readonly
            || sync.current.signature !== JSON.stringify(toFlowgram(state.workflow, state.collapsedContainers))) return;
          const edit = fromFlowgram(ctx.document.toJSON(), state.workflow, state.collapsedContainers);
          state.applyCanvasEdit(edit);
          const workflow = useWorkflowStore.getState().workflow;
          if (workflow.nodes.length === edit.positions.size && workflow.nodes.every(({ id, position }) => {
            const native = edit.positions.get(id);
            return native?.x === position.x && native.y === position.y;
          }) && workflow.edges.length === edit.edges.length && workflow.edges.every((edge, index) => edge === edit.edges[index])) {
            sync.current.signature = JSON.stringify(toFlowgram(workflow, state.collapsedContainers));
          }
        }, 120);
      },
      onDispose() { window.clearTimeout(sync.current.commit); },
    };
  }, [workspace]);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (editingLocked || event.defaultPrevented || event.target instanceof HTMLElement
        && event.target.closest("input, textarea, select, [contenteditable=true]")) return;
      const state = useWorkflowStore.getState();
      const key = event.key.toLowerCase();
      if ((event.ctrlKey || event.metaKey) && (key === "z" || key === "y")) {
        event.preventDefault();
        if (key === "y" || event.shiftKey) state.redo();
        else state.undo();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [editingLocked]);

  return <FreeLayoutEditorProvider {...options}>
    <CanvasContent editingLocked={editingLocked} ready={ready} sync={sync} workspace={workspace}
      inspectorVisible={inspectorVisible} agentVisible={agentVisible} theme={theme} onInsertEdge={onInsertEdge} onQuickAdd={onDropConnection} />
  </FreeLayoutEditorProvider>;
}
