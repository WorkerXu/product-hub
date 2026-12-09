import type { ReactNode } from "react";
import { WorkflowThumbnail } from "@/components/WorkflowThumbnail";
import { StudioButton } from "@/components/ui/StudioButton";
import { useI18n } from "@/i18n";
import type { DesktopRuleRecord } from "./DesktopViews";

export function DesktopWorkflowList({
  rules, theme, activeId, selectionDisabled, onSelect, renderAction,
}: {
  rules: DesktopRuleRecord[];
  theme: "light" | "dark";
  activeId?: string;
  selectionDisabled?: boolean;
  onSelect: (rule: DesktopRuleRecord) => void;
  renderAction: (rule: DesktopRuleRecord) => ReactNode;
}) {
  const { t, formatDateTime } = useI18n();
  if (rules.length === 0) return <p className="workflow-files-empty">{t("暂无已保存的流程")}</p>;
  return (
        <ul className="desktop-workflow-list">
          {rules.map((rule) => (
            <li key={rule.id} data-active={rule.id === activeId}>
              <StudioButton className="workflow-file-row" disabled={selectionDisabled}
                onClick={() => onSelect(rule)}>
                <WorkflowThumbnail key={theme} workflow={rule.workflow} />
                <span className="workflow-file-info">
                  <strong data-tooltip={rule.name}>{rule.name}</strong>
                  <time dateTime={rule.updatedAt}>{formatDateTime(rule.updatedAt)}</time>
                </span>
              </StudioButton>
              {renderAction(rule)}
            </li>
          ))}
        </ul>
  );
}
