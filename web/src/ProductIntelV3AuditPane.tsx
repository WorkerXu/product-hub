import { useEffect, useMemo, useState } from "react";
import { Modal } from "@arco-design/web-react";
import {
  AlertTriangle,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  ExternalLink,
  Image as ImageIcon,
  Layers,
  Loader2,
  PanelLeftClose,
  PanelLeftOpen,
  Pencil,
  RotateCcw,
  XCircle,
} from "lucide-react";
import { ProductIntelSourceCompare } from "./ProductIntelSourceCompare";
import {
  submitParsedItemReview,
  type ParsedItemDetail,
  type ParsedV3AuditField,
} from "./productIntelParsedItemsTypes";
import { resolveRefImageUrl } from "./v5CatalogTypes";
import type { OperationNotice } from "./DesktopNotice";

interface ProductIntelV3AuditPaneProps {
  detail: ParsedItemDetail;
  detailLoading: boolean;
  listCollapsed: boolean;
  sameStyleOf: string | null;
  onToggleListCollapsed: () => void;
  onOpenSameStyle: (itemId: string) => void;
  onReviewed: (updated: ParsedItemDetail, advanceNext: boolean) => void;
  onCopy: (key: string, value: string, label?: string) => void;
  onNotice: (notice: OperationNotice) => void;
}

const GRADE_BADGE_MAP: Record<string, { label: string; cls: string }> = {
  A: { label: "官网完整号", cls: "is-grade-a" },
  B: { label: "权威渠道完整号", cls: "is-grade-b" },
  C: { label: "同款推导", cls: "is-grade-c" },
  D: { label: "未查到货号", cls: "is-grade-d" },
};

const REVIEW_BADGE_MAP: Record<string, { label: string; cls: string }> = {
  auto_approved: { label: "自动通过", cls: "is-ok" },
  human_approved: { label: "人工已通过", cls: "is-ok" },
  pending_review: { label: "待审核", cls: "is-err" },
  flagged_wrong_photo: { label: "已标错图", cls: "is-err" },
  flagged_wrong_code: { label: "已标错货号", cls: "is-err" },
};

type OverrideEntry = {
  value: string;
  choice: "stage1" | "stage2" | "manual";
  label?: string;
};

