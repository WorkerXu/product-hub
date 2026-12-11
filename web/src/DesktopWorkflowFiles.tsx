import { useEffect, useImperativeHandle, useRef, useState, type Ref } from "react";
import { Modal } from "@arco-design/web-react";
import { Download, FolderOpen, Trash2, Upload } from "lucide-react";
import { StudioButton } from "@/components/ui/StudioButton";
import { copyWorkflow, createWorkflow, parseWorkflow } from "@/engine/workflowDrafts";
import { t, translateRuntimeMessage, useI18n } from "@/i18n";
import type { GFlowWorkflow, WorkflowOperation, WorkflowOperationResult } from "@/protocol/types";
import { isAgentEditing, useWorkflowStore } from "@/store/useWorkflowStore";
import type { DesktopRuleRecord } from "./DesktopViews";
import type { OperationNotice } from "./DesktopNotice";
import { DesktopWorkflowList } from "./DesktopWorkflowList";

export interface DesktopWorkflowFilesHandle {
  runOperation(operation: WorkflowOperation): Promise<WorkflowOperationResult>;
  clearPendingSave(workflow: GFlowWorkflow): void;
}

interface Props {
  rules: DesktopRuleRecord[];
  theme: "light" | "dark";
  busy: boolean;
  switchingBlocked: boolean;
  autoSave?: boolean;
  activeAgentWorkflowIds: Readonly<Record<string, boolean>>;
  operationsRef: Ref<DesktopWorkflowFilesHandle>;
  onSave: (workflow: GFlowWorkflow) => Promise<boolean>;
  onDelete: (rule: DesktopRuleRecord) => Promise<boolean>;
  onNotice: (notice: OperationNotice) => void;
}

function summary(workflow: GFlowWorkflow) {
  return { id: workflow.id, name: workflow.name, nodeCount: workflow.nodes.length };
}

