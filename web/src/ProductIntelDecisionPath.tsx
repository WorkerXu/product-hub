import { Fragment, useEffect, useMemo, useState, type ReactNode } from "react";
import {
  AlertTriangle,
  ArrowRight,
  ArrowUpRight,
  Check,
  ChevronDown,
  ChevronRight,
  Copy,
  Database,
  GitFork,
  Scan,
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

export interface ProductIntelDecisionPathProps {
  itemId: string;
  attr: ParsedItemMatrixRow | null;
  visualSlot: ParsedItemVisualSlot | null;
  boundFields: Record<string, string>;
  copiedKey: string | null;
  onCopy: (key: string, text: string, label?: string) => void;
  onHoverVisualAttr: (code: string | null) => void;
  onOpenInGroups?: (attrCode: string, query: string) => void;
}

export function ProductIntelDecisionPath({
  itemId,
  attr,
  visualSlot,
  boundFields,
  copiedKey,
  onCopy,
  onHoverVisualAttr,
  onOpenInGroups,
}: ProductIntelDecisionPathProps) {
  const [showBoundFields, setShowBoundFields] = useState(false);

  useEffect(() => {
    setShowBoundFields(false);
  }, [itemId]);

  const boundEntries = useMemo(() => Object.entries(boundFields || {}), [boundFields]);

  if (!attr) {
    return null;
  }

  const { sourceNode, extractNode, parseNode, projectionNode } = attr.decisionPath;
  const isOovFork = projectionNode.outcome === "pending_oov";
  const hasVisualTelemetry = Boolean(
    visualSlot && (visualSlot.outcome === "adopted" || visualSlot.outcome === "abstained"),
  );
  const existingDetailKeys = new Set(extractNode.details.map((d) => d.key));

  const extraVisualDetails: Array<{ key: string; value: string }> = [];
  if (hasVisualTelemetry && visualSlot) {
    if (visualSlot.partLabel && !existingDetailKeys.has("判读部位")) {
      extraVisualDetails.push({ key: "判读部位", value: visualSlot.partLabel });
    }
    if (visualSlot.visible !== null && !existingDetailKeys.has("可见性")) {
      extraVisualDetails.push({ key: "可见性", value: visualSlot.visible ? "清晰可见" : "不可见" });
    }
    if (visualSlot.confused !== null && !existingDetailKeys.has("主体混淆")) {
      extraVisualDetails.push({ key: "主体混淆", value: visualSlot.confused ? "存在遮挡/混淆" : "无混淆" });
    }
    if (visualSlot.risk && !existingDetailKeys.has("风险检测") && !existingDetailKeys.has("风险标记")) {
      extraVisualDetails.push({ key: "风险等级", value: visualSlot.risk });
    }
    if (visualSlot.observation && !existingDetailKeys.has("观测结论")) {
      extraVisualDetails.push({ key: "观测原文", value: visualSlot.observation });
    }
  }

  const allExtractDetails = [...extractNode.details, ...extraVisualDetails];
  const parseChanged = Boolean(
    parseNode.rawInput && parseNode.parsedOutput && parseNode.rawInput !== parseNode.parsedOutput,
  );
  const oovSurface = projectionNode.rawSurface || attr.rawValue || attr.displayValue;

  return (
    <section
      className="pi-decision-section"
      data-testid="pi-decision-path"
      data-attr-code={attr.code}
      aria-label="单属性决策路径"
    >
      <header className="pi-decision-head">
        <div className="pi-decision-head-left">
          <span className="pi-decision-kicker">决策路径</span>
          <strong className="pi-decision-attr-name">{attr.label}</strong>
          <code className="pi-decision-attr-code">{attr.code}</code>
          <span className={`pi-attr-status-pill is-${attr.finalStatus}`}>
            {attr.finalStatus === "ok"
              ? attr.sourceLabel
              : attr.finalStatus === "pending_oov"
                ? "待审词"
                : extractNode.mode === "llm_9b_visual_abstained"
                  ? "看图弃权"
                  : attr.finalStatus === "unverifiable"
                    ? "冲突存疑"
                    : "未检出"}
          </span>
          {attr.isRewritten && attr.rawValue && attr.canonicalValue && (
            <span className="pi-decision-head-diff">
              <span className="pi-diff-from">{attr.rawValue}</span>
              <ArrowRight size={11} aria-hidden="true" />
              <span className="pi-diff-to">{attr.canonicalValue}</span>
            </span>
          )}
        </div>

        {boundEntries.length > 0 && (
          <button
            type="button"
            className={`pi-decision-bound-btn ${showBoundFields ? "is-open" : ""}`}
            aria-expanded={showBoundFields}
            onClick={() => setShowBoundFields((v) => !v)}
          >
            <Database size={12} aria-hidden="true" />
            <span className="tabular-nums">源表字段 ({boundEntries.length})</span>
            {showBoundFields ? <ChevronDown size={12} aria-hidden="true" /> : <ChevronRight size={12} aria-hidden="true" />}
          </button>
        )}
      </header>

      <div className="pi-decision-flow">
        {/* Node 01: Source Field & Span / BBox Locate */}
        <article className="pi-decision-node" data-testid="pi-decision-node-source" data-status={sourceNode.matchedField || sourceNode.bbox ? "ok" : "muted"}>
          <div className="pi-node-head">
            <span className="pi-node-step tabular-nums">01</span>
            <span className="pi-node-title">源字段定位</span>
            <span className={`pi-node-dot is-${sourceNode.matchedField || sourceNode.bbox ? "ok" : "muted"}`} aria-hidden="true" />
          </div>
          <div className="pi-node-body">
            {sourceNode.matchedField ? (
              <>
                <div className="pi-node-tag-row">
                  <code className="pi-node-field-pill">{sourceNode.matchedField}</code>
                  {sourceNode.span && <span className="pi-node-sub-badge">命中片段</span>}
                </div>
                {sourceNode.fieldRawText ? (
                  <div className="pi-source-snippet" data-testid="pi-source-snippet">
                    {renderHighlightedSnippet(sourceNode.fieldRawText, sourceNode.highlightRanges)}
                  </div>
                ) : (
                  <div className="pi-node-muted-text">字段原文未持久化</div>
                )}
              </>
            ) : sourceNode.bbox || sourceNode.usedImageIndex !== null ? (
              <div
                className="pi-source-visual-ref"
                onMouseEnter={() => onHoverVisualAttr(attr.code)}
                onMouseLeave={() => onHoverVisualAttr(null)}
              >
                <div className="pi-node-tag-row">
                  <span className="pi-node-visual-pill">
                    <Scan size={11} aria-hidden="true" />
                    <span>图像首图定位</span>
                  </span>
                  {sourceNode.usedImageIndex !== null && (
                    <span className="pi-node-sub-badge tabular-nums">图 #{sourceNode.usedImageIndex + 1}</span>
                  )}
                </div>
                {sourceNode.bbox && (
                  <code className="pi-node-bbox-code tabular-nums">
                    [{sourceNode.bbox.join(", ")}]
                  </code>
                )}
              </div>
            ) : (
              <div className="pi-node-muted-text">
                {sourceNode.fieldRawText ? (
                  <div className="pi-source-snippet">{sourceNode.fieldRawText}</div>
                ) : (
                  "未命中源表列"
                )}
              </div>
            )}

            {sourceNode.configuredHints.length > 0 && (
              <div className="pi-node-hints">
                <span className="pi-node-hints-label">候选列</span>
                <div className="pi-node-hints-list">
                  {sourceNode.configuredHints.slice(0, 4).map((h) => (
                    <code
                      key={h}
                      className={`pi-node-hint-chip ${h === sourceNode.matchedField ? "is-hit" : ""}`}
                    >
                      {h}
                    </code>
                  ))}
                </div>
              </div>
            )}
          </div>
        </article>

        <div className="pi-decision-arrow" aria-hidden="true">
          <ArrowRight size={14} />
        </div>

        {/* Node 02: Extraction & Gate */}
        <article className="pi-decision-node" data-testid="pi-decision-node-extract" data-status={extractNode.status}>
          <div className="pi-node-head">
            <span className="pi-node-step tabular-nums">02</span>
            <span className="pi-node-title">提取与门控</span>
            <span className={`pi-node-dot is-${extractNode.status}`} aria-hidden="true" />
          </div>
          <div className="pi-node-body">
            <div className={`pi-node-headline is-${extractNode.status}`}>{extractNode.title}</div>
            <div className="pi-node-summary">{extractNode.summary}</div>
            {allExtractDetails.length > 0 && (
              <dl className="pi-node-kv">
                {allExtractDetails.map((item) => (
                  <div key={`${item.key}-${item.value}`} className="pi-node-kv-row">
                    <dt>{item.key}</dt>
                    <dd className="tabular-nums">{item.value}</dd>
                  </div>
                ))}
              </dl>
            )}
          </div>
        </article>

        <div className="pi-decision-arrow" aria-hidden="true">
          <ArrowRight size={14} />
        </div>

        {/* Node 03: Clean & Parse */}
        <article className="pi-decision-node" data-testid="pi-decision-node-parse" data-status={parseNode.status}>
          <div className="pi-node-head">
            <span className="pi-node-step tabular-nums">03</span>
            <span className="pi-node-title">清洗与解析</span>
            <span className={`pi-node-dot is-${parseNode.status}`} aria-hidden="true" />
          </div>
          <div className="pi-node-body">
            <div className={`pi-node-headline is-${parseNode.status}`}>{parseNode.title}</div>
            {parseChanged ? (
              <div className="pi-parse-transform">
                <span className="pi-parse-before">{parseNode.rawInput}</span>
                <ArrowRight size={12} aria-hidden="true" />
                <strong className="pi-parse-after">{parseNode.parsedOutput}</strong>
              </div>
            ) : parseNode.parsedOutput ? (
              <div className="pi-parse-single">
                <strong>{parseNode.parsedOutput}</strong>
                <span className="pi-node-sub-badge">清洗一致</span>
              </div>
            ) : parseNode.rawInput ? (
              <div className="pi-parse-single">
                <span className="pi-parse-before">{parseNode.rawInput}</span>
              </div>
            ) : (
              <div className="pi-node-muted-text">无待清洗输出</div>
            )}

            {parseNode.unitInfo && (
              <div className="pi-parse-unit-pill tabular-nums" data-testid="pi-parse-unit-info">
                {parseNode.unitInfo}
              </div>
            )}

            {parseNode.abstainLabel && (
              <div className="pi-node-callout is-warn">
                <AlertTriangle size={12} aria-hidden="true" />
                <span>{parseNode.abstainLabel}</span>
              </div>
            )}
          </div>
        </article>

        <div className="pi-decision-arrow" aria-hidden="true">
          <ArrowRight size={14} />
        </div>

        {/* Node 04: Vocabulary Projection / OOV Fork */}
        <article
          className={`pi-decision-node ${isOovFork ? "is-oov-fork" : ""}`}
          data-testid="pi-decision-node-projection"
          data-outcome={projectionNode.outcome}
          data-status={projectionNode.status}
        >
          <div className="pi-node-head">
            <span className="pi-node-step tabular-nums">04</span>
            <span className="pi-node-title">词表标准转写</span>
            <span className={`pi-node-dot is-${projectionNode.status}`} aria-hidden="true" />
          </div>
          <div className="pi-node-body">
            {isOovFork ? (
              <div className="pi-oov-fork-box" data-testid="pi-decision-oov-fork">
                <div className="pi-oov-fork-title">
                  <GitFork size={13} aria-hidden="true" />
                  <span>{projectionNode.title}</span>
                </div>
                {oovSurface && <div className="pi-oov-fork-surface">{oovSurface}</div>}
                {projectionNode.forkReason && (
                  <div className="pi-oov-fork-reason">{projectionNode.forkReason}</div>
                )}
                <div className="pi-node-meta-chips">
                  {projectionNode.scopeLabel && <span className="pi-node-sub-badge">{projectionNode.scopeLabel}</span>}
                  {projectionNode.groupCode && (
                    <button
                      type="button"
                      className="pi-copy-mini-btn tabular-nums"
                      onClick={() => onCopy(`proj-gc-${attr.code}`, projectionNode.groupCode || "", "待审组编码")}
                    >
                      <code>{projectionNode.groupCode}</code>
                      {copiedKey === `proj-gc-${attr.code}` ? <Check size={10} /> : <Copy size={10} />}
                    </button>
                  )}
                </div>
                {onOpenInGroups && (
                  <button
                    type="button"
                    className="pi-oov-jump-btn"
                    onClick={() => onOpenInGroups(attr.code, oovSurface)}
                  >
                    <span>在属性组中查看</span>
                    <ArrowUpRight size={12} aria-hidden="true" />
                  </button>
                )}
              </div>
            ) : (
              <>
                <div className={`pi-node-headline is-${projectionNode.status}`}>{projectionNode.title}</div>
                <div className="pi-node-meta-chips">
                  {projectionNode.scopeLabel && <span className="pi-node-sub-badge">{projectionNode.scopeLabel}</span>}
                  {projectionNode.ruleKindLabel && <span className="pi-node-sub-badge">{projectionNode.ruleKindLabel}</span>}
                </div>

                {projectionNode.isRewritten && projectionNode.rawSurface && projectionNode.canonicalName ? (
                  <div className="pi-rewrite-box">
                    <span className="pi-diff-from">{projectionNode.rawSurface}</span>
                    <ArrowRight size={12} aria-hidden="true" />
                    <strong className="pi-diff-to">{projectionNode.canonicalName}</strong>
                  </div>
                ) : projectionNode.canonicalName ? (
                  <div className="pi-proj-canonical">{projectionNode.canonicalName}</div>
                ) : (
                  <div className="pi-node-muted-text">{projectionNode.forkReason || "无标准组输出"}</div>
                )}

                {(projectionNode.conceptId || projectionNode.groupCode) && (
                  <div className="pi-node-id-row">
                    {projectionNode.conceptId && (
                      <button
                        type="button"
                        className="pi-copy-mini-btn"
                        title={`复制概念 ID: ${projectionNode.conceptId}`}
                        onClick={() => onCopy(`proj-cid-${attr.code}`, projectionNode.conceptId || "", "概念 ID")}
                      >
                        <code>{projectionNode.conceptId}</code>
                        {copiedKey === `proj-cid-${attr.code}` ? <Check size={10} /> : <Copy size={10} />}
                      </button>
                    )}
                    {projectionNode.groupCode && (
                      <button
                        type="button"
                        className="pi-copy-mini-btn tabular-nums"
                        title={`复制组编码: ${projectionNode.groupCode}`}
                        onClick={() => onCopy(`proj-gc-${attr.code}`, projectionNode.groupCode || "", "组编码")}
                      >
                        <code>{projectionNode.groupCode}</code>
                        {copiedKey === `proj-gc-${attr.code}` ? <Check size={10} /> : <Copy size={10} />}
                      </button>
                    )}
                  </div>
                )}
              </>
            )}
          </div>
        </article>
      </div>

      {showBoundFields && boundEntries.length > 0 && (
        <div className="pi-bound-fields-panel" data-testid="pi-bound-fields-panel">
          <div className="pi-bound-fields-grid">
            {boundEntries.map(([key, val]) => {
              const isHit = key === sourceNode.matchedField;
              return (
                <div key={key} className={`pi-bound-field-item ${isHit ? "is-hit" : ""}`}>
                  <code className="pi-bound-field-key">{key}</code>
                  <span className="pi-bound-field-val">{val}</span>
                </div>
              );
            })}
          </div>
        </div>
      )}
    </section>
  );
}
