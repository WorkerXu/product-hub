import { useEffect, useRef, useState } from "react";

export interface PreviewViewport {
  width: number;
  height: number;
  scrollX: number;
  scrollY: number;
}

interface PreviewFrame {
  sequence: number;
  pageVersion: string;
  url: string;
  viewport: PreviewViewport;
  source: "screencast" | "snapshot";
}

function sameView(a: PreviewFrame | null, b: PreviewFrame) {
  return a?.pageVersion === b.pageVersion && a.url === b.url && a.source === b.source
    && a.viewport.width === b.viewport.width && a.viewport.height === b.viewport.height
    && a.viewport.scrollX === b.viewport.scrollX && a.viewport.scrollY === b.viewport.scrollY;
}

export function usePreviewStream(sessionId: string, enabled: boolean, mini = false) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const displayed = useRef<PreviewFrame | null>(null);
  const ready = useRef(false);
  const [connected, setConnected] = useState(false);
  const [frame, setFrame] = useState<PreviewFrame | null>(null);

  useEffect(() => {
    if (!enabled) return;
    let socket: WebSocket | undefined;
    let retry: number;
    let disposed = false;
    const reset = () => {
      ready.current = false;
      displayed.current = null;
      setConnected(false);
      setFrame(null);
    };

    const connect = () => {
      if (disposed || socket || document.visibilityState !== "visible") return;
      const scheme = window.location.protocol === "https:" ? "wss:" : "ws:";
      const connection = new WebSocket(`${scheme}//${location.host}/ws/actuator/preview/${sessionId}${mini ? "?mini=true" : ""}`);
      connection.binaryType = "arraybuffer";
      socket = connection;

      connection.onmessage = async ({ data }) => {
        if (connection !== socket) return;
        if (typeof data === "string") {
          const { type } = JSON.parse(data);
          if (type === "ready") {
            ready.current = true;
            setConnected(true);
          } else if (type === "empty") {
            displayed.current = null;
            setFrame(null);
          }
          return;
        }

        try {
          const length = new DataView(data).getUint32(0);
          const meta: PreviewFrame = JSON.parse(new TextDecoder().decode(new Uint8Array(data, 4, length)));
          const bitmap = await createImageBitmap(new Blob([data.slice(4 + length)], { type: "image/jpeg" }));
          try {
            const canvas = canvasRef.current;
            if (connection !== socket || !canvas || !meta.viewport.width || !meta.viewport.height) return;
            const context = canvas.getContext("2d", { alpha: false });
            if (!context) return;
            if (canvas.width !== bitmap.width) canvas.width = bitmap.width;
            if (canvas.height !== bitmap.height) canvas.height = bitmap.height;
            context.drawImage(bitmap, 0, 0);
            const previous = displayed.current;
            displayed.current = meta;
            if (!sameView(previous, meta)) setFrame(meta);
          } finally {
            bitmap.close();
          }
        } catch {
          connection.close();
        } finally {
          if (connection === socket && connection.readyState === WebSocket.OPEN) connection.send("frame.ack");
        }
      };
      connection.onclose = () => {
        if (socket !== connection) return;
        socket = undefined;
        reset();
        retry = window.setTimeout(connect, 1800);
      };
    };

    const updateVisibility = () => {
      window.clearTimeout(retry);
      if (document.visibilityState === "visible") {
        connect();
      } else {
        const connection = socket;
        socket = undefined;
        connection?.close();
        reset();
      }
    };

    connect();
    document.addEventListener("visibilitychange", updateVisibility);
    return () => {
      disposed = true;
      document.removeEventListener("visibilitychange", updateVisibility);
      window.clearTimeout(retry);
      const connection = socket;
      socket = undefined;
      connection?.close();
      reset();
    };
  }, [sessionId, enabled, mini]);

  return { canvasRef, connected, displayed, frame, ready };
}
