import { useEffect, useMemo, useRef, useState } from "react";
import { Modal, Switch } from "@arco-design/web-react";
import { ChevronRight, Plus, X } from "lucide-react";
import { StudioButton } from "@/components/ui/StudioButton";
import { StudioSelect } from "@/components/ui/StudioSelect";
import {
  V42_VISUAL_DOMAIN_ATTR_SPECS,
  classifyV4Attribute,
  findCycleBlockingCodes,
  formatVisualPart,
  formatVisualRegion,
  getEffectiveActiveAttrsForNode,
  isV4RouteAttr,
  type V4AttrFormDraft,
  type V4DictGranularity,
  type V4MeasureSubMode,
  type V4Mechanism,
} from "./productIntelV4";
import type {
  PiImagePolicy,
  PiProfileTree,
  PiTreeNode,
  PiValueType,
} from "./productIntelTypes";

const MECHANISM_OPTIONS: Array<{ value: Exclude<V4Mechanism, "route">; label: string }> = [
  { value: "dict_m2", label: "词典归组" },
  { value: "code", label: "型号编码" },
  { value: "measure", label: "硬参数" },
  { value: "derived", label: "派生字段" },
];

const DICT_GRANULARITY_OPTIONS: Array<{ value: V4DictGranularity; label: string }> = [
  { value: "specific", label: "细粒" },
  { value: "coarse", label: "粗粒" },
  { value: "entity", label: "实体" },
  { value: "multi_atomic", label: "多值原子" },
];

const DERIVED_GRANULARITY_OPTIONS: Array<{ value: Exclude<V4DictGranularity, "multi_atomic">; label: string }> = [
  { value: "specific", label: "细粒" },
  { value: "coarse", label: "粗粒" },
  { value: "entity", label: "实体" },
];

const DICT_VALUE_TYPE_OPTIONS: Array<{ value: PiValueType; label: string }> = [
  { value: "text", label: "文本" },
  { value: "enum", label: "枚举" },
  { value: "composite", label: "复合拆分" },
];

const MEASURE_MODE_OPTIONS: Array<{ value: V4MeasureSubMode; label: string }> = [
  { value: "scalar", label: "标量数值" },
  { value: "multi_axis", label: "多轴尺寸" },
  { value: "pattern", label: "格式归一" },
  { value: "subfields", label: "复合子项" },
];

function matchOption(inputValue: string, option: { props?: unknown } | null | undefined): boolean {
  const q = inputValue.trim().toLowerCase();
  if (!q) return true;
  const props = (option?.props ?? {}) as Record<string, unknown>;
  const val = String(props.value ?? "").toLowerCase();
  const extra = String(props.extra ?? "").toLowerCase();
  return val.includes(q) || extra.includes(q);
}

interface TagChipInputProps {
  id?: string;
  ariaLabel: string;
  values: string[];
  onChange: (next: string[]) => void;
  placeholder?: string;
  suggestions?: string[];
  mono?: boolean;
}

