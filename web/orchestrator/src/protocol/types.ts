import rawNodeSpecs from "@protocol/node-specs.json";
import { getLocale } from "@/i18n";
import { localizeNodeSpec, localizeScalarPresetLabel } from "@/i18n/nodeSpecsI18n";

export type PrimitiveType = "string" | "number" | "boolean" | "object" | "array" | "url" | "any";

export interface FieldSchema {
  name: string;
  type: PrimitiveType;
  description?: string;
  required?: boolean;
  default?: unknown;
  items?: TypeDescriptor;
  properties?: FieldSchema[];
}

export interface TypeDescriptor {
  type: PrimitiveType;
  items?: TypeDescriptor;
  properties?: FieldSchema[];
}

export interface StateSlotDef {
  name: string;
  type: "array" | "object" | "string" | "number" | "boolean";
  initialValue?: unknown;
}

export type ValueBinding =
  | { $kind: "ref"; path: string }
  | { $kind: "expr"; expr: string }
  | { $kind: "template"; template: string }
  | string
  | number
  | boolean
  | unknown[]
  | Record<string, unknown>
  | null;

export interface FallbackLocator {
  strategy: "css" | "xpath" | "role" | "text" | "label" | "placeholder" | "testId";
  selector: string;
  roleName?: string;
  exact?: boolean;
}

export interface SmartLocator {
  strategy: "css" | "xpath" | "role" | "text" | "label" | "placeholder" | "testId";
  selector: string;
  roleName?: string;
  exact?: boolean;
  frameChain?: string[];
  withinScope?: "page" | "loopElement";
  hasText?: string;
  hasSelector?: string;
  visibleOnly?: boolean;
  nth?: "first" | "last" | "index" | "all";
  index?: number;
  fallbacks?: FallbackLocator[];
}

type ElementBounds = { x: number; y: number; width: number; height: number };
export type PickerSelectorStrategy = "css" | "xpath";

interface BrowserMatchGroup {
  selector: string;
  xpathSelector?: string | null;
  count: number;
  samples: string[];
  boxes: ElementBounds[];
}

export interface BrowserDiscovery extends BrowserMatchGroup {
  kind: "element" | "list";
}

export interface BrowserElement {
  cssSelector: string;
  xpathSelector?: string;
  xpathMatchCount?: number;
  relativeSelector?: string | null;
  relativeXPath?: string | null;
  linkSelector?: string;
  linkXPath?: string;
  linkRelativeSelector?: string | null;
  linkRelativeXPath?: string | null;
  collection?: BrowserMatchGroup & {
    fields: { titleSelector: string; linkSelector: string; titleXPath?: string | null; linkXPath?: string | null } | null;
  } | null;
  discovery?: BrowserDiscovery[];
  frameChain?: string[];
  tag: string;
  text: string;
  href: string;
  role: string;
  attributes?: Array<{ name: string; value: string }>;
  parent?: { tag: string; id: string } | null;
  children?: Array<{ tag: string; id: string }>;
  matchCount: number;
  boundingBox: ElementBounds;
}

export interface StructuredFieldSpec {
  name: string;
  type?: PrimitiveType;
  selector: string;
  strategy?: "css" | "xpath" | "text";
  scope?: "page";
  frameChain?: string[];
  source: "innerText" | "textContent" | "innerHTML" | "outerHTML" | "attribute" | "resolvedUrl" | "inputValue";
  attribute?: string;
  multiple?: boolean;
  defaultValue?: unknown;
  transforms?: Array<string | { regex: string; group?: number }>;
}

export interface RuntimePolicy {
  timeoutMs: number;
  retryCount: number;
  retryBackoffMs: number;
  onError: "fail" | "continue_with_null" | "fallback_value";
  fallbackValue?: unknown;
  jitterDelayMs?: [number, number] | null;
}

export interface GFlowNode {
  id: string;
  slug: string;
  type: string;
  packageDigest?: string | null;
  label: string;
  parentId?: string | null;
  position: { x: number; y: number };
  width?: number;
  height?: number;
  disabled?: boolean;
  config: Record<string, any>;
  policy?: RuntimePolicy;
  outputSchemaOverride?: TypeDescriptor;
}

export interface GFlowEdge {
  id: string;
  source: string;
  target: string;
  sourceHandle?: string;
  targetHandle?: string;
  label?: string;
}

