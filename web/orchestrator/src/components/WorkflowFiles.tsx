import { useCallback, useEffect, useImperativeHandle, useRef, useState, type Ref } from "react";
import { createPortal } from "react-dom";
import { Modal } from "@arco-design/web-react";
import { Check, Download, FolderOpen, Save, Trash2, Upload } from "lucide-react";
import { StudioButton } from "@/components/ui/StudioButton";
import { WorkflowThumbnail } from "@/components/WorkflowThumbnail";
import { copyWorkflow, createWorkflow, deleteDraft, listDrafts, parseWorkflow, saveDraft, type WorkflowDraft } from "@/engine/workflowDrafts";
import type { GFlowWorkflow, WorkflowOperation, WorkflowOperationResult } from "@/protocol/types";
import { isAgentEditing, useWorkflowStore } from "@/store/useWorkflowStore";
import { useI18n } from "@/i18n";

export interface WorkflowFilesHandle {
  runOperation: (operation: WorkflowOperation) => WorkflowOperationResult;
}

function summarize({ id, name, nodes }: GFlowWorkflow) {
  return { id, name, nodeCount: nodes.length };
}

export function WorkflowFiles({ busy, switchingBlocked, activeAgentWorkflowIds, saveAnchor, operationsRef, onSaveFeedback }: {
  busy: boolean; switchingBlocked: boolean; activeAgentWorkflowIds: Readonly<Record<string, boolean>>; saveAnchor: HTMLElement | null; operationsRef: Ref<WorkflowFilesHandle>; onSaveFeedback: (saved: boolean) => void;
}) {
  const { t, formatDateTime, translateRuntimeMessage } = useI18n();
  const fileInput = useRef<HTMLInputElement>(null);
  const files = useRef<HTMLDivElement>(null);
  const menuButton = useRef<HTMLButtonElement>(null);
  const pending = useRef<GFlowWorkflow | null>(null);
  const timer = useRef<number | undefined>(undefined);
  const skippingAutosave = useRef(false);
  const activeId = useWorkflowStore((state) => state.workflow.id);
  const manualRunWorkflowId = useWorkflowStore((state) => state.manualRunWorkflowId);
  const [recent, setRecent] = useState<WorkflowDraft[] | null>(null);
  const [pendingDelete, setPendingDelete] = useState<GFlowWorkflow | null>(null);
  const [status, setStatus] = useState<"saving" | "saved" | "error" | null>(null);
  const [error, setError] = useState("");

  const writeDraft = useCallback((workflow: GFlowWorkflow, activate = true) => {
    const entries = saveDraft(workflow, activate);
    if (pending.current?.id === workflow.id) {
      window.clearTimeout(timer.current);
      pending.current = null;
    }
    if (activate) setStatus("saved");
    setRecent((current) => current === null ? null : entries);
  }, []);

  const persist = useCallback((workflow: GFlowWorkflow) => {
    try {
      writeDraft(workflow);
      return true;
    } catch {
      setStatus("error");
      return false;
    }
  }, [writeDraft]);

  const saveCurrentWorkflow = useCallback(() => {
    const state = useWorkflowStore.getState();
    if (state.isRunning || isAgentEditing(state)) return;
    onSaveFeedback(persist(state.workflow));
  }, [onSaveFeedback, persist]);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.isComposing || !(event.ctrlKey || event.metaKey)
        || event.altKey || event.shiftKey || event.key.toLowerCase() !== "s"
        || useWorkflowStore.getState().centerView !== "flow") return;
      event.preventDefault();
      if (!event.repeat) saveCurrentWorkflow();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [saveCurrentWorkflow]);

  useEffect(() => {
    const flush = () => { if (pending.current) persist(pending.current); };
    const unsubscribe = useWorkflowStore.subscribe((current, previous) => {
      if (skippingAutosave.current || current.workflow === previous.workflow) return;
      if (pending.current && pending.current.id !== current.workflow.id) flush();
      pending.current = current.workflow;
      setStatus("saving");
      window.clearTimeout(timer.current);
      timer.current = window.setTimeout(flush, 300);
    });
    window.addEventListener("pagehide", flush);
    return () => {
      unsubscribe();
      window.removeEventListener("pagehide", flush);
      flush();
    };
  }, [persist]);

  const menuOpen = recent !== null;
  useEffect(() => {
    if (!menuOpen || pendingDelete) return;
    const outside = (event: PointerEvent) => {
      if (event.target instanceof Node && !files.current?.contains(event.target)) setRecent(null);
    };
    const escape = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented) return;
      setRecent(null);
      menuButton.current?.focus();
    };
    document.addEventListener("pointerdown", outside, true);
    window.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("pointerdown", outside, true);
      window.removeEventListener("keydown", escape);
    };
  }, [menuOpen, pendingDelete]);

  const withoutAutosave = (apply: () => void) => {
    skippingAutosave.current = true;
    try { apply(); }
    finally { skippingAutosave.current = false; }
  };

  const removeWorkflow = (id: string) => {
    const entries = deleteDraft(id);
    if (pending.current?.id === id) {
      pending.current = null;
      window.clearTimeout(timer.current);
    }
    useWorkflowStore.getState().clearWorkflowRunState(id);
    const state = useWorkflowStore.getState();
    if (state.workflow.id === id) {
      withoutAutosave(() => {
        state.clearCanvas();
        state.setCenterView("flow");
      });
      setStatus(null);
    }
    useWorkflowStore.setState(({ past, future }) => ({
      past: past.filter((workflow) => workflow.id !== id),
      future: future.filter((workflow) => workflow.id !== id),
    }));
    setRecent((current) => current === null ? null : entries);
  };

  useImperativeHandle(operationsRef, () => ({
    runOperation(operation) {
      const state = useWorkflowStore.getState();
      if (state.isRunning) return { ok: false, error: t("请等待当前流程运行结束。") };
      const active = state.workflow;
      try {
        const entries = listDrafts();
        if (operation.action === "list") {
          const drafts = entries.map(({ workflow }) => workflow.id === active.id ? active : workflow);
          if (!drafts.some(({ id }) => id === active.id) && (pending.current || active.nodes.length)) drafts.unshift(active);
          return { ok: true, activeWorkflowId: active.id, workflows: drafts.map(summarize) };
        }
        const target = operation.action === "create"
          ? createWorkflow(operation.name?.trim() || undefined, true)
          : operation.workflowId === active.id ? active
            : entries.find(({ workflow }) => workflow.id === operation.workflowId)?.workflow;
        if (!target) return { ok: false, error: t("没有找到指定流程，请重新查看流程列表。") };
        if (operation.action === "delete") {
          if (target.id === state.manualRunWorkflowId) return { ok: false, error: t("请等待目标流程运行结束。") };
          removeWorkflow(target.id);
          const workflow = useWorkflowStore.getState().workflow;
          return { ok: true, activeWorkflowId: workflow.id, target: summarize(target),
            ...(state.activeAgentWorkflowIds[target.id] ? { workflow } : {}) };
        }
        if (operation.action === "rename") {
          const name = operation.name.trim();
          if (!name) return { ok: false, error: t("请填写新的流程名称。") };
          const renamed = { ...target, name };
          const isActive = active.id === target.id;
          writeDraft(renamed, isActive);
          if (isActive) withoutAutosave(() => state.updateWorkflowMeta({ name }));
          useWorkflowStore.setState(({ past, future }) => ({
            past: past.map((workflow) => workflow.id !== active.id && workflow.id === target.id ? { ...workflow, name } : workflow),
            future: future.map((workflow) => workflow.id !== active.id && workflow.id === target.id ? { ...workflow, name } : workflow),
          }));
          return { ok: true, activeWorkflowId: active.id, target: summarize(renamed) };
        }
        const workflow = parseWorkflow(target);
        if (pending.current && pending.current.id !== workflow.id) writeDraft(pending.current);
        writeDraft(workflow);
        if (workflow.id !== active.id) withoutAutosave(() => state.loadWorkflow(workflow, false));
        state.setCenterView("flow");
        setRecent(null);
        return { ok: true, activeWorkflowId: workflow.id, target: summarize(workflow), workflow };
      } catch (cause) {
        const detail = cause instanceof Error ? translateRuntimeMessage(cause.message) : "";
        return { ok: false, error: detail ? t("无法完成流程管理操作：{detail}", { detail }) : t("无法完成流程管理操作。") };
      }
    },
  }));

  const confirmDelete = () => {
    if (!pendingDelete || busy || activeAgentWorkflowIds[pendingDelete.id]
      || pendingDelete.id === useWorkflowStore.getState().manualRunWorkflowId) return;
    try {
      removeWorkflow(pendingDelete.id);
      setError("");
      setPendingDelete(null);
      requestAnimationFrame(() => menuButton.current?.focus());
    } catch {
      setError(t("删除失败，请检查浏览器存储后重试。"));
      setPendingDelete(null);
    }
  };

  const download = () => {
    const { workflow } = useWorkflowStore.getState();
    const url = URL.createObjectURL(new Blob([JSON.stringify(workflow, null, 2)], { type: "application/json" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = `${workflow.id}.json`;
    link.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  };

  const importFile = async (file: File) => {
    try {
      const imported = parseWorkflow(JSON.parse(await file.text()));
      const state = useWorkflowStore.getState();
      if (state.isRunning || isAgentEditing(state)) return;
      let collision = imported.id === state.workflow.id;
      try { collision ||= listDrafts().some(({ workflow }) => workflow.id === imported.id); }
      catch { /* Import can proceed when local storage is unavailable. */ }
      state.loadWorkflow(collision ? copyWorkflow(imported) : imported);
      state.setCenterView("flow");
      setRecent(null);
    } catch (cause) {
      setError(cause instanceof SyntaxError ? t("文件不是有效的 JSON。") : cause instanceof Error ? translateRuntimeMessage(cause.message) : t("导入失败。"));
    }
  };

  const saveStatus = status === "saved" ? t("已保存到此浏览器") : status === "saving" ? t("正在保存")
    : status === "error" ? t("保存失败，请重试或导出 JSON。") : "";

  return <div ref={files} className="workflow-files">
    {saveAnchor && createPortal(<>
      <StudioButton className="studio-button workflow-save-button" disabled={busy} data-save-state={status}
        aria-label={t("保存流程")} aria-keyshortcuts="Control+S Meta+S" title={saveStatus || t("保存流程（Ctrl+S）")} onClick={saveCurrentWorkflow}>
        {status === "saved" ? <Check size={14} /> : <Save size={14} />}<span>{t("保存流程")}</span>
      </StudioButton>
      <span className="sr-only" aria-live="polite">{saveStatus}</span>
    </>, saveAnchor)}
    <StudioButton ref={menuButton} className="studio-button" disabled={switchingBlocked} title={t("管理工作流")} aria-label={t("流程")}
      aria-expanded={menuOpen} aria-controls="workflow-file-list" onClick={() => {
        setError("");
        if (menuOpen) { setRecent(null); return; }
        try { setRecent(listDrafts()); }
        catch { setRecent([]); setError(t("无法读取浏览器草稿，仍可导入或导出 JSON。")); }
      }}>
      <FolderOpen size={15} /><span>{t("流程")}</span>
    </StudioButton>
    <input ref={fileInput} hidden type="file" accept=".json,application/json" aria-label={t("选择工作流 JSON")}
      onChange={(event) => {
        const file = event.currentTarget.files?.[0];
        event.currentTarget.value = "";
        setError("");
        if (file) void importFile(file);
      }} />
    {recent && <section id="workflow-file-list" className="workflow-files-menu" aria-label={t("工作流文件")}>
      <div className="workflow-files-heading">
        <h2>{t("我的流程")}</h2>
        <StudioButton className="studio-icon-button" aria-label={t("导入 JSON")} disabled={busy} onClick={() => fileInput.current?.click()}>
          <Upload size={15} />
        </StudioButton>
        <StudioButton className="studio-icon-button" aria-label={t("导出当前流程 JSON")} disabled={busy} onClick={download}>
          <Download size={15} />
        </StudioButton>
      </div>
      {error && <p role="alert" className="workflow-files-error">{translateRuntimeMessage(error)}</p>}
      {!recent.length && <p className="workflow-files-empty">{t("暂无已保存的流程")}</p>}
      <ul>
        {recent.map(({ workflow, savedAt }) => {
          const name = workflow.name || t("未命名流程");
          const date = new Date(savedAt);
          return <li key={workflow.id} data-active={workflow.id === activeId}>
            <StudioButton className="workflow-file-row" disabled={switchingBlocked} onClick={() => {
              const state = useWorkflowStore.getState();
              const latest = listDrafts().find((draft) => draft.workflow.id === workflow.id)?.workflow;
              if (latest && state.workflow.id !== latest.id) state.loadWorkflow(latest);
              state.setCenterView("flow");
              setRecent(null);
            }}>
              <WorkflowThumbnail workflow={workflow} />
              <span className="workflow-file-info">
                <strong data-tooltip={name}>{name}</strong>
                <time dateTime={date.toISOString()}>{formatDateTime(date)}</time>
              </span>
            </StudioButton>
            <StudioButton className="studio-icon-button workflow-delete-button" aria-label={t("删除流程 {name}", { name })} title={t("删除流程")}
              disabled={busy || Boolean(activeAgentWorkflowIds[workflow.id]) || workflow.id === manualRunWorkflowId}
              onClick={() => setPendingDelete(workflow)}><Trash2 size={15} /></StudioButton>
          </li>;
        })}
      </ul>
    </section>}
    {pendingDelete && <Modal visible title={t("删除流程")} className="workbench-modal workflow-delete-dialog"
      onCancel={() => setPendingDelete(null)} focusLock autoFocus
      footer={<div className="workflow-delete-actions">
        <StudioButton className="studio-button" onClick={() => setPendingDelete(null)}>{t("取消")}</StudioButton>
        <StudioButton className="studio-button workflow-delete-confirm" disabled={busy} onClick={confirmDelete}>{t("删除流程")}</StudioButton>
      </div>}>
      <p>{t("「{name}」将从此浏览器删除。", { name: pendingDelete.name || t("未命名流程") })}</p>
    </Modal>}
  </div>;
}
