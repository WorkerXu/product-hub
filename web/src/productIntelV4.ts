import type {
  PiAttributeDef,
  PiExtractionStrategy,
  PiImagePolicy,
  PiJob,
  PiModelSettings,
  PiProfile,
  PiProfileTree,
  PiSingleRunResult,
  PiTreeNode,
  PiValueType,
} from "./productIntelTypes";

export interface V4VisualCompletionMeta {
  version?: number;
  domainDigest?: string;
  riskTokens?: string[];
}

export interface V4ProfileMeta {
  schemaVersion: string;
  globalConfig: {
    visualCompletion?: V4VisualCompletionMeta;
    [key: string]: unknown;
  };
  terminalBranches: string[];
}

export type V4AttrCategory = "route" | "derived" | "measure" | "code" | "dict_m2";

export interface V4AttrMechanismView {
  category: V4AttrCategory;
  label: string;
  subLabel: string;
  tone: "accent" | "ok" | "neutral";
}

export type V4VisualKind = "enabled" | "abstained" | "text_only" | "route_visual" | "never" | "disabled";

export interface V4VisualPolicyView {
  kind: V4VisualKind;
  label: string;
  subLabel?: string;
  title?: string;
}

export interface V4VisualBranchSummary {
  category: string;
  partLabel?: string;
}

export interface V4VisualDetailView {
  partLabel?: string;
  targetRegionLabel?: string;
  contrastBoundary?: string;
  visualPrompt?: string;
  allowedValues: string[];
  abstainConditions: string[];
  enabledBranches: V4VisualBranchSummary[];
  abstainedBranches: string[];
}

// Reviewed visual domain v1 (`product_intel/profiles/v4/visual/domains.json`).
// Matched against `_v4Meta.globalConfig.visualCompletion` to distinguish the
// configured abstained slots (`disabledVisualSlots`) from ordinary `never` slots.
const V42_VISUAL_DOMAIN_V1_DIGEST =
  "71043eb7d185a8bf343caed8491402964aeb0cc168c708bac7a1aee8643f1a6f";

const V42_VISUAL_DOMAIN_V1_PARTS: Record<string, Record<string, string>> = {
  腕表: { dial_color: "dial", dial_shape: "dial", strap_material: "strap" },
  箱包: { color: "bag_body", bag_style: "bag_body", hardware_color: "hardware" },
  "首饰/饰品": { color: "jewelry_body", jewelry_style: "jewelry_body", gemstone: "jewelry_body" },
  服装: { color: "garment", apparel_style: "garment" },
  鞋靴: { color: "shoe", shoe_style: "shoe" },
  配饰: { color: "accessory_body", accessory_style: "accessory_body" },
};

const V4_VISUAL_PART_LABELS: Record<string, string> = {
  strap: "表带",
  dial: "表盘",
  bag_body: "包身",
  hardware: "五金",
  jewelry_body: "首饰主体",
  garment: "衣身",
  shoe: "鞋面",
  accessory_body: "配饰主体",
};

const V4_VISUAL_REGION_LABELS: Record<string, string> = {
  strap: "表带",
  dial: "表盘",
  hardware: "五金",
  main_body: "商品主体",
  whole_bag: "箱包整体",
  whole_jewelry: "首饰整体",
  garment: "衣物主体",
  whole_shoe: "鞋靴整体",
  whole_accessory: "配饰整体",
};

export const V4_ATTR_CATEGORY_OPTIONS: Array<{ value: "all" | V4AttrCategory; label: string }> = [
  { value: "all", label: "全部机制" },
  { value: "dict_m2", label: "词典归组" },
  { value: "code", label: "型号编码" },
  { value: "measure", label: "硬参数" },
  { value: "derived", label: "派生字段" },
  { value: "route", label: "路由分类" },
];

export const V4_VISUAL_FILTER_OPTIONS: Array<{ value: "all" | V4VisualKind; label: string }> = [
  { value: "all", label: "全部视觉" },
  { value: "enabled", label: "视觉启用" },
  { value: "abstained", label: "视觉弃权" },
  { value: "text_only", label: "文本专取" },
  { value: "route_visual", label: "路由看图" },
  { value: "never", label: "不看图" },
];

export function formatVisualPart(part?: string | null): string {
  const clean = String(part || "").trim();
  if (!clean) return "";
  return V4_VISUAL_PART_LABELS[clean] || clean;
}

export function formatVisualRegion(region?: string | null): string {
  const clean = String(region || "").trim();
  if (!clean) return "";
  return V4_VISUAL_REGION_LABELS[clean] || V4_VISUAL_PART_LABELS[clean] || clean;
}

export function shortDigest(hash?: string | null, len = 10): string {
  const clean = String(hash || "").trim();
  if (!clean) return "-";
  return clean.length > len ? clean.slice(0, len) : clean;
}

function isPlainRecord(val: unknown): val is Record<string, any> {
  return Boolean(val) && typeof val === "object" && !Array.isArray(val);
}

function toStringList(val: unknown): string[] {
  if (!Array.isArray(val)) return [];
  const out: string[] = [];
  const seen = new Set<string>();
  for (const item of val) {
    const clean = String(item ?? "").trim();
    if (!clean || seen.has(clean)) continue;
    seen.add(clean);
    out.push(clean);
  }
  return out;
}

export function extractV4ProfileMeta(
  profile: PiProfile | null | undefined,
  profileTree: PiProfileTree | null | undefined,
): V4ProfileMeta | null {
  const candidates: PiAttributeDef[] = [];
  if (profileTree && profileTree.profileId === profile?.id && Array.isArray(profileTree.root?.attributes)) {
    candidates.push(...profileTree.root.attributes);
  }
  if (Array.isArray(profile?.attributes)) {
    candidates.push(...profile.attributes);
  }
  if (Array.isArray(profile?.effectiveAttributes)) {
    candidates.push(...profile.effectiveAttributes);
  }

  for (const attr of candidates) {
    const raw = attr?.parseConfig?._v4Meta;
    if (!isPlainRecord(raw)) continue;
    const globalConfig = isPlainRecord(raw.globalConfig) ? raw.globalConfig : {};
    const terminalBranches = Array.isArray(raw.terminalBranches)
      ? raw.terminalBranches.map((x) => String(x || "").trim()).filter(Boolean)
      : [];
    return {
      schemaVersion: String(raw.schemaVersion || (globalConfig.visualCompletion ? "v4.2" : "v4.1")),
      globalConfig,
      terminalBranches,
    };
  }
  return null;
}

export function detectV4Profile(
  profile: PiProfile | null | undefined,
  profileTree: PiProfileTree | null | undefined,
  settings: PiModelSettings | null | undefined,
): { isV4: boolean; meta: V4ProfileMeta | null; schemaLabel: string } {
  const meta = extractV4ProfileMeta(profile, profileTree);
  if (meta) {
    return { isV4: true, meta, schemaLabel: meta.schemaVersion || "v4" };
  }
  if (settings?.engineMode === "v4" && profile) {
    const attrs = [
      ...(profileTree && profileTree.profileId === profile.id ? profileTree.root?.attributes || [] : []),
      ...(profile.attributes || []),
      ...(profile.effectiveAttributes || []),
    ];
    const hasV4Signature = attrs.some(
      (a) =>
        isPlainRecord(a.parseConfig?.routeConfig) ||
        Boolean(a.groupingConfig?.archetype) ||
        Boolean(a.groupingConfig?.granularity),
    );
    if (hasV4Signature) {
      return { isV4: true, meta: null, schemaLabel: "v4" };
    }
  }
  return { isV4: false, meta: null, schemaLabel: "" };
}

function getReviewedVisualDomainParts(meta: V4ProfileMeta | null): Record<string, Record<string, string>> {
  const vc = meta?.globalConfig?.visualCompletion;
  if (!vc) return {};
  if (vc.domainDigest === V42_VISUAL_DOMAIN_V1_DIGEST || vc.version === 1) {
    return V42_VISUAL_DOMAIN_V1_PARTS;
  }
  return {};
}

