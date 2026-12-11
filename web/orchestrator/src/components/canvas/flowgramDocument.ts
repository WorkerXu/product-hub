import type { WorkflowEdgeJSON, WorkflowJSON, WorkflowNodeJSON } from "@flowgram.ai/free-layout-editor";
import { NODE_SPEC_MAP, type GFlowEdge, type GFlowWorkflow } from "@/protocol/types";

export function sourcePort(handle?: string) {
  return handle && !["default", "next", "output"].includes(handle) ? handle : "out";
}

function connectionKey(edge: Pick<GFlowEdge, "source" | "target" | "sourceHandle" | "targetHandle">) {
  return JSON.stringify([edge.source, sourcePort(edge.sourceHandle), edge.target, edge.targetHandle || "in"]);
}

const COLLAPSED_SIZE = { width: 264, height: 76 };

function hiddenAncestors(workflow: GFlowWorkflow, collapsed: ReadonlySet<string>) {
  const hidden = new Map<string, string>();
  if (!collapsed.size) return hidden;
  const parents = new Map(workflow.nodes.map(({ id, parentId }) => [id, parentId]));
  for (const { id } of workflow.nodes) {
    let covering: string | undefined;
    for (let parent = parents.get(id); parent; parent = parents.get(parent)) {
      if (collapsed.has(parent)) covering = parent;
    }
    if (covering) hidden.set(id, covering);
  }
  return hidden;
}

export function scopeSize(node: { width?: number; height?: number }, collapsed: boolean) {
  return collapsed ? COLLAPSED_SIZE : { width: node.width ?? 480, height: node.height ?? 240 };
}

export function toFlowgram(workflow: GFlowWorkflow, collapsed: ReadonlySet<string>): WorkflowJSON {
  const result: WorkflowJSON = { nodes: [], edges: [] };
  const records = new Map<string, WorkflowNodeJSON>();
  const scopes = new Map(workflow.nodes.map(({ id, parentId }) => [id, parentId || null]));
  const hidden = hiddenAncestors(workflow, collapsed);
  for (const node of workflow.nodes) {
    if (hidden.has(node.id)) continue;
    const isContainer = NODE_SPEC_MAP[node.type]?.isContainer;
    records.set(node.id, {
      id: node.id, type: node.type, meta: {
        position: { ...node.position },
        ...(isContainer ? { size: scopeSize(node, collapsed.has(node.id)) } : {}),
      },
      ...(isContainer ? { blocks: [], edges: [] } : {}),
    });
  }
  for (const [id, record] of records) {
    const parent = records.get(scopes.get(id) ?? "");
    (parent?.blocks ?? result.nodes).push(record);
  }
  for (const edge of workflow.edges) {
    if (!records.has(edge.source) || !records.has(edge.target)) continue;
    const sourceScope = scopes.get(edge.source);
    const parent = sourceScope && sourceScope === scopes.get(edge.target) ? records.get(sourceScope) : undefined;
    const line: WorkflowEdgeJSON = {
      sourceNodeID: edge.source, targetNodeID: edge.target,
      sourcePortID: sourcePort(edge.sourceHandle), targetPortID: edge.targetHandle || "in",
    };
    (parent?.edges ?? result.edges).push(line);
  }
  return result;
}

export function fromFlowgram(document: WorkflowJSON, workflow: GFlowWorkflow, collapsed: ReadonlySet<string>) {
  const positions = new Map<string, { x: number; y: number }>();
  const edges: GFlowEdge[] = [];
  const previous = new Map(workflow.edges.map((edge) => [connectionKey(edge), edge]));
  const round = (value: number) => Math.round(value * 100) / 100;
  const visit = (scope: { nodes: WorkflowNodeJSON[]; edges: WorkflowEdgeJSON[] }) => {
    for (const node of scope.nodes) {
      if (node.meta?.position) {
        const { x, y } = node.meta.position;
        positions.set(node.id, { x: round(x), y: round(y) });
      }
      if (node.blocks) visit({ nodes: node.blocks, edges: node.edges ?? [] });
    }
    for (const line of scope.edges) {
      const edge = {
        source: line.sourceNodeID, target: line.targetNodeID,
        sourceHandle: String(line.sourcePortID || "out"), targetHandle: String(line.targetPortID || "in"),
      };
      edges.push(previous.get(connectionKey(edge)) ?? { ...edge, id: `edge_${crypto.randomUUID()}` });
    }
  };
  visit(document);
  const hidden = hiddenAncestors(workflow, collapsed);
  for (const node of workflow.nodes) {
    const covering = hidden.get(node.id);
    if (covering && positions.has(covering)) positions.set(node.id, node.position);
  }
  for (const edge of workflow.edges) {
    if ((hidden.has(edge.source) || hidden.has(edge.target)) && positions.has(edge.source) && positions.has(edge.target)) edges.push(edge);
  }
  const oldOrder = new Map(workflow.edges.map(({ id }, index) => [id, index]));
  edges.sort((left, right) => (oldOrder.get(left.id) ?? Infinity) - (oldOrder.get(right.id) ?? Infinity));
  return { positions, edges };
}