export interface GFlowWorkflow {
  version: string;
  id: string;
  name: string;
  description?: string;
  inputs: FieldSchema[];
  stateSchema: StateSlotDef[];
  nodes: GFlowNode[];
  edges: GFlowEdge[];
}

export interface NodeAvailability {
  status: "available" | "needs_config" | "config_invalid" | "disabled" | "missing_dependency" | "engine_missing";
  usable: boolean;
  enabled: boolean;
  configured: boolean;
  missingFields: string[];
  reason: string;
  configTarget?: { packageId?: string; nodeType?: string; targetId?: string | null } | null;
}

export interface ConfigFieldSpec {
  key: string;
  label: string;
  kind: "string" | "number" | "boolean" | "select" | "secret" | "kv" | "json";
  required?: boolean;
  default?: any;
  placeholder?: string;
  options?: Array<{ label: string; value: string }>;
  showWhen?: Record<string, string[]>;
}

export interface ConfigSchemaSpec {
  targetId: string;
  title: string;
  description: string;
  supportsProfiles: boolean;
  allowNodeOverride: boolean;
  testable: boolean;
  fields: ConfigFieldSpec[];
}

export interface ConfigProfileSummary {
  id: string;
  name: string;
  isDefault: boolean;
  valid: boolean;
  lastTestStatus?: "ok" | "error" | null;
}

export interface ConfigProfileDetail extends ConfigProfileSummary {
  values: Record<string, any>;
  configuredSecrets: string[];
  maskedSecrets: Record<string, string>;
  missingFields: string[];
  lastTestedAt?: string | null;
  lastTestError?: string | null;
  updatedAt?: string | null;
}

export interface PackageNodeConfigEntry {
  nodeType: string;
  label: string;
  requiresConfig: boolean;
  configScope: "package" | "node" | "none";
  configTargetId?: string | null;
  availability: NodeAvailability;
  configSchema?: ConfigSchemaSpec | null;
  profiles: ConfigProfileDetail[];
}

export interface NodePackageMeta {
  id: string;
  name: string;
  description: string;
  version: string;
  source: "builtin" | "builtin_extension" | "local_custom" | "registry";
  author: string;
  icon: string;
  themeColor: string;
  removable: boolean;
  lockEnabled: boolean;
  editable?: boolean;
  exportable?: boolean;
  formatVersion?: number;
  permissions?: CustomPermission[];
  registryMeta?: Record<string, any> | null;
  requiresConfig: boolean;
  configScope: "package" | "node" | "none";
  configTargetId?: string | null;
  enabled: boolean;
  nodeCount: number;
  nodeTypes: string[];
  status: "available" | "partial" | "needs_config" | "config_invalid" | "disabled" | "missing_dependency" | "engine_missing";
  requiredRuntimeKind?: string | null;
  engineStatus?: {
    installed: boolean;
    active: boolean;
    runtimeId?: string | null;
    runtimeName?: string | null;
  } | null;
  configSchema?: ConfigSchemaSpec | null;
  profiles: ConfigProfileDetail[];
  nodeConfigs: Record<string, PackageNodeConfigEntry>;
}

export type CustomPermission = "network" | "filesystem" | "browser" | "subprocess";

export interface HttpTestProbeV2 {
  method: "GET" | "HEAD" | "OPTIONS" | "POST";
  path: string;
  headers: Array<{ key: string; value: string }>;
  expectedStatusMax: number;
}

export interface ConfigSchemaDefV2 {
  title: string;
  description: string;
  supportsProfiles: boolean;
  allowNodeOverride: boolean;
  testable: boolean;
  fields: ConfigFieldSpec[];
  testProbe?: HttpTestProbeV2 | null;
}

export interface ParameterV2 {
  key: string;
  label: string;
  kind: "string" | "number" | "boolean" | "locator" | "json" | "any" | "select" | "kv";
  required: boolean;
  default?: any;
  placeholder?: string;
  options?: Array<{ label: string; value: string }>;
}

export interface HttpAuthSpecV2 {
  type: "none" | "bearer" | "header" | "basic";
  tokenExpr: string;
  headerName: string;
  usernameExpr: string;
  passwordExpr: string;
}

export interface HttpKvItemV2 {
  key: string;
  value: string;
}

export interface HttpMultipartFieldV2 {
  key: string;
  value: string;
  kind: "text" | "artifact";
}

