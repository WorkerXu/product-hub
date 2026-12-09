import { create } from "zustand";
import type { GFlowWorkflow } from "@/protocol/types";

export type NodeManagerFilter =
  | "all"
  | "builtin"
  | "extension"
  | "custom"
  | "enabled"
  | "needs_config"
  | "disabled"
  | "config_invalid"
  | "workflow_used"
  | "workflow_issues"
  | "community";

export interface OpenNodeManagerOptions {
  viewMode?: "packages" | "nodes";
  filter?: NodeManagerFilter;
  packageId?: string | null;
  nodeType?: string | null;
  targetId?: string | null;
  openConfig?: boolean;
  drawerTab?: "nodes" | "config" | "vault";
  guideMessage?: string | null;
  workflowContext?: GFlowWorkflow | null;
}

interface NodeManagerState {
  open: boolean;
  viewMode: "packages" | "nodes";
  filter: NodeManagerFilter;
  selectedPackageId: string | null;
  selectedNodeType: string | null;
  selectedTargetId: string | null;
  drawerOpen: boolean;
  drawerTab: "nodes" | "config" | "vault";
  guideMessage: string | null;
  workflowContext: GFlowWorkflow | null;
  openNodeManager: (options?: OpenNodeManagerOptions) => void;
  closeNodeManager: () => void;
  setViewMode: (mode: "packages" | "nodes") => void;
  setFilter: (filter: NodeManagerFilter) => void;
  selectPackage: (packageId: string | null, opts?: { nodeType?: string | null; targetId?: string | null; drawerOpen?: boolean; drawerTab?: "nodes" | "config" | "vault"; guideMessage?: string | null }) => void;
  setDrawerOpen: (open: boolean) => void;
  setDrawerTab: (tab: "nodes" | "config" | "vault") => void;
  setGuideMessage: (msg: string | null) => void;
}

export const useNodeManagerStore = create<NodeManagerState>((set) => ({
  open: false,
  viewMode: "packages",
  filter: "all",
  selectedPackageId: null,
  selectedNodeType: null,
  selectedTargetId: null,
  drawerOpen: false,
  drawerTab: "nodes",
  guideMessage: null,
  workflowContext: null,

  openNodeManager: (options) =>
    set((state) => ({
      open: true,
      viewMode: options?.viewMode ?? state.viewMode,
      filter: options?.filter ?? (options?.packageId || options?.nodeType ? "all" : state.filter),
      selectedPackageId: options?.packageId ?? null,
      selectedNodeType: options?.nodeType ?? null,
      selectedTargetId: options?.targetId ?? null,
      drawerOpen: Boolean(options?.openConfig || options?.drawerTab || options?.packageId || options?.nodeType),
      drawerTab: options?.drawerTab ?? (options?.openConfig ? "config" : "nodes"),
      guideMessage: options?.guideMessage ?? null,
      workflowContext: options?.workflowContext !== undefined ? options.workflowContext : state.workflowContext,
    })),

  closeNodeManager: () => set({ open: false, guideMessage: null }),

  setViewMode: (viewMode) => set((state) => ({
    viewMode,
    selectedNodeType: viewMode === "packages" ? null : state.selectedNodeType,
  })),
  setFilter: (filter) => set((state) => ({
    filter,
    drawerOpen: filter === "community" ? false : state.drawerOpen,
  })),

  selectPackage: (packageId, opts) =>
    set({
      selectedPackageId: packageId,
      selectedNodeType: opts?.nodeType ?? null,
      selectedTargetId: opts?.targetId ?? null,
      drawerOpen: opts?.drawerOpen ?? Boolean(packageId),
      drawerTab: opts?.drawerTab ?? "nodes",
      guideMessage: opts?.guideMessage !== undefined ? opts.guideMessage : null,
    }),

  setDrawerOpen: (drawerOpen) => set({ drawerOpen }),
  setDrawerTab: (drawerTab) => set({ drawerTab }),
  setGuideMessage: (guideMessage) => set({ guideMessage }),
}));

export function openNodeManager(options?: OpenNodeManagerOptions) {
  useNodeManagerStore.getState().openNodeManager(options);
}
