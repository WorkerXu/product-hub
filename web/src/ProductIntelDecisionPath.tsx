import { Fragment, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  ArrowRight,
  ArrowUpRight,
  Check,
  CheckCircle2,
  Copy,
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
      return "源表字段直读";
    case "structured_refinable":
      return "源表初读可细化";
    case "llm_9b_text":
      return "文本语义提取";
    case "llm_9b_visual":
    case "llm_9b_visual_adopted":
      return "看图识别采纳";
    case "llm_9b_visual_abstained":
      return "看图门控弃权";
    case "route_cpu":
      return "规则快判定类";
    case "route_4b_image":
      return "看图确认品类";
    case "route_4b_text":
      return "文本判定品类";
    case "derived":
    case "derived_rule":
      return "属性规则派生";
    case "m2_rule_scan":
    case "m2_rule_fill":
      return "已审规则补填";
    default:
      return fallback
        .replace(/9B\s*联合看图/g, "看图识别")
        .replace(/9B\s*文本/g, "文本")
        .replace(/4B\s*/g, "")
        .replace(/M2\s*/g, "");
  }
}

function humanizeSourcePill(attr: ParsedItemMatrixRow): string {
  if (attr.finalStatus === "pending_oov") return "待审新词";
  if (attr.decisionPath.extractNode.mode === "llm_9b_visual_abstained") return "看图弃权";
  if (attr.finalStatus === "unverifiable") return "多源冲突";
  if (attr.finalStatus === "missing") return "未检出";
  switch (attr.source) {
    case "structured":
      return "源表直读";
    case "image":
      return "看图采纳";
    case "derived":
      return "规则派生";
    case "route":
      return "品类判定";
    default:
      return "文本提取";
  }
}

function humanizeAbstainText(code: string | null | undefined, label: string | null | undefined): string {
  if (label && label.trim() && label.trim() !== code) return label.trim();
  switch ((code || "").trim()) {
    case "lexicon_oov":
      return "词典未收录，原词保留待审";
    case "conflict_unverifiable":
      return "多源字段冲突，标记不可核实";
    case "m2_r65_logo_or_pattern":
      return "通用花纹或标识不作系列";
    case "m2_retired_concept_invalidated":
      return "旧概念已退役留空";
    default:
      return label?.trim() || code?.trim() || "";
  }
}

type ChannelId = "structured" | "text" | "image";
type OutcomeId = "canonical" | "oov" | "abstain";
type NodeId = ChannelId | "extract" | "clean" | OutcomeId;
type BeatIndex = 0 | 1 | 2 | 3;

interface EdgeGeom {
  id: string;
  from: NodeId;
  to: NodeId;
  active: boolean;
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
  beatIdx: BeatIndex;
}

/** Orthogonal rounded-elbow SVG bus path matching tasteskill 2.5 diagram aesthetics. */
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

