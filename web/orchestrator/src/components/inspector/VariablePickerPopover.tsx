import { StudioButton } from "@/components/ui/StudioButton";
import React, { useId, useMemo, useState } from "react";
import { Blocks, Database, Link2, Repeat2, Search, Settings2, Shield, X } from "lucide-react";
import { useI18n } from "@/i18n";
import { DisclosureContent, DisclosureIndicator } from "@/components/ui/Disclosure";
import { ScopeGroup, ScopeTreeItem } from "@/engine/scopeAnalyzer";

interface Props {
  groups: ScopeGroup[];
  onSelectPath: (path: string, item: ScopeTreeItem) => void;
  onClose: () => void;
  filterCompatibleType?: "array" | "any";
}

function TreeItemRow({
  item,
  depth,
  onSelect,
}: {
  item: ScopeTreeItem;
  depth: number;
  onSelect: (path: string, item: ScopeTreeItem) => void;
}) {
  const { t } = useI18n();
  const [open, setOpen] = useState(depth < 1);
  const contentId = useId();
  const hasChildren = Boolean(item.children && item.children.length > 0);

  return (
    <div>
      <div
        className="variable-picker-row"
        style={{ paddingInlineStart: 6 + Math.min(depth, 4) * 9 }}
      >
          {hasChildren ? (
            <StudioButton
              type="button"
              onClick={() => setOpen(!open)}
              className="variable-disclosure"
              aria-label={open ? t("收起 {label}", { label: item.label }) : t("展开 {label}", { label: item.label })}
              aria-expanded={open} aria-controls={contentId}
            >
              <DisclosureIndicator />
            </StudioButton>
          ) : (
            <span aria-hidden="true" />
          )}
          <StudioButton className="variable-choice" onClick={() => onSelect(item.path, item)} title={item.path}>
            <span className="variable-name">{item.label}</span>
            {item.badge && <span className="variable-badge">{item.badge}</span>}
            {item.samplePreview && <span className="variable-sample">{item.samplePreview}</span>}
          </StudioButton>
      </div>

      {hasChildren && (
        <DisclosureContent open={open} id={contentId}>
          {item.children!.map((ch) => (
            <TreeItemRow key={ch.id} item={ch} depth={depth + 1} onSelect={onSelect} />
          ))}
        </DisclosureContent>
      )}
    </div>
  );
}

export function VariablePickerPopover({ groups, onSelectPath, onClose }: Props) {
  const { t } = useI18n();
  const [kw, setKw] = useState("");

  const filteredGroups = useMemo(() => {
    const q = kw.trim().toLowerCase();
    if (!q) return groups;

    const filterItems = (items: ScopeTreeItem[]): ScopeTreeItem[] => {
      const out: ScopeTreeItem[] = [];
      for (const it of items) {
        const sub = it.children ? filterItems(it.children) : [];
        const selfMatch =
          it.label.toLowerCase().includes(q) ||
          it.path.toLowerCase().includes(q) ||
          (it.samplePreview || "").toLowerCase().includes(q);
        if (selfMatch || sub.length > 0) {
          out.push({ ...it, children: sub.length > 0 ? sub : it.children });
        }
      }
      return out;
    };

    return groups
      .map((g) => ({ ...g, items: filterItems(g.items) }))
      .filter((g) => g.items.length > 0);
  }, [groups, kw]);

  return (
    <div className="variable-picker" onKeyDown={(event) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      onClose();
    }}>
      <div className="flex items-center justify-between gap-2 border-b border-slate-800 px-3 py-2 bg-slate-900/90">
        <div className="flex items-center gap-1.5 text-xs font-semibold text-blue-300">
          <Link2 className="h-3.5 w-3.5 shrink-0" />
          <span>{t("选择变量")}</span>
        </div>
        <StudioButton type="button" onClick={onClose} className="studio-icon-button" aria-label={t("关闭变量选择")}>
          <X className="h-3.5 w-3.5" />
        </StudioButton>
      </div>

      <div className="p-2 border-b border-slate-800/80">
        <div className="relative">
          <Search className="pointer-events-none absolute left-2.5 top-2 h-3.5 w-3.5 text-slate-500" />
          <input
            autoFocus
            value={kw}
            onChange={(e) => setKw(e.target.value)}
            placeholder={t("过滤字段路径或样本值 (如 item.url / items)...")}
            className="w-full variable-search" aria-label={t("搜索变量")}
          />
        </div>
      </div>

      <div className="max-h-64 overflow-y-auto p-2 space-y-2.5">
        {filteredGroups.length === 0 ? (
          <div className="py-6 text-center text-xs text-slate-500">
            {t("当前节点暂无可达的上游输出变量（请先连接上游节点）")}
          </div>
        ) : (
          filteredGroups.map((g) => {
            const Icon = g.groupKey === "workflow_state" ? Database : g.groupKey === "workflow_inputs" ? Settings2
              : g.groupKey === "catch_error" ? Shield : g.groupKey.startsWith("loop_") ? Repeat2 : Blocks;
            return (
            <div key={g.groupKey} className="rounded-lg border border-slate-800/90 bg-slate-900/40 p-1.5">
              <div className="inspector-subform-heading px-2 py-1">
                <span className="flex items-center gap-1.5 text-[11px] font-semibold text-slate-200">
                  <Icon size={13} className="shrink-0 text-blue-300" aria-hidden="true" />{g.groupTitle}
                </span>
                <span className="font-mono text-[10px] text-slate-500">{g.groupSubtitle}</span>
              </div>
              <div className="mt-0.5">
                {g.items.map((item) => (
                  <TreeItemRow key={item.id} item={item} depth={0} onSelect={onSelectPath} />
                ))}
              </div>
            </div>
            );
          })
        )}
      </div>
    </div>
  );
}
