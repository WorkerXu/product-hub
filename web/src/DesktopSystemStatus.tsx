import { useEffect, useId, useRef, useState } from "react";
import { ArrowRightLeft, ChevronDown } from "lucide-react";
import { StudioButton } from "@/components/ui/StudioButton";
import { useI18n } from "@/i18n";

function StatusDot({ status }: { status: "healthy" | "partial" | "unavailable" }) {
  return <span className="desktop-status-dot" data-status={status} aria-hidden="true" />;
}

export function DesktopSystemStatus({
  actuatorOnline,
  runtimeReady,
  runtimeName,
  runtimeAvailability,
  onSwitchRuntime,
}: {
  actuatorOnline: boolean;
  runtimeReady: boolean;
  runtimeName: string;
  runtimeAvailability: string;
  onSwitchRuntime: () => void;
}) {
  const { t, translateRuntimeMessage } = useI18n();
  const [open, setOpen] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const panelId = useId();
  const overall: "healthy" | "partial" | "unavailable" = actuatorOnline ? "healthy" : "unavailable";
  const label = { healthy: t("正常"), partial: t("部分异常"), unavailable: t("离线") }[overall];

  useEffect(() => {
    if (!open) return;
    const dismissOutside = (event: PointerEvent) => {
      if (event.target instanceof Node && !root.current?.contains(event.target)) setOpen(false);
    };
    const handleEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        setOpen(false);
        trigger.current?.focus();
      }
    };
    document.addEventListener("pointerdown", dismissOutside, true);
    document.addEventListener("keydown", handleEscape);
    return () => {
      document.removeEventListener("pointerdown", dismissOutside, true);
      document.removeEventListener("keydown", handleEscape);
    };
  }, [open]);

  return (
    <div className="desktop-system-status" ref={root}>
      <StudioButton
        ref={trigger}
        className="studio-button desktop-system-status-button"
        aria-expanded={open}
        aria-controls={panelId}
        onClick={() => setOpen(!open)}
      >
        <StatusDot status={overall} />
        <span>{t("系统状态：{status}", { status: label })}</span>
        <ChevronDown size={13} aria-hidden="true" />
      </StudioButton>
      {open && (
        <section id={panelId} className="floating-panel desktop-system-status-panel" aria-label={t("系统状态详情")}>
          <dl>
            <div className="desktop-system-status-row">
              <dt>{t("{name}：", { name: "Actuator" })}</dt>
              <dd>
                <StatusDot status={actuatorOnline ? "healthy" : "unavailable"} />
                {actuatorOnline ? t("在线") : t("离线")}
              </dd>
            </div>
            <div className="desktop-system-status-row">
              <dt>{t("无浏览器引擎：")}</dt>
              <dd>
                <StatusDot status={actuatorOnline ? "healthy" : "unavailable"} />
                {actuatorOnline ? t("就绪") : t("离线")}
              </dd>
            </div>
            <div className="desktop-system-status-row desktop-system-runtime-row">
              <dt>{t("浏览器环境：")}</dt>
              <dd>
                <StatusDot status={runtimeReady ? "healthy" : "partial"} />
                <span className="desktop-system-runtime-name" title={translateRuntimeMessage(runtimeAvailability)}>
                  {runtimeReady ? translateRuntimeMessage(runtimeName) : t("未配置（可选）")}
                </span>
                <StudioButton
                  className="studio-icon-button"
                  aria-label={t("切换执行环境")}
                  title={t("切换执行环境")}
                  onClick={() => {
                    setOpen(false);
                    onSwitchRuntime();
                  }}
                >
                  <ArrowRightLeft size={14} aria-hidden="true" />
                </StudioButton>
              </dd>
            </div>
          </dl>
        </section>
      )}
    </div>
  );
}