export interface HttpOutputMappingV2 {
  name: string;
  type: PrimitiveType;
  expression: string;
  required: boolean;
  description?: string;
}

export interface HttpTemplateSpecV2 {
  method: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
  url: string;
  query: HttpKvItemV2[];
  headers: HttpKvItemV2[];
  auth: HttpAuthSpecV2;
  bodyMode: "none" | "json" | "form" | "text" | "multipart";
  bodyJson?: any;
  bodyForm: HttpKvItemV2[];
  bodyText: string;
  multipartFields: HttpMultipartFieldV2[];
  responseFormat: "json" | "text";
  timeoutSeconds: number;
  inheritBrowserSession: boolean;
  outputMappings: HttpOutputMappingV2[];
}

export interface PythonHandlerSpecV2 {
  code: string;
  entryFunction: string;
  testFunction: string;
}

export interface CompositeSpecV2 {
  entryId: string;
  exitId: string;
  graph: GFlowWorkflow;
  outputs: Array<FieldSchema & { path: string }>;
}

export interface CustomNodeDefV2 {
  id: string;
  slug: string;
  label: string;
  description: string;
  category: string;
  keywords: string[];
  requiresPage: boolean;
  implementation: "http_template" | "python_handler" | "composite";
  params: ParameterV2[];
  outputs: FieldSchema[];
  configSchema?: ConfigSchemaDefV2 | null;
  httpTemplate?: HttpTemplateSpecV2 | null;
  pythonHandler?: PythonHandlerSpecV2 | null;
  composite?: CompositeSpecV2 | null;
}

export interface ManifestV2 {
  formatVersion: 2;
  coreContract: "1.0";
  kind: "single" | "package";
  id: string;
  name: string;
  version: string;
  description: string;
  author: string;
  icon: string;
  themeColor: string;
  permissions: CustomPermission[];
  packageConfigSchema?: ConfigSchemaDefV2 | null;
  dependencies: string[];
  dependencyDigests: Record<string, string>;
  registryMeta?: Record<string, any> | null;
}

export interface NodeBundleV2 {
  manifest: ManifestV2;
  nodes: CustomNodeDefV2[];
}

export interface PackageInspectResult {
  formatVersion: 1 | 2;
  type: string;
  packageId?: string;
  label: string;
  description: string;
  version?: string;
  author?: string;
  permissions?: CustomPermission[];
  requiresConfig?: boolean;
  hasPythonHandler?: boolean;
  handlerPreviews?: Record<string, string>;
  dependencies?: string[];
  nodes: NodeSpec[];
}

export interface BundleV2TestResult {
  status: "success" | "error";
  durationMs: number;
  output: any;
  error?: string | null;
  logs?: string[];
}

export interface HumanCheckpointPrompt {
  checkpointId: string;
  nodeId?: string;
  nodeLabel?: string;
  pageUrl?: string | null;
  title: string;
  instructions: string;
  openBrowserView: boolean;
  inputFields: Array<{ key: string; label?: string; default?: string; placeholder?: string; required?: boolean }>;
  timeoutSeconds: number;
}

export interface NodeParamSpec {
  key: string;
  label: string;
  kind:
    | "string"
    | "number"
    | "boolean"
    | "select"
    | "multiselect"
    | "profileSelect"
    | "locator"
    | "kv"
    | "json"
    | "code"
    | "any"
    | "fieldExtractorList"
    | "stringList";
  required?: boolean;
  default?: any;
  placeholder?: string;
  options?: Array<{ label: string; value: string }>;
  showWhen?: Record<string, string[]>;
}

export interface NodeSpec {
  type: string;
  category: string;
  label: string;
  defaultSlug: string;
  description: string;
  keywords?: string[];
  isEntry?: boolean;
  isContainer?: boolean;
  hasInput: boolean;
  outputHandles: Array<{ id: string; label: string; color?: string }>;
  defaultConfig: Record<string, any>;
  params: NodeParamSpec[];
  outputSchema?: TypeDescriptor;
  outputSchemaRule?: string;
  packageId?: string;
  managerPackageId?: string;
  packageVersion?: string;
  digest?: string;
  available?: boolean;
  preferred?: boolean;
  implementation?: "http_template" | "python_handler" | "composite";
  formatVersion?: number;
  permissions?: CustomPermission[];
  requiresPage?: boolean;
  requiresConfig?: boolean;
  configScope?: "package" | "node" | "none";
  configTargetId?: string | null;
  profiles?: ConfigProfileSummary[];
  availability?: NodeAvailability;
  dependencies?: string[];
}

