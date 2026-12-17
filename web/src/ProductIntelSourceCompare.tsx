import { Fragment, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { ChevronDown, ChevronRight, FileText } from "lucide-react";
import type { ParsedItemMatrixRow } from "./productIntelParsedItemsTypes";

const FIELD_LABEL_MAP: Record<string, string> = {
  title: "商品标题",
  sku_name: "商品标题",
  name: "商品名称",
  product_name: "商品名称",
  alias_name: "别名",
  sub_name: "副标题",
  brand_name: "源表品牌",
  brand: "源表品牌",
  series_name: "源表系列",
  series: "源表系列",
  category_name: "源表类目",
  parent_category_name: "上级类目",
  model: "源表型号",
  model_code: "源表型号",
  sex: "性别",
  gender: "性别",
  movement_type: "机芯类型",
  movement_model: "机芯型号",
  case_diameter_raw: "表径",
  case_thickness_raw: "表壳厚度",
  case_material: "表壳材质",
  bezel_material: "表圈材质",
  crystal_material: "表镜材质",
  dial_color: "表盘颜色",
  dial_shape: "表盘形状",
  strap_material: "表带材质",
  strap_color: "表带颜色",
  buckle_type: "表扣类型",
  water_resistance: "防水深度",
  power_reserve: "动力储备",
  color: "颜色",
  material: "材质",
  metal: "贵金属",
  gemstone: "宝石",
  size: "尺码/尺寸",
  description: "商品描述",
};

const FIELD_PRIORITY: string[] = [
  "title",
  "sku_name",
  "name",
  "product_name",
  "category_name",
  "parent_category_name",
  "brand_name",
  "series_name",
  "model",
  "sex",
  "color",
  "material",
  "strap_material",
  "case_material",
  "bezel_material",
  "dial_color",
  "dial_shape",
  "case_diameter_raw",
  "movement_type",
  "description",
];

const COLLAPSE_FIELD_LIMIT = 6;

interface SpanHit {
  start: number;
  end: number;
  attrCode: string;
  attrLabel: string;
  displayValue: string;
  isOov: boolean;
}

function findSpanInText(text: string, needle: string): [number, number] | null {
  if (!text || !needle) return null;
  const trimmed = needle.trim();
  if (!trimmed) return null;
  const idx = text.indexOf(trimmed);
  if (idx >= 0) return [idx, idx + trimmed.length];
  const lowIdx = text.toLowerCase().indexOf(trimmed.toLowerCase());
  if (lowIdx >= 0) return [lowIdx, lowIdx + trimmed.length];
  return null;
}

function resolveFieldLabel(key: string): string {
  if (FIELD_LABEL_MAP[key]) return FIELD_LABEL_MAP[key];
  const dotIdx = key.lastIndexOf(".");
  if (dotIdx >= 0 && dotIdx < key.length - 1) {
    return key.slice(dotIdx + 1);
  }
  return key;
}

function renderAnnotatedText(
  text: string,
  hits: SpanHit[],
  activeAttrCode: string | null,
  onSelectAttr: (code: string) => void,
  onHoverAttr: (code: string | null) => void,
): ReactNode {
  if (!text || hits.length === 0) return text;

  // Prefer the active attribute's span when overlapping; otherwise longest span first
  const sorted = [...hits].sort((a, b) => {
    const aAct = a.attrCode === activeAttrCode ? 0 : 1;
    const bAct = b.attrCode === activeAttrCode ? 0 : 1;
    if (aAct !== bAct) return aAct - bAct;
    if (a.start !== b.start) return a.start - b.start;
    return b.end - b.start - (a.end - a.start);
  });

  const accepted: SpanHit[] = [];
  for (const h of sorted) {
    if (h.end <= h.start || h.start < 0 || h.end > text.length) continue;
    const overlaps = accepted.some((x) => !(h.end <= x.start || h.start >= x.end));
    if (!overlaps) accepted.push(h);
  }
  accepted.sort((a, b) => a.start - b.start);
  if (accepted.length === 0) return text;

  const nodes: ReactNode[] = [];
  let cursor = 0;
  accepted.forEach((h, idx) => {
    if (h.start > cursor) {
      nodes.push(<Fragment key={`t-${idx}`}>{text.slice(cursor, h.start)}</Fragment>);
    }
    const isActive = h.attrCode === activeAttrCode;
    nodes.push(
      <mark
        key={`h-${idx}-${h.attrCode}`}
        className={`pi-src-span ${isActive ? "is-active" : ""} ${h.isOov ? "is-oov" : ""}`}
        data-attr-code={h.attrCode}
        title={`${h.attrLabel}: ${h.displayValue || text.slice(h.start, h.end)}`}
        onMouseEnter={() => onHoverAttr(h.attrCode)}
        onMouseLeave={() => onHoverAttr(null)}
        onClick={(e) => {
          e.stopPropagation();
          onSelectAttr(h.attrCode);
        }}
      >
        {text.slice(h.start, h.end)}
        {isActive && <span className="pi-src-span-tag">{h.attrLabel}</span>}
      </mark>,
    );
    cursor = h.end;
  });
  if (cursor < text.length) {
    nodes.push(<Fragment key="t-tail">{text.slice(cursor)}</Fragment>);
  }
  return nodes;
}

export interface ProductIntelSourceCompareProps {
  itemId: string;
  boundFields: Record<string, string>;
  inputText: string;
  attributeMatrix: ParsedItemMatrixRow[];
  selectedAttrCode: string | null;
  hoveredAttrCode: string | null;
  onSelectAttr: (code: string) => void;
  onHoverAttr: (code: string | null) => void;
}

export function ProductIntelSourceCompare({
  itemId,
  boundFields,
  inputText,
  attributeMatrix,
  selectedAttrCode,
  hoveredAttrCode,
  onSelectAttr,
  onHoverAttr,
}: ProductIntelSourceCompareProps) {
  const [expanded, setExpanded] = useState(false);
  const fieldRowRefs = useRef<Map<string, HTMLDivElement>>(new Map());
  const focusCode = hoveredAttrCode || selectedAttrCode;

  useEffect(() => {
    setExpanded(false);
  }, [itemId]);

  const { fieldEntries, hitsByField, activeFieldKey, totalHitCount } = useMemo(() => {
    const entries: Array<[string, string]> = Object.entries(boundFields || {}).filter(
      ([k, v]) => Boolean(k.trim()) && Boolean(String(v || "").trim()),
    );
    if (entries.length === 0 && inputText.trim()) {
      entries.push(["input_text", inputText.trim()]);
    }

    const byField = new Map<string, SpanHit[]>();
    const fieldTextMap = new Map<string, string>(entries);
    let activeKey: string | null = null;
    let totalHits = 0;

    for (const row of attributeMatrix) {
      if (row.finalStatus !== "ok" && row.finalStatus !== "pending_oov") continue;
      if (row.source === "image") continue;

      const sn = row.decisionPath?.sourceNode;
      const matchedField = sn?.matchedField || "";
      const fieldText = matchedField ? fieldTextMap.get(matchedField) : undefined;
      if (!matchedField || !fieldText) continue;

      const ranges: [number, number][] = [];
      if (sn?.highlightRanges && sn.highlightRanges.length > 0) {
        for (const r of sn.highlightRanges) {
          if (Array.isArray(r) && r.length === 2 && r[1] > r[0]) {
            ranges.push([r[0], r[1]]);
          }
        }
      }
      if (ranges.length === 0) {
        const hit =
          findSpanInText(fieldText, sn?.span || "") ||
          findSpanInText(fieldText, row.rawValue || "") ||
          findSpanInText(fieldText, row.displayValue || "");
        if (hit) ranges.push(hit);
      }

      if (ranges.length > 0) {
        const list = byField.get(matchedField) || [];
        for (const [start, end] of ranges) {
          list.push({
            start,
            end,
            attrCode: row.code,
            attrLabel: row.label,
            displayValue: row.displayValue || row.rawValue || "",
            isOov: row.finalStatus === "pending_oov",
          });
          totalHits += 1;
        }
        byField.set(matchedField, list);
      }
      if (row.code === focusCode) {
        activeKey = matchedField;
      }
    }

    const priorityIndex = new Map<string, number>(FIELD_PRIORITY.map((k, i) => [k, i]));
    entries.sort(([ka], [kb]) => {
      const aTitle = ka === "title" || ka === "sku_name" || ka === "name" || ka === "product_name" ? 0 : 1;
      const bTitle = kb === "title" || kb === "sku_name" || kb === "name" || kb === "product_name" ? 0 : 1;
      if (aTitle !== bTitle) return aTitle - bTitle;
      const aHasHit = byField.has(ka) ? 0 : 1;
      const bHasHit = byField.has(kb) ? 0 : 1;
      if (aHasHit !== bHasHit) return aHasHit - bHasHit;
      const pa = priorityIndex.get(ka) ?? 999;
      const pb = priorityIndex.get(kb) ?? 999;
      if (pa !== pb) return pa - pb;
      return ka.localeCompare(kb);
    });

    return {
      fieldEntries: entries,
      hitsByField: byField,
      activeFieldKey: activeKey,
      totalHitCount: totalHits,
    };
  }, [boundFields, inputText, attributeMatrix, focusCode]);

  const activeFieldHidden = useMemo(() => {
    if (expanded || !activeFieldKey || fieldEntries.length <= COLLAPSE_FIELD_LIMIT) return false;
    const idx = fieldEntries.findIndex(([k]) => k === activeFieldKey);
    return idx >= COLLAPSE_FIELD_LIMIT;
  }, [expanded, activeFieldKey, fieldEntries]);

  useEffect(() => {
    if (activeFieldHidden) {
      setExpanded(true);
    }
  }, [activeFieldHidden]);

  useEffect(() => {
    if (!activeFieldKey) return;
    const el = fieldRowRefs.current.get(activeFieldKey);
    if (el) {
      el.scrollIntoView({ block: "nearest", behavior: "smooth" });
    }
  }, [activeFieldKey, expanded]);

  if (fieldEntries.length === 0) {
    return null;
  }

  const visibleEntries =
    expanded || fieldEntries.length <= COLLAPSE_FIELD_LIMIT
      ? fieldEntries
      : fieldEntries.slice(0, COLLAPSE_FIELD_LIMIT);
  const hiddenCount = fieldEntries.length - visibleEntries.length;

  return (
    <section
      className="pi-source-compare-card"
      data-testid="pi-source-text-panel"
      aria-label="原始输入文字对照"
    >
      <header className="pi-source-compare-head">
        <div className="pi-source-compare-title">
          <FileText size={13} aria-hidden="true" />
          <span>原始输入文字</span>
        </div>
        <div className="pi-source-compare-meta tabular-nums">
          <span>{fieldEntries.length} 字段</span>
          {totalHitCount > 0 && <span className="pi-source-hit-pill">已提取 {totalHitCount} 处</span>}
        </div>
      </header>

      <div className="pi-source-compare-list">
        {visibleEntries.map(([fieldKey, fieldVal]) => {
          const isTitle =
            fieldKey === "title" ||
            fieldKey === "sku_name" ||
            fieldKey === "name" ||
            fieldKey === "product_name";
          const hits = hitsByField.get(fieldKey) || [];
          const isActiveField = activeFieldKey === fieldKey;
          const friendlyLabel = resolveFieldLabel(fieldKey);
          return (
            <div
              key={fieldKey}
              ref={(el) => {
                if (el) fieldRowRefs.current.set(fieldKey, el);
                else fieldRowRefs.current.delete(fieldKey);
              }}
              className={`pi-source-field-row ${isTitle ? "is-title-field" : ""} ${isActiveField ? "is-active-field" : ""}`}
              data-source-field={fieldKey}
            >
              <div className="pi-source-field-label" title={fieldKey}>
                <span>{friendlyLabel}</span>
                {isTitle && friendlyLabel !== fieldKey && <code className="pi-source-field-key">{fieldKey}</code>}
              </div>
              <div className="pi-source-field-val">
                {renderAnnotatedText(fieldVal, hits, focusCode, onSelectAttr, onHoverAttr)}
              </div>
            </div>
          );
        })}
      </div>

      {fieldEntries.length > COLLAPSE_FIELD_LIMIT && (
        <button
          type="button"
          className="pi-source-expand-btn"
          data-testid="pi-source-expand-btn"
          onClick={() => setExpanded((v) => !v)}
        >
          {expanded ? <ChevronDown size={12} aria-hidden="true" /> : <ChevronRight size={12} aria-hidden="true" />}
          <span>{expanded ? "收起多余源字段" : `展开其余 ${hiddenCount} 个源字段`}</span>
        </button>
      )}
    </section>
  );
}
