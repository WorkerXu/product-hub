import { Fragment, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  ArrowRight,
  ArrowUpRight,
  Check,
  CheckCircle2,
  Database,
  FileText,
  GitFork,
  Image as ImageIcon,
  Layers,
  Pause,
  Play,
  RotateCcw,
  ShieldAlert,
  SlidersHorizontal,
  Sparkles,
} from "lucide-react";
import { resolveFieldLabel } from "./ProductIntelSourceCompare";
import type {
  ParsedItemMatrixRow,
  ParsedItemVisualSlot,
} from "./productIntelParsedItemsTypes";

function renderHighlightedSnippet(text: string, ranges: [number, number][]): ReactNode {
  if (!text) return null;
  if (!ranges || ranges.length === 0) return text;
  const clean = ranges
    .filter((r) => Array.isArray(r) && r.length === 2 && Number.isFinite(r[0]) && Number.isFinite(r[1]))
    .map(([s, e]) => [Math.max(0, Math.min(text.length, s)), Math.max(0, Math.min(text.length, e))] as [number, number])
    .filter(([s, e]) => e > s)
    .sort((a, b) => a[0] - b[0]);

  if (clean.length === 0) return text;

  const nodes: ReactNode[] = [];
  let cursor = 0;
  clean.forEach(([start, end], idx) => {
    if (start < cursor) return;
    if (start > cursor) {
      nodes.push(<Fragment key={`t-${idx}`}>{text.slice(cursor, start)}</Fragment>);
    }
    nodes.push(
      <mark key={`m-${idx}`} className="pi-span-mark">
        {text.slice(start, end)}
      </mark>,
    );
    cursor = end;
  });
  if (cursor < text.length) {
    nodes.push(<Fragment key="t-tail">{text.slice(cursor)}</Fragment>);
  }
  return nodes;
}

function humanizeExtractTitle(mode: string, fallback: string): string {
  switch (mode) {
    case "structured_locked":
    case "structured_lock":
      return "直接读源表";
    case "structured_refinable":
      return "优先读源表";
    case "llm_9b_text":
      return "正文提取";
    case "llm_9b_visual":
    case "llm_9b_visual_adopted":
      return "看图采用";
    case "llm_9b_visual_abstained":
      return "看图未用";
    case "route_cpu":
      return "规则定类";
    case "route_4b_image":
    case "route_model_image":
      return "首图定类";
    case "route_4b_text":
    case "route_model_text":
      return "正文定类";
    case "derived":
    case "derived_rule":
      return "规则推算";
    case "m2_rule_scan":
    case "m2_rule_fill":
      return "规则补全";
    case "missing_text_only":
      return "正文无值";
    case "missing":
      return "无依据";
    default:
      return fallback
        .replace(/9B\s*联合看图采纳/g, "看图采用")
        .replace(/9B\s*联合看图/g, "看图识别")
        .replace(/9B\s*文本抽取/g, "正文提取")
        .replace(/9B\s*文本/g, "正文")
        .replace(/4B\s*/g, "")
        .replace(/M2\s*/g, "");
  }
}

function humanizeSourcePill(attr: ParsedItemMatrixRow): string {
  if (attr.finalStatus === "pending_oov") return "待审核";
  if (attr.decisionPath.extractNode.mode === "llm_9b_visual_abstained") return "看图未用";
  if (attr.finalStatus === "unverifiable") return "冲突";
  if (attr.finalStatus === "missing") return "未检出";
  switch (attr.source) {
    case "structured":
      return "源表";
    case "image":
      return "看图";
    case "derived":
      return "推算";
    case "route":
      return "定类";
    default:
      return "正文";
  }
}

function humanizeRuleTag(label: string | null | undefined): string {
  const s = (label || "").trim();
  if (!s) return "";
  if (s === "公共词典标准词") return "标准词";
  if (s === "已审同义词规则") return "同义词";
  if (s === "已审俗称规则") return "俗称";
  if (s === "开放值确定性归一") return "数值归一";
  if (s === "一级路由树分支") return "类目分支";
  return s;
}

function humanizeAbstainText(code: string | null | undefined, label: string | null | undefined): string {
  switch ((code || "").trim()) {
    case "lexicon_oov":
      return "保留原词";
    case "conflict_unverifiable":
      return "多源冲突";
    case "m2_r65_logo_or_pattern":
      return "非系列词";
    case "m2_retired_concept_invalidated":
      return "旧词已停用";
    default:
      if (label && label.trim() && label.trim() !== code) return label.trim();
      return "";
  }
}

function humanizeUnitInfo(raw: string | null | undefined): string {
  if (!raw) return "";
  return raw.replace(/^轴值\s*/, "数值 ");
}

type ChannelId = "structured" | "text" | "image";
type OutcomeId = "canonical" | "oov" | "abstain";
type NodeId = ChannelId | "extract" | "clean" | OutcomeId;

