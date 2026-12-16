import { StudioButton } from "@/components/ui/StudioButton";
import { Disclosure, DisclosureContent, DisclosureIndicator } from "@/components/ui/Disclosure";
import { JsonViewer } from "@/components/ui/JsonViewer";
import { InputNumber, Switch } from "@arco-design/web-react";
import { StudioSelect as Select } from "@/components/ui/StudioSelect";
import React, { useId, useMemo, useRef, useState, type CSSProperties } from "react";
import {
  AlertTriangle,
  BookOpen,
  Braces,
  Link2,
  Loader2,
  Play,
  Plus,
  Shield,
  ShieldCheck,
  SlidersHorizontal,
  Trash2,
  X,
} from "lucide-react";
import { useI18n } from "@/i18n";
import { localizeCategory, localizeNodeSpec } from "@/i18n/nodeSpecsI18n";
import { CATEGORY_MAP, GFlowNode, NODE_LIBRARY_MAP, NODE_SPEC_MAP, NodeParamSpec, nodeDisplayName, type GFlowWorkflow, type NodePackageMeta, type NodeSpec, type StepTrace, type StructuredFieldSpec } from "@/protocol/types";
import { computeReachableScopeGroups, inferNodeOutputSchema, ScopeGroup } from "@/engine/scopeAnalyzer";
import { isAgentEditing, useWorkflowStore } from "@/store/useWorkflowStore";
import { DatasetInspector } from "@/components/debugger/DatasetInspector";
import { getNodeIcon } from "@/components/nodeVisuals";
import { VariablePickerPopover } from "./VariablePickerPopover";
import { CompositeNodeContents } from "./CompositeNodeContents";
import { findPackageForTarget, useNodeCatalog } from "@/engine/nodePackages";
import { openNodeManager } from "@/store/useNodeManagerStore";
import { SmartLocatorEditor } from "./SmartLocatorEditor";
import { FieldExtractorTable } from "./FieldExtractorTable";
import { OutputEmitConfigEditor } from "./OutputEmitConfigEditor";
import { ProxyConfigEditor } from "./ProxyConfigEditor";
import { csrfFetch } from "@desktop/csrfClient";

function extractTemplateTokens(str: string): string[] {
  const out: string[] = [];
  const re = /\{\{\s*(.+?)\s*\}\}/g;
  let m: RegExpExecArray | null;
  while ((m = re.exec(str)) !== null) {
    out.push(m[1]);
  }
  return out;
}

