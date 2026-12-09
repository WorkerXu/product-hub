import { useState, type ReactNode } from "react";
import { ChevronLeft, ChevronRight, ChevronsLeft, ChevronsRight } from "lucide-react";
import { useI18n } from "@/i18n";

export type PaginationToken = number | "jump-prev" | "jump-next";

export function buildPageItems(current: number, totalPages: number): PaginationToken[] {
  const safeTotal = Math.max(1, Math.floor(totalPages));
  const safeCurrent = Math.min(safeTotal, Math.max(1, Math.floor(current)));
  if (safeTotal <= 7) {
    return Array.from({ length: safeTotal }, (_, index) => index + 1);
  }
  if (safeCurrent <= 4) {
    return [1, 2, 3, 4, 5, "jump-next", safeTotal];
  }
  if (safeCurrent >= safeTotal - 3) {
    return [1, "jump-prev", safeTotal - 4, safeTotal - 3, safeTotal - 2, safeTotal - 1, safeTotal];
  }
  return [1, "jump-prev", safeCurrent - 1, safeCurrent, safeCurrent + 1, "jump-next", safeTotal];
}

export interface StudioPaginationProps {
  page: number;
  totalPages: number;
  totalItems?: number;
  itemUnit?: string;
  summary?: ReactNode;
  onPageChange: (page: number) => void;
  disabled?: boolean;
  compact?: boolean;
  ariaLabel?: string;
  className?: string;
  as?: "footer" | "nav" | "div";
  hideControlsWhenSinglePage?: boolean;
}

export function StudioPagination({
  page,
  totalPages,
  totalItems,
  itemUnit,
  summary,
  onPageChange,
  disabled = false,
  compact = false,
  ariaLabel,
  className = "",
  as = "footer",
  hideControlsWhenSinglePage = false,
}: StudioPaginationProps) {
  const { t, tc } = useI18n();
  const safeTotal = Math.max(1, Math.floor(totalPages || 1));
  const safePage = Math.min(safeTotal, Math.max(1, Math.floor(page || 1)));
  const [jumpDraft, setJumpDraft] = useState("");
  const resolvedUnit = itemUnit ? t(itemUnit) : t("条");
  const resolvedAriaLabel = ariaLabel ? t(ariaLabel) : t("分页导航");
  const jumpPageSuffix = tc("pagination", "页");

  const items = buildPageItems(safePage, safeTotal);
  const showControls = !hideControlsWhenSinglePage || safeTotal > 1;

  const goTo = (nextPage: number) => {
    if (disabled) return;
    const clamped = Math.min(safeTotal, Math.max(1, Math.floor(nextPage)));
    if (clamped !== safePage) {
      onPageChange(clamped);
    }
  };

  const commitJump = () => {
    const cleaned = jumpDraft.trim();
    if (!cleaned) {
      setJumpDraft("");
      return;
    }
    const parsed = Number.parseInt(cleaned, 10);
    setJumpDraft("");
    if (Number.isNaN(parsed)) return;
    goTo(parsed);
  };

  const Root = as;
  const rootClassName = ["gf-pagination", compact ? "is-compact" : "", className]
    .filter(Boolean)
    .join(" ");

  const defaultSummary =
    totalItems !== undefined
      ? t("第 {page} / {totalPages} 页 · 共 {total} {unit}", {
          page: safePage,
          totalPages: safeTotal,
          total: totalItems,
          unit: resolvedUnit,
        })
      : t("第 {page} / {totalPages} 页", { page: safePage, totalPages: safeTotal });

  return (
    <Root className={rootClassName} aria-label={resolvedAriaLabel}>
      <div className="gf-pagination-summary" aria-live="polite">
        {summary ?? defaultSummary}
      </div>

      {showControls && (
        <div className="gf-pagination-controls">
          <button
            type="button"
            className="gf-pagination-btn gf-pagination-nav"
            aria-label={t("上一页")}
            title={t("上一页")}
            disabled={disabled || safePage <= 1}
            onClick={() => goTo(safePage - 1)}
          >
            <ChevronLeft size={14} aria-hidden="true" />
            {!compact && <span>{t("上一页")}</span>}
          </button>

          <div className="gf-pagination-pages" role="list">
            {items.map((item) => {
              if (item === "jump-prev") {
                const target = Math.max(1, safePage - 5);
                return (
                  <button
                    key="jump-prev"
                    type="button"
                    className="gf-pagination-btn gf-pagination-jump"
                    aria-label={t("向前 5 页")}
                    title={t("向前 5 页")}
                    disabled={disabled}
                    onClick={() => goTo(target)}
                  >
                    <span className="gf-pagination-dots" aria-hidden="true">•••</span>
                    <ChevronsLeft size={13} className="gf-pagination-arrows" aria-hidden="true" />
                  </button>
                );
              }
              if (item === "jump-next") {
                const target = Math.min(safeTotal, safePage + 5);
                return (
                  <button
                    key="jump-next"
                    type="button"
                    className="gf-pagination-btn gf-pagination-jump"
                    aria-label={t("向后 5 页")}
                    title={t("向后 5 页")}
                    disabled={disabled}
                    onClick={() => goTo(target)}
                  >
                    <span className="gf-pagination-dots" aria-hidden="true">•••</span>
                    <ChevronsRight size={13} className="gf-pagination-arrows" aria-hidden="true" />
                  </button>
                );
              }
              const active = item === safePage;
              return (
                <button
                  key={item}
                  type="button"
                  className={`gf-pagination-btn gf-pagination-page ${active ? "is-active" : ""}`}
                  aria-label={t("第 {page} 页", { page: item })}
                  aria-current={active ? "page" : undefined}
                  disabled={disabled}
                  onClick={() => goTo(item)}
                >
                  {item}
                </button>
              );
            })}
          </div>

          <button
            type="button"
            className="gf-pagination-btn gf-pagination-nav"
            aria-label={t("下一页")}
            title={t("下一页")}
            disabled={disabled || safePage >= safeTotal}
            onClick={() => goTo(safePage + 1)}
          >
            {!compact && <span>{t("下一页")}</span>}
            <ChevronRight size={14} aria-hidden="true" />
          </button>

          {safeTotal > 1 && (
            <label className="gf-pagination-jumper">
              <span>{t("跳至")}</span>
              <input
                type="text"
                inputMode="numeric"
                className="gf-pagination-jump-input"
                aria-label={t("跳转页码")}
                placeholder={String(safePage)}
                value={jumpDraft}
                disabled={disabled}
                onChange={(e) => setJumpDraft(e.target.value.replace(/\D+/g, ""))}
                onKeyDown={(e) => {
                  if (e.key === "Enter") {
                    e.preventDefault();
                    commitJump();
                  } else if (e.key === "Escape") {
                    setJumpDraft("");
                    e.currentTarget.blur();
                  }
                }}
                onBlur={commitJump}
              />
              {jumpPageSuffix && <span>{jumpPageSuffix}</span>}
            </label>
          )}
        </div>
      )}
    </Root>
  );
}