interface EdgeGeom {
  id: string;
  from: NodeId;
  to: NodeId;
  vertical?: boolean;
  tone: "cobalt" | "amber" | "muted";
  d: string;
  x1: number;
  y1: number;
  x2: number;
  y2: number;
  midX: number;
  midY: number;
  phaseStart: number;
  phaseEnd: number;
}

function buildElbowPath(x1: number, y1: number, x2: number, y2: number, midX: number, radius = 12): string {
  const dy = y2 - y1;
  if (Math.abs(dy) < 2) {
    return `M ${x1.toFixed(1)} ${y1.toFixed(1)} L ${x2.toFixed(1)} ${y2.toFixed(1)}`;
  }
  const dirY = dy > 0 ? 1 : -1;
  const maxR = Math.min(radius, Math.abs(dy) / 2, Math.abs(midX - x1) / 2, Math.abs(x2 - midX) / 2);
  const r = Math.max(0, maxR);
  const seg1X = midX - r;
  const seg2X = midX + r;
  const bend1Y = y1 + dirY * r;
  const bend2Y = y2 - dirY * r;
  return [
    `M ${x1.toFixed(1)} ${y1.toFixed(1)}`,
    `L ${seg1X.toFixed(1)} ${y1.toFixed(1)}`,
    `Q ${midX.toFixed(1)} ${y1.toFixed(1)} ${midX.toFixed(1)} ${bend1Y.toFixed(1)}`,
    `L ${midX.toFixed(1)} ${bend2Y.toFixed(1)}`,
    `Q ${midX.toFixed(1)} ${y2.toFixed(1)} ${seg2X.toFixed(1)} ${y2.toFixed(1)}`,
    `L ${x2.toFixed(1)} ${y2.toFixed(1)}`,
  ].join(" ");
}

const CYCLE_MS = 3400;

export interface ProductIntelDecisionPathProps {
  itemId: string;
  attr: ParsedItemMatrixRow | null;
  visualSlot: ParsedItemVisualSlot | null;
  boundFields: Record<string, string>;
  copiedKey: string | null;
  onCopy: (key: string, text: string, label?: string) => void;
  onHoverAttr: (code: string | null) => void;
  onOpenInGroups?: (attrCode: string, query: string) => void;
}

