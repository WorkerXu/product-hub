import { Fragment, useEffect, useMemo, useState, type CSSProperties, type ReactNode } from "react";
import {
  Braces,
  Check,
  ChevronDown,
  ChevronRight,
  Copy,
  ListTree,
  Maximize2,
  Minimize2,
  Search,
  X,
} from "lucide-react";
import { useI18n, type TranslationParams } from "@/i18n";

export interface JsonViewerProps {
  data: unknown;
  defaultExpandDepth?: number;
  compact?: boolean;
  inline?: boolean;
  maxHeight?: number | string;
  showToolbar?: boolean;
  allowRawToggle?: boolean;
  className?: string;
  stringTruncateLength?: number;
  onCopy?: (text: string) => void;
}

type ExpandCommand = { gen: number; mode: "default" | "all" | "collapseChildren" };

const ARRAY_CHUNK_SIZE = 100;
const RAW_HIGHLIGHT_CHAR_LIMIT = 120_000;
const URL_REGEX = /^https?:\/\/\S+$/i;
const JSON_TOKEN_REGEX =
  /("(?:\\u[\da-fA-F]{4}|\\[^u]|[^\\"])*"(?:\s*:)?|\b(?:true|false|null)\b|-?\d+(?:\.\d*)?(?:[eE][+-]?\d+)?|[{}\[\],:])/g;

function isExpandableContainer(val: unknown): val is Record<string, unknown> | unknown[] {
  return typeof val === "object" && val !== null;
}

export function safeJsonStringify(value: unknown, space = 2): string {
  if (value === undefined) return "undefined";
  const seen = new WeakSet<object>();
  try {
    return JSON.stringify(
      value,
      (_key, entry) => {
        if (typeof entry === "bigint") return entry.toString();
        if (typeof entry === "object" && entry !== null) {
          if (seen.has(entry)) return "[Circular]";
          seen.add(entry);
        }
        return entry;
      },
      space,
    );
  } catch {
    return String(value);
  }
}

function summarizeRoot(data: unknown, t: (key: string, params?: TranslationParams) => string): string {
  if (Array.isArray(data)) return t("Array · {count} 项", { count: data.length });
  if (isExpandableContainer(data)) return t("Object · {count} 键", { count: Object.keys(data).length });
  if (data === null) return "Null";
  if (data === undefined) return "Undefined";
  if (typeof data === "string") return t("String · {count} 字符", { count: data.length });
  if (typeof data === "number") return "Number";
  if (typeof data === "boolean") return "Boolean";
  return typeof data;
}

function scalarSearchText(value: unknown): string {
  if (value === null) return "null";
  if (value === undefined) return "undefined";
  if (typeof value === "string") return value;
  if (typeof value === "number" || typeof value === "boolean" || typeof value === "bigint") {
    return String(value);
  }
  return "";
}

function valueOrSubtreeMatches(
  value: unknown,
  keyName: string | undefined,
  queryLower: string,
  visited = new WeakSet<object>(),
  depth = 0,
): boolean {
  if (!queryLower) return true;
  if (keyName !== undefined && keyName.toLowerCase().includes(queryLower)) return true;
  if (!isExpandableContainer(value)) {
    return scalarSearchText(value).toLowerCase().includes(queryLower);
  }
  if (visited.has(value) || depth > 24) return false;
  visited.add(value);
  if (Array.isArray(value)) {
    return value.some((item, index) =>
      valueOrSubtreeMatches(item, String(index), queryLower, visited, depth + 1),
    );
  }
  for (const [k, v] of Object.entries(value)) {
    if (valueOrSubtreeMatches(v, k, queryLower, visited, depth + 1)) return true;
  }
  return false;
}