function V4TagChipInput({
  id,
  ariaLabel,
  values,
  onChange,
  placeholder = "输入后回车添加",
  suggestions,
  mono = false,
}: TagChipInputProps) {
  const [inputVal, setInputVal] = useState("");
  const [openSuggest, setOpenSuggest] = useState(false);
  const wrapRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!openSuggest) return;
    const onDocMouseDown = (e: MouseEvent) => {
      if (!wrapRef.current?.contains(e.target as Node)) {
        setOpenSuggest(false);
      }
    };
    document.addEventListener("mousedown", onDocMouseDown);
    return () => document.removeEventListener("mousedown", onDocMouseDown);
  }, [openSuggest]);

  const addTag = (raw: string) => {
    const clean = raw.trim();
    if (!clean) return;
    if (!values.includes(clean)) {
      onChange([...values, clean]);
    }
    setInputVal("");
    setOpenSuggest(false);
  };

  const removeTag = (target: string) => {
    onChange(values.filter((v) => v !== target));
  };

  const filteredSuggestions = useMemo(() => {
    if (!suggestions || suggestions.length === 0) return [];
    const q = inputVal.trim().toLowerCase();
    const existing = new Set(values);
    return suggestions
      .filter((s) => !existing.has(s) && (!q || s.toLowerCase().includes(q)))
      .slice(0, 12);
  }, [suggestions, values, inputVal]);

  return (
    <div ref={wrapRef} className="pi-v4-chip-input-wrap">
      <div className="pi-v4-chip-input-box">
        {values.map((tag) => (
          <span key={tag} className={`pi-v4-chip-tag ${mono ? "is-mono" : ""}`}>
            <span>{tag}</span>
            <button
              type="button"
              className="pi-v4-chip-remove"
              aria-label={`移除 ${tag}`}
              onClick={() => removeTag(tag)}
            >
              <X size={10} aria-hidden="true" />
            </button>
          </span>
        ))}
        <input
          id={id}
          type="text"
          className={`pi-v4-chip-text ${mono ? "is-mono" : ""}`}
          aria-label={ariaLabel}
          placeholder={values.length === 0 ? placeholder : "回车添加"}
          value={inputVal}
          onFocus={() => suggestions && suggestions.length > 0 && setOpenSuggest(true)}
          onBlur={() => setOpenSuggest(false)}
          onChange={(e) => {
            setInputVal(e.target.value);
            if (suggestions && suggestions.length > 0) setOpenSuggest(true);
          }}
          onKeyDown={(e) => {
            if (e.key === "Enter") {
              e.preventDefault();
              addTag(inputVal);
            } else if (e.key === "Escape" && openSuggest) {
              e.stopPropagation();
              setOpenSuggest(false);
            } else if (e.key === "Backspace" && !inputVal && values.length > 0) {
              onChange(values.slice(0, -1));
            }
          }}
        />
      </div>
      {openSuggest && filteredSuggestions.length > 0 && (
        <div className="pi-v4-chip-suggest" role="listbox" aria-label={`${ariaLabel}候选`}>
          {filteredSuggestions.map((item) => (
            <button
              key={item}
              type="button"
              role="option"
              aria-selected={false}
              className={`pi-v4-chip-suggest-item ${mono ? "is-mono" : ""}`}
              onMouseDown={(e) => {
                e.preventDefault();
                addTag(item);
              }}
            >
              {item}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

export interface ProductIntelV4AttrModalProps {
  draft: V4AttrFormDraft;
  targetNode: PiTreeNode;
  profileTree: PiProfileTree | null;
  knownSourceFields: string[];
  error: string | null;
  saving: boolean;
  onChange: (next: V4AttrFormDraft) => void;
  onClearError: () => void;
  onCancel: () => void;
  onSubmit: () => void;
}

export function ProductIntelV4AttrModal({
  draft,
  targetNode,
  profileTree,
  knownSourceFields,
  error,
  saving,
  onChange,
  onClearError,
  onCancel,
  onSubmit,
}: ProductIntelV4AttrModalProps) {
  const byCategoryKeys = useMemo(
    () => (draft.byCategoryImageConfig ? Object.keys(draft.byCategoryImageConfig) : []),
    [draft.byCategoryImageConfig],
  );
  const [activeVisualCat, setActiveVisualCat] = useState<string>(byCategoryKeys[0] || "");

  useEffect(() => {
    if (byCategoryKeys.length > 0 && !byCategoryKeys.includes(activeVisualCat)) {
      setActiveVisualCat(byCategoryKeys[0]);
    }
  }, [byCategoryKeys, activeVisualCat]);

  const update = (patch: Partial<V4AttrFormDraft>) => {
    if (error) onClearError();
    onChange({ ...draft, ...patch });
  };

  const isRoute = draft.mechanism === "route";
  const isActiveVisual =
    (draft.visualMode === "slot" || draft.visualMode === "by_category") &&
    draft.imagePolicy === "on_missing";
  const visualDomainSpec = isActiveVisual ? V42_VISUAL_DOMAIN_ATTR_SPECS[draft.code.trim()] : undefined;
  const enabledLocked = isRoute || isActiveVisual;
  const effectiveMultiValue =
    draft.mechanism === "dict_m2"
      ? isActiveVisual
        ? false
        : draft.granularity === "multi_atomic"
          ? true
          : draft.multiValue
      : false;

  const effAttrs = useMemo(
    () => getEffectiveActiveAttrsForNode(profileTree, targetNode),
    [profileTree, targetNode],
  );

  const scopeCandidates = useMemo(() => {
    const cleanCode = draft.code.trim();
    const cycleBlocked = findCycleBlockingCodes(effAttrs, cleanCode, (a) => a.scopeAttrCodes || []);
    return effAttrs.filter((a) => {
      if (a.code === cleanCode) return false;
      if (cycleBlocked.has(a.code)) return false;
      const cat = classifyV4Attribute(a).category;
      if (cat === "measure") return false;
      return true;
    });
  }, [effAttrs, draft.code]);

  const deriveCandidates = useMemo(() => {
    const cleanCode = draft.code.trim();
    const cycleBlocked = findCycleBlockingCodes(effAttrs, cleanCode, (a) => {
      const d = String(a.parseConfig?.deriveFromAttr || "").trim();
      return d ? [d] : [];
    });
    return effAttrs.filter((a) => {
      if (a.code === cleanCode) return false;
      if (isV4RouteAttr(a)) return false;
      if (cycleBlocked.has(a.code)) return false;
      return true;
    });
  }, [effAttrs, draft.code]);

  const routeTargets: string[] = useMemo(() => {
    const rc = draft.original?.parseConfig?.routeConfig;
    return Array.isArray(rc?.targetCategories)
      ? rc.targetCategories.map((x: unknown) => String(x || "").trim()).filter(Boolean)
      : [];
  }, [draft.original]);

  const routeTerminal = String(draft.original?.parseConfig?.routeConfig?.terminalCategory || "").trim();

  const handleMechanismChange = (nextMech: Exclude<V4Mechanism, "route">) => {
    if (isRoute || isActiveVisual) return;
    if (nextMech === "code") {
      update({
        mechanism: "code",
        valueType: "identifier",
        multiValue: false,
      });
    } else if (nextMech === "measure") {
      const nextVt: PiValueType =
        draft.measureSubMode === "pattern"
          ? "text"
          : draft.measureSubMode === "subfields"
            ? "composite"
            : draft.measureSubMode === "multi_axis" && draft.valueType === "composite"
              ? "composite"
              : "numeric";
      update({
        mechanism: "measure",
        valueType: nextVt,
        multiValue: false,
        scopeAttrCodes: [],
      });
    } else if (nextMech === "derived") {
      const nextGran: V4DictGranularity =
        draft.granularity === "multi_atomic" ? "specific" : draft.granularity;
      const nextVt: PiValueType =
        draft.valueType === "text" || draft.valueType === "composite" ? draft.valueType : "enum";
      update({
        mechanism: "derived",
        granularity: nextGran,
        valueType: nextVt,
        multiValue: false,
      });
    } else {
      const nextVt: PiValueType =
        draft.valueType === "text" || draft.valueType === "composite" ? draft.valueType : "enum";
      update({
        mechanism: "dict_m2",
        valueType: nextVt,
        multiValue: draft.granularity === "multi_atomic" ? true : false,
      });
    }
  };

  const handleMeasureSubModeChange = (nextSub: V4MeasureSubMode) => {
    const nextVt: PiValueType =
      nextSub === "pattern"
        ? "text"
        : nextSub === "subfields"
          ? "composite"
          : nextSub === "multi_axis" && draft.valueType === "composite"
            ? "composite"
            : "numeric";
    update({ measureSubMode: nextSub, valueType: nextVt });
  };

  const handleVisualPolicyChange = (nextPolicy: PiImagePolicy) => {
    const enablingVisual =
      (draft.visualMode === "slot" || draft.visualMode === "by_category") &&
      nextPolicy === "on_missing";
    const spec = enablingVisual ? V42_VISUAL_DOMAIN_ATTR_SPECS[draft.code.trim()] : undefined;
    update({
      imagePolicy: nextPolicy,
      ...(enablingVisual
        ? {
            enabled: true,
            multiValue: false,
            textOnly: false,
            mechanism: "dict_m2",
            ...(spec ? { valueType: spec.valueType, granularity: spec.granularity } : {}),
          }
        : {}),
      ...(nextPolicy !== "never" ? { textOnly: false } : {}),
    });
  };

  const updateSlotVisualField = (field: "contrastBoundary" | "visualPrompt", val: string) => {
    if (!draft.slotImageConfig) return;
    update({
      slotImageConfig: {
        ...draft.slotImageConfig,
        [field]: val,
      },
    });
  };

  const updateByCategoryVisualField = (
    cat: string,
    field: "contrastBoundary" | "visualPrompt",
    val: string,
  ) => {
    if (!draft.byCategoryImageConfig || !draft.byCategoryImageConfig[cat]) return;
    update({
      byCategoryImageConfig: {
        ...draft.byCategoryImageConfig,
        [cat]: {
          ...draft.byCategoryImageConfig[cat],
          [field]: val,
        },
      },
    });
  };

  const activeByCatConfig =
    draft.visualMode === "by_category" && draft.byCategoryImageConfig && activeVisualCat
      ? draft.byCategoryImageConfig[activeVisualCat] || null
      : null;

  const modalTitle =
    draft.mode === "override"
      ? "本层覆写"
      : draft.mode === "edit"
        ? "编辑属性"
        : "新增属性";

  const showScopeField =
    draft.mechanism === "dict_m2" || draft.mechanism === "code" || draft.mechanism === "derived";

  const hasExtraJsonContent = useMemo(() => {
    const trimmed = draft.extraRulesJson.trim();
    return Boolean(trimmed && trimmed !== "{}");
  }, [draft.extraRulesJson]);

  return (
    <Modal
      visible
      alignCenter
      style={{ width: 700, maxWidth: "calc(100vw - 32px)" }}
      className="workbench-modal pi-v4-attr-modal"
      title={
        <div className="pi-v4-modal-title-row">
          <span>{modalTitle}</span>
          <span className="pi-chip">{targetNode.name || "根层"}</span>
          {draft.mode === "override" && <span className="pi-chip pi-chip-accent">覆写上级</span>}
        </div>
      }
      getChildrenPopupContainer={() => document.body}
      closable={!saving}
      onCancel={() => !saving && onCancel()}
      footer={
        <div className="workflow-delete-actions">
          <StudioButton className="studio-button" disabled={saving} onClick={onCancel}>
            取消
          </StudioButton>
          <StudioButton
            className="studio-button primary-button"
            disabled={saving}
            onClick={onSubmit}
          >
            {saving ? "保存中…" : "保存属性"}
          </StudioButton>
        </div>
      }
    >
      <div className="pi-v4-modal-body pi-modal-scroll" data-testid="pi-v4-attr-modal">
        {error && (
          <div className="pi-error-banner" role="alert" style={{ marginTop: 0, marginBottom: 10 }}>
            {error}
          </div>
        )}

        {/* 1. Basic Info */}
        <section className="pi-v4-section">
          <div className="pi-v4-grid-basic">
            <div className="pi-field">
              <label htmlFor="pi-v4-code">属性编码 *</label>
              <input
                id="pi-v4-code"
                className="desktop-field-input pi-mono-input"
                placeholder="如 lug_width_mm"
                disabled={draft.mode !== "create"}
                value={draft.code}
                onChange={(e) => update({ code: e.target.value })}
              />
            </div>
            <div className="pi-field">
              <label htmlFor="pi-v4-label">显示名称 *</label>
              <input
                id="pi-v4-label"
                className="desktop-field-input"
                placeholder="如 表耳宽度"
                value={draft.label}
                onChange={(e) => update({ label: e.target.value })}
              />
            </div>
            <div className="pi-field">
              <label htmlFor="pi-v4-sort">排序</label>
              <input
                id="pi-v4-sort"
                type="number"
                step={1}
                className="desktop-field-input tabular-nums"
                value={draft.sortOrder}
                onChange={(e) => update({ sortOrder: Math.trunc(Number(e.target.value) || 0) })}
              />
            </div>
          </div>

          <div className="pi-inline-toggles" style={{ marginTop: 8 }}>
            <label className="pi-switch-label">
              <span>必填</span>
              <Switch
                size="small"
                checked={draft.required}
                onChange={(v) => update({ required: v })}
              />
            </label>
            <label className="pi-switch-label">
              <span>启用</span>
              <Switch
                size="small"
                checked={enabledLocked ? true : draft.enabled}
                disabled={enabledLocked}
                onChange={(v) => update({ enabled: v })}
              />
              {enabledLocked && (
                <span className="pi-v4-lock-hint">{isRoute ? "路由锁定" : "视觉启用中"}</span>
              )}
            </label>
          </div>

          <div className="pi-field" style={{ marginTop: 8 }}>
            <label htmlFor="pi-v4-hint">提取规则</label>
            <textarea
              id="pi-v4-hint"
              rows={3}
              className="desktop-field-input pi-v4-textarea"
              placeholder="提取口径与边界条件"
              value={draft.extractionHint}
              onChange={(e) => update({ extractionHint: e.target.value })}
            />
          </div>
        </section>

        {/* 2. Mechanism & Granularity */}
        <section className="pi-v4-section">
          <div className="pi-v4-section-head">
            <h4>机制与粒度</h4>
            {isRoute && <span className="pi-chip pi-chip-accent">路由分类</span>}
            {isActiveVisual && !isRoute && <span className="pi-v4-lock-hint">视觉槽位已锁定粒度</span>}
          </div>

          {!isRoute ? (
            <div className="pi-v4-segmented" role="radiogroup" aria-label="属性机制">
              {MECHANISM_OPTIONS.map((opt) => {
                const selected = draft.mechanism === opt.value;
                return (
                  <button
                    key={opt.value}
                    type="button"
                    role="radio"
                    aria-checked={selected}
                    disabled={isActiveVisual && opt.value !== "dict_m2"}
                    className={`pi-v4-seg-btn ${selected ? "is-active" : ""}`}
                    onClick={() => handleMechanismChange(opt.value)}
                  >
                    {opt.label}
                  </button>
                );
              })}
            </div>
          ) : (
            <div className="pi-v4-route-summary">
              {routeTargets.length > 0 && (
                <div className="pi-v4-inline-meta">
                  <span className="pi-v4-meta-label">路由分支</span>
                  <div className="pi-drawer-chip-list">
                    {routeTargets.map((cat) => (
                      <span key={cat} className="pi-chip">
                        {cat}
                      </span>
                    ))}
                  </div>
                </div>
              )}
              {routeTerminal && (
                <div className="pi-v4-inline-meta">
                  <span className="pi-v4-meta-label">终止分支</span>
                  <span className="pi-chip pi-chip-warn">{routeTerminal}</span>
                </div>
              )}
            </div>
          )}

          {/* dict_m2 controls */}
          {draft.mechanism === "dict_m2" && (
            <div className="pi-v4-subblock">
              <div className="pi-grid-2">
                <div className="pi-field">
                  <label>归组粒度</label>
                  <div className="pi-v4-pill-group" role="radiogroup" aria-label="归组粒度">
                    {DICT_GRANULARITY_OPTIONS.map((opt) => {
                      const active = (visualDomainSpec?.granularity ?? draft.granularity) === opt.value;
                      const disabled = Boolean(visualDomainSpec) && opt.value !== visualDomainSpec?.granularity;
                      return (
                        <button
                          key={opt.value}
                          type="button"
                          role="radio"
                          aria-checked={active}
                          disabled={disabled}
                          className={`pi-v4-pill-btn ${active ? "is-active" : ""}`}
                          onClick={() =>
                            update({
                              granularity: opt.value,
                              multiValue: opt.value === "multi_atomic" ? true : draft.multiValue,
                            })
                          }
                        >
                          {opt.label}
                        </button>
                      );
                    })}
                  </div>
                </div>
                <div className="pi-field">
                  <label>数据形态</label>
                  <div className="pi-v4-pill-group" role="radiogroup" aria-label="数据形态">
                    {DICT_VALUE_TYPE_OPTIONS.map((opt) => {
                      const active = (visualDomainSpec?.valueType ?? draft.valueType) === opt.value;
                      const disabled = Boolean(visualDomainSpec) && opt.value !== visualDomainSpec?.valueType;
                      return (
                        <button
                          key={opt.value}
                          type="button"
                          role="radio"
                          aria-checked={active}
                          disabled={disabled}
                          className={`pi-v4-pill-btn ${active ? "is-active" : ""}`}
                          onClick={() => update({ valueType: opt.value })}
                        >
                          {opt.label}
                        </button>
                      );
                    })}
                  </div>
                </div>
              </div>
              {draft.granularity !== "multi_atomic" && (
                <div className="pi-inline-toggles" style={{ marginTop: 8 }}>
                  <label className="pi-switch-label">
                    <span>多值</span>
                    <Switch
                      size="small"
                      checked={isActiveVisual ? false : draft.multiValue}
                      disabled={isActiveVisual}
                      onChange={(v) => update({ multiValue: v })}
                    />
                    {isActiveVisual && <span className="pi-v4-lock-hint">视觉槽锁定单值</span>}
                  </label>
                </div>
              )}
            </div>
          )}

          {/* code controls */}
          {draft.mechanism === "code" && (
            <div className="pi-v4-subblock">
              <div className="pi-inline-toggles">
                <label className="pi-switch-label">
                  <span>转大写</span>
                  <Switch
                    size="small"
                    checked={draft.codeUppercase}
                    onChange={(v) => update({ codeUppercase: v })}
                  />
                </label>
                <label className="pi-switch-label">
                  <span>去空格</span>
                  <Switch
                    size="small"
                    checked={draft.codeStripSpaces}
                    onChange={(v) => update({ codeStripSpaces: v })}
                  />
                </label>
              </div>
            </div>
          )}

          {/* measure controls */}
          {draft.mechanism === "measure" && (
            <div className="pi-v4-subblock">
              <div className="pi-field">
                <label>解析模式</label>
                <div className="pi-v4-pill-group" role="radiogroup" aria-label="硬参数解析模式">
                  {MEASURE_MODE_OPTIONS.map((opt) => (
                    <button
                      key={opt.value}
                      type="button"
                      role="radio"
                      aria-checked={draft.measureSubMode === opt.value}
                      className={`pi-v4-pill-btn ${draft.measureSubMode === opt.value ? "is-active" : ""}`}
                      onClick={() => handleMeasureSubModeChange(opt.value)}
                    >
                      {opt.label}
                    </button>
                  ))}
                </div>
              </div>

              {(draft.measureSubMode === "scalar" || draft.measureSubMode === "multi_axis") && (
                <>
                  <div className="pi-grid-3" style={{ marginTop: 8 }}>
                    <div className="pi-field">
                      <label htmlFor="pi-v4-target-unit">目标单位</label>
                      <input
                        id="pi-v4-target-unit"
                        className="desktop-field-input pi-mono-input"
                        placeholder="如 mm / cm / m"
                        value={draft.targetUnit}
                        onChange={(e) => update({ targetUnit: e.target.value })}
                      />
                    </div>
                    <div className="pi-field">
                      <label htmlFor="pi-v4-min-val">最小值</label>
                      <input
                        id="pi-v4-min-val"
                        type="number"
                        step="any"
                        className="desktop-field-input tabular-nums"
                        placeholder="不限"
                        value={draft.minValue}
                        onChange={(e) => update({ minValue: e.target.value })}
                      />
                    </div>
                    <div className="pi-field">
                      <label htmlFor="pi-v4-max-val">最大值</label>
                      <input
                        id="pi-v4-max-val"
                        type="number"
                        step="any"
                        className="desktop-field-input tabular-nums"
                        placeholder="不限"
                        value={draft.maxValue}
                        onChange={(e) => update({ maxValue: e.target.value })}
                      />
                    </div>
                  </div>

                  {draft.measureSubMode === "multi_axis" && (
                    <div className="pi-grid-2" style={{ marginTop: 8 }}>
                      <div className="pi-field">
                        <label>轴顺序</label>
                        <V4TagChipInput
                          ariaLabel="轴顺序"
                          values={draft.axisOrder}
                          onChange={(next) => update({ axisOrder: next })}
                          placeholder="如 length, width, height"
                          mono
                        />
                      </div>
                      <div className="pi-field">
                        <label>存储形态</label>
                        <div className="pi-v4-pill-group" role="radiogroup" aria-label="多轴存储形态">
                          <button
                            type="button"
                            role="radio"
                            aria-checked={draft.valueType !== "composite"}
                            className={`pi-v4-pill-btn ${draft.valueType !== "composite" ? "is-active" : ""}`}
                            onClick={() => update({ valueType: "numeric" })}
                          >
                            数值
                          </button>
                          <button
                            type="button"
                            role="radio"
                            aria-checked={draft.valueType === "composite"}
                            className={`pi-v4-pill-btn ${draft.valueType === "composite" ? "is-active" : ""}`}
                            onClick={() => update({ valueType: "composite" })}
                          >
                            复合拆分
                          </button>
                        </div>
                      </div>
                    </div>
                  )}

                  <div className="pi-field" style={{ marginTop: 8 }}>
                    <div className="pi-v4-kv-head">
                      <label>单位换算</label>
                      <button
                        type="button"
                        className="pi-v4-inline-add"
                        onClick={() =>
                          update({
                            unitConversions: [...draft.unitConversions, { unit: "", factor: "" }],
                          })
                        }
                      >
                        <Plus size={11} aria-hidden="true" />
                        <span>添加换算</span>
                      </button>
                    </div>
                    {draft.unitConversions.length > 0 && (
                      <div className="pi-v4-kv-list">
                        {draft.unitConversions.map((row, idx) => (
                          <div key={idx} className="pi-v4-unit-row">
                            <input
                              className="desktop-field-input pi-mono-input"
                              aria-label={`换算单位 ${idx + 1}`}
                              placeholder="单位 如 cm"
                              value={row.unit}
                              onChange={(e) => {
                                const next = [...draft.unitConversions];
                                next[idx] = { ...row, unit: e.target.value };
                                update({ unitConversions: next });
                              }}
                            />
                            <span className="pi-v4-eq">=</span>
                            <input
                              type="number"
                              step="any"
                              className="desktop-field-input tabular-nums"
                              aria-label={`换算系数 ${idx + 1}`}
                              placeholder="系数 如 10"
                              value={row.factor}
                              onChange={(e) => {
                                const next = [...draft.unitConversions];
                                next[idx] = { ...row, factor: e.target.value };
                                update({ unitConversions: next });
                              }}
                            />
                            <button
                              type="button"
                              className="pi-v4-row-del"
                              aria-label={`删除换算行 ${idx + 1}`}
                              onClick={() =>
                                update({
                                  unitConversions: draft.unitConversions.filter((_, i) => i !== idx),
                                })
                              }
                            >
                              <X size={12} aria-hidden="true" />
                            </button>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>

                  <div className="pi-field" style={{ marginTop: 8 }}>
                    <label>保留单位</label>
                    <V4TagChipInput
                      ariaLabel="保留单位"
                      values={draft.preserveUnits}
                      onChange={(next) => update({ preserveUnits: next })}
                      placeholder="如 ATM、bar，回车添加"
                      mono
                    />
                  </div>
                </>
              )}

              {draft.measureSubMode === "pattern" && (
                <div className="pi-field" style={{ marginTop: 8 }}>
                  <label htmlFor="pi-v4-normalize">归一方式</label>
                  <input
                    id="pi-v4-normalize"
                    className="desktop-field-input pi-mono-input"
                    placeholder="可选归一规则名"
                    value={draft.normalize}
                    onChange={(e) => update({ normalize: e.target.value })}
                  />
                </div>
              )}

              {draft.measureSubMode === "subfields" && (
                <div className="pi-subfields-box" style={{ marginTop: 8 }}>
                  <div className="pi-v4-kv-head">
                    <label>复合子字段</label>
                    <button
                      type="button"
                      className="pi-v4-inline-add"
                      onClick={() =>
                        update({
                          subFields: [
                            ...draft.subFields,
                            { key: "", label: "", valueType: "numeric", minValue: "", maxValue: "" },
                          ],
                        })
                      }
                    >
                      <Plus size={11} aria-hidden="true" />
                      <span>添加子字段</span>
                    </button>
                  </div>
                  {draft.subFields.map((sf, idx) => (
                    <div key={idx} className="pi-subfield-row">
                      <input
                        className="desktop-field-input pi-mono-input"
                        aria-label={`子字段键 ${idx + 1}`}
                        placeholder="key"
                        value={sf.key}
                        onChange={(e) => {
                          const next = [...draft.subFields];
                          next[idx] = { ...sf, key: e.target.value };
                          update({ subFields: next });
                        }}
                      />
                      <input
                        className="desktop-field-input"
                        aria-label={`子字段名称 ${idx + 1}`}
                        placeholder="名称"
                        value={sf.label}
                        onChange={(e) => {
                          const next = [...draft.subFields];
                          next[idx] = { ...sf, label: e.target.value };
                          update({ subFields: next });
                        }}
                      />
                      <input
                        type="number"
                        step="any"
                        className="desktop-field-input tabular-nums"
                        aria-label={`子字段最小值 ${idx + 1}`}
                        placeholder="最小"
                        value={sf.minValue}
                        onChange={(e) => {
                          const next = [...draft.subFields];
                          next[idx] = { ...sf, minValue: e.target.value };
                          update({ subFields: next });
                        }}
                      />
                      <input
                        type="number"
                        step="any"
                        className="desktop-field-input tabular-nums"
                        aria-label={`子字段最大值 ${idx + 1}`}
                        placeholder="最大"
                        value={sf.maxValue}
                        onChange={(e) => {
                          const next = [...draft.subFields];
                          next[idx] = { ...sf, maxValue: e.target.value };
                          update({ subFields: next });
                        }}
                      />
                      <button
                        type="button"
                        className="pi-v4-row-del"
                        aria-label={`删除子字段 ${idx + 1}`}
                        onClick={() =>
                          update({ subFields: draft.subFields.filter((_, i) => i !== idx) })
                        }
                      >
                        <X size={12} aria-hidden="true" />
                      </button>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}

          {/* derived controls */}
          {draft.mechanism === "derived" && (
            <div className="pi-v4-subblock">
              <div className="pi-field">
                <label>派生来源 *</label>
                <StudioSelect
                  aria-label="派生来源"
                  placeholder="选择来源属性"
                  showSearch
                  value={draft.deriveFromAttr || undefined}
                  getPopupContainer={() => document.body}
                  filterOption={matchOption}
                  onChange={(val: string) => update({ deriveFromAttr: val || "" })}
                  style={{ width: "100%" }}
                >
                  {deriveCandidates.map((a) => {
                    const text = `${a.label} (${a.code})`;
                    return (
                      <StudioSelect.Option key={a.code} value={a.code} extra={text}>
                        {text}
                      </StudioSelect.Option>
                    );
                  })}
                </StudioSelect>
              </div>
              <div className="pi-grid-2" style={{ marginTop: 8 }}>
                <div className="pi-field">
                  <label>归组粒度</label>
                  <div className="pi-v4-pill-group" role="radiogroup" aria-label="派生归组粒度">
                    {DERIVED_GRANULARITY_OPTIONS.map((opt) => (
                      <button
                        key={opt.value}
                        type="button"
                        role="radio"
                        aria-checked={draft.granularity === opt.value}
                        className={`pi-v4-pill-btn ${draft.granularity === opt.value ? "is-active" : ""}`}
                        onClick={() => update({ granularity: opt.value })}
                      >
                        {opt.label}
                      </button>
                    ))}
                  </div>
                </div>
                <div className="pi-field">
                  <label>数据形态</label>
                  <div className="pi-v4-pill-group" role="radiogroup" aria-label="派生数据形态">
                    {DICT_VALUE_TYPE_OPTIONS.map((opt) => (
                      <button
                        key={opt.value}
                        type="button"
                        role="radio"
                        aria-checked={draft.valueType === opt.value}
                        className={`pi-v4-pill-btn ${draft.valueType === opt.value ? "is-active" : ""}`}
                        onClick={() => update({ valueType: opt.value })}
                      >
                        {opt.label}
                      </button>
                    ))}
                  </div>
                </div>
              </div>
            </div>
          )}
        </section>

        {/* 3. Scope & Source Fields */}
        <section className="pi-v4-section">
          <div className={showScopeField ? "pi-grid-2" : "pi-field"}>
            {showScopeField && (
              <div className="pi-field" data-testid="pi-v4-scope-field">
                <label>归组作用域</label>
                <StudioSelect
                  aria-label="归组作用域"
                  mode="multiple"
                  placeholder="全局共享"
                  showSearch
                  allowClear
                  maxTagCount="responsive"
                  value={draft.scopeAttrCodes}
                  getPopupContainer={() => document.body}
                  filterOption={matchOption}
                  onChange={(vals: string[]) =>
                    update({ scopeAttrCodes: Array.isArray(vals) ? vals : [] })
                  }
                  style={{ width: "100%" }}
                >
                  {scopeCandidates.map((a) => {
                    const text = `${a.label} (${a.code})`;
                    return (
                      <StudioSelect.Option key={a.code} value={a.code} extra={text}>
                        {text}
                      </StudioSelect.Option>
                    );
                  })}
                </StudioSelect>
              </div>
            )}
            <div className="pi-field" data-testid="pi-v4-source-hints-field">
              <label htmlFor="pi-v4-source-hints">源字段提示</label>
              <V4TagChipInput
                id="pi-v4-source-hints"
                ariaLabel="源字段提示"
                values={draft.sourceFieldHints}
                onChange={(next) => update({ sourceFieldHints: next })}
                placeholder="点选或回车输入字段名"
                suggestions={knownSourceFields}
                mono
              />
            </div>
          </div>
        </section>

        {/* 4. Visual Policy (v4.2 Whitelist Guarded) */}
        <section className="pi-v4-section" data-testid="pi-v4-visual-section">
          <div className="pi-v4-section-head">
            <h4>看图策略</h4>
            {draft.visualMode === "none" && <span className="pi-chip">不看图</span>}
          </div>

          {draft.visualMode === "route" && (
            <>
              <div className="pi-v4-pill-group" role="radiogroup" aria-label="路由看图策略">
                <button
                  type="button"
                  role="radio"
                  aria-checked={draft.imagePolicy === "on_ambiguous"}
                  className={`pi-v4-pill-btn ${draft.imagePolicy === "on_ambiguous" ? "is-active" : ""}`}
                  onClick={() => handleVisualPolicyChange("on_ambiguous")}
                >
                  路由看图
                </button>
                <button
                  type="button"
                  role="radio"
                  aria-checked={draft.imagePolicy === "never"}
                  className={`pi-v4-pill-btn ${draft.imagePolicy === "never" ? "is-active" : ""}`}
                  onClick={() => handleVisualPolicyChange("never")}
                >
                  不看图
                </button>
              </div>
              {draft.imagePolicy === "on_ambiguous" && (
                <div className="pi-field" style={{ marginTop: 8 }}>
                  <label htmlFor="pi-v4-route-visual-hint">看图说明</label>
                  <textarea
                    id="pi-v4-route-visual-hint"
                    rows={2}
                    className="desktop-field-input pi-v4-textarea"
                    value={draft.routeVisualHint}
                    onChange={(e) => update({ routeVisualHint: e.target.value })}
                  />
                </div>
              )}
            </>
          )}

          {draft.visualMode === "slot" && draft.slotImageConfig && (
            <>
              <div className="pi-v4-visual-bar">
                <div className="pi-v4-pill-group" role="radiogroup" aria-label="槽位看图策略">
                  <button
                    type="button"
                    role="radio"
                    aria-checked={draft.imagePolicy === "on_missing"}
                    className={`pi-v4-pill-btn ${draft.imagePolicy === "on_missing" ? "is-active" : ""}`}
                    onClick={() => handleVisualPolicyChange("on_missing")}
                  >
                    视觉启用
                  </button>
                  <button
                    type="button"
                    role="radio"
                    aria-checked={draft.imagePolicy === "never"}
                    className={`pi-v4-pill-btn ${draft.imagePolicy === "never" ? "is-active" : ""}`}
                    onClick={() => handleVisualPolicyChange("never")}
                  >
                    不看图
                  </button>
                </div>
                {draft.imagePolicy === "on_missing" && (
                  <div className="pi-drawer-chip-list">
                    {draft.slotImageConfig.part && (
                      <span className="pi-chip pi-chip-ok">
                        部位 {formatVisualPart(String(draft.slotImageConfig.part))}
                      </span>
                    )}
                    {draft.slotImageConfig.targetRegion && (
                      <span className="pi-chip">
                        区域 {formatVisualRegion(String(draft.slotImageConfig.targetRegion))}
                      </span>
                    )}
                  </div>
                )}
              </div>

              {draft.imagePolicy === "on_missing" ? (
                <div className="pi-v4-visual-fields" data-testid="pi-v4-visual-slot-fields">
                  <div className="pi-field">
                    <label htmlFor="pi-v4-contrast-boundary">对比边界 *</label>
                    <textarea
                      id="pi-v4-contrast-boundary"
                      rows={2}
                      className="desktop-field-input pi-v4-textarea"
                      value={String(draft.slotImageConfig.contrastBoundary || "")}
                      onChange={(e) => updateSlotVisualField("contrastBoundary", e.target.value)}
                    />
                  </div>
                  <div className="pi-field">
                    <label htmlFor="pi-v4-visual-prompt">看图规则 *</label>
                    <textarea
                      id="pi-v4-visual-prompt"
                      rows={3}
                      className="desktop-field-input pi-v4-textarea"
                      value={String(draft.slotImageConfig.visualPrompt || "")}
                      onChange={(e) => updateSlotVisualField("visualPrompt", e.target.value)}
                    />
                  </div>
                </div>
              ) : (
                <div className="pi-inline-toggles" style={{ marginTop: 8 }}>
                  <label className="pi-switch-label">
                    <span>文本专取</span>
                    <Switch
                      size="small"
                      checked={draft.textOnly}
                      onChange={(v) => update({ textOnly: v })}
                    />
                  </label>
                </div>
              )}
            </>
          )}

          {draft.visualMode === "by_category" && draft.byCategoryImageConfig && (
            <>
              <div className="pi-v4-visual-bar">
                <div className="pi-v4-pill-group" role="radiogroup" aria-label="跨品类看图策略">
                  <button
                    type="button"
                    role="radio"
                    aria-checked={draft.imagePolicy === "on_missing"}
                    className={`pi-v4-pill-btn ${draft.imagePolicy === "on_missing" ? "is-active" : ""}`}
                    onClick={() => handleVisualPolicyChange("on_missing")}
                  >
                    视觉启用
                  </button>
                  <button
                    type="button"
                    role="radio"
                    aria-checked={draft.imagePolicy === "never"}
                    className={`pi-v4-pill-btn ${draft.imagePolicy === "never" ? "is-active" : ""}`}
                    onClick={() => handleVisualPolicyChange("never")}
                  >
                    不看图
                  </button>
                </div>
                {draft.imagePolicy === "on_missing" && byCategoryKeys.length > 0 && (
                  <div className="pi-v4-cat-tabs" role="tablist" aria-label="视觉品类配置">
                    {byCategoryKeys.map((cat) => (
                      <button
                        key={cat}
                        type="button"
                        role="tab"
                        aria-selected={activeVisualCat === cat}
                        className={`pi-v4-cat-tab ${activeVisualCat === cat ? "is-active" : ""}`}
                        onClick={() => setActiveVisualCat(cat)}
                      >
                        {cat}
                      </button>
                    ))}
                  </div>
                )}
              </div>

              {draft.imagePolicy === "on_missing" && activeByCatConfig ? (
                <div className="pi-v4-visual-fields" data-testid="pi-v4-visual-bycat-fields">
                  <div className="pi-drawer-chip-list">
                    <span className="pi-chip pi-chip-ok">
                      {activeVisualCat} · {formatVisualPart(String(activeByCatConfig.part || ""))}
                    </span>
                  </div>
                  <div className="pi-field">
                    <label htmlFor="pi-v4-bycat-contrast">对比边界 *</label>
                    <textarea
                      id="pi-v4-bycat-contrast"
                      rows={2}
                      className="desktop-field-input pi-v4-textarea"
                      value={String(activeByCatConfig.contrastBoundary || "")}
                      onChange={(e) =>
                        updateByCategoryVisualField(activeVisualCat, "contrastBoundary", e.target.value)
                      }
                    />
                  </div>
                  <div className="pi-field">
                    <label htmlFor="pi-v4-bycat-prompt">看图规则 *</label>
                    <textarea
                      id="pi-v4-bycat-prompt"
                      rows={3}
                      className="desktop-field-input pi-v4-textarea"
                      value={String(activeByCatConfig.visualPrompt || "")}
                      onChange={(e) =>
                        updateByCategoryVisualField(activeVisualCat, "visualPrompt", e.target.value)
                      }
                    />
                  </div>
                </div>
              ) : draft.imagePolicy === "never" ? (
                <div className="pi-inline-toggles" style={{ marginTop: 8 }}>
                  <label className="pi-switch-label">
                    <span>文本专取</span>
                    <Switch
                      size="small"
                      checked={draft.textOnly}
                      onChange={(v) => update({ textOnly: v })}
                    />
                  </label>
                </div>
              ) : null}
            </>
          )}

          {draft.visualMode === "none" && (
            <div className="pi-inline-toggles">
              <label className="pi-switch-label">
                <span>文本专取</span>
                <Switch
                  size="small"
                  checked={draft.textOnly}
                  onChange={(v) => update({ textOnly: v })}
                />
              </label>
            </div>
          )}
        </section>

        {/* 5. Layer 2: Collapsible Advanced Rules */}
        <details className="pi-v4-advanced-details" data-testid="pi-v4-advanced-rules">
          <summary className="pi-v4-advanced-summary">
            <ChevronRight size={14} className="pi-v4-advanced-chevron" aria-hidden="true" />
            <span>高级规则</span>
            {hasExtraJsonContent && <span className="pi-chip">含附加规则</span>}
          </summary>

          <div className="pi-v4-advanced-body">
            <div className="pi-grid-2">
              <div className="pi-field">
                <label>结构化优先级</label>
                <StudioSelect
                  aria-label="结构化优先级"
                  value={draft.structuredMode}
                  getPopupContainer={() => document.body}
                  onChange={(val: "" | "lock" | "refinable") => update({ structuredMode: val })}
                  style={{ width: "100%" }}
                >
                  <StudioSelect.Option value="">默认</StudioSelect.Option>
                  <StudioSelect.Option value="lock">锁定结构化</StudioSelect.Option>
                  <StudioSelect.Option value="refinable">允许文本细化</StudioSelect.Option>
                </StudioSelect>
              </div>
              <div className="pi-field">
                <label>优先源字段顺序</label>
                <V4TagChipInput
                  ariaLabel="优先源字段顺序"
                  values={draft.preferFieldOrder}
                  onChange={(next) => update({ preferFieldOrder: next })}
                  placeholder="回车添加字段名"
                  suggestions={knownSourceFields}
                  mono
                />
              </div>
            </div>

            <div className="pi-field">
              <label>嵌套键别名</label>
              <V4TagChipInput
                ariaLabel="嵌套键别名"
                values={draft.nestedKeyAliases}
                onChange={(next) => update({ nestedKeyAliases: next })}
                placeholder="如 表径、表壳直径"
              />
            </div>

            <div className="pi-grid-2">
              <div className="pi-field">
                <label>剥离前缀</label>
                <V4TagChipInput
                  ariaLabel="剥离前缀"
                  values={draft.stripPrefixes}
                  onChange={(next) => update({ stripPrefixes: next })}
                  placeholder="回车添加前缀"
                />
              </div>
              <div className="pi-field">
                <label>剥离后缀</label>
                <V4TagChipInput
                  ariaLabel="剥离后缀"
                  values={draft.stripSuffixes}
                  onChange={(next) => update({ stripSuffixes: next })}
                  placeholder="回车添加后缀"
                />
              </div>
            </div>

            <div className="pi-grid-2">
              <div className="pi-field">
                <label>剥离尾部标记</label>
                <V4TagChipInput
                  ariaLabel="剥离尾部标记"
                  values={draft.stripTrailingMarkers}
                  onChange={(next) => update({ stripTrailingMarkers: next })}
                  placeholder="如 -废弃"
                />
              </div>
              <div className="pi-field" style={{ justifyContent: "flex-end" }}>
                <div className="pi-inline-toggles" style={{ paddingTop: 18 }}>
                  <label className="pi-switch-label">
                    <span>剥离引号</span>
                    <Switch
                      size="small"
                      checked={draft.stripQuotes}
                      onChange={(v) => update({ stripQuotes: v })}
                    />
                  </label>
                  <label className="pi-switch-label">
                    <span>拒绝纯数字</span>
                    <Switch
                      size="small"
                      checked={draft.rejectDigits}
                      onChange={(v) => update({ rejectDigits: v })}
                    />
                  </label>
                </div>
              </div>
            </div>

            {effectiveMultiValue && (
              <div className="pi-v4-subblock" data-testid="pi-v4-multivalue-controls">
                <div className="pi-grid-2">
                  <div className="pi-field">
                    <label>多值切分符</label>
                    <V4TagChipInput
                      ariaLabel="多值切分符"
                      values={draft.splitDelimiters}
                      onChange={(next) => update({ splitDelimiters: next })}
                      placeholder="如 / 、 ,"
                      mono
                    />
                  </div>
                  <div className="pi-field" style={{ justifyContent: "flex-end" }}>
                    <label className="pi-switch-label" style={{ paddingTop: 18 }}>
                      <span>空白切分</span>
                      <Switch
                        size="small"
                        checked={draft.splitOnWhitespace}
                        onChange={(v) => update({ splitOnWhitespace: v })}
                      />
                    </label>
                  </div>
                </div>
              </div>
            )}

            <div className="pi-v4-subblock">
              <div className="pi-inline-toggles">
                <label className="pi-switch-label">
                  <span>文本冲突检测</span>
                  <Switch
                    size="small"
                    checked={draft.checkTextConflict}
                    onChange={(v) => update({ checkTextConflict: v })}
                  />
                </label>
                {draft.checkTextConflict && (
                  <label className="pi-switch-label" data-testid="pi-v4-conflict-unverifiable">
                    <span>冲突标存疑</span>
                    <Switch
                      size="small"
                      checked={draft.conflictMarksUnverifiable}
                      onChange={(v) => update({ conflictMarksUnverifiable: v })}
                    />
                  </label>
                )}
              </div>
              {draft.checkTextConflict && (
                <div className="pi-field" style={{ marginTop: 8 }} data-testid="pi-v4-conflict-fields">
                  <label>冲突检测字段</label>
                  <V4TagChipInput
                    ariaLabel="冲突检测字段"
                    values={draft.conflictCheckFields}
                    onChange={(next) => update({ conflictCheckFields: next })}
                    placeholder="如 title, sku_name"
                    suggestions={knownSourceFields}
                    mono
                  />
                </div>
              )}
            </div>

            <div className="pi-grid-2">
              <div className="pi-field">
                <label>保留正则</label>
                <V4TagChipInput
                  ariaLabel="保留正则"
                  values={draft.includePatterns}
                  onChange={(next) => update({ includePatterns: next })}
                  placeholder="正则表达式，回车添加"
                  mono
                />
              </div>
              <div className="pi-field">
                <label>排除正则</label>
                <V4TagChipInput
                  ariaLabel="排除正则"
                  values={draft.excludePatterns}
                  onChange={(next) => update({ excludePatterns: next })}
                  placeholder="正则表达式，回车添加"
                  mono
                />
              </div>
            </div>

            <div className="pi-grid-2">
              <div className="pi-field">
                <label>拒绝正则</label>
                <V4TagChipInput
                  ariaLabel="拒绝正则"
                  values={draft.rejectPatterns}
                  onChange={(next) => update({ rejectPatterns: next })}
                  placeholder="正则表达式，回车添加"
                  mono
                />
              </div>
              <div className="pi-field">
                <label>精确拒绝值</label>
                <V4TagChipInput
                  ariaLabel="精确拒绝值"
                  values={draft.rejectExactValues}
                  onChange={(next) => update({ rejectExactValues: next })}
                  placeholder="精确值，回车添加"
                />
              </div>
            </div>

            <div className="pi-field">
              <label htmlFor="pi-v4-extra-json">附加声明规则 JSON</label>
              <textarea
                id="pi-v4-extra-json"
                rows={6}
                spellCheck={false}
                className="desktop-field-input pi-v4-json-editor"
                value={draft.extraRulesJson}
                onChange={(e) => update({ extraRulesJson: e.target.value })}
              />
            </div>
          </div>
        </details>
      </div>
    </Modal>
  );
}