function ParamValueEditor({
  param,
  value,
  onChange,
  scopeGroups,
  nodeSpec,
  workflow,
  packages,
}: {
  param: NodeParamSpec;
  value: any;
  onChange: (val: any) => void;
  scopeGroups: ScopeGroup[];
  nodeSpec?: NodeSpec;
  workflow?: GFlowWorkflow;
  packages?: NodePackageMeta[];
}) {
  const { t } = useI18n();
  const isRef = Boolean(value && typeof value === "object" && value.$kind === "ref");
  const isExpr = Boolean(value && typeof value === "object" && value.$kind === "expr");
  const mode: "literal" | "ref" | "expr" = isRef ? "ref" : isExpr ? "expr" : "literal";

  const [pickerOpen, setPickerOpen] = useState(false);
  const inputId = useId();
  const inputRef = useRef<HTMLInputElement | HTMLTextAreaElement | null>(null);

  const switchMode = (nextMode: "literal" | "ref" | "expr") => {
    if (nextMode === mode) return;
    if (nextMode === "ref") {
      onChange({ $kind: "ref", path: "" });
      setPickerOpen(true);
    } else if (nextMode === "expr") {
      onChange({ $kind: "expr", expr: "" });
    } else {
      onChange(param.default ?? (param.kind === "select" ? param.options?.[0]?.value : undefined)
        ?? (param.kind === "number" ? 0 : param.kind === "boolean" ? false : ""));
    }
  };

  const insertAtCursor = (path: string) => {
    const token = mode === "expr" ? path : `{{ ${path} }}`;
    const curStr =
      mode === "expr" ? String(value?.expr ?? "") : String(value ?? "");
    const el = inputRef.current;
    if (el && typeof el.selectionStart === "number") {
      const start = el.selectionStart;
      const end = el.selectionEnd ?? start;
      const nextStr = curStr.slice(0, start) + token + curStr.slice(end);
      if (mode === "expr") onChange({ $kind: "expr", expr: nextStr });
      else onChange(nextStr);
    } else {
      const nextStr = curStr ? `${curStr}${token}` : token;
      if (mode === "expr") onChange({ $kind: "expr", expr: nextStr });
      else onChange(nextStr);
    }
    setPickerOpen(false);
  };

  const allowBindingSwitch = !["multiselect", "fieldExtractorList", "locator", "kv", "profileSelect"].includes(param.kind);
  const tokens = mode === "literal" && typeof value === "string" ? extractTemplateTokens(value) : [];

  return (
    <div className="inspector-field">
      <div className="inspector-field-heading">
        <label htmlFor={inputId} className="field-label">
          {param.label}
          {param.required && <span className="ml-1 text-rose-400">*</span>}
        </label>

        {allowBindingSwitch && <Select size="mini" className={"field-binding-mode binding-" + mode} aria-label={t("{label}的绑定方式", { label: param.label })}
          value={mode}
          onChange={(nextValue) => switchMode(nextValue as typeof mode)}>
          <Select.Option value="literal">{t("固定值")}</Select.Option>
          <Select.Option value="ref">{t("引用")}</Select.Option>
          <Select.Option value="expr">{t("表达式")}</Select.Option>
        </Select>}
      </div>
      {/* Mode: Direct Typed Reference */}
      {mode === "ref" && (
        <div>
          <StudioButton
            type="button"
            onClick={() => setPickerOpen(!pickerOpen)}
            className="field-reference"
            aria-expanded={pickerOpen}
          >
            {value?.path ? (
              <span className="field-reference-token" data-tooltip={value.path}>
                <Link2 className="h-3.5 w-3.5 shrink-0" />
                <span>{value.path}</span>
              </span>
            ) : (
              <span className="text-slate-400">{t("点击从可达上游节点选择数据来源...")}</span>
            )}
          </StudioButton>
          {pickerOpen && (
            <VariablePickerPopover
              groups={scopeGroups}
              onSelectPath={(path) => {
                onChange({ $kind: "ref", path });
                setPickerOpen(false);
              }}
              onClose={() => setPickerOpen(false)}
            />
          )}
        </div>
      )}

      {/* Mode: Safe Expression */}
      {mode === "expr" && (
        <div>
          <div className="inspector-input-action">
            <input
              id={inputId}
              ref={inputRef as any}
              value={String(value?.expr ?? "")}
              onChange={(e) => onChange({ $kind: "expr", expr: e.target.value })}
              placeholder={t("例如: extract_posts.count > 0 && $input.maxPages >= 2")}
              className="font-mono"
            />
            <StudioButton
              type="button"
              onClick={() => setPickerOpen(!pickerOpen)}
              className="studio-button inspector-field-action"
            >
              {t("+变量")}
            </StudioButton>
          </div>
          {pickerOpen && (
            <VariablePickerPopover
              groups={scopeGroups}
              onSelectPath={insertAtCursor}
              onClose={() => setPickerOpen(false)}
            />
          )}
        </div>
      )}

      {/* Mode: Literal / Rich Field Kinds */}
      {mode === "literal" && (
        <>
          {param.kind === "select" && (
            <Select
              id={inputId}
              value={String(value ?? param.default ?? "")}
              onChange={onChange}
              className="w-full"
              options={param.options ?? []}
              aria-label={param.label}
            />
          )}

          {param.kind === "profileSelect" && (() => {
            const profiles = nodeSpec?.profiles ?? [];
            const defaultProfile = profiles.find((p) => p.isDefault) ?? profiles[0];
            const options = [
              { value: "", label: defaultProfile ? t("跟随默认 ({name})", { name: defaultProfile.name }) : t("跟随默认配置") },
              ...profiles.map((p) => ({
                value: p.id,
                label: `${p.name}${p.isDefault ? t(" (默认)") : ""}${p.valid ? "" : t(" · 未完整")}`,
              })),
            ];
            return (
              <div className="inspector-profile-field">
                <Select
                  id={inputId}
                  value={String(value ?? "")}
                  onChange={onChange}
                  className="w-full"
                  options={options}
                  aria-label={param.label}
                />
                <StudioButton
                  type="button"
                  className="studio-button inspector-profile-manage"
                  onClick={() => openNodeManager({
                    packageId: nodeSpec?.managerPackageId || findPackageForTarget(packages, nodeSpec?.configTargetId || nodeSpec?.type)?.id,
                    nodeType: nodeSpec?.type,
                    targetId: nodeSpec?.configTargetId ?? undefined,
                    openConfig: true,
                    workflowContext: workflow,
                  })}
                >
                  <SlidersHorizontal size={13} /><span>{t("管理配置")}</span>
                </StudioButton>
              </div>
            );
          })()}

          {param.kind === "boolean" && (
            <label className="flex items-center gap-2 rounded-lg border border-slate-800 bg-slate-950/60 px-3 py-1.5 text-xs text-slate-300 cursor-pointer">
              <Switch
                aria-label={param.label}
                checked={Boolean(value ?? param.default)}
                onChange={onChange}
              />
              <span>{Boolean(value ?? param.default) ? t("已启用 (True)") : t("已关闭 (False)")}</span>
            </label>
          )}

          {param.kind === "number" && (
            <InputNumber
              id={inputId}
              value={Number(value ?? param.default ?? 0)}
              onChange={(next) => onChange(next ?? 0)}
              className="w-full"
            />
          )}

          {param.kind === "multiselect" && (
            <div className="flex flex-wrap gap-1.5 rounded-lg border border-slate-800 bg-slate-950/60 p-2">
              {(param.options || []).map((opt) => {
                const arr = Array.isArray(value) ? value : [];
                const active = arr.includes(opt.value);
                return (
                  <StudioButton
                    key={opt.value}
                    type="button"
                    aria-pressed={active}
                    onClick={() =>
                      onChange(active ? arr.filter((x) => x !== opt.value) : [...arr, opt.value])
                    }
                    className={`rounded-md px-2 py-1 text-[11px] border transition ${
                      active
                        ? "border-blue-500 bg-blue-600/25 text-blue-200"
                        : "border-slate-700 bg-slate-900 text-slate-400 hover:text-slate-200"
                    }`}
                  >
                    {opt.label}
                  </StudioButton>
                );
              })}
            </div>
          )}

          {(param.kind === "string" || param.kind === "any") && (
            <div>
              <div className="inspector-input-action">
                <input
                  id={inputId}
                  ref={inputRef as any}
                  value={String(value ?? "")}
                  onChange={(e) => onChange(e.target.value)}
                  placeholder={param.placeholder || t("输入文本，或点击右侧插入 {{ 上游变量 }}")}
                />
                <StudioButton
                  type="button"
                  onClick={() => setPickerOpen(!pickerOpen)}
                  className="studio-button inspector-field-action font-mono"
                  title={t("插入变量")} aria-label={t("{label}插入变量", { label: param.label })} aria-expanded={pickerOpen}
                >
                  {"{x}"}
                </StudioButton>
              </div>

              {/* Render interactive Variable Pills for referenced tokens */}
              {tokens.length > 0 && (
                <div className="mt-1.5 flex flex-wrap items-center gap-1">
                  <span className="text-[10px] text-slate-500">{t("已绑定变量:")}</span>
                  {tokens.map((tok, i) => (
                    <span
                      key={i}
                      className="inspector-variable-token"
                    >
                      <span>{tok}</span>
                      <StudioButton
                        type="button"
                        onClick={() => {
                          const escaped = tok.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
                          const next = String(value).replace(new RegExp(`\\{\\{\\s*${escaped}\\s*\\}\\}`), "");
                          onChange(next);
                        }}
                        className="hover:text-rose-300"
                        aria-label={t("移除变量 {token}", { token: tok })}
                      >
                        <X className="h-2.5 w-2.5" />
                      </StudioButton>
                    </span>
                  ))}
                </div>
              )}

              {pickerOpen && (
                <VariablePickerPopover
                  groups={scopeGroups}
                  onSelectPath={insertAtCursor}
                  onClose={() => setPickerOpen(false)}
                />
              )}
            </div>
          )}

          {(param.kind === "code" || param.kind === "json") && (
            <div>
              <textarea
                id={inputId}
                ref={inputRef as any}
                rows={param.kind === "code" ? 7 : 3}
                value={typeof value === "string" ? value : JSON.stringify(value ?? "", null, 2)}
                onChange={(e) => onChange(e.target.value)}
                placeholder={param.placeholder}
                className="w-full font-mono"
              />
            </div>
          )}

          {param.kind === "stringList" && (
            <input
              id={inputId}
              value={Array.isArray(value) ? value.join(", ") : String(value ?? "")}
              onChange={(e) =>
                onChange(
                  e.target.value
                    .split(",")
                    .map((s) => s.trim())
                    .filter(Boolean)
                )
              }
              placeholder={t("多个字段名用逗号分隔，如: title, url, score")}
              className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-xs text-slate-200"
            />
          )}

          {param.kind === "kv" && (
            <KvListEditor value={value} onChange={onChange} scopeGroups={scopeGroups} />
          )}
        </>
      )}
    </div>
  );
}

