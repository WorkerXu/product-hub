import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  ArrowLeft,
  ArrowRight,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  Image as ImageIcon,
  Layers,
  Loader2,
  PanelLeftClose,
  PanelLeftOpen,
  Plus,
  RotateCcw,
  Scan,
  Search,
  SlidersHorizontal,
  X,
} from "lucide-react";
import { ProductIntelDecisionPath } from "./ProductIntelDecisionPath";
import { ProductIntelSourceCompare } from "./ProductIntelSourceCompare";
import { ProductIntelV3AuditPane } from "./ProductIntelV3AuditPane";
import { ProductIntelVisualCanvas } from "./ProductIntelVisualCanvas";
import {
  fetchParsedItemAttrValues,
  fetchParsedItemDetail,
  fetchParsedItemsFacets,
  fetchParsedItemsList,
  type ParsedAttrFilterClause,
  type ParsedAttrSourceFilter,
  type ParsedItemAttrFacet,
  type ParsedItemAttrValueOption,
  type ParsedItemDetail,
  type ParsedItemMatrixRow,
  type ParsedItemSummary,
  type ParsedItemVisualSlot,
  type ParsedItemsFacets,
  type ParsedOovFilter,
  type ParsedReviewStatusFilter,
  type ParsedSameStyleMeta,
  type ParsedStatusFilter,
  type ParsedVisualFilter,
} from "./productIntelParsedItemsTypes";
import type { OperationNotice } from "./DesktopNotice";

const PAGE_SIZE = 30;

const VISUAL_FILTER_OPTIONS: Array<{ value: ParsedVisualFilter; label: string }> = [
  { value: "all", label: "全部" },
  { value: "triggered", label: "看图" },
  { value: "adopted", label: "看图采用" },
  { value: "abstained", label: "看图未用" },
];

const ATTR_SOURCE_OPTIONS: Array<{ value: ParsedAttrSourceFilter; label: string }> = [
  { value: "all", label: "全部" },
  { value: "structured", label: "源表" },
  { value: "text", label: "正文" },
  { value: "image", label: "看图" },
  { value: "derived", label: "推算" },
  { value: "oov", label: "待审" },
];

const OOV_FILTER_OPTIONS: Array<{ value: ParsedOovFilter; label: string }> = [
  { value: "all", label: "全部" },
  { value: "has_oov", label: "有待审" },
  { value: "no_oov", label: "无待审" },
];

const STATUS_FILTER_OPTIONS: Array<{ value: ParsedStatusFilter; label: string }> = [
  { value: "all", label: "全部" },
  { value: "completed", label: "成功" },
  { value: "failed", label: "失败" },
  { value: "last_failed", label: "重试失败" },
];

function formatCount(n: number): string {
  return Number.isFinite(n) ? n.toLocaleString("zh-CN") : "0";
}

function isRowVisualAbstained(row: ParsedItemMatrixRow): boolean {
  return row.decisionPath.extractNode.mode === "llm_9b_visual_abstained";
}

function isRowActionable(row: ParsedItemMatrixRow): boolean {
  if (row.finalStatus === "ok") return true;
  if (row.finalStatus === "pending_oov") return true;
  if (row.finalStatus === "unverifiable") return true;
  if (row.finalStatus === "failed") return true;
  if (isRowVisualAbstained(row)) return true;
  if (row.visualBox !== null) return true;
  return false;
}

function pickDefaultAttrCode(detail: ParsedItemDetail): string | null {
  const rows = detail.attributeMatrix;
  if (!rows.length) return null;
  const visualAdopted = rows.find((r) => !r.isRoute && r.source === "image" && r.finalStatus === "ok");
  if (visualAdopted) return visualAdopted.code;
  const oovRow = rows.find((r) => !r.isRoute && r.finalStatus === "pending_oov");
  if (oovRow) return oovRow.code;
  const rewrittenRow = rows.find((r) => !r.isRoute && r.isRewritten);
  if (rewrittenRow) return rewrittenRow.code;
  const visualAbstained = rows.find((r) => !r.isRoute && isRowVisualAbstained(r));
  if (visualAbstained) return visualAbstained.code;
  const firstOk = rows.find((r) => !r.isRoute && r.finalStatus === "ok");
  if (firstOk) return firstOk.code;
  return rows[0].code;
}

function ItemThumb({ url, imageCount }: { url: string | null; imageCount: number }) {
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    setFailed(false);
  }, [url]);

  return (
    <div className="pi-item-thumb">
      {url && !failed ? (
        <img
          src={url}
          alt=""
          referrerPolicy="no-referrer"
          loading="lazy"
          onError={() => setFailed(true)}
        />
      ) : (
        <ImageIcon size={16} aria-hidden="true" className="pi-item-thumb-icon" />
      )}
      {imageCount > 1 && <span className="pi-item-thumb-cnt tabular-nums">{imageCount}</span>}
    </div>
  );
}

interface AttrFilterComboboxProps {
  attributes: ParsedItemAttrFacet[];
  selectedCode: string;
  onSelect: (code: string) => void;
}

function AttrFilterCombobox({ attributes, selectedCode, onSelect }: AttrFilterComboboxProps) {
  const [open, setOpen] = useState(false);
  const [search, setSearch] = useState("");
  const rootRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);

  const selectedAttr = useMemo(
    () => attributes.find((a) => a.code === selectedCode) ?? null,
    [attributes, selectedCode],
  );

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase();
    if (!q) return attributes;
    return attributes.filter((a) => {
      if (a.label.toLowerCase().includes(q)) return true;
      if (a.code.toLowerCase().includes(q)) return true;
      return a.branches.some((b) => b.toLowerCase().includes(q));
    });
  }, [attributes, search]);

  useEffect(() => {
    if (!open) return;
    const raf = window.requestAnimationFrame(() => inputRef.current?.focus());
    const onMouseDown = (e: MouseEvent) => {
      if (!rootRef.current?.contains(e.target as Node)) setOpen(false);
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        setOpen(false);
      }
    };
    document.addEventListener("mousedown", onMouseDown);
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.cancelAnimationFrame(raf);
      document.removeEventListener("mousedown", onMouseDown);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [open]);

  return (
    <div ref={rootRef} className="pi-combo-wrap">
      <div className={`pi-combo-trigger-shell ${selectedAttr ? "is-active" : ""} ${open ? "is-open" : ""}`}>
        <button
          type="button"
          className="pi-combo-trigger"
          data-testid="pi-filter-attr-trigger"
          aria-label="筛选属性"
          aria-haspopup="listbox"
          aria-expanded={open}
          onClick={() => setOpen((v) => !v)}
        >
          <span className="pi-combo-label-prefix">属性</span>
          <span className="pi-combo-value">{selectedAttr ? selectedAttr.label : "全部"}</span>
          <ChevronDown size={13} aria-hidden="true" className="pi-combo-caret" />
        </button>
        {selectedAttr && (
          <button
            type="button"
            className="pi-combo-clear"
            aria-label="清除属性筛选"
            title="清除属性筛选"
            onClick={(e) => {
              e.stopPropagation();
              onSelect("");
              setSearch("");
              setOpen(false);
            }}
          >
            <X size={11} aria-hidden="true" />
          </button>
        )}
      </div>

      {open && (
        <div className="pi-combo-popover" data-testid="pi-filter-attr-popover">
          <div className="pi-combo-search">
            <Search size={13} aria-hidden="true" />
            <input
              ref={inputRef}
              type="text"
              aria-label="搜索属性"
              placeholder="搜索属性名或编码..."
              value={search}
              onChange={(e) => setSearch(e.target.value)}
            />
            {search && (
              <button type="button" className="pi-combo-search-clear" aria-label="清空" onClick={() => setSearch("")}>
                <X size={11} aria-hidden="true" />
              </button>
            )}
          </div>
          <div className="pi-combo-list" role="listbox" aria-label="可选属性列表">
            {filtered.length === 0 ? (
              <div className="pi-combo-empty">无匹配属性</div>
            ) : (
              filtered.map((a) => {
                const isSelected = a.code === selectedCode;
                const branchHint = a.branches.length > 0 && a.branches[0] !== "共用"
                  ? a.branches.slice(0, 2).join(" · ")
                  : "";
                return (
                  <button
                    key={a.code}
                    type="button"
                    role="option"
                    aria-selected={isSelected}
                    className={`pi-combo-option ${isSelected ? "is-selected" : ""}`}
                    data-attr-code={a.code}
                    onClick={() => {
                      onSelect(a.code);
                      setSearch("");
                      setOpen(false);
                    }}
                  >
                    <div className="pi-combo-opt-main">
                      <span className="pi-combo-opt-name">{a.label}</span>
                      <code className="pi-combo-opt-code">{a.code}</code>
                      {branchHint && <span className="pi-combo-opt-branch">{branchHint}</span>}
                    </div>
                    <span className="pi-combo-opt-count tabular-nums">{formatCount(a.hitCount)}</span>
                  </button>
                );
              })
            )}
          </div>
        </div>
      )}
    </div>
  );
}