export interface CategorySpec {
  key: string;
  label: string;
  description: string;
  color: string;
  icon: string;
}

export interface NodeCatalog {
  version: string;
  categories: CategorySpec[];
  packages?: NodePackageMeta[];
  nodes: NodeSpec[];
}

export const NODE_CATALOG = rawNodeSpecs as unknown as NodeCatalog;

export const NODE_SPEC_MAP: Record<string, NodeSpec> = Object.fromEntries(
  NODE_CATALOG.nodes.map((n) => [n.type, n])
);

export const CATEGORY_MAP: Record<string, CategorySpec> = Object.fromEntries(
  NODE_CATALOG.categories.map((c) => [c.key, c])
);

const scalarLabels: Record<string, string> = {
  text: "提取元素文本", resolvedUrl: "提取绝对链接", attribute: "读取元素属性",
  inputValue: "读取表单值", count: "统计匹配元素", isVisible: "判断元素可见",
  pageTitle: "获取页面标题", pageUrl: "获取页面地址", html: "读取 HTML",
  localStorage: "读取 localStorage", sessionStorage: "读取 sessionStorage", cookies: "读取会话 Cookie",
};

export interface NodeLibraryEntry extends NodeSpec {
  libraryId: string;
  preset?: { target: string };
}

export const NODE_LIBRARY: NodeLibraryEntry[] = NODE_CATALOG.nodes.flatMap((spec) => {
  if (spec.type !== "extract.scalar") return [{ ...spec, libraryId: spec.type }];
  const options = spec.params.find((param) => param.key === "target")?.options;
  return Object.entries(scalarLabels).map(([target, label]) => ({
    ...spec, label, libraryId: `${spec.type}.${target}`, preset: { target },
    description: options?.find((option) => option.value === target)?.label ?? label,
    params: spec.params.filter((param) => param.key !== "target" && (!param.showWhen?.target || param.showWhen.target.includes(target))),
  }));
});

export const NODE_LIBRARY_MAP = Object.fromEntries(NODE_LIBRARY.map((node) => [node.libraryId, node]));

export function loadExtensionSpecs(catalog: NodeCatalog) {
  if (Array.isArray(catalog.categories)) {
    NODE_CATALOG.categories = catalog.categories;
    for (const cat of catalog.categories) CATEGORY_MAP[cat.key] = cat;
  }
  if (Array.isArray(catalog.packages)) {
    NODE_CATALOG.packages = catalog.packages;
  }
  const incomingByType = new Map(catalog.nodes.map((spec) => [spec.type, spec]));

  for (const spec of Object.values(NODE_SPEC_MAP)) {
    if (spec.packageId) {
      delete NODE_SPEC_MAP[spec.type];
      continue;
    }
    const fresh = incomingByType.get(spec.type);
    if (fresh) {
      spec.managerPackageId = fresh.managerPackageId;
      spec.requiresConfig = fresh.requiresConfig;
      spec.configScope = fresh.configScope;
      spec.configTargetId = fresh.configTargetId;
      spec.profiles = fresh.profiles;
      spec.availability = fresh.availability;
    }
  }
  for (const entry of NODE_LIBRARY) {
    if (entry.packageId) continue;
    const fresh = incomingByType.get(entry.type);
    if (fresh) {
      entry.managerPackageId = fresh.managerPackageId;
      entry.requiresConfig = fresh.requiresConfig;
      entry.configScope = fresh.configScope;
      entry.configTargetId = fresh.configTargetId;
      entry.profiles = fresh.profiles;
      entry.availability = fresh.availability;
    }
  }
  for (const key of Object.keys(NODE_LIBRARY_MAP)) {
    if (NODE_LIBRARY_MAP[key].packageId) delete NODE_LIBRARY_MAP[key];
  }
  const firstExtension = NODE_LIBRARY.findIndex(entry => entry.packageId);
  if (firstExtension !== -1) NODE_LIBRARY.splice(firstExtension);
  const preferred = new Set(catalog.nodes.filter((spec) => spec.preferred).map((spec) => spec.packageId));
  const firstUnavailable = new Set<string>();
  for (const spec of catalog.nodes) {
    if (!spec.packageId) continue;
    NODE_SPEC_MAP[spec.type] = spec;
    const entry = { ...spec, libraryId: spec.type };
    NODE_LIBRARY_MAP[spec.type] = entry;
    if (spec.preferred || (!preferred.has(spec.packageId) && !firstUnavailable.has(spec.packageId))) {
      firstUnavailable.add(spec.packageId);
      NODE_LIBRARY.push(entry);
    }
  }
}

