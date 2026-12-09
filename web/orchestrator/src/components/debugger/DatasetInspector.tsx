import { StudioButton } from "@/components/ui/StudioButton";
import { Input, Modal, Table } from "@arco-design/web-react";
import { StudioSelect as Select } from "@/components/ui/StudioSelect";
import { useMemo, useRef, useState, type KeyboardEvent, type MouseEvent } from "react";
import { Download, LocateFixed, Search } from "lucide-react";
import { Disclosure } from "@/components/ui/Disclosure";
import { StudioPagination } from "@/components/ui/StudioPagination";
import { JsonViewer } from "@/components/ui/JsonViewer";
import { useI18n, t, tc } from "@/i18n";
import type { StepTrace } from "@/protocol/types";

const PAGE_SIZE = 25;

function rowObject(row: unknown): Record<string, unknown> | null {
  return row != null && typeof row === "object" && !Array.isArray(row) ? row as Record<string, unknown> : null;
}

function blank(value: unknown): boolean {
  const object = rowObject(value);
  return value == null || (typeof value === "string" && !value.trim()) || (Array.isArray(value) && !value.length)
    || (object !== null && Object.keys(object).length === 0);
}

function keyFor(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(keyFor).join(",")}]`;
  const row = rowObject(value);
  if (row) return JSON.stringify(Object.keys(row).sort().map((key) => [key, keyFor(row[key])]));
  return JSON.stringify(typeof value === "string" ? value.trim() : value) ?? "";
}

function findRecordSource(name: string, rowIndex: number, row: unknown, traces: StepTrace[]): number {
  const emittedAt = traces.findIndex(({ nodeType, output }) => nodeType === "output.emit"
    && output?.datasetName === name && Number.isInteger(output.datasetStart)
    && rowIndex >= output.datasetStart && rowIndex < output.datasetStart + output.emittedCount);
  const emitTrace = traces[emittedAt];
  const signature = keyFor(row);
  let matching = -1;
  for (let i = emittedAt < 0 ? traces.length - 1 : emittedAt - 1; i >= 0; i--) {
    const trace = traces[i];
    if (trace.status !== "success" || !trace.nodeType?.startsWith("extract.")) continue;
    if (emitTrace?.iteration != null && trace.iteration !== emitTrace.iteration) continue;
    const values = Array.isArray(trace.output?.items) && typeof trace.output?.count === "number"
      ? trace.output.items : Array.isArray(trace.output) ? trace.output : [trace.output];
    if (!values.some((value: unknown) => keyFor(value) === signature)) continue;
    if (matching !== -1) return emittedAt;
    matching = i;
  }
  return matching >= 0 ? matching : emittedAt;
}

function displayValue(value: unknown): string {
  return value == null ? "—" : typeof value === "object" ? JSON.stringify(value) : String(value);
}

export function DatasetInspector({ name, rows, traces = [], onTrace, compact = false }: {
  name: string;
  rows: unknown[];
  traces?: StepTrace[];
  onTrace?: (index: number) => void;
  compact?: boolean;
}) {
  useI18n();
  const [filter, setFilter] = useState<"all" | "empty" | "duplicates">("all");
  const [duplicateKey, setDuplicateKey] = useState("");
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(0);
  const [selected, setSelected] = useState<number | null>(null);
  const rowTrigger = useRef<HTMLElement | null>(null);
  const columns = useMemo(() => [...new Set(rows.flatMap((row) => Object.keys(rowObject(row) ?? {})))], [rows]);
  const hasScalarRows = useMemo(() => !columns.length || rows.some((row) => !rowObject(row)), [columns, rows]);
  const examined = useMemo(() => {
    const signatures = rows.map((row) => {
      const value = duplicateKey ? rowObject(row)?.[duplicateKey] : row;
      return blank(value) ? null : keyFor(value);
    });
    const frequencies = new Map<string, number>();
    for (const signature of signatures) {
      if (signature !== null) frequencies.set(signature, (frequencies.get(signature) ?? 0) + 1);
    }
    return rows.map((row, index) => ({
      row, index, empty: columns.length && rowObject(row) ? columns.some((column) => blank(rowObject(row)?.[column])) : blank(row),
      duplicate: (frequencies.get(signatures[index] ?? "") ?? 0) > 1,
    }));
  }, [rows, columns, duplicateKey]);
  const filtered = useMemo(() => {
    const lower = query.trim().toLowerCase();
    return examined.filter(({ row, empty, duplicate }) => (filter === "all" || (filter === "empty" ? empty : duplicate))
      && (!lower || displayValue(row).toLowerCase().includes(lower)));
  }, [examined, filter, query]);
  const pageCount = Math.max(1, Math.ceil(filtered.length / PAGE_SIZE));
  const current = Math.min(page, pageCount - 1);
  const shown = filtered.slice(current * PAGE_SIZE, (current + 1) * PAGE_SIZE);
  const source = useMemo(() => selected === null ? -1 : findRecordSource(name, selected, rows[selected], traces), [name, selected, rows, traces]);
  const recordOpen = selected !== null && selected < rows.length;

  const openRecord = (index: number, trigger: HTMLElement) => {
    rowTrigger.current = trigger;
    setSelected(index);
  };

  const download = () => {
    const url = URL.createObjectURL(new Blob([JSON.stringify(rows, null, 2)], { type: "application/json" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = `${name}.json`;
    link.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  };

  return <section className="dataset-inspector space-y-2" aria-label={name}>
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h3 className="font-semibold text-slate-200">{t("{name} · {count} 条记录", { name, count: rows.length })}</h3>
      {!compact && <StudioButton type="button" className="studio-button" onClick={download}><Download size={13} /> {t("下载 JSON")}</StudioButton>}
    </div>
    {!compact && <div className="dataset-filters">
      <Input className="dataset-filter-input" prefix={<Search size={13} />} aria-label={t("搜索记录")} placeholder={t("搜索记录")} value={query}
        onChange={(value) => { setQuery(value); setPage(0); setSelected(null); }} />
      <Select className="dataset-filter-select" aria-label={t("记录筛选")} value={filter} onChange={(value) => {
        setFilter(value as typeof filter); setPage(0); setSelected(null);
      }} options={[
        { value: "all", label: t("全部记录") },
        { value: "empty", label: t("含空字段 · {count}", { count: examined.filter((item) => item.empty).length }) },
        { value: "duplicates", label: t("重复记录 · {count}", { count: examined.filter((item) => item.duplicate).length }) },
      ]} />
      {!!columns.length && <Select className="dataset-filter-select" aria-label={t("判重字段")} value={duplicateKey} onChange={(value) => {
        setDuplicateKey(value as string); setPage(0); setSelected(null);
      }} options={[{ value: "", label: t("按整条记录判重") }, ...columns.map((column) => ({ value: column, label: column }))]} />}
    </div>}
    {!!shown.length && compact && <div className="compact-records">
      {shown.map(({ index, row }) => (
        <Disclosure key={`${index}:${shown.length === 1}`} defaultOpen={shown.length === 1} label={t("第 {index} 条记录", { index: index + 1 })}>
          <dl>
            {Object.entries(rowObject(row) ?? { [t("值")]: row }).map(([key, value]) => (
              <div key={key}><dt>{key}</dt><dd>{displayValue(value)}</dd></div>
            ))}
          </dl>
        </Disclosure>
      ))}
    </div>}
    {!!shown.length && !compact && (
      <Table className="dataset-table" size="mini" rowKey="index" data={shown} pagination={false}
        rowClassName={(record) => `dataset-interactive-row${selected === record.index ? " dataset-row-selected" : ""}`}
        onRow={({ index }) => ({
          tabIndex: 0,
          "aria-haspopup": "dialog",
          "aria-label": t("查看第 {index} 条记录", { index: index + 1 }),
          onClick: (event: MouseEvent<HTMLTableRowElement>) => {
            if (!window.getSelection()?.toString()) openRecord(index, event.currentTarget);
          },
          onKeyDown: (event: KeyboardEvent<HTMLTableRowElement>) => {
            if (event.key !== "Enter" && event.key !== " ") return;
            event.preventDefault();
            openRecord(index, event.currentTarget);
          },
        })}
        columns={[
          { title: t("序号"), dataIndex: "index", width: 58,
            render: (_, { index }) => <span className="dataset-row-number">{index + 1}</span> },
          ...columns.map((column, index) => ({ title: column, dataIndex: `field-${index}`, ellipsis: true,
            render: (_: unknown, { row }: (typeof shown)[number]) => displayValue(rowObject(row)?.[column]) })),
          ...(hasScalarRows ? [{ title: t("值"), dataIndex: "row", ellipsis: true,
            render: (row: unknown) => rowObject(row) && columns.length ? "—" : displayValue(row) }] : []),
        ]} />
    )}
    {!shown.length && <p className="text-slate-400">{t("没有符合条件的记录。")}</p>}
    {recordOpen && <Modal visible title={t("第 {index} 条记录", { index: selected + 1 })} className="workbench-modal dataset-record-dialog"
      focusLock autoFocus unmountOnExit
      onCancel={() => {
        setSelected(null);
        requestAnimationFrame(() => rowTrigger.current?.focus());
      }}
      footer={onTrace && source >= 0 ? <StudioButton className="studio-button" onClick={() => {
        setSelected(null);
        onTrace(source);
      }}><LocateFixed size={14} /> {traces[source].nodeType === "output.emit" ? t("定位输出步骤") : t("定位提取步骤")}</StudioButton> : null}>
      <div className="dataset-record">
        <p>{name}</p>
        <JsonViewer data={rows[selected]} defaultExpandDepth={3} maxHeight="56vh" />
      </div>
    </Modal>}
    {pageCount > 1 && (
      <StudioPagination
        as="nav"
        compact
        className="dataset-pagination"
        ariaLabel={t("数据集分页")}
        page={current + 1}
        totalPages={pageCount}
        totalItems={filtered.length}
        itemUnit={tc("dataset", "条")}
        onPageChange={(nextPage) => {
          setPage(nextPage - 1);
          setSelected(null);
        }}
      />
    )}
  </section>;
}
