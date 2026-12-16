import { useCallback, useEffect, useRef, useState } from "react";
import { Database, Download, Loader2, RefreshCw, Trash2, X } from "lucide-react";
import { StudioButton } from "@/components/ui/StudioButton";
import { useI18n } from "@/i18n";
import type { OperationNotice } from "./DesktopNotice";
import { csrfFetch } from "./csrfClient";

export interface GeoIpStatus {
  state: "idle" | "downloading" | "completed" | "cancelled" | "error";
  progress: number;
  downloadedBytes: number;
  totalBytes: number;
  speedBytesPerSec: number;
  message: string;
  error: string | null;
  installed: boolean;
  managed: boolean;
  mode: "online" | "offline_mmdb";
  path: string;
  sizeBytes: number;
  updatedAt: string | null;
}

function formatBytes(bytes: number): string {
  if (bytes <= 0) return "0 B";
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function formatSpeed(bps: number): string {
  if (bps <= 0) return "";
  if (bps < 1024 * 1024) return `${(bps / 1024).toFixed(0)} KB/s`;
  return `${(bps / (1024 * 1024)).toFixed(1)} MB/s`;
}

export function GeoIpAcceleratorCard({
  compact = false,
  onNotice,
}: {
  compact?: boolean;
  onNotice: (notice: OperationNotice) => void;
}) {
  const { t, formatDateTime, translateRuntimeMessage } = useI18n();
  const [status, setStatus] = useState<GeoIpStatus | null>(null);
  const [busy, setBusy] = useState(false);
  const prevStateRef = useRef<GeoIpStatus["state"] | null>(null);

  const applyStatus = useCallback(
    (next: GeoIpStatus, notifyOnFinish: boolean) => {
      const prev = prevStateRef.current;
      prevStateRef.current = next.state;
      setStatus(next);
      if (notifyOnFinish && prev === "downloading" && next.state === "completed") {
        onNotice({
          state: "success",
          title: t("离线 GeoIP 加速库已就绪"),
          detail: t("后续将自动使用本地离线 GeoLite2 数据库进行毫秒级地理指纹解析。"),
        });
      } else if (notifyOnFinish && prev === "downloading" && next.state === "error") {
        onNotice({
          state: "error",
          title: t("离线 GeoIP 库下载失败"),
          detail: next.error ? translateRuntimeMessage(next.error) : undefined,
        });
      }
    },
    [onNotice, t, translateRuntimeMessage],
  );

  useEffect(() => {
    let active = true;
    void csrfFetch("/api/actuator/desktop/geoip/status", { cache: "no-store" })
      .then((resp) => (resp.ok ? resp.json() : null))
      .then((data: GeoIpStatus | null) => {
        if (!active || !data) return;
        prevStateRef.current = data.state;
        setStatus(data);
      })
      .catch(() => {});
    return () => {
      active = false;
    };
  }, []);

  useEffect(() => {
    if (status?.state !== "downloading") return;
    let active = true;
    const poll = () => {
      void csrfFetch("/api/actuator/desktop/geoip/status", { cache: "no-store" })
        .then((resp) => (resp.ok ? resp.json() : null))
        .then((data: GeoIpStatus | null) => {
          if (active && data) applyStatus(data, true);
        })
        .catch(() => {});
    };
    const timer = window.setInterval(poll, 450);
    return () => {
      active = false;
      window.clearInterval(timer);
    };
  }, [status?.state, applyStatus]);

  const handleDownload = async () => {
    setBusy(true);
    try {
      const resp = await csrfFetch("/api/actuator/desktop/geoip/download", { method: "POST" });
      if (!resp.ok) {
        const body = await resp.json().catch(() => null);
        throw new Error(body?.detail ? translateRuntimeMessage(body.detail) : t("启动离线 GeoIP 库下载失败。"));
      }
      const data: GeoIpStatus = await resp.json();
      applyStatus(data, true);
    } catch (error) {
      onNotice({
        state: "error",
        title: error instanceof Error ? translateRuntimeMessage(error.message) : t("启动离线 GeoIP 库下载失败。"),
      });
    } finally {
      setBusy(false);
    }
  };

  const handleCancel = async () => {
    setBusy(true);
    try {
      const resp = await csrfFetch("/api/actuator/desktop/geoip/download", { method: "DELETE" });
      if (!resp.ok) return;
      const data: GeoIpStatus = await resp.json();
      applyStatus(data, false);
      onNotice({ state: "stopped", title: t("已取消离线 GeoIP 库下载") });
    } catch {
      onNotice({ state: "error", title: t("取消离线库下载失败") });
    } finally {
      setBusy(false);
    }
  };

  const handleDelete = async () => {
    setBusy(true);
    try {
      const resp = await csrfFetch("/api/actuator/desktop/geoip/database", { method: "DELETE" });
      if (!resp.ok) {
        const body = await resp.json().catch(() => null);
        throw new Error(body?.detail ? translateRuntimeMessage(body.detail) : t("删除离线 GeoIP 库失败。"));
      }
      const data: GeoIpStatus = await resp.json();
      applyStatus(data, false);
      onNotice({ state: "success", title: t("已移除离线 GeoIP 库，恢复为轻量在线解析。") });
    } catch (error) {
      onNotice({
        state: "error",
        title: error instanceof Error ? translateRuntimeMessage(error.message) : t("删除离线 GeoIP 库失败。"),
      });
    } finally {
      setBusy(false);
    }
  };

  const downloading = status?.state === "downloading";
  const installed = Boolean(status?.installed);

  return (
    <div
      className={
        compact
          ? "p-3 rounded-lg space-y-2.5 bg-[var(--surface-inset)] border border-[var(--line)] text-xs"
          : "desktop-settings-row"
      }
      style={compact ? undefined : { flexDirection: "column", alignItems: "stretch", gap: 10 }}
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="space-y-1 min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <strong className="text-[var(--fg)]">{t("IPGEO 离线加速库 (GeoLite2-City)")}</strong>
            <span className={`desktop-badge ${installed ? "desktop-badge-success" : "desktop-badge-neutral"}`}>
              <Database size={11} aria-hidden="true" />
              <span>{installed ? t("已开启离线加速") : t("当前：轻量在线解析")}</span>
            </span>
            {installed && status && !status.managed && (
              <span className="desktop-badge desktop-badge-neutral">{t("复用本机已有库")}</span>
            )}
          </div>
          <p className="text-[var(--muted)] leading-relaxed">
            {installed && status
              ? t("已就绪（{size}），代理与直连出口 IP 将直接走本地离线库匹配时区与语言{time}。", {
                  size: formatBytes(status.sizeBytes),
                  time: status.updatedAt ? ` · ${formatDateTime(status.updatedAt)}` : "",
                })
              : t("默认使用轻量在线解析，无需下载大文件；高并发采集或动态住宅代理可下载约 70 MB 离线库提速并消除接口限流。")}
          </p>
          {status?.state === "error" && status.error && (
            <p className="text-[var(--danger)] break-words">
              {t("下载失败：{error}", { error: translateRuntimeMessage(status.error) })}
            </p>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-2 shrink-0">
          {downloading ? (
            <StudioButton className="studio-button !min-h-7 !px-2.5" disabled={busy} onClick={() => void handleCancel()}>
              <X size={13} aria-hidden="true" />
              <span>{t("取消下载")}</span>
            </StudioButton>
          ) : installed ? (
            <>
              <StudioButton
                className="studio-button !min-h-7 !px-2.5"
                disabled={busy}
                onClick={() => void handleDownload()}
              >
                {busy ? <Loader2 size={13} className="animate-spin" aria-hidden="true" /> : <RefreshCw size={13} aria-hidden="true" />}
                <span>{t("更新离线库")}</span>
              </StudioButton>
              {status?.managed && (
                <StudioButton
                  className="studio-button !min-h-7 !px-2.5"
                  disabled={busy}
                  onClick={() => void handleDelete()}
                >
                  <Trash2 size={13} aria-hidden="true" />
                  <span>{t("删除离线库")}</span>
                </StudioButton>
              )}
            </>
          ) : (
            <StudioButton
              className="studio-button primary-button !min-h-7 !px-2.5"
              disabled={busy}
              onClick={() => void handleDownload()}
            >
              {busy ? <Loader2 size={13} className="animate-spin" aria-hidden="true" /> : <Download size={13} aria-hidden="true" />}
              <span>{t("下载离线库加速 (~70 MB)")}</span>
            </StudioButton>
          )}
        </div>
      </div>

      {downloading && status && (
        <div className="desktop-install-progress-wrap" style={{ width: "100%", marginTop: 2 }}>
          <div
            className="desktop-install-progress-track"
            role="progressbar"
            aria-label={t("离线 GeoIP 库下载进度")}
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={status.progress}
          >
            <div
              className="desktop-install-progress-fill"
              style={{ width: `${Math.max(2, Math.min(100, status.progress))}%` }}
            />
          </div>
          <div className="desktop-install-progress-meta tabular-nums">
            <span>
              {status.message ? translateRuntimeMessage(status.message) : t("正在下载离线 GeoIP 数据库...")}
              {status.totalBytes > 0
                ? ` · ${formatBytes(status.downloadedBytes)} / ${formatBytes(status.totalBytes)}`
                : status.downloadedBytes > 0
                  ? ` · ${formatBytes(status.downloadedBytes)}`
                  : ""}
              {status.speedBytesPerSec > 0 ? ` · ${formatSpeed(status.speedBytesPerSec)}` : ""}
            </span>
            <strong>{status.progress}%</strong>
          </div>
        </div>
      )}
    </div>
  );
}
