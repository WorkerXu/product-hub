import { useLayoutEffect, useRef } from "react";
import { CATEGORY_MAP, NODE_SPEC_MAP, type GFlowWorkflow } from "@/protocol/types";
import { NODE_CARD_WIDTH, nodeCardHeight } from "@/components/canvas/NodeCards";
import { scopeSize } from "@/components/canvas/flowgramDocument";
import { orderNodesByParent } from "@/engine/autoLayout";

const WIDTH = 88;
const HEIGHT = 56;

export function WorkflowThumbnail({ workflow }: { workflow: GFlowWorkflow }) {
  const canvas = useRef<HTMLCanvasElement>(null);

  useLayoutEffect(() => {
    const element = canvas.current;
    const ctx = element?.getContext("2d");
    if (!element || !ctx) return;
    const theme = getComputedStyle(element);
    const color = (name: string) => theme.getPropertyValue(name).trim();
    const density = window.devicePixelRatio || 1;
    element.width = Math.round(WIDTH * density);
    element.height = Math.round(HEIGHT * density);
    ctx.setTransform(density, 0, 0, density, 0, 0);
    ctx.fillStyle = color("--canvas-bg");
    ctx.fillRect(0, 0, WIDTH, HEIGHT);
    ctx.fillStyle = color("--grid-dot");
    for (let y = 4; y < HEIGHT; y += 5) {
      for (let x = 4; x < WIDTH; x += 5) ctx.fillRect(x, y, 1, 1);
    }

    const geometry = new Map<string, { x: number; y: number; width: number; height: number; container: boolean; paint: string }>();
    let left = Infinity, top = Infinity, right = -Infinity, bottom = -Infinity;
    for (const node of orderNodesByParent(workflow.nodes)) {
      const parent = node.parentId ? geometry.get(node.parentId) : undefined;
      const spec = NODE_SPEC_MAP[node.type];
      const container = Boolean(spec?.isContainer);
      const { width, height } = container ? scopeSize(node, false)
        : { width: NODE_CARD_WIDTH, height: nodeCardHeight(spec?.outputHandles.length ?? 1) };
      const x = node.position.x + (parent?.x ?? 0);
      const y = node.position.y + (parent?.y ?? 0);
      const paint = (spec && CATEGORY_MAP[spec.category]?.color) || color("--accent");
      geometry.set(node.id, { x, y, width, height, container, paint });
      left = Math.min(left, x);
      top = Math.min(top, y);
      right = Math.max(right, x + width);
      bottom = Math.max(bottom, y + height);
    }
    if (!geometry.size) return;
    const scale = Math.min((WIDTH - 14) / (right - left), (HEIGHT - 12) / (bottom - top), .16);
    const offsetX = (WIDTH - (right - left) * scale) / 2;
    const offsetY = (HEIGHT - (bottom - top) * scale) / 2;
    const mapX = (x: number) => offsetX + (x - left) * scale;
    const mapY = (y: number) => offsetY + (y - top) * scale;

    for (const { x, y, width, height, container } of geometry.values()) {
      if (!container) continue;
      ctx.beginPath();
      ctx.roundRect(mapX(x), mapY(y), width * scale, height * scale, 2);
      ctx.fillStyle = color("--surface-raised");
      ctx.fill();
      ctx.strokeStyle = color("--line-strong");
      ctx.stroke();
    }
    ctx.strokeStyle = color("--diagram-line");
    ctx.lineWidth = .7;
    for (const edge of workflow.edges) {
      const source = geometry.get(edge.source);
      const target = geometry.get(edge.target);
      if (!source || !target) continue;
      const x = mapX(source.x + source.width);
      const y = mapY(source.y + (source.container ? 29 : source.height / 2));
      const tx = mapX(target.x);
      const ty = mapY(target.y + (target.container ? 29 : target.height / 2));
      const middle = (x + tx) / 2;
      ctx.beginPath();
      ctx.moveTo(x, y);
      ctx.bezierCurveTo(middle, y, middle, ty, tx, ty);
      ctx.stroke();
    }
    for (const { x, y, width, height, container, paint } of geometry.values()) {
      if (container) continue;
      ctx.beginPath();
      ctx.roundRect(mapX(x), mapY(y), width * scale, Math.max(2, height * scale), 1.5);
      ctx.fillStyle = color("--surface");
      ctx.fill();
      ctx.strokeStyle = paint;
      ctx.stroke();
    }
  }, [workflow]);

  return <canvas ref={canvas} className="workflow-thumbnail" width={WIDTH} height={HEIGHT} aria-hidden="true" />;
}
