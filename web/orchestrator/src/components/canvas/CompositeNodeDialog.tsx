import { Checkbox, Input, Modal } from "@arco-design/web-react";
import { Download, PackagePlus, Play, Plus, X } from "lucide-react";
import { useId, useState } from "react";
import { StudioButton } from "@/components/ui/StudioButton";
import { StudioSelect } from "@/components/ui/StudioSelect";
import { Disclosure } from "@/components/ui/Disclosure";
import { JsonViewer } from "@/components/ui/JsonViewer";
import { buildCompositePackage, exposeConfig, replaceCompositeSelection, type CompositeDraft, type DraftInput, type DraftOutput } from "@/engine/compositeDraft";
import { installNodePackage, postNodeDraft } from "@/engine/nodePackages";
import { NODE_CATALOG, NODE_SPEC_MAP, nodeDisplayName, type StepTrace } from "@/protocol/types";
import { inferNodeOutputSchema } from "@/engine/scopeAnalyzer";
import { isAgentEditing, useWorkflowStore } from "@/store/useWorkflowStore";
import { useI18n } from "@/i18n";
import { localizeCategory, localizeNodeSpec } from "@/i18n/nodeSpecsI18n";

export type CompositeRevision = {
  id: string; version: string; label: string; description: string; category: string; requiresPage: boolean;
};

