import { readPreference, savePreference } from "@/engine/appearance";
import { normalizeLanguagePreference, type LanguagePreference } from "@/i18n";

export type DesktopPage = "rules" | "tasks" | "schedules" | "data" | "attributes" | "runtime" | "proxies" | "settings";
export type DesktopTheme = "system" | "light" | "dark";
export type DesktopMenuPosition = "left" | "top";
export type DesktopCloseBehavior = "minimize" | "quit";

export interface DesktopGeneralSettings {
  theme: DesktopTheme;
  language: LanguagePreference;
  menuPosition: DesktopMenuPosition;
  gpuAcceleration: boolean;
  startupPage: DesktopPage | "last";
  rememberMenu: boolean;
  closeBehavior: DesktopCloseBehavior;
  launchOnStartup: boolean;
  autoSaveWorkflow: boolean;
}

const GENERAL_SETTINGS_KEY = "desktop.general";
const MIGRATION_NOTICE_KEY = "geefox.desktop.data-migration";

export function rememberDataMigration(result: { dataDir: string; warning?: string }) {
  try { sessionStorage.setItem(MIGRATION_NOTICE_KEY, JSON.stringify(result)); }
  catch { /* Reload still reconnects to the migrated backend. */ }
}

export function readDataMigrationNotice(): { dataDir: string; warning?: string } | null {
  try {
    const data = JSON.parse(sessionStorage.getItem(MIGRATION_NOTICE_KEY) ?? "null");
    return typeof data?.dataDir === "string"
      ? { dataDir: data.dataDir, warning: typeof data.warning === "string" ? data.warning : undefined } : null;
  } catch {
    return null;
  }
}

export function clearDataMigrationNotice() {
  try { sessionStorage.removeItem(MIGRATION_NOTICE_KEY); }
  catch { /* Session storage can be disabled. */ }
}

export function readDesktopGeneralSettings(): DesktopGeneralSettings {
  let saved: Partial<DesktopGeneralSettings> | null = null;
  try {
    saved = JSON.parse(readPreference(GENERAL_SETTINGS_KEY) ?? "null");
  } catch {
    // A damaged preference falls back to the defaults.
  }
  const theme = saved?.theme;
  return {
    theme: theme === "light" || theme === "dark" ? theme : "system",
    language: normalizeLanguagePreference(saved?.language),
    menuPosition: saved?.menuPosition === "top" ? "top" : "left",
    gpuAcceleration: saved?.gpuAcceleration !== false,
    startupPage: saved?.startupPage === "last" ? "last" : normalizeDesktopPage(saved?.startupPage),
    rememberMenu: saved?.rememberMenu === true,
    closeBehavior: saved?.closeBehavior === "quit" ? "quit" : "minimize",
    launchOnStartup: saved?.launchOnStartup === true,
    autoSaveWorkflow: saved?.autoSaveWorkflow !== false,
  };
}

export function saveDesktopGeneralSettings(settings: DesktopGeneralSettings): boolean {
  const encoded = JSON.stringify(settings);
  savePreference(GENERAL_SETTINGS_KEY, encoded);
  return readPreference(GENERAL_SETTINGS_KEY) === encoded;
}

export function readLastDesktopPage(): DesktopPage {
  return normalizeDesktopPage(readPreference("desktop.last-page"));
}

function normalizeDesktopPage(page: unknown): DesktopPage {
  return page === "tasks" || page === "schedules" || page === "data" || page === "attributes" || page === "runtime" || page === "proxies" || page === "settings" ? page : "rules";
}
