import { useCallback, useEffect, useMemo, useState } from "react";
import { Modal } from "@arco-design/web-react";
import {
  AlertTriangle,
  ArrowUpRight,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  ExternalLink,
  Eye,
  GitMerge,
  Image as ImageIcon,
  Layers,
  Loader2,
  Pencil,
  RefreshCw,
  Scissors,
  Search,
  Sparkles,
  XCircle,
} from "lucide-react";
import type { OperationNotice } from "./DesktopNotice";
import {
  fetchV5CatalogTree,
  fetchV5Entities,
  fetchV5EntityDetail,
  postV5MergeEntities,
  postV5SelectValue,
  postV5SplitEntity,
  postV5UpdateEntityMeta,
  resolveRefImageUrl,
  type V5AttrProvenanceSource,
  type V5CatalogTreeResponse,
  type V5EntityAttributeGroup,
  type V5EntityDetail,
  type V5EntityListItem,
} from "./v5CatalogTypes";

interface ProductIntelV5CatalogViewProps {
  profileId: string;
  onNotice: (notice: OperationNotice) => void;
  onJumpToAttrLibrary: (scope: { category: string; normBrand: string; normModel: string }) => void;
}

const GRADE_LABEL: Record<string, { text: string; cls: string }> = {
  A: { text: "A 官网", cls: "is-grade-a" },
  B: { text: "B 权威", cls: "is-grade-b" },
  C: { text: "C 推导", cls: "is-grade-c" },
  S: { text: "S 源库", cls: "is-grade-s" },
  D: { text: "D 待查", cls: "is-grade-d" },
};

const SOURCE_TYPE_CLS: Record<string, string> = {
  official_web: "is-src-a",
  auth_web: "is-src-b",
  vision: "is-src-vision",
  human: "is-src-human",
  source_db: "is-src-db",
  derived_web: "is-src-c",
};

function renderSourceChip(src: V5AttrProvenanceSource, idx: number) {
  const cls = SOURCE_TYPE_CLS[src.type] || "is-src-db";
  const label = src.count && src.count > 1 ? `${src.label} ×${src.count}` : src.label;
  if (src.url) {
    return (
      <a
        key={`${src.type}-${src.label}-${idx}`}
        href={src.url}
        target="_blank"
        rel="noreferrer"
        className={`pi-v5-src-chip ${cls} is-link`}
        title={src.note || src.url}
      >
        <span>{label}</span>
        <ExternalLink size={10} />
      </a>
    );
  }
  return (
    <span key={`${src.type}-${src.label}-${idx}`} className={`pi-v5-src-chip ${cls}`} title={src.note || label}>
      {label}
    </span>
  );
}

