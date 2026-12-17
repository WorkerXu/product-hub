import { useEffect, useMemo, useState } from "react";
import { ArrowDown, ArrowUp, ChevronDown, ChevronRight, History, SlidersHorizontal } from "lucide-react";
import { StudioButton } from "@/components/ui/StudioButton";
import { StudioSelect } from "@/components/ui/StudioSelect";
import { StudioPagination } from "@/components/ui/StudioPagination";
import type { OperationNotice } from "./DesktopNotice";
import { blockedReason, ProductIntelError } from "./productIntelApiClient";
import { decide, reviewPath, useDebounced, useReviewRequest } from "./productIntelReviewApi";
import { sections, type Candidate, type Decision, type ReviewJob, type ReviewStatus, type ReleaseScope } from "./productIntelReviewTypes";
import { ReviewRowDetail, voteLabel } from "./ProductIntelReviewRowDetail";
import { ConceptDialog, HistoryDialog, PreviewDialog, ProgressDialog, RequestError } from "./ProductIntelReviewModals";
import type { ReviewSession } from "./useReviewSession";

const defaults = {
  queueSection: "all", batchId: "", reviewStatus: "pending", attrCode: "", brandScope: "*",
  spotCheckStatus: "all", voteStatus: "all", minItemCount: "", maxItemCount: "",
  sortBy: "distinct_item_count", sortDir: "desc", unpublishedOnly: false,
};
const voteTypes = { all: "全部票型", agree: "一致", disagree: "分歧", abstain: "弃权", screened_out: "预筛排除", pending: "未投票" };
const statuses = { pending: "待审", approved: "已批准", rejected: "已驳回" };
const sortFields = {
  distinct_item_count: "商品数", attr_code: "属性", brand_scope: "品牌", vote_status: "票型", raw_surface: "写法", updated_at: "更新时间",
};
const attrs: Record<string, string> = {
  series: "系列", category: "品类", brand: "品牌", material: "材质", color: "颜色", case_material: "表壳材质",
};

function Filter({ label, value, options, change }: {
  label: string; value: string; options: Record<string, string>; change: (value: string) => void;
}) {
  return <StudioSelect aria-label={label} value={value} onChange={change} getPopupContainer={() => document.body}
    showSearch={Object.keys(options).length > 10} filterOption={(input, option) => {
      const key = String((option.props as { value: string }).value);
      return (key + options[key]).toLowerCase().includes(input.toLowerCase());
    }}>
    {Object.entries(options).map(([key, text]) => <StudioSelect.Option key={key} value={key}>{text}</StudioSelect.Option>)}
  </StudioSelect>;
}

const pendingCheck = (row: Candidate) => row.spotCheckStatus === "pending_spot_check";
type DialogKind = "assign" | "create" | "history" | "preview" | "progress";

interface Failure {
  error: Error;
  rows: Candidate[];
  decision: Decision;
  reason: string;
}

function DecisionError({ failure, retry, close, disabled }: {
  failure: Failure; retry: (rows: Candidate[]) => void; close: () => void; disabled: boolean;
}) {
  const { error, rows } = failure;
  const detail = error instanceof ProductIntelError ? error.detail : {};
  const blocked = detail.blockedItems ?? [];
  const ids = new Set(blocked.map(item => item.candidateId));
  if (detail.candidateId) ids.add(detail.candidateId);
  const remaining = rows.filter(row => !ids.has(row.id));
  const conflict = error instanceof ProductIntelError && error.status === 409;
  return <section role="alert" className="review-warning is-error review-stack" data-testid="review-conflict">
    <strong>{conflict ? "提交冲突 · " : ""}
      {blocked.length ? `${blocked.length} 条候选被拦截，整批未提交` : error.message}
    </strong>
    {detail.candidateId && <span>{rows.find(row => row.id === detail.candidateId)?.rawSurface}
      {detail.rowVersion != null && ` · 当前修订版 ${detail.rowVersion}`}</span>}
    {!!blocked.length && <ul>{blocked.map(item => {
      const row = rows.find(r => r.id === item.candidateId);
      return <li key={item.candidateId}>{item.rawSurface}（{row?.attrLabel} · {row?.brandLabel || "不限品牌"}） · {blockedReason(item)}
        {item.meta?.missingTokens?.length ? " · 缺少规格 " + item.meta.missingTokens.join("、") : ""}
      </li>;
    })}</ul>}
    <div className="review-actions">
      {!!remaining.length && remaining.length < rows.length &&
        <StudioButton className="studio-button" disabled={disabled} onClick={() => retry(remaining)}>
          剔除 {rows.length - remaining.length} 条并重新提交（{remaining.length}）
        </StudioButton>}
      <button disabled={disabled} onClick={close}>关闭提示</button>
    </div>
  </section>;
}

