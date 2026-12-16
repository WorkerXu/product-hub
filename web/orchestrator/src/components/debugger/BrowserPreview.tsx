import { StudioButton } from "@/components/ui/StudioButton";
import { Disclosure } from "@/components/ui/Disclosure";
import { useCallback, useEffect, useRef, useState, type ClipboardEvent, type CSSProperties, type FormEvent, type KeyboardEvent, type MouseEvent, type PointerEvent, type WheelEvent } from "react";
import { ArrowLeft, ArrowRight, ArrowUp, Check, Copy, Crosshair, Eye, EyeOff, ListFilter, Globe, House, Loader2, Monitor, MousePointer2, RotateCw, Sparkles, X } from "lucide-react";
import type { BrowserDiscovery, BrowserElement, PickerSelectorStrategy } from "@/protocol/types";
import { isAgentEditing, useWorkflowStore, type ElementPickerOptions } from "@/store/useWorkflowStore";
import { usePreviewStream, type PreviewViewport } from "./usePreviewStream";
import { useI18n, t, translateRuntimeMessage } from "@/i18n";
import { csrfFetch } from "@desktop/csrfClient";

interface Size { width: number; height: number }
interface Point { x: number; y: number }
type ElementStep = "parent" | number;
type PickChoice = "element" | "collection";
type PickConfirmation = { choice: PickChoice; phase: "success" | "return"; message: string };
type PreviewInput = { kind: "key" | "text"; value: string };
type PreviewPointer = ({ action: "move"; gestureId?: string } & Point) | { action: "leave" };
type PreviewRelease = ({ action: "up"; gestureId: string } & Point) | { action: "cancel"; gestureId: string };
type HistoryAction = { action: "back" | "forward" | "home" };
type NavigationState = {
  url: string;
  pageVersion: string | null;
  canGoBack: boolean | null;
  canGoForward: boolean | null;
  supportsPointerDrag?: boolean;
};
type PreviewAction =
  | ({ action: "click" } & Point)
  | ({ action: "down"; gestureId: string } & Point)
  | PreviewRelease
  | ({ action: "scroll"; deltaX: number; deltaY: number } & Point)
  | HistoryAction
  | { action: "keyboard"; inputs: PreviewInput[] }
  | PreviewPointer;
type VersionedPreviewAction = PreviewAction & { sessionId: string; pageVersion?: string; viewport?: PreviewViewport };