export function ProductIntelV5CatalogView({
  profileId,
  onNotice,
  onJumpToAttrLibrary,
}: ProductIntelV5CatalogViewProps) {
  const [tree, setTree] = useState<V5CatalogTreeResponse | null>(null);
  const [treeLoading, setTreeLoading] = useState(false);

  // Navigation selection: Category -> Brand -> Model
  const [selCategory, setSelCategory] = useState<string>("all");
  const [selBrand, setSelBrand] = useState<string>("all");
  const [selModel, setSelModel] = useState<string>("all");
  const [expandedCats, setExpandedCats] = useState<Record<string, boolean>>({});
  const [expandedBrands, setExpandedBrands] = useState<Record<string, boolean>>({});

  // Quick filter pills
  const [filterMode, setFilterMode] = useState<"all" | "vision_alert" | "conflict" | "pending_model" | "confirmed">("all");
  const [searchQuery, setSearchQuery] = useState("");
  const [debouncedQ, setDebouncedQ] = useState("");

  // Center entities & selection
  const [entities, setEntities] = useState<V5EntityListItem[]>([]);
  const [entitiesTotal, setEntitiesTotal] = useState(0);
  const [entitiesLoading, setEntitiesLoading] = useState(false);
  const [selectedEntityId, setSelectedEntityId] = useState<string | null>(null);
  const [mergePickIds, setMergePickIds] = useState<string[]>([]);

  // Right entity detail
  const [detail, setDetail] = useState<V5EntityDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [attrTab, setAttrTab] = useState<"all" | "attention" | "clean">("all");
  const [editingAttr, setEditingAttr] = useState<string | null>(null);
  const [editDraft, setEditDraft] = useState("");
  const [savingAction, setSavingAction] = useState(false);
  const [zoomImg, setZoomImg] = useState<{ url: string; caption: string } | null>(null);

  useEffect(() => {
    const t = window.setTimeout(() => setDebouncedQ(searchQuery.trim()), 260);
    return () => window.clearTimeout(t);
  }, [searchQuery]);

  const loadTree = useCallback(async () => {
    setTreeLoading(true);
    try {
      const data = await fetchV5CatalogTree(profileId);
      setTree(data);
      // Auto-expand first category & brand for instant visual discoverability
      if (data.categories.length > 0) {
        setExpandedCats((prev) => (Object.keys(prev).length ? prev : { [data.categories[0].category]: true }));
      }
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "加载商品库目录失败" });
    } finally {
      setTreeLoading(false);
    }
  }, [profileId, onNotice]);

  const loadEntities = useCallback(async () => {
    setEntitiesLoading(true);
    try {
      const res = await fetchV5Entities({
        profileId,
        category: selCategory,
        normBrand: selBrand,
        normModel: selModel,
        status: filterMode === "confirmed" ? "confirmed" : "all",
        onlyConflicts: filterMode === "conflict",
        onlyVisionAlerts: filterMode === "vision_alert",
        onlyPendingModel: filterMode === "pending_model",
        q: debouncedQ,
        limit: 100,
      });
      setEntities(res.items);
      setEntitiesTotal(res.total);
      setMergePickIds([]);
      setSelectedEntityId((cur) => {
        if (cur && res.items.some((x) => x.id === cur)) return cur;
        return res.items[0]?.id ?? null;
      });
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "加载标准商品列表失败" });
    } finally {
      setEntitiesLoading(false);
    }
  }, [profileId, selCategory, selBrand, selModel, filterMode, debouncedQ, onNotice]);

  const loadDetail = useCallback(
    async (eid: string | null) => {
      if (!eid) {
        setDetail(null);
        return;
      }
      setDetailLoading(true);
      try {
        const d = await fetchV5EntityDetail(eid);
        setDetail(d);
      } catch (err) {
        onNotice({ state: "error", title: err instanceof Error ? err.message : "加载标准商品详情失败" });
      } finally {
        setDetailLoading(false);
      }
    },
    [onNotice],
  );

  useEffect(() => {
    void loadTree();
  }, [loadTree]);

  useEffect(() => {
    void loadEntities();
  }, [loadEntities]);

  useEffect(() => {
    void loadDetail(selectedEntityId);
  }, [selectedEntityId, loadDetail]);

  const handleSelectValue = async (attr: V5EntityAttributeGroup, valueId: string) => {
    if (!detail) return;
    setSavingAction(true);
    try {
      await postV5SelectValue(detail.id, { attrName: attr.attrName, valueId, note: "人工点选推荐值" });
      await Promise.all([loadDetail(detail.id), loadEntities(), loadTree()]);
      onNotice({ state: "success", title: `已将「${attr.attrName}」定稿` });
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "保存失败" });
    } finally {
      setSavingAction(false);
    }
  };

  const handleSaveCustomValue = async (attrName: string) => {
    if (!detail || !editDraft.trim()) return;
    setSavingAction(true);
    try {
      await postV5SelectValue(detail.id, { attrName, customValue: editDraft.trim(), note: "人工手改定稿" });
      setEditingAttr(null);
      setEditDraft("");
      await Promise.all([loadDetail(detail.id), loadEntities(), loadTree()]);
      onNotice({ state: "success", title: `已保存「${attrName}」人工定稿值` });
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "保存手改值失败" });
    } finally {
      setSavingAction(false);
    }
  };

  const handleSetStatus = async (status: "confirmed" | "flagged_wrong_photo" | "needs_review") => {
    if (!detail) return;
    setSavingAction(true);
    try {
      await postV5UpdateEntityMeta(detail.id, { status });
      await Promise.all([loadDetail(detail.id), loadEntities(), loadTree()]);
      onNotice({
        state: "success",
        title: status === "confirmed" ? "已确认定稿该标准商品" : status === "flagged_wrong_photo" ? "已标记为错图" : "已退回待复核",
      });
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "更新状态失败" });
    } finally {
      setSavingAction(false);
    }
  };

  const handleMergeSelected = async () => {
    if (mergePickIds.length < 2) return;
    const [targetId, ...sourceIds] = mergePickIds;
    setSavingAction(true);
    try {
      const res = await postV5MergeEntities(targetId, sourceIds);
      setSelectedEntityId(targetId);
      await Promise.all([loadTree(), loadEntities(), loadDetail(targetId)]);
      onNotice({ state: "success", title: `已合并 ${res.mergedCount + 1} 个标准商品（共 ${res.sourceRecordCount} 条源记录）` });
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "合并标准商品失败" });
    } finally {
      setSavingAction(false);
    }
  };

  const handleSplitRecord = async (recordId: string) => {
    if (!detail) return;
    setSavingAction(true);
    try {
      const res = await postV5SplitEntity(detail.id, [recordId], "人工拆出新外观商品");
      await Promise.all([loadTree(), loadEntities(), loadDetail(detail.id)]);
      onNotice({ state: "success", title: `已将该源记录拆出为独立标准商品（${res.newEntityId}）` });
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "拆分失败" });
    } finally {
      setSavingAction(false);
    }
  };

  const filteredAttrs = useMemo(() => {
    if (!detail) return [];
    if (attrTab === "attention") return detail.attributes.filter((a) => a.hasVisionAlert || a.hasConflict);
    if (attrTab === "clean") return detail.attributes.filter((a) => !a.hasVisionAlert && !a.hasConflict);
    return detail.attributes;
  }, [detail, attrTab]);

  const attentionCount = useMemo(
    () => (detail ? detail.attributes.filter((a) => a.hasVisionAlert || a.hasConflict).length : 0),
    [detail],
  );

  const summary = tree?.summary;

  return (
    <div className="pi-v5-shell">
      {/* Top KPI + Quick Filter Bar */}
      <div className="pi-v5-topbar">
        <div className="pi-v5-kpis">
          <div className="pi-v5-kpi">
            <span>标准商品</span>
            <strong>{summary?.totalEntities ?? 0}</strong>
          </div>
          <div className="pi-v5-kpi">
            <span>归并源记录</span>
            <strong>{summary?.totalSourceRecords ?? 0}</strong>
          </div>
          <div className="pi-v5-kpi">
            <span>一码多商品型号</span>
            <strong>{summary?.multiEntityModels ?? 0}</strong>
          </div>
          <div className="pi-v5-kpi">
            <span>看图补号</span>
            <strong>{summary?.recoveredModelRecords ?? 0}</strong>
          </div>
          <div className="pi-v5-kpi is-warn">
            <span>看图告警</span>
            <strong>{summary?.visionAlertEntities ?? 0}</strong>
          </div>
          <div className="pi-v5-kpi">
            <span>生长属性项</span>
            <strong>{summary?.dynamicAttrNames ?? 0}</strong>
          </div>
        </div>

        <div className="pi-v5-top-actions">
          <div className="pi-v5-search">
            <Search size={14} />
            <input
              type="text"
              placeholder="搜品牌、型号、外观特征…"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
            />
          </div>
          <button
            type="button"
            className="pi-v5-btn"
            onClick={() =>
              onJumpToAttrLibrary({
                category: selCategory,
                normBrand: selBrand,
                normModel: selModel,
              })
            }
          >
            <Sparkles size={13} />
            <span>查看当前范围属性库</span>
            <ArrowUpRight size={13} />
          </button>
          <button
            type="button"
            className="pi-v5-btn"
            onClick={() => {
              void loadTree();
              void loadEntities();
            }}
          >
            <RefreshCw size={13} className={treeLoading ? "desktop-studio-spin" : ""} />
          </button>
        </div>
      </div>

      {/* Filter Pills */}
      <div className="pi-v5-filter-row">
        {(
          [
            { id: "all", label: "全部标准商品" },
            { id: "vision_alert", label: `看图矛盾告警 (${summary?.visionAlertEntities ?? 0})` },
            { id: "conflict", label: `多值待选 (${summary?.conflictEntities ?? 0})` },
            { id: "pending_model", label: `待定型号 (${summary?.pendingModelEntities ?? 0})` },
            { id: "confirmed", label: "已确认定稿" },
          ] as const
        ).map((pill) => (
          <button
            key={pill.id}
            type="button"
            className={`pi-v5-pill ${filterMode === pill.id ? "is-active" : ""}`}
            onClick={() => setFilterMode(pill.id)}
          >
            {pill.label}
          </button>
        ))}

        {mergePickIds.length >= 2 && (
          <button
            type="button"
            className="pi-v5-btn is-primary"
            disabled={savingAction}
            onClick={() => void handleMergeSelected()}
          >
            <GitMerge size={13} />
            <span>合并选中的 {mergePickIds.length} 个标准商品</span>
          </button>
        )}
      </div>

      {/* Main 3-Column Workbench: Nav Tree | Model Entities Grid | Selected Standard Product Detail */}
      <div className="pi-v5-body">
        {/* Column 1: Category -> Brand -> Model Tree */}
        <aside className="pi-v5-nav">
          <div className="pi-v5-nav-head">
            <span>分类 / 品牌 / 型号</span>
            {(selCategory !== "all" || selBrand !== "all" || selModel !== "all") && (
              <button
                type="button"
                className="pi-v5-link-btn"
                onClick={() => {
                  setSelCategory("all");
                  setSelBrand("all");
                  setSelModel("all");
                }}
              >
                重置
              </button>
            )}
          </div>
          {treeLoading && !tree ? (
            <div className="pi-v5-empty"><Loader2 size={16} className="desktop-studio-spin" /> 加载目录…</div>
          ) : !tree || tree.categories.length === 0 ? (
            <div className="pi-v5-empty">暂无 v5 归组商品，跑完批次后将自动按「分类 → 品牌 → 型号」呈现。</div>
          ) : (
            <div className="pi-v5-tree">
              {tree.categories.map((cat) => {
                const catOpen = Boolean(expandedCats[cat.category]);
                const catActive = selCategory === cat.category && selBrand === "all" && selModel === "all";
                return (
                  <div key={cat.category} className="pi-v5-tree-cat">
                    <div className={`pi-v5-tree-row ${catActive ? "is-active" : ""}`}>
                      <button
                        type="button"
                        className="pi-v5-tree-toggle"
                        onClick={() => setExpandedCats((p) => ({ ...p, [cat.category]: !p[cat.category] }))}
                      >
                        {catOpen ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
                      </button>
                      <button
                        type="button"
                        className="pi-v5-tree-label"
                        onClick={() => {
                          setSelCategory(cat.category);
                          setSelBrand("all");
                          setSelModel("all");
                          setExpandedCats((p) => ({ ...p, [cat.category]: true }));
                        }}
                      >
                        <span>{cat.category}</span>
                        <span className="pi-v5-cnt">{cat.entityCount}</span>
                      </button>
                    </div>

                    {catOpen && (
                      <div className="pi-v5-tree-children">
                        {cat.brands.map((br) => {
                          const bk = `${cat.category}::${br.normBrand}`;
                          const brOpen = Boolean(expandedBrands[bk]);
                          const brActive = selCategory === cat.category && selBrand === br.normBrand && selModel === "all";
                          return (
                            <div key={bk}>
                              <div className={`pi-v5-tree-row is-brand ${brActive ? "is-active" : ""}`}>
                                <button
                                  type="button"
                                  className="pi-v5-tree-toggle"
                                  onClick={() => setExpandedBrands((p) => ({ ...p, [bk]: !p[bk] }))}
                                >
                                  {brOpen ? <ChevronDown size={12} /> : <ChevronRight size={12} />}
                                </button>
                                <button
                                  type="button"
                                  className="pi-v5-tree-label"
                                  onClick={() => {
                                    setSelCategory(cat.category);
                                    setSelBrand(br.normBrand);
                                    setSelModel("all");
                                    setExpandedBrands((p) => ({ ...p, [bk]: true }));
                                  }}
                                >
                                  <span className="pi-v5-ellipsis">{br.brand}</span>
                                  <span className="pi-v5-cnt">{br.entityCount}</span>
                                </button>
                              </div>

                              {brOpen && (
                                <div className="pi-v5-tree-models">
                                  {br.models.map((m) => {
                                    const mActive =
                                      selCategory === cat.category && selBrand === br.normBrand && selModel === m.normModel;
                                    return (
                                      <button
                                        key={`${bk}::${m.normModel}`}
                                        type="button"
                                        className={`pi-v5-model-row ${mActive ? "is-active" : ""}`}
                                        onClick={() => {
                                          setSelCategory(cat.category);
                                          setSelBrand(br.normBrand);
                                          setSelModel(m.normModel);
                                        }}
                                      >
                                        <span className="pi-v5-ellipsis">
                                          {m.isPendingModel ? "待定型号" : m.modelCode}
                                        </span>
                                        <span className="pi-v5-model-badges">
                                          {m.entityCount >= 2 && (
                                            <span className="pi-v5-multi-tag" title="该型号下纯看图拆出多个不同商品">
                                              {m.entityCount}款
                                            </span>
                                          )}
                                          {m.visionAlertCount > 0 && <span className="pi-v5-dot-red" title="有看图矛盾告警" />}
                                        </span>
                                      </button>
                                    );
                                  })}
                                </div>
                              )}
                            </div>
                          );
                        })}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </aside>

        {/* Column 2: Standard Products under Selected Category / Brand / Model */}
        <section className="pi-v5-list-col">
          <div className="pi-v5-list-head">
            <div>
              <strong>
                {selModel !== "all"
                  ? `型号 ${entities[0]?.modelCode || selModel} 下的不同商品`
                  : selBrand !== "all"
                    ? `${entities[0]?.brand || selBrand} · 标准商品`
                    : selCategory !== "all"
                      ? `${selCategory} · 标准商品`
                      : "全部标准商品"}
              </strong>
              <span className="pi-v5-sub-cnt">共 {entitiesTotal} 个</span>
            </div>
            {selModel !== "all" && (
              <button
                type="button"
                className="pi-v5-link-btn"
                onClick={() =>
                  onJumpToAttrLibrary({ category: selCategory, normBrand: selBrand, normModel: selModel })
                }
              >
                该型号属性库 →
              </button>
            )}
          </div>

          {entitiesLoading ? (
            <div className="pi-v5-empty"><Loader2 size={16} className="desktop-studio-spin" /> 加载标准商品…</div>
          ) : entities.length === 0 ? (
            <div className="pi-v5-empty">当前筛选条件下暂无标准商品</div>
          ) : (
            <div className="pi-v5-card-list">
              {entities.map((ent) => {
                const active = ent.id === selectedEntityId;
                const checked = mergePickIds.includes(ent.id);
                const gInfo = GRADE_LABEL[ent.evidenceGrade] || GRADE_LABEL.D;
                return (
                  <div
                    key={ent.id}
                    className={`pi-v5-ent-card ${active ? "is-active" : ""}`}
                    onClick={() => setSelectedEntityId(ent.id)}
                  >
                    <div className="pi-v5-ent-thumb">
                      {ent.repImageUrl ? (
                        <img src={ent.repImageUrl} alt={ent.variantLabel || ent.modelCode} />
                      ) : (
                        <ImageIcon size={20} />
                      )}
                      <input
                        type="checkbox"
                        className="pi-v5-ent-check"
                        checked={checked}
                        title="勾选以合并同款标准商品"
                        onClick={(e) => e.stopPropagation()}
                        onChange={(e) => {
                          setMergePickIds((prev) =>
                            e.target.checked ? [...prev, ent.id] : prev.filter((x) => x !== ent.id),
                          );
                        }}
                      />
                    </div>
                    <div className="pi-v5-ent-meta">
                      <div className="pi-v5-ent-title-row">
                        <span className="pi-v5-ent-brand">{ent.brand}</span>
                        <span className="pi-v5-ent-model">{ent.modelCode}</span>
                      </div>
                      <div className="pi-v5-ent-variant">{ent.variantLabel || "标准外观款"}</div>
                      <div className="pi-v5-ent-tags">
                        <span className={`pi-v5-badge ${gInfo.cls}`}>{gInfo.text}</span>
                        <span className="pi-v5-badge is-neutral">{ent.sourceRecordCount} 条源记录</span>
                        <span className="pi-v5-badge is-neutral">{ent.attrCount} 项属性</span>
                        {ent.visionAlerts > 0 && (
                          <span className="pi-v5-badge is-alert">看图矛盾 {ent.visionAlerts}</span>
                        )}
                        {ent.multiValueAttrs > 0 && (
                          <span className="pi-v5-badge is-warn">多值 {ent.multiValueAttrs}</span>
                        )}
                        {ent.status === "confirmed" && <span className="pi-v5-badge is-ok">已定稿</span>}
                      </div>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </section>

        {/* Column 3: Standard Product Detail Workbench */}
        <section className="pi-v5-detail-col">
          {detailLoading && !detail ? (
            <div className="pi-v5-empty"><Loader2 size={18} className="desktop-studio-spin" /> 加载详情…</div>
          ) : !detail ? (
            <div className="pi-v5-empty">在左侧选择一个标准商品查看多来源属性、看图推荐与旗下源记录</div>
          ) : (
            <div className="pi-v5-detail-scroll">
              {/* Header */}
              <div className="pi-v5-detail-header">
                <div>
                  <div className="pi-v5-detail-crumb">
                    <span>{detail.category}</span>
                    <span>/</span>
                    <span>{detail.brand}</span>
                    <span>/</span>
                    <strong>{detail.modelCode}</strong>
                    {detail.variantLabel && <span className="pi-v5-variant-pill">{detail.variantLabel}</span>}
                  </div>
                  {detail.visionSummary && <p className="pi-v5-vision-line">看图摘要：{detail.visionSummary}</p>}
                </div>
                <div className="pi-v5-detail-actions">
                  <button
                    type="button"
                    className="pi-v5-btn is-ok"
                    disabled={savingAction}
                    onClick={() => void handleSetStatus("confirmed")}
                  >
                    <CheckCircle2 size={13} />
                    <span>确认定稿</span>
                  </button>
                  <button
                    type="button"
                    className="pi-v5-btn is-danger"
                    disabled={savingAction}
                    onClick={() => void handleSetStatus("flagged_wrong_photo")}
                  >
                    <XCircle size={13} />
                    <span>标错图</span>
                  </button>
                </div>
              </div>

              {/* Dual Images + Sibling Strip */}
              <div className="pi-v5-media-grid">
                <div className="pi-v5-photo-card">
                  <button
                    type="button"
                    className="pi-v5-photo-btn"
                    onClick={() =>
                      detail.repImageUrl &&
                      setZoomImg({ url: detail.repImageUrl, caption: `标准商品代表图 · ${detail.variantLabel}` })
                    }
                  >
                    {detail.repImageUrl ? <img src={detail.repImageUrl} alt="代表实拍图" /> : <ImageIcon size={24} />}
                  </button>
                  <div className="pi-v5-photo-cap">标准商品代表图（挂 {detail.sourceRecordCount} 条源记录）</div>
                </div>

                {detail.refImages.length > 0 && (
                  <div className="pi-v5-photo-card">
                    <button
                      type="button"
                      className="pi-v5-photo-btn"
                      onClick={() =>
                        setZoomImg({
                          url: resolveRefImageUrl(detail.refImages[0].imageUrl),
                          caption: `来源参考官图 · ${detail.refImages[0].domain || ""}`,
                        })
                      }
                    >
                      <img src={resolveRefImageUrl(detail.refImages[0].imageUrl)} alt="参考官图" />
                    </button>
                    <div className="pi-v5-photo-cap">
                      来源参考官图 · {detail.refImages[0].domain || "权威来源"}
                    </div>
                  </div>
                )}

                {detail.searchSources.length > 0 && (
                  <div className="pi-v5-sources-box">
                    <div className="pi-v5-box-title">联网查证来源 ({detail.searchSources.length})</div>
                    <div className="pi-v5-source-links">
                      {detail.searchSources.map((s, i) => (
                        <a key={`${s.url}-${i}`} href={s.url} target="_blank" rel="noreferrer">
                          <span className={`pi-v5-badge ${GRADE_LABEL[s.grade || "B"]?.cls || "is-grade-b"}`}>
                            {s.grade || "B"}
                          </span>
                          <span className="pi-v5-ellipsis">{s.title || s.url}</span>
                          <ExternalLink size={11} />
                        </a>
                      ))}
                    </div>
                    {detail.searchNote && <p className="pi-v5-note-text">{detail.searchNote}</p>}
                  </div>
                )}
              </div>

              {/* Sibling Entities under the same model */}
              {detail.siblingEntities.length > 0 && (
                <div className="pi-v5-siblings-bar">
                  <span className="pi-v5-box-title">
                    <Layers size={13} /> 同型号其他不同外观商品 ({detail.siblingEntities.length})：
                  </span>
                  <div className="pi-v5-siblings-list">
                    {detail.siblingEntities.map((sb) => (
                      <button
                        key={sb.id}
                        type="button"
                        className="pi-v5-sibling-chip"
                        onClick={() => setSelectedEntityId(sb.id)}
                      >
                        {sb.repImageUrl && <img src={sb.repImageUrl} alt={sb.variantLabel} />}
                        <span>{sb.variantLabel || sb.id}</span>
                        <small>{sb.sourceRecordCount}条</small>
                      </button>
                    ))}
                  </div>
                </div>
              )}

              {/* Multi-Value Multi-Source Attributes Panel */}
              <div className="pi-v5-section">
                <div className="pi-v5-sec-head">
                  <div className="pi-v5-sec-tabs">
                    <button
                      type="button"
                      className={attrTab === "all" ? "is-active" : ""}
                      onClick={() => setAttrTab("all")}
                    >
                      全部属性 ({detail.attributes.length})
                    </button>
                    <button
                      type="button"
                      className={attrTab === "attention" ? "is-active" : ""}
                      onClick={() => setAttrTab("attention")}
                    >
                      多值 / 看图告警 ({attentionCount})
                    </button>
                    <button
                      type="button"
                      className={attrTab === "clean" ? "is-active" : ""}
                      onClick={() => setAttrTab("clean")}
                    >
                      单值一致 ({detail.attributes.length - attentionCount})
                    </button>
                  </div>
                  <button
                    type="button"
                    className="pi-v5-link-btn"
                    onClick={() =>
                      onJumpToAttrLibrary({
                        category: detail.category,
                        normBrand: detail.normBrand,
                        normModel: detail.normModel,
                      })
                    }
                  >
                    在属性库看同型号对比 →
                  </button>
                </div>

                {detail.visionAuditNote && (
                  <div className="pi-v5-vision-banner">
                    <Eye size={14} />
                    <span>独立看图裁判：{detail.visionAuditNote}</span>
                  </div>
                )}

                <div className="pi-v5-attr-list">
                  {filteredAttrs.map((attr) => {
                    const isEditing = editingAttr === attr.attrName;
                    return (
                      <div
                        key={attr.normAttrName}
                        className={`pi-v5-attr-card ${
                          attr.hasVisionAlert ? "is-vision-alert" : attr.hasConflict ? "is-conflict" : ""
                        }`}
                      >
                        <div className="pi-v5-attr-head">
                          <div className="pi-v5-attr-name-wrap">
                            <strong>{attr.attrName}</strong>
                            {attr.hasVisionAlert && (
                              <span className="pi-v5-badge is-alert">
                                <AlertTriangle size={11} /> 看图发现新矛盾值
                              </span>
                            )}
                            {attr.hasConflict && !attr.hasVisionAlert && (
                              <span className="pi-v5-badge is-warn">多值 ({attr.valueCount})</span>
                            )}
                            {attr.hasVisionSupplement && (
                              <span className="pi-v5-badge is-vision">看图补充</span>
                            )}
                            {attr.isHumanLocked && <span className="pi-v5-badge is-ok">人工锁定</span>}
                          </div>
                          <button
                            type="button"
                            className="pi-v5-link-btn"
                            onClick={() => {
                              if (isEditing) {
                                setEditingAttr(null);
                              } else {
                                setEditingAttr(attr.attrName);
                                setEditDraft(attr.recommendedValue || "");
                              }
                            }}
                          >
                            <Pencil size={11} /> {isEditing ? "取消" : "手改/新增"}
                          </button>
                        </div>

                        {/* Candidate Values with Full Multi-Source Provenance */}
                        <div className="pi-v5-val-rows">
                          {attr.values.map((v) => (
                            <div
                              key={v.id}
                              className={`pi-v5-val-row ${v.isRecommended ? "is-recommended" : ""} ${
                                v.isVisionNew ? "is-vision-new" : ""
                              }`}
                            >
                              <div className="pi-v5-val-main">
                                <span className="pi-v5-val-text">{v.value}</span>
                                {v.isRecommended && (
                                  <span className="pi-v5-rec-tag">
                                    <Check size={11} />
                                    {v.recommendedBy === "vision"
                                      ? "看图推荐"
                                      : v.recommendedBy === "human"
                                        ? "人工定稿"
                                        : attr.valueCount >= 2
                                          ? "权威推荐"
                                          : "已采纳"}
                                  </span>
                                )}
                                {v.isVisionNew && <span className="pi-v5-badge is-alert">看图新增</span>}
                              </div>
                              <div className="pi-v5-val-right">
                                <div className="pi-v5-src-chips">
                                  {v.sources.map((s, idx) => renderSourceChip(s, idx))}
                                </div>
                                {!v.isRecommended && (
                                  <button
                                    type="button"
                                    className="pi-v5-pick-btn"
                                    disabled={savingAction}
                                    onClick={() => void handleSelectValue(attr, v.id)}
                                  >
                                    设为推荐
                                  </button>
                                )}
                              </div>
                              {v.recommendReason && (
                                <div className="pi-v5-val-reason">{v.recommendReason}</div>
                              )}
                            </div>
                          ))}
                        </div>

                        {isEditing && (
                          <div className="pi-v5-edit-bar">
                            <input
                              type="text"
                              value={editDraft}
                              placeholder={`输入「${attr.attrName}」的新值并锁定…`}
                              onChange={(e) => setEditDraft(e.target.value)}
                              onKeyDown={(e) => {
                                if (e.key === "Enter") void handleSaveCustomValue(attr.attrName);
                              }}
                            />
                            <button
                              type="button"
                              className="pi-v5-btn is-primary"
                              disabled={savingAction || !editDraft.trim()}
                              onClick={() => void handleSaveCustomValue(attr.attrName)}
                            >
                              保存锁定
                            </button>
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              </div>

              {/* Underlying Source Records Gallery */}
              <div className="pi-v5-section">
                <div className="pi-v5-sec-head">
                  <strong>旗下归并的源商品记录 ({detail.sourceRecords.length})</strong>
                </div>
                <div className="pi-v5-src-grid">
                  {detail.sourceRecords.map((sr) => (
                    <div key={sr.id} className="pi-v5-src-card">
                      <div className="pi-v5-src-thumb">
                        {sr.imageUrl ? (
                          <img
                            src={sr.imageUrl}
                            alt={sr.rawTitle}
                            onClick={() => setZoomImg({ url: sr.imageUrl, caption: sr.rawTitle })}
                          />
                        ) : (
                          <ImageIcon size={18} />
                        )}
                        {sr.isRep && <span className="pi-v5-rep-tag">代表图</span>}
                      </div>
                      <div className="pi-v5-src-body">
                        <div className="pi-v5-src-title" title={sr.rawTitle}>{sr.rawTitle}</div>
                        <div className="pi-v5-ent-tags">
                          <span className="pi-v5-badge is-neutral">{sr.sourceDataset}</span>
                          {sr.modelResolutionSource === "vision_search_recovered" && (
                            <span className="pi-v5-badge is-vision">带图搜补号</span>
                          )}
                          {Object.entries(sr.skuFields || {}).map(([k, v]) => (
                            <span key={k} className="pi-v5-badge is-neutral">
                              {k}: {v}
                            </span>
                          ))}
                        </div>
                        {sr.modelRecoveryNote && <div className="pi-v5-val-reason">{sr.modelRecoveryNote}</div>}
                        {detail.sourceRecords.length >= 2 && (
                          <button
                            type="button"
                            className="pi-v5-link-btn"
                            disabled={savingAction}
                            onClick={() => void handleSplitRecord(sr.id)}
                          >
                            <Scissors size={11} /> 拆成独立标准商品
                          </button>
                        )}
                      </div>
                    </div>
                  ))}
                </div>
              </div>
            </div>
          )}
        </section>
      </div>

      <Modal
        visible={Boolean(zoomImg)}
        title={zoomImg?.caption || "预览"}
        footer={null}
        onCancel={() => setZoomImg(null)}
        style={{ width: 640, maxWidth: "92vw" }}
      >
        {zoomImg && (
          <div style={{ textAlign: "center" }}>
            <img src={zoomImg.url} alt={zoomImg.caption} style={{ maxWidth: "100%", maxHeight: "72vh", borderRadius: 8 }} />
          </div>
        )}
      </Modal>
    </div>
  );
}