export function ProductIntelDecisionPath({
  itemId,
  attr,
  visualSlot,
  onHoverAttr,
  onOpenInGroups,
}: ProductIntelDecisionPathProps) {
  const stageRef = useRef<HTMLDivElement>(null);
  const nodeRefs = useRef<Partial<Record<NodeId, HTMLElement | null>>>({});
  const pathRefs = useRef<Record<string, SVGPathElement | null>>({});
  const cometRefs = useRef<Record<string, SVGPathElement | null>>({});
  const glowRefs = useRef<Record<string, SVGPathElement | null>>({});
  const litRefs = useRef<Record<string, SVGPathElement | null>>({});
  const gradRefs = useRef<Record<string, SVGLinearGradientElement | null>>({});
  const sparkRefs = useRef<Record<string, SVGCircleElement | null>>({});
  const haloRefs = useRef<Record<string, SVGCircleElement | null>>({});

  const [edges, setEdges] = useState<EdgeGeom[]>([]);
  const [stageSize, setStageSize] = useState<{ w: number; h: number }>({ w: 0, h: 0 });
  const [hoveredNode, setHoveredNode] = useState<NodeId | null>(null);
  const [paused, setPaused] = useState(false);
  const [liveBeat, setLiveBeat] = useState<0 | 1 | 2 | 3>(0);
  const [reducedMotion, setReducedMotion] = useState(false);
  const [cycleStartMs, setCycleStartMs] = useState<number>(() => performance.now());

  useEffect(() => {
    if (typeof window === "undefined" || !window.matchMedia) return;
    const mq = window.matchMedia("(prefers-reduced-motion: reduce)");
    const sync = () => setReducedMotion(mq.matches);
    sync();
    mq.addEventListener?.("change", sync);
    return () => mq.removeEventListener?.("change", sync);
  }, []);

  useEffect(() => {
    setHoveredNode(null);
    setLiveBeat(0);
    setCycleStartMs(performance.now());
  }, [itemId, attr?.code]);

  const flowSpec = useMemo(() => {
    if (!attr) return null;
    const { sourceNode, extractNode, parseNode, projectionNode } = attr.decisionPath;
    const isOovFork = projectionNode.outcome === "pending_oov";
    const isVisualAbstained = extractNode.mode === "llm_9b_visual_abstained";
    const isVisualAdopted =
      attr.source === "image" ||
      extractNode.mode === "llm_9b_visual" ||
      extractNode.mode === "llm_9b_visual_adopted";
    const isVisualChannel =
      isVisualAdopted ||
      isVisualAbstained ||
      extractNode.mode === "route_4b_image" ||
      extractNode.mode === "route_model_image";
    const isStructuredChannel =
      !isVisualChannel &&
      (extractNode.mode === "structured_locked" ||
        extractNode.mode === "structured_lock" ||
        extractNode.mode === "structured_refinable" ||
        attr.source === "structured");
    const isTextChannel =
      !isVisualChannel &&
      !isStructuredChannel &&
      Boolean(
        sourceNode.matchedField ||
          sourceNode.span ||
          extractNode.mode === "llm_9b_text" ||
          extractNode.mode === "route_cpu" ||
          extractNode.mode === "route_4b_text" ||
          extractNode.mode === "route_model_text" ||
          extractNode.mode === "derived" ||
          extractNode.mode === "m2_rule_scan" ||
          attr.finalStatus === "ok" ||
          isOovFork,
      );

    const activeChannel: ChannelId | null = isVisualChannel
      ? "image"
      : isStructuredChannel
        ? "structured"
        : isTextChannel
          ? "text"
          : null;

    const activeOutcome: OutcomeId = isOovFork
      ? "oov"
      : projectionNode.canonicalName && !isVisualAbstained
        ? "canonical"
        : "abstain";

    const flowTone: "cobalt" | "amber" | "muted" =
      activeOutcome === "oov" || isVisualAbstained
        ? "amber"
        : activeOutcome === "canonical"
          ? "cobalt"
          : "muted";

    const parseChanged = Boolean(
      parseNode.rawInput && parseNode.parsedOutput && parseNode.rawInput !== parseNode.parsedOutput,
    );
    const abstainMsg = humanizeAbstainText(parseNode.abstainReason, parseNode.abstainLabel);
    const extractTitle = humanizeExtractTitle(extractNode.mode, extractNode.title);
    const oovSurface = projectionNode.rawSurface || attr.rawValue || attr.displayValue;
    const unitInfo = humanizeUnitInfo(parseNode.unitInfo);
    const ruleTag = humanizeRuleTag(projectionNode.ruleKindLabel);
    const matchedFieldFriendly = sourceNode.matchedField ? resolveFieldLabel(sourceNode.matchedField) : "";

    return {
      sourceNode,
      extractNode,
      parseNode,
      projectionNode,
      isOovFork,
      isVisualAbstained,
      activeChannel,
      activeOutcome,
      flowTone,
      parseChanged,
      abstainMsg,
      extractTitle,
      oovSurface,
      unitInfo,
      ruleTag,
      matchedFieldFriendly,
    };
  }, [attr]);

  const measureEdges = useCallback(() => {
    const stage = stageRef.current;
    if (!stage || !flowSpec) return;
    const sRect = stage.getBoundingClientRect();
    if (sRect.width < 20 || sRect.height < 20) return;

    const boxOf = (id: NodeId) => {
      const el = nodeRefs.current[id];
      if (!el) return null;
      const r = el.getBoundingClientRect();
      return {
        left: r.left - sRect.left,
        right: r.right - sRect.left,
        top: r.top - sRect.top,
        bottom: r.bottom - sRect.top,
        cx: r.left - sRect.left + r.width / 2,
        cy: r.top - sRect.top + r.height / 2,
      };
    };

    const extBox = boxOf("extract");
    const clnBox = boxOf("clean");
    if (!extBox || !clnBox) return;

    const nextEdges: EdgeGeom[] = [];

    // 1. Active Left Channel -> Upper Extract Core
    if (flowSpec.activeChannel) {
      const srcBox = boxOf(flowSpec.activeChannel);
      if (srcBox) {
        const x1 = srcBox.right;
        const y1 = srcBox.cy;
        const x2 = extBox.left;
        const y2 = extBox.cy;
        const midX = x1 + (x2 - x1) * 0.5;
        nextEdges.push({
          id: `e-${flowSpec.activeChannel}-extract`,
          from: flowSpec.activeChannel,
          to: "extract",
          tone: flowSpec.flowTone,
          d: buildElbowPath(x1, y1, x2, y2, midX, 12),
          x1,
          y1,
          x2,
          y2,
          midX,
          midY: (y1 + y2) / 2,
          phaseStart: 0.02,
          phaseEnd: 0.28,
        });
      }
    }

    // 2. Vertical Center Relay: Upper Extract Core -> Lower Clean Core
    const vX = (extBox.cx + clnBox.cx) / 2;
    const vY1 = extBox.bottom;
    const vY2 = clnBox.top;
    nextEdges.push({
      id: "e-extract-clean",
      from: "extract",
      to: "clean",
      vertical: true,
      tone: flowSpec.flowTone,
      d: `M ${vX.toFixed(1)} ${vY1.toFixed(1)} L ${vX.toFixed(1)} ${vY2.toFixed(1)}`,
      x1: vX,
      y1: vY1,
      x2: vX,
      y2: vY2,
      midX: vX,
      midY: (vY1 + vY2) / 2,
      phaseStart: 0.30,
      phaseEnd: 0.54,
    });

    // 3. Lower Clean Core -> Active Right Outcome
    const outBox = boxOf(flowSpec.activeOutcome);
    if (outBox) {
      const x1 = clnBox.right;
      const y1 = clnBox.cy;
      const x2 = outBox.left;
      const y2 = outBox.cy;
      const midX = x1 + (x2 - x1) * 0.5;
      nextEdges.push({
        id: `e-clean-${flowSpec.activeOutcome}`,
        from: "clean",
        to: flowSpec.activeOutcome,
        tone: flowSpec.flowTone,
        d: buildElbowPath(x1, y1, x2, y2, midX, 12),
        x1,
        y1,
        x2,
        y2,
        midX,
        midY: (y1 + y2) / 2,
        phaseStart: 0.58,
        phaseEnd: 0.86,
      });
    }

    setStageSize({ w: sRect.width, h: sRect.height });
    setEdges(nextEdges);
  }, [flowSpec]);

  useLayoutEffect(() => {
    measureEdges();
    const stage = stageRef.current;
    if (!stage || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(() => measureEdges());
    ro.observe(stage);
    const raf = window.requestAnimationFrame(measureEdges);
    return () => {
      ro.disconnect();
      window.cancelAnimationFrame(raf);
    };
  }, [measureEdges, itemId, attr?.code]);

  const isStill = paused || reducedMotion;

  useEffect(() => {
    if (edges.length === 0) return;

    if (isStill) {
      for (const e of edges) {
        const lit = litRefs.current[e.id];
        const comet = cometRefs.current[e.id];
        const glow = glowRefs.current[e.id];
        const spark = sparkRefs.current[e.id];
        const halo = haloRefs.current[e.id];
        if (lit) lit.style.opacity = "0.72";
        if (comet) comet.style.opacity = "0";
        if (glow) glow.style.opacity = "0";
        if (spark) spark.style.opacity = "0";
        if (halo) halo.style.opacity = "0";
      }
      return;
    }

    let rafId = 0;
    let lastBeat: 0 | 1 | 2 | 3 = 0;

    const tick = (now: number) => {
      const elapsed = (now - cycleStartMs) % CYCLE_MS;
      const p = elapsed / CYCLE_MS;

      const nextBeat: 0 | 1 | 2 | 3 = p < 0.26 ? 0 : p < 0.52 ? 1 : p < 0.80 ? 2 : 3;
      if (nextBeat !== lastBeat) {
        lastBeat = nextBeat;
        setLiveBeat(nextBeat);
      }

      for (const e of edges) {
        const pathEl = pathRefs.current[e.id];
        const cometEl = cometRefs.current[e.id];
        const glowEl = glowRefs.current[e.id];
        const litEl = litRefs.current[e.id];
        const gradEl = gradRefs.current[e.id];
        const sparkEl = sparkRefs.current[e.id];
        const haloEl = haloRefs.current[e.id];
        if (!pathEl || !cometEl || !glowEl || !litEl || !sparkEl || !haloEl) continue;

        const totalLen = pathEl.getTotalLength();
        if (totalLen < 4) continue;
        const cometLen = e.vertical
          ? Math.max(18, Math.min(totalLen * 0.65, 34))
          : Math.max(28, Math.min(totalLen * 0.45, 90));

        const segSpan = e.phaseEnd - e.phaseStart;
        const u = (p - e.phaseStart) / segSpan;

        if (u >= 0 && u <= 1.06) {
          const clampedU = Math.min(1, u);
          const eased =
            clampedU < 0.5
              ? 2 * clampedU * clampedU
              : 1 - Math.pow(-2 * clampedU + 2, 2) / 2;
          const headDist = eased * totalLen;
          const tailDist = Math.max(0, headDist - cometLen);
          const visLen = Math.max(2, headDist - tailDist);
          const fadeIn = Math.min(1, u / 0.14);
          const fadeOut = u > 0.88 ? Math.max(0, 1 - (u - 0.88) / 0.18) : 1;
          const alpha = fadeIn * fadeOut;

          const dashArr = `${visLen.toFixed(1)} ${(totalLen + 40).toFixed(1)}`;
          const dashOff = `${(-tailDist).toFixed(1)}`;

          cometEl.setAttribute("stroke-dasharray", dashArr);
          cometEl.setAttribute("stroke-dashoffset", dashOff);
          cometEl.style.opacity = alpha.toFixed(3);

          glowEl.setAttribute("stroke-dasharray", dashArr);
          glowEl.setAttribute("stroke-dashoffset", dashOff);
          glowEl.style.opacity = (alpha * 0.36).toFixed(3);

          const headPt = pathEl.getPointAtLength(headDist);
          const tailPt = pathEl.getPointAtLength(tailDist);

          if (gradEl) {
            gradEl.setAttribute("x1", tailPt.x.toFixed(1));
            gradEl.setAttribute("y1", tailPt.y.toFixed(1));
            gradEl.setAttribute("x2", headPt.x.toFixed(1));
            gradEl.setAttribute("y2", headPt.y.toFixed(1));
          }

          sparkEl.setAttribute("cx", headPt.x.toFixed(1));
          sparkEl.setAttribute("cy", headPt.y.toFixed(1));
          sparkEl.style.opacity = alpha.toFixed(3);

          haloEl.setAttribute("cx", headPt.x.toFixed(1));
          haloEl.setAttribute("cy", headPt.y.toFixed(1));
          haloEl.style.opacity = (alpha * 0.42).toFixed(3);

          litEl.style.opacity = Math.min(0.68, eased * 0.72).toFixed(3);
        } else if (u > 1.06 && p < 0.96) {
          cometEl.style.opacity = "0";
          glowEl.style.opacity = "0";
          sparkEl.style.opacity = "0";
          haloEl.style.opacity = "0";
          const restFade = p > 0.88 ? Math.max(0.14, 0.56 * (1 - (p - 0.88) / 0.10)) : 0.56;
          litEl.style.opacity = restFade.toFixed(3);
        } else {
          cometEl.style.opacity = "0";
          glowEl.style.opacity = "0";
          sparkEl.style.opacity = "0";
          haloEl.style.opacity = "0";
          litEl.style.opacity = "0.14";
        }
      }

      rafId = window.requestAnimationFrame(tick);
    };

    rafId = window.requestAnimationFrame(tick);
    return () => window.cancelAnimationFrame(rafId);
  }, [edges, isStill, cycleStartMs]);

  if (!attr || !flowSpec) {
    return null;
  }

  const {
    sourceNode,
    extractNode,
    parseNode,
    projectionNode,
    isOovFork,
    isVisualAbstained,
    activeChannel,
    activeOutcome,
    flowTone,
    parseChanged,
    abstainMsg,
    extractTitle,
    oovSurface,
    unitInfo,
    ruleTag,
    matchedFieldFriendly,
  } = flowSpec;

  const isEdgeFocused = (e: EdgeGeom) => {
    if (!hoveredNode) return false;
    return e.from === hoveredNode || e.to === hoveredNode;
  };

  const isNodeFocused = (id: NodeId) => {
    if (!hoveredNode) return false;
    if (id === hoveredNode) return true;
    return edges.some((e) => (e.from === hoveredNode && e.to === id) || (e.to === hoveredNode && e.from === id));
  };

  const handleNodeEnter = (id: NodeId) => {
    setHoveredNode(id);
    if (id === activeChannel || (id === "extract" && activeChannel === "image")) {
      onHoverAttr(attr.code);
    }
  };

  const handleNodeLeave = () => {
    setHoveredNode(null);
    onHoverAttr(null);
  };

  const handleReplay = () => {
    setPaused(false);
    setLiveBeat(0);
    setCycleStartMs(performance.now());
  };

  const sourceHit = liveBeat === 0 && !isStill;
  const extractHit = liveBeat === 1 && !isStill;
  const cleanHit = liveBeat === 2 && !isStill;
  const outcomeHit = liveBeat === 3 && !isStill;
  const outcomeDone = liveBeat === 3 || isStill;

  return (
    <section
      className={`pi-dg-section is-tone-${flowTone}`}
      data-testid="pi-decision-path"
      data-attr-code={attr.code}
      aria-label="属性流转"
    >
      <header className="pi-dg-topbar">
        <div className="pi-dg-topbar-left">
          <strong className="pi-dg-attr-title">{attr.label}</strong>
          <span className={`pi-attr-status-pill is-${attr.finalStatus}`}>
            {humanizeSourcePill(attr)}
          </span>
        </div>

        <div className="pi-dg-topbar-right">
          <button
            type="button"
            className="pi-dg-pause-btn"
            title="重播"
            aria-label="重播"
            onClick={handleReplay}
          >
            <RotateCcw size={11} aria-hidden="true" />
          </button>
          <button
            type="button"
            className="pi-dg-pause-btn"
            data-testid="pi-dg-pause-btn"
            aria-label={paused ? "继续播放" : "暂停"}
            aria-pressed={paused}
            title={paused ? "继续播放" : "暂停"}
            onClick={() => {
              setPaused((v) => {
                if (v) setCycleStartMs(performance.now());
                return !v;
              });
            }}
          >
            {paused ? <Play size={11} aria-hidden="true" /> : <Pause size={11} aria-hidden="true" />}
          </button>
        </div>
      </header>

      <div
        ref={stageRef}
        className={`pi-dg-stage is-tone-${flowTone} ${hoveredNode ? "is-focus" : ""} ${isStill ? "is-still" : ""}`}
      >
        {stageSize.w > 0 && stageSize.h > 0 && (
          <svg
            className="pi-dg-svg"
            width={stageSize.w}
            height={stageSize.h}
            viewBox={`0 0 ${stageSize.w} ${stageSize.h}`}
            aria-hidden="true"
          >
            <defs>
              {edges.map((e) => (
                <linearGradient
                  key={`grad-${e.id}`}
                  id={`pi-dg-grad-${attr.code}-${e.id}`}
                  ref={(el) => { gradRefs.current[e.id] = el; }}
                  gradientUnits="userSpaceOnUse"
                  x1={e.x1}
                  y1={e.y1}
                  x2={e.x2}
                  y2={e.y2}
                >
                  <stop offset="0%" className={`pi-dg-c0 is-${e.tone}`} />
                  <stop offset="55%" className={`pi-dg-c1 is-${e.tone}`} />
                  <stop offset="100%" className={`pi-dg-c2 is-${e.tone}`} />
                </linearGradient>
              ))}
            </defs>

            <g className="pi-dg-edges">
              {edges.map((e) => {
                const edgeLit = isEdgeFocused(e);
                return (
                  <g
                    key={e.id}
                    className={`pi-dg-edge is-active ${e.vertical ? "is-vertical" : ""} is-${e.tone} ${edgeLit ? "is-focus" : ""}`}
                  >
                    <path
                      ref={(el) => { pathRefs.current[e.id] = el; }}
                      d={e.d}
                      className="pi-dg-line"
                    />
                    {e.vertical && (
                      <path
                        d={`M ${(e.midX - 4).toFixed(1)} ${(e.midY - 2).toFixed(1)} L ${e.midX.toFixed(1)} ${(e.midY + 3).toFixed(1)} L ${(e.midX + 4).toFixed(1)} ${(e.midY - 2).toFixed(1)}`}
                        className={`pi-dg-relay-chevron is-active is-${e.tone}`}
                      />
                    )}
                    <path
                      ref={(el) => { litRefs.current[e.id] = el; }}
                      d={e.d}
                      className={`pi-dg-lit is-${e.tone}`}
                    />
                    <path
                      ref={(el) => { glowRefs.current[e.id] = el; }}
                      d={e.d}
                      className={`pi-dg-glow is-${e.tone}`}
                      stroke={`url(#pi-dg-grad-${attr.code}-${e.id})`}
                    />
                    <path
                      ref={(el) => { cometRefs.current[e.id] = el; }}
                      d={e.d}
                      className={`pi-dg-comet is-${e.tone}`}
                      stroke={`url(#pi-dg-grad-${attr.code}-${e.id})`}
                    />
                    <circle
                      ref={(el) => { haloRefs.current[e.id] = el; }}
                      className={`pi-dg-spark-halo is-${e.tone}`}
                      r={6.2}
                      cx={-50}
                      cy={-50}
                    />
                    <circle
                      ref={(el) => { sparkRefs.current[e.id] = el; }}
                      className={`pi-dg-spark is-${e.tone}`}
                      r={2.4}
                      cx={-50}
                      cy={-50}
                    />
                  </g>
                );
              })}
            </g>

            <g className="pi-dg-ports">
              {edges.map((e) => (
                <Fragment key={`ports-${e.id}`}>
                  <circle cx={e.x1} cy={e.y1} r={3} className={`pi-dg-port is-active is-${e.tone}`} />
                  <circle cx={e.x2} cy={e.y2} r={3} className={`pi-dg-port is-active is-${e.tone}`} />
                </Fragment>
              ))}
            </g>
          </svg>
        )}

        {/* Stepped Z-Cascade Grid: Active Source (top-left) -> Upper Core (Extract) ⬇ Lower Core (Clean) -> Active Outcome (bottom-right) */}
        <div className="pi-dg-grid pi-dg-grid-cascade">
          {/* LEFT: Only the actually executed evidence channel */}
          <div className="pi-dg-col pi-dg-col-left">
            {activeChannel === "structured" && (
              <article
                ref={(el) => { nodeRefs.current.structured = el; }}
                className={`pi-dg-node pi-dg-channel is-active is-${flowTone} ${sourceHit ? "is-hit" : ""} ${isNodeFocused("structured") ? "is-focus" : ""}`}
                data-testid="pi-decision-node-source"
                onMouseEnter={() => handleNodeEnter("structured")}
                onMouseLeave={handleNodeLeave}
              >
                <div className="pi-dg-node-head">
                  <span className="pi-dg-ic" aria-hidden="true"><Database size={13} /></span>
                  <span className="pi-dg-label">源表</span>
                  {matchedFieldFriendly && (
                    <span className="pi-dg-part-pill" title={sourceNode.matchedField || undefined}>
                      {matchedFieldFriendly}
                    </span>
                  )}
                </div>
                {sourceNode.fieldRawText && (
                  <div className="pi-source-snippet pi-dg-snippet" data-testid="pi-source-snippet">
                    {renderHighlightedSnippet(sourceNode.fieldRawText, sourceNode.highlightRanges)}
                  </div>
                )}
              </article>
            )}

            {activeChannel === "text" && (
              <article
                ref={(el) => { nodeRefs.current.text = el; }}
                className={`pi-dg-node pi-dg-channel is-active is-${flowTone} ${sourceHit ? "is-hit" : ""} ${isNodeFocused("text") ? "is-focus" : ""}`}
                data-testid="pi-decision-node-source"
                onMouseEnter={() => handleNodeEnter("text")}
                onMouseLeave={handleNodeLeave}
              >
                <div className="pi-dg-node-head">
                  <span className="pi-dg-ic" aria-hidden="true"><FileText size={13} /></span>
                  <span className="pi-dg-label">正文</span>
                  {matchedFieldFriendly && (
                    <span className="pi-dg-part-pill" title={sourceNode.matchedField || undefined}>
                      {matchedFieldFriendly}
                    </span>
                  )}
                </div>
                {sourceNode.fieldRawText && (
                  <div className="pi-source-snippet pi-dg-snippet" data-testid="pi-source-snippet">
                    {renderHighlightedSnippet(sourceNode.fieldRawText, sourceNode.highlightRanges)}
                  </div>
                )}
              </article>
            )}

            {activeChannel === "image" && (
              <article
                ref={(el) => { nodeRefs.current.image = el; }}
                className={`pi-dg-node pi-dg-channel is-active is-${flowTone} ${sourceHit ? "is-hit" : ""} ${isNodeFocused("image") ? "is-focus" : ""}`}
                data-testid="pi-decision-node-source"
                onMouseEnter={() => handleNodeEnter("image")}
                onMouseLeave={handleNodeLeave}
              >
                <div className="pi-dg-node-head">
                  <span className="pi-dg-ic" aria-hidden="true"><ImageIcon size={13} /></span>
                  <span className="pi-dg-label">首图</span>
                  <span className="pi-dg-part-pill">{visualSlot?.partLabel || "画面"}</span>
                </div>
              </article>
            )}

            {activeChannel === null && (
              <article
                ref={(el) => { nodeRefs.current.text = el; }}
                className="pi-dg-node pi-dg-channel is-active is-muted"
                data-testid="pi-decision-node-source"
              >
                <div className="pi-dg-node-head">
                  <span className="pi-dg-ic" aria-hidden="true"><FileText size={13} /></span>
                  <span className="pi-dg-label">无依据</span>
                </div>
              </article>
            )}
          </div>

          {/* CENTER: Independent Upper Extraction Monolith ⬇ Independent Lower Format Card */}
          <div className="pi-dg-col pi-dg-col-center">
            <article
              ref={(el) => { nodeRefs.current.extract = el; }}
              className={`pi-dg-node pi-dg-core is-ink is-${flowTone} ${extractHit ? "is-hit" : ""} ${isNodeFocused("extract") ? "is-focus" : ""}`}
              data-testid="pi-decision-node-extract"
              data-status={extractNode.status}
              onMouseEnter={() => handleNodeEnter("extract")}
              onMouseLeave={handleNodeLeave}
            >
              <div className="pi-dg-core-top">
                <span className="pi-dg-core-ic" aria-hidden="true">
                  <Sparkles size={13} />
                </span>
                <div className="pi-dg-core-titles">
                  <span className="pi-dg-core-kicker">取值</span>
                  <strong className="pi-dg-core-title">{extractTitle}</strong>
                </div>
              </div>

              {visualSlot && (visualSlot.outcome === "adopted" || visualSlot.outcome === "abstained") && (
                <div className="pi-dg-core-body">
                  {visualSlot.observation && (
                    <p className="pi-dg-core-note">{visualSlot.observation}</p>
                  )}
                  <div className="pi-dg-core-tags">
                    {visualSlot.visible !== null && (
                      <span>{visualSlot.visible ? "清晰" : "看不清"}</span>
                    )}
                    {visualSlot.confused !== null && (
                      <span>{visualSlot.confused ? "易混" : "无遮挡"}</span>
                    )}
                    {visualSlot.outcome === "abstained" && visualSlot.reasonLabel && (
                      <span className="is-warn">{visualSlot.reasonLabel}</span>
                    )}
                  </div>
                </div>
              )}
            </article>

            <article
              ref={(el) => { nodeRefs.current.clean = el; }}
              className={`pi-dg-node pi-dg-clean-node is-active is-${flowTone} ${cleanHit ? "is-hit" : ""} ${isNodeFocused("clean") ? "is-focus" : ""}`}
              data-testid="pi-decision-node-parse"
              data-status={parseNode.status}
              onMouseEnter={() => handleNodeEnter("clean")}
              onMouseLeave={handleNodeLeave}
            >
              <div className="pi-dg-node-head">
                <span className="pi-dg-ic" aria-hidden="true">
                  <SlidersHorizontal size={12} />
                </span>
                <span className="pi-dg-label">清洗</span>
                {parseChanged && <span className="pi-dg-morph-badge">已改写</span>}
              </div>

              <div className="pi-dg-clean-body">
                {parseChanged ? (
                  <div className={`pi-dg-parse-morph ${cleanHit ? "is-morphing" : ""}`}>
                    <span className="pi-diff-from">{parseNode.rawInput}</span>
                    <ArrowRight size={11} className="pi-diff-arrow" aria-hidden="true" />
                    <strong className="pi-diff-to">{parseNode.parsedOutput}</strong>
                  </div>
                ) : parseNode.parsedOutput ? (
                  <div className="pi-dg-parse-clean">
                    <CheckCircle2 size={12} aria-hidden="true" />
                    <span>直接沿用</span>
                  </div>
                ) : (
                  <span className="pi-dg-parse-muted">
                    {abstainMsg || "无内容"}
                  </span>
                )}
                {unitInfo && (
                  <span className="pi-dg-unit-badge tabular-nums" data-testid="pi-parse-unit-info">
                    {unitInfo}
                  </span>
                )}
              </div>
            </article>
          </div>

          {/* RIGHT: Only the actually reached outcome */}
          <div className="pi-dg-col pi-dg-col-right">
            {activeOutcome === "canonical" && (
              <article
                ref={(el) => { nodeRefs.current.canonical = el; }}
                className={`pi-dg-node pi-dg-outcome is-active is-cobalt ${outcomeDone ? "is-done" : ""} ${outcomeHit ? "is-hit" : ""} ${isNodeFocused("canonical") ? "is-focus" : ""}`}
                data-testid="pi-decision-node-projection"
                data-outcome={projectionNode.outcome}
                onMouseEnter={() => handleNodeEnter("canonical")}
                onMouseLeave={handleNodeLeave}
              >
                <div className="pi-dg-node-head">
                  <span className="pi-dg-ic" aria-hidden="true"><Layers size={13} /></span>
                  <span className="pi-dg-label">标准名</span>
                  <span className="pi-dg-st" aria-hidden="true"><Check size={9} /></span>
                </div>
                {projectionNode.canonicalName && (
                  <div className="pi-dg-outcome-body">
                    <div className="pi-dg-final-val">{projectionNode.canonicalName}</div>
                    <div className="pi-dg-outcome-tags">
                      <span>{projectionNode.scopeLabel || "全局"}</span>
                      {ruleTag && <span className="is-accent">{ruleTag}</span>}
                    </div>
                  </div>
                )}
              </article>
            )}

            {activeOutcome === "oov" && (
              <article
                ref={(el) => { nodeRefs.current.oov = el; }}
                className={`pi-dg-node pi-dg-outcome is-active is-amber ${outcomeDone ? "is-done" : ""} ${outcomeHit ? "is-hit" : ""} ${isNodeFocused("oov") ? "is-focus" : ""}`}
                data-testid="pi-decision-node-projection"
                data-outcome="pending_oov"
                onMouseEnter={() => handleNodeEnter("oov")}
                onMouseLeave={handleNodeLeave}
              >
                <div className="pi-dg-node-head">
                  <span className="pi-dg-ic" aria-hidden="true"><GitFork size={13} /></span>
                  <span className="pi-dg-label">待审核</span>
                  <span className="pi-dg-st is-amber" aria-hidden="true">!</span>
                </div>
                <div className="pi-dg-outcome-body" data-testid="pi-decision-oov-fork">
                  <div className="pi-dg-oov-surface">{oovSurface}</div>
                  <div className="pi-dg-oov-foot">
                    <span className="pi-dg-oov-note">未收录</span>
                    {onOpenInGroups && oovSurface && (
                      <button
                        type="button"
                        className="pi-dg-oov-btn"
                        onClick={() => onOpenInGroups(attr.code, oovSurface)}
                      >
                        <span>去审核</span>
                        <ArrowUpRight size={11} aria-hidden="true" />
                      </button>
                    )}
                  </div>
                </div>
              </article>
            )}

            {activeOutcome === "abstain" && (
              <article
                ref={(el) => { nodeRefs.current.abstain = el; }}
                className={`pi-dg-node pi-dg-outcome is-active ${isVisualAbstained ? "is-amber" : "is-muted"} ${outcomeHit ? "is-hit" : ""} ${isNodeFocused("abstain") ? "is-focus" : ""}`}
                data-testid="pi-decision-node-projection"
                data-outcome={projectionNode.outcome}
                onMouseEnter={() => handleNodeEnter("abstain")}
                onMouseLeave={handleNodeLeave}
              >
                <div className="pi-dg-node-head">
                  <span className="pi-dg-ic" aria-hidden="true"><ShieldAlert size={13} /></span>
                  <span className="pi-dg-label">{isVisualAbstained ? "看图未用" : "未检出"}</span>
                </div>
                <div className="pi-dg-outcome-body">
                  <div className="pi-dg-abstain-note">
                    {isVisualAbstained
                      ? visualSlot?.reasonLabel || "画面特征不足"
                      : "无有效依据"}
                  </div>
                </div>
              </article>
            )}
          </div>
        </div>
      </div>
    </section>
  );
}