function HighlightText({ text, queryLower }: { text: string; queryLower: string }) {
  if (!queryLower || !text) return <>{text}</>;
  const lower = text.toLowerCase();
  const parts: ReactNode[] = [];
  let pos = 0;
  let idx = lower.indexOf(queryLower, pos);
  if (idx === -1) return <>{text}</>;
  let seg = 0;
  while (idx !== -1 && seg < 64) {
    if (idx > pos) parts.push(text.slice(pos, idx));
    parts.push(
      <mark key={seg++} className="gf-json-match">
        {text.slice(idx, idx + queryLower.length)}
      </mark>,
    );
    pos = idx + queryLower.length;
    idx = lower.indexOf(queryLower, pos);
  }
  if (pos < text.length) parts.push(text.slice(pos));
  return <>{parts}</>;
}

function CollapsedSummaryPreview({ value }: { value: Record<string, unknown> | unknown[] }) {
  if (Array.isArray(value)) {
    if (value.length === 0) return null;
    const sample = value
      .slice(0, 3)
      .map((item) => {
        if (item === null) return "null";
        if (Array.isArray(item)) return `[${item.length}]`;
        if (typeof item === "object") return "{…}";
        if (typeof item === "string") return `"${item.length > 18 ? `${item.slice(0, 18)}…` : item}"`;
        return String(item);
      })
      .join(", ");
    return (
      <span className="gf-json-preview">
        {sample}
        {value.length > 3 ? ", …" : ""}
      </span>
    );
  }
  const keys = Object.keys(value);
  if (keys.length === 0) return null;
  const shown = keys.slice(0, 3).join(", ");
  return (
    <span className="gf-json-preview">
      {shown}
      {keys.length > 3 ? ", …" : ""}
    </span>
  );
}

function RawHighlightedJson({ rawText, queryLower }: { rawText: string; queryLower: string }) {
  const tokens = useMemo(() => {
    if (rawText.length > RAW_HIGHLIGHT_CHAR_LIMIT) return null;
    const out: Array<{ kind: string; text: string }> = [];
    let lastIndex = 0;
    JSON_TOKEN_REGEX.lastIndex = 0;
    let match: RegExpExecArray | null;
    while ((match = JSON_TOKEN_REGEX.exec(rawText)) !== null) {
      if (match.index > lastIndex) {
        out.push({ kind: "ws", text: rawText.slice(lastIndex, match.index) });
      }
      const token = match[0];
      let kind = "punct";
      if (token.startsWith('"')) {
        if (token.endsWith(":")) {
          const quoteEnd = token.lastIndexOf('"') + 1;
          out.push({ kind: "key", text: token.slice(0, quoteEnd) });
          out.push({ kind: "punct", text: token.slice(quoteEnd) });
          lastIndex = JSON_TOKEN_REGEX.lastIndex;
          continue;
        }
        kind = "string";
      } else if (token === "true" || token === "false") {
        kind = "boolean";
      } else if (token === "null") {
        kind = "null";
      } else if (token !== "{" && token !== "}" && token !== "[" && token !== "]" && token !== "," && token !== ":") {
        kind = "number";
      }
      out.push({ kind, text: token });
      lastIndex = JSON_TOKEN_REGEX.lastIndex;
    }
    if (lastIndex < rawText.length) {
      out.push({ kind: "ws", text: rawText.slice(lastIndex) });
    }
    return out;
  }, [rawText]);

  if (!tokens) {
    return <pre className="gf-json-raw">{rawText}</pre>;
  }

  return (
    <pre className="gf-json-raw">
      {tokens.map((tok, index) =>
        tok.kind === "ws" ? (
          <Fragment key={index}>{tok.text}</Fragment>
        ) : (
          <span key={index} className={`gf-json-${tok.kind}`}>
            {queryLower ? <HighlightText text={tok.text} queryLower={queryLower} /> : tok.text}
          </span>
        ),
      )}
    </pre>
  );
}

