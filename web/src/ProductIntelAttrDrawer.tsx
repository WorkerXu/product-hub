import { useEffect, useRef } from "react";
import { createPortal } from "react-dom";
import { ArrowUpRight, Ban, Check, Copy, Pencil, Power, RotateCcw, Trash2, X } from "lucide-react";
import {
  classifyV4Attribute,
  formatV4Granularity,
  isV4RouteAttr,
  resolveV4VisualDetail,
  resolveV4VisualPolicy,
  type V4ProfileMeta,
} from "./productIntelV4";
import type {
  PiAttributeDef,
  PiExtractionStrategy,
  PiImagePolicy,
  PiProfileTree,
  PiTreeNode,
  PiValueType,
} from "./productIntelTypes";

const VALUE_TYPE_LABELS: Record<PiValueType, string> = {
  text: "文本",
  enum: "枚举",
  numeric: "数值",
  composite: "复合拆分",
  identifier: "标识编码",
};

const IMAGE_POLICY_LABELS: Record<PiImagePolicy, string> = {
  never: "不看图",
  on_missing: "缺失时补抽",
  on_ambiguous: "缺失或存疑时补抽",
  always: "始终看图",
};

const STRATEGY_SHORT_LABELS: Record<PiExtractionStrategy, string> = {
  standard_guided: "标准词分批",
  exact_code: "精确编码",
  raw_only: "数值/纯文本",
};

function resolveAttrStrategy(attr: PiAttributeDef): PiExtractionStrategy {
  if (
    attr.extractionStrategy === "standard_guided" ||
    attr.extractionStrategy === "exact_code" ||
    attr.extractionStrategy === "raw_only"
  ) {
    return attr.extractionStrategy;
  }
  if (attr.groupingMode === "exact_dict") return "exact_code";
  if (attr.groupingMode === "none") return "raw_only";
  return "standard_guided";
}

export function formatScopeText(
  scopes: string[] | undefined,
  attrLabelByCode: Map<string, string>,
  isV4Profile: boolean,
  v4Category: string | undefined,
  legacyStrategy: PiExtractionStrategy,
): { text: string; isScoped: boolean } {
  const clean = (scopes || []).map((s) => String(s || "").trim()).filter(Boolean);
  if (clean.length > 0) {
    const names = clean.map((code) => attrLabelByCode.get(code) || code);
    return { text: `按${names.join(" + ")}`, isScoped: true };
  }
  if (isV4Profile) {
    if (v4Category === "measure" || v4Category === "route") {
      return { text: "不归组", isScoped: false };
    }
    return { text: "全局", isScoped: false };
  }
  if (legacyStrategy === "raw_only") {
    return { text: "不归组", isScoped: false };
  }
  return { text: "全局", isScoped: false };
}

export interface ProductIntelAttrDrawerProps {
  attr: PiAttributeDef | null;
  isInherited: boolean;
  selectedNode: PiTreeNode | null;
  profileTree: PiProfileTree | null;
  isV4Profile: boolean;
  v4Meta: V4ProfileMeta | null;
  isSelectedNodeTerminal?: boolean;
  locked?: boolean;
  actionBusy?: boolean;
  attrLabelByCode: Map<string, string>;
  copiedKey: string | null;
  onCopy: (key: string, text: string, label?: string) => void;
  onEdit?: (attr: PiAttributeDef) => void;
  onToggleEnabled?: (attr: PiAttributeDef) => void;
  onDelete?: (attr: PiAttributeDef) => void;
  onOverrideInherited?: (attr: PiAttributeDef) => void;
  onToggleDisableInherited?: (attr: PiAttributeDef, shouldDisable: boolean) => void;
  onJumpToSourceNode?: (sourceNodeId: string, attrCode: string) => void;
  onClose: () => void;
}

