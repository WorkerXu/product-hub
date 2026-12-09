import "./i18n/en-US";
import { createRoot } from "react-dom/client";
import { ConfigProvider } from "@arco-design/web-react";
import zhCN from "@arco-design/web-react/es/locale/zh-CN";
import enUS from "@arco-design/web-react/es/locale/en-US";
import "@arco-design/web-react/es/Button/style/css.js";
import "@arco-design/web-react/es/Card/style/css.js";
import "@arco-design/web-react/es/DatePicker/style/css.js";
import "@arco-design/web-react/es/Image/style/css.js";
import "@arco-design/web-react/es/Input/style/css.js";
import "@arco-design/web-react/es/InputNumber/style/css.js";
import "@arco-design/web-react/es/Modal/style/css.js";
import "@arco-design/web-react/es/ResizeBox/style/css.js";
import "@arco-design/web-react/es/Select/style/css.js";
import "@arco-design/web-react/es/Switch/style/css.js";
import "@arco-design/web-react/es/Table/style/css.js";
import "@arco-design/web-react/es/Tabs/style/css.js";
import "@arco-design/web-react/es/Tag/style/css.js";
import "@arco-design/web-react/es/TimePicker/style/css.js";
import "@flowgram.ai/free-layout-editor/index.css";
import "./desktop.css";
import { DesktopApp } from "./DesktopApp";
import { refreshNodeCatalog } from "@/engine/nodePackages";
import { useWorkflowStore } from "@/store/useWorkflowStore";
import { syncLocaleFromEnvironment, useLocale } from "@/i18n";
import type { InitialBootstrapPayload } from "./boot";

export async function warmNodeCatalog() {
  try {
    const controller = new AbortController();
    const timer = window.setTimeout(() => controller.abort(), 1500);
    try {
      await refreshNodeCatalog(controller.signal);
    } finally {
      window.clearTimeout(timer);
    }
  } catch {
    /* Non-fatal: DesktopApp refreshes the node catalog again in background. */
  }
}

function LocalizedWebRoot({ initialBootstrap }: { initialBootstrap?: InitialBootstrapPayload | null }) {
  const locale = useLocale();
  return (
    <ConfigProvider locale={locale === "en-US" ? enUS : zhCN} size="small">
      <DesktopApp initialBootstrap={initialBootstrap} />
    </ConfigProvider>
  );
}

// Omit React.StrictMode because FlowGram registers renderer and pointer/drag services during init.
export function mountDesktopApp(rootEl: HTMLElement, initialBootstrap?: InitialBootstrapPayload | null) {
  syncLocaleFromEnvironment();
  if (initialBootstrap) {
    const act = initialBootstrap.actuatorOnline ?? Boolean(initialBootstrap.fromLive);
    if (act) {
      useWorkflowStore.getState().setServiceHealth(act, false);
    }
  }
  createRoot(rootEl).render(<LocalizedWebRoot initialBootstrap={initialBootstrap} />);
}