function KvListEditor({
  value,
  onChange,
  scopeGroups,
}: {
  value: any;
  onChange: (rows: Array<{ key: string; value: string }>) => void;
  scopeGroups: ScopeGroup[];
}) {
  const { t } = useI18n();
  const rows: Array<{ key: string; value: string }> = Array.isArray(value) ? value : [];
  const [activeRowPicker, setActiveRowPicker] = useState<number | null>(null);

  return (
    <div className="space-y-1.5 rounded-lg border border-slate-800 bg-slate-950/60 p-2">
      {rows.map((row, idx) => (
        <div key={idx} className="space-y-1">
          <div className="inspector-kv-row">
            <input
              value={row.key}
              onChange={(e) => {
                const next = [...rows];
                next[idx] = { ...row, key: e.target.value };
                onChange(next);
              }}
              placeholder={t("字段名 Key")}
              className="kv-key font-mono"
            />
            <input
              value={row.value}
              onChange={(e) => {
                const next = [...rows];
                next[idx] = { ...row, value: e.target.value };
                onChange(next);
              }}
              placeholder={t("值或 {{ 变量 }}")}
              className="kv-value font-mono"
            />
            <StudioButton
              type="button"
              onClick={() => setActiveRowPicker(activeRowPicker === idx ? null : idx)}
              className="studio-button inspector-field-action font-mono" aria-label={t("值中插入变量")} aria-expanded={activeRowPicker === idx}
            >
              {"{x}"}
            </StudioButton>
            <StudioButton
              type="button"
              onClick={() => onChange(rows.filter((_, i) => i !== idx))}
              className="studio-icon-button inspector-delete" aria-label={t("删除键值")}
            >
              <Trash2 className="h-3.5 w-3.5" />
            </StudioButton>
          </div>
          {activeRowPicker === idx && (
            <VariablePickerPopover
              groups={scopeGroups}
              onSelectPath={(path) => {
                const next = [...rows];
                next[idx] = { ...row, value: `${row.value}{{ ${path} }}` };
                onChange(next);
                setActiveRowPicker(null);
              }}
              onClose={() => setActiveRowPicker(null)}
            />
          )}
        </div>
      ))}
      <StudioButton
        type="button"
        onClick={() => onChange([...rows, { key: "", value: "" }])}
        className="flex items-center gap-1 text-[11px] text-blue-400 hover:text-blue-300"
      >
        <Plus className="h-3 w-3" /> {t("添加键值映射行")}
      </StudioButton>
    </div>
  );
}