const CYCLE_MS = 3800;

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
  copiedKey,
  onCopy,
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
  const scrubFillRef = useRef<HTMLDivElement | null>(null);

  const [edges, setEdges] = useState<EdgeGeom[]>([]);
  const [stageSize, setStageSize] = useState<{ w: number; h: number }>({ w: 0, h: 0 });
  const [hoveredNode, setHoveredNode] = useState<NodeId | null>(null);
  const [paused, setPaused] = useState(false);
  const [pinnedBeat, setPinnedBeat] = useState<BeatIndex | null>(null);
  const [liveBeat, setLiveBeat] = useState<BeatIndex>(0);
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
    setPinnedBeat(null);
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
    const isVisualChannel = isVisualAdopted || isVisualAbstained || extractNode.mode === "route_4b_image";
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

    const beatMeta: Array<{ idx: BeatIndex; stage: string; caption: string; nodeId: NodeId | null }> = [
      {
        idx: 0,
        stage: "证据取证",
        caption:
          activeChannel === "image"
            ? visualSlot?.partLabel || "首图判读"
            : sourceNode.matchedField || (activeChannel === "text" ? "商品文本" : "未命中"),
        nodeId: activeChannel,
      },
      {
        idx: 1,
        stage: "提取判定",
        caption: extractTitle,
        nodeId: "extract",
      },
      {
        idx: 2,
        stage: "清洗规整",
        caption: parseChanged
          ? `${parseNode.rawInput} → ${parseNode.parsedOutput}`
          : parseNode.parsedOutput
            ? "原值规整"
            : isOovFork
              ? "原词保留"
              : "无需清洗",
        nodeId: "clean",
      },
      {
        idx: 3,
        stage: isOovFork ? "分叉待审" : activeOutcome === "abstain" ? "门控留空" : "标准归组",
        caption: isOovFork
          ? "待审词池"
          : activeOutcome === "canonical"
            ? projectionNode.canonicalName || "标准词库"
            : isVisualAbstained
              ? "看图弃权"
              : "未检出",
        nodeId: activeOutcome,
      },
    ];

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
      beatMeta,
    };
  }, [attr, visualSlot]);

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
    const leftIds: ChannelId[] = ["structured", "text", "image"];
    const rightIds: OutcomeId[] = ["canonical", "oov", "abstain"];

    // 1. Left channels fan IN -> Upper-Center Extract Core (Beat 0 -> Beat 1)
    const leftOffsets = [-16, 0, 16];
    leftIds.forEach((cid, idx) => {
      const n = boxOf(cid);
      if (!n) return;
      const x1 = n.right;
      const y1 = n.cy;
      const x2 = extBox.left;
      const y2 = extBox.cy + leftOffsets[idx];
      const midX = x1 + (x2 - x1) * 0.5;
      const isActive = flowSpec.activeChannel === cid;
      nextEdges.push({
        id: `e-${cid}-extract`,
        from: cid,
        to: "extract",
        active: isActive,
        tone: isActive ? flowSpec.flowTone : "muted",
        d: buildElbowPath(x1, y1, x2, y2, midX, 12),
        x1,
        y1,
        x2,
        y2,
        midX,
        midY: (y1 + y2) / 2,
        phaseStart: 0.02,
        phaseEnd: 0.28,
        beatIdx: 0,
      });
    });

    // 2. Explicit Vertical Relay Conduit: Upper Extract Core -> Lower Clean Core (Beat 1 -> Beat 2)
    const vX = (extBox.cx + clnBox.cx) / 2;
    const vY1 = extBox.bottom;
    const vY2 = clnBox.top;
    const hasRelay = flowSpec.activeChannel !== null;
    nextEdges.push({
      id: "e-extract-clean",
      from: "extract",
      to: "clean",
      active: hasRelay,
      vertical: true,
      tone: hasRelay ? flowSpec.flowTone : "muted",
      d: `M ${vX.toFixed(1)} ${vY1.toFixed(1)} L ${vX.toFixed(1)} ${vY2.toFixed(1)}`,
      x1: vX,
      y1: vY1,
      x2: vX,
      y2: vY2,
      midX: vX,
      midY: (vY1 + vY2) / 2,
      phaseStart: 0.30,
      phaseEnd: 0.52,
      beatIdx: 1,
    });

    // 3. Lower Clean Core fans OUT -> Right Outcome Branches (Beat 2 -> Beat 3)
    const rightOffsets = [-12, 0, 12];
    rightIds.forEach((oid, idx) => {
      const n = boxOf(oid);
      if (!n) return;
      const x1 = clnBox.right;
      const y1 = clnBox.cy + rightOffsets[idx];
      const x2 = n.left;
      const y2 = n.cy;
      const midX = x1 + (x2 - x1) * 0.48;
      const isActive = flowSpec.activeOutcome === oid && (hasRelay || oid === "abstain");
      nextEdges.push({
        id: `e-clean-${oid}`,
        from: "clean",
        to: oid,
        active: isActive,
        tone: isActive ? flowSpec.flowTone : "muted",
        d: buildElbowPath(x1, y1, x2, y2, midX, 12),
        x1,
        y1,
        x2,
        y2,
        midX,
        midY: (y1 + y2) / 2,
        phaseStart: 0.56,
        phaseEnd: 0.84,
        beatIdx: 2,
      });
    });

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

  const isStill = paused || reducedMotion || pinnedBeat !== null;
  const activeBeat: BeatIndex = pinnedBeat !== null ? pinnedBeat : isStill ? 3 : liveBeat;

  // Live 3.8s multi-beat comet relay physics engine (Horizontal fan-in -> Vertical drop -> Right fork)
  useEffect(() => {
    const activeEdges = edges.filter((e) => e.active);
    if (activeEdges.length === 0) return;

    if (isStill) {
      const targetEdgeThreshold = pinnedBeat !== null ? pinnedBeat : 3;
      if (scrubFillRef.current) {
        const pct = pinnedBeat !== null ? ((pinnedBeat + 1) / 4) * 100 : 100;
        scrubFillRef.current.style.transform = `scaleX(${(pct / 100).toFixed(3)})`;
      }
      for (const e of activeEdges) {
        const lit = litRefs.current[e.id];
        const comet = cometRefs.current[e.id];
        const glow = glowRefs.current[e.id];
        const spark = sparkRefs.current[e.id];
        const halo = haloRefs.current[e.id];
        const reached = e.beatIdx < targetEdgeThreshold || (pinnedBeat === null && paused);
        const currentEdge = pinnedBeat !== null && e.beatIdx === pinnedBeat - 1;
        if (lit) lit.style.opacity = currentEdge ? "0.88" : reached ? "0.68" : "0.14";
        if (comet) comet.style.opacity = "0";
        if (glow) glow.style.opacity = "0";
        if (spark) spark.style.opacity = "0";
        if (halo) halo.style.opacity = "0";
      }
      return;
    }

    let rafId = 0;
    let lastBeat: BeatIndex = 0;

    const tick = (now: number) => {
      const elapsed = (now - cycleStartMs) % CYCLE_MS;
      const p = elapsed / CYCLE_MS;

      if (scrubFillRef.current) {
        scrubFillRef.current.style.transform = `scaleX(${Math.min(1, p / 0.92).toFixed(4)})`;
      }

      const nextBeat: BeatIndex = p < 0.26 ? 0 : p < 0.50 ? 1 : p < 0.78 ? 2 : 3;
      if (nextBeat !== lastBeat) {
        lastBeat = nextBeat;
        setLiveBeat(nextBeat);
      }

      for (const e of activeEdges) {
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
          : Math.max(28, Math.min(totalLen * 0.45, 92));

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
  }, [edges, isStill, pinnedBeat, paused, cycleStartMs]);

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
    beatMeta,
  } = flowSpec;

  // Focus node can come from hover OR from clicking a beat in the action-playback bar
  const focusedNode: NodeId | null = hoveredNode ?? (pinnedBeat !== null ? beatMeta[pinnedBeat]?.nodeId ?? null : null);

  const isEdgeFocused = (e: EdgeGeom) => {
    if (!focusedNode) return false;
    return e.from === focusedNode || e.to === focusedNode;
  };

  const isNodeFocused = (id: NodeId) => {
    if (!focusedNode) return false;
    if (id === focusedNode) return true;
    return edges.some((e) => (e.from === focusedNode && e.to === id) || (e.to === focusedNode && e.from === id));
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
    setPinnedBeat(null);
    setPaused(false);
    setLiveBeat(0);
    setCycleStartMs(performance.now());
  };

  const handleBeatClick = (idx: BeatIndex) => {
    if (pinnedBeat === idx) {
      setPinnedBeat(null);
      setPaused(false);
      setCycleStartMs(performance.now());
    } else {
      setPinnedBeat(idx);
    }
  };

  const startSummary =
    activeChannel === "image"
      ? `商品首图 · ${visualSlot?.partLabel || "识别区域"}`
      : attr.rawValue || sourceNode.span || "源表输入";
  const endSummary = isOovFork
    ? "待审词池"
    : isVisualAbstained
      ? "安全弃权"
      : attr.canonicalValue || attr.displayValue || "未检出";

  const structuredIdleHint =
    activeChannel === "image"
      ? "源表未提供"
      : activeChannel === "text"
        ? "源表无此字段"
        : "未命中源列";
  const textIdleHint =
    activeChannel === "structured"
      ? "已由源表直读"
      : activeChannel === "image"
        ? "正文未提及"
        : "原文未提及";
  const imageIdleHint =
    extractNode.mode === "missing_text_only"
      ? "文本专取槽"
      : activeChannel === "structured" || activeChannel === "text"
        ? "无需看图"
        : "未触发看图";

  const sourceHit = activeBeat === 0 && (!isStill || pinnedBeat === 0);
  const extractHit = activeBeat === 1 && (!isStill || pinnedBeat === 1);
  const cleanHit = activeBeat === 2 && (!isStill || pinnedBeat === 2);
  const outcomeHit = activeBeat === 3 && (!isStill || pinnedBeat === 3);
  const outcomeDone = activeBeat === 3 || (isStill && pinnedBeat === null);

  return (
    <section
      className={`pi-dg-section is-tone-${flowTone}`}
      data-testid="pi-decision-path"
      data-attr-code={attr.code}
      aria-label="属性动态数据流与动作回放"
    >
      <header className="pi-dg-topbar">
        <div className="pi-dg-topbar-left">
          <strong className="pi-dg-attr-title">{attr.label}</strong>
          <span className={`pi-attr-status-pill is-${attr.finalStatus}`}>
            {humanizeSourcePill(attr)}
          </span>
          <div className="pi-dg-summary-chip">
            <span className="pi-dg-from">{startSummary}</span>
            <ArrowRight size={11} className="pi-dg-arrow" aria-hidden="true" />
            <strong className={`pi-dg-to is-${flowTone}`}>{endSummary}</strong>
          </div>
        </div>

        <div className="pi-dg-topbar-right">
          {projectionNode.conceptId && (
            <button
              type="button"
              className="pi-copy-mini-btn"
              title="复制标准概念编码"
              onClick={() => onCopy(`cid-${attr.code}`, projectionNode.conceptId || "", "概念编码")}
            >
              <code>{projectionNode.conceptId}</code>
              {copiedKey === `cid-${attr.code}` ? <Check size={10} /> : <Copy size={10} />}
            </button>
          )}
          <button
            type="button"
            className="pi-dg-pause-btn"
            title="从头重播数据流"
            aria-label="从头重播数据流"
            onClick={handleReplay}
          >
            <RotateCcw size={11} aria-hidden="true" />
          </button>
          <button
            type="button"
            className="pi-dg-pause-btn"
            data-testid="pi-dg-pause-btn"
            aria-label={paused ? "继续播放数据流" : "暂停数据流动画"}
            aria-pressed={paused}
            title={paused ? "继续播放" : "暂停动画"}
            onClick={() => {
              setPinnedBeat(null);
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
        className={`pi-dg-stage is-tone-${flowTone} ${focusedNode ? "is-focus" : ""} ${isStill ? "is-still" : ""}`}
      >
        {/* Architectural SVG Bus: Left Fan-In -> Vertical Center Relay -> Right Fan-Out */}
        {stageSize.w > 0 && stageSize.h > 0 && (
          <svg
            className="pi-dg-svg"
            width={stageSize.w}
            height={stageSize.h}
            viewBox={`0 0 ${stageSize.w} ${stageSize.h}`}
            aria-hidden="true"
          >
            <defs>
              {edges.filter((e) => e.active).map((e) => (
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
                    className={`pi-dg-edge ${e.active ? "is-active" : "is-idle"} ${e.vertical ? "is-vertical" : ""} is-${e.tone} ${edgeLit ? "is-focus" : ""}`}
                  >
                    <path
                      ref={(el) => { pathRefs.current[e.id] = el; }}
                      d={e.d}
                      className="pi-dg-line"
                    />
                    {e.vertical && (
                      <path
                        d={`M ${(e.midX - 4).toFixed(1)} ${(e.midY - 2).toFixed(1)} L ${e.midX.toFixed(1)} ${(e.midY + 3).toFixed(1)} L ${(e.midX + 4).toFixed(1)} ${(e.midY - 2).toFixed(1)}`}
                        className={`pi-dg-relay-chevron ${e.active ? `is-active is-${e.tone}` : ""}`}
                      />
                    )}
                    {e.active && (
                      <>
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
                      </>
                    )}
                  </g>
                );
              })}
            </g>

            <g className="pi-dg-ports">
              {edges.map((e) => (
                <Fragment key={`ports-${e.id}`}>
                  <circle
                    cx={e.x1}
                    cy={e.y1}
                    r={e.active ? 3 : 2.2}
                    className={`pi-dg-port ${e.active ? `is-active is-${e.tone}` : ""}`}
                  />
                  <circle
                    cx={e.x2}
                    cy={e.y2}
                    r={e.active ? 3 : 2.2}
                    className={`pi-dg-port ${e.active ? `is-active is-${e.tone}` : ""}`}
                  />
                </Fragment>
              ))}
            </g>
          </svg>
        )}

        {/* Stepped S-Relay Spatial Grid: Left Evidence -> Upper Core (Extract) ⬇ Lower Core (Clean) -> Right Outcomes */}
        <div className="pi-dg-grid">
          {/* LEFT COLUMN: 3 Evidence Channels Fanning Into Upper Core A */}
          <div className="pi-dg-col pi-dg-col-left">
            <article
              ref={(el) => { nodeRefs.current.structured = el; }}
              className={`pi-dg-node pi-dg-channel ${activeChannel === "structured" ? `is-active is-${flowTone}` : "is-idle"} ${activeChannel === "structured" && sourceHit ? "is-hit" : ""} ${isNodeFocused("structured") ? "is-focus" : ""}`}
              data-testid={activeChannel === "structured" ? "pi-decision-node-source" : undefined}
              onMouseEnter={() => handleNodeEnter("structured")}
              onMouseLeave={handleNodeLeave}
            >
              <div className="pi-dg-node-head">
                <span className="pi-dg-ic" aria-hidden="true"><Database size={13} /></span>
                <span className="pi-dg-label">源表字段</span>
                {activeChannel === "structured" && sourceNode.matchedField ? (
                  <code className="pi-dg-code-pill">{sourceNode.matchedField}</code>
                ) : (
                  <span className="pi-dg-idle-meta">{structuredIdleHint}</span>
                )}
              </div>
              {activeChannel === "structured" && sourceNode.fieldRawText && (
                <div className="pi-source-snippet pi-dg-snippet" data-testid="pi-source-snippet">
                  {renderHighlightedSnippet(sourceNode.fieldRawText, sourceNode.highlightRanges)}
                </div>
              )}
            </article>

            <article
              ref={(el) => { nodeRefs.current.text = el; }}
              className={`pi-dg-node pi-dg-channel ${activeChannel === "text" ? `is-active is-${flowTone}` : "is-idle"} ${activeChannel === "text" && sourceHit ? "is-hit" : ""} ${isNodeFocused("text") ? "is-focus" : ""}`}
              data-testid={activeChannel === "text" || activeChannel === null ? "pi-decision-node-source" : undefined}
              onMouseEnter={() => handleNodeEnter("text")}
              onMouseLeave={handleNodeLeave}
            >
              <div className="pi-dg-node-head">
                <span className="pi-dg-ic" aria-hidden="true"><FileText size={13} /></span>
                <span className="pi-dg-label">商品文本</span>
                {activeChannel === "text" && sourceNode.matchedField ? (
                  <code className="pi-dg-code-pill">{sourceNode.matchedField}</code>
                ) : (
                  <span className="pi-dg-idle-meta">{textIdleHint}</span>
                )}
              </div>
              {activeChannel === "text" && sourceNode.fieldRawText && (
                <div className="pi-source-snippet pi-dg-snippet" data-testid="pi-source-snippet">
                  {renderHighlightedSnippet(sourceNode.fieldRawText, sourceNode.highlightRanges)}
                </div>
              )}
            </article>

            <article
              ref={(el) => { nodeRefs.current.image = el; }}
              className={`pi-dg-node pi-dg-channel ${activeChannel === "image" ? `is-active is-${flowTone}` : "is-idle"} ${activeChannel === "image" && sourceHit ? "is-hit" : ""} ${isNodeFocused("image") ? "is-focus" : ""}`}
              data-testid={activeChannel === "image" ? "pi-decision-node-source" : undefined}
              onMouseEnter={() => handleNodeEnter("image")}
              onMouseLeave={handleNodeLeave}
            >
              <div className="pi-dg-node-head">
                <span className="pi-dg-ic" aria-hidden="true"><ImageIcon size={13} /></span>
                <span className="pi-dg-label">商品图像</span>
                {activeChannel === "image" ? (
                  <span className="pi-dg-part-pill">{visualSlot?.partLabel || "首图判读"}</span>
                ) : (
                  <span className="pi-dg-idle-meta">{imageIdleHint}</span>
                )}
              </div>
              {activeChannel === "image" && sourceNode.bbox && (
                <div className="pi-dg-bbox-meta tabular-nums">
                  定位框 [{sourceNode.bbox.join(", ")}]
                </div>
              )}
            </article>
          </div>

          {/* CENTER COLUMN: Spatially Separated Dual-Stage Relay (Upper Extract Core ⬇ Lower Clean Node) */}
          <div className="pi-dg-col pi-dg-col-center">
            {/* Stage A: Upper Extraction & Gating Monolith */}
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
                  <span className="pi-dg-core-kicker">提取判定</span>
                  <strong className="pi-dg-core-title">{extractTitle}</strong>
                </div>
              </div>

              {visualSlot && (visualSlot.outcome === "adopted" || visualSlot.outcome === "abstained") ? (
                <div className="pi-dg-core-body">
                  {visualSlot.observation && (
                    <p className="pi-dg-core-note">{visualSlot.observation}</p>
                  )}
                  <div className="pi-dg-core-tags">
                    {visualSlot.visible !== null && (
                      <span>{visualSlot.visible ? "部位清晰" : "不可见"}</span>
                    )}
                    {visualSlot.confused !== null && (
                      <span>{visualSlot.confused ? "存在混淆" : "无遮挡"}</span>
                    )}
                    {visualSlot.outcome === "abstained" && visualSlot.reasonLabel && (
                      <span className="is-warn">{visualSlot.reasonLabel}</span>
                    )}
                  </div>
                </div>
              ) : (
                <p className="pi-dg-core-note">
                  {extractNode.mode === "structured_locked" || extractNode.mode === "structured_lock"
                    ? "命中高可信源列，锁定直读"
                    : extractNode.summary}
                </p>
              )}
            </article>

            {/* Stage B: Independent Lower Cleaning & Normalization Node (connected via vertical SVG relay) */}
            <article
              ref={(el) => { nodeRefs.current.clean = el; }}
              className={`pi-dg-node pi-dg-clean-node ${activeChannel ? `is-active is-${flowTone}` : "is-idle"} ${cleanHit ? "is-hit" : ""} ${isNodeFocused("clean") ? "is-focus" : ""}`}
              data-testid="pi-decision-node-parse"
              data-status={parseNode.status}
              onMouseEnter={() => handleNodeEnter("clean")}
              onMouseLeave={handleNodeLeave}
            >
              <div className="pi-dg-node-head">
                <span className="pi-dg-ic" aria-hidden="true">
                  <SlidersHorizontal size={12} />
                </span>
                <span className="pi-dg-label">清洗规整</span>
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
                    <span>原值规整，无需改写</span>
                  </div>
                ) : (
                  <span className="pi-dg-parse-muted">
                    {abstainMsg || "无待清洗内容"}
                  </span>
                )}
                {parseNode.unitInfo && (
                  <span className="pi-dg-unit-badge tabular-nums" data-testid="pi-parse-unit-info">
                    {parseNode.unitInfo}
                  </span>
                )}
              </div>
            </article>
          </div>

          {/* RIGHT COLUMN: 3 Outcome Branches Fanning Out From Lower Core B */}
          <div className="pi-dg-col pi-dg-col-right">
            <article
              ref={(el) => { nodeRefs.current.canonical = el; }}
              className={`pi-dg-node pi-dg-outcome ${activeOutcome === "canonical" ? "is-active is-cobalt" : "is-idle"} ${activeOutcome === "canonical" && outcomeDone ? "is-done" : ""} ${activeOutcome === "canonical" && outcomeHit ? "is-hit" : ""} ${isNodeFocused("canonical") ? "is-focus" : ""}`}
              data-testid={activeOutcome === "canonical" ? "pi-decision-node-projection" : undefined}
              data-outcome={activeOutcome === "canonical" ? projectionNode.outcome : "idle"}
              onMouseEnter={() => handleNodeEnter("canonical")}
              onMouseLeave={handleNodeLeave}
            >
              <div className="pi-dg-node-head">
                <span className="pi-dg-ic" aria-hidden="true"><Layers size={13} /></span>
                <span className="pi-dg-label">标准词库</span>
                {activeOutcome === "canonical" ? (
                  <span className="pi-dg-st" aria-hidden="true"><Check size={9} /></span>
                ) : (
                  <span className="pi-dg-idle-meta">未命中</span>
                )}
              </div>
              {activeOutcome === "canonical" && projectionNode.canonicalName && (
                <div className="pi-dg-outcome-body">
                  <div className="pi-dg-final-val">{projectionNode.canonicalName}</div>
                  <div className="pi-dg-outcome-tags">
                    <span>{projectionNode.scopeLabel || "全局"}</span>
                    {projectionNode.ruleKindLabel && (
                      <span className="is-accent">{projectionNode.ruleKindLabel}</span>
                    )}
                  </div>
                </div>
              )}
            </article>

            <article
              ref={(el) => { nodeRefs.current.oov = el; }}
              className={`pi-dg-node pi-dg-outcome ${activeOutcome === "oov" ? "is-active is-amber" : "is-idle"} ${activeOutcome === "oov" && outcomeDone ? "is-done" : ""} ${activeOutcome === "oov" && outcomeHit ? "is-hit" : ""} ${isNodeFocused("oov") ? "is-focus" : ""}`}
              data-testid={activeOutcome === "oov" ? "pi-decision-node-projection" : undefined}
              data-outcome={activeOutcome === "oov" ? "pending_oov" : "idle"}
              onMouseEnter={() => handleNodeEnter("oov")}
              onMouseLeave={handleNodeLeave}
            >
              <div className="pi-dg-node-head">
                <span className="pi-dg-ic" aria-hidden="true"><GitFork size={13} /></span>
                <span className="pi-dg-label">待审词池</span>
                {activeOutcome === "oov" ? (
                  <span className="pi-dg-st is-amber" aria-hidden="true">!</span>
                ) : (
                  <span className="pi-dg-idle-meta">未触发</span>
                )}
              </div>
              {activeOutcome === "oov" && (
                <div className="pi-dg-outcome-body" data-testid="pi-decision-oov-fork">
                  <div className="pi-dg-oov-surface">{oovSurface}</div>
                  <div className="pi-dg-oov-foot">
                    <span className="pi-dg-oov-note">词典未收录</span>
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
              )}
            </article>

            <article
              ref={(el) => { nodeRefs.current.abstain = el; }}
              className={`pi-dg-node pi-dg-outcome ${activeOutcome === "abstain" ? (isVisualAbstained ? "is-active is-amber" : "is-active is-muted") : "is-idle"} ${activeOutcome === "abstain" && outcomeHit ? "is-hit" : ""} ${isNodeFocused("abstain") ? "is-focus" : ""}`}
              data-testid={activeOutcome === "abstain" ? "pi-decision-node-projection" : undefined}
              data-outcome={activeOutcome === "abstain" ? projectionNode.outcome : "idle"}
              onMouseEnter={() => handleNodeEnter("abstain")}
              onMouseLeave={handleNodeLeave}
            >
              <div className="pi-dg-node-head">
                <span className="pi-dg-ic" aria-hidden="true"><ShieldAlert size={13} /></span>
                <span className="pi-dg-label">{isVisualAbstained ? "看图弃权" : "安全留空"}</span>
                {activeOutcome !== "abstain" && (
                  <span className="pi-dg-idle-meta">未触发</span>
                )}
              </div>
              {activeOutcome === "abstain" && (
                <div className="pi-dg-outcome-body">
                  <div className="pi-dg-abstain-note">
                    {isVisualAbstained
                      ? visualSlot?.reasonLabel || "图像特征不足，按安全规则留空"
                      : "未检出有效值"}
                  </div>
                </div>
              )}
            </article>
          </div>
        </div>
      </div>

      {/* Live 4-Beat Action-Playback Scrubber Dock */}
      <footer className="pi-dg-playback-bar" data-testid="pi-dg-playback-bar" aria-label="动作回放控制">
        <div className="pi-dg-scrub-track" aria-hidden="true">
          <div ref={scrubFillRef} className={`pi-dg-scrub-fill is-${flowTone}`} />
        </div>
        <div className="pi-dg-beats-row">
          {beatMeta.map((b) => {
            const isCurrent = activeBeat === b.idx;
            const isPassed = activeBeat > b.idx;
            const isPinned = pinnedBeat === b.idx;
            return (
              <button
                key={b.idx}
                type="button"
                className={`pi-dg-beat-btn ${isCurrent ? "is-current" : ""} ${isPassed ? "is-passed" : ""} ${isPinned ? "is-pinned" : ""}`}
                data-testid={`pi-dg-beat-${b.idx}`}
                aria-pressed={isPinned}
                onClick={() => handleBeatClick(b.idx)}
              >
                <span className="pi-dg-beat-dot" aria-hidden="true" />
                <span className="pi-dg-beat-stage">{b.stage}</span>
                <span className="pi-dg-beat-cap" title={b.caption}>{b.caption}</span>
              </button>
            );
          })}
        </div>
      </footer>
    </section>
  );
}