export function nodeDisplayName(node: GFlowNode): string {
  const locale = getLocale();
  const rawSpec = NODE_SPEC_MAP[node.type];

  if (node.type === "extract.scalar") {
    const target = node.config?.target ?? "text";
    const targetKey = typeof target === "string" && Object.hasOwn(scalarLabels, target) ? target : null;
    if (locale === "zh-CN") {
      if (node.label === rawSpec?.label) {
        return targetKey ? scalarLabels[targetKey] : node.label;
      }
      if (targetKey && node.label === localizeScalarPresetLabel(targetKey, scalarLabels[targetKey], "en-US")) {
        return scalarLabels[targetKey];
      }
      if (rawSpec && node.label === localizeNodeSpec(rawSpec, "en-US").label) {
        return targetKey ? scalarLabels[targetKey] : rawSpec.label;
      }
      return node.label;
    }

    if (node.label === rawSpec?.label || (rawSpec && node.label === localizeNodeSpec(rawSpec, locale).label)) {
      if (targetKey) {
        return localizeScalarPresetLabel(targetKey, scalarLabels[targetKey], locale);
      }
      return rawSpec ? localizeNodeSpec(rawSpec, locale).label : node.label;
    }
    if (targetKey && node.label === scalarLabels[targetKey]) {
      return localizeScalarPresetLabel(targetKey, scalarLabels[targetKey], locale);
    }
    const matchedScalar = Object.entries(scalarLabels).find(([, zh]) => zh === node.label);
    if (matchedScalar) {
      return localizeScalarPresetLabel(matchedScalar[0], matchedScalar[1], locale);
    }
    return node.label;
  }

  if (locale === "zh-CN") {
    if (rawSpec && node.label === localizeNodeSpec(rawSpec, "en-US").label) {
      return rawSpec.label;
    }
    return node.label;
  }

  if (rawSpec && node.label === rawSpec.label) {
    return localizeNodeSpec(rawSpec, locale).label;
  }
  return node.label;
}

export interface StepTrace {
  nodeId: string;
  slug: string;
  nodeType: string;
  label: string;
  status: "running" | "success" | "error" | "skipped";
  startedAt?: string;
  durationMs: number;
  output?: any;
  children?: StepTrace[] | null;
  error?: string | null;
  pageUrl?: string | null;
  iteration?: number | null;
  checkpointId?: string | null;
  inputPreview?: Record<string, unknown> | null;
  diagnostics?: Record<string, unknown> | null;
  screenshotArtifact?: { url: string } | null;
  workerMeta?: {
    workerId: string;
    slot?: number;
    itemIndex?: number | null;
    seed?: number | null;
    platform?: string;
    profileName?: string;
    proxyLabel?: string;
    exitIp?: string;
    countryCode?: string;
    attempt?: number;
    attempts?: number;
    tasksProcessed?: number;
    succeeded?: number;
    failed?: number;
  } | null;
}

export interface RunReceipt {
  workflowId?: string;
  runId: string;
  status: "completed" | "failed" | "stopped";
  traces: StepTrace[];
  datasets: Record<string, unknown[]>;
}

export type WorkflowOperation =
  | { action: "list" }
  | { action: "create"; name?: string }
  | { action: "open" | "delete"; workflowId: string }
  | { action: "rename"; workflowId: string; name: string };

export type WorkflowSummary = { id: string; name: string; nodeCount: number };

export type WorkflowOperationResult =
  | { ok: false; error: string }
  | { ok: true; activeWorkflowId: string; target?: WorkflowSummary; workflows?: WorkflowSummary[]; workflow?: GFlowWorkflow };

export interface GraphPatchOp {
  op:
    | "reset_workflow"
    | "set_workflow_meta"
    | "add_node"
    | "update_node"
    | "remove_node"
    | "add_edge"
    | "remove_edge"
    | "auto_layout"
    | "pin_sample_output";
  node?: GFlowNode;
  nodeId?: string;
  edge?: GFlowEdge;
  edgeId?: string;
  sampleOutput?: any;
  meta?: { name?: string; description?: string };
}
