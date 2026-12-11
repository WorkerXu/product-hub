import type { GFlowWorkflow } from "@/protocol/types";

export interface CodeFlowInputSchema {
  name: string;
  type: "string" | "number" | "boolean" | "object" | "array" | "url" | "any";
  label?: string;
  description?: string;
  default?: unknown;
  required?: boolean;
  secret?: boolean;
  options?: unknown[] | null;
}

export interface CodeFlowOutputSchema {
  datasetName: string;
  businessKeyField?: string;
  label?: string;
}

export interface CodeFlowWorkflow {
  kind: "code_flow";
  version: string;
  id: string;
  name: string;
  description: string;
  entryCode: string;
  inputs: CodeFlowInputSchema[];
  outputs: CodeFlowOutputSchema[];
  requiredSecrets: string[];
  sharedModules: string[];
  dependsOn: string[];
  autoTriggerOnUpstream: boolean;
  timeoutSeconds: number;
  browserMode: "none" | "managed";
  browserCdpEnabled?: boolean;
}

export type AnyRuleWorkflow = CodeFlowWorkflow | GFlowWorkflow;

export interface CodeFlowStageLog {
  timestamp?: string;
  level?: string;
  message: string;
  fields?: Record<string, unknown>;
}

export interface CodeFlowStageDatasetSummary {
  received: number;
  inserted: number;
  deduped: number;
  skipped: number;
  mode?: string;
  dryRun?: boolean;
}

export interface CodeFlowStage {
  id: string;
  name: string;
  label: string;
  status: "running" | "completed" | "failed" | "skipped" | string;
  startedAt?: string | null;
  finishedAt?: string | null;
  durationMs: number;
  metrics?: Record<string, unknown>;
  datasets?: Record<string, CodeFlowStageDatasetSummary>;
  logs?: CodeFlowStageLog[];
  error?: string | null;
}

export interface CodeFlowHttpStats {
  requests?: number;
  retries?: number;
  errors?: number;
}

export interface CodeFlowRunPayload {
  ok?: boolean;
  runId: string;
  ruleId?: string;
  status: "queued" | "running" | "completed" | "failed" | "stopped" | string;
  durationMs?: number;
  error?: string | null;
  result?: unknown;
  stages: CodeFlowStage[];
  datasets?: Record<string, unknown[]>;
  logs?: CodeFlowStageLog[];
  dryRun?: boolean;
  httpStats?: CodeFlowHttpStats;
  sessionId?: string | null;
  startedAt?: string | null;
  finishedAt?: string | null;
}

export interface CodeFlowSnapshot {
  id: string;
  ruleId: string;
  version: number;
  flowKind: string;
  name: string;
  description: string;
  note: string;
  workflow: CodeFlowWorkflow;
  createdAt: string;
}

export interface SharedModuleRef {
  ruleId: string;
  ruleName: string;
}

export interface SharedModuleRecord {
  name: string;
  description: string;
  code: string;
  version: number;
  referencedBy: SharedModuleRef[];
  createdAt: string;
  updatedAt: string;
}

export interface SecretProfileRecord {
  id: string;
  name: string;
  description: string;
  fieldNames: string[];
  maskedFields: Record<string, string>;
  configuredFields: string[];
  createdAt: string;
  updatedAt: string;
}

export function isCodeFlowWorkflow(workflow: unknown): workflow is CodeFlowWorkflow {
  return Boolean(
    workflow
    && typeof workflow === "object"
    && (workflow as Record<string, unknown>).kind === "code_flow",
  );
}

export const STARTER_CODE_FLOW_TEMPLATE = `def run(ctx):
    mode = ctx.inputs.get("syncMode") or "incremental"
    with ctx.stage("fetch", "拉取数据") as st:
        ctx.log("开始执行", mode=mode)
        items = [
            {"record_key": "demo_1", "title": "示例商品", "price": 99.0},
        ]
        res = ctx.emit(
            "demo_items",
            items,
            business_key="record_key",
            mode=mode,
        )
        st.metric("inserted", res["inserted"])
    return {"mode": mode, "inserted": res["inserted"]}
`;

export function createStarterCodeFlow(name = "新建代码流"): CodeFlowWorkflow {
  const id = `wf_${Math.random().toString(16).slice(2, 10)}${Date.now().toString(16).slice(-4)}`;
  return {
    kind: "code_flow",
    version: "1.0",
    id,
    name,
    description: "",
    entryCode: STARTER_CODE_FLOW_TEMPLATE,
    inputs: [
      {
        name: "syncMode",
        label: "同步模式",
        type: "string",
        default: "incremental",
        required: false,
        secret: false,
        options: ["full", "incremental"],
      },
    ],
    outputs: [
      {
        datasetName: "demo_items",
        businessKeyField: "record_key",
        label: "示例数据集",
      },
    ],
    requiredSecrets: [],
    sharedModules: [],
    dependsOn: [],
    autoTriggerOnUpstream: false,
    timeoutSeconds: 1800,
    browserMode: "none",
    browserCdpEnabled: false,
  };
}