function JsonScalarValue({
  value,
  queryLower,
  truncateLength,
}: {
  value: unknown;
  queryLower: string;
  truncateLength: number;
}) {
  const { t } = useI18n();
  const [expandedText, setExpandedText] = useState(false);

  if (value === null) return <span className="gf-json-null"><HighlightText text="null" queryLower={queryLower} /></span>;
  if (value === undefined) return <span className="gf-json-null"><HighlightText text="undefined" queryLower={queryLower} /></span>;
  if (typeof value === "boolean") {
    return <span className="gf-json-boolean"><HighlightText text={String(value)} queryLower={queryLower} /></span>;
  }
  if (typeof value === "number" || typeof value === "bigint") {
    return <span className="gf-json-number"><HighlightText text={String(value)} queryLower={queryLower} /></span>;
  }
  if (typeof value === "string") {
    const isUrl = URL_REGEX.test(value);
    const shouldTruncate = value.length > truncateLength && !expandedText;
    const shown = shouldTruncate ? `${value.slice(0, truncateLength)}…` : value;
    return (
      <span className="gf-json-string-wrap">
        {isUrl ? (
          <a
            href={value}
            target="_blank"
            rel="noreferrer"
            className="gf-json-string gf-json-link"
            onClick={(e) => e.stopPropagation()}
          >
            "<HighlightText text={shown} queryLower={queryLower} />"
          </a>
        ) : (
          <span className="gf-json-string">
            "<HighlightText text={shown} queryLower={queryLower} />"
          </span>
        )}
        {value.length > truncateLength && (
          <button
            type="button"
            className="gf-json-more-text"
            onClick={(e) => {
              e.stopPropagation();
              setExpandedText((prev) => !prev);
            }}
          >
            {expandedText ? t("收起") : t("展开({count})", { count: value.length })}
          </button>
        )}
      </span>
    );
  }
  return <span className="gf-json-null">{String(value)}</span>;
}