export function ProductIntelV3AuditPane({
  detail,
  detailLoading,
  listCollapsed,
  sameStyleOf,
  onToggleListCollapsed,
  onOpenSameStyle,
  onReviewed,
  onCopy,
  onNotice,
}: ProductIntelV3AuditPaneProps) {
  const audit = detail.v3Audit!;
  const [filterTab, setFilterTab] = useState<"all" | "reviewable" | "passed">("all");
  const [activeRefIdx, setActiveRefIdx] = useState(0);
  const [zoomUrl, setZoomUrl] = useState<string | null>(null);
  const [zoomCaption, setZoomCaption] = useState("");
  const [showMissing, setShowMissing] = useState(false);
  const [showNote, setShowNote] = useState(false);
  const [expandedPassedCode, setExpandedPassedCode] = useState<string | null>(null);
  const [editingCode, setEditingCode] = useState<string | null>(null);
  const [editingDraft, setEditingDraft] = useState("");
  const [overrides, setOverrides] = useState<Record<string, OverrideEntry>>({});
  const [submitting, setSubmitting] = useState(false);
  const [prodImgErr, setProdImgErr] = useState(false);
  const [refImgErr, setRefImgErr] = useState(false);

  // Reset per-item local review state when switching items
  useEffect(() => {
    setFilterTab("all");
    setActiveRefIdx(0);
    setShowMissing(false);
    setShowNote(false);
    setExpandedPassedCode(null);
    setEditingCode(null);
    setEditingDraft("");
    setOverrides({});
    setProdImgErr(false);
    setRefImgErr(false);
  }, [detail.id]);

  useEffect(() => {
    setRefImgErr(false);
  }, [activeRefIdx]);

  const reviewableFields = useMemo(
    () => audit.auditFields.filter((f) => f.auditState === "red" || f.auditState === "yellow"),
    [audit.auditFields],
  );
  const passedFields = useMemo(
    () => audit.auditFields.filter((f) => f.auditState === "green"),
    [audit.auditFields],
  );
  const missingFields = useMemo(
    () => audit.auditFields.filter((f) => f.auditState === "missing"),
    [audit.auditFields],
  );

  const prodImg = detail.images[0] || "";
  const usableRefs = audit.refImageQuality === "unusable" ? [] : (audit.refImages || []);
  const activeRef = usableRefs[activeRefIdx] || usableRefs[0] || null;
  const hasDualImages = Boolean(prodImg && activeRef);

  const gradeInfo = GRADE_BADGE_MAP[audit.evidenceGrade] || { label: audit.evidenceGrade || "未定级", cls: "is-grade-d" };
  const statusInfo = REVIEW_BADGE_MAP[audit.reviewStatus] || { label: audit.reviewStatus, cls: "is-grade-d" };
  const statusLabel =
    audit.reviewStatus === "pending_review" && reviewableFields.length > 0
      ? `待审核 · ${reviewableFields.length} 项未通过`
      : statusInfo.label;

  const getFieldCurrentChoice = (f: ParsedV3AuditField): "stage1" | "stage2" | "manual" => {
    const ov = overrides[f.code];
    if (ov) return ov.choice;
    if (f.humanChoice === "stage1" || f.humanChoice === "stage2" || f.humanChoice === "manual") {
      return f.humanChoice;
    }
    if (f.finalValue && f.stage2Value && f.finalValue === f.stage2Value) return "stage2";
    if (f.finalValue && f.stage1Value && f.finalValue === f.stage1Value) return "stage1";
    return f.stage2Value ? "stage2" : "stage1";
  };

  const getFieldCurrentValue = (f: ParsedV3AuditField): string => {
    return overrides[f.code]?.value ?? f.finalValue;
  };

  const handlePickChoice = (f: ParsedV3AuditField, choice: "stage1" | "stage2", val: string) => {
    setOverrides((prev) => ({
      ...prev,
      [f.code]: { value: val, choice, label: f.label },
    }));
    if (editingCode === f.code) setEditingCode(null);
  };

  const handleOpenManualEdit = (f: ParsedV3AuditField) => {
    setEditingCode(f.code);
    setEditingDraft(getFieldCurrentValue(f));
  };

  const handleCommitManualEdit = (f: ParsedV3AuditField) => {
    const clean = editingDraft.trim();
    setOverrides((prev) => ({
      ...prev,
      [f.code]: { value: clean, choice: "manual", label: f.label },
    }));
    setEditingCode(null);
  };

  const handleSubmitDecision = async (
    decision: "approve" | "flag_wrong_photo" | "flag_wrong_code" | "reopen",
    advanceNext: boolean,
  ) => {
    if (submitting) return;
    setSubmitting(true);
    try {
      const updated = await submitParsedItemReview(detail.id, {
        decision,
        overrides,
      });
      setOverrides({});
      setEditingCode(null);
      onReviewed(updated, advanceNext);
      const msgMap: Record<string, string> = {
        approve: "已确认通过并锁定定稿",
        flag_wrong_photo: "已标记错绑图",
        flag_wrong_code: "已标记错货号",
        reopen: "已退回待审核",
      };
      onNotice({ state: "success", title: msgMap[decision] || "操作已保存" });
    } catch (err) {
      onNotice({
        state: "error",
        title: err instanceof Error ? err.message : "提交审核结果失败",
      });
    } finally {
      setSubmitting(false);
    }
  };

  const verdictTone =
    audit.photoMatch === "wrong_photo"
      ? "is-err"
      : audit.photoMatch === "variant_mismatch" || audit.refImageQuality === "unusable"
        ? "is-warn"
        : audit.photoMatch === "match"
          ? "is-ok"
          : "is-muted";

  const verdictPrefix =
    audit.photoMatch === "wrong_photo"
      ? "错绑图告警："
      : audit.photoMatch === "variant_mismatch"
        ? "变种差异："
        : audit.refImageQuality === "unusable"
          ? "参考图已作废（单图核验）："
          : hasDualImages
            ? "双图一致："
            : audit.photoMatch === "match"
              ? "看图一致："
              : "无图核验：";

  const verdictBody =
    audit.refComparison || audit.photoMatchReason || audit.visualSummary || "已完成核验";

  return (
    <div className={`pi-v3-scroll ${detailLoading ? "is-refreshing" : ""}`} data-testid="pi-v3-audit-pane">
      {/* Top Action Header */}
      <header className="pi-v3-top-card">
        <div className="pi-v3-top-left">
          <button
            type="button"
            className="pi-collapse-list-btn"
            aria-label={listCollapsed ? "展开商品列表" : "收起商品列表"}
            title={listCollapsed ? "展开商品列表" : "收起商品列表"}
            onClick={onToggleListCollapsed}
          >
            {listCollapsed ? <PanelLeftOpen size={15} /> : <PanelLeftClose size={15} />}
          </button>
          <h3 className="pi-v3-title" data-testid="pi-detail-title" title={detail.title}>
            {detail.title}
          </h3>
          {detail.routedCategory && detail.routedCategory !== "FAILED" && (
            <span className="pi-v3-pill is-cat">{detail.routedCategory}</span>
          )}
          <span className={`pi-v3-pill ${gradeInfo.cls}`}>{gradeInfo.label}</span>
          <span className={`pi-v3-pill ${statusInfo.cls}`} data-testid="pi-v3-review-status">
            {statusLabel}
          </span>
          {(detail.sameStyleCount ?? 0) >= 2 && sameStyleOf !== detail.id && (
            <button
              type="button"
              className="pi-detail-same-btn tabular-nums"
              onClick={() => onOpenSameStyle(detail.id)}
            >
              <Layers size={11} />
              <span>同款 {detail.sameStyleCount}</span>
            </button>
          )}
          {detailLoading && <Loader2 size={12} className="desktop-studio-spin" />}
        </div>

        <div className="pi-v3-top-actions">
          {audit.reviewStatus !== "pending_review" && audit.reviewStatus !== "auto_approved" && (
            <button
              type="button"
              className="pi-v3-btn"
              disabled={submitting}
              onClick={() => handleSubmitDecision("reopen", false)}
            >
              <RotateCcw size={12} />
              <span>重审</span>
            </button>
          )}
          <button
            type="button"
            className="pi-v3-btn"
            data-testid="pi-v3-flag-photo-btn"
            disabled={submitting}
            onClick={() => handleSubmitDecision("flag_wrong_photo", true)}
          >
            标错图
          </button>
          <button
            type="button"
            className="pi-v3-btn"
            data-testid="pi-v3-flag-code-btn"
            disabled={submitting}
            onClick={() => handleSubmitDecision("flag_wrong_code", true)}
          >
            标错货号
          </button>
          <button
            type="button"
            className="pi-v3-btn is-primary"
            data-testid="pi-v3-approve-btn"
            disabled={submitting}
            onClick={() => handleSubmitDecision("approve", true)}
          >
            {submitting ? <Loader2 size={12} className="desktop-studio-spin" /> : <Check size={13} />}
            <span>
              {audit.reviewStatus === "human_approved" || audit.reviewStatus === "auto_approved"
                ? Object.keys(overrides).length > 0
                  ? "保存修改"
                  : "已通过 · 下一条"
                : "确认通过并下一条"}
            </span>
          </button>
        </div>
      </header>

      {/* 5-Gate Strip */}
      {audit.gates.length > 0 && (
        <div className="pi-v3-gate-strip" data-testid="pi-v3-gates">
          {audit.gates.map((g, idx) => (
            <span key={g.key} className="pi-v3-gate-item">
              {idx > 0 && <span className="pi-v3-gate-sep">|</span>}
              <span className={g.passed ? "is-pass" : "is-fail"}>
                {g.passed ? <CheckCircle2 size={12} /> : <XCircle size={12} />}
                <span>{g.label}</span>
              </span>
            </span>
          ))}
        </div>
      )}

      {/* Main 2-Column Audit Split */}
      <div className="pi-v3-main-grid">
        {/* Left Evidence Column: Dual Images + Verdict + Sources + Raw Text/JSON */}
        <div className="pi-v3-left-col">
          <section className="pi-v3-card">
            <div className={`pi-v3-dual-grid ${hasDualImages ? "is-dual" : "is-single"}`}>
              <div className="pi-v3-img-box">
                {prodImg && !prodImgErr ? (
                  <button
                    type="button"
                    className="pi-v3-img-btn"
                    onClick={() => {
                      setZoomUrl(prodImg);
                      setZoomCaption("实拍图 · 我方商品库");
                    }}
                  >
                    <img
                      src={prodImg}
                      alt={detail.title}
                      referrerPolicy="no-referrer"
                      onError={() => setProdImgErr(true)}
                    />
                  </button>
                ) : (
                  <div className="pi-v3-img-empty">
                    <ImageIcon size={20} />
                    <span>无实拍图</span>
                  </div>
                )}
                <div className="pi-v3-img-cap">实拍图 · 我方商品库</div>
              </div>

              {activeRef && (
                <div className="pi-v3-img-box">
                  {!refImgErr ? (
                    <button
                      type="button"
                      className="pi-v3-img-btn"
                      onClick={() => {
                        setZoomUrl(resolveRefImageUrl(activeRef.imageUrl));
                        setZoomCaption(`参考图 · ${activeRef.domain} (${activeRef.origDim})`);
                      }}
                    >
                      <img
                        src={resolveRefImageUrl(activeRef.imageUrl)}
                        alt={`参考图 ${activeRef.domain}`}
                        onError={() => setRefImgErr(true)}
                      />
                    </button>
                  ) : (
                    <div className="pi-v3-img-empty">
                      <ImageIcon size={20} />
                      <span>参考图加载失败</span>
                    </div>
                  )}
                  <div className="pi-v3-img-cap" title={`${activeRef.domain} (${activeRef.origDim})`}>
                    <span>参考图 · {activeRef.domain || "权威来源"}</span>
                    {usableRefs.length > 1 && (
                      <span className="pi-v3-ref-dots">
                        {usableRefs.map((rf, i) => (
                          <button
                            key={rf.filename || i}
                            type="button"
                            className={`pi-v3-ref-dot ${i === activeRefIdx ? "is-active" : ""}`}
                            onClick={() => setActiveRefIdx(i)}
                          >
                            {i + 1}
                          </button>
                        ))}
                      </span>
                    )}
                  </div>
                </div>
              )}
            </div>

            <div className={`pi-v3-verdict-bar ${verdictTone}`} data-testid="pi-v3-verdict">
              <strong>{verdictPrefix}</strong>
              <span>{verdictBody}</span>
            </div>

            {audit.sources.length > 0 && (
              <div className="pi-v3-sources-block">
                <div className="pi-v3-subhead">
                  <span>核验来源（{audit.sources.length} 处）</span>
                  {audit.verificationNote && (
                    <button
                      type="button"
                      className="pi-v3-link-btn"
                      onClick={() => setShowNote((v) => !v)}
                    >
                      {showNote ? "收起说明" : "查看核验说明"}
                    </button>
                  )}
                </div>
                <div className="pi-v3-source-chips">
                  {audit.sources.map((src, i) => (
                    <a
                      key={`${src.url}-${i}`}
                      href={src.url}
                      target="_blank"
                      rel="noreferrer noopener"
                      className="pi-v3-source-chip"
                      title={src.url}
                    >
                      <span>{src.title || src.url}</span>
                      <ExternalLink size={10} />
                    </a>
                  ))}
                </div>
                {showNote && audit.verificationNote && (
                  <p className="pi-v3-verif-note">{audit.verificationNote}</p>
                )}
              </div>
            )}
          </section>

          <ProductIntelSourceCompare
            itemId={detail.id}
            sourceDataset={detail.sourceDataset}
            sourceRecordId={detail.sourceRecordId}
            images={detail.images}
            boundFields={detail.boundFields}
            inputText={detail.inputText}
            attributeMatrix={detail.attributeMatrix}
            selectedAttrCode={null}
            hoveredAttrCode={null}
            onSelectAttr={() => {}}
            onHoverAttr={() => {}}
            onCopy={onCopy}
          />
        </div>

        {/* Right Audit-First Attribute Column */}
        <section className="pi-v3-card pi-v3-right-col" data-testid="pi-v3-attr-panel">
          <div className="pi-v3-tabs-bar">
            <div className="pi-v3-tabs" role="tablist">
              <button
                type="button"
                className={`pi-v3-tab ${filterTab === "all" ? "is-active" : ""}`}
                onClick={() => setFilterTab("all")}
              >
                全部 ({reviewableFields.length + passedFields.length})
              </button>
              <button
                type="button"
                className={`pi-v3-tab ${filterTab === "reviewable" ? "is-active" : ""} ${reviewableFields.length > 0 ? "has-warn" : ""}`}
                onClick={() => setFilterTab("reviewable")}
              >
                未通过 ({reviewableFields.length})
              </button>
              <button
                type="button"
                className={`pi-v3-tab ${filterTab === "passed" ? "is-active" : ""}`}
                onClick={() => setFilterTab("passed")}
              >
                已通过 ({passedFields.length})
              </button>
            </div>
            {Object.keys(overrides).length > 0 && (
              <span className="pi-v3-dirty-hint">
                已修改 {Object.keys(overrides).length} 项，点右上角保存生效
              </span>
            )}
          </div>

          {/* Pending Red / Yellow Cards */}
          {(filterTab === "all" || filterTab === "reviewable") && reviewableFields.length > 0 && (
            <div className="pi-v3-cf-list" data-testid="pi-v3-conflict-cards">
              {reviewableFields.map((f) => {
                const curChoice = getFieldCurrentChoice(f);
                const curVal = getFieldCurrentValue(f);
                const isRed = f.auditState === "red";
                const isEditing = editingCode === f.code;
                return (
                  <div
                    key={f.code}
                    className={`pi-v3-cf-card ${isRed ? "is-red" : "is-yellow"}`}
                    data-testid={`pi-v3-cf-${f.code}`}
                  >
                    <div className="pi-v3-cf-head">
                      <span className="pi-v3-cf-name">
                        {isRed && <AlertTriangle size={13} />}
                        <span>{f.label}</span>
                      </span>
                      <div className="pi-v3-cf-head-right">
                        <span className={`pi-v3-pill ${isRed ? "is-err" : "is-warn"}`}>{f.statusTag}</span>
                        <button
                          type="button"
                          className="pi-v3-icon-btn"
                          title="手动输入自定义值"
                          onClick={() => handleOpenManualEdit(f)}
                        >
                          <Pencil size={11} />
                          <span>手改</span>
                        </button>
                      </div>
                    </div>

                    {isEditing ? (
                      <div className="pi-v3-manual-row">
                        <input
                          type="text"
                          className="pi-v3-manual-input"
                          value={editingDraft}
                          autoFocus
                          onChange={(e) => setEditingDraft(e.target.value)}
                          onKeyDown={(e) => {
                            if (e.key === "Enter") handleCommitManualEdit(f);
                            if (e.key === "Escape") setEditingCode(null);
                          }}
                        />
                        <button
                          type="button"
                          className="pi-v3-btn is-primary"
                          onClick={() => handleCommitManualEdit(f)}
                        >
                          确定
                        </button>
                        <button type="button" className="pi-v3-btn" onClick={() => setEditingCode(null)}>
                          取消
                        </button>
                      </div>
                    ) : (
                      <div className="pi-v3-choices">
                        <button
                          type="button"
                          className={`pi-v3-choice ${curChoice === "stage1" ? "is-sel" : ""}`}
                          onClick={() => handlePickChoice(f, "stage1", f.stage1Value)}
                        >
                          <span className="pi-v3-choice-k">
                            <span>源库原值</span>
                            <span>{curChoice === "stage1" ? "已选 ✓" : "点选保留"}</span>
                          </span>
                          <strong className="pi-v3-choice-v">{f.stage1Value || "空"}</strong>
                        </button>
                        <button
                          type="button"
                          className={`pi-v3-choice ${curChoice === "stage2" ? "is-sel" : ""}`}
                          onClick={() => handlePickChoice(f, "stage2", f.recommendedValue || f.stage2Value)}
                        >
                          <span className="pi-v3-choice-k">
                            <span>查证推荐值</span>
                            <span className="is-rec">{curChoice === "stage2" ? "推荐 ✓" : "点选采用"}</span>
                          </span>
                          <strong className="pi-v3-choice-v">{f.recommendedValue || f.stage2Value || "空"}</strong>
                        </button>
                      </div>
                    )}

                    {curChoice === "manual" && !isEditing && (
                      <div className="pi-v3-manual-chip">手改值：{curVal || "留空"}</div>
                    )}

                    {(f.imageSeen || f.reason) && (
                      <div className="pi-v3-cf-hint">
                        {f.imageSeen ? `看图：${f.imageSeen}` : ""}
                        {f.imageSeen && f.reason ? " · " : ""}
                        {f.reason}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}

          {/* Passed Attributes 2-Col Compact Grid */}
          {(filterTab === "all" || filterTab === "passed") && (
            <div className="pi-v3-passed-sec">
              <div className="pi-v3-subhead">
                <span>已通过 ({passedFields.length})</span>
              </div>
              {passedFields.length === 0 ? (
                <div className="pi-v3-empty-line">暂无已通过属性</div>
              ) : (
                <div className="pi-v3-passed-grid">
                  {passedFields.map((f) => {
                    const val = getFieldCurrentValue(f);
                    const isExp = expandedPassedCode === f.code;
                    const isEd = editingCode === f.code;
                    const isEdited = Boolean(overrides[f.code]);
                    const badgeCls =
                      f.humanLocked || isEdited
                        ? "is-human"
                        : f.sourceStage === "stage3_vision"
                          ? "is-vision"
                          : f.sourceBadge.includes("一致")
                            ? "is-ok"
                            : "is-ref";
                    return (
                      <div key={f.code} className={`pi-v3-passed-wrap ${isExp || isEd ? "is-span2" : ""}`}>
                        <button
                          type="button"
                          className={`pi-v3-passed-item ${isExp ? "is-open" : ""}`}
                          onClick={() => setExpandedPassedCode(isExp ? null : f.code)}
                        >
                          <div className="pi-v3-passed-left">
                            <span className="pi-v3-pk">{f.label}</span>
                            <strong className="pi-v3-pv" title={val}>
                              {val}
                            </strong>
                          </div>
                          <span className={`pi-v3-mini-tag ${badgeCls}`}>
                            {isEdited ? "待保存" : f.sourceBadge || "已通过"}
                          </span>
                        </button>

                        {isExp && (
                          <div className="pi-v3-passed-drawer">
                            {isEd ? (
                              <div className="pi-v3-manual-row">
                                <input
                                  type="text"
                                  className="pi-v3-manual-input"
                                  value={editingDraft}
                                  autoFocus
                                  onChange={(e) => setEditingDraft(e.target.value)}
                                  onKeyDown={(e) => {
                                    if (e.key === "Enter") handleCommitManualEdit(f);
                                    if (e.key === "Escape") setEditingCode(null);
                                  }}
                                />
                                <button
                                  type="button"
                                  className="pi-v3-btn is-primary"
                                  onClick={() => handleCommitManualEdit(f)}
                                >
                                  确定
                                </button>
                                <button type="button" className="pi-v3-btn" onClick={() => setEditingCode(null)}>
                                  取消
                                </button>
                              </div>
                            ) : (
                              <div className="pi-v3-drawer-line">
                                <div className="pi-v3-drawer-meta">
                                  {f.stage1Value && <span>源库：{f.stage1Value}</span>}
                                  {f.stage2Value && <span>查证：{f.stage2Value}</span>}
                                  {f.imageSeen && <span>看图：{f.imageSeen}</span>}
                                  {f.reason && <span>说明：{f.reason}</span>}
                                </div>
                                <button
                                  type="button"
                                  className="pi-v3-icon-btn"
                                  onClick={() => handleOpenManualEdit(f)}
                                >
                                  <Pencil size={11} />
                                  <span>修改</span>
                                </button>
                              </div>
                            )}
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          )}

          {/* Missing Attributes Collapsible Strip */}
          {missingFields.length > 0 && (
            <div className="pi-v3-missing-wrap">
              <button
                type="button"
                className="pi-v3-missing-bar"
                onClick={() => setShowMissing((v) => !v)}
              >
                <span>
                  未检出 {missingFields.length} 项（
                  {missingFields
                    .slice(0, 5)
                    .map((f) => f.label)
                    .join("、")}
                  {missingFields.length > 5 ? "…" : ""}）
                </span>
                <span className="pi-v3-missing-caret">
                  {showMissing ? (
                    <>
                      <span>收起</span>
                      <ChevronDown size={13} />
                    </>
                  ) : (
                    <>
                      <span>展开补录</span>
                      <ChevronRight size={13} />
                    </>
                  )}
                </span>
              </button>

              {showMissing && (
                <div className="pi-v3-missing-grid">
                  {missingFields.map((f) => {
                    const val = overrides[f.code]?.value ?? "";
                    const isEd = editingCode === f.code;
                    return (
                      <div key={f.code} className="pi-v3-missing-item">
                        <span className="pi-v3-pk">{f.label}</span>
                        {isEd ? (
                          <div className="pi-v3-manual-row is-compact">
                            <input
                              type="text"
                              className="pi-v3-manual-input"
                              value={editingDraft}
                              autoFocus
                              onChange={(e) => setEditingDraft(e.target.value)}
                              onKeyDown={(e) => {
                                if (e.key === "Enter") handleCommitManualEdit(f);
                                if (e.key === "Escape") setEditingCode(null);
                              }}
                            />
                            <button
                              type="button"
                              className="pi-v3-btn is-primary"
                              onClick={() => handleCommitManualEdit(f)}
                            >
                              存
                            </button>
                          </div>
                        ) : (
                          <button
                            type="button"
                            className="pi-v3-missing-fill-btn"
                            onClick={() => handleOpenManualEdit(f)}
                          >
                            {val ? <strong>{val}</strong> : <span>+ 补录</span>}
                          </button>
                        )}
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          )}
        </section>
      </div>

      {/* Image Zoom Lightbox */}
      <Modal
        visible={Boolean(zoomUrl)}
        title={zoomCaption || "图片预览"}
        footer={null}
        onCancel={() => setZoomUrl(null)}
        style={{ width: "min(760px, 92vw)" }}
      >
        {zoomUrl && (
          <div className="pi-v3-zoom-box">
            <img src={zoomUrl} alt={zoomCaption} referrerPolicy="no-referrer" />
          </div>
        )}
      </Modal>
    </div>
  );
}
