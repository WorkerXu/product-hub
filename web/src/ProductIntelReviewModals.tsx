import { useEffect, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { X } from "lucide-react";
import { StudioButton } from "@/components/ui/StudioButton";
import { ProductIntelError } from "./productIntelApiClient";
import { reviewPath, startRelease, useDebounced, useReviewRequest } from "./productIntelReviewApi";
import { fieldName } from "./ProductIntelReviewRowDetail";
import type { Candidate, CandidateDetail, Concept, Decision, Preview, Release, ReleaseScope, ReviewJob } from "./productIntelReviewTypes";
import type { ReviewSession } from "./useReviewSession";

function Dialog({ title, id, close, children, footer, busy }: {
  title: string; id: string; close: () => void; children: ReactNode; footer?: ReactNode; busy?: boolean;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const element = ref.current!;
    element.showModal();
    return () => element.close();
  }, []);
  return createPortal(
    <dialog ref={ref} className="review-dialog workbench-modal" aria-label={title} data-testid={`review-${id}`}
      onCancel={event => { event.preventDefault(); if (!busy) close(); }}>
      <header className="review-line">
        <h3>{title}</h3>
        <button aria-label="关闭" onClick={close} disabled={busy}><X size={18} /></button>
      </header>
      <div className="review-dialog-body review-stack">{children}</div>
      {footer && <footer className="review-actions">{footer}</footer>}
    </dialog>, document.body,
  );
}

export function RequestError({ error, retry }: { error: Error; retry: () => void }) {
  return <div className="review-warning is-error" role="alert">
    {error.message} <button onClick={retry}>重试</button>
  </div>;
}

function ScopeChoices({ title, values, value, change, fields }: {
  title: string; values: string[]; value: string[]; change: (selected: string[]) => void; fields?: boolean;
}) {
  return <fieldset className="review-actions">
    <legend>{title}</legend>
    {values.map(name => <label key={name}>
      <input type="checkbox" checked={value.includes(name)}
        onChange={e => change(e.target.checked ? [...value, name] : value.filter(item => item !== name))} />
      {fields ? fieldName(name) : name}
    </label>)}
  </fieldset>;
}

function limits(rows: Candidate[], detail?: CandidateDetail) {
  const samples = detail?.representativeSamples ?? [];
  const categories = rows.flatMap(row => row.applicableCategories);
  const fields = rows.flatMap(row => row.allowedFields);
  for (const sample of samples) {
    if (sample.category) categories.push(sample.category);
    if (sample.sourceField) fields.push(sample.sourceField);
  }
  return { categories: [...new Set(categories)], fields: [...new Set(fields)] };
}

