import { useSyncExternalStore } from "react";
import { ORCHESTRATOR_CONTEXT_EN_US, ORCHESTRATOR_EN_US } from "./locales/en-US";
import type { AppLocale, LanguagePreference, TranslationParams } from "./types";

export type {
  AppLocale,
  LanguagePreference,
  LocalizedCategoryText,
  LocalizedNodeSpecText,
  LocalizedParamText,
  TranslationParams,
} from "./types";
export { SUPPORTED_LOCALES } from "./types";

const GENERAL_PREFS_STORAGE_KEY = "geefox.appearance.desktop.general";

type GeefoxDesktopLocaleBridge = {
  getSystemLocale?: () => string;
};

const dictionaries: Record<AppLocale, Record<string, string>> = {
  "zh-CN": {},
  "en-US": { ...ORCHESTRATOR_EN_US },
};

const contextDictionaries: Record<AppLocale, Record<string, Record<string, string>>> = {
  "zh-CN": {},
  "en-US": {},
};

for (const [ctx, entries] of Object.entries(ORCHESTRATOR_CONTEXT_EN_US)) {
  contextDictionaries["en-US"][ctx] = { ...entries };
}

export function normalizeLanguagePreference(raw: unknown): LanguagePreference {
  if (raw === "zh-CN" || raw === "en-US" || raw === "system") return raw;
  return "system";
}

export function detectSystemLocaleTag(): string {
  if (typeof window !== "undefined") {
    try {
      const fromParam = new URLSearchParams(window.location.search).get("sysLocale")?.trim();
      if (fromParam) return fromParam;
    } catch {
      // Ignore invalid location query strings.
    }
    try {
      const bridge = (window as unknown as { geefoxDesktop?: GeefoxDesktopLocaleBridge }).geefoxDesktop;
      const fromBridge = bridge?.getSystemLocale?.()?.trim();
      if (fromBridge) return fromBridge;
    } catch {
      // Ignore bridge errors in browser preview.
    }
  }
  if (typeof navigator !== "undefined") {
    const primary = navigator.languages?.[0]?.trim() || navigator.language?.trim();
    if (primary) return primary;
  }
  return "zh-CN";
}

export function resolveLocale(pref: LanguagePreference, systemTag?: string | null): AppLocale {
  if (pref === "zh-CN") return "zh-CN";
  if (pref === "en-US") return "en-US";
  const normalized = (systemTag ?? detectSystemLocaleTag()).trim().toLowerCase();
  if (!normalized || normalized.startsWith("zh")) return "zh-CN";
  return "en-US";
}

export function readStoredLanguagePreference(): LanguagePreference {
  if (typeof window === "undefined") return "system";
  try {
    const raw = window.localStorage.getItem(GENERAL_PREFS_STORAGE_KEY);
    if (raw) {
      const parsed = JSON.parse(raw) as { language?: unknown } | null;
      if (parsed && (parsed.language === "zh-CN" || parsed.language === "en-US" || parsed.language === "system")) {
        return parsed.language;
      }
    }
  } catch {
    // Ignore storage read failures.
  }
  try {
    const fromParam = new URLSearchParams(window.location.search).get("lang");
    if (fromParam === "zh-CN" || fromParam === "en-US" || fromParam === "system") {
      return fromParam;
    }
  } catch {
    // Ignore invalid location query strings.
  }
  return "system";
}

let activePref: LanguagePreference = readStoredLanguagePreference();
let activeLocale: AppLocale = resolveLocale(activePref);
const localeListeners = new Set<() => void>();

function syncDocumentLanguage(locale: AppLocale) {
  if (typeof document !== "undefined" && document.documentElement) {
    document.documentElement.lang = locale;
  }
}

syncDocumentLanguage(activeLocale);

export function subscribeLocale(listener: () => void): () => void {
  localeListeners.add(listener);
  return () => {
    localeListeners.delete(listener);
  };
}

export function getLocale(): AppLocale {
  return activeLocale;
}

export function getLanguagePreference(): LanguagePreference {
  return activePref;
}

