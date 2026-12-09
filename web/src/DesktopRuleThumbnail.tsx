import { NODE_CARD_WIDTH, nodeCardHeight } from "@/components/canvas/NodeCards";
import { scopeSize } from "@/components/canvas/flowgramDocument";
import { orderNodesByParent } from "@/engine/autoLayout";
import { CATEGORY_MAP, NODE_SPEC_MAP, type GFlowWorkflow } from "@/protocol/types";

export function DesktopRuleThumbnail({ workflow }: { workflow: GFlowWorkflow }) {
  if (!workflow.nodes.length) return null;

  const geometry = new Map<string, {
    x: number;
    y: number;
    width: number;
    height: number;
    container: boolean;
    color: string;
  }>();
  let left = Infinity;
  let top = Infinity;
  let right = -Infinity;
  let bottom = -Infinity;

  for (const node of orderNodesByParent(workflow.nodes)) {
    const parent = node.parentId ? geometry.get(node.parentId) : undefined;
    const spec = NODE_SPEC_MAP[node.type];
    const container = Boolean(spec?.isContainer);
    const { width, height } = container ? scopeSize(node, false) : {
      width: NODE_CARD_WIDTH,
      height: nodeCardHeight(spec?.outputHandles.length ?? 1),
    };
    const x = node.position.x + (parent?.x ?? 0);
    const y = node.position.y + (parent?.y ?? 0);
    const color = (spec && CATEGORY_MAP[spec.category]?.color) || "var(--accent)";
    geometry.set(node.id, { x, y, width, height, container, color });
    left = Math.min(left, x);
    top = Math.min(top, y);
    right = Math.max(right, x + width);
    bottom = Math.max(bottom, y + height);
  }

  const nodes = Array.from(geometry.entries());
  return (
    <svg className="desktop-rule-thumbnail" viewBox={`${left} ${top} ${right - left} ${bottom - top}`} aria-hidden="true">
      <g fill="var(--surface-raised)" stroke="var(--line-strong)" strokeWidth={1}>
        {nodes.filter(([, node]) => node.container).map(([id, { x, y, width, height }]) => (
          <rect key={id} x={x} y={y} width={width} height={height} rx={10} vectorEffect="non-scaling-stroke" />
        ))}
      </g>
      <g fill="none" stroke="var(--diagram-line)" strokeWidth={0.8}>
        {workflow.edges.map((edge) => {
          const source = geometry.get(edge.source);
          const target = geometry.get(edge.target);
          if (!source || !target) return null;
          const x = source.x + source.width;
          const y = source.y + (source.container ? 29 : source.height / 2);
          const targetX = target.x;
          const targetY = target.y + (target.container ? 29 : target.height / 2);
          const middle = (x + targetX) / 2;
          return <path key={edge.id} d={`M ${x} ${y} C ${middle} ${y}, ${middle} ${targetY}, ${targetX} ${targetY}`} vectorEffect="non-scaling-stroke" />;
        })}
      </g>
      <g fill="var(--surface)" strokeWidth={1}>
        {nodes.filter(([, node]) => !node.container).map(([id, { x, y, width, height, color }]) => (
          <rect key={id} x={x} y={y} width={width} height={height} rx={8} stroke={color} vectorEffect="non-scaling-stroke" />
        ))}
      </g>
    </svg>
  );
}