export function CompositeNodeDialog({ draft, revision, close }: { draft: CompositeDraft; revision?: CompositeRevision; close: () => void }) {
  const { t, locale, translateRuntimeMessage } = useI18n();
  const inputKinds = { any: t("自动"), string: t("文本"), number: t("数字"), boolean: t("布尔值"), locator: t("定位器"), json: "JSON" };
  const outputKinds = { any: t("自动"), string: t("文本"), number: t("数字"), boolean: t("布尔值"), url: t("网址"), object: t("对象"), array: t("数组") };
  const [label, setLabel] = useState(revision?.label ?? nodeDisplayName(draft.entry));
  const [id, setId] = useState(revision?.id ?? `custom.local.${draft.entry.slug.replace(/[^a-z0-9_]/gi, "_").toLowerCase().replace(/^[^a-z]+/, "") || "node"}`);
  const [version, setVersion] = useState(revision?.version ?? "1.0.0");
  const [description, setDescription] = useState(revision?.description ?? "");
  const [category, setCategory] = useState(revision?.category ?? NODE_SPEC_MAP[draft.entry.type]?.category ?? "data");
  const [requiresPage, setRequiresPage] = useState(revision?.requiresPage ?? draft.graph.nodes.some(node =>
    /^(extract|interact|wait)\./.test(node.type) || NODE_SPEC_MAP[node.type]?.requiresPage));
  const [inputs, setInputs] = useState(draft.inputs);
  const [outputs, setOutputs] = useState(draft.outputs);
  const [trialInput, setTrialInput] = useState("{}");
  const [result, setResult] = useState<StepTrace | null>(null);
  const [pending, setPending] = useState(false);
  const [installed, setInstalled] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [defaults, setDefaults] = useState<Record<number, string>>({});
  const outputPathsId = useId();
  const locked = useWorkflowStore(state => state.isRunning || isAgentEditing(state));
  const online = useWorkflowStore(state => state.actuatorOnline);
  const fields = draft.graph.nodes.flatMap(node => (NODE_SPEC_MAP[node.type]?.params ?? [])
    .filter(param => !inputs.some(input => input.config?.nodeId === node.id && input.config.key === param.key))
    .map(param => ({ node, param })));
  const changeInput = (index: number, patch: Partial<DraftInput>) => {
    setInstalled("");
    setInputs(items => items.map((item, i) => i === index ? { ...item, ...patch } : item));
  };
  const changeOutput = (index: number, patch: Partial<DraftOutput>) => {
    setInstalled("");
    setOutputs(items => items.map((item, i) => i === index ? { ...item, ...patch } : item));
  };
  const update = (setter: (value: string) => void) => (value: string) => { setInstalled(""); setter(value); };
  const action = async (kind: "save" | "export" | "test") => {
    setPending(true);
    setError("");
    setNotice("");
    if (kind === "test") setResult(null);
    try {
      const state = useWorkflowStore.getState();
      const params = inputs.map((input, index) => {
        if (!(index in defaults)) return input;
        const raw = defaults[index];
        try {
          const text = input.kind === "string" || input.kind === "locator" && !raw.trimStart().startsWith("{");
          return { ...input, default: !raw.trim() ? undefined : text ? raw : JSON.parse(raw) };
        } catch {
          throw new Error(t("「{label}」的默认值需要符合所选类型。", { label: input.label }));
        }
      });
      const packageDraft = buildCompositePackage(draft, { id, version, label: label.trim(), description, category, requiresPage }, params, outputs);
      if (kind === "test") {
        const values: unknown = JSON.parse(trialInput);
        if (!values || typeof values !== "object" || Array.isArray(values)) throw new Error(t("试跑参数须是 JSON 对象。"));
        state.setIsRunning(true);
        try {
          const response = await postNodeDraft("test", { package: packageDraft, inputs: values, sessionId: state.sessionId });
          const report = await response.json();
          setResult(report.traces?.[0] ?? null);
          if (report.error) setError(translateRuntimeMessage(report.error));
        } finally {
          state.setIsRunning(false);
        }
      } else {
        const response = await postNodeDraft("export", packageDraft);
        const blob = await response.blob();
        if (kind === "save") {
          setInstalled(await installNodePackage(blob));
          setNotice(t("已保存到节点库"));
        } else {
          const url = URL.createObjectURL(blob);
          const anchor = document.createElement("a");
          anchor.href = url;
          anchor.download = `${id}@${version}.gfn`;
          anchor.click();
          setTimeout(() => URL.revokeObjectURL(url), 1000);
        }
      }
    } catch (cause) {
      setError(cause instanceof Error ? translateRuntimeMessage(cause.message) : t("节点操作失败。"));
    } finally {
      setPending(false);
    }
  };
  const replace = () => {
    try {
      const state = useWorkflowStore.getState();
      if (state.workflow !== draft.workflow) throw new Error(t("当前流程已修改，请重新选中需要替换的节点。"));
      const next = replaceCompositeSelection(draft, installed, inputs, outputs);
      state.loadWorkflow(next);
      state.focusNode(next.nodes.at(-1)!.id, true);
      close();
    } catch (cause) {
      setError(cause instanceof Error ? translateRuntimeMessage(cause.message) : t("无法替换选区。"));
    }
  };
  const disabled = pending || locked || !online;
  return <Modal visible title={revision ? t("编辑封装节点版本") : t("封装为节点")} className="workbench-modal composite-dialog" footer={null}
    maskClosable={!pending} closable={!pending} onCancel={() => { if (!pending) close(); }}>
    <div className="composite-form">
      <div className="composite-boundary">
        <strong>{t("{count} 个内部步骤", { count: draft.graph.nodes.length })}</strong>
        <span>{nodeDisplayName(draft.entry)}{draft.entry.id !== draft.exit.id && ` → ${nodeDisplayName(draft.exit)}`}</span>
      </div>
      <div className="composite-fields">
        <label>{t("节点名称")}<Input value={label} onChange={update(setLabel)} /></label>
        <label>{t("分类")}<StudioSelect value={category} onChange={update(setCategory)}>
          {NODE_CATALOG.categories.map(item => <StudioSelect.Option key={item.key} value={item.key}>{localizeCategory(item, locale).label}</StudioSelect.Option>)}
        </StudioSelect></label>
        <label>{t("节点 ID")}<Input value={id} onChange={update(setId)} readOnly={!!revision} placeholder="custom.local.read_link" /></label>
        <label>{t("版本")}<Input value={version} onChange={update(setVersion)} placeholder="1.0.0" /></label>
      </div>
      <label>{t("用途")}<Input.TextArea value={description} onChange={update(setDescription)} rows={2}
        placeholder={t("描述适用场景，以及这个节点返回的内容")} /></label>
      <Checkbox checked={requiresPage} onChange={value => { setInstalled(""); setRequiresPage(value); }}>{t("调用前需要已打开网页")}</Checkbox>
      <section className="composite-section">
        <h3>{t("公开输入")}</h3>
        {inputs.map((input, index) => {
          const sourceNode = draft.graph.nodes.find(node => node.id === input.config?.nodeId);
          return <div key={index} className="composite-row">
          <label>{t("字段名")}<Input value={input.key} onChange={key => changeInput(index, { key })} /></label>
          <label>{t("显示名")}<Input value={input.label} onChange={text => changeInput(index, { label: text })} /></label>
          <label>{t("类型")}<StudioSelect value={input.kind} onChange={kind => changeInput(index, { kind })}>
            {Object.entries(inputKinds).map(([value, text]) => <StudioSelect.Option key={value} value={value}>{text}</StudioSelect.Option>)}
          </StudioSelect></label>
          <StudioButton className="studio-icon-button" aria-label={t("移除输入 {key}", { key: input.key })} onClick={() => {
            setDefaults(values => Object.fromEntries(Object.entries(values).filter(([key]) => Number(key) !== index)
              .map(([key, value]) => [Number(key) > index ? Number(key) - 1 : key, value])));
            setInputs(items => items.filter((_, i) => i !== index)); setInstalled("");
          }}><X size={14} /></StudioButton>
          <small>{input.path ?? `${sourceNode ? nodeDisplayName(sourceNode) : ""} · ${input.config?.key}`}</small>
          <div className="composite-input-options">
            <Input aria-label={t("{label}默认值", { label: input.label })} placeholder={t("默认值")}
              value={defaults[index] ?? (input.default == null ? "" :
                typeof input.default === "string" && ["string", "locator"].includes(input.kind) ? input.default : JSON.stringify(input.default))}
              onChange={value => { setInstalled(""); setDefaults(items => ({ ...items, [index]: value })); }} />
            <Checkbox checked={input.required} onChange={required => changeInput(index, { required })}>{t("必填")}</Checkbox>
          </div>
        </div>;
        })}
        <StudioSelect value={undefined} placeholder={t("公开一个内部配置项")} aria-label={t("公开内部配置项")}
          onChange={(index: number) => { const field = fields[index]; setInstalled(""); setInputs([...inputs, exposeConfig(field.node, field.param.key, inputs)]); }}>
          {fields.map(({ node, param }, index) => {
            const rawSpec = NODE_SPEC_MAP[node.type];
            const localizedParam = (rawSpec ? localizeNodeSpec(rawSpec, locale) : undefined)?.params.find(item => item.key === param.key) ?? param;
            return <StudioSelect.Option key={`${node.id}.${param.key}`} value={index}>
              {nodeDisplayName(node)} · {localizedParam.label}
            </StudioSelect.Option>;
          })}
        </StudioSelect>
      </section>
      <section className="composite-section">
        <h3>{t("公开输出")}</h3>
        {outputs.map((output, index) => <div className="composite-row" key={index}>
          <label>{t("字段名")}<Input value={output.name} onChange={name => changeOutput(index, { name })} /></label>
          <label>{t("来源路径")}<Input list={outputPathsId} value={output.path} placeholder={`${draft.exit.slug}.value`}
            onChange={path => changeOutput(index, { path })} /></label>
          <label>{t("类型")}<StudioSelect value={output.type} onChange={type => changeOutput(index, { type })}>
            {Object.entries(outputKinds).map(([value, text]) => <StudioSelect.Option key={value} value={value}>{text}</StudioSelect.Option>)}
          </StudioSelect></label>
          <StudioButton className="studio-icon-button" aria-label={t("移除输出 {name}", { name: output.name })} onClick={() => {
            setOutputs(items => items.filter((_, i) => i !== index)); setInstalled("");
          }}><X size={14} /></StudioButton>
          <div className="composite-input-options"><Checkbox checked={output.required ?? false}
            onChange={required => changeOutput(index, { required })}>{t("必须有值")}</Checkbox></div>
        </div>)}
        <StudioButton className="studio-button" onClick={() => { setInstalled(""); setOutputs([...outputs,
          { name: "", path: "", type: "any" }]); }}><Plus size={14} />{t("添加公开输出")}</StudioButton>
        <datalist id={outputPathsId}>
          {draft.graph.nodes.filter(node => !node.parentId).flatMap(node => [
            node.slug, ...(inferNodeOutputSchema(node).properties ?? []).map(field => `${node.slug}.${field.name}`),
          ]).map(path => <option key={path} value={path} />)}
        </datalist>
      </section>
      <Disclosure label={t("试跑封装节点")}>
        <label>{t("本次输入（JSON）")}<Input.TextArea value={trialInput} onChange={setTrialInput} rows={3} /></label>
        <StudioButton className="studio-button" disabled={disabled} onClick={() => void action("test")}><Play size={14} />{t("使用当前浏览器现场试跑")}</StudioButton>
        {result && <JsonViewer data={result} compact defaultExpandDepth={2} maxHeight={230} />}
      </Disclosure>
      {error && <p className="composite-error" role="alert">{translateRuntimeMessage(error)}</p>}
      {notice && <p role="status">{notice}</p>}
      <div className="composite-actions">
        <StudioButton className="studio-button" disabled={disabled} onClick={() => void action("export")}><Download size={15} />{t("导出节点包")}</StudioButton>
        {installed && !revision && <StudioButton className="studio-button" disabled={disabled} onClick={replace}>{t("替换选区")}</StudioButton>}
        <StudioButton className="studio-button primary-button" disabled={disabled} onClick={() => void action("save")}><PackagePlus size={15} />{t("保存到节点库")}</StudioButton>
      </div>
    </div>
  </Modal>;
}