export function syncLocaleFromEnvironment(): AppLocale {
  const nextPref = readStoredLanguagePreference();
  const nextLocale = resolveLocale(nextPref);
  const changed = nextPref !== activePref || nextLocale !== activeLocale;
  activePref = nextPref;
  activeLocale = nextLocale;
  syncDocumentLanguage(activeLocale);
  if (changed) {
    localeListeners.forEach((listener) => listener());
  }
  return activeLocale;
}

export function setActiveLanguagePreference(pref: LanguagePreference): AppLocale {
  const normalized = normalizeLanguagePreference(pref);
  const nextLocale = resolveLocale(normalized);
  const changed = normalized !== activePref || nextLocale !== activeLocale;
  activePref = normalized;
  activeLocale = nextLocale;
  syncDocumentLanguage(activeLocale);
  if (changed) {
    localeListeners.forEach((listener) => listener());
  }
  return activeLocale;
}

export function useLocale(): AppLocale {
  return useSyncExternalStore(subscribeLocale, getLocale, getLocale);
}

export function registerTranslations(
  locale: AppLocale,
  entries: Record<string, string>,
  contextEntries?: Record<string, Record<string, string>>,
): void {
  Object.assign(dictionaries[locale], entries);
  if (contextEntries) {
    const target = contextDictionaries[locale];
    for (const [ctx, ctxMap] of Object.entries(contextEntries)) {
      if (!target[ctx]) target[ctx] = {};
      Object.assign(target[ctx], ctxMap);
    }
  }
}

export function getRegisteredTranslations(locale: AppLocale): Readonly<Record<string, string>> {
  return dictionaries[locale];
}

export function getRegisteredContextTranslations(
  locale: AppLocale,
): Readonly<Record<string, Readonly<Record<string, string>>>> {
  return contextDictionaries[locale];
}

function interpolate(template: string, params?: TranslationParams): string {
  if (!params) return template;
  return template.replace(/\{([a-zA-Z0-9_]+)\}/g, (full, key: string) => {
    if (!Object.prototype.hasOwnProperty.call(params, key)) return full;
    const val = params[key];
    return val === undefined || val === null ? "" : String(val);
  });
}

export function t(sourceZh: string, params?: TranslationParams): string {
  if (activeLocale === "zh-CN") {
    return interpolate(sourceZh, params);
  }
  const translated = dictionaries[activeLocale]?.[sourceZh] ?? sourceZh;
  return interpolate(translated, params);
}

export function tc(context: string, sourceZh: string, params?: TranslationParams): string {
  if (activeLocale === "zh-CN") {
    return interpolate(sourceZh, params);
  }
  const translated =
    contextDictionaries[activeLocale]?.[context]?.[sourceZh] ??
    dictionaries[activeLocale]?.[sourceZh] ??
    sourceZh;
  return interpolate(translated, params);
}

export function useI18n() {
  const locale = useLocale();
  return {
    locale,
    preference: activePref,
    t,
    tc,
    formatDateTime,
    formatDate,
    formatTime,
    translateRuntimeMessage,
  };
}

