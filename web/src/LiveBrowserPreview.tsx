import { useCallback, useEffect, useRef, useState } from "react";
import {
  AlertCircle,
  ArrowLeft,
  ArrowRight,
  ChevronDown,
  ChevronUp,
  Globe,
  Hand,
  Loader2,
  Monitor,
  RotateCw,
} from "lucide-react";
import { StudioButton } from "@/components/ui/StudioButton";
import type { HumanCheckpointPrompt } from "@/protocol/types";
import { csrfFetch } from "./csrfClient";

export type LivePreviewStatus = "connecting" | "live" | "waiting_human" | "ended";

interface FrameMetadata {
  sequence?: number;
  url?: string;
  pageVersion?: string | null;
  viewport?: {
    width: number;
    height: number;
    scrollX: number;
    scrollY: number;
  };
  source?: string;
}

const MAX_RECONNECT_ATTEMPTS = 5;
const RECONNECT_DELAYS_MS = [500, 1000, 1800, 3000, 4500];

function buildPreviewWsUrl(sessionId: string): string {
  const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${proto}//${window.location.host}/ws/actuator/preview/${encodeURIComponent(sessionId)}`;
}

export function LiveBrowserPreview({
  sessionId,
  active,
  awaitingHuman = false,
  title = "实时浏览器画面",
  defaultCollapsed = false,
  onCheckpointChange,
}: {
  sessionId: string;
  active: boolean;
  awaitingHuman?: boolean;
  title?: string;
  defaultCollapsed?: boolean;
  onCheckpointChange?: (checkpoint: HumanCheckpointPrompt | null) => void;
}) {
  const [wsState, setWsState] = useState<"connecting" | "live" | "ended">(active ? "connecting" : "ended");
  const [wsCheckpoint, setWsCheckpoint] = useState<HumanCheckpointPrompt | null>(null);
  const [frameUrl, setFrameUrl] = useState<string | null>(null);
  const [meta, setMeta] = useState<FrameMetadata | null>(null);
  const [urlInput, setUrlInput] = useState("");
  const [urlFocused, setUrlFocused] = useState(false);
  const [takeover, setTakeover] = useState(false);
  const [collapsed, setCollapsed] = useState(defaultCollapsed);
  const [actionBusy, setActionBusy] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  const imgRef = useRef<HTMLImageElement | null>(null);
  const stageRef = useRef<HTMLDivElement | null>(null);
  const prevBlobUrlRef = useRef<string | null>(null);
  const wsRef = useRef<WebSocket | null>(null);
  const onCheckpointRef = useRef(onCheckpointChange);
  onCheckpointRef.current = onCheckpointChange;
  const activeRef = useRef(active);
  activeRef.current = active;
  const urlFocusedRef = useRef(urlFocused);
  urlFocusedRef.current = urlFocused;

  const isWaitingHuman = (awaitingHuman || wsCheckpoint !== null) && wsState !== "ended" && active;
  const effectiveStatus: LivePreviewStatus = !active || wsState === "ended"
    ? "ended"
    : isWaitingHuman
      ? "waiting_human"
      : wsState;

  // Automatically disable takeover whenever not paused at a human checkpoint
  useEffect(() => {
    if (!isWaitingHuman && takeover) {
      setTakeover(false);
    }
  }, [isWaitingHuman, takeover]);

  // Cleanup blob URL on unmount
  useEffect(() => {
    return () => {
      if (prevBlobUrlRef.current) {
        URL.revokeObjectURL(prevBlobUrlRef.current);
        prevBlobUrlRef.current = null;
      }
    };
  }, []);

  // Reset frame state when switching to a new sessionId
  useEffect(() => {
    setMeta(null);
    setUrlInput("");
    setActionError(null);
    setTakeover(false);
    setWsCheckpoint(null);
    setWsState(active ? "connecting" : "ended");
    if (prevBlobUrlRef.current) {
      URL.revokeObjectURL(prevBlobUrlRef.current);
      prevBlobUrlRef.current = null;
    }
    setFrameUrl(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionId]);

  // Manage preview WebSocket connection lifecycle
  useEffect(() => {
    if (!sessionId || !active) {
      setWsState("ended");
      setWsCheckpoint(null);
      if (wsRef.current) {
        try {
          wsRef.current.close();
        } catch {
          // ignore
        }
        wsRef.current = null;
      }
      return;
    }

    let disposed = false;
    let endedByServer = false;
    let reconnectTimer: number | undefined;
    let attempts = 0;

    const connect = () => {
      if (disposed || endedByServer || !activeRef.current) return;
      setWsState((prev) => (prev === "live" ? "live" : "connecting"));
      const ws = new WebSocket(buildPreviewWsUrl(sessionId));
      ws.binaryType = "arraybuffer";
      wsRef.current = ws;

      ws.onopen = () => {
        if (disposed) {
          ws.close();
          return;
        }
        attempts = 0;
      };

      ws.onmessage = (event) => {
        if (disposed) return;
        if (typeof event.data === "string") {
          try {
            const msg = JSON.parse(event.data);
            const t = msg?.type || msg?.event;
            if (t === "ready") {
              setWsState("live");
            } else if (t === "empty") {
              setWsState("live");
            } else if (t === "checkpoint.waiting" && msg?.checkpoint) {
              setWsState("live");
              setWsCheckpoint(msg.checkpoint as HumanCheckpointPrompt);
              onCheckpointRef.current?.(msg.checkpoint as HumanCheckpointPrompt);
            } else if (t === "checkpoint.resolved") {
              setWsCheckpoint(null);
              setTakeover(false);
              onCheckpointRef.current?.(null);
            } else if (t === "session.ended" || t === "browser.reclaimed") {
              endedByServer = true;
              setWsState("ended");
              setWsCheckpoint(null);
              setTakeover(false);
              onCheckpointRef.current?.(null);
              try {
                ws.close();
              } catch {
                // ignore
              }
            }
          } catch {
            // ignore malformed JSON
          }
          return;
        }

        if (event.data instanceof ArrayBuffer && event.data.byteLength > 4) {
          const view = new DataView(event.data);
          const metaLen = view.getUint32(0, false);
          if (metaLen > 0 && 4 + metaLen < event.data.byteLength) {
            try {
              const metaBytes = new Uint8Array(event.data, 4, metaLen);
              const parsed = JSON.parse(new TextDecoder().decode(metaBytes)) as FrameMetadata;
              const jpgSlice = new Uint8Array(event.data, 4 + metaLen);
              const blob = new Blob([jpgSlice], { type: "image/jpeg" });
              const nextUrl = URL.createObjectURL(blob);
              if (prevBlobUrlRef.current) {
                URL.revokeObjectURL(prevBlobUrlRef.current);
              }
              prevBlobUrlRef.current = nextUrl;
              setFrameUrl(nextUrl);
              setMeta(parsed);
              setWsState("live");
              if (parsed.url && !urlFocusedRef.current) {
                setUrlInput(parsed.url);
              }
            } catch {
              // ignore bad frame
            }
          }
          if (ws.readyState === WebSocket.OPEN) {
            try {
              ws.send("frame.ack");
            } catch {
              // ignore
            }
          }
        }
      };

      ws.onerror = () => {
        // onclose handles reconnect backoff
      };

      ws.onclose = () => {
        if (wsRef.current === ws) {
          wsRef.current = null;
        }
        if (disposed || endedByServer || !activeRef.current) {
          setWsState("ended");
          return;
        }
        if (attempts >= MAX_RECONNECT_ATTEMPTS) {
          setWsState("ended");
          return;
        }
        const delay = RECONNECT_DELAYS_MS[Math.min(attempts, RECONNECT_DELAYS_MS.length - 1)];
        attempts += 1;
        setWsState("connecting");
        reconnectTimer = window.setTimeout(connect, delay);
      };
    };

    connect();

    return () => {
      disposed = true;
      if (reconnectTimer !== undefined) {
        window.clearTimeout(reconnectTimer);
      }
      if (wsRef.current) {
        try {
          wsRef.current.close();
        } catch {
          // ignore
        }
        wsRef.current = null;
      }
    };
  }, [sessionId, active]);

  const sendPreviewAction = useCallback(
    async (payload: Record<string, unknown>) => {
      if (!isWaitingHuman || !takeover) return;
      setActionBusy(true);
      setActionError(null);
      try {
        const resp = await csrfFetch(`/api/actuator/sessions/${encodeURIComponent(sessionId)}/preview-action`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            pageVersion: meta?.pageVersion ?? null,
            viewport: meta?.viewport ?? null,
            captureScreenshot: false,
            ...payload,
          }),
        });
        if (!resp.ok) {
          const data = await resp.json().catch(() => null);
          throw new Error(typeof data?.detail === "string" ? data.detail : `操作失败（HTTP ${resp.status}）`);
        }
      } catch (err) {
        setActionError(err instanceof Error ? err.message : "页面操作失败");
      } finally {
        setActionBusy(false);
      }
    },
    [isWaitingHuman, takeover, sessionId, meta],
  );

  const handleNavigateSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!isWaitingHuman || !takeover) return;
    const raw = urlInput.trim();
    if (!raw) return;
    const target = /^https?:\/\/|^file:\/\//i.test(raw) ? raw : `https://${raw}`;
    setActionBusy(true);
    setActionError(null);
    try {
      const resp = await csrfFetch(`/api/actuator/sessions/${encodeURIComponent(sessionId)}/preview-navigate`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url: target }),
      });
      if (!resp.ok) {
        const data = await resp.json().catch(() => null);
        throw new Error(typeof data?.detail === "string" ? data.detail : `跳转失败（HTTP ${resp.status}）`);
      }
    } catch (err) {
      setActionError(err instanceof Error ? err.message : "跳转失败");
    } finally {
      setActionBusy(false);
    }
  };

  const mapPointerCoords = (clientX: number, clientY: number): { x: number; y: number } | null => {
    const img = imgRef.current;
    const vp = meta?.viewport;
    if (!img || !vp || vp.width <= 0 || vp.height <= 0) return null;
    const rect = img.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return null;
    const relX = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
    const relY = Math.max(0, Math.min(1, (clientY - rect.top) / rect.height));
    return {
      x: Math.round(relX * vp.width),
      y: Math.round(relY * vp.height),
    };
  };

  const handleCanvasClick = (e: React.MouseEvent<HTMLImageElement>) => {
    if (!isWaitingHuman || !takeover) return;
    stageRef.current?.focus();
    const pt = mapPointerCoords(e.clientX, e.clientY);
    if (!pt) return;
    void sendPreviewAction({ action: "click", x: pt.x, y: pt.y });
  };

  const handleCanvasWheel = (e: React.WheelEvent<HTMLDivElement>) => {
    if (!isWaitingHuman || !takeover) return;
    e.preventDefault();
    const pt = mapPointerCoords(e.clientX, e.clientY) ?? { x: 200, y: 200 };
    void sendPreviewAction({
      action: "scroll",
      x: pt.x,
      y: pt.y,
      deltaX: Math.round(e.deltaX),
      deltaY: Math.round(e.deltaY),
    });
  };

  const handleStageKeyDown = (e: React.KeyboardEvent<HTMLDivElement>) => {
    if (!isWaitingHuman || !takeover) return;
    if (e.nativeEvent.isComposing || e.keyCode === 229) return;
    const specialKeys = new Set([
      "Enter", "Backspace", "Tab", "Escape", "Delete",
      "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight",
      "Home", "End", "PageUp", "PageDown",
    ]);
    if (specialKeys.has(e.key)) {
      e.preventDefault();
      void sendPreviewAction({ action: "keyboard", inputs: [{ kind: "key", value: e.key }] });
      return;
    }
    if (e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey) {
      e.preventDefault();
      void sendPreviewAction({ action: "keyboard", inputs: [{ kind: "text", value: e.key }] });
    }
  };

  const handleCompositionEnd = (e: React.CompositionEvent<HTMLDivElement>) => {
    if (!isWaitingHuman || !takeover || !e.data) return;
    void sendPreviewAction({ action: "keyboard", inputs: [{ kind: "text", value: e.data }] });
  };

  const statusMeta: Record<LivePreviewStatus, { label: string; dotClass: string }> = {
    connecting: { label: "连接中", dotClass: "is-connecting" },
    live: { label: "实时画面", dotClass: "is-live" },
    waiting_human: { label: "等待人工介入", dotClass: "is-waiting" },
    ended: { label: "会话已结束", dotClass: "is-ended" },
  };
  const badge = statusMeta[effectiveStatus];

  return (
    <section
      className="live-preview-card"
      data-status={effectiveStatus}
      data-takeover={takeover}
      aria-label={title}
    >
      <header className="live-preview-toolbar">
        <div className="live-preview-status">
          <span className={`live-preview-dot ${badge.dotClass}`} aria-hidden="true" />
          <Monitor size={14} className="shrink-0 text-[var(--muted)]" />
          <strong className="live-preview-title">{title}</strong>
          <span className={`live-preview-pill ${badge.dotClass}`}>{badge.label}</span>
        </div>

        <div className="live-preview-controls">
          <StudioButton
            type="button"
            className="studio-icon-button !w-7 !h-7"
            title="后退"
            aria-label="后退"
            disabled={!isWaitingHuman || !takeover || actionBusy}
            onClick={() => void sendPreviewAction({ action: "back" })}
          >
            <ArrowLeft size={13} />
          </StudioButton>
          <StudioButton
            type="button"
            className="studio-icon-button !w-7 !h-7"
            title="前进"
            aria-label="前进"
            disabled={!isWaitingHuman || !takeover || actionBusy}
            onClick={() => void sendPreviewAction({ action: "forward" })}
          >
            <ArrowRight size={13} />
          </StudioButton>
          <StudioButton
            type="button"
            className="studio-icon-button !w-7 !h-7"
            title="刷新"
            aria-label="刷新"
            disabled={!isWaitingHuman || !takeover || actionBusy}
            onClick={() => void sendPreviewAction({ action: "reload" })}
          >
            <RotateCw size={13} />
          </StudioButton>

          <StudioButton
            type="button"
            className={`studio-button !min-h-7 !px-2.5 ${takeover ? "primary-button" : ""}`}
            disabled={!isWaitingHuman}
            title={isWaitingHuman ? (takeover ? "退出接管模式" : "接管浏览器完成登录或验证") : "仅在等待人工介入时可接管操作"}
            onClick={() => {
              setTakeover((prev) => {
                const next = !prev;
                if (next) {
                  setCollapsed(false);
                  window.requestAnimationFrame(() => stageRef.current?.focus());
                }
                return next;
              });
            }}
          >
            <Hand size={13} />
            <span>{takeover ? "退出接管" : "接管操作"}</span>
          </StudioButton>

          <StudioButton
            type="button"
            className="studio-icon-button !w-7 !h-7"
            aria-label={collapsed ? "展开画面" : "收起画面"}
            aria-expanded={!collapsed}
            onClick={() => setCollapsed((c) => !c)}
          >
            {collapsed ? <ChevronDown size={14} /> : <ChevronUp size={14} />}
          </StudioButton>
        </div>
      </header>

      {!collapsed && (
        <>
          <form className="live-preview-urlbar" onSubmit={(e) => void handleNavigateSubmit(e)}>
            <Globe size={13} className="shrink-0 text-[var(--muted)]" />
            <input
              type="text"
              className="live-preview-url-input"
              aria-label="当前页面地址"
              value={urlInput}
              readOnly={!isWaitingHuman || !takeover}
              placeholder={effectiveStatus === "ended" ? "浏览器已关闭" : "等待页面打开…"}
              onFocus={() => setUrlFocused(true)}
              onBlur={() => setUrlFocused(false)}
              onChange={(e) => setUrlInput(e.target.value)}
            />
            {isWaitingHuman && takeover && (
              <StudioButton
                type="submit"
                className="studio-button !min-h-6 !px-2 shrink-0"
                disabled={actionBusy}
              >
                前往
              </StudioButton>
            )}
          </form>

          {actionError && (
            <div className="live-preview-error" role="alert">
              <AlertCircle size={13} className="shrink-0" />
              <span>{actionError}</span>
            </div>
          )}

          <div
            ref={stageRef}
            className={`live-preview-viewport ${takeover ? "is-interactive" : ""}`}
            tabIndex={takeover ? 0 : -1}
            onWheel={handleCanvasWheel}
            onKeyDown={handleStageKeyDown}
            onCompositionEnd={handleCompositionEnd}
          >
            {frameUrl ? (
              <img
                ref={imgRef}
                src={frameUrl}
                alt="浏览器实时画面"
                className="live-preview-img"
                draggable={false}
                onClick={handleCanvasClick}
              />
            ) : (
              <div className="live-preview-placeholder" role="status">
                {effectiveStatus === "connecting" ? (
                  <>
                    <Loader2 size={18} className="animate-spin text-[var(--accent)]" />
                    <span>正在连接浏览器实时画面…</span>
                  </>
                ) : effectiveStatus === "ended" ? (
                  <span>浏览器会话已结束</span>
                ) : (
                  <>
                    <Loader2 size={16} className="animate-spin text-[var(--muted)]" />
                    <span>等待浏览器打开页面…</span>
                  </>
                )}
              </div>
            )}
            {effectiveStatus === "ended" && frameUrl && (
              <div className="live-preview-ended-tag">已结束 · 最后一帧</div>
            )}
          </div>
        </>
      )}
    </section>
  );
}