export function ProductIntelReviewView({ profileId, session, onNotice, progressRequest, activeReleaseId }: {
  profileId: string; session: ReviewSession; onNotice: (notice: OperationNotice) => void; progressRequest: number;
  activeReleaseId?: string | null;
}) {
  const { status, revision, locked, job, refresh } = session;
  const info = status.data;
  const base = (info ? info.activeRelease?.releaseId : activeReleaseId) ?? null;
  const permissions = info?.permissions;
  const publish = info?.pendingPublish;
  const [filters, setFilters] = useState(defaults);
  const [advanced, setAdvanced] = useState(false);
  const [search, setSearch] = useState("");
  const q = useDebounced(search.trim());
  const [page, setPage] = useState(1);
  const [size, setSize] = useState(50);
  const [selected, setSelected] = useState(new Map<string, Candidate>());
  const [expanded, setExpanded] = useState("");
  const [reason, setReason] = useState("");
  const [dialog, setDialog] = useState<DialogKind | null>(null);
  const [scope, setScope] = useState<ReleaseScope>();
  const [previewAttempt, setPreviewAttempt] = useState(0);
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<Failure>();
  const rows = [...selected.values()];
  const canWrite = !busy && !locked && !!permissions?.canDecide && !status.error;
  const sameScope = rows.every(row => row.attrCode === rows[0].attrCode && row.brandScope === rows[0].brandScope);
  const choosing = dialog === "create" || dialog === "assign";
  const query = {
    ...filters, q, batchId: filters.batchId || undefined, attrCode: filters.attrCode || undefined,
    brandScope: filters.brandScope === "*" ? undefined : filters.brandScope,
    minItemCount: filters.minItemCount || undefined, maxItemCount: filters.maxItemCount || undefined,
    limit: size, offset: (page - 1) * size, includeSamples: false,
  };
  const path = reviewPath("candidates", profileId, query);
  const queueCache = useMemo(() => new Map(), [profileId, base, revision]);
  const details = useMemo(() => new Map(), [profileId, filters.batchId, base, revision]);
  const queue = useReviewRequest<{ candidates: Candidate[]; total: number }>(path, { cache: queueCache, revision });
  const scopedCounts = Boolean(filters.batchId || filters.reviewStatus !== "pending");
  const counts = useReviewRequest<ReviewStatus>(
    scopedCounts
      ? reviewPath("status", profileId, { batchId: filters.batchId || undefined, reviewStatus: filters.reviewStatus })
      : null, { cache: queueCache, revision },
  );
  const sectionCounts = scopedCounts ? counts.data?.sectionCounts : info?.sectionCounts;
  const candidates = queue.data?.candidates ?? [];
  const selectable = candidates.filter(row => !row.decidedReleaseId);
  const allChecked = !!selectable.length && selectable.every(row => selected.has(row.id));
  const searching = search.trim() !== q;
  const totalPages = Math.max(1, Math.ceil((queue.data?.total ?? 0) / size));

  useEffect(() => {
    if (queue.data && !queue.pending && page > totalPages) setPage(totalPages);
  }, [queue.data, queue.pending, totalPages, page]);
  useEffect(() => {
    if (locked && choosing) setDialog(null);
    if (locked) setSelected(new Map());
  }, [locked, choosing]);
  useEffect(() => {
    if (progressRequest && locked) setDialog("progress");
  }, [progressRequest]);

  function update(next: Partial<typeof defaults>) {
    setFilters({ ...filters, ...next });
    setPage(1);
    setExpanded("");
  }
  function reset() {
    setSearch("");
    update(defaults);
  }
  function select(items: Candidate[], checked: boolean) {
    const next = new Map(selected);
    for (const row of items) {
      if (checked) next.set(row.id, row);
      else next.delete(row.id);
    }
    if (next.size > 500) {
      onNotice({ state: "warning", title: "单次最多审核 500 条" });
      return;
    }
    setFailure(undefined);
    setSelected(next);
  }
  function close() {
    setDialog(null);
    setFailure(undefined);
  }
  async function submit(decision: Decision, note = reason, batch = rows) {
    if (!canWrite || !batch.length || batch.length > 500) return;
    setBusy(true);
    setFailure(undefined);
    try {
      const response = await decide(profileId, base, batch, decision, note);
      setSelected(new Map());
      setReason("");
      setExpanded("");
      close();
      refresh();
      onNotice({ state: "success", title: `已处理 ${response.updatedCount} 条候选` });
    } catch (e) {
      setFailure({ error: e as Error, rows: batch, decision, reason: note });
      session.checkLock(e);
    } finally {
      setBusy(false);
    }
  }
  const feedback = failure && <DecisionError failure={failure} disabled={!canWrite}
    close={() => setFailure(undefined)} retry={remaining => {
      setSelected(new Map(remaining.map(row => [row.id, row])));
      void submit(failure.decision, failure.reason, remaining);
    }} />;

  function quickActions(row: Candidate) {
    if (rows.length || row.decidedReleaseId || !canWrite) return null;
    function choose(action: "assign" | "create") {
      select([row], true);
      setDialog(action);
    }
    function apply(decision: Decision) {
      select([row], true);
      void submit(decision, "", [row]);
    }
    return <div className="review-actions review-quick">
      <StudioButton className="studio-button" onClick={() => apply({ action: "approve" })}>批准</StudioButton>
      <StudioButton className="studio-button" onClick={() => apply({ action: "reject" })}>驳回</StudioButton>
      <StudioButton className="studio-button" onClick={() => choose("assign")}>指定到已有概念</StudioButton>
      {permissions?.canCreateConcept && <StudioButton className="studio-button" onClick={() => choose("create")}>批准并新建概念</StudioButton>}
      {permissions?.canSpotCheck && pendingCheck(row) &&
        <StudioButton className="studio-button" onClick={() => apply({ action: "spot-check" })}>确认抽查通过</StudioButton>}
    </div>;
  }

  function preview(targetReleaseId?: string, candidateIds?: string[]) {
    setScope({ profileId, baseReleaseId: base, mode: targetReleaseId ? "rollback" : "publish", targetReleaseId, candidateIds });
    setPreviewAttempt(n => n + 1);
    setDialog("preview");
  }
  function retryJob(failed: ReviewJob) {
    const ids = failed.jobParams?.includedCandidateIds;
    if (failed.operation === "rollback") preview(failed.toReleaseId);
    else preview(undefined, ids?.length ? ids : undefined);
  }

  const facets = info?.facets;
  const [labels, setLabels] = useState<{ brands: Record<string, string>; attrs: Record<string, string> }>({
    brands: {}, attrs,
  });
  useEffect(() => {
    const data = queue.data;
    if (!data) return;
    setLabels(previous => {
      const brands = { ...previous.brands };
      const attrs = { ...previous.attrs };
      for (const row of data.candidates) {
        brands[row.brandScope] = row.brandLabel;
        attrs[row.attrCode] = row.attrLabel;
      }
      return { brands, attrs };
    });
  }, [queue.data]);
  const attributeOptions = Object.fromEntries((facets?.attrs ?? []).map(code =>
    [code, labels.attrs[code] || code]));
  const brands = Object.fromEntries((facets?.brands ?? []).map(key =>
    [key, labels.brands[key] || key || "不限品牌"]));
  const canPublish = !locked && !!permissions?.canRelease && !status.error && !busy;
  const filtered = !!search || (Object.keys(defaults) as (keyof typeof defaults)[]).some(
    key => key !== "queueSection" && key !== "sortBy" && key !== "sortDir" && filters[key] !== defaults[key],
  );

  return <section className="review-view review-stack" data-testid="review-view" aria-label="批量审核与发布">
    {status.error && <RequestError error={status.error} retry={status.retry} />}
    <div className="review-line review-release">
      <div>{info ? <>
        <strong>{base || "暂无生效版本"}</strong>
        {info.activeRelease && <span className="review-muted"> · 词表 {info.activeRelease.lexiconVersion}</span>}
        <span className="review-badge">{info.operator.currentOperator}</span>
        <p>待发布 {publish?.approvedCandidateCount} 条
          {!!publish?.stagedProfileConceptCount && ` · 新概念 ${publish.stagedProfileConceptCount} 个`}
          {!!publish?.pendingSpotCheckCount && ` · 待人抽查 ${publish.pendingSpotCheckCount} 条`}</p>
      </> : status.pending && <span role="status">正在读取版本…</span>}</div>
      <div className="review-actions">
        <StudioButton className="studio-button" onClick={() => setDialog("history")}><History size={14} />历史版本与回滚</StudioButton>
        <StudioButton className="studio-button primary-button" disabled={!canPublish || !publish?.approvedCandidateCount}
          onClick={() => preview()}>预览并发布</StudioButton>
      </div>
    </div>
    <nav className="review-sections" aria-label="审核分节">
      {Object.entries(sections).map(([value, label]) => <button key={value} aria-pressed={filters.queueSection === value}
        data-testid={`review-section-${value}`} onClick={() => update({ queueSection: value })}>
        {label} <span>{sectionCounts?.[value] ?? "…"}</span></button>)}
    </nav>
    {counts.error && <RequestError error={counts.error} retry={counts.retry} />}
    <div className="review-filters">
      <input type="search" aria-label="搜索写法或目标" placeholder="搜索写法或目标" value={search}
        onChange={e => { setSearch(e.target.value); setPage(1); setExpanded(""); }} />
      <Filter label="批次" value={filters.batchId} change={batchId => update({ batchId })}
        options={{ "": "全部批次", ...Object.fromEntries((facets?.batches ?? []).map(value => [value, value])) }} />
      <Filter label="审核状态" value={filters.reviewStatus} options={{ all: "全部状态", ...statuses }}
        change={reviewStatus => update({ reviewStatus, spotCheckStatus: "all" })} />
      <Filter label="属性" value={filters.attrCode} options={{ "": "全部属性", ...attributeOptions }} change={attrCode => update({ attrCode })} />
      <Filter label="品牌" value={filters.brandScope} options={{ "*": "全部品牌", ...brands }} change={brandScope => update({ brandScope })} />
      <Filter label="抽查" value={filters.spotCheckStatus}
        options={{ all: "全部抽查", pending_spot_check: "待人抽查", human_verified: "已抽查", not_required: "无需抽查" }}
        change={spotCheckStatus => update({ spotCheckStatus, reviewStatus: "all" })} />
      <div className="review-actions">
        <Filter label="排序" value={filters.sortBy} options={sortFields} change={sortBy => update({ sortBy })} />
        <StudioButton className="studio-button" aria-label={filters.sortDir === "desc" ? "降序" : "升序"}
          onClick={() => update({ sortDir: filters.sortDir === "desc" ? "asc" : "desc" })}>
          {filters.sortDir === "desc" ? <ArrowDown size={14} /> : <ArrowUp size={14} />}
        </StudioButton>
      </div>
      <div className="review-actions">
        <StudioButton className="studio-button" aria-expanded={advanced} onClick={() => setAdvanced(!advanced)}>
          <SlidersHorizontal size={14} />更多筛选
        </StudioButton>
        <button onClick={reset}>重置</button>
      </div>
    </div>
    {advanced && <div className="review-filters">
      <Filter label="票型" value={filters.voteStatus} options={voteTypes} change={voteStatus => update({ voteStatus })} />
      <input type="number" min={0} aria-label="最少商品数" placeholder="最少商品数" value={filters.minItemCount}
        onChange={e => update({ minItemCount: e.target.value })} />
      <input type="number" min={0} aria-label="最多商品数" placeholder="最多商品数" value={filters.maxItemCount}
        onChange={e => update({ maxItemCount: e.target.value })} />
      <label><input type="checkbox" checked={filters.unpublishedOnly}
        onChange={e => update({ unpublishedOnly: e.target.checked })} />仅未发布</label>
    </div>}

    <div className="review-list" data-testid="review-queue" aria-busy={searching || queue.pending}>
      <div className="review-row review-header">
        <label><input type="checkbox" aria-label="全选本页" disabled={!canWrite || !selectable.length || searching}
          checked={allChecked} onChange={e => select(selectable, e.target.checked)} />写法</label>
        <span>品牌</span><span>属性</span><span>商品数</span><span>两票结论</span><span>建议目标</span><span>状态</span>
      </div>
      {searching ? <p role="status">正在搜索…</p> : queue.error ? <RequestError error={queue.error} retry={queue.retry} />
        : !queue.data || (queue.pending && !candidates.length) ? <p role="status">正在加载候选…</p>
        : !candidates.length ? <p>{filtered ? <>没有匹配的候选 <button onClick={reset}>重置筛选</button></> : "当前分节暂无待审候选"}</p>
        : candidates.map(row => (
          <div className="review-entry" key={row.id} data-testid="review-row" data-candidate-id={row.id}>
            <div className="review-row" data-selected={selected.has(row.id)}>
              <div className="review-surface">
                <input type="checkbox" aria-label={`选择 ${row.rawSurface}`} checked={selected.has(row.id)}
                  disabled={!canWrite || !!row.decidedReleaseId} onChange={e => select([row], e.target.checked)} />
                <button aria-expanded={expanded === row.id} aria-label={`查看 ${row.rawSurface}`}
                  onClick={() => setExpanded(expanded === row.id ? "" : row.id)}>
                  {expanded === row.id ? <ChevronDown size={15} /> : <ChevronRight size={15} />}{row.rawSurface}
                </button>
              </div>
              <span>{row.brandLabel || "不限品牌"}</span>
              <span>{row.attrLabel}</span>
              <span>{row.distinctItemCount} 件</span>
              <span className="review-ballot">9B · {voteLabel(row.vote9bSummary, row)}<br /> 4B · {voteLabel(row.vote4bSummary, row)}</span>
              <span className="review-target">{row.suggestedTargetName || "-"}
                {row.guardWarning && <small>需核对品牌或去向</small>}</span>
              <span className="review-state">
                {pendingCheck(row) ? <span className="review-badge is-warning">待人抽查</span>
                  : row.decidedReleaseId ? "已发布" : row.spotCheckStatus === "human_verified" ? "已抽查" : statuses[row.reviewStatus]}
                {row.targetCanonicalName && <small>{row.targetCanonicalName}</small>}
              </span>
            </div>
            {expanded === row.id && <>
              <ReviewRowDetail profileId={profileId} row={row} cache={details} revision={revision} />
              {quickActions(row)}
            </>}
          </div>
        ))}
    </div>
    {queue.data && queue.data.total > 0 && <div className="review-line review-pager">
      <Filter label="每页条数" value={String(size)} options={{ 20: "20 条/页", 50: "50 条/页", 100: "100 条/页", 500: "500 条/页" }}
        change={value => { setSize(Number(value)); setPage(1); }} />
      <StudioPagination page={page} totalPages={totalPages} totalItems={queue.data.total}
        onPageChange={n => { setPage(n); setExpanded(""); document.querySelector(".review-sections")?.scrollIntoView({ block: "start" }); }} />
    </div>}

    {!!rows.length && <div className="review-batch review-stack" data-testid="review-batch">
      {!choosing && feedback}
      {!sameScope && <span className="review-muted">指定或新建概念需选择相同属性与品牌。</span>}
      <div className="review-actions">
        <strong>已选 {rows.length} / 500</strong>
        <button disabled={busy} onClick={() => { setSelected(new Map()); setFailure(undefined); setReason(""); }}>清空</button>
        <input value={reason} disabled={!canWrite} placeholder="理由（选填）" aria-label="审核理由" maxLength={1000}
          onChange={e => setReason(e.target.value)} />
        <StudioButton className="studio-button primary-button" disabled={!canWrite} onClick={() => void submit({ action: "approve" })}>
          {busy ? "提交中…" : "批准"}
        </StudioButton>
        <StudioButton className="studio-button" disabled={!canWrite} onClick={() => void submit({ action: "reject" })}>驳回</StudioButton>
        <StudioButton className="studio-button" disabled={!canWrite || !sameScope}
          onClick={() => { setFailure(undefined); setDialog("assign"); }}>指定到已有概念</StudioButton>
        <StudioButton className="studio-button" disabled={!canWrite || !sameScope || !permissions?.canCreateConcept}
          onClick={() => { setFailure(undefined); setDialog("create"); }}>批准并新建概念</StudioButton>
        {rows.every(pendingCheck) && <StudioButton className="studio-button" disabled={!canWrite || !permissions?.canSpotCheck}
          onClick={() => void submit({ action: "spot-check" })}>确认抽查通过</StudioButton>}
        {rows.every(row => row.reviewStatus === "approved") && <StudioButton className="studio-button" disabled={!canPublish}
          onClick={() => preview(undefined, rows.map(row => row.id))}>预览发布所选</StudioButton>}
      </div>
    </div>}
    {choosing && !!rows.length && <ConceptDialog create={dialog === "create"} profileId={profileId} rows={rows}
      initialReason={reason} busy={busy} close={close} submit={submit} feedback={feedback} />}
    {dialog === "history" && <HistoryDialog profileId={profileId} session={session} close={close} rollback={preview} />}
    {dialog === "preview" && scope && <PreviewDialog key={previewAttempt} scope={scope} session={session} close={close} labels={labels}
      started={() => setDialog("progress")} rePreview={() => preview(scope.targetReleaseId, scope.candidateIds)} />}
    {dialog === "progress" && <ProgressDialog session={session} close={close} retry={retryJob}
      rollback={() => base ? preview(base) : setDialog("history")} />}
  </section>;
}
