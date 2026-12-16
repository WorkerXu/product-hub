import { useEffect, useRef, useState, type PointerEvent, type RefObject } from "react";
import { usePreviewStream } from "./usePreviewStream";
import { Card } from "@arco-design/web-react";
import { Expand, Grip, LoaderCircle, Minus, Monitor } from "lucide-react";
import { StudioButton } from "@/components/ui/StudioButton";
import { useI18n, t } from "@/i18n";
import { isAgentEditing, useWorkflowStore } from "@/store/useWorkflowStore";
import { csrfFetch } from "@desktop/csrfClient";

const GUTTER = 8;
const MIN_WIDTH = 168;
const MIN_HEIGHT = 118;
const RESIZE_EDGES = ["n", "ne", "e", "se", "s", "sw", "w", "nw"] as const;

type Edge = typeof RESIZE_EDGES[number];
type PreviewBox = { x: number; y: number; width: number; height: number };
type Gesture = { mode: "move" | Edge; pointerId: number; x: number; y: number; box: PreviewBox };

function clamp(value: number, min: number, max: number) {
  return Math.max(min, Math.min(value, max));
}

function constrain(box: PreviewBox, area: HTMLElement): PreviewBox {
  const maxWidth = Math.max(1, area.clientWidth - GUTTER * 2);
  const maxHeight = Math.max(1, area.clientHeight - GUTTER * 2);
  const width = clamp(box.width, Math.min(MIN_WIDTH, maxWidth), maxWidth);
  const height = clamp(box.height, Math.min(MIN_HEIGHT, maxHeight), maxHeight);
  return {
    x: clamp(box.x, GUTTER, area.clientWidth - width - GUTTER),
    y: clamp(box.y, GUTTER, area.clientHeight - height - GUTTER),
    width, height,
  };
}

function resizeBox(box: PreviewBox, edge: Edge, dx: number, dy: number, area: HTMLElement) {
  const { x, y, width, height } = constrain(box, area);
  const right = x + width;
  const bottom = y + height;
  const left = edge.includes("w") ? clamp(x + dx, GUTTER, right - Math.min(MIN_WIDTH, width)) : x;
  const top = edge.includes("n") ? clamp(y + dy, GUTTER, bottom - Math.min(MIN_HEIGHT, height)) : y;
  return {
    x: left,
    y: top,
    width: edge.includes("e") ? clamp(right + dx, x + Math.min(MIN_WIDTH, width), area.clientWidth - GUTTER) - x : right - left,
    height: edge.includes("s") ? clamp(bottom + dy, y + Math.min(MIN_HEIGHT, height), area.clientHeight - GUTTER) - y : bottom - top,
  };
}