export function ProductIntelAttrDrawer({
  attr,
  isInherited,
  selectedNode,
  profileTree,
  isV4Profile,
  v4Meta,
  isSelectedNodeTerminal = false,
  locked = false,
  actionBusy = false,
  attrLabelByCode,
  copiedKey,
  onCopy,
  onEdit,
  onToggleEnabled,
  onDelete,
  onOverrideInherited,
  onToggleDisableInherited,
  onJumpToSourceNode,
  onClose,
}: ProductIntelAttrDrawerProps) {
  const drawerRef = useRef<HTMLElement>(null);
  const bodyRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!attr) return;
    bodyRef.current?.scrollTo({ top: 0 });
  }, [attr?.id, isInherited]);

  useEffect(() => {
    if (!attr) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      if (document.querySelector(".arco-modal-wrapper, dialog[open]")) return;
      event.preventDefault();
      onClose();
    };
    const onMouseDown = (event: MouseEvent) => {
      const target = event.target as HTMLElement | null;
      if (!target) return;
      if (drawerRef.current?.contains(target)) return;
      if (target.closest(".pi-attr-row")) return;
      if (target.closest(".arco-modal-wrapper, .arco-modal-mask, .arco-select-popup, .desktop-notice, .run-feedback")) return;
      onClose();
    };
    window.addEventListener("keydown", onKeyDown);
    document.addEventListener("mousedown", onMouseDown);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      document.removeEventListener("mousedown", onMouseDown);
    };
  }, [attr, onClose]);

  if (!attr || typeof document === "undefined") return null;

  const isDisabledHere = Boolean(attr.disabledByThisNode);
  const isDisabledUp = Boolean(attr.disabledByAncestor);
  const isDisabled = isDisabledHere || isDisabledUp;
  const isRouteAttr = isV4Profile && isV4RouteAttr(attr);
  const writeDisabled = locked || actionBusy;
  const strat = resolveAttrStrategy(attr);
  const v4Mech = isV4Profile ? classifyV4Attribute(attr) : null;
  const v4Vis = isV4Profile
    ? resolveV4VisualPolicy(attr, selectedNode, profileTree, v4Meta, { isDisabled })
    : null;
  const v4VisDetail =
    isV4Profile && v4Vis ? resolveV4VisualDetail(attr, selectedNode, profileTree, v4Meta, v4Vis) : null;

  const pc = attr.parseConfig || {};
  const ic = attr.imageConfig || {};
  const cleanDesc = String(attr.description || "").trim();
  const cleanHint = String(attr.extractionHint || "").trim();
  const showRulesSection = Boolean(cleanDesc || cleanHint);

  const scopeInfo = formatScopeText(attr.scopeAttrCodes, attrLabelByCode, isV4Profile, v4Mech?.category, strat);

  const targetUnit = String(pc.targetUnit ?? pc.unit ?? "").trim();
  const measureKind = String(pc.measureKind || "").toLowerCase();
  const unitText = targetUnit
    ? `${targetUnit}${measureKind === "multi_axis" ? " · 多轴" : ""}`
    : "";
  const parseMethodText = !targetUnit
    ? measureKind === "pattern"
      ? "格式归一"
      : pc.normalize
        ? typeof pc.normalize === "string"
          ? `归一 ${pc.normalize}`
          : "规则归一"
        : ""
    : "";

  const deriveCode = typeof pc.deriveFromAttr === "string" ? pc.deriveFromAttr.trim() : "";
  const deriveLabel = deriveCode
    ? attrLabelByCode.get(deriveCode)
      ? `${attrLabelByCode.get(deriveCode)} (${deriveCode})`
      : deriveCode
    : "";

  const routeTargets: string[] = Array.isArray(pc.routeConfig?.targetCategories)
    ? pc.routeConfig.targetCategories.map((x: unknown) => String(x || "").trim()).filter(Boolean)
    : [];
  const routeTerminal = String(pc.routeConfig?.terminalCategory || "").trim();

  const subFields: Array<{ key: string; label: string }> = Array.isArray(pc.subFields)
    ? pc.subFields
        .map((s: any) => ({ key: String(s?.key || "").trim(), label: String(s?.label || s?.key || "").trim() }))
        .filter((s) => Boolean(s.label))
    : [];

  const allowedEnumValues: string[] = Array.isArray(pc.allowedValues)
    ? pc.allowedValues.map((x: unknown) => String(x || "").trim()).filter(Boolean)
    : [];

  const granularityText = isV4Profile
    ? formatV4Granularity(attr)
    : attr.multiValue
      ? "多值"
      : "";

  const sourceFields = (attr.sourceFieldHints || []).map((s) => String(s || "").trim()).filter(Boolean);

  const hasV4VisualDetails = Boolean(
    v4VisDetail &&
      (v4VisDetail.partLabel ||
        v4VisDetail.targetRegionLabel ||
        v4VisDetail.contrastBoundary ||
        v4VisDetail.visualPrompt ||
        v4VisDetail.allowedValues.length > 0 ||
        v4VisDetail.abstainConditions.length > 0 ||
        v4VisDetail.enabledBranches.length > 0 ||
        v4VisDetail.abstainedBranches.length > 0),
  );

  const legacyVisualHint = !isV4Profile && attr.imagePolicy !== "never" ? String(ic.visualHint || "").trim() : "";
  const legacyMinConf =
    !isV4Profile && attr.imagePolicy === "on_ambiguous" && ic.minConfidence != null
      ? String(ic.minConfidence)
      : "";
  const hasLegacyVisualDetails = Boolean(legacyVisualHint || legacyMinConf);

  const nodeLabel = isInherited
    ? `${attr.sourceNodeName || "根层"} · 继承`
    : selectedNode?.name || "根层";

  const codeCopyId = `drawer:code:${attr.id}`;

  return createPortal(
    <>
      <div className="pi-attr-drawer-backdrop" aria-hidden="true" onClick={onClose} />
      <aside
        ref={drawerRef}
        className="pi-attr-drawer"
        role="dialog"
        aria-modal="false"
        aria-labelledby="pi-attr-drawer-title"
        data-testid="pi-attr-detail-drawer"
      >
        <header className="pi-attr-drawer-head">
          <div className="pi-attr-drawer-title-row">
            <h3 id="pi-attr-drawer-title" className="pi-attr-drawer-title">
              {attr.label}
            </h3>
            <button
              type="button"
              className="pi-attr-drawer-close"
              aria-label="关闭属性详情"
              title="关闭"
              onClick={onClose}
            >
              <X size={16} aria-hidden="true" />
            </button>
          </div>
          <div className="pi-attr-drawer-meta">
            <button
              type="button"
              className="pi-code-quiet pi-code-copy-btn"
              title={`点击复制编码 ${attr.code}`}
              onClick={() => onCopy(codeCopyId, attr.code, attr.code)}
            >
              <span>{attr.code}</span>
              {copiedKey === codeCopyId ? <Check size={10} aria-hidden="true" /> : <Copy size={10} aria-hidden="true" />}
            </button>
            <span className="pi-chip">{nodeLabel}</span>
            <span className="pi-chip">{VALUE_TYPE_LABELS[attr.valueType]}</span>
            {attr.overridesAncestor && <span className="pi-chip pi-chip-accent">覆写上级</span>}
            {attr.required && <span className="pi-chip pi-chip-warn">必填</span>}
            {attr.multiValue && <span className="pi-chip">多值</span>}
            <span className={`pi-status-dot ${!isDisabled && attr.enabled ? "is-ok" : "is-muted"}`}>
              {isDisabled ? "已屏蔽" : attr.enabled ? "启用" : "停用"}
            </span>
          </div>
          {isV4Profile && (
            <div className="pi-attr-drawer-actions" data-testid="pi-drawer-actions">
              {!isInherited ? (
                <>
                  {onEdit && (
                    <button
                      type="button"
                      className="pi-drawer-action-btn is-primary"
                      disabled={writeDisabled}
                      onClick={() => onEdit(attr)}
                    >
                      <Pencil size={12} aria-hidden="true" />
                      <span>编辑</span>
                    </button>
                  )}
                  {!isRouteAttr && onToggleEnabled && (
                    <button
                      type="button"
                      className="pi-drawer-action-btn"
                      disabled={writeDisabled}
                      onClick={() => onToggleEnabled(attr)}
                    >
                      <Power size={12} aria-hidden="true" />
                      <span>{attr.enabled ? "停用" : "启用"}</span>
                    </button>
                  )}
                  {!isRouteAttr && onDelete && (
                    <button
                      type="button"
                      className="pi-drawer-action-btn is-danger"
                      disabled={writeDisabled}
                      onClick={() => onDelete(attr)}
                    >
                      <Trash2 size={12} aria-hidden="true" />
                      <span>{attr.overridesAncestor ? "删除覆写" : "删除"}</span>
                    </button>
                  )}
                </>
              ) : (
                <>
                  {!isSelectedNodeTerminal && !isRouteAttr && !isDisabled && onOverrideInherited && (
                    <button
                      type="button"
                      className="pi-drawer-action-btn is-primary"
                      disabled={writeDisabled}
                      onClick={() => onOverrideInherited(attr)}
                    >
                      <Copy size={12} aria-hidden="true" />
                      <span>本层覆写</span>
                    </button>
                  )}
                  {!isSelectedNodeTerminal && !isRouteAttr && onToggleDisableInherited && (
                    <button
                      type="button"
                      className="pi-drawer-action-btn"
                      disabled={writeDisabled || isDisabledUp}
                      title={isDisabledUp ? "上级节点已屏蔽此属性" : undefined}
                      onClick={() => onToggleDisableInherited(attr, !isDisabledHere)}
                    >
                      {isDisabledHere ? (
                        <RotateCcw size={12} aria-hidden="true" />
                      ) : (
                        <Ban size={12} aria-hidden="true" />
                      )}
                      <span>{isDisabledHere ? "恢复继承" : "屏蔽"}</span>
                    </button>
                  )}
                  {attr.sourceNodeId && onJumpToSourceNode && (
                    <button
                      type="button"
                      className="pi-drawer-action-btn is-ghost"
                      onClick={() => onJumpToSourceNode(attr.sourceNodeId!, attr.code)}
                    >
                      <ArrowUpRight size={12} aria-hidden="true" />
                      <span>跳至根层</span>
                    </button>
                  )}
                </>
              )}
            </div>
          )}
        </header>

        <div ref={bodyRef} className="pi-attr-drawer-body">
          {showRulesSection && (
            <section className="pi-drawer-section" data-testid="pi-drawer-rules-section">
              <h4 className="pi-drawer-section-title">提取规则</h4>
              <div className="pi-drawer-rule-box">{cleanHint || cleanDesc}</div>
            </section>
          )}

          <section className="pi-drawer-section" data-testid="pi-drawer-grouping-section">
            <h4 className="pi-drawer-section-title">归组与解析</h4>
            <dl className="pi-drawer-kv">
              <div className="pi-drawer-kv-row">
                <dt>机制</dt>
                <dd>
                  {isV4Profile && v4Mech ? (
                    <span
                      className={`pi-chip ${
                        v4Mech.tone === "accent"
                          ? "pi-chip-accent"
                          : v4Mech.tone === "ok"
                            ? "pi-chip-ok"
                            : ""
                      }`}
                    >
                      {v4Mech.label}
                    </span>
                  ) : (
                    <span className="pi-chip">{STRATEGY_SHORT_LABELS[strat]}</span>
                  )}
                </dd>
              </div>
              <div className="pi-drawer-kv-row">
                <dt>作用域</dt>
                <dd className={scopeInfo.isScoped ? "pi-drawer-kv-strong" : "pi-drawer-kv-muted"}>
                  {scopeInfo.text}
                </dd>
              </div>
              {unitText && (
                <div className="pi-drawer-kv-row">
                  <dt>目标单位</dt>
                  <dd className="tabular-nums">{unitText}</dd>
                </div>
              )}
              {parseMethodText && (
                <div className="pi-drawer-kv-row">
                  <dt>解析方式</dt>
                  <dd>{parseMethodText}</dd>
                </div>
              )}
              {deriveLabel && (
                <div className="pi-drawer-kv-row">
                  <dt>派生来源</dt>
                  <dd>{deriveLabel}</dd>
                </div>
              )}
              {routeTargets.length > 0 && (
                <div className="pi-drawer-kv-row">
                  <dt>路由分支</dt>
                  <dd>
                    <div className="pi-drawer-chip-list">
                      {routeTargets.map((cat) => (
                        <span key={cat} className="pi-chip">
                          {cat}
                        </span>
                      ))}
                    </div>
                  </dd>
                </div>
              )}
              {routeTerminal && (
                <div className="pi-drawer-kv-row">
                  <dt>终止分支</dt>
                  <dd>
                    <span className="pi-chip pi-chip-warn">{routeTerminal}</span>
                  </dd>
                </div>
              )}
              {subFields.length > 0 && (
                <div className="pi-drawer-kv-row">
                  <dt>复合子项</dt>
                  <dd>
                    <div className="pi-drawer-chip-list">
                      {subFields.map((sf) => (
                        <span key={sf.key || sf.label} className="pi-chip">
                          {sf.label}
                        </span>
                      ))}
                    </div>
                  </dd>
                </div>
              )}
              {allowedEnumValues.length > 0 && (
                <div className="pi-drawer-kv-row">
                  <dt>允许枚举</dt>
                  <dd>
                    <div className="pi-drawer-chip-list">
                      {allowedEnumValues.map((val) => (
                        <span key={val} className="pi-chip">
                          {val}
                        </span>
                      ))}
                    </div>
                  </dd>
                </div>
              )}
              {granularityText && (
                <div className="pi-drawer-kv-row">
                  <dt>精细度</dt>
                  <dd>{granularityText}</dd>
                </div>
              )}
            </dl>
          </section>

          {sourceFields.length > 0 && (
            <section className="pi-drawer-section" data-testid="pi-drawer-source-fields">
              <h4 className="pi-drawer-section-title">源字段</h4>
              <div className="pi-drawer-chip-list">
                {sourceFields.map((field) => {
                  const key = `drawer:src:${attr.id}:${field}`;
                  return (
                    <button
                      key={field}
                      type="button"
                      className="pi-drawer-field-chip"
                      title={`点击复制 ${field}`}
                      onClick={() => onCopy(key, field, field)}
                    >
                      <span>{field}</span>
                      {copiedKey === key ? <Check size={10} aria-hidden="true" /> : <Copy size={10} aria-hidden="true" />}
                    </button>
                  );
                })}
              </div>
            </section>
          )}

          <section className="pi-drawer-section" data-testid="pi-drawer-visual-section">
            <h4 className="pi-drawer-section-title">视觉策略</h4>
            <div className="pi-drawer-visual-status">
              {isV4Profile && v4Vis ? (
                <>
                  {v4Vis.kind === "enabled" ? (
                    <span className="pi-chip pi-chip-ok">{v4Vis.label}</span>
                  ) : v4Vis.kind === "abstained" ? (
                    <>
                      <span className="pi-chip pi-chip-warn">{v4Vis.label}</span>
                      {v4Vis.subLabel && (
                        <span className="pi-drawer-visual-note">{v4Vis.subLabel} · 已弃权</span>
                      )}
                    </>
                  ) : v4Vis.kind === "route_visual" ? (
                    <span className="pi-chip pi-chip-accent">{v4Vis.label}</span>
                  ) : v4Vis.kind === "text_only" ? (
                    <span className="pi-chip pi-chip-textonly">{v4Vis.label}</span>
                  ) : v4Vis.kind === "disabled" ? (
                    <span className="pi-chip">{v4Vis.label}</span>
                  ) : (
                    <span className="pi-cell-muted">{v4Vis.label}</span>
                  )}
                </>
              ) : (
                <>
                  {attr.imagePolicy === "never" ? (
                    <span className="pi-cell-muted">{IMAGE_POLICY_LABELS.never}</span>
                  ) : (
                    <>
                      <span className="pi-chip pi-chip-ok">{IMAGE_POLICY_LABELS[attr.imagePolicy]}</span>
                      {ic.requiresOcr && <span className="pi-chip pi-chip-accent">OCR</span>}
                    </>
                  )}
                </>
              )}
            </div>

            {isV4Profile && hasV4VisualDetails && v4VisDetail && (
              <dl className="pi-drawer-kv pi-drawer-visual-details" data-testid="pi-drawer-visual-details">
                {v4VisDetail.enabledBranches.length > 0 && (
                  <div className="pi-drawer-kv-row">
                    <dt>启用分支</dt>
                    <dd>
                      <div className="pi-drawer-chip-list">
                        {v4VisDetail.enabledBranches.map((b) => (
                          <span key={b.category} className="pi-chip pi-chip-ok">
                            {b.partLabel ? `${b.category} · ${b.partLabel}` : b.category}
                          </span>
                        ))}
                      </div>
                    </dd>
                  </div>
                )}
                {v4VisDetail.abstainedBranches.length > 0 && (
                  <div className="pi-drawer-kv-row">
                    <dt>弃权分支</dt>
                    <dd>
                      <div className="pi-drawer-chip-list">
                        {v4VisDetail.abstainedBranches.map((cat) => (
                          <span key={cat} className="pi-chip pi-chip-warn">
                            {cat}
                          </span>
                        ))}
                      </div>
                    </dd>
                  </div>
                )}
                {v4VisDetail.partLabel && (
                  <div className="pi-drawer-kv-row">
                    <dt>判读部位</dt>
                    <dd className="pi-drawer-kv-strong">{v4VisDetail.partLabel}</dd>
                  </div>
                )}
                {v4VisDetail.targetRegionLabel && (
                  <div className="pi-drawer-kv-row">
                    <dt>目标区域</dt>
                    <dd>{v4VisDetail.targetRegionLabel}</dd>
                  </div>
                )}
                {v4VisDetail.contrastBoundary && (
                  <div className="pi-drawer-kv-row">
                    <dt>对比边界</dt>
                    <dd>
                      <p className="pi-drawer-visual-text">{v4VisDetail.contrastBoundary}</p>
                    </dd>
                  </div>
                )}
                {v4VisDetail.visualPrompt && (
                  <div className="pi-drawer-kv-row">
                    <dt>看图规则</dt>
                    <dd>
                      <div className="pi-drawer-rule-box">{v4VisDetail.visualPrompt}</div>
                    </dd>
                  </div>
                )}
                {v4VisDetail.allowedValues.length > 0 && (
                  <div className="pi-drawer-kv-row">
                    <dt>允许候选</dt>
                    <dd>
                      <div className="pi-drawer-chip-list">
                        {v4VisDetail.allowedValues.map((val) => (
                          <span key={val} className="pi-chip">
                            {val}
                          </span>
                        ))}
                      </div>
                    </dd>
                  </div>
                )}
                {v4VisDetail.abstainConditions.length > 0 && (
                  <div className="pi-drawer-kv-row">
                    <dt>弃权条件</dt>
                    <dd>
                      <div className="pi-drawer-chip-list">
                        {v4VisDetail.abstainConditions.map((cond) => (
                          <span key={cond} className="pi-chip pi-chip-warn">
                            {cond}
                          </span>
                        ))}
                      </div>
                    </dd>
                  </div>
                )}
              </dl>
            )}

            {!isV4Profile && hasLegacyVisualDetails && (
              <dl className="pi-drawer-kv pi-drawer-visual-details" data-testid="pi-drawer-visual-details">
                {legacyVisualHint && (
                  <div className="pi-drawer-kv-row">
                    <dt>看图规则</dt>
                    <dd>
                      <div className="pi-drawer-rule-box">{legacyVisualHint}</div>
                    </dd>
                  </div>
                )}
                {legacyMinConf && (
                  <div className="pi-drawer-kv-row">
                    <dt>置信阈值</dt>
                    <dd className="tabular-nums">{legacyMinConf}</dd>
                  </div>
                )}
              </dl>
            )}
          </section>
        </div>
      </aside>
    </>,
    document.body,
  );
}
