import { getLocale, t, translateRuntimeMessage } from "@/i18n";
import { localizeNodeSpec } from "@/i18n/nodeSpecsI18n";
import { GFlowWorkflow, NODE_SPEC_MAP, nodeDisplayName } from "@/protocol/types";

export interface DiagnosticIssue {
  nodeId?: string;
  severity: "error" | "warning";
  message: string;
}

const TOKEN_SCAN_RE = /\{\{\s*([a-zA-Z0-9_$.]+)/g;

export function analyzeWorkflowDiagnostics(workflow: GFlowWorkflow): DiagnosticIssue[] {
  const issues: DiagnosticIssue[] = [];
  if (workflow.nodes.length === 0) {
    issues.push({ severity: "warning", message: t("画布为空，请从左侧拖入节点或使用右侧 Agent 自动生成。") });
    return issues;
  }

  const startNodes = workflow.nodes.filter((n) => n.type === "flow.start");
  if (startNodes.length === 0) {
    issues.push({ severity: "warning", message: t("缺少「流程入口与环境 (flow.start)」节点，将默认从首个无入边节点启动。") });
  }

  const knownSlugs = new Set<string>([
    "$input", "input", "$state", "state", "$loop", "loop", "$error", "error", "$cloak", "cloak", "$swarm", "swarm",
  ]);
  for (const n of workflow.nodes) {
    knownSlugs.add(n.slug);
    knownSlugs.add(n.id);
  }

  const connectedTargets = new Set(workflow.edges.map((e) => e.target));
  const connectedSources = new Set(workflow.edges.map((e) => e.source));
  const locale = getLocale();

  for (const node of workflow.nodes) {
    const rawSpec = NODE_SPEC_MAP[node.type];
    const spec = rawSpec ? localizeNodeSpec(rawSpec, locale) : undefined;
    const displayLabel = nodeDisplayName(node);
    if (!spec) {
      issues.push({ nodeId: node.id, severity: "error", message: node.type.startsWith("custom.")
        ? t("缺少封装节点 {type}，请从节点库重新安装。", { type: node.type })
        : t("未知的节点类型: {type}", { type: node.type }) });
      continue;
    }
    if (spec.packageId && (spec.available === false || node.packageDigest && node.packageDigest !== spec.digest)) {
      issues.push({ nodeId: node.id, severity: "error", message: t("「{label}」缺少依赖或所需版本，请重新安装节点包。", { label: displayLabel }) });
    }
    if (!node.disabled && spec.availability && !spec.availability.usable) {
      const reason = spec.availability.reason
        ? translateRuntimeMessage(spec.availability.reason)
        : t("请在节点管理器中配置并启用。");
      issues.push({
        nodeId: node.id,
        severity: "error",
        message: t("「{label}」当前不可用：{reason}", { label: displayLabel, reason }),
      });
    }

    if (!spec.isEntry && !node.parentId && workflow.nodes.length > 1) {
      if (!connectedTargets.has(node.id) && !connectedSources.has(node.id)) {
        issues.push({ nodeId: node.id, severity: "warning", message: t("节点「{label}」尚未连接至主流程。", { label: displayLabel }) });
      }
    }

    for (const p of spec.params) {
      if (!p.required) continue;
      if (p.showWhen) {
        const visible = Object.entries(p.showWhen).every(([k, allowed]) =>
          allowed.includes(String(node.config?.[k] ?? ""))
        );
        if (!visible) continue;
      }
      const val = node.config?.[p.key];
      if (p.kind === "locator") {
        if (!val || (!val.selector && !val.$kind && typeof val !== "string")) {
          issues.push({ nodeId: node.id, severity: "error", message: t("「{label}」缺少必填定位器: {param}", { label: displayLabel, param: p.label }) });
        }
      } else if (val === undefined || val === null || val === "") {
        issues.push({ nodeId: node.id, severity: "error", message: t("「{label}」缺少必填参数: {param}", { label: displayLabel, param: p.label }) });
      }
    }

    // Check dangling variable references in stringified config
    const rawJson = JSON.stringify(node.config || {});
    let m: RegExpExecArray | null;
    TOKEN_SCAN_RE.lastIndex = 0;
    while ((m = TOKEN_SCAN_RE.exec(rawJson)) !== null) {
      const rootRef = m[1].split(".")[0];
      if (rootRef && !knownSlugs.has(rootRef)) {
        issues.push({
          nodeId: node.id,
          severity: "warning",
          message: t("「{label}」引用了不存在的变量标识: {rootRef}", { label: displayLabel, rootRef }),
        });
      }
    }
  }

  return issues;
}
