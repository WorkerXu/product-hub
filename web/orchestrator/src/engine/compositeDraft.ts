import { inferNodeOutputSchema } from "@/engine/scopeAnalyzer";
import { getLocale, t } from "@/i18n";
import { localizeNodeSpec } from "@/i18n/nodeSpecsI18n";
import { NODE_SPEC_MAP, type GFlowNode, type GFlowWorkflow, type NodeParamSpec, type TypeDescriptor } from "@/protocol/types";

type InputKind = Extract<NodeParamSpec["kind"], "string" | "number" | "boolean" | "locator" | "json" | "any">;
export type DraftInput = {
  key: string; label: string; kind: InputKind; required: boolean; default?: unknown;
  path?: string; config?: { nodeId: string; key: string };
};
export type DraftOutput = TypeDescriptor & { name: string; path: string; required?: boolean };
export type CompositeDraft = {
  workflow: GFlowWorkflow; graph: GFlowWorkflow; ids: Set<string>;
  entry: GFlowNode; exit: GFlowNode; inputs: DraftInput[]; outputs: DraftOutput[];
};

const PATH = /^\$?\w+(?:\.\w+|\[\d+\])*$/;
const rootOf = (path: string) => path.split(/[.[]/, 1)[0];
const unique = (key: string, used: string[]) => {
  const base = key.replace(/\W+/g, "_").replace(/^\d+/, "") || "value";
  let candidate = base;
  for (let index = 2; used.includes(candidate); index++) candidate = `${base}_${index}`;
  return candidate;
};

function visitBindings(value: unknown, path: (value: string) => string, complex: (value: string) => void): unknown {
  const edit = (expression: string) => {
    const text = expression.trim();
    if (PATH.test(text)) return path(text);
    complex(text);
    return expression;
  };
  if (typeof value === "string") {
    return value.replace(/\{\{\s*([^{}]+?)\s*\}\}|\$\{([^{}]+)\}/g,
      (token, a, b) => token.replace(a ?? b, edit(a ?? b)));
  }
  if (Array.isArray(value)) return value.map(item => visitBindings(item, path, complex));
  if (!value || typeof value !== "object") return value;
  const object = value as Record<string, unknown>;
  if (object.$kind === "literal") return value;
  if (object.$kind === "ref" && typeof object.path === "string") return { ...object, path: edit(object.path) };
  if (object.$kind === "expr" && typeof object.expr === "string") return { ...object, expr: edit(object.expr) };
  return Object.fromEntries(Object.entries(object).map(([key, item]) => [key, visitBindings(item, path, complex)]));
}

function schemaAt(node: GFlowNode, path: string): TypeDescriptor {
  let schema = inferNodeOutputSchema(node);
  for (const key of path.split(/[.\[\]]+/).slice(1).filter(Boolean)) {
    schema = (schema.type === "array" ? schema.items : schema.properties?.find(prop => prop.name === key)) ?? { type: "any" };
  }
  return { type: schema.type, ...(schema.items && { items: schema.items }),
    ...(schema.properties && { properties: schema.properties }) };
}

function authorKind(kind: NodeParamSpec["kind"] | undefined): InputKind {
  if (kind === "locator" || kind === "number" || kind === "boolean" || kind === "string") return kind;
  if (kind === "json" || kind === "kv" || kind === "fieldExtractorList" || kind === "stringList") return "json";
  return "any";
}

export function exposeConfig(node: GFlowNode, key: string, inputs: DraftInput[]): DraftInput {
  const rawSpec = NODE_SPEC_MAP[node.type];
  const spec = rawSpec ? localizeNodeSpec(rawSpec, getLocale()) : undefined;
  const param = spec?.params.find(item => item.key === key);
  let value = node.config[key] ?? param?.default;
  if (typeof value === "string" && /\{\{|\$\{/.test(value)
    || value && typeof value === "object" && "$kind" in value) value = undefined;
  return { key: unique(key, inputs.map(input => input.key)), label: param?.label ?? key,
    kind: authorKind(param?.kind), required: value == null, default: value, config: { nodeId: node.id, key } };
}

export function prepareComposite(workflow: GFlowWorkflow, selected: string[]): CompositeDraft {
  const ids = new Set(selected);
  // A selected container includes its entire body.
  for (let size = 0; size !== ids.size;) {
    size = ids.size;
    workflow.nodes.forEach(node => { if (node.parentId && ids.has(node.parentId)) ids.add(node.id); });
  }
  const nodes = workflow.nodes.filter(node => ids.has(node.id));
  const top = nodes.filter(node => !node.parentId || !ids.has(node.parentId));
  if (!top.length || new Set(top.map(node => node.parentId ?? null)).size !== 1) throw new Error(t("请选择同一作用域中的节点。"));
  if (nodes.some(node => node.disabled || ["flow.start", "output.emit", "code.script"].includes(node.type))) {
    throw new Error(t("请选择已启用的普通节点。流程入口、标准结果输出和脚本不能封装。"));
  }
  const edges = workflow.edges.filter(edge => ids.has(edge.source) && ids.has(edge.target));
  const topIds = new Set(top.map(node => node.id));
  const entries = top.filter(node => !edges.some(edge => topIds.has(edge.source) && edge.target === node.id));
  const exits = top.filter(node => !edges.some(edge => edge.source === node.id && topIds.has(edge.target)));
  if (entries.length !== 1 || exits.length !== 1) throw new Error(t("选区需要一个执行入口和一个正常出口。"));
  const [entry] = entries;
  const [exit] = exits;
  const internal = new Map(nodes.flatMap(node => [[node.slug, node], [node.id, node]] as const));
  const localState = new Set(nodes.filter(node => node.type === "data.transform")
    .map(node => node.config.stateKey ?? "items"));
  const inputs: DraftInput[] = [];
  const outputs: DraftOutput[] = [];
  for (const node of workflow.nodes) {
    visitBindings(node.config, path => {
      const root = rootOf(path);
      const source = internal.get(root);
      if (ids.has(node.id)) {
        const stateName = path.split(".")[1];
        if (!source && !["$loop", "$tab", "$error"].includes(root)
          && !(["$state", "state"].includes(root) && localState.has(stateName))
          && !inputs.some(input => input.path === path)) {
          const name = unique(path.split(".").at(-1) ?? root, inputs.map(input => input.key));
          inputs.push({ key: name, label: path, kind: "any", required: true, path });
        }
      } else if (source && topIds.has(source.id)) {
        const canonical = source.slug + path.slice(root.length);
        if (!outputs.some(output => output.path === canonical)) {
          outputs.push({ name: unique(path.split(".").at(-1) ?? root, outputs.map(item => item.name)),
            path: canonical, ...schemaAt(source, path) });
        }
      }
      return path;
    }, () => {});
  }
  const graph = structuredClone({
    version: "1.0", id: "composite", name: t("封装节点"),
    inputs: [], stateSchema: workflow.stateSchema.filter(slot => localState.has(slot.name))
      .map(({ name, type }) => ({ name, type })),
    nodes: nodes.map(node => ({ ...node, parentId: topIds.has(node.id) ? null : node.parentId })),
    edges,
  });
  return { workflow, graph, ids, entry, exit, inputs, outputs };
}

export function buildCompositePackage(draft: CompositeDraft, metadata: {
  id: string; version: string; label: string; description: string; category: string; requiresPage: boolean;
}, inputs: DraftInput[], outputs: DraftOutput[]) {
  const graph = structuredClone(draft.graph);
  graph.name = metadata.label;
  const { id, version, ...node } = metadata;
  const dependencies: Record<string, string> = {};
  for (const entry of graph.nodes) {
    const spec = NODE_SPEC_MAP[entry.type];
    if (entry.type.startsWith("custom.")) {
      if (!spec?.digest || entry.packageDigest && entry.packageDigest !== spec.digest) {
        throw new Error(t("请先安装原始节点 {type}。", { type: entry.type }));
      }
      dependencies[entry.type] = spec.digest;
      entry.packageDigest = spec.digest;
    }
    entry.config = visitBindings(entry.config, path => {
      const input = inputs.find(item => item.path === path);
      return input ? `$input.${input.key}` : path;
    }, () => {}) as GFlowNode["config"];
    for (const input of inputs) {
      if (input.config?.nodeId === entry.id) entry.config[input.config.key] = { $kind: "ref", path: `$input.${input.key}` };
    }
  }
  return {
    manifest: { id, version, implementation: "composite", formatVersion: 1, coreContract: "1.0",
      dependencies: Object.keys(dependencies), dependencyDigests: dependencies },
    node: { ...node, params: inputs.map(({ key, label, kind, required, default: value }) =>
      ({ key, label, kind, required, default: value })), outputs, entryId: draft.entry.id, exitId: draft.exit.id },
    graph,
  };
}

export function replaceCompositeSelection(draft: CompositeDraft, type: string, inputs: DraftInput[], outputs: DraftOutput[]): GFlowWorkflow {
  const rawSpec = NODE_SPEC_MAP[type];
  if (!rawSpec?.available) throw new Error(t("请先保存节点到节点库。"));
  const spec = localizeNodeSpec(rawSpec, getLocale());
  const { workflow, ids, entry, exit } = draft;
  if (draft.graph.nodes.some(node => node.type === "data.transform"
    && !["composeObject", "jmespath"].includes(node.config.operation))) {
    throw new Error(t("选区包含全局状态写入。节点已可单独安装使用，如需替换请先将状态写入移到封装外。"));
  }
  const rest = workflow.nodes.filter(node => !ids.has(node.id));
  const slug = unique(spec.defaultSlug, rest.flatMap(node => [node.id, node.slug]));
  const nodeId = `node_${crypto.randomUUID()}`;
  const oldRoots = new Map(workflow.nodes.filter(node => ids.has(node.id))
    .flatMap(node => [[node.id, node.slug], [node.slug, node.slug]] as const));
  const rewrite = (path: string) => {
    const root = rootOf(path);
    const old = oldRoots.get(root);
    if (!old) return path;
    const output = outputs.find(item => item.path === old + path.slice(root.length));
    if (!output) throw new Error(t("下游仍在引用 {path}，请先将它公开为输出。", { path }));
    return `${slug}.${output.name}`;
  };
  const checkComplex = (expression: string) => {
    if (expression.split(/[^\w$]+/).some(token => oldRoots.has(token))) {
      throw new Error(t("下游表达式 {expression} 需要先改为可映射的变量绑定。", { expression }));
    }
  };
  const edges = workflow.edges.flatMap(edge => {
    const insideSource = ids.has(edge.source), insideTarget = ids.has(edge.target);
    if (insideSource && insideTarget) return [];
    if (insideSource && (edge.source !== exit.id || edge.sourceHandle !== "out") || insideTarget && edge.target !== entry.id) {
      throw new Error(t("选区外的连线需要接在封装入口或正常出口上。"));
    }
    return [{ ...edge, source: insideSource ? nodeId : edge.source, target: insideTarget ? nodeId : edge.target }];
  });
  return { ...workflow, edges, nodes: [
    ...rest.map(node => ({ ...node, config: visitBindings(node.config, rewrite, checkComplex) as GFlowNode["config"] })),
    { id: nodeId, slug, type, packageDigest: spec.digest, label: spec.label, position: entry.position,
      parentId: entry.parentId, config: { ...spec.defaultConfig, ...Object.fromEntries(inputs
        .filter(input => input.path).map(input => [input.key, { $kind: "ref", path: input.path }])) } },
  ] };
}
