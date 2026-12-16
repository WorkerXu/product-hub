import { useEffect, useMemo, useRef, useState } from "react";
import { DatePicker, Input, InputNumber, Modal, Switch, TimePicker } from "@arco-design/web-react";
import { CalendarClock, Clock, Plus, Sparkles, Trash2 } from "lucide-react";
import { StudioButton } from "@/components/ui/StudioButton";
import { StudioSelect } from "@/components/ui/StudioSelect";
import { useI18n } from "@/i18n";
import type { DesktopRuleRecord, DesktopRuntimeProfile } from "./DesktopViews";
import { formatProxyEndpointLabel, PROXY_DISPATCH_MODE_OPTIONS, type DesktopProxyProfile, type ProxyDispatchMode } from "./proxyTypes";
import type { FieldSchema } from "@/protocol/types";
import {
  formatGraceMinutesLabel,
  formatScheduleDateTime,
  type DesktopScheduleRecord,
  type ScheduleDraftInput,
  type ScheduleMisfirePolicy,
  type ScheduleMode,
  type ScheduleOverlapPolicy,
  type SchedulePreviewResponse,
  type ScheduleTimeWindow,
} from "./scheduleTypes";
import { csrfFetch } from "./csrfClient";

const MODE_TABS: ReadonlyArray<{ value: ScheduleMode; label: string; hint: string }> = [
  { value: "once", label: "单次定时", hint: "在指定日期时间执行一次" },
  { value: "interval", label: "固定间隔", hint: "每隔固定分钟 / 小时 / 天循环" },
  { value: "window_interval", label: "时段窗口循环", hint: "指定日期与每天时段内每隔多久运行" },
  { value: "cron", label: "Cron 表达式", hint: "标准 5 段表达式与模板" },
];

const WEEKDAY_ITEMS: ReadonlyArray<{ value: number; short: string; label: string }> = [
  { value: 1, short: "周一", label: "星期一" },
  { value: 2, short: "周二", label: "星期二" },
  { value: 3, short: "周三", label: "星期三" },
  { value: 4, short: "周四", label: "星期四" },
  { value: 5, short: "周五", label: "星期五" },
  { value: 6, short: "周六", label: "星期六" },
  { value: 7, short: "周日", label: "星期日" },
];

const CRON_PRESETS: ReadonlyArray<{ label: string; expression: string }> = [
  { label: "每天 09:00", expression: "0 9 * * *" },
  { label: "工作日 09:00", expression: "0 9 * * 1-5" },
  { label: "每小时整点", expression: "0 * * * *" },
  { label: "每 30 分钟", expression: "*/30 * * * *" },
  { label: "每周一 09:00", expression: "0 9 * * 1" },
  { label: "每月 1 日 09:00", expression: "0 9 1 * *" },
];

function pad2(n: number): string {
  return String(n).padStart(2, "0");
}

function toLocalDateTimeStr(value: unknown): string {
  if (typeof value !== "string" || !value.trim()) return "";
  const raw = value.trim();
  if (/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/.test(raw)) return raw;
  const parsed = new Date(raw);
  if (Number.isNaN(parsed.getTime())) return raw;
  return `${parsed.getFullYear()}-${pad2(parsed.getMonth() + 1)}-${pad2(parsed.getDate())} ${pad2(parsed.getHours())}:${pad2(parsed.getMinutes())}`;
}

function defaultOnceDateTime(): string {
  const dt = new Date(Date.now() + 15 * 60 * 1000);
  dt.setSeconds(0, 0);
  return `${dt.getFullYear()}-${pad2(dt.getMonth() + 1)}-${pad2(dt.getDate())} ${pad2(dt.getHours())}:${pad2(dt.getMinutes())}`;
}

function parseScheduleInputsFromRecord(fields: FieldSchema[], stored: Record<string, unknown> | undefined): Record<string, string> {
  const result: Record<string, string> = {};
  for (const field of fields) {
    const raw = stored?.[field.name] ?? field.default;
    if (raw === undefined || raw === null) continue;
    result[field.name] = typeof raw === "string" ? raw : JSON.stringify(raw);
  }
  return result;
}

function parseTaskInputsStrict(
  fields: FieldSchema[],
  values: Record<string, string>,
  t: (key: string) => string,
): Record<string, unknown> {
  const result: Record<string, unknown> = {};
  for (const field of fields) {
    const raw = values[field.name] ?? "";
    if (!raw.trim()) {
      if (field.required && field.default == null) {
        throw new Error(t("请填写流程输入「{name}」。").replace("{name}", () => field.name));
      }
      continue;
    }
    switch (field.type) {
      case "boolean":
        result[field.name] = raw === "true";
        break;
      case "number": {
        const value = Number(raw);
        if (!Number.isFinite(value)) {
          throw new Error(t("「{name}」需要有效的数值。").replace("{name}", () => field.name));
        }
        result[field.name] = value;
        break;
      }
      case "object":
      case "array":
      case "any": {
        try {
          const parsed: unknown = JSON.parse(raw);
          if (field.type === "array" && !Array.isArray(parsed)) throw new Error();
          if (field.type === "object" && (!parsed || typeof parsed !== "object" || Array.isArray(parsed))) throw new Error();
          result[field.name] = parsed;
        } catch {
          throw new Error(t("「{name}」需要有效的 JSON 格式。").replace("{name}", () => field.name));
        }
        break;
      }
      default:
        result[field.name] = raw;
    }
  }
  return result;
}

