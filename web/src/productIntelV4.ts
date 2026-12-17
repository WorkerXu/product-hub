import type {
  PiAttributeDef,
  PiExtractionStrategy,
  PiJob,
  PiModelSettings,
  PiProfile,
  PiProfileTree,
  PiSingleRunResult,
  PiTreeNode,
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
  "4b_text": "4B 文本路由",
  "4b_image": "4B 选图路由",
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
