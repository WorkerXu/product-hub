/**
 * Standalone Web startup bootstrapper for Product Hub.
 *
 * Derived from GeeFox Desktop (`geefox-desktop/src/boot.ts`, Copyright (c) 2026 Yansong Zhu)
 * under the GeeFox Dual License (Non-Commercial Source License v1.0).
 * Modified 2026-12-09 for standalone Web mode (removed Electron IPC and built-in Agent polling).
 */

import "./i18n/en-US";
import { t } from "@/i18n";
import type { DesktopRuntimeProfile, DesktopTaskStats, DesktopTaskSummary, PendingTaskCheckpoint } from "./DesktopViews";
import type {
  DesktopScheduleRecord,
  DesktopScheduleStats,
  DesktopSchedulerSettings,
  MissedScheduleAlert,
} from "./scheduleTypes";
import type { DataCenterStats, OutputTargetProfile, StorageStatus } from "./dataCenterTypes";
import type { DesktopProxyProfile } from "./proxyTypes";
import type { SecretProfileRecord, SharedModuleRecord } from "./codeFlowTypes";
import { csrfFetch } from "./csrfClient";

export interface InitialBootstrapPayload {
  revision?: number;
  dataDir?: string;
  rules?: unknown[];
  sharedModules?: SharedModuleRecord[];
  secretProfiles?: SecretProfileRecord[];
  tasks?: DesktopTaskSummary[];
  taskStats?: DesktopTaskStats;
  taskTotal?: number;
  taskMaxParallel?: number;
  taskCaptureStepScreenshots?: boolean;
  schedulerSettings?: DesktopSchedulerSettings;
  missedSchedules?: MissedScheduleAlert[];
  pendingCheckpoints?: PendingTaskCheckpoint[];
  schedules?: DesktopScheduleRecord[];
  scheduleStats?: DesktopScheduleStats;
  storageStatus?: StorageStatus;
  outputTargets?: OutputTargetProfile[];
  proxies?: DesktopProxyProfile[];
  dataStats?: DataCenterStats;
  runtimes?: DesktopRuntimeProfile[];
  activeRuntime?: unknown;
  fromLive: boolean;
  actuatorOnline?: boolean;
}

let lastProgress = 14;
let lastText = "";

function setBootProgress(progress: number, text: string) {
  if (progress < lastProgress || (progress === lastProgress && text === lastText)) return;
  lastProgress = progress;
  lastText = text;

  const fill = document.getElementById("preboot-fill");
  const track = document.getElementById("preboot-track");
  const label = document.getElementById("preboot-status-text");
  if (fill) fill.style.width = `${progress}%`;
  if (track) track.setAttribute("aria-valuenow", String(progress));
  if (label) label.textContent = text;
}

function nextFrame(): Promise<void> {
  return new Promise((resolve) => {
    requestAnimationFrame(() => requestAnimationFrame(() => resolve()));
  });
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function probeActuatorHealth(timeoutMs: number): Promise<boolean> {
  try {
    const response = await csrfFetch("/api/actuator/health", {
      cache: "no-store",
      signal: AbortSignal.timeout(timeoutMs),
    });
    return response.ok && (await response.json()).service === "geefox-actuator";
  } catch {
    return false;
  }
}

async function waitForLiveBootstrap(maxWaitMs: number): Promise<{ payload: InitialBootstrapPayload | null; actuatorOnline: boolean }> {
  const deadline = performance.now() + maxWaitMs;
  let lastPayload: InitialBootstrapPayload | null = null;
  while (performance.now() < deadline) {
    try {
      const remainingMs = Math.ceil(deadline - performance.now());
      const reqTimeoutMs = Math.min(8000, Math.max(2500, remainingMs));
      const response = await csrfFetch("/api/actuator/desktop/bootstrap", {
        cache: "no-store",
        signal: AbortSignal.timeout(reqTimeoutMs),
      });
      if (response.ok) {
        const json = await response.json();
        lastPayload = { ...json, fromLive: true };
        if (await probeActuatorHealth(3000)) {
          return { payload: lastPayload, actuatorOnline: true };
        }
      }
    } catch {
      /* Service may still be starting. */
    }
    await sleep(500);
  }
  return { payload: lastPayload, actuatorOnline: false };
}

async function runBootSequence() {
  await nextFrame();
  setBootProgress(32, t("正在连接后端服务"));

  const mainPromise = import("./main");
  const bootstrapResult = await waitForLiveBootstrap(10000);

  setBootProgress(72, t("正在读取工作台数据"));
  const appModule = await mainPromise;
  if (bootstrapResult.actuatorOnline) {
    await Promise.race([appModule.warmNodeCatalog(), sleep(1500)]);
  }

  setBootProgress(92, t("正在渲染工作台"));

  const finalBootstrap: InitialBootstrapPayload | null = bootstrapResult.payload
    ? {
        ...bootstrapResult.payload,
        actuatorOnline: bootstrapResult.actuatorOnline,
      }
    : null;

  const rootEl = document.getElementById("root");
  if (rootEl) appModule.mountDesktopApp(rootEl, finalBootstrap);

  await nextFrame();
  setBootProgress(100, t("加载完成"));

  await sleep(140);
  const splash = document.getElementById("preboot-splash");
  if (splash) {
    splash.dataset.fade = "true";
    window.setTimeout(() => {
      splash.dataset.hidden = "true";
    }, 260);
  }
}

void runBootSequence().catch((error: unknown) => {
  console.error("Workbench startup failed", error);
  setBootProgress(100, t("工作台加载失败"));
});