export function ConceptDialog({ create, profileId, rows, busy, close, submit, feedback, initialReason }: {
  create: boolean; profileId: string; rows: Candidate[]; busy: boolean; close: () => void;
  submit: (decision: Decision, reason: string) => void; feedback?: ReactNode; initialReason: string;
}) {
  const [creating, setCreating] = useState(create);
  const [name, setName] = useState("");
  const search = useDebounced(name.trim());
  const [chosen, setChosen] = useState("");
  const [reason, setReason] = useState(initialReason);
  const [categories, setCategories] = useState<string[]>();
  const [fields, setFields] = useState<string[]>();
  const first = rows[0];
  const { attrCode, brandScope, suggestedTargetConceptId } = first;
  const missing = rows.find(row => !row.applicableCategories.length || !row.allowedFields.length);
  const detail = useReviewRequest<CandidateDetail>(creating && missing
    ? reviewPath("candidates/" + encodeURIComponent(missing.id), profileId) : null);
  const scope = limits(rows, detail.data);
  const cats = categories ?? scope.categories;
  const sources = fields ?? scope.fields;
  const { data, error, retry, pending } = useReviewRequest<{ concepts: Concept[]; total: number }>(
    reviewPath("concepts", profileId, { attrCode, brandScope, suggestedConceptId: suggestedTargetConceptId, q: search, limit: 200 }),
  );
  const searching = pending || name.trim() !== search;
  const matches = data?.concepts.filter(c => c.attrCode === attrCode && c.brandScope === brandScope) ?? [];
  const valid = creating
    ? name.trim() && reason.trim() && cats.length && (!scope.fields.length || sources.length) && !detail.pending && !detail.error
    : matches.some(c => c.conceptId === chosen);
  const title = creating ? "批准并新建概念" : "指定到已有概念";
  function confirm() {
    if (!valid || searching || busy) return;
    if (creating) {
      submit({ action: "create", canonicalName: name.trim(), applicableCategories: cats, allowedFields: sources }, reason.trim());
    } else submit({ action: "assign", targetConceptId: chosen }, reason);
  }
  return (
    <Dialog title={title} id={creating ? "create" : "assign"} close={close} busy={busy}
      footer={<>
        <StudioButton className="studio-button" onClick={close} disabled={busy}>取消</StudioButton>
        <StudioButton className="studio-button primary-button" onClick={confirm}
          disabled={busy || !valid || searching || !!error}>{busy ? "提交中…" : creating ? "确认批准并新建" : "确认指定"}</StudioButton>
      </>}>
      <div className="review-muted">{first.attrLabel} · {first.brandLabel || "不限品牌"} · 已选 {rows.length} 条</div>
      <fieldset className="review-stack" disabled={busy}>
        <label className="review-stack">{creating ? "标准名" : "搜索标准名或别名"}
          <input autoFocus required={creating} value={name} onChange={e => { setName(e.target.value); setChosen(""); }} />
        </label>
        {creating && <>
          <p>仅用于当前方案，发布后生效，可回滚。</p>
          {detail.pending ? <p role="status">正在读取品类和字段…</p> : detail.error
            ? <RequestError error={detail.error} retry={detail.retry} />
            : <>
              <ScopeChoices title="适用品类" values={scope.categories.length ? scope.categories : ["腕表", "箱包", "首饰", "服装", "鞋靴", "配饰"]}
                value={cats} change={setCategories} />
              {scope.fields.length
                ? <ScopeChoices title="限定字段" fields values={scope.fields} value={sources} change={setFields} />
                : <p>限定字段由方案按候选来源确定</p>}
            </>}
        </>}
        {(!creating || name.trim()) && (
          searching ? <p role="status">正在查找概念…</p> : error ? <RequestError error={error} retry={retry} />
            : matches.length ? <>
              {creating && <p className="review-warning">发现相似概念，请核对是否为同一写法。</p>}
              <div className="review-concepts">
                {matches.map(c => <label key={c.conceptId} className="review-choice">
                  {!creating && <input type="radio" name="concept" checked={chosen === c.conceptId} onChange={() => setChosen(c.conceptId)} />}
                  <span><strong>{c.canonicalName}</strong>
                    {c.conceptId === suggestedTargetConceptId && <span className="review-badge">建议目标</span>}
                    <small>{({ public_lexicon: "公开词表", profile_active: "方案自定义", profile_staged: "方案自定义 · 待发布" })[c.source]}
                      {c.aliases?.length ? " · " + c.aliases.join("、") : ""}</small>
                  </span>
                  {creating && <button onClick={() => { setCreating(false); setChosen(c.conceptId); }}>改为指定</button>}
                </label>)}
                {data && data.total > matches.length && <p>共 {data.total} 个概念，请细化搜索。</p>}
              </div>
            </> : <p className="review-muted">{creating ? "未找到相似概念" : "没有匹配的概念"}</p>
        )}
        <label className="review-stack">{creating ? "新建理由（必填）" : "审核理由（选填）"}
          <textarea value={reason} maxLength={1000} required={creating} onChange={e => setReason(e.target.value)} />
        </label>
      </fieldset>
      {feedback}
    </Dialog>
  );
}

type Labels = { brands: Record<string, string>; attrs: Record<string, string> };