export function NodeInspector({ onClose }: { onClose: () => void }) {
  const { locale, t, translateRuntimeMessage } = useI18n();
  const workflow = useWorkflowStore((s) => s.workflow);
  const selectedNodeId = useWorkflowStore((s) => s.selectedNodeId);
  const recentTrace = useWorkflowStore((s) => s.traces.filter((trace) => trace.nodeId === s.selectedNodeId).at(-1));
  const stepError = useWorkflowStore((s) => selectedNodeId ? s.nodeErrors[selectedNodeId] : undefined);
  const pinnedSamples = useWorkflowStore((s) => s.pinnedSamples);
  const staleSamples = useWorkflowStore((s) => s.runSource !== null && s.runSource !== s.workflow);
  const sessionId = useWorkflowStore((s) => s.sessionId);
  const browserBusy = useWorkflowStore((s) => s.isRunning || isAgentEditing(s));
  const actuatorOnline = useWorkflowStore((s) => s.actuatorOnline);
  const updateNodeLabel = useWorkflowStore((s) => s.updateNodeLabel);
  const renameNodeSlug = useWorkflowStore((s) => s.renameNodeSlug);
  const updateNodeConfig = useWorkflowStore((s) => s.updateNodeConfig);
  const updateNodePolicy = useWorkflowStore((s) => s.updateNodePolicy);
  const removeNode = useWorkflowStore((s) => s.removeNode);
  const handleActuatorEvent = useWorkflowStore((s) => s.handleActuatorEvent);
  const setLiveViewport = useWorkflowStore((s) => s.setLiveViewport);

  const [subTab, setSubTab] = useState<"params" | "output" | "policy">("params");
  const [stepRunning, setStepRunning] = useState(false);
  const [stepContext, setStepContext] = useState<{
    nodeId: string;
    workflow: GFlowNode[];
    reusedContext: boolean;
    preceding: number;
  } | null>(null);
  const [advancedNode, setAdvancedNode] = useState<string | null>(null);
  const advancedContentId = useId();
  const [fieldPreview, setFieldPreview] = useState<{ config: GFlowNode["config"]; rows: unknown[]; error?: string } | null>(null);

  const node: GFlowNode | null = useMemo(
    () => workflow.nodes.find((n) => n.id === selectedNodeId) || null,
    [workflow.nodes, selectedNodeId]
  );

  const catalog = useNodeCatalog();
  const scopeGroups = useMemo(
    () => computeReachableScopeGroups(selectedNodeId, workflow, pinnedSamples),
    [selectedNodeId, workflow, pinnedSamples, catalog, locale]
  );

  const outputSchema = useMemo(() => (node ? inferNodeOutputSchema(node) : null), [node, catalog]);

  if (!node) {
    return (
      <div className="inspector-empty">
        <span className="node-symbol"><Braces size={22} /></span>
        <strong>{t("选择一个节点")}</strong>
        <p>{t("在画布中选中节点，即可编辑参数和查看输出。")}</p>
      </div>
    );
  }

  const rawSpec = NODE_SPEC_MAP[node.type];
  const spec = rawSpec ? localizeNodeSpec(rawSpec, locale) : undefined;
  const rawScalarPreset = node.type === "extract.scalar" ? NODE_LIBRARY_MAP[`extract.scalar.${node.config.target ?? "text"}`] : undefined;
  const scalarPreset = rawScalarPreset ? localizeNodeSpec(rawScalarPreset, locale) : undefined;
  const advancedOpen = advancedNode === node.id;
  const rawCat = spec ? CATEGORY_MAP[spec.category] : undefined;
  const cat = rawCat ? localizeCategory(rawCat, locale) : undefined;
  const Icon = getNodeIcon(node.type, spec?.category);
  const sample = pinnedSamples[node.id];

  const handleRunSingleStep = async () => {
    const state = useWorkflowStore.getState();
    if (state.isRunning || isAgentEditing(state) || !state.actuatorOnline) return;
    state.setIsRunning(true);
    setStepRunning(true);
    setStepContext(null);
    handleActuatorEvent({ event: "node.started", nodeId: node.id });
    try {
      const resp = await csrfFetch(`/api/actuator/sessions/${sessionId}/step`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ workflow, nodeId: node.id }),
      });
      const data = await resp.json();
      if (!resp.ok) throw new Error(typeof data.detail === "string" ? data.detail : t("单步试跑请求失败（HTTP {status}）", { status: resp.status }));
      if (data.trace) {
        const traces: StepTrace[] = Array.isArray(data.traces) ? data.traces : [data.trace];
        state.recordStepTraces(traces);
        const preceding = new Set(traces.filter((trace) => trace.nodeId !== node.id).map((trace) => trace.nodeId)).size;
        setStepContext({
          nodeId: node.id,
          workflow: workflow.nodes,
          reusedContext: Boolean(data.reusedContext),
          preceding,
        });
        handleActuatorEvent({
          event: data.trace.status === "success" ? "node.completed"
            : data.trace.status === "skipped" ? "node.skipped" : "node.failed",
          nodeId: node.id,
          durationMs: data.trace.durationMs,
          output: data.trace.output,
          error: data.trace.error,
          pageUrl: data.pageUrl,
          screenshotBase64: data.screenshotBase64,
        });
      }
      if (data.screenshotBase64) {
        setLiveViewport(data.screenshotBase64, data.pageUrl, data.pageVersion);
      }
      setSubTab("output");
    } catch (err) {
      const error = err instanceof Error ? translateRuntimeMessage(err.message) : t("无法连接 geefox-actuator");
      handleActuatorEvent({
        event: "node.failed",
        nodeId: node.id,
        error,
      });
    } finally {
      setStepRunning(false);
      state.setIsRunning(false);
    }
  };

  const currentPreview = fieldPreview?.config === node.config ? fieldPreview : null;
  const isListExtraction = (node.config.mode ?? "list") === "list";
  const pickListItems = () => useWorkflowStore.getState().startElementPicker((element, choice, strategy) => {
    const group = choice === "collection" ? element.collection : null;
    const selectors = group ?? element;
    const selector = strategy === "xpath" ? selectors.xpathSelector : group?.selector ?? element.cssSelector;
    if (!selector) return t("当前模式没有可用的列表定位器。");
    const current = useWorkflowStore.getState().workflow.nodes.find(({ id }) => id === node.id)?.config;
    if (!current) return t("找不到要填回的节点。");
    const fields = current.fields;
    const defaults = NODE_SPEC_MAP["extract.structured"].defaultConfig.fields;
    const canFillFields = !Array.isArray(fields) || !fields.length || JSON.stringify(fields) === JSON.stringify(defaults);
    const title = strategy === "xpath" ? group?.fields?.titleXPath : group?.fields?.titleSelector;
    const link = strategy === "xpath" ? group?.fields?.linkXPath : group?.fields?.linkSelector;
    const suggestedFields: StructuredFieldSpec[] | undefined = canFillFields && title && link ? [
      { name: "title", selector: title, type: "string", source: "innerText", strategy, transforms: ["trim"] },
      { name: "url", selector: link, type: "url", source: "resolvedUrl", strategy, attribute: "href", transforms: ["trim"] },
    ] : undefined;
    updateNodeConfig(node.id, {
      containerLocator: { strategy, selector,
        frameChain: element.frameChain ?? [], nth: group ? "all" : "first" },
      ...(suggestedFields ? { fields: suggestedFields } : {}),
    });
  }, { collection: true, nodeId: node.id, strategy: node.config.containerLocator?.strategy === "xpath" ? "xpath" : "css",
    label: t("点选一条列表项，自动查找同类项") });

  const showFields = async () => {
    const state = useWorkflowStore.getState();
    if (state.isRunning || isAgentEditing(state)) return;
    if (!state.livePageUrl || state.livePageUrl === "about:blank") {
      setFieldPreview({ config: node.config, rows: [], error: t("先在浏览器预览打开要采集的页面。") });
      state.setCenterView("browser");
      return;
    }
    setFieldPreview(null);
    state.setIsRunning(true);
    try {
      const response = await csrfFetch(`/api/actuator/sessions/${sessionId}/step`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ workflow, nodeId: node.id, sampleLimit: 5 }),
      });
      const result = await response.json();
      if (!response.ok) throw new Error(typeof result.detail === "string" ? result.detail : t("字段预览失败。"));
      if (result.trace.status !== "success") throw new Error(result.trace.error || t("未能读取字段。"));
      const rows = isListExtraction ? result.trace.output?.items ?? [] : [result.trace.output];
      setFieldPreview({ config: node.config, rows });
    } catch (cause) {
      setFieldPreview({
        config: node.config,
        rows: [],
        error: cause instanceof Error ? translateRuntimeMessage(cause.message) : t("字段预览失败。"),
      });
    } finally {
      state.setIsRunning(false);
    }
  };

  const params = spec?.params ?? [];
  const isAdvancedParam = (param: NodeParamSpec) => {
    if (node.type === "page.navigate") return ["referer", "captureResponsePattern"].includes(param.key);
    return Boolean(scalarPreset && (["target", "trim", "multiple", "outerHtml"].includes(param.key) ||
      (param.key === "attributeName" && scalarPreset.preset?.target === "resolvedUrl")));
  };
  const renderParam = (p: NodeParamSpec) => {
    if (p.showWhen) {
      const shouldShow = Object.entries(p.showWhen).every(([depKey, allowed]) =>
        allowed.includes(String(node.config?.[depKey] ?? spec?.defaultConfig?.[depKey] ?? ""))
      );
      if (!shouldShow) return null;
    }

    if (p.kind === "locator") {
      return (
        <SmartLocatorEditor
          key={node.id + ":" + p.key}
          label={p.label}
          value={node.config?.[p.key]}
          onChange={(loc) => updateNodeConfig(node.id, { [p.key]: loc })}
          scopeGroups={scopeGroups}
          onPick={node.type === "extract.structured" && p.key === "containerLocator" && isListExtraction ? pickListItems : undefined}
        />
      );
    }

    if (p.kind === "fieldExtractorList") {
      return (
        <div key={node.id + ":" + p.key} className="space-y-2">
          <FieldExtractorTable
            fields={node.config?.[p.key] || []}
            onChange={(fields) => updateNodeConfig(node.id, { [p.key]: fields })}
            collection={isListExtraction ? node.config.containerLocator : null}
            onPickCollection={isListExtraction ? pickListItems : undefined}
            onAddPicked={(field) => {
              const latest = useWorkflowStore.getState().workflow.nodes.find((entry) => entry.id === node.id)?.config[p.key];
              const rows = Array.isArray(latest) ? latest : [];
              const names = new Set(rows.map((entry) => entry.name));
              let name = field.name;
              for (let suffix = 2; names.has(name); suffix++) name = `${field.name}_${suffix}`;
              updateNodeConfig(node.id, { [p.key]: [...rows, { ...field, name }] });
            }}
          />
          <StudioButton type="button" className="studio-button" disabled={browserBusy || !actuatorOnline}
            onClick={() => void showFields()}>
            {isListExtraction ? t("预览采集字段（前 5 条）") : t("预览采集字段")}
          </StudioButton>
          {currentPreview?.error && <p className="text-xs text-rose-300" role="alert">{translateRuntimeMessage(currentPreview.error)}</p>}
          {currentPreview && !currentPreview.error && <DatasetInspector name={t("当前网页字段预览")} rows={currentPreview.rows} compact />}
        </div>
      );
    }

    return (
      <ParamValueEditor
        key={node.id + ":" + p.key}
        param={{ ...p, default: p.default ?? spec?.defaultConfig?.[p.key] }}
        value={Object.hasOwn(node.config, p.key) ? node.config[p.key] : spec?.defaultConfig?.[p.key]}
        onChange={(val) => updateNodeConfig(node.id, { [p.key]: val })}
        scopeGroups={scopeGroups}
        nodeSpec={spec}
        workflow={workflow}
        packages={catalog?.packages}
      />
    );
  };

  const stepContextText = stepContext && stepContext.nodeId === node.id && stepContext.workflow === workflow.nodes
    ? [
        stepContext.reusedContext && t("沿用已有运行状态"),
        stepContext.preceding > 0 && t("执行了 {count} 个前置节点", { count: stepContext.preceding }),
      ].filter(Boolean).join(" · ")
    : "";

  return (
    <div className="inspector-content" data-dense={spec?.params.some((param) =>
      ["locator", "kv", "fieldExtractorList", "json", "code"].includes(param.kind))}>
      {/* Node Header */}
      <div className="inspector-hero" style={{ "--node-accent": cat?.color } as CSSProperties}>
        <div className="inspector-node-heading">
          <div className="inspector-node-id">
            <span className="node-symbol"><Icon size={20} strokeWidth={1.8} /></span>
            <div className="min-w-0 flex-1">
              <input className="inspector-name" aria-label={t("节点名称")} value={nodeDisplayName(node)} spellCheck={false}
                onChange={(e) => updateNodeLabel(node.id, e.target.value)} />
            </div>
          </div>
          {!spec?.isEntry && (
            <StudioButton type="button" onClick={() => removeNode(node.id)} disabled={browserBusy}
              className="studio-icon-button inspector-delete" title={t("删除此节点")} aria-label={t("删除此节点")}><Trash2 size={15} /></StudioButton>
          )}
          <StudioButton className="studio-icon-button" aria-label={t("关闭节点检查器")} title={t("关闭节点检查器")}
            onClick={onClose}><X size={17} /></StudioButton>
        </div>
      </div>

      {/* Inspector Sub-Tabs */}
      <div className="inspector-tabs">
        {([
          { id: "params", label: t("配置") },
          { id: "output", label: t("输入与输出") },
          { id: "policy", label: t("执行策略") },
        ] as const).map((tab) => (
          <StudioButton
            key={tab.id}
            type="button"
            onClick={() => setSubTab(tab.id)}
            aria-pressed={subTab === tab.id}
          >
            {tab.label}
            {tab.id === "output" && sample !== undefined && <span className="sample-dot" data-tooltip={t("已有样本")} />}
          </StudioButton>
        ))}
      </div>

      {/* Sub-Tab 1: Parameters */}
      {subTab === "params" && (
        <div className="inspector-form">
          {node.type.startsWith("custom.") && !spec && <p className="composite-error" role="alert">
            {t("缺少 {type}，请从节点库重新安装对应版本。", { type: node.type })}
          </p>}
          {spec?.packageId && (spec.available === false || node.packageDigest && node.packageDigest !== spec.digest)
            && <p className="composite-error" role="alert">{t("此节点需要重新安装原始版本或缺少的依赖。")}</p>}
          {!node.disabled && spec?.availability?.usable === false && (
            <div className="inspector-unavailable-banner" role="alert">
              <div className="inspector-unavailable-copy">
                <AlertTriangle size={15} />
                <div>
                  <strong>
                    {spec.availability.status === "engine_missing"
                      ? t("缺少 CloakBrowser 引擎")
                      : spec.availability.status === "needs_config"
                        ? t("节点待配置")
                        : spec.availability.status === "config_invalid"
                          ? t("节点配置异常")
                          : t("节点已停用")}
                  </strong>
                  <p>{spec.availability.reason ? translateRuntimeMessage(spec.availability.reason) : t("请先在节点管理器中完成配置并启用后使用。")}</p>
                </div>
              </div>
              {spec.availability.status === "engine_missing" ? (
                <StudioButton
                  type="button"
                  className="studio-button primary-button"
                  onClick={() => window.dispatchEvent(new CustomEvent("geefox:open-runtime", { detail: { runtimeId: "rt_cloakbrowser" } }))}
                >
                  {t("前往运行环境安装")}
                </StudioButton>
              ) : (
                <StudioButton
                  type="button"
                  className="studio-button primary-button"
                  onClick={() => openNodeManager({
                    packageId: spec.managerPackageId || spec.packageId || undefined,
                    nodeType: node.type,
                    targetId: spec.configTargetId ?? undefined,
                    openConfig: true,
                    guideMessage: spec.availability?.reason,
                    workflowContext: workflow,
                  })}
                >
                  {t("去节点管理器配置")}
                </StudioButton>
              )}
            </div>
          )}
          {spec?.packageId && (!spec.implementation || spec.implementation === "composite") && (
            <CompositeNodeContents key={node.type} type={node.type} />
          )}
          {spec?.packageId && (spec.implementation === "http_template" || spec.implementation === "python_handler") && (
            <div className="inspector-custom-node-bar">
              <span>{spec.implementation === "http_template" ? t("HTTP 模板自定义节点") : t("Python 处理器自定义节点")}</span>
              <StudioButton
                type="button"
                className="studio-button"
                onClick={() => openNodeManager({
                  packageId: spec.managerPackageId || spec.packageId || undefined,
                  nodeType: node.type,
                  targetId: spec.configTargetId ?? undefined,
                  openConfig: false,
                  workflowContext: workflow,
                })}
              >
                {t("在节点管理器中查看 / 编辑")}
              </StudioButton>
            </div>
          )}
          {node.type === "output.emit" ? (
            <OutputEmitConfigEditor
              node={node}
              onChangeConfig={(patch) => updateNodeConfig(node.id, patch)}
              renderSourceEditor={() => {
                const sourceParam = params.find((p) => p.key === "source");
                return sourceParam ? renderParam(sourceParam) : null;
              }}
              renderDatasetEditor={() => {
                const datasetParam = params.find((p) => p.key === "datasetName");
                return datasetParam ? renderParam(datasetParam) : null;
              }}
            />
          ) : node.type === "net.proxy" ? (
            <ProxyConfigEditor
              node={node}
              onChangeConfig={(patch) => updateNodeConfig(node.id, patch)}
              renderParamByKey={(key) => {
                const p = params.find((entry) => entry.key === key);
                return p ? renderParam(p) : null;
              }}
            />
          ) : (
            <>
              {params
                .filter((param) => !isAdvancedParam(param))
                .filter((param) => {
                  if (node.type === "flow.start") {
                    return ![
                      "proxyMode", "proxyProfileId", "proxyUrl", "syncProxyTimezone",
                      "fingerprintMode", "fingerprintSeed", "fingerprintPlatform", "geoipMode", "webrtcMode", "viewportMode", "humanizePreset",
                    ].includes(param.key);
                  }
                  if (node.type === "net.http_request" || node.type === "cloak.profile_scope") {
                    return !["proxyMode", "proxyProfileId", "proxyUrl", "syncProxyTimezone"].includes(param.key);
                  }
                  return true;
                })
                .map(renderParam)}
              {node.type === "flow.start" && (
                <Disclosure
                  key={`${node.id}:cloak-overrides`}
                  className="inspector-advanced-cloak"
                  label={<span className="inline-flex items-center gap-1.5"><ShieldCheck size={14} aria-hidden="true" /> {t("指纹与反检测覆盖（CloakBrowser）")}</span>}
                >
                  <div className="inspector-advanced-fields">
                    {params
                      .filter((p) => ["fingerprintMode", "fingerprintSeed", "fingerprintPlatform", "geoipMode", "webrtcMode", "viewportMode", "humanizePreset"].includes(p.key))
                      .map(renderParam)}
                  </div>
                </Disclosure>
              )}
              {(node.type === "cloak.profile_scope" || node.type === "cloak.identity_switch" || (node.type === "cloak.swarm_pool" && node.config?.identityStrategy === "vault_profiles")) && (
                <div className="inspector-custom-node-bar">
                  <span className="inline-flex items-center gap-1.5"><ShieldCheck size={13} aria-hidden="true" /> {t("Cloak 持久指纹档案库")}</span>
                  <StudioButton
                    type="button"
                    className="studio-button"
                    onClick={() => openNodeManager({
                      packageId: "builtin.cloakbrowser",
                      nodeType: node.type,
                      drawerTab: "vault",
                      workflowContext: workflow,
                    })}
                  >
                    {t("管理 Cloak 档案库")}
                  </StudioButton>
                </div>
              )}
              {node.type === "cloak.swarm_pool" && (() => {
                const cloakPkg = catalog?.packages?.find((p) => p.id === "builtin.cloakbrowser");
                const defaultProf = cloakPkg?.profiles?.find((p) => p.isDefault) ?? cloakPkg?.profiles?.[0];
                const rawCap = Number(defaultProf?.values?.maxConcurrentInstances ?? 4);
                const pkgCap = Number.isFinite(rawCap) && rawCap >= 1 ? Math.min(16, Math.round(rawCap)) : 4;
                const reqConc = Number(node.config?.concurrency ?? 2);
                if (!Number.isFinite(reqConc) || reqConc <= pkgCap) return null;
                return (
                  <div className="inspector-unavailable-banner" role="alert">
                    <div className="inspector-unavailable-copy">
                      <AlertTriangle size={15} />
                      <div>
                        <strong>{t("并发数超出扩展包上限")}</strong>
                        <p>{t("节点并发数 ({req}) 超过扩展包全局上限 ({cap})，运行时将自动限制为 {cap}。", { req: reqConc, cap: pkgCap })}</p>
                      </div>
                    </div>
                    <StudioButton
                      type="button"
                      className="studio-button"
                      onClick={() => openNodeManager({
                        packageId: "builtin.cloakbrowser",
                        targetId: "builtin.cloakbrowser",
                        openConfig: true,
                        workflowContext: workflow,
                      })}
                    >
                      {t("调整并发上限")}
                    </StudioButton>
                  </div>
                );
              })()}
              {(node.type === "flow.start" || node.type === "net.http_request" || node.type === "cloak.profile_scope") && (
                <ProxyConfigEditor
                  node={node}
                  onChangeConfig={(patch) => updateNodeConfig(node.id, patch)}
                  renderParamByKey={(key) => {
                    const p = params.find((entry) => entry.key === key);
                    return p ? renderParam(p) : null;
                  }}
                />
              )}
              {(scalarPreset || node.type === "page.navigate") && <>
                <StudioButton className="disclosure-trigger inspector-advanced-trigger" aria-expanded={advancedOpen}
                  aria-controls={advancedContentId} onClick={() => setAdvancedNode(advancedOpen ? null : node.id)}>
                  {scalarPreset ? t("高级读取参数") : t("更多导航选项")}<DisclosureIndicator />
                </StudioButton>
                <DisclosureContent id={advancedContentId} open={advancedOpen}>
                  <div className="inspector-advanced-fields">{params.filter(isAdvancedParam).map(renderParam)}</div>
                </DisclosureContent>
              </>}
            </>
          )}
        </div>
      )}

      {/* Sub-Tab 2: Output Schema & Pinned Sample */}
      {subTab === "output" && (
        <div className="inspector-details space-y-3">
          {stepContextText &&
            <p className="text-xs text-slate-400" role="status">{stepContextText}</p>}
          {recentTrace?.inputPreview && <Disclosure defaultOpen className="inspector-run-input"
            label={recentTrace.iteration != null ? t("实际输入 · 第 {round} 轮", { round: recentTrace.iteration + 1 }) : t("实际输入")}>
            <JsonViewer data={recentTrace.inputPreview} compact defaultExpandDepth={2} maxHeight={220} />
          </Disclosure>}
          <div className="rounded-xl border border-slate-800 bg-slate-950/70 p-3 space-y-2">
            <div className="flex items-center justify-between">
              <span className="text-xs font-semibold text-slate-200">{t("下游引用路径预览")}</span>
              <span className="font-mono text-[11px] text-emerald-400">{outputSchema?.type}</span>
            </div>
            <div className="font-mono text-[11px] text-blue-300 bg-slate-900 rounded p-2 border border-slate-800">
              {`{{ ${node.slug} }}`}
              {outputSchema?.properties?.map((prop) => (
                <div key={prop.name} className="pl-3 text-slate-300 mt-0.5">
                  ↳ <span className="text-emerald-300">{`${node.slug}.${prop.name}`}</span>{" "}
                  <span className="text-slate-500">({prop.type})</span>
                </div>
              ))}
            </div>
          </div>

          <div className="space-y-1.5">
            <span className="text-xs font-semibold text-slate-200">{t("最近一次试跑真实产出数据")}</span>
            {staleSamples && sample !== undefined && !(stepContext?.nodeId === node.id && stepContext.workflow === workflow.nodes)
              && <p className="text-xs text-amber-300">{t("此样本来自改动前的运行。")}</p>}
            {sample === undefined ? (
              <div className="rounded-xl border border-dashed border-slate-800 p-6 text-center text-xs text-slate-500">
                {t("尚未试跑该节点。点击右上角「单步试跑」或顶部「运行完整流程」即可在此固定真实样本数据！")}
              </div>
            ) : (
              <JsonViewer data={sample} compact defaultExpandDepth={2} maxHeight={260} />
            )}
          </div>
        </div>
      )}

      {/* Sub-Tab 3: Runtime Policy */}
      {subTab === "policy" && (
        <div className="inspector-details space-y-3">
          <label className="inspector-variable">
            <span className="field-label">{t("变量标识")}</span>
            <span className="inspector-slug">
              <span aria-hidden="true">#</span>
              <input aria-label={t("变量标识")} defaultValue={node.slug} key={node.id + ":" + node.slug} spellCheck={false}
                onBlur={(event) => renameNodeSlug(node.id, event.target.value)} />
            </span>
          </label>
          {spec?.description && <Disclosure key={node.id} defaultOpen className="inspector-description"
            label={<><BookOpen size={14} aria-hidden="true" /> {t("节点说明")}</>}>
            <code>{node.type}</code><p>{scalarPreset?.description ?? spec.description}</p>
          </Disclosure>}
          <div className="flex items-center gap-2 text-xs font-semibold text-slate-200">
            <Shield className="h-4 w-4 text-blue-400" />
            <span>{t("节点级超时、自动重试与异常降级策略")}</span>
          </div>

          <div>
            <label className="block text-xs text-slate-300 mb-1">{t("最大超时时间 (ms)")}</label>
            <input
              type="number"
              value={node.policy?.timeoutMs ?? 30000}
              onChange={(e) => updateNodePolicy(node.id, { timeoutMs: Number(e.target.value || 30000) })}
              className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-xs text-slate-200"
            />
          </div>

          <div className="inspector-form-grid">
            <div>
              <label className="block text-xs text-slate-300 mb-1">{t("失败自动重试次数")}</label>
              <input
                type="number"
                min={0}
                max={10}
                value={node.policy?.retryCount ?? 0}
                onChange={(e) => updateNodePolicy(node.id, { retryCount: Number(e.target.value || 0) })}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-xs text-slate-200"
              />
            </div>
            <div>
              <label className="block text-xs text-slate-300 mb-1">{t("重试退避间隔 (ms)")}</label>
              <input
                type="number"
                value={node.policy?.retryBackoffMs ?? 1000}
                onChange={(e) => updateNodePolicy(node.id, { retryBackoffMs: Number(e.target.value || 1000) })}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-xs text-slate-200"
              />
            </div>
          </div>

          <div>
            <label className="block text-xs text-slate-300 mb-1">{t("最终失败处理方式 (onError)")}</label>
            <Select
              value={node.policy?.onError || "fail"}
              onChange={(nextValue) => updateNodePolicy(node.id, { onError: nextValue })}
              className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-xs text-slate-200"
            >
              <Select.Option value="fail">{t("抛出异常（或交由外层异常捕获容器处理）")}</Select.Option>
              <Select.Option value="continue_with_null">{t("忽略错误并输出 null 继续下游")}</Select.Option>
              <Select.Option value="fallback_value">{t("使用自定义兜底默认值继续下游")}</Select.Option>
            </Select>
          </div>
        </div>
      )}
      <footer className="inspector-footer">
        {stepError && <p role="alert" className="break-words text-xs text-rose-300">{translateRuntimeMessage(stepError)}</p>}
        <StudioButton type="button" onClick={handleRunSingleStep} disabled={browserBusy || !actuatorOnline}
          className="studio-button step-button" title={t("试跑到这个节点，优先沿用已有的前置状态")}>
          {stepRunning ? <Loader2 size={15} className="animate-spin" /> : <Play size={15} />}
          {t("单步试跑")}
        </StudioButton>
      </footer>
    </div>
  );
}
