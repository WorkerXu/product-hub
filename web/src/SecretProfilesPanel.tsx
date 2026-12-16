import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertCircle,
  CheckCircle2,
  Eye,
  EyeOff,
  KeyRound,
  Loader2,
  Plus,
  RefreshCw,
  Save,
  Trash2,
} from "lucide-react";
import { StudioButton } from "@/components/ui/StudioButton";
import type { SecretProfileRecord } from "./codeFlowTypes";
import { csrfFetch } from "./csrfClient";

const SECRET_NAME_RE = /^[a-zA-Z][a-zA-Z0-9_.-]{0,63}$/;

interface FieldDraftRow {
  rowId: string;
  key: string;
  value: string;
  existingKey: string | null;
  maskedPreview: string | null;
  revealed: boolean;
}

function makeRowId() {
  return `f_${Math.random().toString(36).slice(2, 9)}`;
}

function defaultNewRows(): FieldDraftRow[] {
  return [{ rowId: makeRowId(), key: "apiKey", value: "", existingKey: null, maskedPreview: null, revealed: false }];
}

function profileToRows(profile: SecretProfileRecord): FieldDraftRow[] {
  const names = profile.fieldNames.length
    ? profile.fieldNames
    : Object.keys(profile.maskedFields ?? {});
  if (names.length === 0) {
    return [{ rowId: makeRowId(), key: "", value: "", existingKey: null, maskedPreview: null, revealed: false }];
  }
  return names.map((key) => ({
    rowId: makeRowId(),
    key,
    value: "",
    existingKey: key,
    maskedPreview: profile.maskedFields?.[key] ?? (profile.configuredFields?.includes(key) ? "••••" : null),
    revealed: false,
  }));
}

function draftFingerprint(
  name: string,
  description: string,
  rows: FieldDraftRow[],
  deletedFields: string[],
): string {
  return JSON.stringify({
    name: name.trim(),
    description: description.trim(),
    rows: rows.map((r) => ({ k: r.key, v: r.value, e: r.existingKey })),
    deleted: [...deletedFields].sort(),
  });
}

