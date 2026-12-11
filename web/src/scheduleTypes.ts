import { getLocale, t } from "@/i18n";
import type { ProxyDispatchMode } from "./proxyTypes";

export type ScheduleMode = "once" | "interval" | "window_interval" | "cron";
export type ScheduleStatus = "active" | "paused" | "completed" | "missed";
export type ScheduleOverlapPolicy = "skip" | "queue";
export type ScheduleMisfirePolicy = "skip" | "run_once_if_within" | "ask";
export type RecurringMisfirePolicy = "skip" | "run_once_if_within" | "ask";

export interface DesktopSchedulerSettings {
  recurringMisfirePolicy: RecurringMisfirePolicy;
  misfireGraceMinutes: number;
  detectSleepWakeMisfire: boolean;
  startupCatchupDelaySec: number;
}

export const DEFAULT_SCHEDULER_SETTINGS: DesktopSchedulerSettings = {
  recurringMisfirePolicy: "skip",
  misfireGraceMinutes: 30,
  detectSleepWakeMisfire: false,
  startupCatchupDelaySec: 0,
};

export interface MissedScheduleAlert {
  scheduleId: string;
  scheduleName: string;
  ruleId: string;
  ruleName: string;
  mode: ScheduleMode;
  scheduledAt: string;
  missedCount: number;
  reason: "startup" | "sleep_wake" | string;
  detectedAt: string;
}

export function formatGraceMinutesLabel(minutes: number): string {
  if (minutes <= 0) return t("不限制");
  if (minutes < 60) {
    return minutes === 1 && getLocale() === "en-US"
      ? t("1 分钟")
      : t("{n} 分钟").replace("{n}", () => String(minutes));
  }
  if (minutes % 60 === 0) {
    const hours = minutes / 60;
    return hours === 1 && getLocale() === "en-US"
      ? t("1 小时")
      : t("{n} 小时").replace("{n}", () => String(hours));
  }
  return t("{n} 分钟").replace("{n}", () => String(minutes));
}

export interface ScheduleTimeWindow {
  start: string;
  end: string;
}

export interface DesktopScheduleRecord {
  id: string;
  name: string;
  ruleId: string;
  ruleName: string;
  targetDomain: string;
  enabled: boolean;
  status: ScheduleStatus;
  mode: ScheduleMode;
  config: Record<string, unknown>;
  summary: string;
  timezone: string;
  runtimeId: string | null;
  runtimeName: string | null;
  proxyMode?: ProxyDispatchMode;
  proxyId?: string | null;
  proxyName?: string | null;
  inputs: Record<string, unknown>;
  headless: boolean | null;
  overlapPolicy: ScheduleOverlapPolicy;
  misfirePolicy: ScheduleMisfirePolicy;
  misfireGraceSec: number;
  nextRunAt: string | null;
  lastTriggeredAt: string | null;
  lastTriggerStatus: string | null;
  lastRunId: string | null;
  lastRunStatus: string | null;
  lastRunRows: number | null;
  lastRunDurationMs: number | null;
  lastError: string | null;
  runCount: number;
  skipCount: number;
  createdBy: string;
  createdAt: string;
  updatedAt: string;
}

export interface DesktopScheduleStats {
  total: number;
  active: number;
  paused: number;
  completed: number;
  missed: number;
  totalRuns: number;
  nextRunAt: string | null;
}

export const EMPTY_SCHEDULE_STATS: DesktopScheduleStats = {
  total: 0,
  active: 0,
  paused: 0,
  completed: 0,
  missed: 0,
  totalRuns: 0,
  nextRunAt: null,
};

export interface SchedulePreviewResponse {
  ok: boolean;
  mode: ScheduleMode;
  config: Record<string, unknown>;
  summary: string;
  nextRuns: string[];
  jitterSec: number;
}

export interface ScheduleDraftInput {
  name?: string;
  mode: ScheduleMode;
  config: Record<string, unknown>;
  overlapPolicy?: ScheduleOverlapPolicy;
  misfirePolicy?: ScheduleMisfirePolicy;
  proxyMode?: ProxyDispatchMode;
  proxyId?: string | null;
}

export const SCHEDULE_MODE_LABELS: Readonly<Record<ScheduleMode, string>> = {
  once: "单次定时",
  interval: "固定间隔",
  window_interval: "时段窗口循环",
  cron: "Cron 表达式",
};

export function formatScheduleDateTime(iso: string | null | undefined, withWeekday = false): string {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString(getLocale(), {
    month: "2-digit",
    day: "2-digit",
    ...(withWeekday ? { weekday: "short" as const } : {}),
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

export function formatScheduleTimeShort(iso: string | null | undefined): string {
  if (!iso) return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  const now = new Date();
  const sameDay =
    date.getFullYear() === now.getFullYear()
    && date.getMonth() === now.getMonth()
    && date.getDate() === now.getDate();
  if (sameDay) {
    return date.toLocaleTimeString(getLocale(), { hour: "2-digit", minute: "2-digit", hour12: false });
  }
  return date.toLocaleString(getLocale(), {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}

export function formatCountdown(iso: string | null | undefined, nowMs: number = Date.now()): string {
  if (!iso) return "—";
  const target = new Date(iso).getTime();
  if (Number.isNaN(target)) return "—";
  const diffSec = Math.round((target - nowMs) / 1000);
  if (diffSec <= 0) return t("即将执行");
  if (diffSec < 60) return t("{n} 秒后").replace("{n}", () => String(diffSec));
  const diffMin = Math.floor(diffSec / 60);
  if (diffMin < 60) return t("{n} 分钟后").replace("{n}", () => String(diffMin));
  const diffHours = Math.floor(diffMin / 60);
  const remMin = diffMin % 60;
  if (diffHours < 24) {
    return remMin > 0
      ? t("{h} 小时 {m} 分后").replace("{h}", () => String(diffHours)).replace("{m}", () => String(remMin))
      : t("{h} 小时后").replace("{h}", () => String(diffHours));
  }
  const diffDays = Math.floor(diffHours / 24);
  const remHours = diffHours % 24;
  return remHours > 0
    ? t("{d} 天 {h} 小时后").replace("{d}", () => String(diffDays)).replace("{h}", () => String(remHours))
    : t("{d} 天后").replace("{d}", () => String(diffDays));
}