function Impact({ preview, labels }: { preview: Preview; labels: Labels }) {
  const { estimated, rulesDiff, profileConceptsDiff, affectedGroupsTop } = preview;
  return <>
    {estimated && <div className="review-warning" data-testid="review-estimate">
      <strong>估算预览 · 随机抽取 {preview.sampleSize} 件，样本内变动 {preview.sampleChangedCount} 件</strong>
      <p>{preview.estimationLimitations}</p>
    </div>}
    {!!preview.pendingSpotCheckCount && <p className="review-warning">本次含 {preview.pendingSpotCheckCount} 条 AI 批准、待人抽查的候选。</p>}
    <div className="review-metrics">
      <span>扫描<strong>{preview.scannedItems} 件</strong></span>
      <span>{estimated ? "精确上限" : "待重算"}<strong>{preview.affectedUpperBound} 件</strong></span>
      <span>{estimated ? "估算变动" : "精确变动"}<strong>{estimated ? "约 " + preview.estimatedChangedItems : preview.actuallyChangedItems} 件</strong></span>
    </div>
    <p>规则新增 {rulesDiff.added} · 修改 {rulesDiff.modified} · 移除 {rulesDiff.removed}</p>
    <p>概念新增 {profileConceptsDiff.added.length} · 修改 {profileConceptsDiff.modified.length} · 移除 {profileConceptsDiff.removed.length}</p>
    {profileConceptsDiff.added.map(c => <section key={c.canonicalName + c.brandScope} className="review-box review-stack">
      <strong>{c.canonicalName} · {labels.attrs[c.attrCode] || c.attrCode} · {labels.brands[c.brandScope] || c.brandScope || "不限品牌"}</strong>
      {estimated
        ? <p>样本估算 · 候选命中 {c.sampleMatchedFromSelectedCandidatesCount} 件，标准名额外命中 {c.sampleExtraMatchedByCanonicalRuleCount} 件，估算额外约 {c.estimatedExtraMatchedByCanonicalRuleCount} 件</p>
        : <p>候选命中 {c.matchedFromSelectedCandidatesCount} 件 · 标准名额外命中 {c.extraMatchedByCanonicalRuleCount} 件</p>}
      {!!c.extraMatchedSampleItems.length && <details>
        <summary>{estimated && "样本估算 · "}额外命中样例</summary>
        {c.extraMatchedSampleItems.map(item => <p key={item.itemHash}>{item.category} · {item.sourceDataset} · {item.itemHash}</p>)}
      </details>}
    </section>)}
    <strong>涉及分组{estimated ? " · 样本估算（仅样本内计数）" : " · 精确计数"}{affectedGroupsTop.length === 50 && " · 前 50 组"}</strong>
    {!affectedGroupsTop.length && <p>{estimated ? "样本内未见分组数量变化" : "分组数量无变化"}</p>}
    {affectedGroupsTop.map(group => {
      const before = estimated ? group.sampleBeforeCount! : group.beforeCount!;
      const after = estimated ? group.sampleAfterCount! : group.afterCount!;
      return <div className="review-line" key={group.groupCode}>
        <span>{group.canonicalName} · {labels.attrs[group.attrCode] || group.attrCode}</span>
        <span>{before} → {after}（{after > before ? "+" : ""}{after - before}）</span>
      </div>;
    })}
  </>;
}

