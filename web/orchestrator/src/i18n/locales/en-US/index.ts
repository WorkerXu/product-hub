import { ORCHESTRATOR_AGENT_DEBUGGER_CONTEXT_EN_US, ORCHESTRATOR_AGENT_DEBUGGER_EN_US } from "./agentDebugger";
import { ORCHESTRATOR_INSPECTOR_CONTEXT_EN_US, ORCHESTRATOR_INSPECTOR_EN_US } from "./inspector";
import { ORCHESTRATOR_NODE_MANAGER_EN_US } from "./nodeManager";
import { ORCHESTRATOR_STUDIO_CONTEXT_EN_US, ORCHESTRATOR_STUDIO_EN_US } from "./studio";

export const ORCHESTRATOR_EN_US: Record<string, string> = {
  ...ORCHESTRATOR_STUDIO_EN_US,
  ...ORCHESTRATOR_INSPECTOR_EN_US,
  ...ORCHESTRATOR_AGENT_DEBUGGER_EN_US,
  ...ORCHESTRATOR_NODE_MANAGER_EN_US,
};

function mergeContexts(
  ...sources: Array<Record<string, Record<string, string>>>
): Record<string, Record<string, string>> {
  const merged: Record<string, Record<string, string>> = {};
  for (const source of sources) {
    for (const [ctx, entries] of Object.entries(source)) {
      merged[ctx] = { ...(merged[ctx] ?? {}), ...entries };
    }
  }
  return merged;
}

export const ORCHESTRATOR_CONTEXT_EN_US: Record<string, Record<string, string>> = mergeContexts(
  ORCHESTRATOR_STUDIO_CONTEXT_EN_US,
  ORCHESTRATOR_INSPECTOR_CONTEXT_EN_US,
  ORCHESTRATOR_AGENT_DEBUGGER_CONTEXT_EN_US,
);