export function CanvasRunPreview({ workspace, suppressed }: {
  workspace: RefObject<HTMLElement | null>; suppressed: boolean;
}) {
  useI18n();
  const busy = useWorkflowStore((s) => s.isRunning || isAgentEditing(s));
  const canvas = useWorkflowStore((s) => s.centerView === "flow");
  const sessionId = useWorkflowStore((s) => s.sessionId);
  const online = useWorkflowStore((s) => s.actuatorOnline);
  const frame = useWorkflowStore((s) => s.liveFrameBase64);
  const snapshotUrl = useWorkflowStore((s) => s.livePageUrl);
  const [dismissed, setDismissed] = useState(false);
  const [placement, setPlacement] = useState<PreviewBox | null>(null);
  const gesture = useRef<Gesture | null>(null);
  const preview = useRef<HTMLDivElement>(null);
  const visible = busy && canvas && !dismissed && !suppressed;
  const stream = usePreviewStream(sessionId, visible && online, true);
  const url = stream.frame?.url ?? snapshotUrl;

  useEffect(() => {
    if (!busy) setDismissed(false);
  }, [busy]);

  useEffect(() => {
    const area = workspace.current;
    const panel = preview.current;
    if (!visible || !area || !panel) return;
    const resize = new ResizeObserver(() => {
      setPlacement((current) => {
        if (!current) return current;
        const next = constrain(current, area);
        return next.x === current.x && next.y === current.y && next.width === current.width && next.height === current.height
          ? current : next;
      });
    });
    resize.observe(area);
    return () => { resize.disconnect(); gesture.current = null; };
  }, [visible, workspace]);

  useEffect(() => {
    if (!visible || !online || stream.connected) return;
    const controller = new AbortController();
    let timer: number;
    const refresh = async () => {
      if (controller.signal.aborted) return;
      const lastFrame = useWorkflowStore.getState().liveFrameBase64;
      try {
        const response = await csrfFetch(`/api/actuator/sessions/${sessionId}/screenshot?live=true`, {
          cache: "no-store", signal: AbortSignal.any([controller.signal, AbortSignal.timeout(4000)]),
        });
        if (response.ok && !controller.signal.aborted) {
          const snapshot = await response.json();
          const state = useWorkflowStore.getState();
          if (!controller.signal.aborted && state.sessionId === sessionId && snapshot.screenshotBase64 && snapshot.url !== "about:blank") {
            if (state.liveFrameBase64 === lastFrame) state.setLiveViewport(snapshot.screenshotBase64, snapshot.url);
          }
        }
      } catch { /* Keep the last available frame until the next sample. */ }
      if (!controller.signal.aborted) timer = window.setTimeout(refresh, 1050);
    };
    void refresh();
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [sessionId, visible, online, stream.connected]);

  const readBox = () => {
    const area = workspace.current;
    const panel = preview.current;
    if (!area || !panel) return null;
    const origin = area.getBoundingClientRect();
    const rect = panel.getBoundingClientRect();
    return { x: rect.left - origin.left, y: rect.top - origin.top, width: rect.width, height: rect.height };
  };
  const beginGesture = (event: PointerEvent<HTMLElement>, mode: Gesture["mode"]) => {
    if (event.button !== 0 || gesture.current) return;
    if (mode === "move" && (!(event.target instanceof Element)
      || !event.target.closest(".arco-card-header, .mini-preview-image")
      || event.target.closest("button"))) return;
    const box = readBox();
    if (!box) return;
    event.stopPropagation();
    event.currentTarget.setPointerCapture(event.pointerId);
    gesture.current = { mode, pointerId: event.pointerId, box, x: event.clientX, y: event.clientY };
  };

  if (!busy || !canvas || suppressed) return null;
  if (dismissed) return <StudioButton className="floating-panel panel-launcher preview-launcher"
    data-canvas-obstacle onClick={() => setDismissed(false)}><Monitor size={15} /> {t("实时预览")}</StudioButton>;
  const hasPicture = (stream.frame || frame) && url && url !== "about:blank";
  return <div ref={preview} className="canvas-run-preview floating-panel" data-canvas-obstacle
    data-positioned={Boolean(placement)}
    style={placement ? { left: placement.x, top: placement.y, right: "auto", width: placement.width, height: placement.height } : undefined}
    onPointerDown={(event) => beginGesture(event, "move")}
    onPointerMove={(event) => {
      const active = gesture.current;
      const area = workspace.current;
      if (!active || !area || active.pointerId !== event.pointerId) return;
      const dx = event.clientX - active.x;
      const dy = event.clientY - active.y;
      const { box } = active;
      setPlacement(active.mode === "move" ? constrain({ ...box, x: box.x + dx, y: box.y + dy }, area)
        : resizeBox(box, active.mode, dx, dy, area));
    }}
    onLostPointerCapture={(event) => {
      if (event.pointerId === gesture.current?.pointerId) gesture.current = null;
    }}>
    <Card size="small" title={<span><Monitor size={14} /> {t("浏览器实况")}</span>}
    extra={<div className="flex items-center gap-0.5">
      <StudioButton className="pip-action" aria-label={t("打开完整浏览器预览")} title={t("打开完整浏览器预览")}
        onClick={() => useWorkflowStore.getState().setCenterView("browser")}><Expand size={13} /></StudioButton>
      <StudioButton className="pip-action" aria-label={t("收起实时预览")} title={t("收起实时预览")} onClick={() => setDismissed(true)}><Minus size={14} /></StudioButton>
    </div>}>
    <div className="mini-preview-image">
      <canvas ref={stream.canvasRef} hidden={!stream.frame} role="img" aria-label={t("运行中的浏览器画面")}
        data-preview-source={stream.frame?.source} />
      {!stream.frame && (hasPicture ? <img src={`data:image/jpeg;base64,${frame}`} alt={t("运行中的浏览器截图")} draggable={false} />
        : <span>{t("等待浏览器画面")}</span>)}
    </div>
    <div className="mini-preview-status">
      <span className="mini-preview-running" role="status">
        <LoaderCircle size={13} aria-hidden="true" />{t("运行中")}<span className="preview-running-dots" aria-hidden="true">...</span>
      </span>
      {hasPicture && <span className="mini-preview-url" data-tooltip={url}>{url.replace(/^https?:\/\//, "")}</span>}
    </div>
  </Card>
    {RESIZE_EDGES.filter((edge) => edge !== "se").map((edge) => <div key={edge} className="preview-resize-handle"
      data-edge={edge} aria-hidden="true" onPointerDown={(event) => beginGesture(event, edge)} />)}
    <StudioButton type="button" className="preview-resize-handle" data-edge="se" aria-label={t("调整浏览器实况大小")}
      title={t("拖动边框缩放，也可使用方向键")} onPointerDown={(event) => beginGesture(event, "se")}
      onKeyDown={(event) => {
        const delta = { ArrowRight: [24, 0], ArrowDown: [0, 24], ArrowLeft: [-24, 0], ArrowUp: [0, -24] }[event.key];
        if (!delta) return;
        event.preventDefault();
        event.stopPropagation();
        const box = readBox();
        const area = workspace.current;
        if (box && area) setPlacement(resizeBox(box, "se", delta[0], delta[1], area));
      }}
    ><Grip size={12} aria-hidden="true" /></StudioButton>
  </div>;
}
