import { StudioButton } from "@/components/ui/StudioButton";
import { Disclosure } from "@/components/ui/Disclosure";
import { Input } from "@arco-design/web-react";
import { StudioSelect as Select } from "@/components/ui/StudioSelect";
import React, { useState } from "react";
import { Crosshair, Loader2, Plus, SlidersHorizontal, Sparkles, Trash2 } from "lucide-react";
import { useI18n } from "@/i18n";
import { SmartLocator } from "@/protocol/types";
import { ScopeGroup } from "@/engine/scopeAnalyzer";
import { isAgentEditing, useWorkflowStore } from "@/store/useWorkflowStore";
import { VariablePickerPopover } from "./VariablePickerPopover";
import { csrfFetch } from "@desktop/csrfClient";

interface Props {
  label: string;
  value: SmartLocator | undefined;
  onChange: (next: SmartLocator) => void;
  scopeGroups: ScopeGroup[];
  onPick?: () => void;
}

export function SmartLocatorEditor({ label, value, onChange, scopeGroups, onPick }: Props) {
  const { t, translateRuntimeMessage } = useI18n();
  const loc: SmartLocator = {
    strategy: "css",
    selector: "",
    nth: "first",
    withinScope: "page",
    frameChain: [],
    fallbacks: [],
    ...(value || {}),
  };

  const [showVarPicker, setShowVarPicker] = useState(false);
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<{
    matchedCount: number;
    samples: Array<{ text: string; href: string; tag: string }>;
    error?: string;
  } | null>(null);

  const sessionId = useWorkflowStore((s) => s.sessionId);
  const setLiveViewport = useWorkflowStore((s) => s.setLiveViewport);
  const startElementPicker = useWorkflowStore((s) => s.startElementPicker);
  const browserReady = useWorkflowStore((s) => s.actuatorOnline && !s.isRunning && !isAgentEditing(s));

  const runLiveTest = async () => {
    const state = useWorkflowStore.getState();
    if (!loc.selector.trim() || !state.actuatorOnline || state.isRunning || isAgentEditing(state)) return;
    state.setIsRunning(true);
    setTesting(true);
    setTestResult(null);
    try {
      const resp = await csrfFetch(`/api/actuator/sessions/${sessionId}/test-locator`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ locator: loc, captureScreenshot: true }),
      });
      if (!resp.ok) throw new Error(t("定位测试失败（HTTP {status}）", { status: resp.status }));
      const data = await resp.json();
      setTestResult(data);
      if (data.screenshotBase64) {
        setLiveViewport(data.screenshotBase64);
        state.setCenterView("browser");
      }
    } catch (err: any) {
      setTestResult({
        matchedCount: 0,
        samples: [],
        error: err?.message ? translateRuntimeMessage(err.message) : t("未连接 Actuator 服务"),
      });
    } finally {
      setTesting(false);
      state.setIsRunning(false);
    }
  };

  return (
    <div className="inspector-subform locator-editor">
      <div className="inspector-subform-heading">
        <span className="field-label">{label}</span>
        <div className="flex flex-wrap items-center gap-1">
          <StudioButton
            type="button"
            disabled={!browserReady}
            onClick={onPick ?? (() =>
              startElementPicker((picked, _choice, strategy) => {
                const selector = strategy === "xpath" ? picked.xpathSelector : picked.cssSelector;
                if (!selector) return t("此元素没有可用的选择器。");
                onChange({
                  ...loc, strategy, selector,
                  frameChain: picked.frameChain ?? [], withinScope: "page",
                });
              }, { strategy: loc.strategy === "xpath" ? "xpath" : "css" })
            )}
            className="studio-button inspector-field-action"
            title={t("从浏览器预览点选网页元素")}
          >
            <Crosshair className="h-3 w-3" /> {t("画面点选")}
          </StudioButton>
          <StudioButton
            type="button"
            onClick={runLiveTest}
            disabled={!browserReady || testing || !loc.selector.trim()}
            className="studio-button inspector-field-action"
          >
            {testing ? <Loader2 className="h-3 w-3 animate-spin" /> : <Sparkles className="h-3 w-3" />}
            {t("真机测试")}
          </StudioButton>
        </div>
      </div>

      {/* Primary Strategy + Selector */}
      <div className="locator-selector-row">
        <Select
          value={loc.strategy}
          onChange={(strategy) => onChange({ ...loc, strategy: strategy as SmartLocator["strategy"] })}
          aria-label={t("{label}策略", { label })}
          options={[
            { value: "css", label: "CSS" }, { value: "xpath", label: "XPath" }, { value: "role", label: "Role" },
            { value: "text", label: "Text" }, { value: "label", label: "Label" },
            { value: "placeholder", label: "Placeholder" }, { value: "testId", label: "TestId" },
          ]}
        />

        <div className="inspector-input-action">
          <Input
            value={loc.selector}
            onChange={(selector) => onChange({ ...loc, selector })}
            placeholder={
              loc.strategy === "xpath"
                ? "//article[@class='post']"
                : loc.strategy === "role"
                ? "button / link / heading"
                : "article.card, a.next..."
            }
            className="w-full font-mono"
            aria-label={t("{label}选择器", { label })}
          />
          <StudioButton
            type="button"
            onClick={() => setShowVarPicker(!showVarPicker)}
            className="studio-button inspector-field-action font-mono"
            title={t("插入动态变量")} aria-label={t("选择器插入变量")} aria-expanded={showVarPicker}
          >
            {"{x}"}
          </StudioButton>
        </div>
      </div>

      {loc.strategy === "role" && (
        <input
          value={loc.roleName || ""}
          onChange={(e) => onChange({ ...loc, roleName: e.target.value })}
          placeholder={t("无障碍名称 (name)，如：下一页 / 登录")}
          className="w-full rounded-lg border border-slate-700 bg-slate-900 px-2.5 py-1 text-xs text-slate-200"
        />
      )}

      {showVarPicker && (
        <VariablePickerPopover
          groups={scopeGroups}
          onSelectPath={(path) => {
            onChange({ ...loc, selector: `${loc.selector}{{ ${path} }}` });
            setShowVarPicker(false);
          }}
          onClose={() => setShowVarPicker(false)}
        />
      )}

      <Disclosure label={<>
        <SlidersHorizontal size={13} aria-hidden="true" />
        {t("高级定位选项")}
        {loc.fallbacks?.length ? t(" · {count} 个备选", { count: loc.fallbacks.length }) : ""}
      </>}>
        <div className="space-y-2 rounded-lg border border-slate-800/90 bg-slate-900/60 p-2.5 text-xs">
          <div className="inspector-form-grid">
            <div>
              <label className="block text-[10px] text-slate-400 mb-1">{t("查找基准作用域")}</label>
              <Select
                value={loc.withinScope || "page"}
                onChange={(nextValue) => onChange({ ...loc, withinScope: nextValue as any })}
                className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 text-xs text-slate-200"
              >
                <Select.Option value="page">{t("整页文档 (Page)")}</Select.Option>
                <Select.Option value="loopElement">{t("元素遍历当前项 ($loopEl)")}</Select.Option>
              </Select>
            </div>

            <div>
              <label className="block text-[10px] text-slate-400 mb-1">{t("多匹配选取策略 (nth)")}</label>
              <Select
                value={loc.nth || "first"}
                onChange={(nextValue) => onChange({ ...loc, nth: nextValue as any })}
                className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 text-xs text-slate-200"
              >
                <Select.Option value="first">{t("第 1 个 (first)")}</Select.Option>
                <Select.Option value="last">{t("最后一个 (last)")}</Select.Option>
                <Select.Option value="index">{t("指定下标 (index)")}</Select.Option>
                <Select.Option value="all">{t("全部元素集合 (all)")}</Select.Option>
              </Select>
            </div>
          </div>

          {loc.nth === "index" && (
            <div>
              <label className="block text-[10px] text-slate-400 mb-1">{t("元素下标 (从 0 开始)")}</label>
              <input
                type="number"
                value={loc.index ?? 0}
                onChange={(e) => onChange({ ...loc, index: Number(e.target.value || 0) })}
                className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 text-xs text-slate-200"
              />
            </div>
          )}

          <div className="inspector-form-grid">
            <div>
              <label className="block text-[10px] text-slate-400 mb-1">{t("包含文本过滤 (hasText)")}</label>
              <input
                value={loc.hasText || ""}
                onChange={(e) => onChange({ ...loc, hasText: e.target.value })}
                placeholder={t("仅保留含此文字的元素")}
                className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 text-xs text-slate-200"
              />
            </div>
            <div>
              <label className="block text-[10px] text-slate-400 mb-1">{t("穿透 iframe 选择器链 (逗号分隔)")}</label>
              <input
                value={(loc.frameChain || []).join(", ")}
                onChange={(e) =>
                  onChange({
                    ...loc,
                    frameChain: e.target.value
                      .split(",")
                      .map((s) => s.trim())
                      .filter(Boolean),
                  })
                }
                placeholder="iframe#main-frame"
                className="w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-xs text-slate-200"
              />
            </div>
          </div>

          <label className="flex items-center gap-2 text-[11px] text-slate-300">
            <input
              type="checkbox"
              checked={Boolean(loc.visibleOnly)}
              onChange={(e) => onChange({ ...loc, visibleOnly: e.target.checked })}
            />
            {t("仅匹配当前可见元素 (visible=true)")}
          </label>

          {/* Fallback Selectors */}
          <div className="border-t border-slate-800 pt-2 space-y-1.5">
            <div className="inspector-subform-heading">
              <span className="text-[10px] text-slate-400">{t("候选降级选择器 (主选择器匹配为 0 时依次尝试)")}</span>
              <StudioButton
                type="button"
                onClick={() =>
                  onChange({
                    ...loc,
                    fallbacks: [...(loc.fallbacks || []), { strategy: "css", selector: "" }],
                  })
                }
                className="flex items-center gap-0.5 text-[10px] text-blue-400 hover:text-blue-300"
              >
                <Plus className="h-3 w-3" /> {t("添加备选")}
              </StudioButton>
            </div>
            {(loc.fallbacks || []).map((fb, idx) => (
              <div key={idx} className="locator-fallback-row">
                <Select
                  value={fb.strategy}
                  onChange={(nextValue) => {
                    const next = [...(loc.fallbacks || [])];
                    next[idx] = { ...fb, strategy: nextValue as any };
                    onChange({ ...loc, fallbacks: next });
                  }}
                  className="rounded border border-slate-700 bg-slate-950 px-1.5 py-1 text-[11px]"
                >
                  <Select.Option value="css">CSS</Select.Option>
                  <Select.Option value="xpath">XPath</Select.Option>
                  <Select.Option value="text">Text</Select.Option>
                </Select>
                <input
                  value={fb.selector}
                  onChange={(e) => {
                    const next = [...(loc.fallbacks || [])];
                    next[idx] = { ...fb, selector: e.target.value };
                    onChange({ ...loc, fallbacks: next });
                  }}
                  placeholder={t("备选选择器...")}
                  className="flex-1 rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-[11px]"
                />
                <StudioButton
                  type="button"
                  onClick={() =>
                    onChange({
                      ...loc,
                      fallbacks: (loc.fallbacks || []).filter((_, i) => i !== idx),
                    })
                  }
                  className="studio-icon-button inspector-delete" aria-label={t("删除备选选择器")}
                >
                  <Trash2 className="h-3.5 w-3.5" />
                </StudioButton>
              </div>
            ))}
          </div>
        </div>
      </Disclosure>

      {/* Live Test Output */}
      {testResult && (
        <div
          className="locator-result space-y-1"
          data-status={testResult.error ? "error" : testResult.matchedCount > 0 ? "success" : "empty"}
        >
          {testResult.error ? (
            <div>{t("定位测试异常: {error}", { error: translateRuntimeMessage(testResult.error) })}</div>
          ) : (
            <>
              <div className="font-semibold">
                {t("真机命中元素数: {count}", { count: testResult.matchedCount })}
              </div>
              {testResult.samples?.slice(0, 3).map((s, i) => (
                <div key={i} className="truncate font-mono text-[10px] text-slate-300">
                  [{i}] &lt;{s.tag}&gt; {s.text || s.href || t("(空文本)")}
                </div>
              ))}
            </>
          )}
        </div>
      )}
    </div>
  );
}