export function DesktopWorkflowFiles({
  rules, theme, busy, switchingBlocked, autoSave = true, activeAgentWorkflowIds, operationsRef, onSave, onDelete, onNotice,
}: Props) {
  useI18n();
  const [open, setOpen] = useState(false);
  const [pendingDelete, setPendingDelete] = useState<DesktopRuleRecord | null>(null);
  const [working, setWorking] = useState(false);
  const currentId = useWorkflowStore((state) => state.workflow.id);
  const runningId = useWorkflowStore((state) => state.manualRunWorkflowId);
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const dirty = useRef<GFlowWorkflow | null>(null);

  useEffect(() => {
    if (!autoSave) {
      dirty.current = null;
      return;
    }
    let timer: number | undefined;
    const flush = () => {
      if (!dirty.current) return;
      const workflow = dirty.current;
      dirty.current = null;
      void onSave(workflow).then((saved) => {
        if (!saved) onNotice({ state: "error", title: t("流程保存失败，请重试。") });
      });
    };
    const unsubscribe = useWorkflowStore.subscribe((next, previous) => {
      if (next.workflow === previous.workflow) return;
      if (isAgentEditing(next)) return;
      window.clearTimeout(timer);
      if (next.workflow.id !== previous.workflow.id) {
        flush();
        return;
      }
      dirty.current = next.workflow;
      timer = window.setTimeout(flush, 420);
    });
    return () => { unsubscribe(); window.clearTimeout(timer); flush(); };
  }, [autoSave, onSave, onNotice]);

  useEffect(() => {
    if (!open || pendingDelete) return;
    const outside = (event: PointerEvent) => {
      if (event.target instanceof Node && !root.current?.contains(event.target)) setOpen(false);
    };
    const escape = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !event.defaultPrevented) {
        setOpen(false);
        trigger.current?.focus();
      }
    };
    document.addEventListener("pointerdown", outside, true);
    window.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("pointerdown", outside, true);
      window.removeEventListener("keydown", escape);
    };
  }, [open, pendingDelete]);

  function openWorkflow(workflow: GFlowWorkflow) {
    const state = useWorkflowStore.getState();
    if (state.workflow.id !== workflow.id) state.loadWorkflow(workflow, false);
    state.setCenterView("flow");
    setOpen(false);
  }

  async function remove(rule: DesktopRuleRecord) {
    const pending = dirty.current?.id === rule.id ? dirty.current : null;
    if (pending) dirty.current = null;
    const deleted = await onDelete(rule);
    if (!deleted) {
      if (!dirty.current) dirty.current = pending;
      return false;
    }
    const state = useWorkflowStore.getState();
    if (state.workflow.id === rule.id) {
      const next = rules.find((entry) => entry.id !== rule.id);
      if (next) openWorkflow(next.workflow);
      else state.clearCanvas();
    }
    setPendingDelete(null);
    trigger.current?.focus();
    return true;
  }

  useImperativeHandle(operationsRef, () => ({
    clearPendingSave(workflow) {
      if (dirty.current === workflow) dirty.current = null;
    },
    async runOperation(operation) {
      const state = useWorkflowStore.getState();
      if (state.isRunning) return { ok: false, error: t("请等待当前流程运行结束。") };
      const active = state.workflow;
      if (operation.action === "list") {
        return { ok: true, activeWorkflowId: active.id, workflows: rules.map((rule) =>
          summary(rule.id === active.id ? active : rule.workflow)) };
      }
      if (operation.action === "create") {
        const workflow = createWorkflow(operation.name?.trim() || undefined, true);
        if (!await onSave(workflow)) return { ok: false, error: t("新流程保存失败，请重试。") };
        openWorkflow(workflow);
        return { ok: true, activeWorkflowId: workflow.id, target: summary(workflow), workflow };
      }
      const rule = rules.find(({ id }) => id === operation.workflowId);
      if (!rule) return { ok: false, error: t("没有找到指定流程，请重新查看流程列表。") };
      const target = active.id === rule.id ? active : rule.workflow;
      if (operation.action === "open") {
        openWorkflow(target);
        return { ok: true, activeWorkflowId: target.id, target: summary(target), workflow: target };
      }
      if (operation.action === "rename") {
        const name = operation.name.trim();
        if (!name) return { ok: false, error: t("请填写新的流程名称。") };
        const renamed = { ...target, name };
        if (!await onSave(renamed)) return { ok: false, error: t("流程重命名失败，请重试。") };
        if (target.id === active.id) state.updateWorkflowMeta({ name });
        return { ok: true, activeWorkflowId: active.id, target: summary(renamed) };
      }
      if (rule.id === state.manualRunWorkflowId) return { ok: false, error: t("请等待目标流程运行结束。") };
      if (target.id === active.id) {
        if (!await remove(rule)) return { ok: false, error: t("流程删除失败，请重试。") };
        const replacement = useWorkflowStore.getState().workflow;
        return { ok: true, activeWorkflowId: replacement.id, target: summary(target), workflow: replacement };
      }
      if (!await remove(rule)) return { ok: false, error: t("流程删除失败，请重试。") };
      return { ok: true, activeWorkflowId: active.id, target: summary(target) };
    },
  }));

  async function importFile(file: File) {
    setWorking(true);
    try {
      const imported = parseWorkflow(JSON.parse(await file.text()));
      const workflow = imported.id === currentId || rules.some(({ id }) => id === imported.id)
        ? copyWorkflow(imported) : imported;
      if (!await onSave(workflow)) throw new Error(t("导入后保存失败，请重试。"));
      openWorkflow(workflow);
      onNotice({ state: "success", title: t("已导入「{name}」。", { name: workflow.name }) });
    } catch (cause) {
      onNotice({ state: "error", title: cause instanceof SyntaxError ? t("文件不是有效的 JSON。")
        : cause instanceof Error ? translateRuntimeMessage(cause.message) : t("导入失败。") });
    } finally {
      setWorking(false);
    }
  }

  function download() {
    const { workflow } = useWorkflowStore.getState();
    const url = URL.createObjectURL(new Blob([JSON.stringify(workflow, null, 2)], { type: "application/json" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = workflow.id + ".json";
    link.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    onNotice({ state: "success", title: t("已发起「{name}」的导出。", { name: workflow.name }) });
  }

  return <div ref={root} className="workflow-files">
    <StudioButton ref={trigger} className="studio-button" disabled={switchingBlocked || working} title={t("管理工作流")}
      aria-label={t("流程")} aria-expanded={open} aria-controls="desktop-workflow-files" onClick={() => setOpen(!open)}>
      <FolderOpen size={15} /><span>{t("流程")}</span>
    </StudioButton>
    <input ref={fileInput} hidden type="file" accept=".json,application/json" aria-label={t("选择工作流 JSON")} onChange={(event) => {
      const file = event.currentTarget.files?.[0];
      event.currentTarget.value = "";
      if (file) void importFile(file);
    }} />
    {open && (
      <section id="desktop-workflow-files" className="workflow-files-menu" aria-label={t("工作流文件")}>
        <div className="workflow-files-heading">
          <h2>{t("我的流程")}</h2>
          <StudioButton className="studio-icon-button" aria-label={t("导入流程")} disabled={busy || working} onClick={() => fileInput.current?.click()}>
            <Upload size={15} />
          </StudioButton>
          <StudioButton className="studio-icon-button" aria-label={t("导出当前流程")} disabled={busy} onClick={download}>
            <Download size={15} />
          </StudioButton>
        </div>
        <DesktopWorkflowList rules={rules} theme={theme}
        activeId={currentId} selectionDisabled={switchingBlocked || working}
        onSelect={(rule) => openWorkflow(rule.workflow)}
        renderAction={(rule) => (
          <StudioButton className="studio-icon-button workflow-delete-button" aria-label={t("删除流程 {name}", { name: rule.name })}
            disabled={busy || working || Boolean(activeAgentWorkflowIds[rule.id]) || rule.id === runningId}
            onClick={() => setPendingDelete(rule)}><Trash2 size={15} /></StudioButton>
        )} />
      </section>
    )}
    {pendingDelete && <Modal visible title={t("删除流程")} className="workbench-modal workflow-delete-dialog"
      onCancel={() => { if (!working) setPendingDelete(null); }} focusLock autoFocus
      footer={<div className="workflow-delete-actions">
        <StudioButton className="studio-button" disabled={working} onClick={() => setPendingDelete(null)}>{t("取消")}</StudioButton>
        <StudioButton className="studio-button workflow-delete-confirm" disabled={working || busy || pendingDelete.id === runningId || Boolean(activeAgentWorkflowIds[pendingDelete.id])}
          onClick={() => {
            setWorking(true);
            void remove(pendingDelete).finally(() => setWorking(false));
          }}>{t("删除流程")}</StudioButton>
      </div>}>
      <p>{t("「{name}」将从流程管理中删除。", { name: pendingDelete.name })}</p>
    </Modal>}
  </div>;
}