export function translateRuntimeMessage(raw: string | null | undefined): string {
  if (!raw) return "";
  if (activeLocale === "zh-CN") return raw;
  const trimmed = raw.trim();
  const direct = dictionaries[activeLocale]?.[trimmed];
  if (direct) return direct;

  const httpParenMatch = /^(.+?)（HTTP (\d+)）$/.exec(trimmed);
  if (httpParenMatch) {
    const prefix = dictionaries[activeLocale]?.[httpParenMatch[1]] ?? httpParenMatch[1];
    return `${prefix} (HTTP ${httpParenMatch[2]})`;
  }

  const colonMatch = /^(检查更新失败|下载失败|安装更新失败|启动安装包失败|切换存储引擎失败|数据迁移失败)：(.+)$/.exec(trimmed);
  if (colonMatch) {
    const labelMap: Record<string, string> = {
      检查更新失败: "Update check failed",
      下载失败: "Download failed",
      安装更新失败: "Update installation failed",
      启动安装包失败: "Failed to launch installer",
      切换存储引擎失败: "Failed to switch storage engine",
      数据迁移失败: "Data migration failed",
    };
    const inner = translateRuntimeMessage(colonMatch[2].trim());
    return `${labelMap[colonMatch[1]] || colonMatch[1]}: ${inner}`;
  }

  const sizeMismatch = /^安装包大小校验失败（期望 (\d+) 字节，实际 (\d+) 字节）。$/.exec(trimmed);
  if (sizeMismatch) {
    return `Installer size verification failed (expected ${sizeMismatch[1]} bytes, got ${sizeMismatch[2]} bytes).`;
  }

  const cloakWorkflowIntercept = /^\[CLOAK_ENGINE_REQUIRED\]\s*当前流程包含 CloakBrowser 专用指纹节点（(.+?)），必须手动将运行环境切换为「CloakBrowser」后才可执行。/.exec(trimmed);
  if (cloakWorkflowIntercept) {
    return `[CLOAK_ENGINE_REQUIRED] This workflow uses CloakBrowser-only nodes (${cloakWorkflowIntercept[1]}). Switch the active runtime to CloakBrowser manually in Runtime Settings before running.`;
  }

  const cloakNodeIntercept = /^\[CLOAK_ENGINE_REQUIRED\]\s*(.+?)\s*依赖 CloakBrowser 引擎，当前浏览器并非 CloakBrowser/.exec(trimmed);
  if (cloakNodeIntercept) {
    return `[CLOAK_ENGINE_REQUIRED] ${cloakNodeIntercept[1]} requires the CloakBrowser engine. Switch your runtime to CloakBrowser manually in Runtime Settings and try again.`;
  }

  const cloakReadyTest = /^CloakBrowser 引擎就绪\s*·\s*并发上限\s*(\d+)\s*·\s*档案库可写：(.+)$/.exec(trimmed);
  if (cloakReadyTest) {
    return `CloakBrowser engine ready · Concurrency cap ${cloakReadyTest[1]} · Vault writable: ${cloakReadyTest[2]}`;
  }

  const extRpcTimeout = /^扩展执行指令 `([^`]+)` 超时（(\d+)s），请检查浏览器状态或刷新扩展后重试。$/.exec(trimmed);
  if (extRpcTimeout) {
    return `Extension command \`${extRpcTimeout[1]}\` timed out (${extRpcTimeout[2]}s). Check your browser or reload the extension and try again.`;
  }

  const extExeMissing = /^配置的浏览器可执行文件不存在：(.+)$/.exec(trimmed);
  if (extExeMissing) {
    return `Configured browser executable not found: ${extExeMissing[1]}`;
  }

  const extOpenDirFailed = /^打开扩展目录失败[:：]\s*(.+)$/.exec(trimmed);
  if (extOpenDirFailed) {
    return `Failed to open extension folder: ${extOpenDirFailed[1]}`;
  }

  const extTabNotManaged = /^标签页 #(\d+) 不在 GeeFox 受控白名单内，拒绝执行命令 (.+)。$/.exec(trimmed);
  if (extTabNotManaged) {
    return `Tab #${extTabNotManaged[1]} is not in the GeeFox managed allowlist; rejected command ${extTabNotManaged[2]}.`;
  }

  const extUnknownCmd = /^未知的扩展桥接指令[:：]\s*(.+)$/.exec(trimmed);
  if (extUnknownCmd) {
    return `Unknown extension bridge command: ${extUnknownCmd[1]}`;
  }

  return raw;
}

export function formatDateTime(
  value: string | number | Date | null | undefined,
  options?: Intl.DateTimeFormatOptions,
): string {
  if (value === null || value === undefined || value === "") return "—";
  const date = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(date.getTime())) return typeof value === "string" ? value : "—";
  return date.toLocaleString(activeLocale, options);
}

export function formatDate(
  value: string | number | Date | null | undefined,
  options?: Intl.DateTimeFormatOptions,
): string {
  if (value === null || value === undefined || value === "") return "—";
  const date = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(date.getTime())) return typeof value === "string" ? value : "—";
  return date.toLocaleDateString(activeLocale, options);
}

export function formatTime(
  value: string | number | Date | null | undefined,
  options?: Intl.DateTimeFormatOptions,
): string {
  if (value === null || value === undefined || value === "") return "—";
  const date = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(date.getTime())) return typeof value === "string" ? value : "—";
  return date.toLocaleTimeString(activeLocale, options);
}