function resolveStrategyFallback(attr: PiAttributeDef): PiExtractionStrategy {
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

export function classifyV4Attribute(attr: PiAttributeDef): V4AttrMechanismView {
  const pc = attr.parseConfig || {};
  const gc = attr.groupingConfig || {};
  const arch = String(gc.archetype || "").toLowerCase();
  const gran = String(gc.granularity || "").toLowerCase();
  const strat = resolveStrategyFallback(attr);

  if (arch === "route" || gran === "route" || isPlainRecord(pc.routeConfig)) {
    const targets = Array.isArray(pc.routeConfig?.targetCategories)
      ? pc.routeConfig.targetCategories.length
      : 0;
    const sub = targets > 0 ? `${targets} 品类` : "";
    return { category: "route", label: "路由分类", subLabel: sub, tone: "accent" };
  }

  if (typeof pc.deriveFromAttr === "string" && pc.deriveFromAttr.trim()) {
    return {
      category: "derived",
      label: "派生字段",
      subLabel: `源自 ${pc.deriveFromAttr.trim()}`,
      tone: "accent",
    };
  }

  if (arch === "measure" || gran === "measure" || strat === "raw_only") {
    const unit = String(pc.targetUnit ?? pc.unit ?? "").trim();
    const mk = String(pc.measureKind || "").toLowerCase();
    let sub = "";
    if (unit) {
      sub = mk === "multi_axis" ? `多轴 ${unit}` : `单位 ${unit}`;
    } else if (mk === "pattern") {
      sub = "格式归一";
    } else if (pc.normalize) {
      sub = typeof pc.normalize === "string" ? `归一 ${pc.normalize}` : "规则归一";
    } else if (attr.valueType === "composite" && Array.isArray(pc.subFields) && pc.subFields.length > 0) {
      sub = pc.subFields.map((s: any) => s.label || s.key).join("/");
    }
    return { category: "measure", label: "硬参数", subLabel: sub, tone: "neutral" };
  }

  if (arch === "code" || gran === "identifier" || attr.valueType === "identifier" || strat === "exact_code") {
    return { category: "code", label: "型号编码", subLabel: "", tone: "ok" };
  }

  let sub = "";
  if (arch === "entity" || gran === "entity") {
    sub = "实体";
  } else if (gran === "multi_atomic") {
    sub = "";
  } else if (gran === "specific" || arch === "composite") {
    sub = "细粒";
  } else if (gran === "coarse") {
    sub = "粗粒";
  }
  return { category: "dict_m2", label: "词典归组", subLabel: sub, tone: "accent" };
}

export function formatV4Granularity(attr: PiAttributeDef): string {
  const gc = attr.groupingConfig || {};
  const arch = String(gc.archetype || "").toLowerCase();
  const gran = String(gc.granularity || "").toLowerCase();
  if (arch === "route" || gran === "route" || arch === "measure" || gran === "measure") {
    return attr.multiValue ? "多值" : "";
  }
  const card = attr.multiValue ? "多值" : "单值";
  if (gran === "multi_atomic") return "多值原子";
  if (arch === "entity" || gran === "entity") return `实体 · ${card}`;
  if (gran === "specific" || arch === "composite") return `细粒 · ${card}`;
  if (gran === "coarse") return `粗粒 · ${card}`;
  if (arch === "code" || gran === "identifier") return `精确编码 · ${card}`;
  return attr.multiValue ? "多值" : "";
}

export function getEffectiveImageConfigForBranch(
  attr: PiAttributeDef,
  branchCategory: string,
): Record<string, any> | null {
  const ic = attr.imageConfig;
  if (!isPlainRecord(ic)) return null;
  if (isPlainRecord(ic.byCategory)) {
    const entry = ic.byCategory[branchCategory];
    return isPlainRecord(entry) ? entry : null;
  }
  return ic;
}

function findRootAttrByCode(profileTree: PiProfileTree | null | undefined, code: string): PiAttributeDef | undefined {
  return profileTree?.root?.attributes?.find((a) => a.code === code);
}

export function resolveV4VisualPolicy(
  attr: PiAttributeDef,
  selectedNode: PiTreeNode | null | undefined,
  profileTree: PiProfileTree | null | undefined,
  v4Meta: V4ProfileMeta | null,
  options?: { isDisabled?: boolean },
): V4VisualPolicyView {
  if (options?.isDisabled) {
    return { kind: "disabled", label: "已屏蔽" };
  }
  const pc = attr.parseConfig || {};
  if (pc.textOnly === true) {
    return {
      kind: "text_only",
      label: "文本专取",
      title: "仅文本提取，不看图",
    };
  }

  const gc = attr.groupingConfig || {};
  if (gc.archetype === "route" || gc.granularity === "route" || isPlainRecord(pc.routeConfig)) {
    if (attr.imagePolicy !== "never") {
      return {
        kind: "route_visual",
        label: "路由看图",
        title: String(attr.imageConfig?.visualHint || "文本品类不清时结合主图判断"),
      };
    }
    return { kind: "never", label: "不看图" };
  }

  const hasV42Visual = Boolean(v4Meta?.globalConfig?.visualCompletion) || v4Meta?.schemaVersion === "v4.2";
  const domainParts = getReviewedVisualDomainParts(v4Meta);
  const terminalSet = new Set(v4Meta?.terminalBranches || []);
  const isRoot = !selectedNode || selectedNode.parentNodeId === null;

  if (isRoot) {
    const enabledBranches: string[] = [];
    const abstainedBranches: string[] = [];
    const branchNodes = (profileTree?.nodes || []).filter((n) => n.parentNodeId !== null && n.enabled);
    for (const branch of branchNodes) {
      const cat = branch.routeCanonicalName || branch.name;
      if (!cat || terminalSet.has(cat)) continue;
      if ((branch.effectiveDisabledAttrCodes || branch.disabledAttrCodes || []).includes(attr.code)) continue;
      const own = (branch.attributes || []).find((a) => a.code === attr.code);
      const eff = own || attr;
      if (eff.enabled === false) continue;
      const res = resolveV4VisualPolicy(eff, branch as PiTreeNode, profileTree, v4Meta);
      if (res.kind === "enabled") enabledBranches.push(cat);
      else if (res.kind === "abstained") abstainedBranches.push(cat);
    }
    if (enabledBranches.length > 0) {
      return {
        kind: "enabled",
        label: "视觉启用",
        subLabel: `${enabledBranches.length} 品类`,
        title: `启用分支：${enabledBranches.join("、")}${
          abstainedBranches.length > 0 ? `；弃权分支：${abstainedBranches.join("、")}` : ""
        }`,
      };
    }
    if (attr.imagePolicy !== "never") {
      const part = String(attr.imageConfig?.part || "");
      return {
        kind: "enabled",
        label: "视觉启用",
        subLabel: formatVisualPart(part) || undefined,
      };
    }
    return { kind: "never", label: "不看图" };
  }

  const branchCategory = selectedNode.routeCanonicalName || selectedNode.name || "";
  if (terminalSet.has(branchCategory)) {
    return { kind: "never", label: "不看图" };
  }

  const hasByCategory = isPlainRecord(attr.imageConfig?.byCategory);
  const effConfig = getEffectiveImageConfigForBranch(attr, branchCategory);
  const hasSlotConfig = Boolean(effConfig && (effConfig.part || effConfig.visualSchema || effConfig.targetRegion));

  if (attr.imagePolicy !== "never" && (!hasByCategory || hasSlotConfig)) {
    const rawPart = String(effConfig?.part || domainParts[branchCategory]?.[attr.code] || "");
    const partLabel = formatVisualPart(rawPart);
    return {
      kind: "enabled",
      label: "视觉启用",
      subLabel: partLabel || undefined,
      title: partLabel ? `看图部位：${partLabel}` : "视觉补全已启用",
    };
  }

  const domainPart = domainParts[branchCategory]?.[attr.code];
  const rootDef = findRootAttrByCode(profileTree, attr.code);
  const explicitlyClearedInheritedVisual =
    Boolean(attr.overridesAncestor) && rootDef?.imagePolicy === "on_missing" && attr.imagePolicy === "never";

  if (hasV42Visual && (domainPart || explicitlyClearedInheritedVisual)) {
    const partLabel = formatVisualPart(domainPart || "");
    return {
      kind: "abstained",
      label: "视觉弃权",
      subLabel: partLabel || undefined,
      title: partLabel ? `${partLabel} · 已弃权` : "视觉弃权",
    };
  }

  return { kind: "never", label: "不看图" };
}

function extractVisualCandidatesAndAbstains(config: Record<string, any> | null): {
  allowedValues: string[];
  abstainConditions: string[];
} {
  if (!config) return { allowedValues: [], abstainConditions: [] };

  const abstainConditions = toStringList([
    ...toStringList(config.abstainWhen),
    ...toStringList(config.abstainTokens),
    ...(typeof config.abstainToken === "string" ? [config.abstainToken] : []),
  ]);
  const abstainSet = new Set(abstainConditions);

  let allowedValues = toStringList([
    ...toStringList(config.allowedConcepts),
    ...toStringList(config.allowedValues),
  ]);

  if (allowedValues.length === 0 && isPlainRecord(config.visualSchema?.properties)) {
    const props = config.visualSchema.properties as Record<string, any>;
    const preferredKey = typeof config.valueField === "string" ? config.valueField : "";
    const targetSpec = (preferredKey && isPlainRecord(props[preferredKey]) ? props[preferredKey] : Object.values(props)[0]) as
      | Record<string, any>
      | undefined;
    if (targetSpec && Array.isArray(targetSpec.enum)) {
      allowedValues = toStringList(targetSpec.enum).filter((item) => !abstainSet.has(item));
    }
  }

  return { allowedValues, abstainConditions };
}

export function resolveV4VisualDetail(
  attr: PiAttributeDef,
  selectedNode: PiTreeNode | null | undefined,
  profileTree: PiProfileTree | null | undefined,
  v4Meta: V4ProfileMeta | null,
  policy: V4VisualPolicyView,
): V4VisualDetailView | null {
  if (policy.kind !== "enabled" && policy.kind !== "route_visual") {
    return null;
  }

  if (policy.kind === "route_visual") {
    const ic = isPlainRecord(attr.imageConfig) ? attr.imageConfig : {};
    const prompt = String(ic.visualPrompt || ic.visualHint || ic.prompt || ic.hint || "").trim();
    const boundary = String(ic.contrastBoundary || ic.boundaryHint || "").trim();
    const { allowedValues, abstainConditions } = extractVisualCandidatesAndAbstains(ic);
    return {
      contrastBoundary: boundary || undefined,
      visualPrompt: prompt || undefined,
      allowedValues,
      abstainConditions,
      enabledBranches: [],
      abstainedBranches: [],
    };
  }

  const domainParts = getReviewedVisualDomainParts(v4Meta);
  const terminalSet = new Set(v4Meta?.terminalBranches || []);
  const isRoot = !selectedNode || selectedNode.parentNodeId === null;

  if (isRoot) {
    const enabledBranches: V4VisualBranchSummary[] = [];
    const abstainedBranches: string[] = [];
    const branchNodes = (profileTree?.nodes || []).filter((n) => n.parentNodeId !== null && n.enabled);
    let sampleConfig: Record<string, any> | null = null;

    for (const branch of branchNodes) {
      const cat = branch.routeCanonicalName || branch.name;
      if (!cat || terminalSet.has(cat)) continue;
      if ((branch.effectiveDisabledAttrCodes || branch.disabledAttrCodes || []).includes(attr.code)) continue;
      const own = (branch.attributes || []).find((a) => a.code === attr.code);
      const eff = own || attr;
      if (eff.enabled === false) continue;
      const res = resolveV4VisualPolicy(eff, branch as PiTreeNode, profileTree, v4Meta);
      if (res.kind === "enabled") {
        enabledBranches.push({ category: cat, partLabel: res.subLabel });
        if (!sampleConfig) {
          sampleConfig = getEffectiveImageConfigForBranch(eff, cat);
        }
      } else if (res.kind === "abstained") {
        abstainedBranches.push(cat);
      }
    }

    if (enabledBranches.length > 0) {
      const { allowedValues, abstainConditions } = extractVisualCandidatesAndAbstains(sampleConfig);
      return {
        allowedValues,
        abstainConditions,
        enabledBranches,
        abstainedBranches,
      };
    }
  }

  const branchCategory = selectedNode?.routeCanonicalName || selectedNode?.name || "";
  const effConfig = getEffectiveImageConfigForBranch(attr, branchCategory);
  if (!effConfig) {
    return policy.subLabel
      ? {
          partLabel: policy.subLabel,
          allowedValues: [],
          abstainConditions: [],
          enabledBranches: [],
          abstainedBranches: [],
        }
      : null;
  }

  const rawPart = String(effConfig.part || domainParts[branchCategory]?.[attr.code] || "").trim();
  const partLabel = formatVisualPart(rawPart) || policy.subLabel || undefined;
  const rawRegionHint = String(effConfig.regionHint || "").trim();
  const rawTargetRegion = String(effConfig.targetRegion || "").trim();
  const translatedRegion = rawRegionHint || formatVisualRegion(rawTargetRegion);
  const targetRegionLabel =
    translatedRegion && translatedRegion !== partLabel ? translatedRegion : undefined;
  const contrastBoundary = String(effConfig.contrastBoundary || effConfig.boundaryHint || "").trim() || undefined;
  const visualPrompt =
    String(effConfig.visualPrompt || effConfig.visualHint || effConfig.prompt || effConfig.hint || "").trim() ||
    undefined;
  const { allowedValues, abstainConditions } = extractVisualCandidatesAndAbstains(effConfig);

  return {
    partLabel,
    targetRegionLabel,
    contrastBoundary,
    visualPrompt,
    allowedValues,
    abstainConditions,
    enabledBranches: [],
    abstainedBranches: [],
  };
}

export const JOB_STATUS_LABELS: Record<string, string> = {
  completed: "已完成",
  running: "运行中",
  queued: "排队中",
  paused: "已暂停",
  failed: "失败",
  stopped: "已停止",
  cancelled: "已取消",
};

export const JOB_TRIGGER_LABELS: Record<string, string> = {
  manual: "手动批跑",
  auto_trigger: "入库自动",
  auto_emit: "入库自动",
  auto: "入库自动",
  backfill: "历史回填",
  resume: "断点续跑",
  v4_backfill: "基线回填",
  v4_catchup: "增量追平",
  v4_scan: "对账巡检",
  v4_manifest: "清单任务",
  catchup: "增量追平",
  scan: "对账巡检",
  manifest: "清单任务",
  review_miner: "候选挖掘",
  review_decision: "审核决策",
  review_release: "版本发布",
  review_rollback: "版本回滚",
};

export function isV4Job(job: PiJob): boolean {
  return Boolean(job.v4Kind) || String(job.triggerSource || "").startsWith("v4_");
}

export function formatJobTriggerLabel(job: PiJob): string {
  if (job.v4Kind) {
    const key = `v4_${job.v4Kind}`;
    if (JOB_TRIGGER_LABELS[key]) return JOB_TRIGGER_LABELS[key];
    if (JOB_TRIGGER_LABELS[job.v4Kind]) return JOB_TRIGGER_LABELS[job.v4Kind];
  }
  return JOB_TRIGGER_LABELS[job.triggerSource] || job.triggerSource;
}

export function canResumeJob(job: PiJob): boolean {
  if (job.status !== "paused") return false;
  if (job.nextJobId) return false;
  if (job.resumeCursor && job.resumeCursor.eof === true) return false;
  return true;
}

export function isV4SingleRunResult(res: PiSingleRunResult | null | undefined): boolean {
  if (!res) return false;
  return res.trace?.engine === "v4" || Boolean(res.calls) || Boolean(res.trace?.calls) || Boolean(res.trace?.route);
}

const V4_ROUTE_METHOD_LABELS: Record<string, string> = {
  cpu: "CPU 路由",
  "4b_text": "正文定类",
  "4b_image": "首图定类",
  "model_text": "正文定类",
  "model_image": "首图定类",
};

const V4_VISUAL_STAGE_LABELS: Record<string, string> = {
  completed: "9B 联合视觉完成",
  no_eligible_slots: "无待补视觉槽",
  images_disabled: "已禁图",
  completion_disabled: "未开启补图",
  no_image: "无图跳过",
  size_gate_skipped: "尺寸门控跳过",
  low_sharpness: "清晰度不足跳过",
  route_excluded: "路由排除看图",
  admission: "视觉准入评估",
};

const V4_VISUAL_REASON_LABELS: Record<string, string> = {
  supported: "视觉补全",
  image: "视觉补全",
  approved_alias: "M2 规则命中",
  present: "文本已出",
  m1_occupied: "文本已出",
  text_occupied: "文本已出",
  group_occupied: "归组已出",
  negative: "文本显式否定",
  conflict: "文本冲突弃权",
  oov: "待审 OOV",
  pending: "待审 OOV",
  not_applicable: "不适用",
  other_part: "非目标部位",
  placeholder: "占位符",
  absent: "文本缺失",
  subject_ambiguous: "多主体弃权",
  subject_mismatch: "主体不符弃权",
  subject_unclear: "主体不清弃权",
  wrong_part: "部位不符弃权",
  no_box: "无定位框弃权",
  box_too_small: "框过小弃权",
  not_visible: "不可见弃权",
  confused: "遮挡混淆弃权",
  risk: "风险干扰弃权",
  unknown_observation: "未知观察弃权",
  abstain_token: "模型弃权",
  negative_rule: "弃权观察规则",
  observation_conflict: "观察值冲突弃权",
  scope_or_protection: "作用域/保护规则拦截",
  images_disabled: "已禁图",
  completion_disabled: "未开启补图",
  no_image: "无图跳过",
  size_gate_skipped: "尺寸门控跳过",
  low_sharpness: "清晰度不足跳过",
};

export function formatV4RouteMethod(method?: string | null): string {
  if (!method) return "路由";
  return V4_ROUTE_METHOD_LABELS[method] || method;
}

export function formatV4VisualStage(stage?: string | null): string {
  if (!stage) return "未触发看图";
  return V4_VISUAL_STAGE_LABELS[stage] || stage;
}

export function formatV4VisualReason(reason?: string | null): string {
  if (!reason) return "";
  return V4_VISUAL_REASON_LABELS[reason] || reason;
}

export function formatV4AttrSource(source?: string | null, m2RuleFilled?: boolean): string {
  if (m2RuleFilled) return "M2 规则";
  if (source === "image") return "9B 视觉";
  if (source === "source_field" || source === "structured") return "结构化";
  if (source === "derived") return "派生";
  if (source === "fallback" || source === "cpu_scan") return "规则扫描";
  return "9B 文本";
}

// ---------------------------------------------------------------------------
// V4.2 Attribute Authoring, Guardrails, Dependency Checks & Payload Builders
// ---------------------------------------------------------------------------

export const V4_RESERVED_ATTR_CODES = new Set([
  "subject",
  "part",
  "bbox",
  "visible",
  "confused",
  "observation",
  "risk",
  "unknown",
  "other",
]);

export const V4_ATTR_CODE_RE = /^[a-z][a-z0-9_]*$/;

export const V4_IMAGE_CONFIG_KEYS = new Set([
  "part",
  "targetRegion",
  "regionDescription",
  "contrastBoundary",
  "visualPrompt",
  "textEvidence",
  "valueField",
  "visualSchema",
  "abstainToken",
  "abstainTokens",
  "observationValueRules",
]);

export const V4_EXTRA_IMAGE_LIMIT_RE = /pixel|sharpness|confidence|bbox|contrast|(?:area|variance|px)$/i;

export const V42_VISUAL_DOMAIN_ATTR_SPECS: Record<
  string,
  { valueType: PiValueType; granularity: "specific" | "coarse" }
> = {
  dial_color: { valueType: "enum", granularity: "coarse" },
  dial_shape: { valueType: "enum", granularity: "coarse" },
  strap_material: { valueType: "composite", granularity: "specific" },
  color: { valueType: "enum", granularity: "coarse" },
  bag_style: { valueType: "enum", granularity: "coarse" },
  hardware_color: { valueType: "enum", granularity: "coarse" },
  jewelry_style: { valueType: "enum", granularity: "coarse" },
  gemstone: { valueType: "enum", granularity: "specific" },
  apparel_style: { valueType: "enum", granularity: "coarse" },
  shoe_style: { valueType: "enum", granularity: "coarse" },
  accessory_style: { valueType: "enum", granularity: "coarse" },
};

export type V4Mechanism = "dict_m2" | "code" | "measure" | "derived" | "route";
export type V4DictGranularity = "specific" | "coarse" | "entity" | "multi_atomic";
export type V4MeasureSubMode = "scalar" | "multi_axis" | "pattern" | "subfields";
export type V4VisualMode = "none" | "route" | "slot" | "by_category";

export interface V4UnitConversionRow {
  unit: string;
  factor: string;
}

export interface V4SubFieldRow {
  key: string;
  label: string;
  valueType: "numeric" | "text";
  minValue: string;
  maxValue: string;
}

export interface V4AttrFormDraft {
  mode: "create" | "edit" | "override";
  original?: PiAttributeDef;
  id?: string;
  nodeId: string;
  isRootNode: boolean;
  branchCategory: string;
  code: string;
  label: string;
  description: string;
  sortOrder: number;
  required: boolean;
  enabled: boolean;
  extractionHint: string;
  mechanism: V4Mechanism;
  granularity: V4DictGranularity;
  valueType: PiValueType;
  multiValue: boolean;
  deriveFromAttr: string;
  measureSubMode: V4MeasureSubMode;
  targetUnit: string;
  unitConversions: V4UnitConversionRow[];
  preserveUnits: string[];
  minValue: string;
  maxValue: string;
  axisOrder: string[];
  normalize: string;
  subFields: V4SubFieldRow[];
  codeUppercase: boolean;
  codeStripSpaces: boolean;
  scopeAttrCodes: string[];
  sourceFieldHints: string[];
  visualMode: V4VisualMode;
  imagePolicy: PiImagePolicy;
  routeVisualHint: string;
  slotImageConfig: Record<string, any> | null;
  byCategoryImageConfig: Record<string, Record<string, any>> | null;
  textOnly: boolean;
  structuredMode: "" | "lock" | "refinable";
  preferFieldOrder: string[];
  nestedKeyAliases: string[];
  stripPrefixes: string[];
  stripSuffixes: string[];
  stripTrailingMarkers: string[];
  stripQuotes: boolean;
  splitDelimiters: string[];
  splitOnWhitespace: boolean;
  checkTextConflict: boolean;
  conflictMarksUnverifiable: boolean;
  conflictCheckFields: string[];
  rejectDigits: boolean;
  includePatterns: string[];
  excludePatterns: string[];
  rejectPatterns: string[];
  rejectExactValues: string[];
  extraRulesJson: string;
}

export interface V4AttrDependent {
  code: string;
  label: string;
  kind: "scope" | "derive";
  nodeName: string;
  isRoot: boolean;
}

function deepCloneJson<T>(val: T): T {
  return JSON.parse(JSON.stringify(val)) as T;
}

export function isV4RouteAttr(attr: PiAttributeDef | null | undefined): boolean {
  if (!attr) return false;
  const gc = attr.groupingConfig || {};
  const pc = attr.parseConfig || {};
  return gc.archetype === "route" || gc.granularity === "route" || isPlainRecord(pc.routeConfig);
}

export function findV4RouteAttrCode(profileTree: PiProfileTree | null | undefined): string {
  const found = (profileTree?.root?.attributes || []).find((a) => isV4RouteAttr(a));
  return found?.code || "";
}

export function hasCompleteV4VisualSlotConfig(cfg: unknown): cfg is Record<string, any> {
  if (!isPlainRecord(cfg)) return false;
  const keys = Object.keys(cfg);
  if (keys.length !== V4_IMAGE_CONFIG_KEYS.size) return false;
  for (const reqKey of V4_IMAGE_CONFIG_KEYS) {
    if (!(reqKey in cfg)) return false;
  }
  return true;
}

export function hasV4ByCategoryVisualConfig(
  imageConfig: unknown,
): imageConfig is { byCategory: Record<string, Record<string, any>> } {
  if (!isPlainRecord(imageConfig)) return false;
  const keys = Object.keys(imageConfig);
  if (keys.length !== 1 || keys[0] !== "byCategory") return false;
  const byCat = imageConfig.byCategory;
  if (!isPlainRecord(byCat)) return false;
  const entries = Object.entries(byCat);
  if (entries.length === 0) return false;
  return entries.every(([, cfg]) => hasCompleteV4VisualSlotConfig(cfg));
}

export function canRestoreInheritedVisualAttr(
  attr: PiAttributeDef,
  branchCategory: string,
  v4Meta: V4ProfileMeta | null,
): { ok: true } | { ok: false; reason: string } {
  if (attr.imagePolicy !== "on_missing") return { ok: true };
  const domainParts = getReviewedVisualDomainParts(v4Meta);
  const hasDomainSpec = Object.keys(domainParts).length > 0;
  if (hasDomainSpec && !domainParts[branchCategory]?.[attr.code]) {
    return {
      ok: false,
      reason: `根层属性「${attr.label}」开启了看图，当前分支不支持该视觉槽，请改用本层覆写并关闭看图`,
    };
  }
  if (isPlainRecord(attr.imageConfig?.byCategory)) {
    const entry = attr.imageConfig.byCategory[branchCategory];
    if (!hasCompleteV4VisualSlotConfig(entry)) {
      return {
        ok: false,
        reason: `根层属性「${attr.label}」未为「${branchCategory}」配置视觉规则，暂不可直接恢复继承`,
      };
    }
    return { ok: true };
  }
  if (!hasCompleteV4VisualSlotConfig(attr.imageConfig)) {
    return {
      ok: false,
      reason: `属性「${attr.label}」缺少完整视觉配置，暂不可直接恢复继承`,
    };
  }
  return { ok: true };
}

export function findForbiddenVisualLimitKey(obj: unknown, path = ""): string | null {
  if (Array.isArray(obj)) {
    for (let i = 0; i < obj.length; i += 1) {
      const hit = findForbiddenVisualLimitKey(obj[i], `${path}[${i}]`);
      if (hit) return hit;
    }
    return null;
  }
  if (isPlainRecord(obj)) {
    for (const [k, v] of Object.entries(obj)) {
      if (V4_EXTRA_IMAGE_LIMIT_RE.test(k)) {
        return path ? `${path}.${k}` : k;
      }
      const hit = findForbiddenVisualLimitKey(v, path ? `${path}.${k}` : k);
      if (hit) return hit;
    }
  }
  return null;
}

function computeSimulatedBranchEffectiveAttrs(
  rootAttrs: PiAttributeDef[],
  branch: { enabled: boolean; disabledAttrCodes?: string[]; attributes?: PiAttributeDef[] },
  routeAttrCode: string,
): Map<string, PiAttributeDef> {
  const out = new Map<string, PiAttributeDef>();
  if (branch.enabled === false) return out;
  const disabled = new Set((branch.disabledAttrCodes || []).map((c) => String(c || "").trim()).filter(Boolean));
  for (const a of rootAttrs) {
    const code = String(a.code || "").trim();
    if (!code || code === routeAttrCode || disabled.has(code)) continue;
    if (a.enabled === false) continue;
    out.set(code, a);
  }
  for (const a of branch.attributes || []) {
    const code = String(a.code || "").trim();
    if (!code || disabled.has(code)) continue;
    if (a.enabled === false) {
      out.delete(code);
      continue;
    }
    out.set(code, a);
  }
  return out;
}

export function getEffectiveActiveAttrsForNode(
  profileTree: PiProfileTree | null | undefined,
  node: PiTreeNode | null | undefined,
): PiAttributeDef[] {
  if (!profileTree || !node) return [];
  const rootAttrs = profileTree.root?.attributes || [];
  if (node.parentNodeId === null) {
    return rootAttrs.filter((a) => a.enabled !== false);
  }
  const routeCode = findV4RouteAttrCode(profileTree);
  const eff = computeSimulatedBranchEffectiveAttrs(rootAttrs, node, routeCode);
  return Array.from(eff.values());
}

export function findV4AttrDependents(
  profileTree: PiProfileTree | null | undefined,
  v4Meta: V4ProfileMeta | null,
  targetNode: PiTreeNode | null | undefined,
  targetAttr: PiAttributeDef,
  action: "disable" | "delete" | "mask_inherited",
): V4AttrDependent[] {
  if (!profileTree || !targetNode) return [];
  const rootAttrs = profileTree.root?.attributes || [];
  const routeAttrCode = findV4RouteAttrCode(profileTree);
  const terminalSet = new Set(v4Meta?.terminalBranches || []);
  const targetCode = targetAttr.code;
  const deps: V4AttrDependent[] = [];
  const seen = new Set<string>();

  const pushDep = (dep: V4AttrDependent) => {
    const key = `${dep.code}:${dep.kind}`;
    if (seen.has(key)) return;
    seen.add(key);
    deps.push(dep);
  };

  if (targetNode.parentNodeId === null) {
    const simRootAttrs =
      action === "delete"
        ? rootAttrs.filter((a) => a.code !== targetCode)
        : rootAttrs.map((a) => (a.code === targetCode ? { ...a, enabled: false } : a));

    for (const other of simRootAttrs) {
      if (other.enabled === false || other.code === targetCode) continue;
      if ((other.scopeAttrCodes || []).includes(targetCode)) {
        pushDep({
          code: other.code,
          label: other.label,
          kind: "scope",
          nodeName: targetNode.name || "根层",
          isRoot: true,
        });
      }
      if (String(other.parseConfig?.deriveFromAttr || "").trim() === targetCode) {
        pushDep({
          code: other.code,
          label: other.label,
          kind: "derive",
          nodeName: targetNode.name || "根层",
          isRoot: true,
        });
      }
    }

    for (const branch of profileTree.nodes || []) {
      if (branch.parentNodeId === null || branch.enabled === false) continue;
      const cat = branch.routeCanonicalName || branch.name || "";
      if (terminalSet.has(cat)) continue;
      const eff = computeSimulatedBranchEffectiveAttrs(simRootAttrs, branch, routeAttrCode);
      if (eff.has(targetCode)) continue;
      for (const other of eff.values()) {
        if ((other.scopeAttrCodes || []).includes(targetCode)) {
          pushDep({
            code: other.code,
            label: other.label,
            kind: "scope",
            nodeName: branch.name,
            isRoot: false,
          });
        }
        if (String(other.parseConfig?.deriveFromAttr || "").trim() === targetCode) {
          pushDep({
            code: other.code,
            label: other.label,
            kind: "derive",
            nodeName: branch.name,
            isRoot: false,
          });
        }
      }
    }
    return deps;
  }

  const branchCat = targetNode.routeCanonicalName || targetNode.name || "";
  if (terminalSet.has(branchCat)) return [];

  const simBranch =
    action === "mask_inherited"
      ? {
          enabled: targetNode.enabled,
          disabledAttrCodes: [...(targetNode.disabledAttrCodes || []), targetCode],
          attributes: targetNode.attributes || [],
        }
      : action === "delete"
        ? {
            enabled: targetNode.enabled,
            disabledAttrCodes: targetNode.disabledAttrCodes || [],
            attributes: (targetNode.attributes || []).filter((a) => a.code !== targetCode),
          }
        : {
            enabled: targetNode.enabled,
            disabledAttrCodes: targetNode.disabledAttrCodes || [],
            attributes: (targetNode.attributes || []).map((a) =>
              a.code === targetCode ? { ...a, enabled: false } : a,
            ),
          };

  const eff = computeSimulatedBranchEffectiveAttrs(rootAttrs, simBranch, routeAttrCode);
  if (eff.has(targetCode)) return [];
  for (const other of eff.values()) {
    if ((other.scopeAttrCodes || []).includes(targetCode)) {
      pushDep({
        code: other.code,
        label: other.label,
        kind: "scope",
        nodeName: targetNode.name,
        isRoot: false,
      });
    }
    if (String(other.parseConfig?.deriveFromAttr || "").trim() === targetCode) {
      pushDep({
        code: other.code,
        label: other.label,
        kind: "derive",
        nodeName: targetNode.name,
        isRoot: false,
      });
    }
  }
  return deps;
}

export function formatV4AttrDependentsError(
  deps: V4AttrDependent[],
  actionVerb: "停用" | "删除" | "屏蔽",
): string {
  if (deps.length === 0) return "";
  const scopeDeps = deps.filter((d) => d.kind === "scope");
  const deriveDeps = deps.filter((d) => d.kind === "derive");
  const fmtList = (items: V4AttrDependent[]) =>
    items
      .slice(0, 3)
      .map((d) => `「${d.label} (${d.code})」`)
      .join("、") + (items.length > 3 ? ` 等 ${items.length} 项` : "");
  const parts: string[] = [];
  if (scopeDeps.length > 0) parts.push(`被${fmtList(scopeDeps)}引用为作用域`);
  if (deriveDeps.length > 0) parts.push(`被${fmtList(deriveDeps)}引用为派生来源`);
  return `${parts.join("，且")}，无法${actionVerb}`;
}

export function findCycleBlockingCodes(
  attrs: PiAttributeDef[],
  currentCode: string,
  edgeSelector: (attr: PiAttributeDef) => string[],
): Set<string> {
  const blocked = new Set<string>();
  const cleanCurrent = currentCode.trim();
  if (!cleanCurrent) return blocked;
  // Build reverse graph: target -> sources that depend on target.
  // Any node X that can reach currentCode via edges cannot be chosen as a dependency of currentCode.
  const reverse = new Map<string, string[]>();
  for (const a of attrs) {
    if (a.code === cleanCurrent) continue;
    for (const dep of edgeSelector(a)) {
      const cleanDep = String(dep || "").trim();
      if (!cleanDep) continue;
      const list = reverse.get(cleanDep) || [];
      list.push(a.code);
      reverse.set(cleanDep, list);
    }
  }
  const queue = [cleanCurrent];
  while (queue.length > 0) {
    const cur = queue.shift()!;
    for (const parent of reverse.get(cur) || []) {
      if (!blocked.has(parent)) {
        blocked.add(parent);
        queue.push(parent);
      }
    }
  }
  return blocked;
}

export function hasDependencyCycle(graph: Map<string, string[]>): string[] | null {
  const visiting = new Set<string>();
  const visited = new Set<string>();

  const dfs = (node: string, trail: string[]): string[] | null => {
    if (visiting.has(node)) {
      return [...trail, node];
    }
    if (visited.has(node)) return null;
    visiting.add(node);
    for (const nxt of graph.get(node) || []) {
      if (graph.has(nxt)) {
        const hit = dfs(nxt, [...trail, node]);
        if (hit) return hit;
      }
    }
    visiting.delete(node);
    visited.add(node);
    return null;
  };

  for (const start of graph.keys()) {
    if (!visited.has(start)) {
      const hit = dfs(start, []);
      if (hit) return hit;
    }
  }
  return null;
}

const V4_ALWAYS_MANAGED_PARSE_KEYS = new Set([
  "_v4Meta",
  "measureKind",
  "targetUnit",
  "unitConversions",
  "preserveUnits",
  "minValue",
  "maxValue",
  "axisOrder",
  "subFields",
  "deriveFromAttr",
  "textOnly",
  "structuredMode",
  "preferFieldOrder",
  "nestedKeyAliases",
  "stripPrefixes",
  "stripSuffixes",
  "stripTrailingMarkers",
  "stripQuotes",
  "splitDelimiters",
  "splitOnWhitespace",
  "checkTextConflict",
  "conflictMarksUnverifiable",
  "conflictCheckFields",
  "rejectDigits",
  "includePatterns",
  "excludePatterns",
  "rejectPatterns",
  "rejectExactValues",
]);

function extractExtraParseConfig(
  pc: Record<string, any>,
  mechanism: V4Mechanism,
): Record<string, any> {
  const extra: Record<string, any> = {};
  for (const [k, v] of Object.entries(pc || {})) {
    if (V4_ALWAYS_MANAGED_PARSE_KEYS.has(k)) continue;
    if (k === "normalize" && typeof v === "string") continue;
    if (mechanism === "code" && (k === "uppercase" || k === "stripSpaces")) continue;
    extra[k] = deepCloneJson(v);
  }
  return extra;
}

export function createEmptyV4AttrDraft(
  node: PiTreeNode,
  nextSortOrder = 100,
): V4AttrFormDraft {
  const isRootNode = node.parentNodeId === null;
  const branchCategory = isRootNode ? "" : node.routeCanonicalName || node.name || "";
  return {
    mode: "create",
    nodeId: node.id,
    isRootNode,
    branchCategory,
    code: "",
    label: "",
    description: "",
    sortOrder: nextSortOrder,
    required: false,
    enabled: true,
    extractionHint: "",
    mechanism: "dict_m2",
    granularity: "specific",
    valueType: "enum",
    multiValue: false,
    deriveFromAttr: "",
    measureSubMode: "scalar",
    targetUnit: "",
    unitConversions: [],
    preserveUnits: [],
    minValue: "",
    maxValue: "",
    axisOrder: [],
    normalize: "",
    subFields: [
      { key: "length", label: "长", valueType: "numeric", minValue: "", maxValue: "" },
      { key: "width", label: "宽", valueType: "numeric", minValue: "", maxValue: "" },
      { key: "height", label: "高", valueType: "numeric", minValue: "", maxValue: "" },
    ],
    codeUppercase: true,
    codeStripSpaces: false,
    scopeAttrCodes: [],
    sourceFieldHints: [],
    visualMode: "none",
    imagePolicy: "never",
    routeVisualHint: "",
    slotImageConfig: null,
    byCategoryImageConfig: null,
    textOnly: false,
    structuredMode: "",
    preferFieldOrder: [],
    nestedKeyAliases: [],
    stripPrefixes: [],
    stripSuffixes: [],
    stripTrailingMarkers: [],
    stripQuotes: false,
    splitDelimiters: [],
    splitOnWhitespace: false,
    checkTextConflict: false,
    conflictMarksUnverifiable: false,
    conflictCheckFields: [],
    rejectDigits: false,
    includePatterns: [],
    excludePatterns: [],
    rejectPatterns: [],
    rejectExactValues: [],
    extraRulesJson: "{}",
  };
}

export function attrToV4Draft(
  attr: PiAttributeDef,
  options: {
    mode: "edit" | "override";
    node: PiTreeNode;
  },
): V4AttrFormDraft {
  const { mode, node } = options;
  const isRootNode = node.parentNodeId === null;
  const branchCategory = isRootNode ? "" : node.routeCanonicalName || node.name || "";
  const pc = attr.parseConfig || {};
  const gc = attr.groupingConfig || {};
  const ic = attr.imageConfig || {};
  const mech = classifyV4Attribute(attr).category;

  const rawGran = String(gc.granularity || "").toLowerCase();
  const granularity: V4DictGranularity =
    rawGran === "coarse"
      ? "coarse"
      : rawGran === "entity"
        ? "entity"
        : rawGran === "multi_atomic"
          ? "multi_atomic"
          : "specific";

  const rawMeasureKind = String(pc.measureKind || "").toLowerCase();
  const measureSubMode: V4MeasureSubMode =
    rawMeasureKind === "multi_axis"
      ? "multi_axis"
      : rawMeasureKind === "pattern"
        ? "pattern"
        : rawMeasureKind === "scalar"
          ? "scalar"
          : Array.isArray(pc.subFields) && pc.subFields.length > 0
            ? "subfields"
            : attr.valueType === "composite" && mech === "measure"
              ? "subfields"
              : "scalar";

  const unitConversions: V4UnitConversionRow[] = isPlainRecord(pc.unitConversions)
    ? Object.entries(pc.unitConversions).map(([u, f]) => ({
        unit: String(u),
        factor: String(f),
      }))
    : [];

  const subFields: V4SubFieldRow[] =
    Array.isArray(pc.subFields) && pc.subFields.length > 0
      ? pc.subFields.map((s: any) => ({
          key: String(s?.key ?? ""),
          label: String(s?.label ?? ""),
          valueType: s?.valueType === "text" ? "text" : "numeric",
          minValue: s?.minValue != null ? String(s.minValue) : "",
          maxValue: s?.maxValue != null ? String(s.maxValue) : "",
        }))
      : [
          { key: "length", label: "长", valueType: "numeric", minValue: "", maxValue: "" },
          { key: "width", label: "宽", valueType: "numeric", minValue: "", maxValue: "" },
          { key: "height", label: "高", valueType: "numeric", minValue: "", maxValue: "" },
        ];

  let visualMode: V4VisualMode = "none";
  let imagePolicy: PiImagePolicy = "never";
  let routeVisualHint = "";
  let slotImageConfig: Record<string, any> | null = null;
  let byCategoryImageConfig: Record<string, Record<string, any>> | null = null;

  if (mech === "route") {
    visualMode = "route";
    imagePolicy = attr.imagePolicy === "on_ambiguous" ? "on_ambiguous" : "never";
    routeVisualHint = String(ic.visualHint || "");
  } else if (mode === "override" && !isRootNode) {
    if (isPlainRecord(ic.byCategory)) {
      const branchEntry = ic.byCategory[branchCategory];
      if (hasCompleteV4VisualSlotConfig(branchEntry)) {
        visualMode = "slot";
        slotImageConfig = deepCloneJson(branchEntry);
        imagePolicy = attr.imagePolicy === "on_missing" ? "on_missing" : "never";
      } else {
        visualMode = "none";
        imagePolicy = "never";
      }
    } else if (hasCompleteV4VisualSlotConfig(ic)) {
      visualMode = "slot";
      slotImageConfig = deepCloneJson(ic);
      imagePolicy = attr.imagePolicy === "on_missing" ? "on_missing" : "never";
    }
  } else if (isRootNode && hasV4ByCategoryVisualConfig(ic)) {
    visualMode = "by_category";
    byCategoryImageConfig = deepCloneJson(ic.byCategory);
    imagePolicy = attr.imagePolicy === "on_missing" ? "on_missing" : "never";
  } else if (hasCompleteV4VisualSlotConfig(ic)) {
    visualMode = "slot";
    slotImageConfig = deepCloneJson(ic);
    imagePolicy = attr.imagePolicy === "on_missing" ? "on_missing" : "never";
  }

  const scopeCodes =
    Array.isArray(attr.scopeAttrCodes) && attr.scopeAttrCodes.length > 0
      ? [...attr.scopeAttrCodes]
      : gc.scopeAttrCode
        ? [String(gc.scopeAttrCode)]
        : [];

  const stripSuffixes = toStringList(
    Array.isArray(pc.stripSuffixes)
      ? pc.stripSuffixes
      : Array.isArray(gc.stripSuffixes)
        ? gc.stripSuffixes
        : [],
  );

  const extraObj = extractExtraParseConfig(pc, mech);
  const extraRulesJson = Object.keys(extraObj).length > 0 ? JSON.stringify(extraObj, null, 2) : "{}";

  const structuredModeRaw = String(pc.structuredMode || "").trim();
  const structuredMode: "" | "lock" | "refinable" =
    structuredModeRaw === "lock" || structuredModeRaw === "refinable" ? structuredModeRaw : "";

  return {
    mode,
    original: attr,
    id: mode === "edit" ? attr.id : undefined,
    nodeId: node.id,
    isRootNode,
    branchCategory,
    code: attr.code,
    label: attr.label,
    description: attr.description || "",
    sortOrder: Number.isFinite(Number(attr.sortOrder)) ? Math.trunc(Number(attr.sortOrder)) : 0,
    required: Boolean(attr.required),
    enabled: mech === "route" || imagePolicy === "on_missing" ? true : attr.enabled !== false,
    extractionHint: attr.extractionHint || "",
    mechanism: mech,
    granularity,
    valueType: attr.valueType,
    multiValue: Boolean(attr.multiValue),
    deriveFromAttr: typeof pc.deriveFromAttr === "string" ? pc.deriveFromAttr.trim() : "",
    measureSubMode,
    targetUnit: String(pc.targetUnit ?? ""),
    unitConversions,
    preserveUnits: toStringList(pc.preserveUnits),
    minValue: pc.minValue != null ? String(pc.minValue) : "",
    maxValue: pc.maxValue != null ? String(pc.maxValue) : "",
    axisOrder: toStringList(pc.axisOrder),
    normalize: typeof pc.normalize === "string" ? pc.normalize : "",
    subFields,
    codeUppercase: pc.uppercase !== false,
    codeStripSpaces: Boolean(pc.stripSpaces),
    scopeAttrCodes: mech === "measure" || mech === "route" ? [] : scopeCodes,
    sourceFieldHints: toStringList(attr.sourceFieldHints),
    visualMode,
    imagePolicy,
    routeVisualHint,
    slotImageConfig,
    byCategoryImageConfig,
    textOnly: imagePolicy === "never" && pc.textOnly === true,
    structuredMode,
    preferFieldOrder: toStringList(pc.preferFieldOrder),
    nestedKeyAliases: toStringList(pc.nestedKeyAliases),
    stripPrefixes: toStringList(pc.stripPrefixes),
    stripSuffixes,
    stripTrailingMarkers: toStringList(pc.stripTrailingMarkers),
    stripQuotes: Boolean(pc.stripQuotes),
    splitDelimiters: toStringList(pc.splitDelimiters),
    splitOnWhitespace: Boolean(pc.splitOnWhitespace),
    checkTextConflict: Boolean(pc.checkTextConflict),
    conflictMarksUnverifiable: Boolean(pc.conflictMarksUnverifiable),
    conflictCheckFields: toStringList(pc.conflictCheckFields),
    rejectDigits: Boolean(pc.rejectDigits),
    includePatterns: toStringList(pc.includePatterns),
    excludePatterns: toStringList(pc.excludePatterns),
    rejectPatterns: toStringList(pc.rejectPatterns),
    rejectExactValues: toStringList(pc.rejectExactValues),
    extraRulesJson,
  };
}

function buildServerDiffDict(
  original: Record<string, any> | undefined,
  next: Record<string, any>,
  options?: { preserveKeys?: Set<string> },
): Record<string, any> {
  const preserveKeys = options?.preserveKeys || new Set<string>();
  const orig = original || {};
  const diff: Record<string, any> = {};

  for (const key of Object.keys(orig)) {
    if (preserveKeys.has(key)) continue;
    if (!(key in next)) {
      diff[key] = null;
    }
  }
  for (const [key, val] of Object.entries(next)) {
    if (preserveKeys.has(key)) continue;
    if (!(key in orig) || JSON.stringify(orig[key]) !== JSON.stringify(val)) {
      diff[key] = val;
    }
  }
  return diff;
}

export function buildV4AttrPayload(
  draft: V4AttrFormDraft,
  context: {
    profileTree: PiProfileTree | null;
    targetNode: PiTreeNode;
    v4Meta: V4ProfileMeta | null;
  },
): { payload?: Record<string, unknown>; error?: string } {
  const { profileTree, targetNode, v4Meta } = context;
  const code = draft.code.trim();
  const label = draft.label.trim();
  const routeAttrCode = findV4RouteAttrCode(profileTree);

  if (!code) return { error: "请填写属性编码" };
  if (!label) return { error: "请填写显示名称" };

  if (draft.mode === "create") {
    if (!V4_ATTR_CODE_RE.test(code)) {
      return { error: "属性编码需以小写字母开头，仅含小写字母、数字和下划线" };
    }
    if (V4_RESERVED_ATTR_CODES.has(code)) {
      return { error: `属性编码「${code}」为系统保留词，请换用其他编码` };
    }
    if (!draft.isRootNode && routeAttrCode && code === routeAttrCode) {
      return { error: `分支属性不能与根路由属性「${routeAttrCode}」重名` };
    }
    if ((targetNode.attributes || []).some((a) => a.code === code)) {
      return { error: `当前节点已存在属性编码「${code}」` };
    }
    // Check collision with active visual valueFields in this node
    const effAttrs = getEffectiveActiveAttrsForNode(profileTree, targetNode);
    for (const eff of effAttrs) {
      if (eff.imagePolicy !== "on_missing") continue;
      const ic = draft.isRootNode ? eff.imageConfig : getEffectiveImageConfigForBranch(eff, draft.branchCategory);
      if (ic && typeof ic.valueField === "string" && ic.valueField === code) {
        return { error: `属性编码「${code}」与视觉槽位输出字段冲突，请换用其他编码` };
      }
    }
  }

  // Parse extraRulesJson
  let extraParse: Record<string, any> = {};
  const rawJson = draft.extraRulesJson.trim();
  if (rawJson) {
    try {
      const parsed = JSON.parse(rawJson);
      if (!isPlainRecord(parsed)) {
        return { error: "附加声明规则必须是 JSON 对象" };
      }
      extraParse = parsed;
    } catch (err) {
      return {
        error: `附加声明规则 JSON 语法错误：${err instanceof Error ? err.message : String(err)}`,
      };
    }
  }
  if ("_v4Meta" in extraParse) {
    return { error: "附加声明规则中不能修改内部字段 _v4Meta" };
  }
  const forbiddenLimit = findForbiddenVisualLimitKey(extraParse);
  if (forbiddenLimit) {
    return { error: `附加声明规则包含禁止的视觉阈值键「${forbiddenLimit}」` };
  }

  // Route attr protection
  if (draft.mechanism === "route") {
    const rc = extraParse.routeConfig ?? draft.original?.parseConfig?.routeConfig;
    if (!isPlainRecord(rc)) {
      return { error: "根路由属性缺少 routeConfig 配置" };
    }
    const targets = toStringList(rc.targetCategories);
    const terminal = String(rc.terminalCategory || "").trim();
    if (targets.length === 0 || !terminal) {
      return { error: "routeConfig 必须保留非空的 targetCategories 与 terminalCategory" };
    }
    if (targets.includes(terminal)) {
      return { error: "terminalCategory 不能出现在 targetCategories 中" };
    }
  }

  // Visual slot guardrails
  const isActiveVisual =
    (draft.visualMode === "slot" || draft.visualMode === "by_category") &&
    draft.imagePolicy === "on_missing";
  const visualDomainSpec = isActiveVisual ? V42_VISUAL_DOMAIN_ATTR_SPECS[code] : undefined;

  if (draft.visualMode === "slot" && draft.imagePolicy === "on_missing") {
    if (!hasCompleteV4VisualSlotConfig(draft.slotImageConfig)) {
      return { error: "当前视觉槽缺少完整视觉配置，无法启用看图" };
    }
    const cb = String(draft.slotImageConfig.contrastBoundary || "").trim();
    const vp = String(draft.slotImageConfig.visualPrompt || "").trim();
    if (!cb || !vp) {
      return { error: "启用看图时，对比边界与看图规则不能为空" };
    }
  }
  if (draft.visualMode === "by_category" && draft.imagePolicy === "on_missing") {
    if (!draft.byCategoryImageConfig || Object.keys(draft.byCategoryImageConfig).length === 0) {
      return { error: "缺少品类视觉配置，无法启用看图" };
    }
    for (const [cat, cfg] of Object.entries(draft.byCategoryImageConfig)) {
      if (!hasCompleteV4VisualSlotConfig(cfg)) {
        return { error: `品类「${cat}」缺少完整视觉配置` };
      }
      if (!String(cfg.contrastBoundary || "").trim() || !String(cfg.visualPrompt || "").trim()) {
        return { error: `品类「${cat}」的对比边界与看图规则不能为空` };
      }
    }
  }

  // Effective enabled check & dependency check if disabling
  const finalEnabled = draft.mechanism === "route" || isActiveVisual ? true : Boolean(draft.enabled);
  if (draft.mode === "edit" && draft.original && draft.original.enabled !== false && !finalEnabled) {
    const deps = findV4AttrDependents(profileTree, v4Meta, targetNode, draft.original, "disable");
    if (deps.length > 0) {
      return { error: formatV4AttrDependentsError(deps, "停用") };
    }
  }

  // Build parseConfig
  const finalParseConfig: Record<string, any> = deepCloneJson(extraParse);
  const origPc = draft.original?.parseConfig || {};

  // Clean managed keys before writing active ones
  for (const mk of V4_ALWAYS_MANAGED_PARSE_KEYS) {
    delete finalParseConfig[mk];
  }
  if (typeof finalParseConfig.normalize === "string") {
    delete finalParseConfig.normalize;
  }

  let finalValueType: PiValueType = draft.valueType;
  let finalMultiValue = Boolean(draft.multiValue);
  let finalExtractionStrategy: PiExtractionStrategy = "standard_guided";
  let finalGroupingMode: "none" | "exact_dict" | "dict_then_llm_full" = "dict_then_llm_full";
  let finalScopeCodes: string[] = [];
  const finalGroupingConfig: Record<string, any> = {};

  if (draft.mechanism === "route") {
    finalValueType = "enum";
    finalMultiValue = false;
    finalExtractionStrategy = "standard_guided";
    finalGroupingMode = "exact_dict";
    finalGroupingConfig.archetype = "route";
    finalGroupingConfig.granularity = "route";
    finalScopeCodes = [];
  } else if (draft.mechanism === "code") {
    finalValueType = "identifier";
    finalMultiValue = false;
    finalExtractionStrategy = "exact_code";
    finalGroupingMode = "exact_dict";
    finalGroupingConfig.archetype = "code";
    finalGroupingConfig.granularity = "identifier";
    finalParseConfig.uppercase = Boolean(draft.codeUppercase);
    finalParseConfig.stripSpaces = Boolean(draft.codeStripSpaces);
    finalScopeCodes = toStringList(draft.scopeAttrCodes);
  } else if (draft.mechanism === "measure") {
    finalMultiValue = false;
    finalExtractionStrategy = "raw_only";
    finalGroupingMode = "none";
    finalGroupingConfig.archetype = "measure";
    finalGroupingConfig.granularity = "measure";
    finalScopeCodes = [];

    if (draft.measureSubMode === "scalar" || draft.measureSubMode === "multi_axis") {
      finalParseConfig.measureKind = draft.measureSubMode;
      finalValueType =
        draft.measureSubMode === "multi_axis" && draft.valueType === "composite" ? "composite" : "numeric";
      if (draft.targetUnit.trim()) finalParseConfig.targetUnit = draft.targetUnit.trim();
      const convObj: Record<string, number> = {};
      for (const row of draft.unitConversions) {
        const u = row.unit.trim();
        const fStr = row.factor.trim();
        if (!u && !fStr) continue;
        if (!u) return { error: "单位换算中存在未填写的单位名称" };
        const num = Number(fStr);
        if (!fStr || !Number.isFinite(num) || num <= 0) {
          return { error: `单位「${u}」的换算系数必须是大于 0 的数字` };
        }
        convObj[u] = num;
      }
      if (Object.keys(convObj).length > 0) finalParseConfig.unitConversions = convObj;
      const preserve = toStringList(draft.preserveUnits);
      if (preserve.length > 0) finalParseConfig.preserveUnits = preserve;
      if (draft.minValue.trim() !== "") {
        const mn = Number(draft.minValue.trim());
        if (!Number.isFinite(mn)) return { error: "最小值必须是有效数字" };
        finalParseConfig.minValue = mn;
      }
      if (draft.maxValue.trim() !== "") {
        const mx = Number(draft.maxValue.trim());
        if (!Number.isFinite(mx)) return { error: "最大值必须是有效数字" };
        finalParseConfig.maxValue = mx;
      }
      if (
        finalParseConfig.minValue != null &&
        finalParseConfig.maxValue != null &&
        finalParseConfig.minValue > finalParseConfig.maxValue
      ) {
        return { error: "最小值不能大于最大值" };
      }
      if (draft.measureSubMode === "multi_axis") {
        const axes = toStringList(draft.axisOrder);
        if (axes.length > 0) finalParseConfig.axisOrder = axes;
      }
    } else if (draft.measureSubMode === "pattern") {
      finalParseConfig.measureKind = "pattern";
      finalValueType = "text";
      if (draft.normalize.trim()) finalParseConfig.normalize = draft.normalize.trim();
    } else {
      finalValueType = "composite";
      const validSubs: Record<string, any>[] = [];
      for (const sf of draft.subFields) {
        if (!sf.key.trim()) continue;
        const entry: Record<string, any> = {
          key: sf.key.trim(),
          label: sf.label.trim() || sf.key.trim(),
          valueType: sf.valueType,
        };
        if (sf.minValue.trim() !== "") {
          const mn = Number(sf.minValue.trim());
          if (!Number.isFinite(mn)) return { error: `子字段「${entry.label}」最小值无效` };
          entry.minValue = mn;
        }
        if (sf.maxValue.trim() !== "") {
          const mx = Number(sf.maxValue.trim());
          if (!Number.isFinite(mx)) return { error: `子字段「${entry.label}」最大值无效` };
          entry.maxValue = mx;
        }
        if (entry.minValue != null && entry.maxValue != null && entry.minValue > entry.maxValue) {
          return { error: `子字段「${entry.label}」最小值不能大于最大值` };
        }
        validSubs.push(entry);
      }
      if (validSubs.length > 0) finalParseConfig.subFields = validSubs;
    }
  } else if (draft.mechanism === "derived") {
    const derivSrc = draft.deriveFromAttr.trim();
    if (!derivSrc) return { error: "请选择派生来源属性" };
    if (derivSrc === code) return { error: "派生来源不能指向属性自身" };
    const gran =
      draft.granularity === "coarse" || draft.granularity === "entity" ? draft.granularity : "specific";
    finalValueType =
      draft.valueType === "text" || draft.valueType === "composite" ? draft.valueType : "enum";
    finalMultiValue = false;
    finalExtractionStrategy = "standard_guided";
    finalGroupingMode = "dict_then_llm_full";
    finalGroupingConfig.granularity = gran;
    finalGroupingConfig.archetype =
      finalValueType === "composite"
        ? "composite"
        : gran === "entity"
          ? "entity"
          : draft.original?.groupingConfig?.archetype === "taxonomic"
            ? "taxonomic"
            : "concept";
    finalParseConfig.deriveFromAttr = derivSrc;
    finalScopeCodes = toStringList(draft.scopeAttrCodes);
  } else {
    // dict_m2
    const gran = visualDomainSpec ? visualDomainSpec.granularity : draft.granularity;
    finalValueType = visualDomainSpec
      ? visualDomainSpec.valueType
      : draft.valueType === "text" || draft.valueType === "composite"
        ? draft.valueType
        : "enum";
    finalMultiValue = isActiveVisual ? false : gran === "multi_atomic" ? true : Boolean(draft.multiValue);
    finalExtractionStrategy = "standard_guided";
    finalGroupingMode = "dict_then_llm_full";
    finalGroupingConfig.granularity = gran;
    finalGroupingConfig.archetype =
      finalValueType === "composite"
        ? "composite"
        : gran === "entity"
          ? "entity"
          : draft.original?.groupingConfig?.archetype === "taxonomic"
            ? "taxonomic"
            : "concept";
    finalScopeCodes = toStringList(draft.scopeAttrCodes);
  }

  // Validate scopeAttrCodes & deriveFromAttr graphs (no missing refs, no cycles)
  const effAttrs = getEffectiveActiveAttrsForNode(profileTree, targetNode);
  const effCodeSet = new Set(effAttrs.map((a) => a.code));
  effCodeSet.add(code);

  if (finalScopeCodes.includes(code)) {
    return { error: "归组作用域不能包含属性自身" };
  }
  for (const sc of finalScopeCodes) {
    if (!effCodeSet.has(sc) && sc !== routeAttrCode) {
      return { error: `归组作用域引用了当前节点未生效的属性「${sc}」` };
    }
  }
  if (finalScopeCodes.length > 0) {
    const scopeGraph = new Map<string, string[]>();
    for (const a of effAttrs) {
      if (a.code !== code) scopeGraph.set(a.code, toStringList(a.scopeAttrCodes));
    }
    scopeGraph.set(code, finalScopeCodes);
    const scopeCycle = hasDependencyCycle(scopeGraph);
    if (scopeCycle) {
      return { error: `归组作用域存在循环依赖：${scopeCycle.join(" -> ")}` };
    }
  }

  if (draft.mechanism === "derived" && finalParseConfig.deriveFromAttr) {
    const derivSrc = String(finalParseConfig.deriveFromAttr);
    if (!effCodeSet.has(derivSrc)) {
      return { error: `派生来源「${derivSrc}」在当前节点未生效` };
    }
    const deriveGraph = new Map<string, string[]>();
    for (const a of effAttrs) {
      if (a.code !== code) {
        const d = String(a.parseConfig?.deriveFromAttr || "").trim();
        deriveGraph.set(a.code, d ? [d] : []);
      }
    }
    deriveGraph.set(code, [derivSrc]);
    const deriveCycle = hasDependencyCycle(deriveGraph);
    if (deriveCycle) {
      return { error: `派生来源存在循环依赖：${deriveCycle.join(" -> ")}` };
    }
  }

  // Visual policy & textOnly
  let finalImagePolicy: PiImagePolicy = "never";
  let finalImageConfig: Record<string, any> = {};

  if (draft.visualMode === "route") {
    finalImagePolicy = draft.imagePolicy === "on_ambiguous" ? "on_ambiguous" : "never";
    if (finalImagePolicy === "on_ambiguous") {
      finalImageConfig = {
        ...(draft.routeVisualHint.trim() ? { visualHint: draft.routeVisualHint.trim() } : {}),
        requiresOcr: false,
      };
    } else {
      finalImageConfig = {};
    }
  } else if (draft.visualMode === "slot" && draft.slotImageConfig) {
    finalImagePolicy = draft.imagePolicy === "on_missing" ? "on_missing" : "never";
    const cloned = deepCloneJson(draft.slotImageConfig);
    cloned.contrastBoundary = String(cloned.contrastBoundary || "").trim();
    cloned.visualPrompt = String(cloned.visualPrompt || "").trim();
    finalImageConfig = cloned;
  } else if (draft.visualMode === "by_category" && draft.byCategoryImageConfig) {
    finalImagePolicy = draft.imagePolicy === "on_missing" ? "on_missing" : "never";
    const clonedByCat: Record<string, Record<string, any>> = {};
    for (const [cat, cfg] of Object.entries(draft.byCategoryImageConfig)) {
      const entry = deepCloneJson(cfg);
      entry.contrastBoundary = String(entry.contrastBoundary || "").trim();
      entry.visualPrompt = String(entry.visualPrompt || "").trim();
      clonedByCat[cat] = entry;
    }
    finalImageConfig = { byCategory: clonedByCat };
  } else {
    finalImagePolicy = "never";
    finalImageConfig = {};
  }

  if (finalImagePolicy === "never" && draft.textOnly) {
    finalParseConfig.textOnly = true;
  }

  // Layer 2 structured fields
  if (draft.structuredMode) finalParseConfig.structuredMode = draft.structuredMode;
  const preferFields = toStringList(draft.preferFieldOrder);
  if (preferFields.length > 0) finalParseConfig.preferFieldOrder = preferFields;
  const nestedAliases = toStringList(draft.nestedKeyAliases);
  if (nestedAliases.length > 0) finalParseConfig.nestedKeyAliases = nestedAliases;
  const stripPrefixes = toStringList(draft.stripPrefixes);
  if (stripPrefixes.length > 0) finalParseConfig.stripPrefixes = stripPrefixes;
  const stripSuffixes = toStringList(draft.stripSuffixes);
  if (stripSuffixes.length > 0) {
    finalParseConfig.stripSuffixes = stripSuffixes;
    if (draft.mechanism !== "measure" && draft.mechanism !== "route") {
      finalGroupingConfig.stripSuffixes = stripSuffixes;
    }
  }
  const stripTrailingMarkers = toStringList(draft.stripTrailingMarkers);
  if (stripTrailingMarkers.length > 0) finalParseConfig.stripTrailingMarkers = stripTrailingMarkers;
  if (draft.stripQuotes) finalParseConfig.stripQuotes = true;
  else if (origPc.stripQuotes === false) finalParseConfig.stripQuotes = false;

  if (finalMultiValue) {
    const delims = toStringList(draft.splitDelimiters);
    if (delims.length > 0) finalParseConfig.splitDelimiters = delims;
    if (draft.splitOnWhitespace) finalParseConfig.splitOnWhitespace = true;
    else if (origPc.splitOnWhitespace === false) finalParseConfig.splitOnWhitespace = false;
  }

  if (draft.checkTextConflict) {
    finalParseConfig.checkTextConflict = true;
    if (draft.conflictMarksUnverifiable) finalParseConfig.conflictMarksUnverifiable = true;
    else if (origPc.conflictMarksUnverifiable === false) finalParseConfig.conflictMarksUnverifiable = false;
    const conflictFields = toStringList(draft.conflictCheckFields);
    if (conflictFields.length > 0) finalParseConfig.conflictCheckFields = conflictFields;
  }

  if (draft.rejectDigits) finalParseConfig.rejectDigits = true;
  else if (origPc.rejectDigits === false) finalParseConfig.rejectDigits = false;

  const includePats = toStringList(draft.includePatterns);
  if (includePats.length > 0) finalParseConfig.includePatterns = includePats;
  const excludePats = toStringList(draft.excludePatterns);
  if (excludePats.length > 0) finalParseConfig.excludePatterns = excludePats;
  const rejectPats = toStringList(draft.rejectPatterns);
  if (rejectPats.length > 0) finalParseConfig.rejectPatterns = rejectPats;
  const rejectExacts = toStringList(draft.rejectExactValues);
  if (rejectExacts.length > 0) finalParseConfig.rejectExactValues = rejectExacts;

  if (finalScopeCodes.length > 0) {
    finalGroupingConfig.scopeAttrCode = finalScopeCodes[0];
  }

  const isExistingV4Edit =
    draft.mode === "edit" && Boolean(draft.id) && Boolean(draft.original?.groupingConfig?.archetype);

  const parseConfigPayload = isExistingV4Edit
    ? buildServerDiffDict(draft.original?.parseConfig, finalParseConfig, {
        preserveKeys: new Set(["_v4Meta"]),
      })
    : finalParseConfig;

  const groupingConfigPayload = isExistingV4Edit
    ? buildServerDiffDict(draft.original?.groupingConfig, finalGroupingConfig)
    : finalGroupingConfig;

  const imageConfigPayload = isExistingV4Edit
    ? buildServerDiffDict(draft.original?.imageConfig, finalImageConfig)
    : finalImageConfig;

  const sortOrder = Number.isFinite(Number(draft.sortOrder)) ? Math.trunc(Number(draft.sortOrder)) : 0;

  return {
    payload: {
      ...(draft.id ? { id: draft.id } : {}),
      nodeId: draft.nodeId,
      code,
      label,
      description: draft.description.trim(),
      extractionHint: draft.extractionHint.trim(),
      required: Boolean(draft.required),
      multiValue: finalMultiValue,
      enabled: finalEnabled,
      sortOrder,
      valueType: finalValueType,
      parseConfig: parseConfigPayload,
      imagePolicy: finalImagePolicy,
      imageConfig: imageConfigPayload,
      extractionStrategy: finalExtractionStrategy,
      groupingMode: finalGroupingMode,
      groupingConfig: groupingConfigPayload,
      scopeAttrCodes: finalScopeCodes,
      sourceFieldHints: toStringList(draft.sourceFieldHints),
    },
  };
}
