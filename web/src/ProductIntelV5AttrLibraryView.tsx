import { useCallback, useEffect, useMemo, useState } from "react";
import { Modal } from "@arco-design/web-react";
import {
  AlertTriangle,
  Ban,
  GitMerge,
  Layers,
  Loader2,
  RefreshCw,
  RotateCcw,
  Search,
  Sparkles,
} from "lucide-react";
import type { OperationNotice } from "./DesktopNotice";
import {
  fetchV5AttrLibrary,
  fetchV5CatalogTree,
  postV5MergeAttrNames,
  postV5ToggleAttrDisabled,
  type V5AttrLibraryItem,
  type V5AttrLibraryResponse,
  type V5CatalogTreeResponse,
} from "./v5CatalogTypes";

interface ProductIntelV5AttrLibraryViewProps {
  profileId: string;
  initialScope?: { category: string; normBrand: string; normModel: string } | null;
  onNotice: (notice: OperationNotice) => void;
}

export function ProductIntelV5AttrLibraryView({
  profileId,
  initialScope,
  onNotice,
}: ProductIntelV5AttrLibraryViewProps) {
  const [tree, setTree] = useState<V5CatalogTreeResponse | null>(null);
  const [category, setCategory] = useState<string>(initialScope?.category || "all");
  const [normBrand, setNormBrand] = useState<string>(initialScope?.normBrand || "all");
  const [normModel, setNormModel] = useState<string>(initialScope?.normModel || "all");
  const [includeDisabled, setIncludeDisabled] = useState(false);
  const [query, setQuery] = useState("");
  const [debouncedQ, setDebouncedQ] = useState("");

  const [data, setData] = useState<V5AttrLibraryResponse | null>(null);
  const [loading, setLoading] = useState(false);

  // Merge attribute name modal
  const [mergeSource, setMergeSource] = useState<V5AttrLibraryItem | null>(null);
  const [mergeTarget, setMergeTarget] = useState("");
  const [mutating, setMutating] = useState(false);

  useEffect(() => {
    if (initialScope) {
      setCategory(initialScope.category || "all");
      setNormBrand(initialScope.normBrand || "all");
      setNormModel(initialScope.normModel || "all");
    }
  }, [initialScope]);

  useEffect(() => {
    const t = window.setTimeout(() => setDebouncedQ(query.trim()), 240);
    return () => window.clearTimeout(t);
  }, [query]);

  const loadTree = useCallback(async () => {
    try {
      setTree(await fetchV5CatalogTree(profileId));
    } catch {
      // handled cleanly by library fetch
    }
  }, [profileId]);

  const loadLibrary = useCallback(async () => {
    setLoading(true);
    try {
      const res = await fetchV5AttrLibrary({
        profileId,
        category,
        normBrand,
        normModel,
        includeDisabled,
        q: debouncedQ,
      });
      setData(res);
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "加载动态属性库失败" });
    } finally {
      setLoading(false);
    }
  }, [profileId, category, normBrand, normModel, includeDisabled, debouncedQ, onNotice]);

  useEffect(() => {
    void loadTree();
  }, [loadTree]);

  useEffect(() => {
    void loadLibrary();
  }, [loadLibrary]);

  const brandOptions = useMemo(() => {
    if (!tree) return [];
    if (category === "all") {
      const m = new Map<string, { normBrand: string; brand: string; entityCount: number }>();
      for (const c of tree.categories) {
        for (const b of c.brands) {
          const cur = m.get(b.normBrand);
          if (cur) cur.entityCount += b.entityCount;
          else m.set(b.normBrand, { normBrand: b.normBrand, brand: b.brand, entityCount: b.entityCount });
        }
      }
      return Array.from(m.values()).sort((a, b) => b.entityCount - a.entityCount);
    }
    return tree.categories.find((c) => c.category === category)?.brands || [];
  }, [tree, category]);

  const modelOptions = useMemo(() => {
    if (!tree || normBrand === "all") return [];
    const cats = category === "all" ? tree.categories : tree.categories.filter((c) => c.category === category);
    const out: Array<{ normModel: string; modelCode: string; entityCount: number }> = [];
    const seen = new Set<string>();
    for (const c of cats) {
      const br = c.brands.find((b) => b.normBrand === normBrand);
      if (!br) continue;
      for (const m of br.models) {
        if (seen.has(m.normModel)) continue;
        seen.add(m.normModel);
        out.push({ normModel: m.normModel, modelCode: m.modelCode, entityCount: m.entityCount });
      }
    }
    return out;
  }, [tree, category, normBrand]);

  const effectiveCatForMutation = category !== "all" ? category : tree?.categories[0]?.category || "";

  const handleMergeNames = async () => {
    if (!mergeSource || !mergeTarget.trim() || !effectiveCatForMutation) return;
    setMutating(true);
    try {
      const res = await postV5MergeAttrNames({
        profileId,
        category: effectiveCatForMutation,
        sourceName: mergeSource.attrName,
        targetName: mergeTarget.trim(),
      });
      setMergeSource(null);
      setMergeTarget("");
      await loadLibrary();
      onNotice({
        state: "success",
        title: `已合并属性名「${mergeSource.attrName}」→「${res.mergedInto}」（影响 ${res.affectedEntities} 个商品）`,
      });
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "合并属性名失败" });
    } finally {
      setMutating(false);
    }
  };

  const handleToggleDisabled = async (item: V5AttrLibraryItem) => {
    if (!effectiveCatForMutation) {
      onNotice({ state: "error", title: "请先选择一个分类再屏蔽或恢复属性名" });
      return;
    }
    setMutating(true);
    try {
      await postV5ToggleAttrDisabled({
        profileId,
        category: effectiveCatForMutation,
        attrName: item.attrName,
        disabled: !item.disabled,
      });
      await loadLibrary();
      onNotice({ state: "success", title: item.disabled ? `已恢复属性「${item.attrName}」` : `已屏蔽噪音属性「${item.attrName}」` });
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "操作失败" });
    } finally {
      setMutating(false);
    }
  };

  return (
    <div className="pi-v5-attrlib-shell">
      {/* 3-Level Cascading Drill-Down Bar: Category -> Brand -> Model */}
      <div className="pi-v5-attrlib-bar">
        <div className="pi-v5-select-group">
          <label>
            <span>分类</span>
            <select
              value={category}
              onChange={(e) => {
                setCategory(e.target.value);
                setNormBrand("all");
                setNormModel("all");
              }}
            >
              <option value="all">全部分类</option>
              {(tree?.categories || []).map((c) => (
                <option key={c.category} value={c.category}>
                  {c.category} ({c.entityCount})
                </option>
              ))}
            </select>
          </label>

          <label>
            <span>品牌</span>
            <select
              value={normBrand}
              onChange={(e) => {
                setNormBrand(e.target.value);
                setNormModel("all");
              }}
            >
              <option value="all">全部品牌</option>
              {brandOptions.map((b) => (
                <option key={b.normBrand} value={b.normBrand}>
                  {b.brand} ({b.entityCount})
                </option>
              ))}
            </select>
          </label>

          <label>
            <span>型号</span>
            <select
              value={normModel}
              disabled={normBrand === "all"}
              onChange={(e) => setNormModel(e.target.value)}
            >
              <option value="all">{normBrand === "all" ? "先选品牌" : "全部型号"}</option>
              {modelOptions.map((m) => (
                <option key={m.normModel} value={m.normModel}>
                  {m.modelCode} ({m.entityCount}款)
                </option>
              ))}
            </select>
          </label>
        </div>

        <div className="pi-v5-top-actions">
          <div className="pi-v5-search">
            <Search size={14} />
            <input
              type="text"
              placeholder="搜属性名或属性值…"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
            />
          </div>
          <label className="pi-v5-chk">
            <input type="checkbox" checked={includeDisabled} onChange={(e) => setIncludeDisabled(e.target.checked)} />
            <span>含已屏蔽</span>
          </label>
          <button type="button" className="pi-v5-btn" onClick={() => void loadLibrary()}>
            <RefreshCw size={13} className={loading ? "desktop-studio-spin" : ""} />
          </button>
        </div>
      </div>

      {/* Scope Summary Banner */}
      <div className="pi-v5-scope-strip">
        <Sparkles size={14} />
        <span>
          当前下钻范围：<strong>{category === "all" ? "全部分类" : category}</strong>
          {normBrand !== "all" && <> → <strong>{brandOptions.find((b) => b.normBrand === normBrand)?.brand || normBrand}</strong></>}
          {normModel !== "all" && <> → <strong>{modelOptions.find((m) => m.normModel === normModel)?.modelCode || normModel}</strong></>}
        </span>
        <span className="pi-v5-scope-metrics">
          覆盖 <strong>{data?.scope.entityCount ?? 0}</strong> 个标准商品 · 自然生长出{" "}
          <strong>{data?.totalAttributes ?? 0}</strong> 个开放属性项
        </span>
      </div>

      {loading && !data ? (
        <div className="pi-v5-empty"><Loader2 size={18} className="desktop-studio-spin" /> 加载动态属性库…</div>
      ) : !data || data.totalAttributes === 0 ? (
        <div className="pi-v5-empty">当前层级下暂无开放生长出的属性记录</div>
      ) : (
        <div className="pi-v5-attrlib-content">
          {/* Model-Level Exclusive View: Entities Strip + Shared Specs vs Variant Diffs! */}
          {data.scope.isModelScope && (
            <div className="pi-v5-model-compare-wrap">
              {data.entitiesInScope.length > 0 && (
                <div className="pi-v5-siblings-bar">
                  <span className="pi-v5-box-title">
                    <Layers size={13} /> 该型号下的标准商品 ({data.entitiesInScope.length})：
                  </span>
                  <div className="pi-v5-siblings-list">
                    {data.entitiesInScope.map((e) => (
                      <div key={e.id} className="pi-v5-sibling-chip">
                        {e.repImageUrl && <img src={e.repImageUrl} alt={e.variantLabel} />}
                        <span>{e.variantLabel || e.id}</span>
                        <small>{e.sourceRecordCount}条</small>
                      </div>
                    ))}
                  </div>
                </div>
              )}

              <div className="pi-v5-model-split-grid">
                <div className="pi-v5-panel">
                  <div className="pi-v5-panel-title">
                    同型号变种分化项 ({data.variantDiffs.length})
                    <small>决定该型号拆成多个不同外观商品的关键属性</small>
                  </div>
                  {data.variantDiffs.length === 0 ? (
                    <div className="pi-v5-muted">该型号下各标准商品暂无分化项（或仅 1 个标准商品）</div>
                  ) : (
                    <div className="pi-v5-diff-list">
                      {data.variantDiffs.map((item) => (
                        <div key={item.normAttrName} className="pi-v5-diff-row">
                          <strong>{item.attrName}</strong>
                          <div className="pi-v5-diff-ents">
                            {(item.byEntity || []).map((be) => (
                              <div key={be.entityId} className="pi-v5-diff-ent-chip">
                                {be.repImageUrl && <img src={be.repImageUrl} alt={be.variantLabel} />}
                                <span className="pi-v5-diff-vl">{be.variantLabel || "款"}:</span>
                                <strong>{be.value}</strong>
                              </div>
                            ))}
                          </div>
                        </div>
                      ))}
                    </div>
                  )}
                </div>

                <div className="pi-v5-panel">
                  <div className="pi-v5-panel-title">
                    同型号共享硬参数 ({data.sharedSpecs.length})
                    <small>该型号下所有标准商品保持一致的共同属性</small>
                  </div>
                  <div className="pi-v5-shared-grid">
                    {data.sharedSpecs.map((item) => (
                      <div key={item.normAttrName} className="pi-v5-shared-cell">
                        <span>{item.attrName}</span>
                        <strong>{item.sharedValue}</strong>
                      </div>
                    ))}
                  </div>
                </div>
              </div>
            </div>
          )}

          {/* Full Open Attribute Library Cards */}
          <div className="pi-v5-lib-grid">
            {data.attributes.map((item) => (
              <div key={item.normAttrName} className={`pi-v5-lib-card ${item.disabled ? "is-disabled" : ""}`}>
                <div className="pi-v5-lib-head">
                  <div>
                    <div className="pi-v5-lib-title">
                      <strong>{item.attrName}</strong>
                      {item.disabled && <span className="pi-v5-badge is-neutral">已屏蔽</span>}
                      {item.visionAlertCount > 0 && (
                        <span className="pi-v5-badge is-alert">
                          <AlertTriangle size={10} /> 看图矛盾 {item.visionAlertCount}
                        </span>
                      )}
                      {item.multiValueEntityCount > 0 && (
                        <span className="pi-v5-badge is-warn">多值商品 {item.multiValueEntityCount}</span>
                      )}
                    </div>
                    {item.aliases.length > 0 && (
                      <div className="pi-v5-aliases">已归并同义名：{item.aliases.join("、")}</div>
                    )}
                  </div>
                  <div className="pi-v5-lib-ops">
                    {category !== "all" && (
                      <>
                        <button
                          type="button"
                          className="pi-v5-link-btn"
                          disabled={mutating}
                          onClick={() => {
                            setMergeSource(item);
                            setMergeTarget("");
                          }}
                        >
                          <GitMerge size={11} /> 合并属性名
                        </button>
                        <button
                          type="button"
                          className="pi-v5-link-btn"
                          disabled={mutating}
                          onClick={() => void handleToggleDisabled(item)}
                        >
                          {item.disabled ? <RotateCcw size={11} /> : <Ban size={11} />}
                          {item.disabled ? "恢复" : "屏蔽"}
                        </button>
                      </>
                    )}
                  </div>
                </div>

                {/* Coverage bar */}
                <div className="pi-v5-cov-row">
                  <div className="pi-v5-cov-bar">
                    <div style={{ width: `${Math.min(100, item.coveragePct)}%` }} />
                  </div>
                  <span>
                    覆盖率 {item.coveragePct}%（{item.entityCount}/{data.scope.entityCount}）· {item.distinctValueCount} 个值
                  </span>
                </div>

                {/* Top Values Distribution */}
                <div className="pi-v5-val-chips">
                  {item.values.slice(0, 18).map((v) => (
                    <span key={v.value} className="pi-v5-val-chip">
                      <span>{v.value}</span>
                      <small>{v.entityCount}</small>
                    </span>
                  ))}
                  {item.distinctValueCount > 18 && (
                    <span className="pi-v5-val-chip is-more">+{item.distinctValueCount - 18} 个更多值</span>
                  )}
                </div>
              </div>
            ))}
          </div>
        </div>
      )}

      <Modal
        visible={Boolean(mergeSource)}
        title={`合并属性名「${mergeSource?.attrName || ""}」`}
        okText="确认合并"
        cancelText="取消"
        confirmLoading={mutating}
        onOk={() => void handleMergeNames()}
        onCancel={() => setMergeSource(null)}
      >
        <p style={{ marginTop: 0, fontSize: 13 }}>
          将 <strong>{category}</strong> 下的 <strong>{mergeSource?.attrName}</strong> 合并到目标标准属性名，历史值与多来源将自动合并，且以后新抽到此同义名也会自动归并：
        </p>
        <input
          type="text"
          className="pi-v5-modal-input"
          placeholder="输入目标属性名（例如：表径、外部材质）"
          value={mergeTarget}
          onChange={(e) => setMergeTarget(e.target.value)}
        />
      </Modal>
    </div>
  );
}
