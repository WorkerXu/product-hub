import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import {
  AlertCircle,
  CheckCircle2,
  Code2,
  Copy,
  Loader2,
  Plus,
  RefreshCw,
  Save,
  Search,
  Trash2,
  X,
} from "lucide-react";
import { StudioButton } from "@/components/ui/StudioButton";
import type { SharedModuleRecord } from "./codeFlowTypes";
import { csrfFetch } from "./csrfClient";

const MODULE_NAME_RE = /^[a-z][a-z0-9_]{0,63}$/;
const PYTHON_KEYWORDS = new Set([
  "False", "None", "True", "and", "as", "assert", "async", "await", "break",
  "class", "continue", "def", "del", "elif", "else", "except", "finally", "for",
  "from", "global", "if", "import", "in", "is", "lambda", "nonlocal", "not",
  "or", "pass", "raise", "return", "try", "while", "with", "yield",
]);

const STARTER_MODULE_CODE = `"""可复用的共享 Python 模块，代码流通过 from shared.<name> import ... 导入。"""

def normalize_item(raw: dict) -> dict:
    return {
        "record_key": str(raw.get("id") or ""),
        **raw,
    }
`;

export function SharedModulesModal({
  visible,
  initialModuleName,
  onClose,
  onChanged,
}: {
  visible: boolean;
  initialModuleName?: string | null;
  onClose: () => void;
  onChanged?: () => void;
}) {
  const [modules, setModules] = useState<SharedModuleRecord[]>([]);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState("");
  const [search, setSearch] = useState("");

  const [selectedName, setSelectedName] = useState<string | "__new__">("__new__");
  const [nameInput, setNameInput] = useState("");
  const [description, setDescription] = useState("");
  const [code, setCode] = useState(STARTER_MODULE_CODE);
  const [loadedVersion, setLoadedVersion] = useState<number | null>(null);

  const [saving, setSaving] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [forceDeleteReady, setForceDeleteReady] = useState(false);
  const [pendingAction, setPendingAction] = useState<{ label: string; run: () => void } | null>(null);
  const [errorMsg, setErrorMsg] = useState("");
  const [conflictState, setConflictState] = useState<"update" | "create" | null>(null);
  const [noticeMsg, setNoticeMsg] = useState("");

  const fetchSeq = useRef(0);
  const selectedNameRef = useRef<string | "__new__">(selectedName);
  selectedNameRef.current = selectedName;
  const draftRevRef = useRef(0);
  const bumpDraftRev = () => {
    draftRevRef.current += 1;
  };

  const applySelectModule = useCallback((mod: SharedModuleRecord) => {
    bumpDraftRev();
    selectedNameRef.current = mod.name;
    setSelectedName(mod.name);
    setNameInput(mod.name);
    setDescription(mod.description || "");
    setCode(mod.code || "");
    setLoadedVersion(mod.version);
    setConfirmDelete(false);
    setForceDeleteReady(false);
    setPendingAction(null);
    setErrorMsg("");
    setConflictState(null);
    setNoticeMsg("");
  }, []);

  const applyStartNewModule = useCallback(() => {
    bumpDraftRev();
    selectedNameRef.current = "__new__";
    setSelectedName("__new__");
    setNameInput("");
    setDescription("");
    setCode(STARTER_MODULE_CODE);
    setLoadedVersion(null);
    setConfirmDelete(false);
    setForceDeleteReady(false);
    setPendingAction(null);
    setErrorMsg("");
    setConflictState(null);
    setNoticeMsg("");
  }, []);

  const fetchModules = useCallback(async (preferName?: string | null, signal?: AbortSignal) => {
    const seq = ++fetchSeq.current;
    setLoading(true);
    setLoadError("");
    try {
      const resp = await csrfFetch("/api/actuator/desktop/shared-modules", { cache: "no-store", signal });
      if (!resp.ok) {
        const body = await resp.json().catch(() => null);
        throw new Error(typeof body?.detail === "string" ? body.detail : `加载失败（HTTP ${resp.status}）`);
      }
      const data = await resp.json();
      if (seq !== fetchSeq.current || signal?.aborted) return;
      const list: SharedModuleRecord[] = Array.isArray(data?.modules) ? data.modules : [];
      setModules(list);
      const targetName = preferName || (selectedNameRef.current !== "__new__" ? selectedNameRef.current : null);
      const matched = targetName ? list.find((m) => m.name === targetName) : null;
      if (matched) {
        applySelectModule(matched);
      } else if (list.length > 0 && !preferName) {
        applySelectModule(list[0]);
      } else if (list.length === 0) {
        applyStartNewModule();
      }
    } catch (err) {
      if (signal?.aborted || seq !== fetchSeq.current) return;
      setLoadError(err instanceof Error ? err.message : "无法读取共享模块列表。");
    } finally {
      if (seq === fetchSeq.current && !signal?.aborted) {
        setLoading(false);
      }
    }
  }, [applySelectModule, applyStartNewModule]);

  useEffect(() => {
    if (!visible) return;
    setPendingAction(null);
    const ctrl = new AbortController();
    void fetchModules(initialModuleName ?? null, ctrl.signal);
    return () => ctrl.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [visible, initialModuleName]);

  const activeModule = useMemo(
    () => (selectedName === "__new__" ? null : modules.find((m) => m.name === selectedName) ?? null),
    [selectedName, modules],
  );

  const cleanName = nameInput.trim();
  const isDirty = useMemo(
    () =>
      activeModule
        ? (activeModule.description || "") !== description || activeModule.code !== code
        : Boolean(cleanName || description.trim() || code !== STARTER_MODULE_CODE),
    [activeModule, cleanName, description, code],
  );

  const guardDirty = useCallback(
    (label: string, action: () => void) => {
      if (!isDirty) {
        setPendingAction(null);
        action();
        return;
      }
      setPendingAction({ label, run: action });
    },
    [isDirty],
  );

  const handleRequestClose = useCallback(() => {
    guardDirty("放弃未保存修改并关闭窗口", onClose);
  }, [guardDirty, onClose]);

  useEffect(() => {
    if (!visible) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (e.key === "Escape") {
        e.preventDefault();
        handleRequestClose();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [visible, handleRequestClose]);

  const filteredModules = useMemo(() => {
    const q = search.trim().toLowerCase();
    if (!q) return modules;
    return modules.filter(
      (m) => m.name.toLowerCase().includes(q) || (m.description || "").toLowerCase().includes(q),
    );
  }, [modules, search]);

  if (!visible) return null;

  const nameError = !cleanName
    ? ""
    : !MODULE_NAME_RE.test(cleanName)
      ? "仅允许小写字母开头，含小写字母、数字和下划线（最多 64 字符）。"
      : PYTHON_KEYWORDS.has(cleanName)
        ? "不能使用 Python 保留关键字。"
        : "";

  const handleCopyLocalCode = async () => {
    try {
      await navigator.clipboard.writeText(code);
      setNoticeMsg("已复制当前本地源码到剪贴板。");
    } catch {
      setErrorMsg("浏览器拒绝访问剪贴板，请手动全选复制。");
    }
  };

  const handleSave = async () => {
    setErrorMsg("");
    setNoticeMsg("");
    setConflictState(null);
    setPendingAction(null);
    if (!cleanName) {
      setErrorMsg("请填写模块名。");
      return;
    }
    if (nameError) {
      setErrorMsg(nameError);
      return;
    }
    if (!code.trim()) {
      setErrorMsg("模块源码不能为空。");
      return;
    }

    const saveEntityKey = selectedNameRef.current;
    const saveDraftRev = draftRevRef.current;
    const isCreating = !activeModule;

    setSaving(true);
    try {
      const payload: { code: string; description: string; expectedVersion: number } = {
        code,
        description: description.trim(),
        expectedVersion: isCreating ? 0 : (loadedVersion ?? activeModule.version ?? 1),
      };
      const resp = await csrfFetch(`/api/actuator/desktop/shared-modules/${encodeURIComponent(cleanName)}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (resp.status === 409) {
        const body = await resp.json().catch(() => null);
        if (selectedNameRef.current === saveEntityKey) {
          setConflictState(isCreating ? "create" : "update");
          setErrorMsg(
            isCreating
              ? `共享模块「${cleanName}」已存在，无法覆盖创建；请更换名称或加载已有模块。`
              : (typeof body?.detail === "string" ? body.detail : "模块版本冲突，请先复制本地代码或加载最新版本。"),
          );
        }
        return;
      }
      if (!resp.ok) {
        const body = await resp.json().catch(() => null);
        throw new Error(typeof body?.detail === "string" ? body.detail : `保存失败（HTTP ${resp.status}）`);
      }
      const saved: SharedModuleRecord = await resp.json();
      setModules((prev) => {
        const next = [saved, ...prev.filter((m) => m.name !== saved.name)];
        next.sort((a, b) => a.name.localeCompare(b.name));
        return next;
      });
      onChanged?.();

      // Anti-race guard: do not clobber newer edits or jump back if user switched modules mid-save
      if (selectedNameRef.current !== saveEntityKey) {
        return;
      }
      if (draftRevRef.current === saveDraftRev) {
        applySelectModule(saved);
        setNoticeMsg(`已保存 shared.${saved.name} (v${saved.version})。`);
      } else {
        selectedNameRef.current = saved.name;
        setSelectedName(saved.name);
        setLoadedVersion(saved.version);
        setNoticeMsg(`已保存 shared.${saved.name} (v${saved.version})，检测到保存期间有新修改，请再次保存。`);
      }
    } catch (err) {
      if (selectedNameRef.current === saveEntityKey) {
        setErrorMsg(err instanceof Error ? err.message : "保存共享模块失败。");
      }
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async (force = false) => {
    if (!activeModule || deleting) return;
    setDeleting(true);
    setErrorMsg("");
    setNoticeMsg("");
    setPendingAction(null);
    const removedName = activeModule.name;
    try {
      const qs = force ? "?force=true" : "";
      const resp = await csrfFetch(`/api/actuator/desktop/shared-modules/${encodeURIComponent(removedName)}${qs}`, {
        method: "DELETE",
      });
      if (resp.status === 409 && !force) {
        const body = await resp.json().catch(() => null);
        if (Array.isArray(body?.referencedBy)) {
          setModules((prev) =>
            prev.map((m) => (m.name === removedName ? { ...m, referencedBy: body.referencedBy } : m)),
          );
        }
        setConfirmDelete(false);
        setForceDeleteReady(true);
        setErrorMsg(
          typeof body?.detail === "string"
            ? body.detail
            : `共享模块「${removedName}」仍被流程引用，无法直接删除。`,
        );
        return;
      }
      if (!resp.ok) {
        const body = await resp.json().catch(() => null);
        throw new Error(typeof body?.detail === "string" ? body.detail : `删除失败（HTTP ${resp.status}）`);
      }
      const remaining = modules.filter((m) => m.name !== removedName);
      setModules(remaining);
      setConfirmDelete(false);
      setForceDeleteReady(false);
      if (selectedNameRef.current === removedName) {
        if (remaining.length > 0) {
          applySelectModule(remaining[0]);
        } else {
          applyStartNewModule();
        }
        setNoticeMsg(`已删除共享模块「${removedName}」。`);
      }
      onChanged?.();
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : "删除共享模块失败。");
    } finally {
      setDeleting(false);
    }
  };

  const handleCodeKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Tab") {
      e.preventDefault();
      const target = e.currentTarget;
      const start = target.selectionStart;
      const end = target.selectionEnd;
      const next = code.slice(0, start) + "    " + code.slice(end);
      bumpDraftRev();
      setCode(next);
      window.requestAnimationFrame(() => {
        target.selectionStart = target.selectionEnd = start + 4;
      });
    } else if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "s") {
      e.preventDefault();
      if (!saving && cleanName && !nameError && isDirty) void handleSave();
    }
  };

  return createPortal(
    <div
      className="cf-portal-backdrop"
      role="presentation"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) handleRequestClose();
      }}
    >
      <div className="cf-portal-modal cf-portal-modal-lg" role="dialog" aria-modal="true" aria-label="共享模块">
        <header className="cf-portal-header">
          <div className="cf-portal-title">
            <span className="cf-portal-icon"><Code2 size={17} /></span>
            <h2>共享模块</h2>
            <span className="cf-chip-muted tabular-nums">{modules.length} 个模块</span>
            {isDirty && <span className="cf-pill cf-pill-warning">未保存</span>}
          </div>
          <StudioButton type="button" className="studio-icon-button" aria-label="关闭共享模块" onClick={handleRequestClose}>
            <X size={16} />
          </StudioButton>
        </header>

        {pendingAction && (
          <div className="px-4 pt-3 shrink-0">
            <div className="cf-confirm-inline" role="alert">
              <span>当前模块存在未保存修改，确认{pendingAction.label}？</span>
              <div className="flex items-center gap-2 shrink-0">
                <StudioButton type="button" className="studio-button !min-h-7 !px-2.5" onClick={() => setPendingAction(null)}>
                  继续编辑
                </StudioButton>
                <StudioButton
                  type="button"
                  className="studio-button workflow-delete-confirm !min-h-7 !px-2.5"
                  onClick={() => {
                    const fn = pendingAction.run;
                    setPendingAction(null);
                    fn();
                  }}
                >
                  放弃修改
                </StudioButton>
              </div>
            </div>
          </div>
        )}

        <div className="cf-portal-body">
          <div className="cf-split-pane">
            <aside className="cf-split-sidebar" aria-label="模块列表">
              <div className="cf-split-sidebar-head">
                <div className="cf-mini-search">
                  <Search size={13} />
                  <input
                    type="text"
                    value={search}
                    placeholder="搜索模块…"
                    aria-label="搜索共享模块"
                    onChange={(e) => setSearch(e.target.value)}
                  />
                </div>
                <StudioButton
                  type="button"
                  className="studio-button primary-button !min-h-7 !px-2.5 shrink-0"
                  onClick={() => guardDirty("放弃未保存更改并新建模块", applyStartNewModule)}
                >
                  <Plus size={13} />
                  <span>新建模块</span>
                </StudioButton>
              </div>

              <div className="cf-split-list">
                {loading ? (
                  <div className="cf-inline-state" role="status">
                    <Loader2 size={14} className="animate-spin" />
                    <span>读取中…</span>
                  </div>
                ) : loadError ? (
                  <div className="cf-inline-error flex-col" role="alert">
                    <div className="flex items-center gap-1.5">
                      <AlertCircle size={14} />
                      <span>{loadError}</span>
                    </div>
                    <StudioButton
                      type="button"
                      className="studio-button !min-h-7 !px-2.5 mt-1"
                      onClick={() => void fetchModules()}
                    >
                      <RefreshCw size={12} />
                      <span>重试</span>
                    </StudioButton>
                  </div>
                ) : filteredModules.length === 0 ? (
                  <div className="cf-inline-empty" role="status">
                    <Code2 size={18} />
                    <span>{modules.length ? "没有匹配的模块" : "暂无共享模块"}</span>
                  </div>
                ) : (
                  filteredModules.map((mod) => (
                    <button
                      key={mod.name}
                      type="button"
                      className="cf-list-item"
                      data-active={selectedName === mod.name}
                      onClick={() => {
                        if (selectedName === mod.name) return;
                        guardDirty(`放弃未保存更改并切换到「${mod.name}」`, () => applySelectModule(mod));
                      }}
                    >
                      <div className="cf-list-item-top">
                        <strong className="font-mono truncate">{mod.name}</strong>
                        <span className="cf-chip-muted tabular-nums">v{mod.version}</span>
                      </div>
                      {mod.description && <p className="cf-list-item-desc">{mod.description}</p>}
                      <div className="cf-list-item-meta">
                        <span>引用流程：{mod.referencedBy.length}</span>
                      </div>
                    </button>
                  ))
                )}
              </div>
            </aside>

            <section className="cf-split-editor" aria-label="共享模块编辑器">
              <div className="cf-editor-head">
                <div className="min-w-0">
                  <h3>{activeModule ? `shared.${activeModule.name}` : "新建共享模块"}</h3>
                  {cleanName && !nameError && (
                    <code className="cf-usage-code">from shared.{cleanName} import ...</code>
                  )}
                </div>
                <div className="flex items-center gap-2 shrink-0">
                  {activeModule && !confirmDelete && (
                    <StudioButton
                      type="button"
                      className="studio-button !text-[var(--danger)]"
                      disabled={saving || deleting}
                      onClick={() => setConfirmDelete(true)}
                    >
                      <Trash2 size={13} />
                      <span>删除</span>
                    </StudioButton>
                  )}
                  <StudioButton
                    type="button"
                    className="studio-button primary-button"
                    disabled={saving || deleting || !cleanName || Boolean(nameError) || !isDirty}
                    onClick={() => void handleSave()}
                  >
                    {saving ? <Loader2 size={13} className="animate-spin" /> : <Save size={13} />}
                    <span>{saving ? "保存中…" : "保存"}</span>
                  </StudioButton>
                </div>
              </div>

              {(errorMsg || noticeMsg) && (
                <div className={`cf-alert-bar ${errorMsg ? "is-error" : "is-success"}`} role="status">
                  {errorMsg ? <AlertCircle size={14} /> : <CheckCircle2 size={14} />}
                  <span className="flex-1 min-w-0">{errorMsg || noticeMsg}</span>
                  {conflictState && (
                    <div className="flex items-center gap-1.5 shrink-0">
                      <StudioButton
                        type="button"
                        className="studio-button !min-h-6 !px-2"
                        onClick={() => void handleCopyLocalCode()}
                      >
                        <Copy size={12} />
                        <span>复制本地代码</span>
                      </StudioButton>
                      <StudioButton
                        type="button"
                        className="studio-button !min-h-6 !px-2"
                        onClick={() => {
                          const targetName = activeModule?.name || cleanName;
                          guardDirty(`覆盖本地编辑并加载「${targetName}」最新版本`, () => {
                            void fetchModules(targetName);
                          });
                        }}
                      >
                        <RefreshCw size={12} />
                        <span>加载最新</span>
                      </StudioButton>
                    </div>
                  )}
                  {forceDeleteReady && activeModule && (
                    <StudioButton
                      type="button"
                      className="studio-button workflow-delete-confirm !min-h-6 !px-2 shrink-0"
                      disabled={deleting}
                      onClick={() => void handleDelete(true)}
                    >
                      <span>{deleting ? "删除中…" : "强制删除"}</span>
                    </StudioButton>
                  )}
                </div>
              )}

              {confirmDelete && activeModule && (
                <div className="cf-confirm-bar" role="alert">
                  <span>
                    {activeModule.referencedBy.length > 0
                      ? `「${activeModule.name}」正被 ${activeModule.referencedBy.length} 个流程引用（${activeModule.referencedBy.map((r) => r.ruleName).slice(0, 3).join("、")}），删除后这些流程运行将报错。确认删除？`
                      : `确认删除共享模块「${activeModule.name}」？`}
                  </span>
                  <div className="flex items-center gap-2 shrink-0">
                    <StudioButton
                      type="button"
                      className="studio-button"
                      disabled={deleting}
                      onClick={() => {
                        setConfirmDelete(false);
                        setForceDeleteReady(false);
                      }}
                    >
                      取消
                    </StudioButton>
                    <StudioButton
                      type="button"
                      className="studio-button workflow-delete-confirm"
                      disabled={deleting}
                      onClick={() => void handleDelete(false)}
                    >
                      {deleting ? "删除中…" : "确认删除"}
                    </StudioButton>
                  </div>
                </div>
              )}

              <div className="cf-form-scroll">
                <div className="cf-form-grid-2">
                  <div className="cf-field">
                    <label htmlFor="shared-mod-name">模块名 *</label>
                    <input
                      id="shared-mod-name"
                      type="text"
                      className="desktop-field-input font-mono"
                      value={nameInput}
                      disabled={Boolean(activeModule)}
                      placeholder="例如：lxa_client"
                      onChange={(e) => {
                        bumpDraftRev();
                        setNameInput(e.target.value);
                      }}
                    />
                    {nameError && <span className="cf-field-error">{nameError}</span>}
                  </div>
                  <div className="cf-field">
                    <label htmlFor="shared-mod-desc">模块说明</label>
                    <input
                      id="shared-mod-desc"
                      type="text"
                      className="desktop-field-input"
                      value={description}
                      placeholder="简述功能（可选）"
                      onChange={(e) => {
                        bumpDraftRev();
                        setDescription(e.target.value);
                      }}
                    />
                  </div>
                </div>

                {activeModule && activeModule.referencedBy.length > 0 && (
                  <div className="cf-refs-strip">
                    <span className="cf-meta-text">引用流程：</span>
                    {activeModule.referencedBy.map((ref) => (
                      <span key={ref.ruleId} className="cf-chip-accent">{ref.ruleName}</span>
                    ))}
                  </div>
                )}

                <div className="cf-field cf-code-field">
                  <div className="flex items-center justify-between gap-2">
                    <label htmlFor="shared-mod-code">Python 源码</label>
                    <span className="cf-meta-text tabular-nums">{code.split("\n").length} 行 · Ctrl+S 保存</span>
                  </div>
                  <textarea
                    id="shared-mod-code"
                    className="cf-code-editor"
                    spellCheck={false}
                    value={code}
                    onKeyDown={handleCodeKeyDown}
                    onChange={(e) => {
                      bumpDraftRev();
                      setCode(e.target.value);
                    }}
                  />
                </div>
              </div>
            </section>
          </div>
        </div>
      </div>
    </div>,
    document.body,
  );
}
