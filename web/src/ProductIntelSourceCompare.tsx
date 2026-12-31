import { Fragment, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { Modal } from "@arco-design/web-react";
import { Braces, ChevronDown, ChevronRight, Copy, FileText, Loader2 } from "lucide-react";
import { StudioButton } from "@/components/ui/StudioButton";
import { JsonViewer } from "@/components/ui/JsonViewer";
import {
  fetchRawSourceRecord,
  type ParsedItemMatrixRow,
  type RawEmittedRecordResponse,
} from "./productIntelParsedItemsTypes";

const FIELD_LABEL_MAP: Record<string, string> = {
  title: "标题",
  sku_name: "skuName",
  name: "名称",
  product_name: "名称",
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
  clasp_type: "表扣类型",
  clasp_material: "表扣材质",
  water_resistance_raw: "防水深度",
  functions_text: "功能",
  properties_text: "商品参数",
  description: "商品描述",
  remark: "备注",
  color: "颜色",
  material: "材质",
  size: "尺寸",
  input_text: "输入文本",
};

const FIELD_PRIORITY: string[] = [
  "title",
  "sku_name",
  "name",
  "product_name",
  "sub_name",
  "alias_name",
  "category_name",
  "parent_category_name",
  "brand_name",
  "series_name",
  "model",
  "properties_text",
  "description",
  "remark",
  "input_text",
];

const COLLAPSE_FIELD_LIMIT = 6;

export function resolveFieldLabel(key: string): string {
  return FIELD_LABEL_MAP[key] || key;
}

interface SpanHit {
  start: number;
  end: number;
  attrCode: string;
  attrLabel: string;
  displayValue: string;
  isOov: boolean;
}

function findSpanInText(text: string, needle: string): [number, number] | null {
  const clean = needle.trim();
  if (!text || !clean || clean.length < 1) return null;
  let idx = text.indexOf(clean);
  if (idx >= 0) return [idx, idx + clean.length];
  idx = text.toLowerCase().indexOf(clean.toLowerCase());
  if (idx >= 0) return [idx, idx + clean.length];
  return null;
}

function renderAnnotatedText(
  text: string,
  hits: SpanHit[],
  focusCode: string | null,
  onSelectAttr: (code: string) => void,
  onHoverAttr: (code: string | null) => void,
): ReactNode {
  if (!text) return null;
  if (hits.length === 0) return text;

  const sorted = [...hits].sort((a, b) => {
    const aFocus = a.attrCode === focusCode ? 0 : 1;
    const bFocus = b.attrCode === focusCode ? 0 : 1;
    if (aFocus !== bFocus) return aFocus - bFocus;
    if (a.start !== b.start) return a.start - b.start;
    return b.end - a.end;
  });

  const nonOverlapping: SpanHit[] = [];
  for (const hit of sorted) {
    const overlaps = nonOverlapping.some((prev) => !(hit.end <= prev.start || hit.start >= prev.end));
    if (!overlaps && hit.end > hit.start) {
      nonOverlapping.push(hit);
    }
  }
  nonOverlapping.sort((a, b) => a.start - b.start);

  const nodes: ReactNode[] = [];
  let cursor = 0;
  nonOverlapping.forEach((hit, idx) => {
    const start = Math.max(0, Math.min(text.length, hit.start));
    const end = Math.max(start, Math.min(text.length, hit.end));
    if (start > cursor) {
      nodes.push(<Fragment key={`plain-${idx}`}>{text.slice(cursor, start)}</Fragment>);
    }
    const isActive = focusCode === hit.attrCode;
    nodes.push(
      <mark
        key={`hit-${hit.attrCode}-${idx}`}
        className={`pi-src-span ${isActive ? "is-active" : ""} ${hit.isOov ? "is-oov" : ""}`}
        data-attr-code={hit.attrCode}
        title={`${hit.attrLabel}: ${hit.displayValue}`}
        onMouseEnter={() => onHoverAttr(hit.attrCode)}
        onMouseLeave={() => onHoverAttr(null)}
        onClick={(e) => {
          e.stopPropagation();
          onSelectAttr(hit.attrCode);
        }}
      >
        {text.slice(start, end)}
        {isActive && <span className="pi-src-span-tag">{hit.attrLabel}</span>}
      </mark>,
    );
    cursor = end;
  });

  if (cursor < text.length) {
    nodes.push(<Fragment key="plain-tail">{text.slice(cursor)}</Fragment>);
  }
  return nodes;
}

function formatDatasetName(name: string | null | undefined): string {
  switch (name) {
    case "ahs_unmapped_sku_products":
      return "爱回收未映射";
    case "dw_saas_dwd_ahs_sku_spu_info":
      return "爱回收标准映射";
    case "xbiao_watch_products":
      return "腕表之家";
    case "lxa_market_products":
      return "雷小安行情";
    case "std_sku_products":
      return "标准商品库";
    default:
      return name || "";
  }
}

function formatCellValue(val: unknown): string {
  if (val === null || val === undefined) return "-";
  if (typeof val === "string") return val;
  if (typeof val === "number" || typeof val === "boolean") return String(val);
  try {
    return JSON.stringify(val);
  } catch {
    return String(val);
  }
}

export interface ProductIntelSourceCompareProps {
  itemId: string;
  sourceDataset?: string | null;
  sourceRecordId?: string | null;
  images?: string[];
  boundFields: Record<string, string>;
  inputText: string;
  attributeMatrix: ParsedItemMatrixRow[];
  selectedAttrCode: string | null;
  hoveredAttrCode: string | null;
  onSelectAttr: (code: string) => void;
  onHoverAttr: (code: string | null) => void;
  onCopy?: (key: string, text: string, label?: string) => void;
}

export function ProductIntelSourceCompare({
  itemId,
  sourceDataset,
  sourceRecordId,
  images,
  boundFields,
  inputText,
  attributeMatrix,
  selectedAttrCode,
  hoveredAttrCode,
  onSelectAttr,
  onHoverAttr,
  onCopy,
}: ProductIntelSourceCompareProps) {
  const [expanded, setExpanded] = useState(false);
  const [jsonOpen, setJsonOpen] = useState(false);
  const [detailTab, setDetailTab] = useState<"fields" | "json">("json");
  const [jsonLoading, setJsonLoading] = useState(false);
  const [jsonFallback, setJsonFallback] = useState(false);
  const [rawRecord, setRawRecord] = useState<RawEmittedRecordResponse["record"] | null>(null);

  const fieldRowRefs = useRef<Map<string, HTMLDivElement>>(new Map());
  const focusCode = hoveredAttrCode || selectedAttrCode;

  useEffect(() => {
    setExpanded(false);
    setJsonOpen(false);
    setRawRecord(null);
    setJsonFallback(false);
  }, [itemId]);

  useEffect(() => {
    if (!jsonOpen || rawRecord || jsonFallback) return;
    if (!sourceRecordId) {
      setJsonFallback(true);
      return;
    }
    const ctrl = new AbortController();
    setJsonLoading(true);
    fetchRawSourceRecord(sourceRecordId, ctrl.signal)
      .then((res) => {
        setRawRecord(res.record ?? null);
        if (!res.record) setJsonFallback(true);
      })
      .catch((err) => {
        if (err instanceof DOMException && err.name === "AbortError") return;
        setJsonFallback(true);
      })
      .finally(() => setJsonLoading(false));
    return () => ctrl.abort();
  }, [jsonOpen, sourceRecordId, rawRecord, jsonFallback]);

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
      const aTitle = ka === "title" || ka === "name" || ka === "product_name" ? 0 : 1;
      const bTitle = kb === "title" || kb === "name" || kb === "product_name" ? 0 : 1;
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

  const modalPayload = useMemo<unknown>(() => {
    if (rawRecord) {
      return rawRecord.payload ?? rawRecord;
    }
    const snapshot: Record<string, unknown> = { ...boundFields };
    if (inputText && !Object.values(boundFields).includes(inputText)) {
      snapshot.input_text = inputText;
    }
    if (images && images.length > 0) {
      snapshot.images = images;
    }
    return snapshot;
  }, [rawRecord, boundFields, inputText, images]);

  const isPayloadObject =
    Boolean(modalPayload) && typeof modalPayload === "object" && !Array.isArray(modalPayload);

  const handleCopyPayload = (text?: string) => {
    const serialized = text ?? JSON.stringify(modalPayload, null, 2);
    if (!serialized) return;
    if (onCopy) {
      onCopy(`raw-json-${itemId}`, serialized, "原始 JSON");
    } else if (navigator.clipboard) {
      void navigator.clipboard.writeText(serialized);
    }
  };

  if (fieldEntries.length === 0) {
    return null;
  }

  const visibleEntries =
    expanded || fieldEntries.length <= COLLAPSE_FIELD_LIMIT
      ? fieldEntries
      : fieldEntries.slice(0, COLLAPSE_FIELD_LIMIT);
  const hiddenCount = fieldEntries.length - visibleEntries.length;

  return (
    <>
      <section
        className="pi-source-compare-card"
        data-testid="pi-source-text-panel"
        aria-label="原文对照"
      >
        <header className="pi-source-compare-head">
          <div className="pi-source-compare-title">
            <FileText size={13} aria-hidden="true" />
            <span>原文对照</span>
          </div>
          <div className="pi-source-compare-meta tabular-nums">
            {totalHitCount > 0 && <span className="pi-source-hit-pill">已提 {totalHitCount} 处</span>}
            <button
              type="button"
              className="pi-raw-json-trigger"
              data-testid="pi-raw-json-btn"
              onClick={() => {
                setDetailTab("json");
                setJsonOpen(true);
              }}
            >
              <Braces size={11} aria-hidden="true" />
              <span>原始 JSON</span>
            </button>
          </div>
        </header>

        <div className="pi-source-compare-list">
          {visibleEntries.map(([fieldKey, fieldVal]) => {
            const isTitle =
              fieldKey === "title" ||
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
            <span>{expanded ? "收起" : `展开其余 ${hiddenCount} 项`}</span>
          </button>
        )}
      </section>

      {jsonOpen && (
        <Modal
          visible
          alignCenter
          escToExit
          className="workbench-modal desktop-data-detail-modal"
          title={sourceDataset ? `原始数据 · ${formatDatasetName(sourceDataset)}` : "原始数据"}
          getChildrenPopupContainer={() => document.body}
          onCancel={() => setJsonOpen(false)}
          footer={
            <div className="flex items-center justify-end">
              <StudioButton className="studio-button primary-button" onClick={() => setJsonOpen(false)}>
                关闭
              </StudioButton>
            </div>
          }
        >
          <div className="desktop-data-detail-shell" data-testid="pi-raw-json-modal">
            <div className="desktop-data-detail-tabs">
              <div className="flex items-center gap-1.5">
                <button
                  type="button"
                  className={detailTab === "fields" ? "is-active" : ""}
                  onClick={() => setDetailTab("fields")}
                >
                  字段视图
                </button>
                <button
                  type="button"
                  className={detailTab === "json" ? "is-active" : ""}
                  onClick={() => setDetailTab("json")}
                >
                  原始 JSON
                </button>
              </div>
              <div className="flex items-center gap-2">
                {jsonFallback && !rawRecord && (
                  <span className="desktop-badge desktop-badge-neutral">入参快照</span>
                )}
                {detailTab === "fields" && isPayloadObject && (
                  <StudioButton className="studio-button" onClick={() => handleCopyPayload()}>
                    <Copy size={12} />
                    <span>复制 JSON</span>
                  </StudioButton>
                )}
              </div>
            </div>

            {jsonLoading ? (
              <div className="pi-raw-json-loading">
                <Loader2 size={16} className="desktop-studio-spin" aria-hidden="true" />
                <span>加载中</span>
              </div>
            ) : (
              <div data-testid="pi-raw-json-content">
                {detailTab === "fields" ? (
                  isPayloadObject ? (
                    <div className="desktop-data-fields-table-wrap">
                      <table className="desktop-data-fields-table">
                        <tbody>
                          {Object.entries(modalPayload as Record<string, unknown>).map(([k, v]) => (
                            <tr key={k}>
                              <th>{k}</th>
                              <td>
                                {typeof v === "string" && /^https?:\/\//i.test(v) ? (
                                  <a
                                    href={v}
                                    target="_blank"
                                    rel="noreferrer"
                                    className="text-[var(--accent-ink)] underline break-all"
                                  >
                                    {v}
                                  </a>
                                ) : typeof v === "object" && v !== null ? (
                                  <JsonViewer data={v} inline compact defaultExpandDepth={1} maxHeight={220} />
                                ) : (
                                  <span className="break-words whitespace-pre-wrap">{formatCellValue(v)}</span>
                                )}
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  ) : (
                    <JsonViewer
                      data={modalPayload}
                      defaultExpandDepth={3}
                      maxHeight={420}
                      onCopy={(text) => handleCopyPayload(text)}
                    />
                  )
                ) : (
                  <JsonViewer
                    data={modalPayload}
                    defaultExpandDepth={3}
                    maxHeight={420}
                    onCopy={(text) => handleCopyPayload(text)}
                  />
                )}
              </div>
            )}
          </div>
        </Modal>
      )}
    </>
  );
}