function JsonTreeNode({
  propKey,
  isArrayIndex = false,
  value,
  depth,
  path,
  defaultExpandDepth,
  expandCmd,
  queryLower,
  forceShowChildren = false,
  truncateLength,
  onCopyValue,
  isLast = true,
}: {
  propKey?: string;
  isArrayIndex?: boolean;
  value: unknown;
  depth: number;
  path: string;
  defaultExpandDepth: number;
  expandCmd: ExpandCommand;
  queryLower: string;
  forceShowChildren?: boolean;
  truncateLength: number;
  onCopyValue: (val: unknown) => void;
  isLast?: boolean;
}) {
  const { t } = useI18n();
  const expandable = isExpandableContainer(value);
  const [open, setOpen] = useState<boolean>(() => depth < defaultExpandDepth);
  const [arrayLimit, setArrayLimit] = useState(ARRAY_CHUNK_SIZE);
  const [copiedHere, setCopiedHere] = useState(false);

  useEffect(() => {
    if (expandCmd.gen === 0) return;
    if (expandCmd.mode === "all") setOpen(true);
    else if (expandCmd.mode === "collapseChildren") setOpen(depth === 0);
    else setOpen(depth < defaultExpandDepth);
  }, [expandCmd.gen, expandCmd.mode, depth, defaultExpandDepth]);

  useEffect(() => {
    setArrayLimit(ARRAY_CHUNK_SIZE);
  }, [value]);

  const ownKeyMatched = Boolean(
    queryLower && propKey !== undefined && propKey.toLowerCase().includes(queryLower),
  );
  const effectiveForceShow = forceShowChildren || ownKeyMatched;

  const isExpanded = expandable && (queryLower ? true : open);

  const isArray = Array.isArray(value);
  const entries = useMemo<Array<{ k: string; v: unknown }>>(() => {
    if (!expandable) return [];
    return isArray
      ? value.map((item, idx) => ({ k: String(idx), v: item }))
      : Object.entries(value).map(([k, v]) => ({ k, v }));
  }, [expandable, isArray, value]);

  const filteredEntries = useMemo(() => {
    if (!queryLower || effectiveForceShow) return entries;
    return entries.filter((entry) => valueOrSubtreeMatches(entry.v, entry.k, queryLower));
  }, [entries, queryLower, effectiveForceShow]);

  const handleCopyNode = (e: React.MouseEvent) => {
    e.stopPropagation();
    onCopyValue(value);
    setCopiedHere(true);
    window.setTimeout(() => setCopiedHere(false), 1200);
  };

  if (!expandable) {
    return (
      <div className="gf-json-row gf-json-leaf" role="treeitem">
        <span className="gf-json-caret-placeholder" aria-hidden="true" />
        {propKey !== undefined && (
          <>
            <span className={isArrayIndex ? "gf-json-index" : "gf-json-key"}>
              {isArrayIndex ? (
                propKey
              ) : (
                <>
                  "<HighlightText text={propKey} queryLower={queryLower} />"
                </>
              )}
            </span>
            <span className="gf-json-punct">: </span>
          </>
        )}
        <JsonScalarValue value={value} queryLower={queryLower} truncateLength={truncateLength} />
        {!isLast && <span className="gf-json-punct">,</span>}
        <button
          type="button"
          className={`gf-json-row-copy ${copiedHere ? "is-copied" : ""}`}
          title={t("复制值 ({path})", { path })}
          aria-label={t("复制 {path}", { path })}
          onClick={handleCopyNode}
        >
          {copiedHere ? <Check size={11} /> : <Copy size={11} />}
        </button>
      </div>
    );
  }

  const openBracket = isArray ? "[" : "{";
  const closeBracket = isArray ? "]" : "}";
  const isEmpty = entries.length === 0;
  const visibleEntries = isArray && !queryLower ? filteredEntries.slice(0, arrayLimit) : filteredEntries;
  const remainingCount = isArray && !queryLower ? Math.max(0, filteredEntries.length - visibleEntries.length) : 0;

  return (
    <div className="gf-json-node" role="treeitem" aria-expanded={!isEmpty ? isExpanded : undefined}>
      <div
        className={`gf-json-row ${!isEmpty ? "is-expandable" : ""}`}
        onClick={() => {
          if (!isEmpty) setOpen((prev) => !prev);
        }}
      >
        {isEmpty ? (
          <span className="gf-json-caret-placeholder" aria-hidden="true" />
        ) : (
          <button
            type="button"
            className="gf-json-caret"
            aria-label={isExpanded ? t("折叠") : t("展开")}
            onClick={(e) => {
              e.stopPropagation();
              setOpen((prev) => !prev);
            }}
          >
            {isExpanded ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
          </button>
        )}
        {propKey !== undefined && (
          <>
            <span className={isArrayIndex ? "gf-json-index" : "gf-json-key"}>
              {isArrayIndex ? (
                propKey
              ) : (
                <>
                  "<HighlightText text={propKey} queryLower={queryLower} />"
                </>
              )}
            </span>
            <span className="gf-json-punct">: </span>
          </>
        )}
        <span className="gf-json-punct">{openBracket}</span>
        {isEmpty ? (
          <>
            <span className="gf-json-punct">{closeBracket}</span>
            {!isLast && <span className="gf-json-punct">,</span>}
          </>
        ) : !isExpanded ? (
          <>
            <span className="gf-json-meta">
              {isArray ? ` ${t("{count} 项", { count: entries.length })} ` : ` ${t("{count} 键", { count: entries.length })} `}
            </span>
            <CollapsedSummaryPreview value={value} />
            <span className="gf-json-punct">{closeBracket}</span>
            {!isLast && <span className="gf-json-punct">,</span>}
          </>
        ) : (
          <span className="gf-json-meta gf-json-inline-count">
            {isArray ? ` // ${t("{count} 项", { count: entries.length })}` : ` // ${t("{count} 键", { count: entries.length })}`}
          </span>
        )}
        <button
          type="button"
          className={`gf-json-row-copy ${copiedHere ? "is-copied" : ""}`}
          title={t("复制此节点 ({path})", { path })}
          aria-label={t("复制 {path}", { path })}
          onClick={handleCopyNode}
        >
          {copiedHere ? <Check size={11} /> : <Copy size={11} />}
        </button>
      </div>

      {!isEmpty && isExpanded && (
        <>
          <div className="gf-json-children" role="group">
            {visibleEntries.map((entry, idx) => {
              const childPath = isArray ? `${path}[${entry.k}]` : `${path}.${entry.k}`;
              return (
                <JsonTreeNode
                  key={entry.k}
                  propKey={entry.k}
                  isArrayIndex={isArray}
                  value={entry.v}
                  depth={depth + 1}
                  path={childPath}
                  defaultExpandDepth={defaultExpandDepth}
                  expandCmd={expandCmd}
                  queryLower={queryLower}
                  forceShowChildren={effectiveForceShow}
                  truncateLength={truncateLength}
                  onCopyValue={onCopyValue}
                  isLast={idx === filteredEntries.length - 1}
                />
              );
            })}
            {remainingCount > 0 && (
              <div className="gf-json-load-more-row">
                <button
                  type="button"
                  className="gf-json-load-more"
                  onClick={() => setArrayLimit((n) => n + ARRAY_CHUNK_SIZE)}
                >
                  {t("显示后续 {next} 项（剩余 {remaining} 项）", {
                    next: Math.min(remainingCount, ARRAY_CHUNK_SIZE),
                    remaining: remainingCount,
                  })}
                </button>
              </div>
            )}
          </div>
          <div className="gf-json-row gf-json-closing">
            <span className="gf-json-caret-placeholder" aria-hidden="true" />
            <span className="gf-json-punct">
              {closeBracket}
              {!isLast ? "," : ""}
            </span>
          </div>
        </>
      )}
    </div>
  );
}

export function JsonViewer({
  data,
  defaultExpandDepth = 2,
  compact = false,
  inline = false,
  maxHeight,
  showToolbar,
  allowRawToggle = true,
  className = "",
  stringTruncateLength = 180,
  onCopy,
}: JsonViewerProps) {
  const { t, locale } = useI18n();
  const [viewMode, setViewMode] = useState<"tree" | "raw">("tree");
  const [searchOpen, setSearchOpen] = useState(false);
  const [searchText, setSearchText] = useState("");
  const [copiedAll, setCopiedAll] = useState(false);
  const [expandCmd, setExpandCmd] = useState<ExpandCommand>({ gen: 0, mode: "default" });

  const effectiveShowToolbar = showToolbar ?? !inline;
  const expandable = isExpandableContainer(data);
  const queryLower = searchText.trim().toLowerCase();

  const rawText = useMemo(() => safeJsonStringify(data, 2), [data]);
  const rootLabel = useMemo(() => summarizeRoot(data, t), [data, t, locale]);

  const noSearchMatches = useMemo(() => {
    if (!queryLower) return false;
    return !valueOrSubtreeMatches(data, undefined, queryLower);
  }, [data, queryLower]);

  const copyText = (val: unknown) => {
    const text = typeof val === "string" ? val : safeJsonStringify(val, 2);
    void navigator.clipboard?.writeText(text);
    onCopy?.(text);
  };

  const handleCopyAll = () => {
    void navigator.clipboard?.writeText(rawText);
    setCopiedAll(true);
    window.setTimeout(() => setCopiedAll(false), 1400);
    onCopy?.(rawText);
  };

  const bodyStyle: CSSProperties | undefined = maxHeight !== undefined ? { maxHeight } : undefined;

  return (
    <div
      className={[
        "gf-json-viewer",
        compact ? "is-compact" : "",
        inline ? "is-inline" : "",
        className,
      ]
        .filter(Boolean)
        .join(" ")}
    >
      {effectiveShowToolbar && (
        <div className="gf-json-toolbar">
          <div className="gf-json-toolbar-left">
            <span className="gf-json-badge">{rootLabel}</span>
            {expandable && (!compact || searchOpen || searchText) && (
              <div className="gf-json-search">
                <Search size={12} className="gf-json-search-icon" aria-hidden="true" />
                <input
                  type="text"
                  value={searchText}
                  onChange={(e) => setSearchText(e.target.value)}
                  placeholder={t("搜索键或值…")}
                  aria-label={t("搜索 JSON 键或值")}
                />
                {searchText && (
                  <button
                    type="button"
                    className="gf-json-search-clear"
                    aria-label={t("清空搜索")}
                    onClick={() => setSearchText("")}
                  >
                    <X size={11} />
                  </button>
                )}
              </div>
            )}
          </div>

          <div className="gf-json-toolbar-actions">
            {expandable && compact && !searchOpen && !searchText && (
              <button
                type="button"
                className="gf-json-tool-btn"
                title={t("搜索键或值")}
                aria-label={t("搜索 JSON")}
                onClick={() => setSearchOpen(true)}
              >
                <Search size={12} />
              </button>
            )}
            {expandable && viewMode === "tree" && (
              <>
                <button
                  type="button"
                  className="gf-json-tool-btn"
                  title={t("全部展开")}
                  aria-label={t("全部展开")}
                  onClick={() => setExpandCmd((prev) => ({ gen: prev.gen + 1, mode: "all" }))}
                >
                  <Maximize2 size={12} />
                </button>
                <button
                  type="button"
                  className="gf-json-tool-btn"
                  title={t("全部折叠")}
                  aria-label={t("全部折叠")}
                  onClick={() => setExpandCmd((prev) => ({ gen: prev.gen + 1, mode: "collapseChildren" }))}
                >
                  <Minimize2 size={12} />
                </button>
              </>
            )}
            {allowRawToggle && (
              <button
                type="button"
                className={`gf-json-tool-btn ${viewMode === "raw" ? "is-active" : ""}`}
                title={viewMode === "tree" ? t("切换源码 JSON") : t("切换树形视图")}
                aria-label={viewMode === "tree" ? t("切换源码 JSON") : t("切换树形视图")}
                onClick={() => setViewMode((m) => (m === "tree" ? "raw" : "tree"))}
              >
                {viewMode === "tree" ? <Braces size={12} /> : <ListTree size={12} />}
                <span>{viewMode === "tree" ? t("源码") : t("树形")}</span>
              </button>
            )}
            <button
              type="button"
              className={`gf-json-tool-btn ${copiedAll ? "is-active" : ""}`}
              title={t("复制完整 JSON")}
              aria-label={t("复制完整 JSON")}
              onClick={handleCopyAll}
            >
              {copiedAll ? <Check size={12} /> : <Copy size={12} />}
              {!compact && <span>{copiedAll ? t("已复制") : t("复制")}</span>}
            </button>
          </div>
        </div>
      )}

      {inline && (
        <button
          type="button"
          className={`gf-json-inline-copy ${copiedAll ? "is-copied" : ""}`}
          title={t("复制 JSON")}
          aria-label={t("复制 JSON")}
          onClick={handleCopyAll}
        >
          {copiedAll ? <Check size={11} /> : <Copy size={11} />}
        </button>
      )}

      <div className="gf-json-body" style={bodyStyle} role="tree">
        {viewMode === "raw" ? (
          <RawHighlightedJson rawText={rawText} queryLower={queryLower} />
        ) : noSearchMatches ? (
          <div className="gf-json-empty">{t("未找到包含“{query}”的字段或值", { query: searchText.trim() })}</div>
        ) : (
          <JsonTreeNode
            value={data}
            depth={0}
            path="$"
            defaultExpandDepth={defaultExpandDepth}
            expandCmd={expandCmd}
            queryLower={queryLower}
            truncateLength={stringTruncateLength}
            onCopyValue={copyText}
          />
        )}
      </div>
    </div>
  );
}