export function PreviewDialog({ scope, session, close, started, rePreview, labels }: {
  labels: Labels;
  scope: ReleaseScope; session: ReviewSession; close: () => void; started: () => void; rePreview: () => void;
}) {
  const [checked, setChecked] = useState(false);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<Error>();
  const { data, error, retry } = useReviewRequest<Preview>("/review/releases/preview", { body: JSON.stringify(scope) });
  useEffect(() => {
    if (error instanceof ProductIntelError && (error.status === 409 || error.status === 503)) session.refresh();
  }, [error, session.refresh]);
  const action = scope.mode === "publish" ? "发布" : "回滚";
  const status = session.status.data;
  const changed = status && scope.baseReleaseId !== (status.activeRelease?.releaseId ?? null);
  const canRelease = scope.mode === "publish" ? status?.permissions.canRelease : status?.permissions.canRollback;
  const allowed = canRelease && !session.status.error && (!session.locked || session.job?.status === "failed");
  async function confirm() {
    if (!data || !checked || busy || !allowed || failure || changed) return;
    setBusy(true);
    try {
      const result = await startRelease(scope, data, reason);
      session.track(result.jobId, scope.mode);
      started();
    } catch (e) {
      session.checkLock(e);
      setFailure(e as Error);
    } finally {
      setBusy(false);
    }
  }
  return <Dialog title={action + "影响预览"} id="preview" close={close} busy={busy} footer={<>
    <StudioButton className="studio-button" disabled={busy} onClick={close}>取消</StudioButton>
    {failure || changed || (error instanceof ProductIntelError && error.status === 409)
      ? <StudioButton className="studio-button primary-button" onClick={rePreview} disabled={!allowed}>重新预览</StudioButton>
      : <StudioButton className="studio-button primary-button" onClick={confirm} disabled={!checked || busy || !allowed}>
        {busy ? "提交中…" : "确认后台" + action}
      </StudioButton>}
  </>}>
    {error instanceof ProductIntelError && error.status === 409 ? <p className="review-warning is-error" role="alert">{error.message}</p>
      : error ? <RequestError error={error} retry={retry} /> : !data ? <p role="status">正在计算影响…</p> : <>
      <p>{scope.baseReleaseId ?? "首次发布"} → {data.toReleaseId}{scope.mode === "publish" && ` · ${data.approvedCandidateCount} 条候选`}</p>
      <Impact preview={data} labels={labels} />
      <label className="review-stack">{action}理由（选填）
        <input value={reason} maxLength={1000} disabled={busy} onChange={e => setReason(e.target.value)} />
      </label>
      <label><input type="checkbox" checked={checked} disabled={busy} onChange={e => setChecked(e.target.checked)} />
        已核对影响范围，{action}期间方案只读</label>
    </>}
    {(failure || changed) && <p className="review-warning is-error" role="alert">{failure?.message || "生效版本已变化，请重新预览"}</p>}
  </Dialog>;
}

function Snapshot({ profileId, releaseId }: { profileId: string; releaseId: string }) {
  const { data, error, retry } = useReviewRequest<Release>(reviewPath("releases/" + encodeURIComponent(releaseId), profileId));
  if (error) return <RequestError error={error} retry={retry} />;
  if (!data) return <p role="status">正在加载快照…</p>;
  const concepts = data.snapshot?.profileConcepts ?? [];
  const rules = data.snapshot?.approvedRules ?? [];
  return <div className="review-stack">
    <strong>自定义概念 {concepts.length} 个 · 规则 {rules.length} 条</strong>
    {concepts.map(c => <p key={c.conceptId}>{c.canonicalName} · {c.applicableCategories?.join("、")} · {c.allowedFields?.map(fieldName).join("、")}</p>)}
    {rules.map((r, i) => <p key={i}>{r.surface} → {r.targetCanonicalName} · {r.attrCode}</p>)}
  </div>;
}

export function HistoryDialog({ profileId, session, close, rollback }: {
  profileId: string; session: ReviewSession; close: () => void; rollback: (id: string) => void;
}) {
  const { data, error, retry } = useReviewRequest<{ releases: Release[] }>(reviewPath("releases", profileId), { revision: session.revision });
  const [expanded, setExpanded] = useState("");
  const current = session.status.data?.activeRelease?.releaseId;
  const recovery = session.locked && session.job?.status === "failed";
  return <Dialog title="历史版本与回滚" id="history" close={close}>
    {error ? <RequestError error={error} retry={retry} /> : !data ? <p role="status">正在读取历史版本…</p>
      : !data.releases.length ? <p>暂无历史版本</p> : data.releases.map(r =>
        <section key={r.releaseId} className="review-box review-stack">
          <div className="review-line">
            <strong>{r.releaseId} {r.releaseId === current && <span className="review-badge">当前生效</span>}</strong>
            {r.status === "failed" && <span className="review-warning">执行失败</span>}
            {(r.releaseId !== current || recovery) && r.status !== "failed" &&
              <StudioButton className="studio-button" disabled={!session.status.data?.permissions.canRollback || (session.locked && !recovery)}
                onClick={() => rollback(r.releaseId)}>预览并回滚</StudioButton>}
          </div>
          <p className="review-muted">{new Date(r.createdAt).toLocaleString()} · 词表 {r.lexiconVersion}
            {r.operator && " · " + r.operator}{r.actuallyChangedItems != null && ` · 变动 ${r.actuallyChangedItems} 件`}</p>
          {r.reason && <p>{r.reason}</p>}
          <details onToggle={event => {
              const open = event.currentTarget.open;
              setExpanded(prev => open ? r.releaseId : prev === r.releaseId ? "" : prev);
            }}
            open={expanded === r.releaseId}>
            <summary>规则与概念快照</summary>
            {expanded === r.releaseId && <Snapshot profileId={profileId} releaseId={r.releaseId} />}
          </details>
        </section>)}
  </Dialog>;
}

