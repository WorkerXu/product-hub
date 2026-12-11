import type { ReactNode } from "react";
import { Code2, Waypoints } from "lucide-react";
import { StudioButton } from "@/components/ui/StudioButton";
import { useI18n } from "@/i18n";
import { isCodeFlowWorkflow } from "./codeFlowTypes";
import type { DesktopRuleRecord } from "./DesktopViews";

export function DesktopWorkflowList({
  rules, activeId, selectionDisabled, onSelect, renderAction,
}: {
  rules: DesktopRuleRecord[];
  theme?: "light" | "dark";
  activeId?: string;
  selectionDisabled?: boolean;
  onSelect: (rule: DesktopRuleRecord) => void;
  renderAction: (rule: DesktopRuleRecord) => ReactNode;
}) {
  const { t, formatDateTime } = useI18n();
  if (rules.length === 0) return <p className="workflow-files-empty">{t("暂无已保存的流程")}</p>;
  return (
    <ul className="desktop-workflow-list">
      {rules.map((rule) => {
        const isCode = rule.flowKind === "code" || isCodeFlowWorkflow(rule.workflow);
        return (
          <li key={rule.id} data-active={rule.id === activeId}>
            <StudioButton
              className="workflow-file-row cf-picker-row"
              disabled={selectionDisabled}
              onClick={() => onSelect(rule)}
            >
              <span className="cf-picker-icon" data-kind={isCode ? "code" : "graph"} aria-hidden="true">
                {isCode ? <Code2 size={18} /> : <Waypoints size={18} />}
              </span>
              <span className="workflow-file-info">
                <span className="flex items-center gap-1.5 min-w-0">
                  <strong data-tooltip={rule.name}>{rule.name}</strong>
                  <span className={`desktop-badge ${isCode ? "desktop-badge-accent" : "desktop-badge-neutral"} shrink-0`}>
                    {isCode ? "代码流" : "旧版流"}
                  </span>
                </span>
                <time dateTime={rule.updatedAt}>{formatDateTime(rule.updatedAt)}</time>
              </span>
            </StudioButton>
            {renderAction(rule)}
          </li>
        );
      })}
    </ul>
  );
}