const SELECTION_LABEL_HEIGHT = 20;
const SELECTION_LABEL_GAP = 4;
const PICK_CONFIRMATION_MS = 650;
const PREVIEW_INPUT_BATCH_SIZE = 32;
const POINTER_INTERVAL_MS = 32;
const VISIBLE_CHILDREN = 6;
const RETIRED_PREVIEW_HOME_URL = new URL(`${import.meta.env.BASE_URL}preview-home.html`, window.location.origin).href;
const previewSurfaceStyle: CSSProperties = {
  position: "absolute", inset: 0, width: "100%", height: "100%", objectFit: "fill", userSelect: "none",
};
const PREVIEW_KEYS = new Set(["Enter", "Tab", "Escape", "Backspace", "Delete", "Home", "End",
  "ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "PageUp", "PageDown"]);
const EDITING_SHORTCUTS = new Set(["a", "c", "x", "y", "z"]);

function previewKey(event: KeyboardEvent<HTMLTextAreaElement>): string | null {
  if (event.altKey) return null;
  const shortcut = event.ctrlKey || event.metaKey;
  const key = event.key === " " ? "Space" : event.key;
  if (!PREVIEW_KEYS.has(key) && (shortcut ? !EDITING_SHORTCUTS.has(key.toLowerCase()) : !/^[a-z0-9]$/i.test(key) && key !== "Space")) {
    return null;
  }
  const modifiers = [shortcut ? "ControlOrMeta" : "", event.shiftKey ? "Shift" : ""].filter(Boolean);
  return [...modifiers, shortcut && key.length === 1 ? key.toLowerCase() : key].join("+");
}

function getSelectionLabelPosition(box: BrowserElement["boundingBox"], scale: number, source: Size) {
  const frameWidth = source.width * scale;
  const frameHeight = source.height * scale;
  if (!frameWidth || !frameHeight) return null;

  const above = box.y * scale - SELECTION_LABEL_HEIGHT - SELECTION_LABEL_GAP;
  const below = (box.y + box.height) * scale + SELECTION_LABEL_GAP;
  const top = above >= 0 ? above : below;
  if (top < 0 || top + SELECTION_LABEL_HEIGHT > frameHeight) return null;

  const left = Math.max(0, Math.min(box.x * scale, frameWidth - 80));
  return { left, top, height: SELECTION_LABEL_HEIGHT, maxWidth: Math.min(280, frameWidth - left) };
}

function getImagePoint(event: MouseEvent<HTMLElement>, source: Size, clamp = true): Point | null {
  const rect = event.currentTarget.getBoundingClientRect();
  if (!rect.width || !rect.height || !source.width || !source.height) return null;
  const x = (event.clientX - rect.left) * source.width / rect.width;
  const y = (event.clientY - rect.top) * source.height / rect.height;
  if (!clamp) return { x, y };
  return {
    x: Math.min(source.width - 1, Math.max(0, x)),
    y: Math.min(source.height - 1, Math.max(0, y)),
  };
}

function getHighlightStyle(box: BrowserElement["boundingBox"], source: Size): CSSProperties {
  return {
    left: `${box.x / source.width * 100}%`, top: `${box.y / source.height * 100}%`,
    width: `${box.width / source.width * 100}%`, height: `${box.height / source.height * 100}%`,
  };
}

function isPointerAction(action: PreviewAction): action is PreviewPointer {
  return action.action === "move" || action.action === "leave";
}

function isPointerRelease(action: PreviewAction): action is PreviewRelease {
  return action.action === "up" || action.action === "cancel";
}

function ElementHierarchy({ element, navigating, pathLength, onNavigate }: {
  element: BrowserElement;
  navigating: boolean;
  pathLength: number;
  onNavigate: (step: ElementStep | "reset") => void;
}) {
  useI18n();
  const children = element.children ?? [];
  const id = element.attributes?.find(attribute => attribute.name === "id")?.value;
  const disabled = navigating || pathLength >= 64;
  const childRow = ({ tag, id: childId }: (typeof children)[number], index: number) => (
    <li key={index}>
      <StudioButton className="studio-button preview-tree-row" disabled={disabled} onClick={() => onNavigate(index)}>
        <code>&lt;{tag}&gt;{childId && <span>#{childId}</span>}</code>
        {children.length > 1 && <small>{t("第 {index} 个", { index: index + 1 })}</small>}
      </StudioButton>
    </li>
  );
  const current = <li>
    <div className="preview-tree-row preview-tree-current" aria-current="true">
      <code>&lt;{element.tag}&gt;{id && <span>#{id}</span>}</code>
      <small><Check size={12} aria-hidden="true" />{t("当前选中")}</small>
    </div>
    <div className="preview-tree-branch">
      <p className="preview-tree-caption">{children.length ? t("{count} 个直接子元素", { count: children.length }) : t("无子元素")}</p>
      {!!children.length && <ul className="preview-tree-children" aria-label={t("直接子元素")}>
        {children.slice(0, VISIBLE_CHILDREN).map(childRow)}
      </ul>}
      {children.length > VISIBLE_CHILDREN && <Disclosure label={t("其余 {count} 个子元素", { count: children.length - VISIBLE_CHILDREN })}>
        <ul className="preview-tree-children" aria-label={t("其余子元素")}>
          {children.slice(VISIBLE_CHILDREN).map((child, index) => childRow(child, index + VISIBLE_CHILDREN))}
        </ul>
      </Disclosure>}
    </div>
  </li>;
  const parent = element.parent;

  return <section className="preview-hierarchy" aria-label={t("元素层级")} aria-busy={navigating}>
    <div className="preview-inspector-section-heading">
      <h3>{t("元素层级")}</h3>
      {pathLength > 0 && <StudioButton className="studio-button preview-tree-reset" disabled={navigating}
        onClick={() => onNavigate("reset")}>{t("回到点击元素")}</StudioButton>}
    </div>
    <ul className="preview-dom-tree" aria-label={t("DOM 层级")}>
      {parent ? <li>
        <StudioButton className="studio-button preview-tree-row" disabled={disabled} onClick={() => onNavigate("parent")}>
          <code>&lt;{parent.tag}&gt;{parent.id && <span>#{parent.id}</span>}</code>
          <small><ArrowUp size={12} aria-hidden="true" />{t("上一级")}</small>
        </StudioButton>
        <ul className="preview-tree-branch">{current}</ul>
      </li> : current}
    </ul>
  </section>;
}

function isHistoryAction(action: PreviewAction): action is HistoryAction {
  return action.action === "back" || action.action === "forward" || action.action === "home";
}

async function inspectPoint(
  sessionId: string, point: Point, signal: AbortSignal, includeAttributes = false, picker?: ElementPickerOptions | null,
  navigation: ElementStep[] = [], pageVersion?: string | null, viewport?: PreviewViewport,
  discover?: { selector: string; frameChain: string[] },
): Promise<BrowserElement | null> {
  const response = await csrfFetch(`/api/actuator/sessions/${sessionId}/pick-element`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ...point, pageVersion, viewport, includeAttributes, navigation, discover, collection: picker?.collection,
      relativeTo: picker?.relativeTo, relativeStrategy: picker?.relativeStrategy, frameChain: picker?.frameChain }),
    signal,
  });
  if (!response.ok) {
    const result = await response.json();
    if (response.status === 409 && !viewport) await refreshPreviewFrame(sessionId, signal);
    throw new Error(typeof result.detail === "string" ? translateRuntimeMessage(result.detail) : t("元素检查失败"));
  }
  return (await response.json()).element;
}

async function refreshPreviewFrame(sessionId: string, signal?: AbortSignal) {
  const before = useWorkflowStore.getState();
  const response = await csrfFetch("/api/actuator/sessions/" + sessionId + "/screenshot", { cache: "no-store", signal });
  if (!response.ok) return;
  const data = await response.json();
  const state = useWorkflowStore.getState();
  if (!signal?.aborted && state.sessionId === sessionId && state.liveFrameBase64 === before.liveFrameBase64
    && state.livePageVersion === before.livePageVersion) {
    state.setLiveViewport(data.screenshotBase64, data.url || undefined, data.pageVersion);
  }
}

export function BrowserPreview() {
  useI18n();
  const sessionId = useWorkflowStore((s) => s.sessionId);
  const serverOnline = useWorkflowStore((s) => s.actuatorOnline);
  const humanCheckpoint = useWorkflowStore((s) => s.activeHumanCheckpoint);
  const busy = useWorkflowStore((s) => (s.isRunning || isAgentEditing(s)) && !s.activeHumanCheckpoint);
  const pickerActive = useWorkflowStore((s) => s.elementPickerActive);
  const pickerOptions = useWorkflowStore((s) => s.elementPickerOptions);
  const cancelElementPicker = useWorkflowStore((s) => s.cancelElementPicker);
  const frame = useWorkflowStore((s) => s.liveFrameBase64);
  const snapshotUrl = useWorkflowStore((s) => s.livePageUrl);
  const snapshotVersion = useWorkflowStore((s) => s.livePageVersion);
  const stream = usePreviewStream(sessionId, serverOnline);
  const [history, setHistory] = useState<NavigationState | null>(null);
  const [historyPending, setHistoryPending] = useState(false);
  const [ignoredFrame, setIgnoredFrame] = useState<string>();
  const streamedFrame = stream.frame?.pageVersion !== ignoredFrame ? stream.frame : null;
  const pageUrl = streamedFrame?.url ?? snapshotUrl;
  const pageVersion = stream.connected ? streamedFrame?.pageVersion : snapshotVersion;
  const viewport = streamedFrame?.viewport;
  // Existing Chromium history can still contain the removed example page.
  const isBlank = !pageUrl || pageUrl === "about:blank" || pageUrl.split("#", 1)[0] === RETIRED_PREVIEW_HOME_URL;

  const [url, setUrl] = useState("");
  const [opening, setOpening] = useState(false);
  const [preparingPicker, setPreparingPicker] = useState(false);
  const [appliedSelection, setAppliedSelection] = useState<PickConfirmation | null>(null);
  const [strategy, setStrategy] = useState<PickerSelectorStrategy>(pickerOptions?.strategy ?? "css");
  const [error, setError] = useState("");
  const [hoverEnabled, setHoverEnabled] = useState(true);
  const [keyboardFocused, setKeyboardFocused] = useState(false);
  const [hovered, setHovered] = useState<BrowserElement | null>(null);
  const [pinned, setPinned] = useState<BrowserElement | null>(null);
  const [selection, setSelection] = useState<{ point: Point; path: ElementStep[] } | null>(null);
  const [navigating, setNavigating] = useState(false);
  const [copied, setCopied] = useState("");
  const [foundMatches, setFoundMatches] = useState<BrowserDiscovery[] | null>(null);
  const [discoveryKind, setDiscoveryKind] = useState<BrowserDiscovery["kind"]>("element");
  const [discoveryPending, setDiscoveryPending] = useState(false);
  const [discoveryError, setDiscoveryError] = useState("");
  const [showMatchHighlights, setShowMatchHighlights] = useState(true);
  const [stageSize, setStageSize] = useState<Size>({ width: 0, height: 0 });
  const [snapshotSize, setSnapshotSize] = useState<Size>({ width: 0, height: 0 });
  const sourceSize = viewport ?? snapshotSize;
  const stageRef = useRef<HTMLDivElement>(null);
  const inspectorBody = useRef<HTMLDivElement>(null);
  const addressInput = useRef<HTMLInputElement>(null);
  const keyboardInput = useRef<HTMLTextAreaElement>(null);
  const operateButton = useRef<HTMLButtonElement>(null);
  const composing = useRef(false);
  const queuedActions = useRef<VersionedPreviewAction[]>([]);
  const pointerTimer = useRef<number | undefined>(undefined);
  const pendingPointer = useRef<{ action: PreviewPointer; pageVersion: string } | null>(null);
  const activePointer = useRef<{ id: string; pointerId: number; finish: (point?: Point) => void } | null>(null);
  const sendingActions = useRef(false);
  const hoverTimer = useRef<number | null>(null);
  const hoverRequest = useRef<AbortController | null>(null);
  const clickRequest = useRef<AbortController | null>(null);
  const discoveryRequest = useRef<AbortController | null>(null);
  const queuedPoint = useRef<Point | null>(null);
  const lastPoint = useRef<Point | null>(null);
  const scrollTimer = useRef<number | undefined>(undefined);
  const pendingScroll = useRef<(PreviewAction & { action: "scroll"; pageVersion: string }) | null>(null);

  const hasPicture = Boolean((streamedFrame || frame) && !isBlank);
  const inspectEnabled = hoverEnabled || pickerActive;
  const canInspect = hasPicture && Boolean(pageVersion) && inspectEnabled && serverOnline && !busy && !preparingPicker;
  const canOperate = hasPicture && Boolean(pageVersion) && !inspectEnabled && serverOnline && !busy;
  const supportsPointerDrag = history?.supportsPointerDrag === true;
  const element = canInspect ? pinned ?? hovered : null;
  const elementSelector = strategy === "xpath" ? element?.xpathSelector : element?.cssSelector;
  const matchCount = strategy === "xpath" ? element?.xpathMatchCount : element?.matchCount;
  const selector = element && elementSelector ? [...(element.frameChain ?? []), elementSelector].join(" › ") : "";
  const strategyLabel = strategy === "xpath" ? "XPath" : "CSS";
  const scale = sourceSize.width && sourceSize.height
    ? Math.min(stageSize.width / sourceSize.width, stageSize.height / sourceSize.height) : 0;

  useEffect(() => {
    if (!serverOnline || stream.connected) return;
    const controller = new AbortController();
    void refreshPreviewFrame(sessionId, controller.signal).catch(() => undefined);
    return () => controller.abort();
  }, [sessionId, serverOnline, busy, stream.connected]);

  const streamedUrl = streamedFrame?.url;
  const streamedVersion = streamedFrame?.pageVersion;
  useEffect(() => {
    const state = useWorkflowStore.getState();
    if (streamedUrl && streamedVersion && state.sessionId === sessionId
      && (state.livePageUrl !== streamedUrl || state.livePageVersion !== streamedVersion)) {
      state.setLiveViewport(null, streamedUrl, streamedVersion);
    }
  }, [sessionId, streamedUrl, streamedVersion]);

  useEffect(() => {
    if (!serverOnline) return;
    const controller = new AbortController();
    void (async () => {
      const response = await csrfFetch(`/api/actuator/sessions/${sessionId}/preview-navigation`, { signal: controller.signal, cache: "no-store" });
      if (!response.ok) return;
      const next: NavigationState = await response.json();
      if (controller.signal.aborted) return;
      setHistory(next);
      const state = useWorkflowStore.getState();
      if (next.url === "about:blank" && state.sessionId === sessionId && state.livePageVersion !== next.pageVersion) {
        state.setLiveViewport(null, next.url, next.pageVersion);
      }
    })().catch(() => undefined);
    return () => controller.abort();
  }, [serverOnline, sessionId, streamedVersion, snapshotVersion]);

  useEffect(() => {
    if (!serverOnline) return;
    let release: (() => void) | undefined;
    const update = () => {
      if (document.visibilityState !== "visible") {
        release?.();
        release = undefined;
        return;
      }
      if (release) return;
      const prefix = "/api/actuator/sessions/" + sessionId + "/leases/preview-" + crypto.randomUUID();
      let stopped = false;
      let pending: Promise<unknown> | undefined;
      const renew = () => {
        if (stopped || pending) return;
        pending = csrfFetch(prefix, { method: "PUT" }).catch(() => undefined).finally(() => { pending = undefined; });
      };
      renew();
      const timer = window.setInterval(renew, 12000);
      release = () => {
        stopped = true;
        window.clearInterval(timer);
        void (pending ?? Promise.resolve()).then(() =>
          csrfFetch(prefix, { method: "DELETE", keepalive: true })).catch(() => undefined);
      };
    };
    update();
    document.addEventListener("visibilitychange", update);
    return () => {
      document.removeEventListener("visibilitychange", update);
      release?.();
    };
  }, [sessionId, serverOnline]);

  useEffect(() => {
    setUrl(isBlank ? "" : pageUrl);
  }, [pageUrl, isBlank]);

  useEffect(() => {
    if (!humanCheckpoint) return;
    setHoverEnabled(false);
    setHovered(null);
    setPinned(null);
    setSelection(null);
  }, [humanCheckpoint?.checkpointId]);

  useEffect(() => {
    if (pickerActive) {
      setStrategy(pickerOptions?.strategy ?? "css");
      setAppliedSelection(null);
    }
  }, [pickerActive, pickerOptions]);

  useEffect(() => {
    if (appliedSelection?.phase !== "success") return;
    const timer = window.setTimeout(() => setAppliedSelection({ ...appliedSelection, phase: "return" }), PICK_CONFIRMATION_MS);
    return () => window.clearTimeout(timer);
  }, [appliedSelection]);

  useEffect(() => {
    if (!pickerActive || hasPicture || !serverOnline || busy || !pickerOptions?.nodeId) return;
    const controller = new AbortController();
    setPreparingPicker(true);
    setError("");
    void (async () => {
      try {
        const state = useWorkflowStore.getState();
        const response = await csrfFetch(`/api/actuator/sessions/${sessionId}/picker-preview`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ workflow: state.workflow, nodeId: pickerOptions.nodeId, captureScreenshot: !stream.ready.current }),
          signal: controller.signal,
        });
        const data = await response.json();
        if (!response.ok) throw new Error(typeof data.detail === "string" ? translateRuntimeMessage(data.detail) : t("无法打开上游页面，请手动输入网址。"));
        if (!data.url || data.url === "about:blank") throw new Error(t("上游节点未打开可点选的页面。"));
        if (!controller.signal.aborted && data.screenshotBase64) state.setLiveViewport(data.screenshotBase64, data.url, data.pageVersion);
      } catch (cause) {
        if (!controller.signal.aborted) setError(cause instanceof Error ? translateRuntimeMessage(cause.message) : t("无法打开上游页面。"));
      } finally {
        if (!controller.signal.aborted) setPreparingPicker(false);
      }
    })();
    return () => {
      controller.abort();
      setPreparingPicker(false);
    };
  }, [pickerActive, pickerOptions, hasPicture, serverOnline, sessionId, busy, stream.ready]);

  useEffect(() => {
    if (!stageRef.current) return;
    const resize = new ResizeObserver(([entry]) => {
      const { width, height } = entry.contentRect;
      setStageSize({ width, height });
    });
    resize.observe(stageRef.current);
    return () => resize.disconnect();
  }, []);

  const cancelHover = useCallback(() => {
    if (hoverTimer.current !== null) window.clearTimeout(hoverTimer.current);
    hoverTimer.current = null;
    hoverRequest.current?.abort();
    hoverRequest.current = null;
    queuedPoint.current = null;
    lastPoint.current = null;
  }, []);

  useEffect(() => {
    setHovered(null);
    setPinned(null);
    setSelection(null);
    setNavigating(false);
    setCopied("");
    setAppliedSelection(null);
    return () => {
      cancelHover();
      clickRequest.current?.abort();
      clickRequest.current = null;
    };
  }, [pageVersion, viewport?.width, viewport?.height, viewport?.scrollX, viewport?.scrollY, canInspect, cancelHover]);

  const clearPointerRelay = useCallback(() => {
    window.clearTimeout(pointerTimer.current);
    pointerTimer.current = undefined;
    pendingPointer.current = null;
  }, []);

  useEffect(() => () => {
    window.clearTimeout(scrollTimer.current);
    scrollTimer.current = undefined;
    pendingScroll.current = null;
    clearPointerRelay();
    queuedActions.current = queuedActions.current.filter(isPointerRelease);
  }, [clearPointerRelay, sessionId]);

  useEffect(() => {
    const cancel = () => activePointer.current?.finish();
    window.addEventListener("blur", cancel);
    window.addEventListener("pagehide", cancel);
    return () => {
      window.removeEventListener("blur", cancel);
      window.removeEventListener("pagehide", cancel);
      cancel();
    };
  }, [sessionId, pageVersion, canOperate]);

  useEffect(() => {
    setFoundMatches(null);
    setDiscoveryKind("element");
    setDiscoveryError("");
    setDiscoveryPending(false);
    setShowMatchHighlights(true);
    return () => {
      discoveryRequest.current?.abort();
      discoveryRequest.current = null;
    };
  }, [pinned]);

  const queueInspection = () => {
    if (hoverTimer.current !== null || hoverRequest.current) return;
    hoverTimer.current = window.setTimeout(async () => {
      hoverTimer.current = null;
      const point = queuedPoint.current;
      queuedPoint.current = null;
      if (!point) return;
      const request = new AbortController();
      hoverRequest.current = request;
      try {
        const hit = await inspectPoint(sessionId, point, request.signal, false, null, [], pageVersion, viewport);
        if (hoverRequest.current === request) setHovered(hit);
      } catch {
        if (hoverRequest.current === request) setHovered(null);
      } finally {
        if (hoverRequest.current === request) {
          hoverRequest.current = null;
          if (queuedPoint.current) queueInspection();
        }
      }
    }, 65);
  };

  const onPointerMove = (event: PointerEvent<HTMLDivElement>) => {
    if (busy || !serverOnline || !pageVersion || event.pointerType === "touch") return;
    const active = activePointer.current;
    if (active && active.pointerId !== event.pointerId) return;
    const point = getImagePoint(event, sourceSize, !active);
    if (point) relayPointer({ action: "move", gestureId: active?.id, ...point });
    if (!canInspect || pinned || clickRequest.current) return;
    if (!point || (lastPoint.current && Math.hypot(point.x - lastPoint.current.x, point.y - lastPoint.current.y) < 2)) return;
    lastPoint.current = point;
    queuedPoint.current = point;
    queueInspection();
  };

  const onPointerDown = (event: PointerEvent<HTMLDivElement>) => {
    if (!canOperate || !supportsPointerDrag || !pageVersion || !event.isPrimary || event.button !== 0
      || event.pointerType === "touch" || activePointer.current) return;
    const point = getImagePoint(event, sourceSize);
    if (!point) return;
    const target = event.currentTarget;
    const pointerId = event.pointerId;
    const id = crypto.randomUUID();
    event.preventDefault();
    target.setPointerCapture(pointerId);
    keyboardInput.current?.focus({ preventScroll: true });
    clearPointerRelay();
    activePointer.current = {
      id, pointerId,
      finish: (end) => {
        activePointer.current = null;
        const pending = pendingPointer.current;
        clearPointerRelay();
        if (end && pending) void performAction(pending.action, pending.pageVersion);
        if (target.hasPointerCapture(pointerId)) target.releasePointerCapture(pointerId);
        void performAction(end ? { action: "up", gestureId: id, ...end } : { action: "cancel", gestureId: id }, pageVersion);
      },
    };
    void performAction({ action: "down", gestureId: id, ...point }, pageVersion);
  };

  const onPointerEnd = (event: PointerEvent<HTMLDivElement>) => {
    const active = activePointer.current;
    if (!active || event.pointerId !== active.pointerId) return;
    const point = event.type === "pointerup" ? getImagePoint(event, sourceSize, false) : null;
    active.finish(point ?? undefined);
  };

  const selectPoint = async (event: MouseEvent<HTMLDivElement>) => {
    if (busy || !serverOnline || clickRequest.current) return;
    const point = getImagePoint(event, sourceSize);
    if (!point) return;
    if (!inspectEnabled) {
      if (supportsPointerDrag && (!(event.nativeEvent instanceof window.PointerEvent)
        || event.nativeEvent.pointerType !== "touch")) return;
      keyboardInput.current?.focus({ preventScroll: true });
      await performAction({ action: "click", ...point });
      return;
    }
    if (!canInspect) return;
    cancelHover();
    setAppliedSelection(null);
    const request = new AbortController();
    clickRequest.current = request;
    setError("");
    try {
      const hit = await inspectPoint(sessionId, point, request.signal, true, pickerOptions, [], pageVersion, viewport);
      if (clickRequest.current !== request) return;
      if (!hit?.cssSelector) {
        setHovered(null);
        setPinned(null);
        setSelection(null);
        return;
      }
      setHovered(null);
      const same = !pickerActive && pinned?.cssSelector === hit.cssSelector
        && (pinned?.frameChain ?? []).join("|") === (hit.frameChain ?? []).join("|");
      setPinned(same ? null : hit);
      setSelection(same ? null : { point, path: [] });
    } catch (err) {
      if (!request.signal.aborted) setError(err instanceof Error ? translateRuntimeMessage(err.message) : t("元素检查失败"));
    } finally {
      if (clickRequest.current === request) clickRequest.current = null;
    }
  };

  const moveSelection = async (step: ElementStep | "reset") => {
    if (!selection || clickRequest.current) return;
    const path = step === "reset" ? [] : [...selection.path, step];
    if (path.length > 64) return;
    const request = new AbortController();
    clickRequest.current = request;
    setNavigating(true);
    setError("");
    try {
      const hit = await inspectPoint(sessionId, selection.point, request.signal, true, pickerOptions, path, pageVersion, viewport);
      if (clickRequest.current !== request) return;
      if (!hit) { setError(t("这个元素已变化，请重新点选。")); return; }
      setPinned(hit);
      setSelection({ point: selection.point, path });
    } catch (cause) {
      if (!request.signal.aborted) setError(cause instanceof Error ? translateRuntimeMessage(cause.message) : t("无法切换元素"));
    } finally {
      if (clickRequest.current === request) {
        clickRequest.current = null;
        setNavigating(false);
      }
    }
  };

  const discoverMatches = async () => {
    if (!pinned || !selection || !canInspect || navigating || discoveryRequest.current) return;
    const request = new AbortController();
    discoveryRequest.current = request;
    setDiscoveryError("");
    setDiscoveryPending(true);
    inspectorBody.current?.scrollTo({ top: 0 });
    try {
      const hit = await inspectPoint(sessionId, selection.point, request.signal, false, null, selection.path, pageVersion, viewport,
        { selector: pinned.cssSelector, frameChain: pinned.frameChain ?? [] });
      if (discoveryRequest.current !== request) return;
      if (!hit?.discovery) throw new Error(t("Actuator 暂未返回智能发现结果。"));
      setFoundMatches(hit.discovery);
      setShowMatchHighlights(true);
    } catch (cause) {
      if (!request.signal.aborted) setDiscoveryError(cause instanceof Error ? translateRuntimeMessage(cause.message) : t("查找同类元素失败。"));
    } finally {
      if (discoveryRequest.current === request) {
        discoveryRequest.current = null;
        setDiscoveryPending(false);
      }
    }
  };

  const useSelection = (choice: PickChoice) => {
    if (!pinned || navigating || appliedSelection) return;
    const picker = useWorkflowStore.getState().onElementPicked;
    if (!picker) return;
    const message = picker(pinned, choice, strategy);
    if (message) setError(translateRuntimeMessage(message));
    else {
      setError("");
      setAppliedSelection({
        choice,
        phase: "success",
        message: choice === "collection" && pinned.collection
          ? t("已将 {count} 个列表项填入节点", { count: pinned.collection.count }) : t("已将元素选择器填入节点"),
      });
      setHoverEnabled(true);
      cancelElementPicker();
    }
  };

  const performAction = async (action: PreviewAction, expectedVersion?: string) => {
    const state = useWorkflowStore.getState();
    const displayed = stream.displayed.current;
    const release = isPointerRelease(action);
    const version = release ? expectedVersion
      : isHistoryAction(action) ? streamedVersion ?? history?.pageVersion ?? state.livePageVersion ?? undefined
      : stream.ready.current ? displayed?.pageVersion : state.livePageVersion ?? undefined;
    const blocked = (state.isRunning || isAgentEditing(state)) && !state.activeHumanCheckpoint;
    if (!release && (state.sessionId !== sessionId || (!version && action.action !== "home")
      || (expectedVersion && expectedVersion !== version) || blocked || !state.actuatorOnline)) return;
    const last = queuedActions.current.at(-1);
    const sameTarget = last?.sessionId === sessionId && last.pageVersion === version;
    if (sameTarget && isPointerAction(action) && isPointerAction(last)) {
      queuedActions.current[queuedActions.current.length - 1] = { ...action, sessionId, pageVersion: version };
    } else if (sameTarget && action.action === "keyboard" && last.action === "keyboard"
      && last.inputs.length + action.inputs.length <= PREVIEW_INPUT_BATCH_SIZE) {
      last.inputs.push(...action.inputs);
    } else if (sameTarget && action.action === "scroll" && last.action === "scroll"
      && Math.hypot(last.x - action.x, last.y - action.y) <= 16) {
      last.deltaX += action.deltaX;
      last.deltaY += action.deltaY;
    } else {
      queuedActions.current.push({ ...action, sessionId, pageVersion: isHistoryAction(action) ? undefined : version,
        viewport: displayed?.viewport });
    }
    if (!isPointerAction(action) && action.action !== "cancel") setError("");
    if (sendingActions.current) return;
    sendingActions.current = true;
    try {
      while (queuedActions.current.length) {
        const next = queuedActions.current.shift();
        if (!next) break;
        const { sessionId: target, ...payload } = next;
        const current = useWorkflowStore.getState();
        const releasing = isPointerRelease(next);
        const sameSession = current.sessionId === target;
        const currentBlocked = (current.isRunning || isAgentEditing(current)) && !current.activeHumanCheckpoint;
        if (!releasing && (!sameSession || currentBlocked || !current.actuatorOnline)) continue;
        const captureScreenshot = next.action !== "cancel" && sameSession && !stream.ready.current;
        try {
          const response = await csrfFetch(`/api/actuator/sessions/${target}/preview-action`, {
            method: "POST", headers: { "Content-Type": "application/json" },
            keepalive: releasing, body: JSON.stringify({ ...payload, captureScreenshot }),
          });
          const result = await response.json();
          if (useWorkflowStore.getState().sessionId !== target) continue;
          if (!response.ok) {
            if (response.status === 409 && captureScreenshot && !isPointerAction(next)) await refreshPreviewFrame(target);
            throw new Error(typeof result.detail === "string" ? translateRuntimeMessage(result.detail) : t("网页操作失败。"));
          }
          if (isHistoryAction(next)) {
            const activeFrame = stream.displayed.current?.pageVersion;
            if (activeFrame !== result.pageVersion) setIgnoredFrame(activeFrame);
            setHistory(result);
            state.setLiveViewport(result.screenshotBase64 ?? null, result.url, result.pageVersion);
          } else if (result.screenshotBase64) state.setLiveViewport(result.screenshotBase64, result.url, result.pageVersion);
        } catch (error) {
          if (!isPointerAction(next) && next.action !== "cancel" && useWorkflowStore.getState().sessionId === target) {
            setError(error instanceof Error ? translateRuntimeMessage(error.message) : t("网页操作失败。"));
          }
        }
      }
    } finally {
      sendingActions.current = false;
    }
  };

  const navigateHistory = async (action: HistoryAction) => {
    setHistoryPending(true);
    try {
      if (action.action !== "home" || pageUrl || history?.url) await performAction(action);
      if (action.action === "home") {
        setUrl("");
        addressInput.current?.focus({ preventScroll: true });
      }
    } finally {
      setHistoryPending(false);
    }
  };

  const relayPointer = (action: PreviewPointer) => {
    if (!pageVersion) return;
    if (action.action === "leave") {
      clearPointerRelay();
      void performAction(action, pageVersion);
      return;
    }
    pendingPointer.current = { action, pageVersion };
    if (pointerTimer.current !== undefined) return;
    const flush = () => {
      pointerTimer.current = undefined;
      const pending = pendingPointer.current;
      pendingPointer.current = null;
      if (!pending) return;
      void performAction(pending.action, pending.pageVersion);
      pointerTimer.current = window.setTimeout(flush, POINTER_INTERVAL_MS);
    };
    flush();
  };

  const sendInput = (kind: PreviewInput["kind"], value: string) => {
    if (value) void performAction({ action: "keyboard", inputs: [{ kind, value }] });
  };

  const onKeyboardDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (composing.current || event.nativeEvent.isComposing || event.key === "Process") return;
    const key = previewKey(event);
    if (!key) return;
    event.preventDefault();
    sendInput("key", key);
    if (key === "Escape") operateButton.current?.focus();
  };

  const flushInput = (input: HTMLTextAreaElement) => {
    if (composing.current || !input.isConnected || !input.value) return;
    const text = input.value;
    input.value = "";
    sendInput("text", text);
  };

  const onPaste = (event: ClipboardEvent<HTMLTextAreaElement>) => {
    event.preventDefault();
    sendInput("text", event.clipboardData.getData("text/plain"));
  };

  const onScrollPreview = (event: WheelEvent<HTMLDivElement>) => {
    const point = getImagePoint(event, sourceSize);
    if (!point || busy || !serverOnline || !pageVersion) return;
    const multiplier = event.deltaMode === 1 ? 32 : event.deltaMode === 2 ? sourceSize.height : 1;
    const delta = pendingScroll.current;
    pendingScroll.current = { action: "scroll", ...point, pageVersion,
      deltaX: event.deltaX * multiplier + (delta?.pageVersion === pageVersion ? delta.deltaX : 0),
      deltaY: event.deltaY * multiplier + (delta?.pageVersion === pageVersion ? delta.deltaY : 0) };
    if (scrollTimer.current !== undefined) return;
    const flush = () => {
      scrollTimer.current = undefined;
      const pending = pendingScroll.current;
      pendingScroll.current = null;
      if (!pending) return;
      void performAction(pending, pending.pageVersion);
      scrollTimer.current = window.setTimeout(flush, 16);
    };
    flush();
  };

  const loadPreview = async (navigate: boolean) => {
    const state = useWorkflowStore.getState();
    const address = url.trim();
    const inHumanCheckpoint = Boolean(state.activeHumanCheckpoint);
    const blocked = (state.isRunning || isAgentEditing(state)) && !inHumanCheckpoint;
    if (preparingPicker || blocked || !state.actuatorOnline || (navigate && !address)) return;
    const target = /^[a-z][a-z0-9+.-]*:/i.test(address) ? address : `https://${address}`;
    if (!inHumanCheckpoint) state.setIsRunning(true);
    setOpening(true);
    setError("");
    try {
      const prefix = `/api/actuator/sessions/${sessionId}`;
      const streaming = navigate && stream.ready.current;
      const usePreviewNav = navigate && (streaming || inHumanCheckpoint);
      const response = navigate ? await csrfFetch(`${prefix}/${usePreviewNav ? "preview-navigate" : "recon"}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url: target, settleMs: 450 }),
      }) : await csrfFetch(`${prefix}/screenshot`, { cache: "no-store" });
      const data = await response.json();
      if (!response.ok) throw new Error(typeof data.detail === "string" ? translateRuntimeMessage(data.detail) : t("浏览器预览更新失败（HTTP {status}）", { status: response.status }));
      if (streaming) return;
      if (usePreviewNav) {
        await refreshPreviewFrame(sessionId);
        return;
      }
      if (!data.screenshotBase64) {
        if (!navigate) state.setLiveViewport(null);
        throw new Error(navigate ? t("浏览器暂未返回画面") : t("浏览器现场已回收，可以通过地址栏重新打开页面。"));
      }
      state.setLiveViewport(data.screenshotBase64, data.dom?.url ?? data.url ?? target, data.pageVersion);
    } catch (err) {
      setError(err instanceof Error ? translateRuntimeMessage(err.message) : t("浏览器预览更新失败"));
    } finally {
      setOpening(false);
      if (!inHumanCheckpoint) state.setIsRunning(false);
    }
  };

  const copyLocator = async (rawSelector: string, frameChain: string[] | undefined, key: string) => {
    const value = frameChain?.length ? JSON.stringify({ strategy, selector: rawSelector, frameChain }, null, 2) : rawSelector;
    try {
      await navigator.clipboard.writeText(value);
      setCopied(key);
    } catch {
      setError(t("复制失败，可选中选择器手动复制。"));
    }
  };

  const copySelector = () => {
    if (element && elementSelector) void copyLocator(elementSelector, element.frameChain, selector);
  };

  const openUrl = (event: FormEvent) => {
    event.preventDefault();
    void loadPreview(true);
  };

  const box = element?.boundingBox;
  const elementSize = box ? `${Math.round(box.width)} × ${Math.round(box.height)} px` : "";
  const labelPosition = box ? getSelectionLabelPosition(box, scale, sourceSize) : null;
  const attributes = pinned?.attributes ?? [];
  const collection = (pickerActive || appliedSelection) && element === pinned ? pinned?.collection : null;
  const collectionSelector = strategy === "xpath" ? collection?.xpathSelector : collection?.selector;
  const group = collectionSelector ? collection : null;
  const canDiscover = !pickerActive && !appliedSelection && element === pinned;
  const discovery = canDiscover ? foundMatches?.find(match => match.kind === discoveryKind) ?? foundMatches?.[0] : undefined;
  const showDiscoveryResults = canDiscover && (!!discovery || !!discoveryError || foundMatches?.length === 0);
  const discoverySelector = strategy === "xpath" ? discovery?.xpathSelector : discovery?.selector;
  const discoverySamples = discovery?.samples.slice(0, 3) ?? [];
  const discoveryCopyKey = discovery ? `${discovery.kind}/${strategy}/${discoverySelector}` : "";
  const highlightedGroup = group ?? (showMatchHighlights && discoverySelector ? discovery : undefined);

  const selectorModes = <div className="preview-selector-modes" role="group" aria-label={t("选择器类型")}>
    <StudioButton type="button" className="studio-button" aria-pressed={strategy === "css"}
      onClick={() => { setStrategy("css"); setError(""); }}>CSS</StudioButton>
    <StudioButton type="button" className="studio-button" aria-pressed={strategy === "xpath"}
      onClick={() => { setStrategy("xpath"); setError(""); }}>XPath</StudioButton>
  </div>;
  const returnToFlow = () => useWorkflowStore.getState().setCenterView("flow");
  const clearSelection = () => {
    clickRequest.current?.abort();
    clickRequest.current = null;
    setNavigating(false);
    setSelection(null);
    setPinned(null);
    setHovered(null);
    setAppliedSelection(null);
  };
  const selectionButton = (choice: PickChoice, label: string) => {
    if (appliedSelection && appliedSelection.choice !== choice) return null;
    const phase = appliedSelection?.phase;
    const primary = phase === "return" || (!phase && (!group || choice === "collection"));
    return <StudioButton className={`studio-button preview-pick-button${primary ? " primary-button" : ""}`}
      data-phase={phase} disabled={navigating || (!phase && !elementSelector)} aria-disabled={phase === "success" || undefined}
      onClick={() => {
        if (phase === "return") returnToFlow();
        else if (!phase) useSelection(choice);
      }}>
      <span key={phase ?? "pick"}>
        {phase === "success" ? <><Check size={15} aria-hidden="true" /> {t("选取成功")}</>
          : phase === "return" ? <><ArrowLeft size={15} aria-hidden="true" /> {t("回到流程画布")}</>
            : label}
      </span>
    </StudioButton>;
  };

  const historyDisabled = busy || !serverOnline || pickerActive || historyPending;

  return (
    <section className="browser-preview" aria-label={t("浏览器预览区域")}>
      <form className="preview-toolbar" onSubmit={openUrl}>
        <StudioButton type="button" className="studio-icon-button" aria-label={t("网页后退")} title={t("网页后退")}
          disabled={historyDisabled || !(history?.canGoBack ?? hasPicture)} onClick={() => void navigateHistory({ action: "back" })}><ArrowLeft size={15} /></StudioButton>
        <StudioButton type="button" className="studio-icon-button" aria-label={t("网页前进")} title={t("网页前进")}
          disabled={historyDisabled || !(history?.canGoForward ?? hasPicture)} onClick={() => void navigateHistory({ action: "forward" })}><ArrowRight size={15} /></StudioButton>
        <StudioButton type="button" className="studio-icon-button" aria-label={t("刷新画面")} title={t("刷新当前页面的截图")}
          disabled={busy || !serverOnline || !hasPicture} onClick={() => void loadPreview(false)}><RotateCw size={15} /></StudioButton>
        <StudioButton type="button" className="studio-icon-button" aria-label={t("主页")} title={t("主页")}
          disabled={historyDisabled} onClick={() => void navigateHistory({ action: "home" })}><House size={15} /></StudioButton>
        <label className="preview-address">
          <Globe size={15} aria-hidden="true" />
          <input ref={addressInput} aria-label={t("预览网址")} placeholder={t("输入要调试的网址")} value={url}
            onChange={(event) => setUrl(event.target.value)} inputMode="url" autoCapitalize="none" spellCheck={false} />
        </label>
        <StudioButton type="submit" className="studio-button preview-go" aria-label={t("打开网页")}
          disabled={busy || preparingPicker || !serverOnline || !url.trim()}>
          {opening ? <Loader2 size={15} className="animate-spin" /> : <ArrowRight size={15} />}
          <span>{t("打开")}</span>
        </StudioButton>
        <StudioButton type="button" className="studio-button preview-inspect" aria-label={t("检查元素")}
          title={t("悬停显示元素选择器")} aria-pressed={inspectEnabled} disabled={pickerActive}
          onClick={() => { setHoverEnabled(true); setKeyboardFocused(false); }}>
          <Crosshair size={15} /><span>{t("检查元素")}</span>
        </StudioButton>
        <StudioButton ref={operateButton} type="button" className="studio-button preview-inspect" aria-label={t("操作网页")}
          title={t("点击、滚动或在网页中输入")} aria-pressed={!inspectEnabled} disabled={pickerActive}
          onClick={() => setHoverEnabled(false)}><MousePointer2 size={15} /><span>{t("操作网页")}</span></StudioButton>
      </form>
      {error && <div role="alert" className="preview-alert text-rose-300">{error}</div>}
      {pickerActive && <div className="preview-picker-note">
        {preparingPicker ? <Loader2 size={14} className="animate-spin" /> : <Crosshair size={14} />}
        <span role="status">{preparingPicker ? t("正在打开上游页面")
          : (pickerOptions?.label ? translateRuntimeMessage(pickerOptions.label) : "") || t("点选网页元素，确认后填回节点")}</span>
        {selectorModes}
        <StudioButton type="button" className="studio-button" onClick={returnToFlow}>
          {t("取消点选")}
        </StudioButton>
      </div>}
      <span className="sr-only" role="status">{appliedSelection?.message}</span>
      <div className="preview-content">
      <div className="preview-stage" ref={stageRef}>
          <div className="preview-frame" data-inspecting={canInspect} hidden={!hasPicture}
            style={{ width: sourceSize.width * scale, height: sourceSize.height * scale }}
            onPointerDown={onPointerDown}
            onPointerMove={onPointerMove}
            onPointerUp={onPointerEnd}
            onPointerCancel={onPointerEnd}
            onLostPointerCapture={onPointerEnd}
            onWheel={onScrollPreview}
            onPointerLeave={() => {
              cancelHover();
              setHovered(null);
              if (!activePointer.current) relayPointer({ action: "leave" });
            }}
            onClick={(event) => void selectPoint(event)}>
            <canvas ref={stream.canvasRef} hidden={!streamedFrame} role="img" aria-label={t("浏览器实时画面")} style={previewSurfaceStyle}
              data-preview-source={streamedFrame?.source} />
            {!streamedFrame && frame && <img src={`data:image/jpeg;base64,${frame}`} alt={t("浏览器预览截图")} draggable={false} style={previewSurfaceStyle}
              onLoad={(event) => setSnapshotSize({
                width: event.currentTarget.naturalWidth, height: event.currentTarget.naturalHeight,
              })} />}
            {!inspectEnabled && serverOnline && <textarea ref={keyboardInput} className="preview-keyboard-input"
              aria-label={t("网页键盘输入")} aria-describedby="preview-keyboard-help" autoComplete="off" spellCheck={false}
              onFocus={() => setKeyboardFocused(true)}
              onBlur={() => { setKeyboardFocused(false); composing.current = false; }}
              onKeyDown={onKeyboardDown} onPaste={onPaste}
              onInput={(event) => {
                if (!(event.nativeEvent as InputEvent).isComposing) flushInput(event.currentTarget);
              }}
              onCompositionStart={() => { composing.current = true; }}
              onCompositionEnd={(event) => {
                composing.current = false;
                flushInput(event.currentTarget);
              }} />}
            {sourceSize.width > 0 && sourceSize.height > 0 && highlightedGroup?.boxes.map((bounds, index) => (
              <div key={index} className="preview-collection-highlight" aria-hidden="true"
                style={getHighlightStyle(bounds, sourceSize)} />
            ))}
            {element && box && sourceSize.width > 0 && sourceSize.height > 0 && (
              <>
                <div className="preview-highlight" aria-hidden="true"
                  style={getHighlightStyle(box, sourceSize)} />
                {!pinned && labelPosition && <span className="preview-selection-label" aria-hidden="true"
                  style={labelPosition}>{elementSelector}</span>}
              </>
            )}
          </div>
        {!hasPicture && (
          <div className="preview-empty">
            <span className="node-symbol"><Monitor size={26} /></span>
            <strong>{preparingPicker ? t("正在载入点选页面") : serverOnline ? t("打开网页开始预览") : t("Actuator 未连接")}</strong>
            {serverOnline && !preparingPicker && <p>{isBlank
              ? t("输入网址，或运行当前工作流。") : t("可在地址栏重新打开上次的网页。")}</p>}
          </div>
        )}
      </div>
        {element && pinned && (
          <aside className="preview-attributes" aria-label={t("元素属性")}>
            <header className="preview-attributes-heading">
              <span className="preview-inspector-icon"><Crosshair size={16} aria-hidden="true" /></span>
              <div className="preview-inspector-identity">
                <h2>{t("检查元素")}</h2>
                <div><code>&lt;{pinned.tag}&gt;</code><span>{elementSize}</span></div>
              </div>
              <StudioButton type="button" className="studio-icon-button" aria-label={t("关闭元素属性")}
                onClick={clearSelection}><X size={16} /></StudioButton>
            </header>
            {canDiscover && <div className="preview-inspector-tools">
              <StudioButton type="button" className="studio-button primary-button preview-discover-trigger"
                disabled={discoveryPending || navigating}
                aria-controls={showDiscoveryResults ? "preview-discovery-results" : undefined}
                aria-busy={discoveryPending} onClick={() => void discoverMatches()}>
                {discoveryPending ? <Loader2 size={15} className="animate-spin" /> : <Sparkles size={15} />}
                <span>{discoveryPending ? t("正在查找") : t("智能发现")}</span>
              </StudioButton>
              {selectorModes}
            </div>}
            <div className="preview-attributes-body" ref={inspectorBody}>
              {showDiscoveryResults &&
                <section className="preview-discovery" id="preview-discovery-results" aria-label={t("智能发现结果")}>
                  {discoveryError && <p className="preview-discovery-error" role="alert">{discoveryError}</p>}
                  {foundMatches?.length === 0 && !discoveryError && <p className="preview-discovery-empty" role="status">
                    <ListFilter size={15} aria-hidden="true" />{t("附近没有发现结构相同的元素。")}
                  </p>}
                  {discovery && <div className="preview-discovery-result">
                    {(foundMatches?.length ?? 0) > 1 && <div className="preview-discovery-tabs" role="group" aria-label={t("发现的匹配组")}>
                      {foundMatches?.map(match => <StudioButton type="button" key={match.kind} className="studio-button"
                        aria-pressed={discovery.kind === match.kind} onClick={() => setDiscoveryKind(match.kind)}>
                        {match.kind === "element" ? t("同类元素") : t("所属列表项")}
                      </StudioButton>)}
                    </div>}
                    <div className="preview-discovery-actions">
                      <div>
                        <strong role="status">
                          {discovery.kind === "element"
                            ? t("匹配 {count} 个同类元素", { count: discovery.count })
                            : t("匹配 {count} 个列表项", { count: discovery.count })}
                        </strong>
                        {discovery.count !== discovery.boxes.length && <small>{t("当前画面可高亮 {count} 个", { count: discovery.boxes.length })}</small>}
                      </div>
                      <StudioButton type="button" className="studio-icon-button preview-highlight-toggle"
                        disabled={!discoverySelector || !discovery.boxes.length}
                        aria-pressed={showMatchHighlights} aria-label={showMatchHighlights ? t("隐藏匹配高亮") : t("显示匹配高亮")}
                        onClick={() => setShowMatchHighlights(value => !value)}>
                        {showMatchHighlights ? <Eye size={15} /> : <EyeOff size={15} />}
                      </StudioButton>
                      <StudioButton type="button" className="studio-icon-button" disabled={!discoverySelector}
                        aria-label={t("复制匹配选择器")} title={copied === discoveryCopyKey ? t("已复制") : t("复制匹配选择器")}
                        onClick={() => discoverySelector && void copyLocator(discoverySelector, pinned.frameChain, discoveryCopyKey)}>
                        {copied === discoveryCopyKey ? <Check size={15} /> : <Copy size={15} />}
                      </StudioButton>
                    </div>
                    <code className="preview-summary-selector">{discoverySelector || t("这组元素暂未生成 {strategy} 选择器", { strategy: strategyLabel })}</code>
                    {!!discoverySamples.length && <Disclosure defaultOpen label={t("匹配样本")} className="preview-discovery-samples">
                      <ul aria-label={t("匹配样本")}>
                        {discoverySamples.map((sample, index) => <li key={index} data-tooltip={sample}>{sample}</li>)}
                      </ul>
                      {discovery.count > discoverySamples.length && <p className="preview-samples-omitted">
                        {t("其余 {count} 个匹配已省略", { count: discovery.count - discoverySamples.length })}
                      </p>}
                    </Disclosure>}
                  </div>}
                </section>}
              {group && <section className="preview-collection" aria-label={t("同类列表项")}>
                <h3><ListFilter size={14} aria-hidden="true" />{t("发现 {count} 个同类列表项", { count: group.count })}</h3>
                <code className="preview-summary-selector">{collectionSelector}</code>
                {!!group.samples.length && <ul>{group.samples.map((sample, index) => <li key={index}>{sample}</li>)}</ul>}
              </section>}
              <section className="preview-element-summary" aria-label={t("选中元素概览")}>
                <div className="preview-inspector-section-heading">
                  <h3>{t("{strategy} 选择器", { strategy: strategyLabel })}</h3>
                  <span>{matchCount == null ? "" : t("匹配 {count} 个", { count: matchCount })}</span>
                </div>
                <div className="preview-selector-field">
                  <code className="preview-summary-selector">{selector || t("未返回 {strategy} 选择器", { strategy: strategyLabel })}</code>
                  <StudioButton className="studio-icon-button" title={copied === selector ? t("已复制") : t("复制选择器")}
                    aria-label={t("复制详情中的选择器")} disabled={!elementSelector} onClick={copySelector}>
                    {copied === selector ? <Check size={15} /> : <Copy size={15} />}
                  </StudioButton>
                </div>
                {(element.text || element.role) && <dl className="preview-summary-text">
                  {element.text && <div><dt>{t("元素文本")}</dt><dd>{element.text}</dd></div>}
                  {element.role && <div><dt>{t("角色")}</dt><dd><code>{element.role}</code></dd></div>}
                </dl>}
              </section>
              <ElementHierarchy element={pinned} navigating={navigating}
                pathLength={selection?.path.length ?? 0} onNavigate={moveSelection} />
              <Disclosure defaultOpen label={t("HTML 属性 · {count}", { count: attributes.length })} className="preview-attributes-section">
                {attributes.length ? <dl className="preview-attribute-list">
                  {attributes.map(({ name, value }) => (
                    <div key={name}>
                      <dt><code>{name}</code></dt>
                      <dd><code>{value === "" ? '""' : value}</code></dd>
                    </div>
                  ))}
                </dl> : <p className="preview-no-attributes">{t("此元素没有 HTML 属性。")}</p>}
                {pinned.href && <div className="preview-resolved-link">
                  <span>{pinned.tag === "a" ? t("完整链接") : t("所在链接")}</span>
                  <code>{pinned.href}</code>
                </div>}
              </Disclosure>
            </div>
            {(pickerActive || appliedSelection) && <div className="preview-selection-actions">
              {group && selectionButton("collection", t("选取 {count} 个同类项", { count: group.count }))}
              {selectionButton("element", group ? t("只使用当前元素") : t("使用此元素"))}
            </div>}
          </aside>
        )}
      </div>
      <div className="preview-readout">
        {element ? (
          <>
            <div className="preview-element">
              <div className="preview-element-selector">
                <span className="preview-tag">&lt;{element.tag}&gt;</span>
                <code data-tooltip={selector}>{selector || t("未返回 {strategy} 选择器", { strategy: strategyLabel })}</code>
              </div>
              <div className="preview-element-detail">
                {matchCount != null && <span>{t("{count} 匹配", { count: matchCount })}</span>}
                <span>{elementSize}</span>
                {element.role && <span>{element.role}</span>}
                {element.text && <span className="truncate" data-tooltip={element.text}>{element.text}</span>}
              </div>
            </div>
            <StudioButton type="button" className="studio-icon-button" title={t("复制选择器")} aria-label={t("复制选择器")}
              disabled={!elementSelector} onClick={() => void copySelector()}>{copied === selector ? <Check size={16} /> : <Copy size={15} />}</StudioButton>
            {pinned && <StudioButton type="button" className="studio-icon-button" title={t("取消固定")} aria-label={t("取消固定")}
              onClick={clearSelection}><X size={15} /></StudioButton>}
          </>
        ) : (
          <>
            <span id="preview-keyboard-help">{!hasPicture ? t("浏览器画面")
              : !inspectEnabled && keyboardFocused ? t("可打字、粘贴和按键 · Esc 返回工具栏")
                : busy ? t("正在更新画面") : inspectEnabled ? t("悬停查看选择器，点击固定") : t("可点击或滚动网页，点输入框后直接输入")}</span>
            {hasPicture && sourceSize.width > 0 && <code>{sourceSize.width} × {sourceSize.height}</code>}
          </>
        )}
      </div>
    </section>
  );
}
