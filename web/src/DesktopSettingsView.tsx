/**
 * Standalone Web settings view for Product Hub.
 *
 * Derived from GeeFox Desktop (`geefox-desktop/src/DesktopSettingsView.tsx`,
 * Copyright (c) 2026 Yansong Zhu) under the GeeFox Dual License (Non-Commercial Source License v1.0).
 * Modified 2026-12-09 for standalone Web mode (removed built-in Agent LLM config tab,
 * desktop auto-updater, and Electron-only OS window/tray controls).
 */

import { useEffect, useRef, useState } from "react";
import { InputNumber, Modal, Switch, Tabs } from "@arco-design/web-react";
import { AlertTriangle, CheckCircle2, Database, LoaderCircle, Monitor, Moon, PanelLeft, PanelTop, Save, Settings2, Sun, XCircle } from "lucide-react";
import { StudioButton } from "@/components/ui/StudioButton";
import { StudioSelect } from "@/components/ui/StudioSelect";
import { SETTINGS_SAVED_TITLE, type OperationNotice } from "./DesktopNotice";
import { DesktopPageHeading } from "./DesktopPageHeading";
import { GeoIpAcceleratorCard } from "./GeoIpAcceleratorCard";
import type { DesktopGeneralSettings, DesktopPage, DesktopTheme } from "./desktopPreferences";
import { resolveLocale, SUPPORTED_LOCALES, useI18n, type LanguagePreference } from "@/i18n";
import type { DesktopSchedulerSettings, RecurringMisfirePolicy } from "./scheduleTypes";
import {
  OUTPUT_TARGET_KIND_LABELS,
  type OutputTargetKind,
  type OutputTargetProfile,
  type StorageConfigDraft,
  type StorageEngine,
  type StorageStatus,
} from "./dataCenterTypes";

export type WebSettingsTab = "general" | "editor" | "task" | "storage" | "about";

const THEME_OPTIONS = [
  { value: "system", label: "跟随系统", Icon: Monitor },
  { value: "light", label: "浅色", Icon: Sun },
  { value: "dark", label: "深色", Icon: Moon },
] as const;

const MENU_POSITION_OPTIONS = [
  { value: "left", label: "左侧", Icon: PanelLeft },
  { value: "top", label: "顶部", Icon: PanelTop },
] as const;

function storageDraftFromStatus(status: StorageStatus | null | undefined): StorageConfigDraft {
  const cfg = status?.config;
  return {
    engine: cfg?.engine ?? "sqlite",
    host: cfg?.host ?? "127.0.0.1",
    port: cfg?.port ?? (cfg?.engine === "postgresql" ? 5432 : 3306),
    database: cfg?.database ?? "geefox",
    username: cfg?.username ?? "",
    password: "",
    clearPassword: false,
    ssl: Boolean(cfg?.ssl),
    tablePrefix: cfg?.tablePrefix ?? "",
  };
}