export function ScheduleEditorModal({
  visible,
  rules,
  runtimes,
  activeRuntime,
  proxies = [],
  editingSchedule,
  initialRuleId,
  initialDraft,
  misfireGraceMinutes = 30,
  onCancel,
  onSaved,
}: {
  visible: boolean;
  rules: DesktopRuleRecord[];
  runtimes: DesktopRuntimeProfile[];
  activeRuntime: DesktopRuntimeProfile | null;
  proxies?: DesktopProxyProfile[];
  editingSchedule?: DesktopScheduleRecord | null;
  initialRuleId?: string | null;
  initialDraft?: ScheduleDraftInput | null;
  misfireGraceMinutes?: number;
  onCancel: () => void;
  onSaved: (record: DesktopScheduleRecord, created: boolean) => void;
}) {
  const { t, locale, translateRuntimeMessage } = useI18n();
  const isEditing = Boolean(editingSchedule);
  const [name, setName] = useState("");
  const [ruleId, setRuleId] = useState("");
  const [enabled, setEnabled] = useState(true);
  const [mode, setMode] = useState<ScheduleMode>("cron");

  // Mode configs
  const [onceRunAt, setOnceRunAt] = useState("");
  const [intervalEvery, setIntervalEvery] = useState<number>(30);
  const [intervalUnit, setIntervalUnit] = useState<"minutes" | "hours" | "days">("minutes");
  const [intervalStartAt, setIntervalStartAt] = useState("");
  const [intervalEndAt, setIntervalEndAt] = useState("");

  const [winEvery, setWinEvery] = useState<number>(30);
  const [winUnit, setWinUnit] = useState<"minutes" | "hours">("minutes");
  const [winWeekdays, setWinWeekdays] = useState<number[]>([1, 2, 3, 4, 5]);
  const [winWindows, setWinWindows] = useState<ScheduleTimeWindow[]>([{ start: "09:00", end: "18:00" }]);
  const [winStartDate, setWinStartDate] = useState("");
  const [winEndDate, setWinEndDate] = useState("");

  const [cronExpression, setCronExpression] = useState("0 9 * * *");
  const [cronStartDate, setCronStartDate] = useState("");
  const [cronEndDate, setCronEndDate] = useState("");

  // Execution & boundary policies
  const [runtimeId, setRuntimeId] = useState("");
  const [headlessMode, setHeadlessMode] = useState<"default" | "true" | "false">("default");
  const [proxyMode, setProxyMode] = useState<ProxyDispatchMode>("inherit");
  const [proxyId, setProxyId] = useState("");
  const [taskInputs, setTaskInputs] = useState<Record<string, string>>({});
  const [overlapPolicy, setOverlapPolicy] = useState<ScheduleOverlapPolicy>("skip");
  const [misfirePolicy, setMisfirePolicy] = useState<ScheduleMisfirePolicy>("skip");
  const [jitterSec, setJitterSec] = useState<number>(15);

  const [preview, setPreview] = useState<SchedulePreviewResponse | null>(null);
  const [previewError, setPreviewError] = useState("");
  const [previewLoading, setPreviewLoading] = useState(false);
  const [submitError, setSubmitError] = useState("");
  const [saving, setSaving] = useState(false);

  const rulesRef = useRef(rules);
  rulesRef.current = rules;
  const i18nRef = useRef({ t, translateRuntimeMessage });
  i18nRef.current = { t, translateRuntimeMessage };

  const selectedRule = useMemo(
    () => rules.find((r) => r.id === ruleId) ?? null,
    [rules, ruleId],
  );

  useEffect(() => {
    if (!visible) return;
    setSubmitError("");
    const currentRules = rulesRef.current;
    const sourceConfig = editingSchedule?.config ?? initialDraft?.config ?? {};
    const targetMode: ScheduleMode = editingSchedule?.mode ?? initialDraft?.mode ?? "cron";
    const targetRuleId = editingSchedule?.ruleId ?? initialRuleId ?? currentRules[0]?.id ?? "";
    const targetRule = currentRules.find((r) => r.id === targetRuleId) ?? null;

    setName(editingSchedule?.name ?? initialDraft?.name ?? "");
    setRuleId(targetRuleId);
    setEnabled(editingSchedule ? editingSchedule.enabled : true);
    setMode(targetMode);

    // Initialize every mode section with sensible defaults + source config values
    setOnceRunAt(
      targetMode === "once" && sourceConfig.runAt
        ? toLocalDateTimeStr(sourceConfig.runAt)
        : defaultOnceDateTime(),
    );

    setIntervalEvery(targetMode === "interval" ? Math.max(1, Number(sourceConfig.every || 30)) : 30);
    setIntervalUnit(
      targetMode === "interval" && (sourceConfig.unit === "hours" || sourceConfig.unit === "days")
        ? sourceConfig.unit
        : "minutes",
    );
    setIntervalStartAt(targetMode === "interval" ? toLocalDateTimeStr(sourceConfig.startAt) : "");
    setIntervalEndAt(targetMode === "interval" ? toLocalDateTimeStr(sourceConfig.endAt) : "");

    setWinEvery(targetMode === "window_interval" ? Math.max(1, Number(sourceConfig.every || 30)) : 30);
    setWinUnit(
      targetMode === "window_interval" && sourceConfig.unit === "hours" ? "hours" : "minutes",
    );
    setWinWeekdays(
      targetMode === "window_interval" && Array.isArray(sourceConfig.weekdays) && sourceConfig.weekdays.length
        ? sourceConfig.weekdays.map(Number)
        : [1, 2, 3, 4, 5],
    );
    setWinWindows(
      targetMode === "window_interval" && Array.isArray(sourceConfig.timeWindows) && sourceConfig.timeWindows.length
        ? (sourceConfig.timeWindows as ScheduleTimeWindow[]).map((w) => ({
            start: String(w.start || "09:00"),
            end: String(w.end || "18:00"),
          }))
        : [{ start: "09:00", end: "18:00" }],
    );
    setWinStartDate(targetMode === "window_interval" && typeof sourceConfig.startDate === "string" ? sourceConfig.startDate : "");
    setWinEndDate(targetMode === "window_interval" && typeof sourceConfig.endDate === "string" ? sourceConfig.endDate : "");

    setCronExpression(
      targetMode === "cron" && typeof sourceConfig.expression === "string" && sourceConfig.expression.trim()
        ? sourceConfig.expression
        : "0 9 * * *",
    );
    setCronStartDate(targetMode === "cron" && typeof sourceConfig.startDate === "string" ? sourceConfig.startDate : "");
    setCronEndDate(targetMode === "cron" && typeof sourceConfig.endDate === "string" ? sourceConfig.endDate : "");

    setRuntimeId(editingSchedule?.runtimeId ?? "");
    setHeadlessMode(
      editingSchedule?.headless === true ? "true" : editingSchedule?.headless === false ? "false" : "default",
    );
    setProxyMode(editingSchedule?.proxyMode ?? initialDraft?.proxyMode ?? "inherit");
    setProxyId(editingSchedule?.proxyId ?? initialDraft?.proxyId ?? "");
    setOverlapPolicy(editingSchedule?.overlapPolicy ?? initialDraft?.overlapPolicy ?? "skip");
    setMisfirePolicy(editingSchedule?.misfirePolicy ?? initialDraft?.misfirePolicy ?? "skip");
    setJitterSec(
      sourceConfig.jitterSec !== undefined && sourceConfig.jitterSec !== null
        ? Number(sourceConfig.jitterSec)
        : 15,
    );
    setTaskInputs(
      targetRule
        ? parseScheduleInputsFromRecord(targetRule.workflow.inputs ?? [], editingSchedule?.inputs)
        : {},
    );
  }, [visible, editingSchedule, initialRuleId, initialDraft]);

  const currentConfig = useMemo<Record<string, unknown>>(() => {
    const cleanJitter = Math.min(3600, Math.max(0, Number.isFinite(jitterSec) ? Math.round(jitterSec) : 0));
    if (mode === "once") {
      return { runAt: onceRunAt.trim() };
    }
    if (mode === "interval") {
      return {
        every: Math.max(1, Math.round(intervalEvery || 1)),
        unit: intervalUnit,
        jitterSec: cleanJitter,
        ...(intervalStartAt.trim() ? { startAt: intervalStartAt.trim() } : {}),
        ...(intervalEndAt.trim() ? { endAt: intervalEndAt.trim() } : {}),
      };
    }
    if (mode === "window_interval") {
      return {
        every: Math.max(1, Math.round(winEvery || 1)),
        unit: winUnit,
        weekdays: winWeekdays.length ? winWeekdays : [1, 2, 3, 4, 5, 6, 7],
        timeWindows: winWindows,
        jitterSec: cleanJitter,
        ...(winStartDate.trim() ? { startDate: winStartDate.trim() } : {}),
        ...(winEndDate.trim() ? { endDate: winEndDate.trim() } : {}),
      };
    }
    return {
      expression: cronExpression.trim(),
      jitterSec: cleanJitter,
      ...(cronStartDate.trim() ? { startDate: cronStartDate.trim() } : {}),
      ...(cronEndDate.trim() ? { endDate: cronEndDate.trim() } : {}),
    };
  }, [
    mode,
    onceRunAt,
    intervalEvery,
    intervalUnit,
    intervalStartAt,
    intervalEndAt,
    winEvery,
    winUnit,
    winWeekdays,
    winWindows,
    winStartDate,
    winEndDate,
    cronExpression,
    cronStartDate,
    cronEndDate,
    jitterSec,
  ]);

  const resolvedTimezone = useMemo(
    () => editingSchedule?.timezone || Intl.DateTimeFormat().resolvedOptions().timeZone || "local",
    [editingSchedule?.timezone],
  );

  useEffect(() => {
    if (!visible) return;
    const controller = new AbortController();
    const timer = window.setTimeout(async () => {
      setPreviewLoading(true);
      try {
        const resp = await csrfFetch("/api/actuator/desktop/schedules/preview", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          signal: controller.signal,
          body: JSON.stringify({ mode, config: currentConfig, timezone: resolvedTimezone, count: 5 }),
        });
        const data = await resp.json();
        if (!controller.signal.aborted) {
          if (!resp.ok) {
            setPreview(null);
            setPreviewError(
              typeof data?.detail === "string" && data.detail
                ? i18nRef.current.translateRuntimeMessage(data.detail)
                : i18nRef.current.t("定时规则格式有误"),
            );
          } else {
            setPreview(data);
            setPreviewError("");
          }
        }
      } catch (err) {
        if (!controller.signal.aborted && !(err instanceof DOMException && err.name === "AbortError")) {
          setPreview(null);
          setPreviewError(i18nRef.current.t("暂无法校验触发时间，请检查服务连接。"));
        }
      } finally {
        if (!controller.signal.aborted) setPreviewLoading(false);
      }
    }, 200);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [visible, mode, currentConfig, resolvedTimezone, locale]);

  const handleRuleChange = (nextRuleId: string) => {
    setRuleId(nextRuleId);
    const nextRule = rules.find((r) => r.id === nextRuleId);
    setTaskInputs(nextRule ? parseScheduleInputsFromRecord(nextRule.workflow.inputs ?? [], undefined) : {});
  };

  const toggleWeekday = (day: number) => {
    setWinWeekdays((prev) => {
      if (prev.includes(day)) {
        return prev.length <= 1 ? prev : prev.filter((d) => d !== day);
      }
      return [...prev, day].sort((a, b) => a - b);
    });
  };

  const updateWindowRow = (index: number, patch: Partial<ScheduleTimeWindow>) => {
    setWinWindows((prev) => prev.map((item, idx) => (idx === index ? { ...item, ...patch } : item)));
  };

  const addWindowRow = () => {
    setWinWindows((prev) => {
      const nextSlot = prev.length === 1 && prev[0].end <= "13:00"
        ? { start: "14:00", end: "18:00" }
        : { start: "19:00", end: "22:00" };
      return [...prev, nextSlot];
    });
  };

  const applyQuickOnce = (offsetMinutes: number | "tomorrow9") => {
    const dt = new Date();
    if (offsetMinutes === "tomorrow9") {
      dt.setDate(dt.getDate() + 1);
      dt.setHours(9, 0, 0, 0);
    } else {
      dt.setTime(dt.getTime() + offsetMinutes * 60 * 1000);
      dt.setSeconds(0, 0);
    }
    setOnceRunAt(`${dt.getFullYear()}-${pad2(dt.getMonth() + 1)}-${pad2(dt.getDate())} ${pad2(dt.getHours())}:${pad2(dt.getMinutes())}`);
  };

  const handleSubmit = async () => {
    if (!selectedRule || saving || Boolean(previewError)) return;
    setSubmitError("");
    let parsedInputs: Record<string, unknown> = {};
    try {
      parsedInputs = parseTaskInputsStrict(selectedRule.workflow.inputs ?? [], taskInputs, t);
    } catch (err) {
      setSubmitError(err instanceof Error ? translateRuntimeMessage(err.message) : t("请检查流程输入参数。"));
      return;
    }

    if (proxyMode === "profile" && !proxyId) {
      setSubmitError(t("请选择要使用的代理网络配置。"));
      return;
    }
    setSaving(true);
    try {
      const url = editingSchedule
        ? `/api/actuator/desktop/schedules/${encodeURIComponent(editingSchedule.id)}`
        : "/api/actuator/desktop/schedules";
      const resp = await csrfFetch(url, {
        method: editingSchedule ? "PUT" : "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          name: name.trim() || undefined,
          ruleId: selectedRule.id,
          enabled,
          mode,
          config: currentConfig,
          timezone: resolvedTimezone,
          runtimeId: runtimeId || null,
          inputs: parsedInputs,
          headless: headlessMode === "default" ? null : headlessMode === "true",
          overlapPolicy,
          misfirePolicy: mode === "once" ? misfirePolicy : "skip",
          misfireGraceSec: misfireGraceMinutes <= 0 ? 0 : misfireGraceMinutes * 60,
          proxyMode,
          proxyId: proxyMode === "profile" ? (proxyId || null) : null,
          createdBy: "user",
        }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        throw new Error(
          typeof data?.detail === "string" && data.detail
            ? translateRuntimeMessage(data.detail)
            : t("保存计划任务失败"),
        );
      }
      onSaved(data as DesktopScheduleRecord, !editingSchedule);
    } catch (err) {
      setSubmitError(err instanceof Error ? translateRuntimeMessage(err.message) : t("保存计划任务失败，请重试。"));
    } finally {
      setSaving(false);
    }
  };

  return (
    <Modal
      visible={visible}
      alignCenter
      className="workbench-modal desktop-schedule-modal"
      title={(
        <span className="inline-flex items-center gap-2">
          <CalendarClock size={16} className="text-[var(--accent)]" />
          <span>{isEditing ? t("编辑计划任务") : t("新建计划任务")}</span>
        </span>
      )}
      getChildrenPopupContainer={() => document.body}
      onCancel={() => { if (!saving) onCancel(); }}
      focusLock
      autoFocus
      footer={(
        <div className="workflow-delete-actions">
          <StudioButton className="studio-button" disabled={saving} onClick={onCancel}>{t("取消")}</StudioButton>
          <StudioButton
            className="studio-button primary-button"
            disabled={saving || !selectedRule || Boolean(previewError) || previewLoading}
            onClick={() => void handleSubmit()}
          >
            {saving ? t("保存中…") : isEditing ? t("保存修改") : t("保存并启用")}
          </StudioButton>
        </div>
      )}
    >
      <div className="desktop-schedule-form">
        <div className="desktop-schedule-top-grid">
          <div className="desktop-schedule-field">
            <label htmlFor="schedule-rule-select">{t("目标流程 *")}</label>
            <StudioSelect
              id="schedule-rule-select"
              aria-label={t("目标流程")}
              value={ruleId}
              disabled={saving || (isEditing && rules.length > 0)}
              style={{ width: "100%" }}
              onChange={handleRuleChange}
            >
              {rules.map((r) => (
                <StudioSelect.Option key={r.id} value={r.id}>{r.name}</StudioSelect.Option>
              ))}
            </StudioSelect>
          </div>
          <div className="desktop-schedule-field">
            <label htmlFor="schedule-name-input">{t("计划名称（可选）")}</label>
            <Input
              id="schedule-name-input"
              value={name}
              disabled={saving}
              maxLength={120}
              placeholder={selectedRule && preview?.summary ? `${selectedRule.name} · ${translateRuntimeMessage(preview.summary)}` : t("留空则按触发规则自动生成")}
              onChange={setName}
            />
          </div>
        </div>

        <div className="desktop-schedule-mode-tabs" role="tablist" aria-label={t("定时触发方式")}>
          {MODE_TABS.map((item) => (
            <button
              key={item.value}
              type="button"
              role="tab"
              aria-selected={mode === item.value}
              data-active={mode === item.value ? "true" : undefined}
              disabled={saving}
              className="desktop-schedule-mode-tab"
              onClick={() => setMode(item.value)}
            >
              <strong>{t(item.label)}</strong>
              <span>{t(item.hint)}</span>
            </button>
          ))}
        </div>

        <div className="desktop-schedule-mode-panel">
          {mode === "once" && (
            <div className="desktop-schedule-section">
              <div className="desktop-schedule-field">
                <label>{t("执行日期与时间 *")}</label>
                <DatePicker
                  style={{ width: "100%" }}
                  format="YYYY-MM-DD HH:mm"
                  showTime={{ format: "HH:mm" }}
                  value={onceRunAt || undefined}
                  disabled={saving}
                  allowClear={false}
                  getPopupContainer={() => document.body}
                  placeholder={t("选择单次执行的日期与时间")}
                  onChange={(val) => setOnceRunAt(val || "")}
                />
              </div>
              <div className="desktop-schedule-chips">
                <StudioButton type="button" className="studio-button" onClick={() => applyQuickOnce(10)}>{t("10 分钟后")}</StudioButton>
                <StudioButton type="button" className="studio-button" onClick={() => applyQuickOnce(60)}>{t("1 小时后")}</StudioButton>
                <StudioButton type="button" className="studio-button" onClick={() => applyQuickOnce("tomorrow9")}>{t("明天 09:00")}</StudioButton>
              </div>
            </div>
          )}

          {mode === "interval" && (
            <div className="desktop-schedule-section">
              <div className="desktop-schedule-inline-row">
                <span>{t("每隔")}</span>
                <InputNumber
                  style={{ width: 110 }}
                  min={1}
                  max={10000}
                  precision={0}
                  step={1}
                  disabled={saving}
                  value={intervalEvery}
                  aria-label={t("间隔数值")}
                  onChange={(val) => setIntervalEvery(typeof val === "number" ? val : 1)}
                />
                <StudioSelect
                  style={{ width: 110 }}
                  aria-label={t("间隔单位")}
                  disabled={saving}
                  value={intervalUnit}
                  onChange={(u: "minutes" | "hours" | "days") => setIntervalUnit(u)}
                >
                  <StudioSelect.Option value="minutes">{t("分钟")}</StudioSelect.Option>
                  <StudioSelect.Option value="hours">{t("小时")}</StudioSelect.Option>
                  <StudioSelect.Option value="days">{t("天")}</StudioSelect.Option>
                </StudioSelect>
                <span>{t("下发运行一次")}</span>
              </div>
              <div className="desktop-schedule-top-grid">
                <div className="desktop-schedule-field">
                  <label>{t("开始时间（可选）")}</label>
                  <DatePicker
                    style={{ width: "100%" }}
                    format="YYYY-MM-DD HH:mm"
                    showTime={{ format: "HH:mm" }}
                    value={intervalStartAt || undefined}
                    disabled={saving}
                    allowClear
                    getPopupContainer={() => document.body}
                    placeholder={t("不限（保存后立即计时）")}
                    onChange={(val) => setIntervalStartAt(val || "")}
                  />
                </div>
                <div className="desktop-schedule-field">
                  <label>{t("结束时间（可选）")}</label>
                  <DatePicker
                    style={{ width: "100%" }}
                    format="YYYY-MM-DD HH:mm"
                    showTime={{ format: "HH:mm" }}
                    value={intervalEndAt || undefined}
                    disabled={saving}
                    allowClear
                    getPopupContainer={() => document.body}
                    placeholder={t("长期有效")}
                    onChange={(val) => setIntervalEndAt(val || "")}
                  />
                </div>
              </div>
            </div>
          )}

          {mode === "window_interval" && (
            <div className="desktop-schedule-section">
              <div className="desktop-schedule-top-grid">
                <div className="desktop-schedule-field">
                  <label>{t("生效开始日期（可选）")}</label>
                  <DatePicker
                    style={{ width: "100%" }}
                    format="YYYY-MM-DD"
                    value={winStartDate || undefined}
                    disabled={saving}
                    allowClear
                    getPopupContainer={() => document.body}
                    placeholder={t("即日起")}
                    onChange={(val) => setWinStartDate(val || "")}
                  />
                </div>
                <div className="desktop-schedule-field">
                  <label>{t("生效结束日期（可选）")}</label>
                  <DatePicker
                    style={{ width: "100%" }}
                    format="YYYY-MM-DD"
                    value={winEndDate || undefined}
                    disabled={saving}
                    allowClear
                    getPopupContainer={() => document.body}
                    placeholder={t("长期有效")}
                    onChange={(val) => setWinEndDate(val || "")}
                  />
                </div>
              </div>

              <div className="desktop-schedule-field">
                <div className="flex items-center justify-between gap-2">
                  <label>{t("执行星期")}</label>
                  <div className="desktop-schedule-chips">
                    <button type="button" className="desktop-schedule-mini-btn" onClick={() => setWinWeekdays([1, 2, 3, 4, 5, 6, 7])}>{t("每天")}</button>
                    <button type="button" className="desktop-schedule-mini-btn" onClick={() => setWinWeekdays([1, 2, 3, 4, 5])}>{t("工作日")}</button>
                    <button type="button" className="desktop-schedule-mini-btn" onClick={() => setWinWeekdays([6, 7])}>{t("周末")}</button>
                  </div>
                </div>
                <div className="desktop-schedule-weekdays">
                  {WEEKDAY_ITEMS.map((item) => {
                    const active = winWeekdays.includes(item.value);
                    return (
                      <button
                        key={item.value}
                        type="button"
                        disabled={saving}
                        aria-pressed={active}
                        data-active={active ? "true" : undefined}
                        className="desktop-schedule-weekday"
                        title={t(item.label)}
                        onClick={() => toggleWeekday(item.value)}
                      >
                        {t(item.short)}
                      </button>
                    );
                  })}
                </div>
              </div>

              <div className="desktop-schedule-field">
                <div className="flex items-center justify-between gap-2">
                  <label>{t("每日运行时间窗 *")}</label>
                  <StudioButton type="button" className="studio-button" disabled={saving || winWindows.length >= 6} onClick={addWindowRow}>
                    <Plus size={12} /><span>{t("添加时段")}</span>
                  </StudioButton>
                </div>
                <div className="desktop-schedule-windows">
                  {winWindows.map((win, idx) => (
                    <div key={idx} className="desktop-schedule-window-row">
                      <TimePicker
                        style={{ flex: 1 }}
                        format="HH:mm"
                        allowClear={false}
                        disabled={saving}
                        value={win.start}
                        getPopupContainer={() => document.body}
                        placeholder={t("开始 HH:mm")}
                        onChange={(val) => updateWindowRow(idx, { start: val || "09:00" })}
                      />
                      <span className="text-xs text-[var(--muted)]">{t("至")}</span>
                      <TimePicker
                        style={{ flex: 1 }}
                        format="HH:mm"
                        allowClear={false}
                        disabled={saving}
                        value={win.end}
                        getPopupContainer={() => document.body}
                        placeholder={t("结束 HH:mm")}
                        onChange={(val) => updateWindowRow(idx, { end: val || "18:00" })}
                      />
                      {winWindows.length > 1 && (
                        <StudioButton
                          type="button"
                          className="studio-icon-button"
                          aria-label={t("删除第 {index} 个时间段").replace("{index}", () => String(idx + 1))}
                          onClick={() => setWinWindows((prev) => prev.filter((_, i) => i !== idx))}
                        >
                          <Trash2 size={13} />
                        </StudioButton>
                      )}
                    </div>
                  ))}
                </div>
              </div>

              <div className="desktop-schedule-inline-row">
                <span>{t("在以上时间窗内，每")}</span>
                <InputNumber
                  style={{ width: 100 }}
                  min={1}
                  max={1440}
                  precision={0}
                  step={5}
                  disabled={saving}
                  value={winEvery}
                  aria-label={t("窗口内间隔数值")}
                  onChange={(val) => setWinEvery(typeof val === "number" ? val : 15)}
                />
                <StudioSelect
                  style={{ width: 100 }}
                  aria-label={t("窗口内间隔单位")}
                  disabled={saving}
                  value={winUnit}
                  onChange={(u: "minutes" | "hours") => setWinUnit(u)}
                >
                  <StudioSelect.Option value="minutes">{t("分钟")}</StudioSelect.Option>
                  <StudioSelect.Option value="hours">{t("小时")}</StudioSelect.Option>
                </StudioSelect>
                <span>{t("运行一次")}</span>
              </div>
            </div>
          )}

          {mode === "cron" && (
            <div className="desktop-schedule-section">
              <div className="desktop-schedule-field">
                <label htmlFor="schedule-cron-input">{t("Cron 表达式（5 段：分 时 日 月 周）*")}</label>
                <Input
                  id="schedule-cron-input"
                  className="tabular-nums"
                  value={cronExpression}
                  disabled={saving}
                  placeholder="0 9 * * *"
                  onChange={setCronExpression}
                />
                <div className="desktop-schedule-chips">
                  {CRON_PRESETS.map((preset) => (
                    <button
                      key={preset.expression}
                      type="button"
                      className="desktop-schedule-mini-btn"
                      data-active={cronExpression.trim() === preset.expression ? "true" : undefined}
                      onClick={() => setCronExpression(preset.expression)}
                    >
                      {t(preset.label)}
                    </button>
                  ))}
                </div>
              </div>
              <div className="desktop-schedule-top-grid">
                <div className="desktop-schedule-field">
                  <label>{t("生效开始日期（可选）")}</label>
                  <DatePicker
                    style={{ width: "100%" }}
                    format="YYYY-MM-DD"
                    value={cronStartDate || undefined}
                    disabled={saving}
                    allowClear
                    getPopupContainer={() => document.body}
                    placeholder={t("即日起")}
                    onChange={(val) => setCronStartDate(val || "")}
                  />
                </div>
                <div className="desktop-schedule-field">
                  <label>{t("生效结束日期（可选）")}</label>
                  <DatePicker
                    style={{ width: "100%" }}
                    format="YYYY-MM-DD"
                    value={cronEndDate || undefined}
                    disabled={saving}
                    allowClear
                    getPopupContainer={() => document.body}
                    placeholder={t("长期有效")}
                    onChange={(val) => setCronEndDate(val || "")}
                  />
                </div>
              </div>
            </div>
          )}
        </div>

        {/* Real-time preview box */}
        <div className="desktop-schedule-preview-box" data-error={Boolean(previewError) ? "true" : undefined}>
          <div className="desktop-schedule-preview-head">
            <span className="inline-flex items-center gap-1.5 font-semibold">
              <Sparkles size={13} className="text-[var(--accent)]" />
              <span>{t("规则解析与触发预览")}</span>
            </span>
            {preview?.summary && !previewError && (
              <span className="desktop-badge desktop-badge-accent">{translateRuntimeMessage(preview.summary)}</span>
            )}
          </div>
          {previewError ? (
            <p className="text-xs text-[var(--danger)] m-0" role="alert">{previewError}</p>
          ) : preview && preview.nextRuns.length > 0 ? (
            <ol className="desktop-schedule-preview-list">
              {preview.nextRuns.map((iso, idx) => (
                <li key={`${iso}-${idx}`}>
                  <span>{t("第 {index} 次").replace("{index}", () => String(idx + 1))}</span>
                  <time className="desktop-schedule-preview-time" dateTime={iso}>{formatScheduleDateTime(iso, true)}</time>
                </li>
              ))}
            </ol>
          ) : (
            <p className="text-xs text-[var(--muted)] m-0">
              {previewLoading ? t("正在计算未来触发时间…") : t("当前时间范围内无未来触发时间，请调整时间范围。")}
            </p>
          )}
        </div>

        {/* Execution & boundary policy settings */}
        <div className="desktop-schedule-top-grid">
          <div className="desktop-schedule-field">
            <label htmlFor="schedule-runtime-select">{t("执行浏览器环境")}</label>
            <StudioSelect
              id="schedule-runtime-select"
              aria-label={t("执行浏览器环境")}
              value={runtimeId}
              disabled={saving}
              style={{ width: "100%" }}
              onChange={setRuntimeId}
            >
              <StudioSelect.Option value="">
                {t("跟随默认")}{activeRuntime ? ` · ${translateRuntimeMessage(activeRuntime.name)}` : ""}
              </StudioSelect.Option>
              {runtimes.map((rt) => (
                <StudioSelect.Option key={rt.id} value={rt.id}>{translateRuntimeMessage(rt.name)}</StudioSelect.Option>
              ))}
            </StudioSelect>
          </div>
          <div className="desktop-schedule-field">
            <label htmlFor="schedule-headless-select">{t("无头模式覆盖")}</label>
            <StudioSelect
              id="schedule-headless-select"
              aria-label={t("无头模式覆盖")}
              value={headlessMode}
              disabled={saving}
              style={{ width: "100%" }}
              onChange={(v: "default" | "true" | "false") => setHeadlessMode(v)}
            >
              <StudioSelect.Option value="default">{t("跟随运行环境设置")}</StudioSelect.Option>
              <StudioSelect.Option value="true">{t("静默后台无头运行")}</StudioSelect.Option>
              <StudioSelect.Option value="false">{t("显示实时浏览器窗口")}</StudioSelect.Option>
            </StudioSelect>
          </div>
        </div>

        <div className="desktop-schedule-top-grid">
          <div className="desktop-schedule-field">
            <label htmlFor="schedule-proxy-mode">{t("代理网络策略")}</label>
            <StudioSelect
              id="schedule-proxy-mode"
              aria-label={t("代理网络策略")}
              value={proxyMode}
              disabled={saving}
              style={{ width: "100%" }}
              onChange={(v: ProxyDispatchMode) => {
                setProxyMode(v);
                if (v !== "profile") setProxyId("");
              }}
            >
              {PROXY_DISPATCH_MODE_OPTIONS.map((opt) => (
                <StudioSelect.Option key={opt.value} value={opt.value}>{t(opt.label)}</StudioSelect.Option>
              ))}
            </StudioSelect>
          </div>
          {proxyMode === "profile" && (
            <div className="desktop-schedule-field">
              <label htmlFor="schedule-proxy-profile">{t("选择代理配置 *")}</label>
              <StudioSelect
                id="schedule-proxy-profile"
                aria-label={t("选择代理配置")}
                value={proxyId || undefined}
                placeholder={t("请选择已启用的代理网络")}
                disabled={saving}
                style={{ width: "100%" }}
                showSearch
                onChange={(v: string) => setProxyId(v)}
              >
                {proxies.filter((p) => p.enabled).map((p) => (
                  <StudioSelect.Option key={p.id} value={p.id}>
                    {p.name} ({formatProxyEndpointLabel(p)}){p.isDefault ? ` · ${t("默认")}` : ""}
                  </StudioSelect.Option>
                ))}
              </StudioSelect>
            </div>
          )}
        </div>

        <div className="desktop-schedule-top-grid">
          <div className="desktop-schedule-field">
            <label htmlFor="schedule-overlap-select">{t("上一次任务未结束时")}</label>
            <StudioSelect
              id="schedule-overlap-select"
              aria-label={t("上一次任务未结束时")}
              value={overlapPolicy}
              disabled={saving}
              style={{ width: "100%" }}
              onChange={(v: ScheduleOverlapPolicy) => setOverlapPolicy(v)}
            >
              <StudioSelect.Option value="skip">{t("跳过本次，等待下次（推荐）")}</StudioSelect.Option>
              <StudioSelect.Option value="queue">{t("进入队列排队执行")}</StudioSelect.Option>
            </StudioSelect>
          </div>
          {mode === "once" ? (
            <div className="desktop-schedule-field">
              <label htmlFor="schedule-misfire-select">{t("错过触发时间（离线期间）")}</label>
              <StudioSelect
                id="schedule-misfire-select"
                aria-label={t("错过触发时间")}
                value={misfirePolicy}
                disabled={saving}
                style={{ width: "100%" }}
                onChange={(v: ScheduleMisfirePolicy) => setMisfirePolicy(v)}
              >
                <StudioSelect.Option value="skip">{t("跳过并标记已错过")}</StudioSelect.Option>
                <StudioSelect.Option value="run_once_if_within">
                  {misfireGraceMinutes <= 0
                    ? t("启动时自动补跑 1 次（不限时长）")
                    : t("{grace}内启动自动补跑 1 次").replace("{grace}", () => formatGraceMinutesLabel(misfireGraceMinutes))}
                </StudioSelect.Option>
                <StudioSelect.Option value="ask">{t("启动后提醒，由我确认是否补跑")}</StudioSelect.Option>
              </StudioSelect>
            </div>
          ) : (
            <div className="desktop-schedule-field">
              <label htmlFor="schedule-jitter-input" className="inline-flex items-center gap-1">
                <Clock size={12} />
                <span>{t("防风控随机延迟（秒）")}</span>
              </label>
              <InputNumber
                id="schedule-jitter-input"
                aria-label={t("防风控随机延迟（秒）")}
                min={0}
                max={3600}
                precision={0}
                step={5}
                style={{ width: "100%" }}
                disabled={saving}
                value={jitterSec}
                onChange={(val) => setJitterSec(typeof val === "number" ? val : 0)}
              />
            </div>
          )}
        </div>

        {isEditing && (
          <div className="desktop-schedule-toggle-row">
            <span>{t("保存后保持启用状态")}</span>
            <Switch checked={enabled} disabled={saving} onChange={setEnabled} />
          </div>
        )}

        {selectedRule && (selectedRule.workflow.inputs?.length ?? 0) > 0 && (
          <div className="desktop-task-inputs">
            <h3>{t("流程输入参数")}</h3>
            {selectedRule.workflow.inputs.map((field, index) => {
              const id = `desktop-schedule-input-${index}`;
              const value = taskInputs[field.name] ?? "";
              const update = (val: string) => setTaskInputs((prev) => ({ ...prev, [field.name]: val }));
              return (
                <div key={id} className="desktop-task-field">
                  <label htmlFor={id}>{field.name}{field.required && <span aria-hidden="true"> *</span>}</label>
                  {field.description && <p>{field.description}</p>}
                  {field.type === "boolean" ? (
                    <StudioSelect id={id} value={value} onChange={update} disabled={saving} style={{ width: "100%" }}>
                      <StudioSelect.Option value="">{field.required ? t("请选择") : t("使用流程默认值")}</StudioSelect.Option>
                      <StudioSelect.Option value="true">{t("是")}</StudioSelect.Option>
                      <StudioSelect.Option value="false">{t("否")}</StudioSelect.Option>
                    </StudioSelect>
                  ) : ["object", "array", "any"].includes(field.type) ? (
                    <textarea
                      id={id}
                      rows={2}
                      value={value}
                      disabled={saving}
                      onChange={(e) => update(e.target.value)}
                      className="desktop-field-input desktop-task-json"
                    />
                  ) : (
                    <input
                      id={id}
                      type={field.type === "number" ? "number" : "text"}
                      step="any"
                      value={value}
                      disabled={saving}
                      onChange={(e) => update(e.target.value)}
                      className="desktop-field-input"
                    />
                  )}
                </div>
              );
            })}
          </div>
        )}

        {submitError && <p role="alert" className="text-xs text-[var(--danger)] m-0">{submitError}</p>}
      </div>
    </Modal>
  );
}
