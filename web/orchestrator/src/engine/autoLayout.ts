import dagre from "dagre";
import { GFlowEdge, GFlowNode, NODE_SPEC_MAP } from "@/protocol/types";

const ACTION_NODE_WIDTH = 264;
const ACTION_NODE_HEIGHT = 136;
const CONTAINER_HEADER_HEIGHT = 62;
const CONTAINER_PADDING_X = 36;
const CONTAINER_PADDING_BOTTOM = 34;

export function orderNodesByParent(nodes: GFlowNode[]): GFlowNode[] {
  const ordered: GFlowNode[] = [];
  const byId = new Map(nodes.map((node) => [node.id, node]));
  const visited = new Set<string>();

  function visit(node: GFlowNode) {
    if (visited.has(node.id)) return;
    visited.add(node.id);
    const parent = node.parentId ? byId.get(node.parentId) : undefined;
    if (parent) visit(parent);
    ordered.push(node);
  }

  nodes.forEach(visit);
  return ordered;
}

function nodeSize(node: GFlowNode) {
  const container = NODE_SPEC_MAP[node.type]?.isContainer;
  return {
    width: node.width || (container ? 480 : ACTION_NODE_WIDTH),
    height: node.height || (container ? 240 : ACTION_NODE_HEIGHT),
  };
}

function layoutScope(nodes: GFlowNode[], edges: GFlowEdge[], inside: boolean) {
  const rankGap = inside ? 64 : 88;
  const graph = new dagre.graphlib.Graph();
  graph.setGraph({ rankdir: "LR", nodesep: inside ? 40 : 56, ranksep: rankGap });
  graph.setDefaultEdgeLabel(() => ({}));
  const ids = new Set(nodes.map((node) => node.id));
  const connected = new Set<string>();
  for (const node of nodes) graph.setNode(node.id, nodeSize(node));
  for (const edge of edges) {
    if (!ids.has(edge.source) || !ids.has(edge.target)) continue;
    graph.setEdge(edge.source, edge.target);
    connected.add(edge.source);
    connected.add(edge.target);
  }
  dagre.layout(graph);

  const columnsByCenter = new Map<number, GFlowNode[]>();
  for (const node of nodes) {
    if (!connected.has(node.id)) continue;
    const center = Math.round(graph.node(node.id).x);
    const column = columnsByCenter.get(center) ?? [];
    column.push(node);
    columnsByCenter.set(center, column);
  }
  const columns = [...columnsByCenter.entries()].sort(([a], [b]) => a - b).map(([, column]) => column);
  columns.push(...nodes.filter((node) => !connected.has(node.id)).map((node) => [node]));
  const maxRowWidth = inside ? (columns.length > 12 ? 1390 : 1050)
    : columns.length > 32 ? 2070 : columns.length > 16 ? 1720 : 1360;
  const startX = inside ? CONTAINER_PADDING_X : 64;
  let top = inside ? CONTAINER_HEADER_HEIGHT : 80;
  let left = startX;
  let maxRight = left;
  let rowBottom = top;
  let row: GFlowNode[][] = [];

  const placeRow = () => {
    const rowNodes = row.flat();
    if (!rowNodes.length) return;
    const connectedNodes = rowNodes.filter((node) => connected.has(node.id));
    const offset = connectedNodes.length
      ? Math.min(...connectedNodes.map((node) => graph.node(node.id).y - nodeSize(node).height / 2))
      : 0;
    let x = startX;
    for (const column of row) {
      const width = Math.max(...column.map((node) => nodeSize(node).width));
      for (const node of column) {
        const size = nodeSize(node);
        const y = connected.has(node.id) ? top + Math.round(graph.node(node.id).y - size.height / 2 - offset) : top;
        node.position = { x: Math.round(x + (width - size.width) / 2), y };
        rowBottom = Math.max(rowBottom, y + size.height);
      }
      maxRight = Math.max(maxRight, x + width);
      x += width + rankGap;
    }
  };

  for (const column of columns) {
    const width = Math.max(...column.map((node) => nodeSize(node).width));
    if (row.length && left + width - startX > maxRowWidth) {
      placeRow();
      top = rowBottom + (inside ? 53 : 74);
      left = startX;
      row = [];
    }
    row.push(column);
    left += width + rankGap;
  }
  placeRow();
  return { right: maxRight, bottom: rowBottom };
}

export function layoutGFlowNodes(nodes: GFlowNode[], edges: GFlowEdge[]): GFlowNode[] {
  const cloned = orderNodesByParent(nodes).map((node) => ({ ...node, position: { ...node.position } }));
  const byParent = new Map<string | null, GFlowNode[]>();
  for (const node of cloned) {
    const key = node.parentId || null;
    const siblings = byParent.get(key) ?? [];
    siblings.push(node);
    byParent.set(key, siblings);
  }

  for (const container of cloned.filter((node) => NODE_SPEC_MAP[node.type]?.isContainer).reverse()) {
    const children = byParent.get(container.id);
    if (!children?.length) {
      container.width ||= 460;
      container.height ||= 220;
      continue;
    }
    const box = layoutScope(children, edges, true);
    container.width = Math.max(460, box.right + CONTAINER_PADDING_X);
    container.height = Math.max(220, box.bottom + CONTAINER_PADDING_BOTTOM);
  }
  const root = byParent.get(null);
  if (root?.length) layoutScope(root, edges, false);
  return cloned;
}