const phases: Record<string, string> = {
  scan: "扫描范围", recompute: "重算分组", reconcile: "核对计数", verification: "等价校验", completed: "已生效", failed: "执行失败",
};

function describeDiff(diff: string) {
  const [kind, ...detail] = diff.split(":");
  const labels: Record<string, string> = {
    group_meta_diff: "分组信息不同", member_diff: "成员不同", groups_only_in_incremental: "仅增量结果存在",
    groups_only_in_full_rebuild: "仅全量结果存在", totals_diff: "总数不同",
    a10_incremental_failed: "增量计数异常", a10_full_rebuild_failed: "全量计数异常",
  };
  const description = labels[kind] ? labels[kind] + " · " + detail.join(":") : diff;
  return description.replaceAll("drift", "偏差").replaceAll("OOV", "未归组").replaceAll("profile", "方案");
}

export function ProgressDialog({ session, close, retry, rollback }: {
  session: ReviewSession; close: () => void; retry: (job: ReviewJob) => void; rollback: () => void;
}) {
  const { job, pollError, retryPoll, status } = session;
  const failed = job?.status === "failed";
  const completed = job?.status === "completed";
  const action = job?.operation === "rollback" ? "回滚" : "发布";
  const eq = job?.equivalenceCheck;
  const canRetry = job?.operation === "rollback" ? status.data?.permissions.canRollback : status.data?.permissions.canRelease;
  return <Dialog title={failed ? job.verificationFailed ? "等价校验未通过" : action + "失败" : completed ? action + "完成" : "正在后台" + action}
    id="progress" close={close} footer={failed && <>
      <StudioButton className="studio-button" disabled={!status.data?.permissions.canRollback} onClick={rollback}>回滚</StudioButton>
      <StudioButton className="studio-button primary-button" disabled={!canRetry} onClick={() => retry(job)}>重新预览后重试</StudioButton>
    </>}>
    {pollError && <RequestError error={pollError} retry={retryPoll} />}
    {failed ? <>
      <p className="review-warning is-error">版本未切换，方案保持只读。</p>
      <p>当前生效 · {status.data?.activeRelease?.releaseId ?? job.fromReleaseId ?? "暂无"}</p>
      {eq ? <>
        <p>{eq.incrementalGroupCount != null && eq.fullRebuildGroupCount != null &&
          `增量重算 ${eq.incrementalGroupCount} 组 · 全量重建 ${eq.fullRebuildGroupCount} 组 · `}差异 {eq.diffCount} 处</p>
        {eq.diffs.map((diff, i) => <p key={i} className="review-box">{describeDiff(diff)}</p>)}
      </> : <p>{job.errorMessage && !/profile|pijob_|drift|OOV/i.test(job.errorMessage) ? job.errorMessage : "后台执行中断，请重新预览或回滚。"}</p>}
    </> : completed ? <p>{job.toReleaseId} 已生效 · 变动 {job.actuallyChangedItems ?? 0} 件</p> : <>
      <span>{phases[job?.phase ?? ""] ?? "准备中"} {job?.totalChunks ? ` · ${job.chunksProcessed}/${job.totalChunks} 块` : ""}</span>
      <progress aria-label={action + "进度"} max={job?.total || 1} value={job?.total ? job.processed : undefined} />
      {!!job?.total && <p>已处理 {job.processed}/{job.total} 件</p>}
    </>}
  </Dialog>;
}
