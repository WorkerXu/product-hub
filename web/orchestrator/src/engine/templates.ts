import rawWorkflowTemplates from "@protocol/workflow-templates.json";
import { getLocale, t } from "@/i18n";
import {
  FieldSchema,
  GFlowEdge,
  GFlowNode,
  GFlowWorkflow,
  NODE_SPEC_MAP,
  RuntimePolicy,
  StateSlotDef,
} from "@/protocol/types";
import { layoutGFlowNodes } from "./autoLayout";

export interface WorkflowTemplateEntry {
  key: string;
  pattern: string;
  title: string;
  shortLabel: string;
  badge: string;
  description: string;
  realWorldScenarios: string[];
  adaptationChecklist: string[];
  pitfalls: string[];
  nodeCount: number;
  workflow: GFlowWorkflow;
}

interface RawWorkflowTemplatePolicy {
  timeoutMs?: number;
  retryCount?: number;
  retryBackoffMs?: number;
  onError?: string;
  fallbackValue?: unknown;
  jitterDelayMs?: number[] | null;
}

interface RawWorkflowTemplateNode {
  id: string;
  type: string;
  label: string;
  parentId?: string | null;
  connectFromId?: string | null;
  connectFromHandle?: string | null;
  config?: Record<string, unknown>;
  policy?: RawWorkflowTemplatePolicy;
}

interface RawWorkflowTemplate {
  pattern: string;
  shortLabel: string;
  badge: string;
  title: string;
  whenToUse: string;
  realWorldScenarios?: string[];
  adaptationChecklist?: string[];
  pitfalls?: string[];
  inputs?: FieldSchema[];
  stateSchema?: StateSlotDef[];
  nodes: RawWorkflowTemplateNode[];
}

function withLayout(wf: GFlowWorkflow): GFlowWorkflow {
  return {
    ...wf,
    nodes: layoutGFlowNodes(wf.nodes, wf.edges),
  };
}

function localizedWorkflowGetter(build: () => GFlowWorkflow): () => GFlowWorkflow {
  let cachedLocale: string | null = null;
  let cachedWorkflow: GFlowWorkflow | null = null;
  return () => {
    const locale = getLocale();
    if (!cachedWorkflow || cachedLocale !== locale) {
      cachedLocale = locale;
      cachedWorkflow = build();
    }
    return structuredClone(cachedWorkflow);
  };
}

function normalizeNodePolicy(rawPolicy?: RawWorkflowTemplatePolicy): RuntimePolicy | undefined {
  if (!rawPolicy) return undefined;
  const rawJitter = rawPolicy.jitterDelayMs;
  const jitterDelayMs: [number, number] | null | undefined =
    Array.isArray(rawJitter) && rawJitter.length === 2
      ? [Number(rawJitter[0]), Number(rawJitter[1])]
      : rawJitter === null
        ? null
        : undefined;

  return {
    timeoutMs: typeof rawPolicy.timeoutMs === "number" ? rawPolicy.timeoutMs : 30000,
    retryCount: typeof rawPolicy.retryCount === "number" ? rawPolicy.retryCount : 0,
    retryBackoffMs: typeof rawPolicy.retryBackoffMs === "number" ? rawPolicy.retryBackoffMs : 1000,
    onError:
      rawPolicy.onError === "continue_with_null" || rawPolicy.onError === "fallback_value"
        ? rawPolicy.onError
        : "fail",
    ...(rawPolicy.fallbackValue !== undefined
      ? { fallbackValue: structuredClone(rawPolicy.fallbackValue) }
      : {}),
    ...(jitterDelayMs !== undefined ? { jitterDelayMs } : {}),
  };
}

function buildTemplateWorkflow(raw: RawWorkflowTemplate): GFlowWorkflow {
  const inputs: FieldSchema[] = (raw.inputs ?? []).map((input) => ({
    ...structuredClone(input),
    ...(input.description ? { description: t(input.description) } : {}),
  }));
  const stateSchema: StateSlotDef[] = structuredClone(raw.stateSchema ?? []);
  const nodes: GFlowNode[] = [];
  const edges: GFlowEdge[] = [];

  for (const rawNode of raw.nodes) {
    const spec = NODE_SPEC_MAP[rawNode.type];
    const config: Record<string, any> = {
      ...structuredClone(spec?.defaultConfig ?? {}),
      ...structuredClone(rawNode.config ?? {}),
    };
    const parentId = rawNode.parentId ? rawNode.parentId : undefined;
    const policy = normalizeNodePolicy(rawNode.policy);

    nodes.push({
      id: rawNode.id,
      slug: rawNode.id,
      type: rawNode.type,
      label: t(rawNode.label),
      ...(parentId ? { parentId } : {}),
      position: { x: 0, y: 0 },
      config,
      ...(policy ? { policy } : {}),
    });

    if (rawNode.connectFromId) {
      const handle = rawNode.connectFromHandle || "out";
      edges.push({
        id: `e_${rawNode.connectFromId}_${rawNode.id}_${handle}`,
        source: rawNode.connectFromId,
        target: rawNode.id,
        sourceHandle: handle,
        targetHandle: "in",
      });
    }
  }

  return withLayout({
    version: "1.0",
    id: `tpl_${raw.pattern}`,
    name: t(raw.shortLabel || raw.title),
    description: t(raw.whenToUse),
    inputs,
    stateSchema,
    nodes,
    edges,
  });
}

const RAW_TEMPLATES = (
  rawWorkflowTemplates as unknown as { version?: string; templates: RawWorkflowTemplate[] }
).templates;

export const BUILTIN_TEMPLATES: WorkflowTemplateEntry[] = RAW_TEMPLATES.map((raw) => {
  const getWorkflow = localizedWorkflowGetter(() => buildTemplateWorkflow(raw));
  return {
    key: raw.pattern,
    pattern: raw.pattern,
    nodeCount: raw.nodes.length,
    get title() {
      return t(raw.title);
    },
    get shortLabel() {
      return t(raw.shortLabel);
    },
    get badge() {
      return t(raw.badge);
    },
    get description() {
      return t(raw.whenToUse);
    },
    get realWorldScenarios() {
      return (raw.realWorldScenarios ?? []).map((item) => t(item));
    },
    get adaptationChecklist() {
      return (raw.adaptationChecklist ?? []).map((item) => t(item));
    },
    get pitfalls() {
      return (raw.pitfalls ?? []).map((item) => t(item));
    },
    get workflow() {
      return getWorkflow();
    },
  };
});

export function getBuiltinTemplates(): WorkflowTemplateEntry[] {
  return BUILTIN_TEMPLATES;
}

export function getTemplateByPattern(pattern: string): WorkflowTemplateEntry | undefined {
  const normalized = (pattern || "").trim();
  return BUILTIN_TEMPLATES.find((tpl) => tpl.pattern === normalized);
}

export function getTemplateShortLabel(pattern: string): string | undefined {
  return getTemplateByPattern(pattern)?.shortLabel;
}