interface AttrValueFilterComboboxProps {
  profileId: string;
  attrCode: string;
  selectedOption: ParsedItemAttrValueOption | null;
  onSelect: (opt: ParsedItemAttrValueOption | null) => void;
}

function AttrValueFilterCombobox({
  profileId,
  attrCode,
  selectedOption,
  onSelect,
}: AttrValueFilterComboboxProps) {
  const [open, setOpen] = useState(false);
  const [search, setSearch] = useState("");
  const [debouncedSearch, setDebouncedSearch] = useState("");
  const [options, setOptions] = useState<ParsedItemAttrValueOption[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const abortRef = useRef<AbortController | null>(null);
  const seqRef = useRef(0);

  const disabled = !attrCode;

  useEffect(() => {
    setOpen(false);
    setSearch("");
    setDebouncedSearch("");
    setOptions([]);
    setTotal(0);
  }, [attrCode, profileId]);

  useEffect(() => {
    const timer = window.setTimeout(() => setDebouncedSearch(search.trim()), 200);
    return () => window.clearTimeout(timer);
  }, [search]);

  useEffect(() => {
    if (!open || !profileId || !attrCode) return;
    abortRef.current?.abort();
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    const seq = ++seqRef.current;
    setLoading(true);
    fetchParsedItemAttrValues(
      {
        profileId,
        attrCode,
        q: debouncedSearch,
        status: "all",
        limit: 60,
        offset: 0,
      },
      ctrl.signal,
    )
      .then((res) => {
        if (seq !== seqRef.current) return;
        setOptions(res.values || []);
        setTotal(res.total || 0);
      })
      .catch((err) => {
        if (err instanceof DOMException && err.name === "AbortError") return;
        if (seq !== seqRef.current) return;
        setOptions([]);
        setTotal(0);
      })
      .finally(() => {
        if (seq === seqRef.current) setLoading(false);
      });
    return () => ctrl.abort();
  }, [open, profileId, attrCode, debouncedSearch]);

  useEffect(() => {
    if (!open) return;
    const raf = window.requestAnimationFrame(() => inputRef.current?.focus());
    const onMouseDown = (e: MouseEvent) => {
      if (!rootRef.current?.contains(e.target as Node)) setOpen(false);
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        setOpen(false);
      }
    };
    document.addEventListener("mousedown", onMouseDown);
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.cancelAnimationFrame(raf);
      document.removeEventListener("mousedown", onMouseDown);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [open]);

  return (
    <div ref={rootRef} className="pi-combo-wrap">
      <div
        className={`pi-combo-trigger-shell ${selectedOption ? "is-active" : ""} ${open ? "is-open" : ""} ${disabled ? "is-disabled" : ""}`}
      >
        <button
          type="button"
          className="pi-combo-trigger"
          data-testid="pi-filter-value-trigger"
          aria-label="筛选标准值"
          aria-haspopup="listbox"
          aria-expanded={open}
          disabled={disabled}
          onClick={() => {
            if (!disabled) setOpen((v) => !v);
          }}
        >
          <span className="pi-combo-label-prefix">标准值</span>
          <span className="pi-combo-value">
            {disabled ? "先选属性" : selectedOption ? selectedOption.canonicalName : "全部"}
          </span>
          <ChevronDown size={13} aria-hidden="true" className="pi-combo-caret" />
        </button>
        {selectedOption && !disabled && (
          <button
            type="button"
            className="pi-combo-clear"
            aria-label="清除标准值筛选"
            title="清除标准值筛选"
            onClick={(e) => {
              e.stopPropagation();
              onSelect(null);
              setSearch("");
              setOpen(false);
            }}
          >
            <X size={11} aria-hidden="true" />
          </button>
        )}
      </div>

      {open && !disabled && (
        <div className="pi-combo-popover is-wide" data-testid="pi-filter-value-popover">
          <div className="pi-combo-search">
            <Search size={13} aria-hidden="true" />
            <input
              ref={inputRef}
              type="text"
              aria-label="搜索标准值"
              placeholder="搜索标准名、原始别名或编码..."
              value={search}
              onChange={(e) => setSearch(e.target.value)}
            />
            {loading || search.trim() !== debouncedSearch ? (
              <Loader2 size={12} className="desktop-studio-spin" aria-hidden="true" />
            ) : (
              search && (
                <button type="button" className="pi-combo-search-clear" aria-label="清空" onClick={() => setSearch("")}>
                  <X size={11} aria-hidden="true" />
                </button>
              )
            )}
          </div>
          <div className="pi-combo-list" role="listbox" aria-label="可选标准值列表">
            {loading && options.length === 0 ? (
              <div className="pi-combo-empty">检索中...</div>
            ) : options.length === 0 ? (
              <div className="pi-combo-empty">无匹配标准值</div>
            ) : (
              options.map((opt) => {
                const isSelected = selectedOption?.groupId === opt.groupId;
                const showAlias = Boolean(opt.matchedAlias && opt.matchedAlias !== opt.canonicalName);
                return (
                  <button
                    key={opt.groupId}
                    type="button"
                    role="option"
                    aria-selected={isSelected}
                    className={`pi-combo-option is-multiline ${isSelected ? "is-selected" : ""}`}
                    data-group-id={opt.groupId}
                    onClick={() => {
                      onSelect(opt);
                      setOpen(false);
                    }}
                  >
                    <div className="pi-combo-opt-col">
                      <div className="pi-combo-opt-main">
                        <span className="pi-combo-opt-name">{opt.canonicalName}</span>
                        {opt.status === "pending" && <span className="pi-chip-mini is-warn">待审</span>}
                      </div>
                      {(opt.scopeLabel || showAlias) && (
                        <div className="pi-combo-opt-sub">
                          {opt.scopeLabel && <span className="pi-combo-scope">{opt.scopeLabel}</span>}
                          {showAlias && <span className="pi-combo-alias">别名: {opt.matchedAlias}</span>}
                        </div>
                      )}
                    </div>
                    <span className="pi-combo-opt-count tabular-nums">{formatCount(opt.hitCount)}</span>
                  </button>
                );
              })
            )}
          </div>
          {total > options.length && (
            <div className="pi-combo-footer tabular-nums">
              已显示 {options.length} / {formatCount(total)}，继续输入缩小范围
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function formatDatasetLabel(name: string): string {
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
      return name;
  }
}

interface DatasetMultiSelectProps {
  datasets: Array<{ value: string; count: number }>;
  selected: string[];
  onChange: (next: string[]) => void;
}

function DatasetMultiSelect({ datasets, selected, onChange }: DatasetMultiSelectProps) {
  const [open, setOpen] = useState(false);
  const wrapRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const onMouseDown = (e: MouseEvent) => {
      if (!wrapRef.current?.contains(e.target as Node)) setOpen(false);
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        setOpen(false);
      }
    };
    document.addEventListener("mousedown", onMouseDown);
    window.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("mousedown", onMouseDown);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [open]);

  const toggle = (name: string) => {
    if (selected.includes(name)) {
      onChange(selected.filter((x) => x !== name));
    } else {
      onChange([...selected, name]);
    }
  };

  const summaryText =
    selected.length === 0
      ? "全部"
      : selected.length === 1
        ? formatDatasetLabel(selected[0])
        : `已选 ${selected.length} 个`;

  return (
    <div ref={wrapRef} className="pi-combo-wrap">
      <div className={`pi-combo-trigger-shell ${selected.length > 0 ? "is-active" : ""} ${open ? "is-open" : ""}`}>
        <button
          type="button"
          className="pi-combo-trigger"
          data-testid="pi-filter-dataset-trigger"
          aria-label="按数据集多选筛选"
          aria-expanded={open}
          aria-haspopup="listbox"
          onClick={() => setOpen((v) => !v)}
        >
          <span className="pi-combo-label-prefix">数据集</span>
          <span className="pi-combo-value">{summaryText}</span>
          <ChevronDown size={13} className="pi-combo-caret" aria-hidden="true" />
        </button>
        {selected.length > 0 && (
          <button
            type="button"
            className="pi-combo-clear"
            aria-label="清空数据集筛选"
            title="清空数据集筛选"
            onClick={(e) => {
              e.stopPropagation();
              onChange([]);
              setOpen(false);
            }}
          >
            <X size={11} aria-hidden="true" />
          </button>
        )}
      </div>

      {open && (
        <div className="pi-combo-popover pi-ds-multi-popover" data-testid="pi-filter-dataset-popover">
          <div className="pi-ds-multi-list" role="listbox" aria-multiselectable="true" aria-label="数据集列表">
            {datasets.length === 0 ? (
              <div className="pi-combo-empty">暂无数据集</div>
            ) : (
              datasets.map((d) => {
                const checked = selected.includes(d.value);
                const label = formatDatasetLabel(d.value);
                return (
                  <label
                    key={d.value}
                    className={`pi-ds-multi-opt ${checked ? "is-selected" : ""}`}
                    data-dataset-name={d.value}
                  >
                    <input
                      type="checkbox"
                      checked={checked}
                      onChange={() => toggle(d.value)}
                    />
                    <span className="pi-ds-multi-text">
                      <span className="pi-ds-multi-name">{label}</span>
                      {label !== d.value && <code className="pi-ds-multi-code">{d.value}</code>}
                    </span>
                    <span className="pi-combo-opt-cnt tabular-nums">{formatCount(d.count)}</span>
                  </label>
                );
              })
            )}
          </div>
          {datasets.length > 0 && (
            <div className="pi-ds-multi-foot">
              <button
                type="button"
                className="pi-ds-foot-btn"
                onClick={() => onChange(datasets.map((d) => d.value))}
              >
                全选
              </button>
              <button
                type="button"
                className="pi-ds-foot-btn"
                onClick={() => onChange([])}
              >
                清空
              </button>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

export interface ProductIntelParsedItemsViewProps {
  profileId: string;
  refreshSignal: number;
  copiedKey: string | null;
  onCopy: (key: string, text: string, label?: string) => void;
  onNotice: (notice: OperationNotice) => void;
  onOpenInGroups?: (attrCode: string, query: string) => void;
}

export function ProductIntelParsedItemsView({
  profileId,
  refreshSignal,
  copiedKey,
  onCopy,
  onNotice,
  onOpenInGroups,
}: ProductIntelParsedItemsViewProps) {
  // Filters (supports multi-attribute AND combined search)
  const [searchInput, setSearchInput] = useState("");
  const [debouncedQuery, setDebouncedQuery] = useState("");
  const [category, setCategory] = useState("all");
  const [attrCode, setAttrCode] = useState("");
  const [selectedGroup, setSelectedGroup] = useState<ParsedItemAttrValueOption | null>(null);
  const [pinnedAttrFilters, setPinnedAttrFilters] = useState<ParsedAttrFilterClause[]>([]);
  const [visualFilter, setVisualFilter] = useState<ParsedVisualFilter>("all");
  const [selectedDatasets, setSelectedDatasets] = useState<string[]>([]);
  const [attrSource, setAttrSource] = useState<ParsedAttrSourceFilter>("all");
  const [oovFilter, setOovFilter] = useState<ParsedOovFilter>("all");
  const [statusFilter, setStatusFilter] = useState<ParsedStatusFilter>("all");
  const [reviewStatusFilter, setReviewStatusFilter] = useState<ParsedReviewStatusFilter>("all");
  const [onlySameStyle, setOnlySameStyle] = useState(false);
  const [sameStyleOf, setSameStyleOf] = useState<string | null>(null);
  const [sameStyleMeta, setSameStyleMeta] = useState<ParsedSameStyleMeta | null>(null);
  const [page, setPage] = useState(1);
  const [advOpen, setAdvOpen] = useState(false);

  // Data state
  const [facets, setFacets] = useState<ParsedItemsFacets | null>(null);
  const [items, setItems] = useState<ParsedItemSummary[]>([]);
  const [totalItems, setTotalItems] = useState(0);
  const [listLoading, setListLoading] = useState(true);
  const [selectedItemId, setSelectedItemId] = useState<string | null>(null);
  const [detail, setDetail] = useState<ParsedItemDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);

  // Workbench UI state
  const [listCollapsed, setListCollapsed] = useState(false);
  const [selectedAttrCode, setSelectedAttrCode] = useState<string | null>(null);
  const [hoveredAttrCode, setHoveredAttrCode] = useState<string | null>(null);
  const [showAllAttrs, setShowAllAttrs] = useState(false);

  const advRef = useRef<HTMLDivElement>(null);
  const listAbortRef = useRef<AbortController | null>(null);
  const listSeqRef = useRef(0);
  const detailAbortRef = useRef<AbortController | null>(null);
  const detailSeqRef = useRef(0);
  const facetsAbortRef = useRef<AbortController | null>(null);
  const rowRefs = useRef<Map<string, HTMLButtonElement>>(new Map());

  // Reset filters when profile switches
  useEffect(() => {
    setSearchInput("");
    setDebouncedQuery("");
    setCategory("all");
    setAttrCode("");
    setSelectedGroup(null);
    setPinnedAttrFilters([]);
    setVisualFilter("all");
    setSelectedDatasets([]);
    setAttrSource("all");
    setOovFilter("all");
    setStatusFilter("all");
    setReviewStatusFilter("all");
    setOnlySameStyle(false);
    setSameStyleOf(null);
    setSameStyleMeta(null);
    setPage(1);
    setSelectedItemId(null);
    setDetail(null);
    setSelectedAttrCode(null);
    setHoveredAttrCode(null);
  }, [profileId]);

  // Debounce keyword search (250ms)
  useEffect(() => {
    const timer = window.setTimeout(() => {
      setDebouncedQuery(searchInput.trim());
      setPage(1);
    }, 250);
    return () => window.clearTimeout(timer);
  }, [searchInput]);

  // Close Advanced popover on outside click / Escape
  useEffect(() => {
    if (!advOpen) return;
    const onMouseDown = (e: MouseEvent) => {
      if (!advRef.current?.contains(e.target as Node)) setAdvOpen(false);
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        setAdvOpen(false);
      }
    };
    document.addEventListener("mousedown", onMouseDown);
    window.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("mousedown", onMouseDown);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [advOpen]);

  // Fetch facets
  useEffect(() => {
    if (!profileId) {
      setFacets(null);
      return;
    }
    facetsAbortRef.current?.abort();
    const ctrl = new AbortController();
    facetsAbortRef.current = ctrl;
    fetchParsedItemsFacets(profileId, ctrl.signal)
      .then((res) => setFacets(res))
      .catch((err) => {
        if (err instanceof DOMException && err.name === "AbortError") return;
        onNotice({ state: "error", title: err instanceof Error ? err.message : "加载筛选维度失败" });
      });
    return () => ctrl.abort();
  }, [profileId, refreshSignal, onNotice]);

  const effectiveAttrFilters = useMemo(() => {
    const combined: Array<{
      attrCode: string;
      groupId?: string;
      attrValue?: string;
      attrSource?: ParsedAttrSourceFilter;
    }> = pinnedAttrFilters.map((f) => ({
      attrCode: f.attrCode,
      groupId: f.groupId || undefined,
      attrValue: f.attrValue || undefined,
      attrSource: f.attrSource && f.attrSource !== "all" ? f.attrSource : undefined,
    }));
    if (attrCode) {
      combined.push({
        attrCode,
        groupId: selectedGroup?.groupId || undefined,
        attrSource: attrSource !== "all" ? attrSource : undefined,
      });
    }
    return combined;
  }, [pinnedAttrFilters, attrCode, selectedGroup?.groupId, attrSource]);

  const effectiveAttrFiltersKey = useMemo(() => JSON.stringify(effectiveAttrFilters), [effectiveAttrFilters]);

  const handlePinCurrentAttrFilter = useCallback(() => {
    if (!attrCode) return;
    const attrMeta = (facets?.attributes || []).find((a) => a.code === attrCode);
    const clauseId = `${attrCode}:${selectedGroup?.groupId || "*"}:${attrSource}`;
    setPinnedAttrFilters((prev) => {
      if (prev.some((f) => f.id === clauseId)) return prev;
      return [
        ...prev,
        {
          id: clauseId,
          attrCode,
          attrLabel: attrMeta?.label || attrCode,
          groupId: selectedGroup?.groupId || undefined,
          attrValue: selectedGroup?.canonicalName || undefined,
          scopeLabel: selectedGroup?.scopeLabel || undefined,
          attrSource: attrSource !== "all" ? attrSource : undefined,
        },
      ];
    });
    setAttrCode("");
    setSelectedGroup(null);
    setAttrSource("all");
    setPage(1);
  }, [attrCode, selectedGroup, attrSource, facets?.attributes]);

  const selectedDatasetsKey = useMemo(() => selectedDatasets.join(","), [selectedDatasets]);

  // Fetch paginated list
  useEffect(() => {
    if (!profileId) {
      setItems([]);
      setTotalItems(0);
      setListLoading(false);
      return;
    }
    listAbortRef.current?.abort();
    const ctrl = new AbortController();
    listAbortRef.current = ctrl;
    const seq = ++listSeqRef.current;
    setListLoading(true);
    fetchParsedItemsList(
      {
        profileId,
        datasetNames: selectedDatasets.length > 0 ? selectedDatasets : undefined,
        category,
        status: statusFilter,
        reviewStatus: reviewStatusFilter,
        visualFilter,
        oovFilter,
        attrFilters: effectiveAttrFilters.length > 0 ? effectiveAttrFilters : undefined,
        onlySameStyle: !sameStyleOf && onlySameStyle ? true : undefined,
        sameStyleOf: sameStyleOf || undefined,
        q: debouncedQuery || undefined,
        limit: PAGE_SIZE,
        offset: (page - 1) * PAGE_SIZE,
      },
      ctrl.signal,
    )
      .then((res) => {
        if (seq !== listSeqRef.current) return;
        const nextItems = res.items || [];
        setItems(nextItems);
        setTotalItems(res.total || 0);
        setSameStyleMeta(res.sameStyleMeta ?? null);
        setSelectedItemId((prev) => {
          if (prev && nextItems.some((it) => it.id === prev)) return prev;
          return nextItems[0]?.id ?? null;
        });
      })
      .catch((err) => {
        if (err instanceof DOMException && err.name === "AbortError") return;
        if (seq !== listSeqRef.current) return;
        onNotice({ state: "error", title: err instanceof Error ? err.message : "加载解析结果失败" });
      })
      .finally(() => {
        if (seq === listSeqRef.current) setListLoading(false);
      });
    return () => ctrl.abort();
  }, [
    profileId,
    selectedDatasetsKey,
    category,
    statusFilter,
    reviewStatusFilter,
    visualFilter,
    oovFilter,
    effectiveAttrFiltersKey,
    onlySameStyle,
    sameStyleOf,
    debouncedQuery,
    page,
    refreshSignal,
    onNotice,
  ]);

  // Fetch selected item detail (anti-race AbortController + seq)
  useEffect(() => {
    detailAbortRef.current?.abort();
    if (!selectedItemId) {
      setDetail(null);
      setDetailError(null);
      setDetailLoading(false);
      setSelectedAttrCode(null);
      return;
    }
    const ctrl = new AbortController();
    detailAbortRef.current = ctrl;
    const seq = ++detailSeqRef.current;
    setDetailLoading(true);
    setDetailError(null);
    fetchParsedItemDetail(selectedItemId, ctrl.signal)
      .then((res) => {
        if (seq !== detailSeqRef.current) return;
        setDetail(res);
        setSelectedAttrCode(pickDefaultAttrCode(res));
        setHoveredAttrCode(null);
        setShowAllAttrs(false);
      })
      .catch((err) => {
        if (err instanceof DOMException && err.name === "AbortError") return;
        if (seq !== detailSeqRef.current) return;
        setDetailError(err instanceof Error ? err.message : "加载商品详情失败");
      })
      .finally(() => {
        if (seq === detailSeqRef.current) setDetailLoading(false);
      });
    return () => ctrl.abort();
  }, [selectedItemId, refreshSignal]);

  // Cleanup on unmount
  useEffect(() => {
    return () => {
      facetsAbortRef.current?.abort();
      listAbortRef.current?.abort();
      detailAbortRef.current?.abort();
    };
  }, []);

  // Keyboard ArrowUp / ArrowDown navigation
  useEffect(() => {
    if (items.length === 0) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
      if (event.metaKey || event.ctrlKey || event.altKey) return;
      const target = event.target as HTMLElement | null;
      if (
        target &&
        (target.tagName === "INPUT" ||
          target.tagName === "TEXTAREA" ||
          target.tagName === "SELECT" ||
          target.isContentEditable)
      ) {
        return;
      }
      if (document.querySelector('[role="dialog"], .pi-combo-popover, .pi-adv-popover, .arco-select-popup')) {
        return;
      }
      const curIdx = items.findIndex((it) => it.id === selectedItemId);
      const nextIdx =
        event.key === "ArrowDown"
          ? curIdx < 0
            ? 0
            : Math.min(items.length - 1, curIdx + 1)
          : curIdx <= 0
            ? 0
            : curIdx - 1;
      const nextItem = items[nextIdx];
      if (!nextItem || nextItem.id === selectedItemId) return;
      event.preventDefault();
      setSelectedItemId(nextItem.id);
      const rowEl = rowRefs.current.get(nextItem.id);
      rowEl?.scrollIntoView({ block: "nearest" });
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [items, selectedItemId]);

  const advancedActiveCount = useMemo(() => {
    let count = 0;
    if (attrCode && attrSource !== "all") count += 1;
    if (oovFilter !== "all") count += 1;
    if (statusFilter !== "all") count += 1;
    if (visualFilter === "route_image") count += 1;
    return count;
  }, [attrCode, attrSource, oovFilter, statusFilter, visualFilter]);

  const hasActiveFilters = useMemo(() => {
    return Boolean(
      searchInput.trim() ||
        selectedDatasets.length > 0 ||
        category !== "all" ||
        attrCode ||
        selectedGroup ||
        pinnedAttrFilters.length > 0 ||
        visualFilter !== "all" ||
        reviewStatusFilter !== "all" ||
        onlySameStyle ||
        sameStyleOf ||
        advancedActiveCount > 0,
    );
  }, [
    searchInput,
    selectedDatasets.length,
    category,
    attrCode,
    selectedGroup,
    pinnedAttrFilters.length,
    visualFilter,
    reviewStatusFilter,
    onlySameStyle,
    sameStyleOf,
    advancedActiveCount,
  ]);

  const handleResetFilters = useCallback(() => {
    setSearchInput("");
    setDebouncedQuery("");
    setSelectedDatasets([]);
    setCategory("all");
    setAttrCode("");
    setSelectedGroup(null);
    setPinnedAttrFilters([]);
    setVisualFilter("all");
    setAttrSource("all");
    setOovFilter("all");
    setStatusFilter("all");
    setReviewStatusFilter("all");
    setOnlySameStyle(false);
    setSameStyleOf(null);
    setSameStyleMeta(null);
    setPage(1);
    setAdvOpen(false);
  }, []);

  const handleOpenSameStyleFor = useCallback((itemId: string) => {
    setSameStyleOf(itemId);
    setSelectedItemId(itemId);
    setPage(1);
    setListCollapsed(false);
  }, []);

  const handleExitSameStyleDrill = useCallback(() => {
    setSameStyleOf(null);
    setSameStyleMeta(null);
    setPage(1);
  }, []);

  const handleV3Reviewed = useCallback(
    (updated: ParsedItemDetail, advanceNext: boolean) => {
      setDetail(updated);
      const v3a = updated.v3Audit;
      setItems((prev) =>
        prev.map((it) =>
          it.id === updated.id && v3a
            ? {
                ...it,
                routedCategory: updated.routedCategory,
                v3Summary: {
                  evidenceGrade: v3a.evidenceGrade,
                  reviewStatus: v3a.reviewStatus,
                  reviewPriority: v3a.reviewPriority,
                  photoMatch: v3a.photoMatch,
                  hasDualRef: v3a.refImages.length > 0,
                  redCount: v3a.counts.red,
                  yellowCount: v3a.counts.yellow,
                  greenCount: v3a.counts.green,
                },
              }
            : it,
        ),
      );
      if (advanceNext) {
        const curIdx = items.findIndex((it) => it.id === updated.id);
        const nextPending =
          items.slice(curIdx + 1).find((it) => it.v3Summary?.reviewStatus === "pending_review") ??
          items[curIdx + 1];
        if (nextPending && nextPending.id !== updated.id) {
          setSelectedItemId(nextPending.id);
          rowRefs.current.get(nextPending.id)?.scrollIntoView({ block: "nearest" });
        }
      }
      if (profileId) {
        fetchParsedItemsFacets(profileId)
          .then((res) => setFacets(res))
          .catch(() => {});
      }
    },
    [items, profileId],
  );

  const totalPages = Math.max(1, Math.ceil(totalItems / PAGE_SIZE));

  const visualSlotByCode = useMemo(() => {
    const map = new Map<string, ParsedItemVisualSlot>();
    if (!detail) return map;
    for (const s of detail.visualCanvas.slots) {
      map.set(s.attrCode, s);
    }
    return map;
  }, [detail]);

  const actionableRows = useMemo(
    () => (detail ? detail.attributeMatrix.filter(isRowActionable) : []),
    [detail],
  );
  const missingRows = useMemo(
    () => (detail ? detail.attributeMatrix.filter((r) => !isRowActionable(r)) : []),
    [detail],
  );
  const emptyRowCount = missingRows.length;
  const displayedMatrixRows = useMemo(() => {
    if (!detail) return [];
    if (showAllAttrs || actionableRows.length === 0) return [...actionableRows, ...missingRows];
    return actionableRows;
  }, [detail, showAllAttrs, actionableRows, missingRows]);

  const selectedAttr = useMemo(() => {
    if (!detail) return null;
    return (
      detail.attributeMatrix.find((r) => r.code === selectedAttrCode) ??
      detail.attributeMatrix[0] ??
      null
    );
  }, [detail, selectedAttrCode]);

  const handleSelectAttrFromCanvasOrMatrix = useCallback((code: string) => {
    setSelectedAttrCode(code);
    setShowAllAttrs((prev) => {
      if (prev || !detail) return prev;
      const row = detail.attributeMatrix.find((r) => r.code === code);
      if (row && !isRowActionable(row)) return true;
      return prev;
    });
  }, [detail]);

  if (!profileId) {
    return <div className="pi-empty-state">请先选择属性方案</div>;
  }

  return (
    <div className="pi-parsed-root" data-testid="pi-parsed-items-view">
      {/* Single-row high-density filter bar */}
      <div className="pi-parsed-filterbar" role="search" aria-label="筛选解析商品">
        <div className="pi-parsed-search-box">
          <Search size={14} aria-hidden="true" />
          <input
            type="search"
            aria-label="搜索解析商品"
            placeholder="搜索商品或属性"
            value={searchInput}
            onChange={(e) => setSearchInput(e.target.value)}
          />
          {searchInput && (
            <button
              type="button"
              className="pi-combo-search-clear"
              aria-label="清空搜索"
              onClick={() => {
                setSearchInput("");
                setDebouncedQuery("");
                setPage(1);
              }}
            >
              <X size={12} aria-hidden="true" />
            </button>
          )}
        </div>

        <DatasetMultiSelect
          datasets={facets?.datasets || []}
          selected={selectedDatasets}
          onChange={(next) => {
            setSelectedDatasets(next);
            setPage(1);
          }}
        />

        <label className="pi-inline-select-wrap">
          <span className="pi-inline-select-prefix">品类</span>
          <select
            aria-label="按品类筛选"
            className="pi-inline-select"
            value={category}
            onChange={(e) => {
              setCategory(e.target.value);
              setPage(1);
            }}
          >
            <option value="all">全部品类</option>
            {(facets?.categories || []).map((c) => (
              <option key={c.value} value={c.value}>
                {c.value} ({formatCount(c.count)})
              </option>
            ))}
          </select>
        </label>

        <AttrFilterCombobox
          attributes={facets?.attributes || []}
          selectedCode={attrCode}
          onSelect={(nextCode) => {
            setAttrCode(nextCode);
            setSelectedGroup(null);
            if (!nextCode) setAttrSource("all");
            setPage(1);
          }}
        />

        <AttrValueFilterCombobox
          profileId={profileId}
          attrCode={attrCode}
          selectedOption={selectedGroup}
          onSelect={(opt) => {
            setSelectedGroup(opt);
            setPage(1);
          }}
        />

        {attrCode && (
          <button
            type="button"
            className="pi-add-filter-btn"
            data-testid="pi-add-attr-filter-btn"
            title="固定当前属性条件并继续叠加其他属性联合筛选"
            onClick={handlePinCurrentAttrFilter}
          >
            <Plus size={12} aria-hidden="true" />
            <span>联筛</span>
          </button>
        )}

        {(facets?.totals?.v3Total ?? 0) > 0 && (
          <div className="pi-vis-segment" role="group" aria-label="审核状态筛选" data-testid="pi-filter-review-segment">
            {(
              [
                { value: "all", label: "全部" },
                { value: "pending_review", label: `待审核 ${facets?.totals?.pendingReview ?? 0}` },
                { value: "auto_approved", label: `自动通过 ${facets?.totals?.autoApproved ?? 0}` },
                { value: "human_approved", label: `已人工审 ${facets?.totals?.humanApproved ?? 0}` },
                { value: "flagged", label: `错图错号 ${facets?.totals?.flagged ?? 0}` },
              ] as Array<{ value: ParsedReviewStatusFilter; label: string }>
            ).map((opt) => {
              const active = reviewStatusFilter === opt.value;
              return (
                <button
                  key={opt.value}
                  type="button"
                  className={`pi-vis-seg-btn ${active ? "is-active" : ""}`}
                  aria-pressed={active}
                  onClick={() => {
                    setReviewStatusFilter(opt.value);
                    setPage(1);
                  }}
                >
                  {opt.label}
                </button>
              );
            })}
          </div>
        )}

        <div className="pi-vis-segment" role="group" aria-label="看图筛选" data-testid="pi-filter-visual-segment">
          {VISUAL_FILTER_OPTIONS.map((opt) => {
            const active = visualFilter === opt.value;
            return (
              <button
                key={opt.value}
                type="button"
                className={`pi-vis-seg-btn ${active ? "is-active" : ""}`}
                aria-pressed={active}
                onClick={() => {
                  setVisualFilter(opt.value);
                  setPage(1);
                }}
              >
                {opt.label}
              </button>
            );
          })}
        </div>

        <div ref={advRef} className="pi-adv-wrap">
          <button
            type="button"
            className={`pi-adv-trigger ${advancedActiveCount > 0 ? "is-active" : ""} ${advOpen ? "is-open" : ""}`}
            data-testid="pi-filter-advanced-trigger"
            aria-label="高级筛选"
            aria-expanded={advOpen}
            onClick={() => setAdvOpen((v) => !v)}
          >
            <SlidersHorizontal size={13} aria-hidden="true" />
            <span>高级</span>
            {advancedActiveCount > 0 && (
              <span className="pi-filter-badge tabular-nums" data-testid="pi-filter-advanced-count">
                {advancedActiveCount}
              </span>
            )}
          </button>

          {advOpen && (
            <div className="pi-adv-popover" data-testid="pi-filter-advanced-popover">
              <div className="pi-adv-grid">
                <label className="pi-adv-field">
                  <span>来源</span>
                  <select
                    aria-label="按取值来源筛选"
                    disabled={!attrCode}
                    value={attrCode ? attrSource : "all"}
                    onChange={(e) => {
                      setAttrSource(e.target.value as ParsedAttrSourceFilter);
                      setPage(1);
                    }}
                  >
                    {ATTR_SOURCE_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>
                        {opt.label}
                      </option>
                    ))}
                  </select>
                </label>

                <label className="pi-adv-field">
                  <span>待审</span>
                  <select
                    aria-label="按待审词筛选"
                    value={oovFilter}
                    onChange={(e) => {
                      setOovFilter(e.target.value as ParsedOovFilter);
                      setPage(1);
                    }}
                  >
                    {OOV_FILTER_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>
                        {opt.label}
                      </option>
                    ))}
                  </select>
                </label>

                <label className="pi-adv-field">
                  <span>状态</span>
                  <select
                    aria-label="按执行状态筛选"
                    value={statusFilter}
                    onChange={(e) => {
                      setStatusFilter(e.target.value as ParsedStatusFilter);
                      setPage(1);
                    }}
                  >
                    {STATUS_FILTER_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>
                        {opt.label}
                      </option>
                    ))}
                  </select>
                </label>

                <label className="pi-adv-field pi-adv-field-inline">
                  <input
                    type="checkbox"
                    checked={visualFilter === "route_image"}
                    onChange={(e) => {
                      setVisualFilter(e.target.checked ? "route_image" : "all");
                      setPage(1);
                    }}
                  />
                  <span>靠首图定品类</span>
                </label>
              </div>
            </div>
          )}
        </div>

        {hasActiveFilters && (
          <button
            type="button"
            className="pi-filter-reset-btn"
            data-testid="pi-filter-reset-btn"
            onClick={handleResetFilters}
          >
            <RotateCcw size={12} aria-hidden="true" />
            <span>重置</span>
          </button>
        )}
      </div>

      {/* Multi-Attribute Combined AND Filter Chips Strip */}
      {pinnedAttrFilters.length > 0 && (
        <div className="pi-pinned-filters-bar" data-testid="pi-active-attr-filters" aria-label="已选属性条件">
          <span className="pi-pinned-filters-label">已选条件</span>
          <div className="pi-pinned-filters-chips">
            {pinnedAttrFilters.map((clause) => (
              <span key={clause.id} className="pi-pinned-filter-chip" data-testid={`pi-pinned-filter-${clause.attrCode}`}>
                <span className="pi-pinned-chip-attr">{clause.attrLabel}</span>
                <span className="pi-pinned-chip-eq">=</span>
                <strong className="pi-pinned-chip-val">{clause.attrValue || "已检出"}</strong>
                {clause.scopeLabel && <span className="pi-pinned-chip-scope">{clause.scopeLabel}</span>}
                <button
                  type="button"
                  className="pi-pinned-chip-remove"
                  aria-label={`移除条件 ${clause.attrLabel}`}
                  onClick={() => {
                    setPinnedAttrFilters((prev) => prev.filter((f) => f.id !== clause.id));
                    setPage(1);
                  }}
                >
                  <X size={11} aria-hidden="true" />
                </button>
              </span>
            ))}
          </div>
        </div>
      )}

      {/* Main Master-Detail Split Workbench */}
      <div className={`pi-parsed-workbench ${listCollapsed ? "is-list-collapsed" : ""}`}>
        {/* Left High-Density Item List */}
        {!listCollapsed && (
          <aside className="pi-parsed-list-pane" aria-label="解析商品列表">
            <header className="pi-list-pane-head">
              <div className="pi-list-pane-left">
                <div className="pi-list-mode-switch" role="group" aria-label="列表视图模式" data-testid="pi-list-same-style-switch">
                  <button
                    type="button"
                    className={`pi-list-mode-btn ${!onlySameStyle && !sameStyleOf ? "is-active" : ""}`}
                    aria-pressed={!onlySameStyle && !sameStyleOf}
                    onClick={() => {
                      setOnlySameStyle(false);
                      setSameStyleOf(null);
                      setSameStyleMeta(null);
                      setPage(1);
                    }}
                  >
                    全部
                  </button>
                  <button
                    type="button"
                    className={`pi-list-mode-btn ${onlySameStyle || Boolean(sameStyleOf) ? "is-active" : ""}`}
                    data-testid="pi-list-same-style-tab"
                    aria-pressed={onlySameStyle || Boolean(sameStyleOf)}
                    onClick={() => {
                      setSameStyleOf(null);
                      setSameStyleMeta(null);
                      setOnlySameStyle(true);
                      setPage(1);
                    }}
                  >
                    <Layers size={11} aria-hidden="true" />
                    <span>同款</span>
                    {typeof facets?.totals?.sameStyleGroupCount === "number" && facets.totals.sameStyleGroupCount > 0 && (
                      <span className="pi-list-mode-cnt tabular-nums">{formatCount(facets.totals.sameStyleGroupCount)}</span>
                    )}
                  </button>
                </div>
                <div className="pi-list-pane-count tabular-nums">
                  <span>{formatCount(totalItems)} 条</span>
                  {listLoading && <Loader2 size={12} className="desktop-studio-spin" aria-hidden="true" />}
                </div>
              </div>
            </header>

            {sameStyleOf && sameStyleMeta && (
              <div className="pi-same-drill-banner" data-testid="pi-same-style-drill-banner">
                <div className="pi-same-drill-top">
                  <button
                    type="button"
                    className="pi-same-drill-back"
                    data-testid="pi-same-style-back-btn"
                    onClick={handleExitSameStyleDrill}
                  >
                    <ArrowLeft size={12} aria-hidden="true" />
                    <span>返回列表</span>
                  </button>
                  <span className="pi-same-drill-cnt tabular-nums">同款 {sameStyleMeta.groupSize} 件</span>
                </div>
                {sameStyleMeta.attributes.length > 0 && (
                  <div className="pi-same-drill-attrs" title="以下全部标准属性值完全一致">
                    {sameStyleMeta.attributes.map((a) => (
                      <span key={a.code} className="pi-same-drill-chip">
                        {a.value}
                      </span>
                    ))}
                    {sameStyleMeta.attributes.length > 6 && (
                      <span className="pi-same-drill-more tabular-nums">
                        +{sameStyleMeta.attributes.length - 6}
                      </span>
                    )}
                  </div>
                )}
              </div>
            )}

            <div
              className="pi-list-scroll"
              role="listbox"
              aria-label="解析商品列表"
              data-testid="pi-parsed-items-list"
            >
              {!listLoading && items.length === 0 ? (
                <div className="pi-parsed-empty">
                  <p>{onlySameStyle ? "暂无标准属性完全一致的同款商品" : "暂无匹配商品"}</p>
                  {hasActiveFilters && (
                    <button type="button" className="pi-filter-reset-btn" onClick={handleResetFilters}>
                      <RotateCcw size={12} aria-hidden="true" />
                      <span>清空筛选</span>
                    </button>
                  )}
                </div>
              ) : (
                items.map((item, idx) => {
                  const isSelected = item.id === selectedItemId;
                  const isFailed = item.status === "failed";
                  const hasVisualAdopted = item.visualSummary.acceptedSlots.length > 0 || item.stats.imageFilledCount > 0;
                  const hasVisualAbstainedOnly =
                    !hasVisualAdopted && item.visualSummary.abstainedSlots.length > 0;
                  const sameCount = item.sameStyleCount ?? 0;
                  const prevItem = idx > 0 ? items[idx - 1] : null;
                  const showClusterHeader =
                    onlySameStyle &&
                    !sameStyleOf &&
                    Boolean(item.sameStyleKey) &&
                    item.sameStyleKey !== prevItem?.sameStyleKey;
                  const clusterLabel = [
                    item.routedCategory && item.routedCategory !== "FAILED" ? item.routedCategory : "",
                    ...item.coreAttributes.slice(0, 3).map((a) => a.canonicalValue),
                  ]
                    .filter(Boolean)
                    .join(" · ");

                  return (
                    <Fragment key={item.id}>
                      {showClusterHeader && (
                        <div className="pi-same-cluster-head" data-testid={`pi-same-cluster-${item.sameStyleKey}`}>
                          <span className="pi-same-cluster-title" title={clusterLabel}>
                            {clusterLabel || "同款分组"}
                          </span>
                          <button
                            type="button"
                            className="pi-same-cluster-btn tabular-nums"
                            onClick={() => handleOpenSameStyleFor(item.id)}
                          >
                            {sameCount} 件同款
                          </button>
                        </div>
                      )}
                      <button
                        ref={(el) => {
                          if (el) rowRefs.current.set(item.id, el);
                          else rowRefs.current.delete(item.id);
                        }}
                        type="button"
                        role="option"
                        aria-selected={isSelected}
                        className={`pi-item-row ${isSelected ? "is-selected" : ""} ${isFailed ? "is-failed" : ""}`}
                        data-testid={`pi-parsed-item-row-${item.id}`}
                        data-item-id={item.id}
                        onClick={() => setSelectedItemId(item.id)}
                      >
                        <ItemThumb url={item.thumbnailUrl} imageCount={item.imageCount} />
                        <div className="pi-item-row-main">
                          <div className="pi-item-row-top">
                            <span className="pi-item-title" title={item.title}>
                              {item.title}
                            </span>
                            {isFailed ? (
                              <span className="pi-chip-mini is-danger">失败</span>
                            ) : item.v3Summary ? (
                              item.v3Summary.reviewStatus === "auto_approved" ? (
                                <span className="pi-chip-mini is-ok">自动通过</span>
                              ) : item.v3Summary.reviewStatus === "human_approved" ? (
                                <span className="pi-chip-mini is-ok">已审</span>
                              ) : item.v3Summary.reviewStatus === "flagged_wrong_photo" ? (
                                <span className="pi-chip-mini is-danger">错图</span>
                              ) : item.v3Summary.reviewStatus === "flagged_wrong_code" ? (
                                <span className="pi-chip-mini is-danger">错货号</span>
                              ) : (
                                <span className={`pi-chip-mini ${item.v3Summary.redCount > 0 || item.v3Summary.photoMatch !== "match" ? "is-danger" : "is-warn"} tabular-nums`}>
                                  待审{item.v3Summary.redCount + item.v3Summary.yellowCount > 0 ? ` ${item.v3Summary.redCount + item.v3Summary.yellowCount}` : ""}
                                </span>
                              )
                            ) : (item.stats.conflictCount ?? 0) > 0 ? (
                              <span className="pi-chip-mini is-danger tabular-nums">冲突 {item.stats.conflictCount}</span>
                            ) : item.stats.oovCount > 0 ? (
                              <span className="pi-chip-mini is-warn tabular-nums">待审 {item.stats.oovCount}</span>
                            ) : hasVisualAdopted ? (
                              <span className="pi-chip-mini is-visual">看图</span>
                            ) : hasVisualAbstainedOnly ? (
                              <span className="pi-chip-mini is-warn">弃权</span>
                            ) : null}
                          </div>

                          <div className="pi-item-row-chips">
                            {sameCount >= 2 && !sameStyleOf && (
                              <span
                                role="button"
                                tabIndex={0}
                                className="pi-same-style-pill tabular-nums"
                                data-testid={`pi-same-style-pill-${item.id}`}
                                title="点击仅看所有属性标准值完全一致的同款商品"
                                onClick={(e) => {
                                  e.stopPropagation();
                                  handleOpenSameStyleFor(item.id);
                                }}
                                onKeyDown={(e) => {
                                  if (e.key === "Enter" || e.key === " ") {
                                    e.preventDefault();
                                    e.stopPropagation();
                                    handleOpenSameStyleFor(item.id);
                                  }
                                }}
                              >
                                <Layers size={9} aria-hidden="true" />
                                <span>同款 {sameCount}</span>
                              </span>
                            )}
                            {sameStyleOf && item.sourceDataset && (
                              <span className="pi-item-ds-pill">{formatDatasetLabel(item.sourceDataset)}</span>
                            )}
                            {item.routedCategory && item.routedCategory !== "FAILED" && !sameStyleOf && (
                              <span className="pi-item-cat-pill">{item.routedCategory}</span>
                            )}
                            {item.coreAttributes.map((attr) => (
                              <span
                                key={attr.code}
                                className={`pi-item-attr-chip ${attr.source === "image" ? "is-visual" : ""} ${attr.rewritten ? "is-rewritten" : ""} ${attr.isPendingOov ? "is-oov" : ""}`}
                                title={`${attr.label}: ${attr.canonicalValue}${attr.rewritten ? ` (原词: ${attr.rawValue})` : attr.isPendingOov ? " (待审)" : ""}`}
                              >
                                {attr.source === "image" && <Scan size={10} aria-hidden="true" />}
                                <span>{attr.canonicalValue}</span>
                              </span>
                            ))}
                          </div>
                        </div>
                      </button>
                    </Fragment>
                  );
                })
              )}
            </div>

            {totalItems > PAGE_SIZE && (
              <footer className="pi-list-pager">
                <button
                  type="button"
                  className="pi-pager-btn"
                  aria-label="上一页"
                  disabled={page <= 1 || listLoading}
                  onClick={() => setPage((p) => Math.max(1, p - 1))}
                >
                  <ChevronLeft size={14} aria-hidden="true" />
                </button>
                <span className="pi-pager-info tabular-nums">
                  {page} / {totalPages} 页
                </span>
                <button
                  type="button"
                  className="pi-pager-btn"
                  aria-label="下一页"
                  disabled={page >= totalPages || listLoading}
                  onClick={() => setPage((p) => Math.min(totalPages, p + 1))}
                >
                  <ChevronRight size={14} aria-hidden="true" />
                </button>
              </footer>
            )}
          </aside>
        )}

        {/* Right Single-Item Immersive Workbench */}
        <main className="pi-parsed-detail-pane" data-testid="pi-parsed-detail-pane" aria-label="单商品解析工作台">
          {!selectedItemId && !listLoading ? (
            <div className="pi-parsed-empty-detail">
              <p>选择左侧商品查看完整解析链路</p>
            </div>
          ) : detailError ? (
            <div className="pi-parsed-empty-detail is-error">
              <AlertTriangle size={18} aria-hidden="true" />
              <p>{detailError}</p>
            </div>
          ) : !detail ? (
            <div className="pi-parsed-empty-detail">
              <Loader2 size={18} className="desktop-studio-spin" aria-hidden="true" />
              <span>加载商品解析详情...</span>
            </div>
          ) : detail.v3Audit ? (
            <ProductIntelV3AuditPane
              detail={detail}
              detailLoading={detailLoading}
              listCollapsed={listCollapsed}
              sameStyleOf={sameStyleOf}
              onToggleListCollapsed={() => setListCollapsed((v) => !v)}
              onOpenSameStyle={handleOpenSameStyleFor}
              onReviewed={handleV3Reviewed}
              onCopy={onCopy}
              onNotice={onNotice}
            />
          ) : (
            <div className={`pi-detail-scroll ${detailLoading ? "is-refreshing" : ""}`}>
              {/* Item Title Header */}
              <header className="pi-detail-header">
                <div className="pi-detail-header-left">
                  <button
                    type="button"
                    className="pi-collapse-list-btn"
                    aria-label={listCollapsed ? "展开商品列表" : "收起商品列表"}
                    title={listCollapsed ? "展开商品列表" : "收起商品列表"}
                    onClick={() => setListCollapsed((v) => !v)}
                  >
                    {listCollapsed ? <PanelLeftOpen size={15} aria-hidden="true" /> : <PanelLeftClose size={15} aria-hidden="true" />}
                  </button>
                  <div className="pi-detail-title-group">
                    <div className="pi-detail-title-line">
                      <h3 className="pi-detail-title" data-testid="pi-detail-title">
                        {detail.title}
                      </h3>
                      {detail.routedCategory && detail.routedCategory !== "FAILED" && (
                        <span className="pi-detail-cat-badge">{detail.routedCategory}</span>
                      )}
                      {detail.status === "failed" && <span className="pi-chip-mini is-danger">失败</span>}
                      {(detail.sameStyleCount ?? 0) >= 2 && sameStyleOf !== detail.id && (
                        <button
                          type="button"
                          className="pi-detail-same-btn tabular-nums"
                          data-testid="pi-detail-same-style-btn"
                          onClick={() => handleOpenSameStyleFor(detail.id)}
                        >
                          <Layers size={11} aria-hidden="true" />
                          <span>同款 {detail.sameStyleCount}</span>
                        </button>
                      )}
                      {detailLoading && <Loader2 size={12} className="desktop-studio-spin" aria-hidden="true" />}
                    </div>
                  </div>
                </div>
              </header>

              {detail.status === "failed" && detail.errorMessage && (
                <div className="pi-detail-error-banner" role="alert">
                  <AlertTriangle size={14} aria-hidden="true" />
                  <span>{detail.errorMessage}</span>
                </div>
              )}

              {detail.singlePassAudit && detail.singlePassAudit.conflicts.length > 0 && (
                <div className="pi-spv-conflicts-bar" data-testid="pi-spv-conflicts" role="status">
                  {detail.singlePassAudit.conflicts.map((cf, cIdx) => (
                    <div key={`${cf.attr}-${cIdx}`} className="pi-spv-conflict-row">
                      <AlertTriangle size={13} aria-hidden="true" className="pi-spv-conflict-icon" />
                      <span className="pi-spv-conflict-attr">{cf.attrLabel || cf.attr}</span>
                      <span className="pi-spv-conflict-body">
                        文本「{cf.text || "-"}」 / 实图「{cf.image || "-"}」
                        {cf.rec ? ` → ${cf.rec}` : ""}
                      </span>
                    </div>
                  ))}
                </div>
              )}

              {/* Zone 1: Side-by-Side Original Evidence (Photo + Original Input Text) vs Standard Attribute Matrix */}
              <div className="pi-detail-overview-grid">
                <div className="pi-detail-evidence-col">
                  <ProductIntelVisualCanvas
                    itemId={detail.id}
                    title={detail.title}
                    images={detail.images}
                    routeMethod={detail.routeMethod}
                    visualCanvas={detail.visualCanvas}
                    selectedAttrCode={selectedAttr?.code ?? null}
                    hoveredAttrCode={hoveredAttrCode}
                    onSelectAttr={handleSelectAttrFromCanvasOrMatrix}
                    onHoverAttr={setHoveredAttrCode}
                  />

                  <ProductIntelSourceCompare
                    itemId={detail.id}
                    sourceDataset={detail.sourceDataset}
                    sourceRecordId={detail.sourceRecordId}
                    images={detail.images}
                    boundFields={detail.boundFields}
                    inputText={detail.inputText}
                    attributeMatrix={detail.attributeMatrix}
                    selectedAttrCode={selectedAttr?.code ?? null}
                    hoveredAttrCode={hoveredAttrCode}
                    onSelectAttr={handleSelectAttrFromCanvasOrMatrix}
                    onHoverAttr={setHoveredAttrCode}
                    onCopy={onCopy}
                  />
                </div>

                <section
                  className="pi-attr-matrix-card"
                  data-testid="pi-attr-matrix"
                  aria-label="属性结果"
                >
                  <header className="pi-matrix-head">
                    <div className="pi-matrix-head-left">
                      <span className="pi-matrix-title">属性结果</span>
                    </div>
                    {detail.singlePassAudit && detail.singlePassAudit.knowledgeHints.length > 0 && (
                    <div className="pi-spv-hints-strip" data-testid="pi-spv-hints">
                      <span className="pi-spv-hints-label">参考推测</span>
                      <div className="pi-spv-hints-chips">
                        {detail.singlePassAudit.knowledgeHints.map((h, hIdx) => (
                          <span key={`${h.attr}-${hIdx}`} className="pi-spv-hint-chip" title={h.reason || h.value}>
                            <span className="pi-spv-hint-attr">{h.attrLabel || h.attr}</span>
                            <span>{h.value}</span>
                          </span>
                        ))}
                      </div>
                    </div>
                  )}

                  {emptyRowCount > 0 && (
                      <div className="pi-matrix-mode-toggle" role="group" aria-label="属性显示范围">
                        <button
                          type="button"
                          className={!showAllAttrs ? "is-active" : ""}
                          aria-pressed={!showAllAttrs}
                          onClick={() => setShowAllAttrs(false)}
                        >
                          已检出
                        </button>
                        <button
                          type="button"
                          className={showAllAttrs ? "is-active" : ""}
                          aria-pressed={showAllAttrs}
                          onClick={() => setShowAllAttrs(true)}
                        >
                          全部
                        </button>
                      </div>
                    )}
                  </header>

                  <div className="pi-matrix-list" role="listbox" aria-label="商品属性列表">
                    {displayedMatrixRows.map((row, idx) => {
                      const isSelected = selectedAttr?.code === row.code;
                      const isHovered = hoveredAttrCode === row.code;
                      const visAbstained = isRowVisualAbstained(row);
                      const visSlot = visualSlotByCode.get(row.code) ?? null;
                      const isMissingMuted = !isRowActionable(row);
                      const showMissingDivider =
                        showAllAttrs &&
                        isMissingMuted &&
                        actionableRows.length > 0 &&
                        idx === actionableRows.length;
                      return (
                        <div key={row.code} className="pi-matrix-row-slot">
                          {showMissingDivider && (
                            <div className="pi-matrix-missing-divider" role="separator">
                              <span>未检出</span>
                            </div>
                          )}
                          <button
                            type="button"
                            role="option"
                            aria-selected={isSelected}
                            className={`pi-matrix-row ${isSelected ? "is-selected" : ""} ${isHovered ? "is-hovered" : ""} is-status-${row.finalStatus} ${visAbstained ? "is-vis-abstained" : ""} ${isMissingMuted ? "is-missing-muted" : ""}`}
                            data-testid={`pi-matrix-row-${row.code}`}
                            data-attr-code={row.code}
                            data-rewritten={row.isRewritten ? "true" : "false"}
                            data-status={row.finalStatus}
                            onMouseEnter={() => setHoveredAttrCode(row.code)}
                            onMouseLeave={() => setHoveredAttrCode(null)}
                            onClick={() => handleSelectAttrFromCanvasOrMatrix(row.code)}
                          >
                            <div className="pi-matrix-col-name" title={`${row.label} (${row.code})`}>
                              <span className="pi-matrix-label">{row.label}</span>
                            </div>

                            <div className="pi-matrix-col-val">
                              {row.isRewritten && row.rawValue && row.canonicalValue ? (
                                <div className="pi-matrix-rewrite">
                                  <span className="pi-diff-from">{row.rawValue}</span>
                                  <ArrowRight size={11} aria-hidden="true" className="pi-diff-arrow" />
                                  <strong className="pi-diff-to">{row.canonicalValue}</strong>
                                </div>
                              ) : row.finalStatus === "pending_oov" ? (
                                <div className="pi-matrix-oov-wrap">
                                  <span className="pi-matrix-oov-val">{row.displayValue}</span>
                                </div>
                              ) : visAbstained ? (
                                <div className="pi-matrix-abstain-wrap">
                                  <span className="pi-matrix-reason">
                                    {visSlot?.reasonLabel || row.decisionPath.extractNode.summary}
                                  </span>
                                </div>
                              ) : row.finalStatus === "ok" && row.displayValue ? (
                                <strong className="pi-matrix-val">{row.displayValue}</strong>
                              ) : row.finalStatus === "unverifiable" ? (
                                <span className="pi-matrix-reason">多源冲突存疑</span>
                              ) : row.finalStatus === "failed" ? (
                                <span className="pi-matrix-reason is-danger">路由失败</span>
                              ) : (
                                <span className="pi-matrix-empty">未检出</span>
                              )}
                            </div>

                            <div className="pi-matrix-col-tags">
                              {row.isRewritten && <span className="pi-chip-mini is-rewrite">已转写</span>}
                              {row.finalStatus === "pending_oov" && (
                                <span className="pi-chip-mini is-warn">待审核</span>
                              )}
                              {visAbstained && <span className="pi-chip-mini is-warn">看图未用</span>}
                              {row.finalStatus === "ok" && row.source === "conflict" && (
                                <span className="pi-chip-mini is-danger">冲突</span>
                              )}
                              {row.finalStatus === "ok" && row.source === "image" && (
                                <span className="pi-chip-mini is-visual">
                                  <Scan size={10} aria-hidden="true" />
                                  <span>看图</span>
                                </span>
                              )}
                              {row.finalStatus === "ok" && row.source !== "image" && row.source !== "conflict" && !row.isRewritten && (
                                <span className="pi-matrix-source-quiet">
                                  {row.source === "structured"
                                    ? "源表"
                                    : row.source === "text_and_image"
                                      ? "图文"
                                      : row.source === "derived"
                                        ? "推算"
                                        : row.source === "route"
                                          ? "品类"
                                          : "正文"}
                                </span>
                              )}
                            </div>
                          </button>
                        </div>
                      );
                    })}
                  </div>

                  {detail.singlePassAudit && detail.singlePassAudit.knowledgeHints.length > 0 && (
                    <div className="pi-spv-hints-strip" data-testid="pi-spv-hints">
                      <span className="pi-spv-hints-label">参考推测</span>
                      <div className="pi-spv-hints-chips">
                        {detail.singlePassAudit.knowledgeHints.map((h, hIdx) => (
                          <span key={`${h.attr}-${hIdx}`} className="pi-spv-hint-chip" title={h.reason || h.value}>
                            <span className="pi-spv-hint-attr">{h.attrLabel || h.attr}</span>
                            <span>{h.value}</span>
                          </span>
                        ))}
                      </div>
                    </div>
                  )}

                  {emptyRowCount > 0 && (
                    <footer className="pi-matrix-footer">
                      <button
                        type="button"
                        className="pi-matrix-expand-btn"
                        onClick={() => setShowAllAttrs((v) => !v)}
                      >
                        {showAllAttrs ? "收起" : "展开未检出"}
                      </button>
                    </footer>
                  )}
                </section>
              </div>

              {/* Zone 2: Animated Attribute Generation Journey Rail */}
              <ProductIntelDecisionPath
                itemId={detail.id}
                attr={selectedAttr}
                visualSlot={selectedAttr ? (visualSlotByCode.get(selectedAttr.code) ?? null) : null}
                boundFields={detail.boundFields}
                copiedKey={copiedKey}
                onCopy={onCopy}
                onHoverAttr={setHoveredAttrCode}
                onOpenInGroups={onOpenInGroups}
              />
            </div>
          )}
        </main>
      </div>
    </div>
  );
}