export function SecretProfilesPanel({
  onChanged,
  onDirtyChange,
}: {
  onChanged?: () => void;
  onDirtyChange?: (dirty: boolean) => void;
}) {
  const [profiles, setProfiles] = useState<SecretProfileRecord[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [selectedId, setSelectedId] = useState<string | "__new__">("__new__");

  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [rows, setRows] = useState<FieldDraftRow[]>(() => defaultNewRows());
  const [deletedFields, setDeletedFields] = useState<string[]>([]);
  const [savedFingerprint, setSavedFingerprint] = useState<string>(() =>
    draftFingerprint("", "", defaultNewRows(), []),
  );

  const [saving, setSaving] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [pendingNav, setPendingNav] = useState<{ label: string; run: () => void } | null>(null);
  const [errorMsg, setErrorMsg] = useState("");
  const [noticeMsg, setNoticeMsg] = useState("");

  const fetchSeq = useRef(0);
  const selectedIdRef = useRef<string | "__new__">(selectedId);
  selectedIdRef.current = selectedId;
  const draftRevRef = useRef(0);
  const bumpDraftRev = () => {
    draftRevRef.current += 1;
  };

  const applySelectProfile = useCallback((profile: SecretProfileRecord) => {
    bumpDraftRev();
    const nextRows = profileToRows(profile);
    const desc = profile.description || "";
    selectedIdRef.current = profile.id;
    setSelectedId(profile.id);
    setName(profile.name);
    setDescription(desc);
    setRows(nextRows);
    setDeletedFields([]);
    setSavedFingerprint(draftFingerprint(profile.name, desc, nextRows, []));
    setConfirmDelete(false);
    setPendingNav(null);
    setErrorMsg("");
    setNoticeMsg("");
  }, []);

  const applyStartNewProfile = useCallback(() => {
    bumpDraftRev();
    const nextRows = defaultNewRows();
    selectedIdRef.current = "__new__";
    setSelectedId("__new__");
    setName("");
    setDescription("");
    setRows(nextRows);
    setDeletedFields([]);
    setSavedFingerprint(draftFingerprint("", "", nextRows, []));
    setConfirmDelete(false);
    setPendingNav(null);
    setErrorMsg("");
    setNoticeMsg("");
  }, []);

  const isDirty = useMemo(
    () => draftFingerprint(name, description, rows, deletedFields) !== savedFingerprint,
    [name, description, rows, deletedFields, savedFingerprint],
  );

  useEffect(() => {
    onDirtyChange?.(isDirty);
  }, [isDirty, onDirtyChange]);

  useEffect(() => {
    return () => {
      onDirtyChange?.(false);
    };
  }, [onDirtyChange]);

  const guardDirty = useCallback(
    (label: string, action: () => void) => {
      if (!isDirty) {
        setPendingNav(null);
        action();
        return;
      }
      setPendingNav({ label, run: action });
    },
    [isDirty],
  );

  const fetchProfiles = useCallback(async (preferredNameOrId?: string, signal?: AbortSignal) => {
    const seq = ++fetchSeq.current;
    setLoading(true);
    setLoadError("");
    try {
      const resp = await csrfFetch("/api/actuator/desktop/secrets", { cache: "no-store", signal });
      if (!resp.ok) {
        const body = await resp.json().catch(() => null);
        throw new Error(typeof body?.detail === "string" ? body.detail : `加载凭据失败（HTTP ${resp.status}）`);
      }
      const data = await resp.json();
      if (seq !== fetchSeq.current || signal?.aborted) return;
      const list: SecretProfileRecord[] = Array.isArray(data?.secrets) ? data.secrets : [];
      setProfiles(list);
      if (preferredNameOrId) {
        const target = list.find((p) => p.id === preferredNameOrId || p.name === preferredNameOrId);
        if (target) {
          applySelectProfile(target);
          return;
        }
      }
      if (list.length > 0 && selectedIdRef.current === "__new__" && !name.trim()) {
        applySelectProfile(list[0]);
      } else if (list.length === 0) {
        applyStartNewProfile();
      }
    } catch (err) {
      if (signal?.aborted || seq !== fetchSeq.current) return;
      setLoadError(err instanceof Error ? err.message : "无法读取 API 凭据列表。");
    } finally {
      if (seq === fetchSeq.current && !signal?.aborted) {
        setLoading(false);
      }
    }
  }, [applySelectProfile, applyStartNewProfile, name]);

  useEffect(() => {
    const ctrl = new AbortController();
    void fetchProfiles(undefined, ctrl.signal);
    return () => ctrl.abort();
    // Load once on mount; explicit reloads happen on save/delete/retry
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const activeProfile = selectedId === "__new__"
    ? null
    : profiles.find((p) => p.id === selectedId) ?? null;

  const trimmedName = name.trim();
  const nameInvalid = trimmedName.length > 0 && !SECRET_NAME_RE.test(trimmedName);

  const handleRemoveRow = (row: FieldDraftRow) => {
    bumpDraftRev();
    if (row.existingKey) {
      setDeletedFields((prev) => (prev.includes(row.existingKey!) ? prev : [...prev, row.existingKey!]));
    }
    setRows((prev) => prev.filter((item) => item.rowId !== row.rowId));
  };

  const handleSave = async () => {
    setErrorMsg("");
    setNoticeMsg("");
    setPendingNav(null);
    if (!trimmedName) {
      setErrorMsg("请填写凭据名称。");
      return;
    }
    if (!SECRET_NAME_RE.test(trimmedName)) {
      setErrorMsg("凭据名称须以字母开头，仅含字母、数字、下划线、点或短横线。");
      return;
    }

    const fieldsPayload: Record<string, string> = {};
    const deleteSet = new Set(deletedFields);
    const seenKeys = new Set<string>();

    for (const row of rows) {
      const k = row.key.trim();
      if (!k) continue;
      if (seenKeys.has(k)) {
        setErrorMsg(`字段名「${k}」重复，请检查。`);
        return;
      }
      seenKeys.add(k);

      if (row.existingKey && row.existingKey !== k) {
        if (!row.value.trim()) {
          setErrorMsg(`字段「${row.existingKey}」改名为「${k}」后需重新填写密钥值。`);
          return;
        }
        deleteSet.add(row.existingKey);
        fieldsPayload[k] = row.value;
      } else if (row.value !== "") {
        fieldsPayload[k] = row.value;
        deleteSet.delete(k);
      } else if (!row.existingKey) {
        continue;
      }
    }

    if (!activeProfile && Object.keys(fieldsPayload).length === 0) {
      setErrorMsg("新建凭据至少填写一个非空字段。");
      return;
    }

    const saveEntityKey = selectedIdRef.current;
    const saveDraftRev = draftRevRef.current;
    const isCreate = !activeProfile;

    setSaving(true);
    try {
      const resp = isCreate
        ? await csrfFetch("/api/actuator/desktop/secrets", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              name: trimmedName,
              description: description.trim(),
              fields: fieldsPayload,
              createOnly: true,
            }),
          })
        : await csrfFetch(`/api/actuator/desktop/secrets/${encodeURIComponent(activeProfile.id)}`, {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              name: trimmedName,
              description: description.trim(),
              fields: fieldsPayload,
              deleteFields: Array.from(deleteSet),
            }),
          });
      if (resp.status === 409) {
        const body = await resp.json().catch(() => null);
        if (selectedIdRef.current === saveEntityKey) {
          setErrorMsg(
            typeof body?.detail === "string"
              ? body.detail
              : `凭据名称「${trimmedName}」已存在，请更换名称或从左侧选择已有凭据进行编辑。`,
          );
        }
        return;
      }
      if (!resp.ok) {
        const body = await resp.json().catch(() => null);
        throw new Error(typeof body?.detail === "string" ? body.detail : `保存失败（HTTP ${resp.status}）`);
      }
      const saved: SecretProfileRecord = await resp.json();
      setProfiles((prev) => {
        const next = [saved, ...prev.filter((p) => p.id !== saved.id)];
        next.sort((a, b) => a.name.localeCompare(b.name));
        return next;
      });
      onChanged?.();

      // Anti-race guard: only re-hydrate editor if user did not switch item or keep typing during save
      if (selectedIdRef.current !== saveEntityKey) {
        return;
      }
      if (draftRevRef.current === saveDraftRev) {
        applySelectProfile(saved);
        setNoticeMsg(`已加密保存凭据「${saved.name}」。`);
      } else {
        selectedIdRef.current = saved.id;
        setSelectedId(saved.id);
        setSavedFingerprint(draftFingerprint(saved.name, saved.description || "", profileToRows(saved), []));
        setNoticeMsg(`已保存「${saved.name}」，但检测到保存期间有新修改，请再次保存以同步最新改动。`);
      }
    } catch (err) {
      if (selectedIdRef.current === saveEntityKey) {
        setErrorMsg(err instanceof Error ? err.message : "保存凭据失败。");
      }
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async () => {
    if (!activeProfile || deleting) return;
    setDeleting(true);
    setErrorMsg("");
    setNoticeMsg("");
    setPendingNav(null);
    const deletingId = activeProfile.id;
    const deletedName = activeProfile.name;
    try {
      const resp = await csrfFetch(`/api/actuator/desktop/secrets/${encodeURIComponent(deletingId)}`, {
        method: "DELETE",
      });
      if (!resp.ok) {
        const body = await resp.json().catch(() => null);
        throw new Error(typeof body?.detail === "string" ? body.detail : `删除失败（HTTP ${resp.status}）`);
      }
      const remaining = profiles.filter((p) => p.id !== deletingId);
      setProfiles(remaining);
      setConfirmDelete(false);
      if (selectedIdRef.current === deletingId) {
        if (remaining.length > 0) {
          applySelectProfile(remaining[0]);
        } else {
          applyStartNewProfile();
        }
        setNoticeMsg(`已删除凭据「${deletedName}」。`);
      }
      onChanged?.();
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : "删除凭据失败。");
    } finally {
      setDeleting(false);
    }
  };

  return (
    <div className="cf-split-pane">
      <aside className="cf-split-sidebar" aria-label="API 凭据列表">
        <div className="cf-split-sidebar-head">
          <span className="cf-section-label">已存凭据 ({profiles.length})</span>
          <StudioButton
            type="button"
            className="studio-button primary-button !min-h-7 !px-2.5"
            onClick={() => guardDirty("放弃未保存更改并新建凭据", applyStartNewProfile)}
          >
            <Plus size={13} />
            <span>新建</span>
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
                onClick={() => void fetchProfiles()}
              >
                <RefreshCw size={12} />
                <span>重试</span>
              </StudioButton>
            </div>
          ) : profiles.length === 0 ? (
            <div className="cf-inline-empty" role="status">
              <KeyRound size={18} />
              <span>暂无 API 凭据</span>
            </div>
          ) : (
            profiles.map((prof) => {
              const active = selectedId === prof.id;
              return (
                <button
                  key={prof.id}
                  type="button"
                  className="cf-list-item"
                  data-active={active}
                  onClick={() => {
                    if (selectedId === prof.id) return;
                    guardDirty(`放弃未保存更改并切换到「${prof.name}」`, () => applySelectProfile(prof));
                  }}
                >
                  <div className="cf-list-item-top">
                    <strong className="truncate">{prof.name}</strong>
                    <span className="cf-chip-muted tabular-nums">{prof.fieldNames.length} 字段</span>
                  </div>
                  {prof.description && <p className="cf-list-item-desc">{prof.description}</p>}
                  {prof.fieldNames.length > 0 && (
                    <div className="cf-list-item-masks">
                      {prof.fieldNames.slice(0, 2).map((fk) => (
                        <code key={fk}>
                          {fk}: {prof.maskedFields?.[fk] || "••••"}
                        </code>
                      ))}
                    </div>
                  )}
                </button>
              );
            })
          )}
        </div>
      </aside>

      <section className="cf-split-editor" aria-label="API 凭据编辑">
        <div className="cf-editor-head">
          <div className="min-w-0">
            <div className="flex items-center gap-2 flex-wrap">
              <h3>{activeProfile ? `编辑凭据 · ${activeProfile.name}` : "新建 API 凭据"}</h3>
              {isDirty && <span className="cf-pill cf-pill-warning">未保存</span>}
            </div>
            {trimmedName && !nameInvalid && (
              <code className="cf-usage-code">ctx.secrets.get("{trimmedName}")</code>
            )}
          </div>
          <div className="flex items-center gap-2">
            {activeProfile && !confirmDelete && (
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
              disabled={saving || deleting || !trimmedName || nameInvalid || !isDirty}
              onClick={() => void handleSave()}
            >
              {saving ? <Loader2 size={13} className="animate-spin" /> : <Save size={13} />}
              <span>{saving ? "保存中…" : "保存"}</span>
            </StudioButton>
          </div>
        </div>

        {pendingNav && (
          <div className="cf-confirm-inline" role="alert">
            <span>当前凭据有未保存修改，确认{pendingNav.label}？</span>
            <div className="flex items-center gap-2 shrink-0">
              <StudioButton type="button" className="studio-button !min-h-7 !px-2.5" onClick={() => setPendingNav(null)}>
                继续编辑
              </StudioButton>
              <StudioButton
                type="button"
                className="studio-button workflow-delete-confirm !min-h-7 !px-2.5"
                onClick={() => {
                  const fn = pendingNav.run;
                  setPendingNav(null);
                  fn();
                }}
              >
                放弃修改
              </StudioButton>
            </div>
          </div>
        )}

        {(errorMsg || noticeMsg) && (
          <div className={`cf-alert-bar ${errorMsg ? "is-error" : "is-success"}`} role="status">
            {errorMsg ? <AlertCircle size={14} /> : <CheckCircle2 size={14} />}
            <span>{errorMsg || noticeMsg}</span>
          </div>
        )}

        {confirmDelete && activeProfile && (
          <div className="cf-confirm-bar" role="alert">
            <span>确认删除凭据「{activeProfile.name}」？引用该凭据的代码流将无法获取密钥。</span>
            <div className="flex items-center gap-2 shrink-0">
              <StudioButton type="button" className="studio-button" disabled={deleting} onClick={() => setConfirmDelete(false)}>
                取消
              </StudioButton>
              <StudioButton
                type="button"
                className="studio-button workflow-delete-confirm"
                disabled={deleting}
                onClick={() => void handleDelete()}
              >
                {deleting ? "删除中…" : "确认删除"}
              </StudioButton>
            </div>
          </div>
        )}

        <div className="cf-form-scroll">
          <div className="cf-form-grid-2">
            <div className="cf-field">
              <label htmlFor="secret-profile-name">凭据名称 *</label>
              <input
                id="secret-profile-name"
                type="text"
                className="desktop-field-input"
                value={name}
                placeholder="例如：lxa_api"
                onChange={(e) => {
                  bumpDraftRev();
                  setName(e.target.value);
                }}
              />
              {nameInvalid && <span className="cf-field-error">仅允许字母开头，含字母、数字、下划线、点或短横线。</span>}
            </div>
            <div className="cf-field">
              <label htmlFor="secret-profile-desc">备注说明</label>
              <input
                id="secret-profile-desc"
                type="text"
                className="desktop-field-input"
                value={description}
                placeholder="用途说明（可选）"
                onChange={(e) => {
                  bumpDraftRev();
                  setDescription(e.target.value);
                }}
              />
            </div>
          </div>

          <div className="cf-field mt-4">
            <div className="flex items-center justify-between gap-2 mb-1.5">
              <label>加密字段</label>
              <StudioButton
                type="button"
                className="studio-button !min-h-7 !px-2.5"
                onClick={() => {
                  bumpDraftRev();
                  setRows((prev) => [
                    ...prev,
                    { rowId: makeRowId(), key: "", value: "", existingKey: null, maskedPreview: null, revealed: false },
                  ]);
                }}
              >
                <Plus size={12} />
                <span>添加字段</span>
              </StudioButton>
            </div>

            <div className="cf-kv-table">
              {rows.length === 0 ? (
                <div className="cf-inline-empty">暂无字段，点击「添加字段」新增。</div>
              ) : (
                rows.map((row) => (
                  <div key={row.rowId} className="cf-kv-row">
                    <input
                      type="text"
                      className="desktop-field-input font-mono"
                      aria-label="字段名"
                      placeholder="字段名，如 apiKey"
                      value={row.key}
                      onChange={(e) => {
                        bumpDraftRev();
                        const nextKey = e.target.value;
                        setRows((prev) =>
                          prev.map((item) => (item.rowId === row.rowId ? { ...item, key: nextKey } : item)),
                        );
                      }}
                    />
                    <div className="cf-secret-input-wrap">
                      <input
                        type={row.revealed ? "text" : "password"}
                        className="desktop-field-input font-mono"
                        aria-label={`字段 ${row.key || "新字段"} 值`}
                        placeholder={
                          row.maskedPreview
                            ? `已加密 (${row.maskedPreview})，留空不变`
                            : "输入密钥值"
                        }
                        value={row.value}
                        onChange={(e) => {
                          bumpDraftRev();
                          const nextVal = e.target.value;
                          setRows((prev) =>
                            prev.map((item) => (item.rowId === row.rowId ? { ...item, value: nextVal } : item)),
                          );
                        }}
                      />
                      <StudioButton
                        type="button"
                        className="studio-icon-button !w-7 !h-7"
                        aria-label={row.revealed ? "隐藏值" : "显示值"}
                        onClick={() =>
                          setRows((prev) =>
                            prev.map((item) => (item.rowId === row.rowId ? { ...item, revealed: !item.revealed } : item)),
                          )
                        }
                      >
                        {row.revealed ? <EyeOff size={13} /> : <Eye size={13} />}
                      </StudioButton>
                    </div>
                    <StudioButton
                      type="button"
                      className="studio-icon-button !w-8 !h-8 hover:!text-[var(--danger)]"
                      aria-label={`移除字段 ${row.key || ""}`}
                      onClick={() => handleRemoveRow(row)}
                    >
                      <Trash2 size={13} />
                    </StudioButton>
                  </div>
                ))
              )}
            </div>
            {deletedFields.length > 0 && (
              <p className="cf-meta-text mt-2">
                保存后将移除字段：{deletedFields.join("、")}
              </p>
            )}
          </div>
        </div>
      </section>
    </div>
  );
}