export default function DesktopSettingsView({
  general,
  startupMenus,
  dataDir,
  maxParallel,
  captureStepScreenshots,
  schedulerSettings,
  storageStatus,
  outputTargets,
  initialTab,
  onChangeLanguage,
  onSaveGeneral,
  onSaveTaskSettings,
  onPreviewTheme,
  onNotice,
  onStorageUpdated,
  onOpenOutputTargets,
}: {
  general: DesktopGeneralSettings;
  startupMenus: ReadonlyArray<{ id: DesktopPage; label: string }>;
  dataDir?: string;
  maxParallel: number;
  captureStepScreenshots: boolean;
  schedulerSettings: DesktopSchedulerSettings;
  storageStatus?: StorageStatus | null;
  outputTargets?: OutputTargetProfile[];
  initialTab?: { tab: WebSettingsTab; seq: number } | null;
  onChangeLanguage?: (lang: LanguagePreference) => void;
  onSaveGeneral: (settings: DesktopGeneralSettings) => void;
  onSaveTaskSettings: (settings: {
    maxParallel?: number;
    captureStepScreenshots?: boolean;
    schedulerSettings?: Partial<DesktopSchedulerSettings>;
  }) => Promise<void>;
  onPreviewTheme: (theme: DesktopTheme | null) => void;
  onNotice: (notice: OperationNotice) => void;
  onStorageUpdated?: (status: StorageStatus) => void;
  onOpenOutputTargets?: (kind?: OutputTargetKind) => void;
}) {
  const { t, translateRuntimeMessage } = useI18n();
  const systemResolvedLocale = resolveLocale("system");
  const [tab, setTab] = useState<WebSettingsTab>(() => initialTab?.tab ?? "general");
  const [storageDraft, setStorageDraft] = useState<StorageConfigDraft>(() => storageDraftFromStatus(storageStatus));
  const storageDirtyRef = useRef(false);
  const updateStorageDraft = (updater: (prev: StorageConfigDraft) => StorageConfigDraft) => {
    storageDirtyRef.current = true;
    setStorageDraft(updater);
  };
  const [storageMigrate, setStorageMigrate] = useState(true);
  const [storageBusy, setStorageBusy] = useState<"test" | "apply" | null>(null);
  const [storageConfirmOpen, setStorageConfirmOpen] = useState(false);
  const [storageTestResult, setStorageTestResult] = useState<{ ok: boolean; text: string } | null>(null);
  const [draft, setDraft] = useState<Partial<DesktopGeneralSettings>>({});
  const [draftLimit, setDraftLimit] = useState<number | null>();
  const [draftStepScreenshots, setDraftStepScreenshots] = useState<boolean | undefined>();
  const [draftScheduler, setDraftScheduler] = useState<Partial<DesktopSchedulerSettings>>({});
  const [saving, setSaving] = useState(false);

  const settings = { ...general, ...draft };
  const limit = draftLimit === undefined ? maxParallel : draftLimit;
  const stepScreenshots = draftStepScreenshots === undefined ? captureStepScreenshots : draftStepScreenshots;
  const effectiveScheduler: DesktopSchedulerSettings = { ...schedulerSettings, ...draftScheduler };
  const generalChanged =
    settings.theme !== general.theme ||
    settings.menuPosition !== general.menuPosition ||
    settings.startupPage !== general.startupPage ||
    settings.rememberMenu !== general.rememberMenu ||
    settings.autoSaveWorkflow !== general.autoSaveWorkflow;
  const limitChanged = limit !== maxParallel;
  const screenshotsChanged = stepScreenshots !== captureStepScreenshots;
  const schedulerChanged =
    effectiveScheduler.recurringMisfirePolicy !== schedulerSettings.recurringMisfirePolicy ||
    effectiveScheduler.misfireGraceMinutes !== schedulerSettings.misfireGraceMinutes ||
    effectiveScheduler.detectSleepWakeMisfire !== schedulerSettings.detectSleepWakeMisfire ||
    effectiveScheduler.startupCatchupDelaySec !== schedulerSettings.startupCatchupDelaySec;
  const taskSettingsChanged = limitChanged || screenshotsChanged || schedulerChanged;
  const validLimit = limit !== null && Number.isInteger(limit) && limit >= 1 && limit <= 8;
  const invalid = limitChanged && !validLimit ? t("请在任务执行中输入 1–8 的整数。") : undefined;
  const hasChanges = generalChanged || taskSettingsChanged;
  const canSave = hasChanges && !invalid && !saving;

  useEffect(() => () => onPreviewTheme(null), [onPreviewTheme]);

  useEffect(() => {
    if (initialTab?.tab) setTab(initialTab.tab);
  }, [initialTab?.seq, initialTab?.tab]);

  useEffect(() => {
    if (tab !== "storage") return;
    let cancelled = false;
    void fetch("/api/actuator/desktop/storage", { cache: "no-store" })
      .then((resp) => (resp.ok ? resp.json() : null))
      .then((body) => {
        if (!cancelled && body?.activeEngine) {
          onStorageUpdated?.(body);
        }
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tab]);

  useEffect(() => {
    if (storageStatus && !storageDirtyRef.current) {
      setStorageDraft(storageDraftFromStatus(storageStatus));
    }
  }, [storageStatus]);

  const save = async () => {
    if (!canSave) return;
    setSaving(true);
    let savedAny = false;
    try {
      if (taskSettingsChanged) {
        const schedulerPatch: Partial<DesktopSchedulerSettings> = {};
        if (effectiveScheduler.recurringMisfirePolicy !== schedulerSettings.recurringMisfirePolicy) {
          schedulerPatch.recurringMisfirePolicy = effectiveScheduler.recurringMisfirePolicy;
        }
        if (effectiveScheduler.misfireGraceMinutes !== schedulerSettings.misfireGraceMinutes) {
          schedulerPatch.misfireGraceMinutes = effectiveScheduler.misfireGraceMinutes;
        }
        if (effectiveScheduler.detectSleepWakeMisfire !== schedulerSettings.detectSleepWakeMisfire) {
          schedulerPatch.detectSleepWakeMisfire = effectiveScheduler.detectSleepWakeMisfire;
        }
        if (effectiveScheduler.startupCatchupDelaySec !== schedulerSettings.startupCatchupDelaySec) {
          schedulerPatch.startupCatchupDelaySec = effectiveScheduler.startupCatchupDelaySec;
        }
        await onSaveTaskSettings({
          ...(limitChanged && limit !== null ? { maxParallel: limit } : {}),
          ...(screenshotsChanged ? { captureStepScreenshots: stepScreenshots } : {}),
          ...(Object.keys(schedulerPatch).length ? { schedulerSettings: schedulerPatch } : {}),
        });
        setDraftLimit(undefined);
        setDraftStepScreenshots(undefined);
        setDraftScheduler({});
        savedAny = true;
      }
      if (generalChanged) {
        onSaveGeneral(settings);
        setDraft({});
        onPreviewTheme(null);
      }
      onNotice({ state: "success", title: t(SETTINGS_SAVED_TITLE) });
    } catch (error) {
      onNotice({
        state: "error",
        title: savedAny ? t("部分设置未保存") : t("保存设置失败"),
        detail: error instanceof Error ? translateRuntimeMessage(error.message) : undefined,
      });
    } finally {
      setSaving(false);
    }
  };

  const handleEnginePick = (nextEngine: StorageEngine) => {
    setStorageTestResult(null);
    updateStorageDraft((prev) => ({
      ...prev,
      engine: nextEngine,
      port:
        nextEngine === "postgresql" && (prev.port === 3306 || !prev.port)
          ? 5432
          : nextEngine === "mysql" && (prev.port === 5432 || !prev.port)
            ? 3306
            : prev.port || 3306,
    }));
  };

  const runStorageTest = async () => {
    setStorageBusy("test");
    setStorageTestResult(null);
    try {
      const resp = await fetch("/api/actuator/desktop/storage/test", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...storageDraft, migrateData: storageMigrate }),
      });
      const body = await resp.json().catch(() => null);
      if (!resp.ok) {
        throw new Error(body?.detail ? translateRuntimeMessage(body.detail) : t("数据库连接测试失败"));
      }
      setStorageTestResult({ ok: true, text: `${body.version || translateRuntimeMessage(body.summary)} · ${body.latencyMs} ms` });
    } catch (err) {
      setStorageTestResult({
        ok: false,
        text: err instanceof Error ? translateRuntimeMessage(err.message) : translateRuntimeMessage(String(err)),
      });
    } finally {
      setStorageBusy(null);
    }
  };

  const applyStorageEngine = async () => {
    setStorageBusy("apply");
    try {
      const resp = await fetch("/api/actuator/desktop/storage", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...storageDraft, migrateData: storageMigrate }),
      });
      const body = await resp.json().catch(() => null);
      if (!resp.ok) {
        throw new Error(body?.detail ? translateRuntimeMessage(body.detail) : t("切换存储引擎失败"));
      }
      setStorageConfirmOpen(false);
      storageDirtyRef.current = false;
      setStorageDraft(storageDraftFromStatus(body));
      setStorageTestResult({ ok: true, text: t("已启用 {summary}", { summary: t(translateRuntimeMessage(body.activeSummary)) }) });
      onStorageUpdated?.(body);
      onNotice({ state: "success", title: t("全局存储引擎已切换为 {summary}", { summary: t(translateRuntimeMessage(body.activeSummary)) }) });
    } catch (err) {
      onNotice({
        state: "error",
        title: t("切换存储引擎失败"),
        detail: err instanceof Error ? translateRuntimeMessage(err.message) : translateRuntimeMessage(String(err)),
      });
    } finally {
      setStorageBusy(null);
    }
  };

  return (
    <section className="desktop-page-view desktop-settings-view" aria-label={t("设置")}>
      <DesktopPageHeading title={t("设置")} description={t("调整界面外观、编排保存、任务并发、调度策略与数据存储引擎。")}>
        <StudioButton className="studio-button primary-button" disabled={!canSave} aria-busy={saving} title={invalid} onClick={() => void save()}>
          {saving ? <LoaderCircle size={14} className="motion-safe:animate-spin" aria-hidden="true" /> : <Save size={14} aria-hidden="true" />}
          <span>{t("保存设置")}</span>
        </StudioButton>
      </DesktopPageHeading>

      <Tabs className="desktop-settings-tabs" activeTab={tab} onChange={(next) => setTab(next as WebSettingsTab)}>
        <Tabs.TabPane key="general" title={t("通用")}>
          <div className="desktop-settings-groups">
            <section aria-labelledby="desktop-settings-appearance">
              <h3 id="desktop-settings-appearance">{t("外观")}</h3>
              <div className="desktop-settings-group">
                <div className="desktop-settings-row">
                  <strong id="desktop-settings-theme-label">{t("界面主题")}</strong>
                  <div className="canvas-view-tabs desktop-settings-theme" role="group" aria-labelledby="desktop-settings-theme-label">
                    {THEME_OPTIONS.map(({ value, label, Icon }) => (
                      <StudioButton
                        className="canvas-view-tab"
                        key={value}
                        aria-pressed={settings.theme === value}
                        disabled={saving}
                        onClick={() => {
                          setDraft((current) => ({ ...current, theme: value }));
                          onPreviewTheme(value);
                        }}
                      >
                        <Icon size={13} aria-hidden="true" />
                        <span>{t(label)}</span>
                      </StudioButton>
                    ))}
                  </div>
                </div>
                <div className="desktop-settings-row">
                  <div>
                    <label htmlFor="desktop-settings-language"><strong>{t("界面语言")}</strong></label>
                    <p id="desktop-settings-language-help">{t("切换界面显示语言；默认跟随浏览器语言，选择后立即生效。")}</p>
                  </div>
                  <StudioSelect
                    id="desktop-settings-language"
                    aria-label={t("界面语言")}
                    aria-describedby="desktop-settings-language-help"
                    value={general.language}
                    disabled={saving}
                    style={{ width: 184 }}
                    onChange={(nextLang: LanguagePreference) => {
                      setDraft((current) => ({ ...current, language: nextLang }));
                      onChangeLanguage?.(nextLang);
                    }}
                  >
                    <StudioSelect.Option value="system">
                      {t("跟随系统（{lang}）", { lang: systemResolvedLocale === "zh-CN" ? "简体中文" : "English" })}
                    </StudioSelect.Option>
                    {SUPPORTED_LOCALES.map((loc) => (
                      <StudioSelect.Option key={loc.code} value={loc.code}>{loc.label}</StudioSelect.Option>
                    ))}
                  </StudioSelect>
                </div>
                <div className="desktop-settings-row">
                  <div>
                    <strong id="desktop-settings-menu-pos-label">{t("菜单位置")}</strong>
                    <p id="desktop-settings-menu-pos-help">{t("选择左侧或顶部悬浮导航菜单。")}</p>
                  </div>
                  <div className="canvas-view-tabs desktop-settings-theme" role="group" aria-labelledby="desktop-settings-menu-pos-label">
                    {MENU_POSITION_OPTIONS.map(({ value, label, Icon }) => (
                      <StudioButton
                        className="canvas-view-tab"
                        key={value}
                        aria-pressed={settings.menuPosition === value}
                        disabled={saving}
                        onClick={() => setDraft((current) => ({ ...current, menuPosition: value }))}
                      >
                        <Icon size={13} aria-hidden="true" />
                        <span>{t(label)}</span>
                      </StudioButton>
                    ))}
                  </div>
                </div>
              </div>
            </section>

            <section aria-labelledby="desktop-settings-startup">
              <h3 id="desktop-settings-startup">{t("启动与导航")}</h3>
              <div className="desktop-settings-group">
                <div className="desktop-settings-row">
                  <div>
                    <label htmlFor="desktop-settings-start-page"><strong>{t("默认打开页面")}</strong></label>
                    <p id="desktop-settings-start-help">{t("进入控制台后默认展示的页面。")}</p>
                  </div>
                  <StudioSelect
                    id="desktop-settings-start-page"
                    aria-label={t("默认打开页面")}
                    value={settings.startupPage}
                    disabled={saving}
                    style={{ width: 152 }}
                    onChange={(startupPage: DesktopGeneralSettings["startupPage"]) => setDraft((current) => ({ ...current, startupPage }))}
                  >
                    {startupMenus.map(({ id, label }) => (
                      <StudioSelect.Option key={id} value={id}>{t(label)}</StudioSelect.Option>
                    ))}
                    <StudioSelect.Option value="last">{t("上次打开的页面")}</StudioSelect.Option>
                  </StudioSelect>
                </div>
                <div className="desktop-settings-row">
                  <div>
                    <strong id="desktop-settings-remember-label">{t("记住菜单展开状态")}</strong>
                    <p id="desktop-settings-remember-help">{t("刷新页面时保留导航栏展开状态。")}</p>
                  </div>
                  <Switch
                    aria-labelledby="desktop-settings-remember-label"
                    checked={settings.rememberMenu}
                    disabled={saving}
                    onChange={(rememberMenu) => setDraft((current) => ({ ...current, rememberMenu }))}
                  />
                </div>
              </div>
            </section>

            <section aria-labelledby="desktop-settings-storage">
              <h3 id="desktop-settings-storage">{t("数据目录")}</h3>
              <div className="desktop-settings-group">
                <div className="desktop-settings-row">
                  <div className="desktop-settings-data-location">
                    <strong>{t("服务数据目录")}</strong>
                    {dataDir ? <code className="desktop-settings-path">{dataDir}</code> : <span>{t("等待后端服务")}</span>}
                  </div>
                </div>
              </div>
            </section>
          </div>
        </Tabs.TabPane>

        <Tabs.TabPane key="editor" title={t("流程编排")}>
          <div className="desktop-settings-groups">
            <section aria-labelledby="desktop-settings-workflow-editor">
              <h3 id="desktop-settings-workflow-editor">{t("画布与保存")}</h3>
              <div className="desktop-settings-group">
                <div className="desktop-settings-row">
                  <div>
                    <strong id="desktop-settings-auto-save-label">{t("自动保存")}</strong>
                    <p id="desktop-settings-auto-save-help">{t("在编排流程时，流程发生变更立即自动保存。")}</p>
                  </div>
                  <Switch
                    aria-labelledby="desktop-settings-auto-save-label"
                    checked={settings.autoSaveWorkflow}
                    disabled={saving}
                    onChange={(enabled) => setDraft((current) => ({ ...current, autoSaveWorkflow: enabled }))}
                  />
                </div>
              </div>
            </section>
          </div>
        </Tabs.TabPane>

        <Tabs.TabPane key="task" title={t("任务执行")}>
          <div className="desktop-settings-groups">
            <section aria-labelledby="desktop-settings-task-basic">
              <h3 id="desktop-settings-task-basic">{t("基础执行")}</h3>
              <div className="desktop-settings-group">
                <div className="desktop-settings-row">
                  <div>
                    <label htmlFor="desktop-settings-parallelism"><strong>{t("并发上限")}</strong></label>
                    <p id="desktop-settings-parallelism-help">{t("可输入 1–8 的整数。超过上限的任务会自动排队。")}</p>
                  </div>
                  <InputNumber
                    id="desktop-settings-parallelism"
                    aria-label={t("并发上限")}
                    className="desktop-settings-parallelism"
                    value={limit ?? undefined}
                    min={1}
                    max={8}
                    precision={0}
                    step={1}
                    disabled={saving}
                    onChange={(value) => setDraftLimit(value ?? null)}
                  />
                </div>
                <div className="desktop-settings-row">
                  <div>
                    <strong id="desktop-settings-screenshots-label">{t("浏览器步骤截图")}</strong>
                    <p id="desktop-settings-screenshots-help">{t("仅对浏览器流程生效；无浏览器流程自动跳过截图。")}</p>
                  </div>
                  <Switch
                    aria-labelledby="desktop-settings-screenshots-label"
                    checked={stepScreenshots}
                    disabled={saving}
                    onChange={(enabled) => setDraftStepScreenshots(enabled)}
                  />
                </div>
              </div>
            </section>

            <section aria-labelledby="desktop-settings-geoip-accel">
              <h3 id="desktop-settings-geoip-accel">{t("IPGEO 地理指纹解析加速")}</h3>
              <div className="desktop-settings-group">
                <GeoIpAcceleratorCard onNotice={onNotice} />
              </div>
            </section>

            <section aria-labelledby="desktop-settings-schedule-dispatch">
              <h3 id="desktop-settings-schedule-dispatch">{t("计划任务调度")}</h3>
              <div className="desktop-settings-group">
                <div className="desktop-settings-row">
                  <div>
                    <label htmlFor="desktop-settings-recurring-misfire"><strong>{t("周期计划离线错过策略")}</strong></label>
                    <p id="desktop-settings-recurring-misfire-help">{t("服务离线导致周期任务错过触发时，重启后的处理策略。")}</p>
                  </div>
                  <StudioSelect
                    id="desktop-settings-recurring-misfire"
                    aria-label={t("周期计划离线错过策略")}
                    value={effectiveScheduler.recurringMisfirePolicy}
                    disabled={saving}
                    style={{ width: 232 }}
                    onChange={(recurringMisfirePolicy: RecurringMisfirePolicy) =>
                      setDraftScheduler((current) => ({ ...current, recurringMisfirePolicy }))
                    }
                  >
                    <StudioSelect.Option value="skip">{t("跳过错过，等待下次（默认）")}</StudioSelect.Option>
                    <StudioSelect.Option value="run_once_if_within">{t("宽限期内自动合并补跑 1 次")}</StudioSelect.Option>
                    <StudioSelect.Option value="ask">{t("启动后提醒，由我确认是否补跑")}</StudioSelect.Option>
                  </StudioSelect>
                </div>

                <div className="desktop-settings-row">
                  <div>
                    <label htmlFor="desktop-settings-misfire-grace"><strong>{t("自动补跑宽限时长")}</strong></label>
                    <p id="desktop-settings-misfire-grace-help">{t("仅在距最近一次应触发不超过该时长时自动补跑。")}</p>
                  </div>
                  <StudioSelect
                    id="desktop-settings-misfire-grace"
                    aria-label={t("自动补跑宽限时长")}
                    value={String(effectiveScheduler.misfireGraceMinutes)}
                    disabled={saving}
                    style={{ width: 172 }}
                    onChange={(value: string) =>
                      setDraftScheduler((current) => ({ ...current, misfireGraceMinutes: Number(value) }))
                    }
                  >
                    <StudioSelect.Option value="15">{t("15 分钟")}</StudioSelect.Option>
                    <StudioSelect.Option value="30">{t("30 分钟（默认）")}</StudioSelect.Option>
                    <StudioSelect.Option value="120">{t("2 小时")}</StudioSelect.Option>
                    <StudioSelect.Option value="1440">{t("24 小时")}</StudioSelect.Option>
                    <StudioSelect.Option value="0">{t("不限制时长")}</StudioSelect.Option>
                  </StudioSelect>
                </div>

                <div className="desktop-settings-row">
                  <div>
                    <strong id="desktop-settings-sleep-wake-label">{t("休眠唤醒迟到检测")}</strong>
                    <p id="desktop-settings-sleep-wake-help">{t("延迟超过 1 分钟时按离线错过策略处理。")}</p>
                  </div>
                  <Switch
                    id="desktop-settings-sleep-wake"
                    aria-labelledby="desktop-settings-sleep-wake-label"
                    checked={effectiveScheduler.detectSleepWakeMisfire}
                    disabled={saving}
                    onChange={(detectSleepWakeMisfire) =>
                      setDraftScheduler((current) => ({ ...current, detectSleepWakeMisfire }))
                    }
                  />
                </div>

                <div className="desktop-settings-row">
                  <div>
                    <label htmlFor="desktop-settings-catchup-delay"><strong>{t("启动补跑缓冲延迟")}</strong></label>
                    <p id="desktop-settings-catchup-delay-help">{t("等待服务与网络就绪后再启动首个补跑任务。")}</p>
                  </div>
                  <StudioSelect
                    id="desktop-settings-catchup-delay"
                    aria-label={t("启动补跑缓冲延迟")}
                    value={String(effectiveScheduler.startupCatchupDelaySec)}
                    disabled={saving}
                    style={{ width: 172 }}
                    onChange={(value: string) =>
                      setDraftScheduler((current) => ({ ...current, startupCatchupDelaySec: Number(value) }))
                    }
                  >
                    <StudioSelect.Option value="0">{t("不延迟（默认）")}</StudioSelect.Option>
                    <StudioSelect.Option value="10">{t("延迟 10 秒")}</StudioSelect.Option>
                    <StudioSelect.Option value="15">{t("延迟 15 秒")}</StudioSelect.Option>
                    <StudioSelect.Option value="30">{t("延迟 30 秒")}</StudioSelect.Option>
                    <StudioSelect.Option value="60">{t("延迟 60 秒")}</StudioSelect.Option>
                  </StudioSelect>
                </div>
              </div>
            </section>
          </div>
        </Tabs.TabPane>

        <Tabs.TabPane key="storage" title={t("数据存储")}>
          <div className="desktop-settings-groups">
            {storageStatus?.warning && (
              <div className="desktop-storage-warning" role="alert">
                <AlertTriangle size={15} />
                <span>{translateRuntimeMessage(storageStatus.warning)}</span>
              </div>
            )}

            <section aria-labelledby="desktop-settings-storage-engine">
              <h3 id="desktop-settings-storage-engine">{t("全局工作台存储引擎")}</h3>
              <div className="desktop-settings-group">
                <div className="desktop-settings-row">
                  <div>
                    <strong>{t("当前生效引擎")}</strong>
                    <p>{t("存储流程定义、任务执行历史、计划任务以及数据中心入库记录。")}</p>
                  </div>
                  <div className="flex items-center gap-2 flex-wrap justify-end">
                    <span className="desktop-badge desktop-badge-accent">
                      <Database size={12} />
                      <span>{storageStatus?.activeSummary ? t(translateRuntimeMessage(storageStatus.activeSummary)) : t("本地 SQLite")}</span>
                    </span>
                    {storageStatus?.tableCounts && (
                      <span className="desktop-badge desktop-badge-neutral tabular-nums">
                        {t("数据中心 {records} 条 · 流程 {rules} 个", {
                          records: storageStatus.tableCounts.emitted_records ?? 0,
                          rules: storageStatus.tableCounts.rules ?? 0,
                        })}
                      </span>
                    )}
                  </div>
                </div>

                <div className="desktop-settings-row">
                  <div>
                    <strong id="desktop-storage-engine-label">{t("选择存储引擎")}</strong>
                    <p>{t("默认为本地 SQLite；可切换至 MySQL 或 PostgreSQL。")}</p>
                  </div>
                  <div className="canvas-view-tabs desktop-settings-theme" role="group" aria-labelledby="desktop-storage-engine-label">
                    {([
                      { value: "sqlite", label: "本地 SQLite" },
                      { value: "mysql", label: "MySQL" },
                      { value: "postgresql", label: "PostgreSQL" },
                    ] as const).map((item) => (
                      <StudioButton
                        key={item.value}
                        className="canvas-view-tab"
                        aria-pressed={storageDraft.engine === item.value}
                        disabled={storageBusy !== null}
                        onClick={() => handleEnginePick(item.value)}
                      >
                        <span>{item.value === "sqlite" ? t(item.label) : item.label}</span>
                      </StudioButton>
                    ))}
                  </div>
                </div>

                {storageDraft.engine === "sqlite" ? (
                  <div className="desktop-settings-row">
                    <div>
                      <strong>{t("SQLite 数据库文件")}</strong>
                      <p>{t("轻量零配置，所有工作台与采集结果本地单文件持久化。")}</p>
                    </div>
                    <code className="desktop-settings-path">{storageStatus?.dbPath || (dataDir ? `${dataDir}/desktop.db` : "desktop.db")}</code>
                  </div>
                ) : (
                  <div className="desktop-storage-remote-form">
                    <div className="desktop-storage-grid">
                      <div className="desktop-connector-field">
                        <label htmlFor="storage-host-input">{t("主机地址 Host")}</label>
                        <input
                          id="storage-host-input"
                          className="desktop-field-input"
                          value={storageDraft.host}
                          disabled={storageBusy !== null}
                          onChange={(e) => updateStorageDraft((d) => ({ ...d, host: e.target.value }))}
                        />
                      </div>
                      <div className="desktop-connector-field">
                        <label htmlFor="storage-port-input">{t("端口 Port")}</label>
                        <input
                          id="storage-port-input"
                          type="number"
                          className="desktop-field-input"
                          value={storageDraft.port}
                          disabled={storageBusy !== null}
                          onChange={(e) =>
                            updateStorageDraft((d) => ({
                              ...d,
                              port: Number(e.target.value || (d.engine === "postgresql" ? 5432 : 3306)),
                            }))
                          }
                        />
                      </div>
                      <div className="desktop-connector-field">
                        <label htmlFor="storage-db-input">{t("数据库名 Database")}</label>
                        <input
                          id="storage-db-input"
                          className="desktop-field-input"
                          value={storageDraft.database}
                          disabled={storageBusy !== null}
                          onChange={(e) => updateStorageDraft((d) => ({ ...d, database: e.target.value }))}
                        />
                      </div>
                      <div className="desktop-connector-field">
                        <label htmlFor="storage-user-input">{t("用户名 Username")}</label>
                        <input
                          id="storage-user-input"
                          className="desktop-field-input"
                          value={storageDraft.username}
                          disabled={storageBusy !== null}
                          onChange={(e) => updateStorageDraft((d) => ({ ...d, username: e.target.value }))}
                        />
                      </div>
                      <div className="desktop-connector-field">
                        <label htmlFor="storage-pw-input">{t("密码 Password")}</label>
                        <input
                          id="storage-pw-input"
                          type="password"
                          className="desktop-field-input"
                          placeholder={storageStatus?.config?.hasPassword ? t("已保存密码，留空保持不变") : t("请输入数据库密码")}
                          value={storageDraft.password}
                          disabled={storageBusy !== null}
                          onChange={(e) => updateStorageDraft((d) => ({ ...d, password: e.target.value }))}
                        />
                      </div>
                      <div className="desktop-connector-field">
                        <label htmlFor="storage-prefix-input">{t("表名前缀 (可选)")}</label>
                        <input
                          id="storage-prefix-input"
                          className="desktop-field-input"
                          placeholder={t("例如 gf_")}
                          value={storageDraft.tablePrefix}
                          disabled={storageBusy !== null}
                          onChange={(e) => updateStorageDraft((d) => ({ ...d, tablePrefix: e.target.value }))}
                        />
                      </div>
                    </div>
                    <div className="desktop-schedule-toggle-row">
                      <span>{t("启用 TLS/SSL 加密连接")}</span>
                      <Switch
                        size="small"
                        checked={storageDraft.ssl}
                        disabled={storageBusy !== null}
                        onChange={(ssl) => updateStorageDraft((d) => ({ ...d, ssl }))}
                      />
                    </div>
                  </div>
                )}

                <div className="desktop-settings-row">
                  <div>
                    <strong id="desktop-storage-migrate-label">{t("切换时迁移现有数据")}</strong>
                    <p>{t("将当前流程、任务、计划、连接器与采集记录复制到目标数据库。")}</p>
                  </div>
                  <Switch
                    aria-labelledby="desktop-storage-migrate-label"
                    checked={storageMigrate}
                    disabled={storageBusy !== null}
                    onChange={setStorageMigrate}
                  />
                </div>

                {storageTestResult && (
                  <div className={`desktop-connector-test-banner mx-4 my-2 ${storageTestResult.ok ? "is-ok" : "is-error"}`} role="status">
                    {storageTestResult.ok ? <CheckCircle2 size={14} /> : <XCircle size={14} />}
                    <span>{storageTestResult.text}</span>
                  </div>
                )}

                <div className="desktop-settings-row">
                  <div>
                    <strong>{t("测试并切换引擎")}</strong>
                    <p>{t("测试连通性确认无误后再切换存储引擎。")}</p>
                  </div>
                  <div className="flex items-center gap-2">
                    <StudioButton className="studio-button" disabled={storageBusy !== null} onClick={() => void runStorageTest()}>
                      {storageBusy === "test" ? <LoaderCircle size={13} className="animate-spin" /> : null}
                      <span>{storageBusy === "test" ? t("测试中…") : t("测试连接")}</span>
                    </StudioButton>
                    <StudioButton className="studio-button primary-button" disabled={storageBusy !== null} onClick={() => setStorageConfirmOpen(true)}>
                      <span>{storageBusy === "apply" ? t("切换中…") : t("应用存储引擎")}</span>
                    </StudioButton>
                  </div>
                </div>
              </div>
            </section>

            <section aria-labelledby="desktop-settings-connectors">
              <h3 id="desktop-settings-connectors">{t("外部输出连接器 (标准结果输出可选目标)")}</h3>
              <div className="desktop-settings-group">
                <div className="desktop-settings-row">
                  <div>
                    <strong>{t("已配置消息队列与 Webhook ({count})", { count: outputTargets?.length ?? 0 })}</strong>
                    <p>{t("在「标准结果输出」节点中选择已配置的外部推送目标。")}</p>
                  </div>
                  <StudioButton className="studio-button primary-button" onClick={() => onOpenOutputTargets?.()}>
                    <Settings2 size={14} />
                    <span>{t("管理连接器")}</span>
                  </StudioButton>
                </div>
                {outputTargets && outputTargets.length > 0 && (
                  <div className="desktop-settings-connector-summary">
                    {outputTargets.map((item) => (
                      <div key={item.id} className="desktop-settings-connector-pill" onClick={() => onOpenOutputTargets?.(item.kind)}>
                        <span className="desktop-badge desktop-badge-neutral">{t(OUTPUT_TARGET_KIND_LABELS[item.kind])}</span>
                        <strong className="text-xs">{item.name}</strong>
                        <span className="text-xs text-[var(--muted)] truncate">{item.summary}</span>
                        {item.isDefault && <span className="desktop-badge desktop-badge-accent">{t("默认")}</span>}
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </section>
          </div>
        </Tabs.TabPane>

        <Tabs.TabPane key="about" title={t("关于")}>
          <div className="desktop-settings-groups">
            <section aria-labelledby="desktop-settings-about-info">
              <h3 id="desktop-settings-about-info">{t("平台与许可信息")}</h3>
              <div className="desktop-settings-group">
                <div className="desktop-settings-row">
                  <div>
                    <strong>Product Hub Web</strong>
                    <p>{t("独立 Web 数据流编排与执行控制台，支持通过 MCP 插件与 Codex / Claude Code 协同编排。")}</p>
                  </div>
                  <span className="desktop-badge desktop-badge-accent">v0.1.0</span>
                </div>
                <div className="desktop-settings-row">
                  <div>
                    <strong>{t("上游来源与非商用许可")}</strong>
                    <p>{t("基于 GeeFox（Copyright © 2026 Yansong Zhu）核心改编，遵循 GeeFox Non-Commercial Source License v1.0（仅限非商用）。")}</p>
                  </div>
                </div>
              </div>
            </section>
          </div>
        </Tabs.TabPane>
      </Tabs>

      {storageConfirmOpen && (
        <Modal
          visible
          alignCenter
          className="workbench-modal"
          title={t("应用工作台存储引擎")}
          closable={storageBusy !== "apply"}
          maskClosable={storageBusy !== "apply"}
          onCancel={() => {
            if (storageBusy !== "apply") setStorageConfirmOpen(false);
          }}
          footer={
            <div className="workflow-delete-actions">
              <StudioButton className="studio-button" disabled={storageBusy === "apply"} onClick={() => setStorageConfirmOpen(false)}>
                {t("取消")}
              </StudioButton>
              <StudioButton className="studio-button primary-button" disabled={storageBusy === "apply"} onClick={() => void applyStorageEngine()}>
                {storageBusy === "apply" && <LoaderCircle size={14} className="motion-safe:animate-spin" aria-hidden="true" />}
                {storageBusy === "apply" ? t("正在切换…") : t("确认应用")}
              </StudioButton>
            </div>
          }
        >
          <p className="m-0">
            {t("确认将全局存储引擎切换至")}{" "}
            <strong>
              {storageDraft.engine === "sqlite"
                ? t("本地 SQLite")
                : `${storageDraft.engine === "mysql" ? "MySQL" : "PostgreSQL"} (${storageDraft.host}:${storageDraft.port}/${storageDraft.database})`}
            </strong>
            {t("？")}
          </p>
          <p className="mt-2 text-xs text-[var(--muted)]">
            {storageMigrate
              ? t("将在目标数据库自动初始化所需表结构，并把当前工作台流程、任务、计划、连接器与数据中心采集记录迁移过去。")
              : t("将在目标数据库初始化空表结构（不迁移当前数据）；之后标准结果输出的默认入库将直接写入新数据库。")}
          </p>
        </Modal>
      )}
    </section>
  );
}
