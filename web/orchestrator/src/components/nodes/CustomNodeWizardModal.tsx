import { useMemo, useState } from "react";
import { Checkbox, Input, InputNumber, Modal, Switch } from "@arco-design/web-react";
import {
  AlertCircle,
  Blocks,
  BrainCircuit,
  CheckCircle2,
  Code2,
  DatabaseZap,
  Download,
  HardDrive,
  Loader2,
  Package,
  PackagePlus,
  Play,
  Plus,
  Send,
  ShieldAlert,
  Sparkles,
  Trash2,
  X,
  XCircle,
} from "lucide-react";
import { StudioButton } from "@/components/ui/StudioButton";
import { StudioSelect as Select } from "@/components/ui/StudioSelect";
import { JsonViewer } from "@/components/ui/JsonViewer";
import { useI18n, t, translateRuntimeMessage } from "@/i18n";
import { localizeCategory } from "@/i18n/nodeSpecsI18n";
import { exportCustomBundleV2, installCustomBundleV2, testCustomBundleV2 } from "@/engine/nodePackages";
import {
  NODE_CATALOG,
  type BundleV2TestResult,
  type ConfigFieldSpec,
  type ConfigSchemaDefV2,
  type CustomNodeDefV2,
  type CustomPermission,
  type HttpTemplateSpecV2,
  type NodeBundleV2,
  type ParameterV2,
  type PrimitiveType,
} from "@/protocol/types";

const NODE_ID_RE = /^custom\.(?:[a-z][a-z0-9_]*\.)+[a-z][a-z0-9_]*$/;
const VERSION_RE = /^(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)$/;
const KEY_RE = /^[a-zA-Z_][a-zA-Z_0-9]*$/;

const PACKAGE_ICON_CHOICES = [
  { key: "Package", label: "通用", Icon: Package },
  { key: "Send", label: "接口", Icon: Send },
  { key: "BrainCircuit", label: "AI", Icon: BrainCircuit },
  { key: "DatabaseZap", label: "缓存", Icon: DatabaseZap },
  { key: "HardDrive", label: "存储", Icon: HardDrive },
  { key: "Blocks", label: "套件", Icon: Blocks },
];

const THEME_COLORS = ["#14b8a6", "#4f7cff", "#0ea5e9", "#8b5cf6", "#f59e0b", "#ec4899"];

const PERMISSION_CHOICES: Array<{ key: CustomPermission; label: string; desc: string }> = [
  { key: "network", label: "network（网络访问）", desc: "允许调用第三方/内部 HTTP 接口（ctx.http / HTTP 模板）" },
  { key: "filesystem", label: "filesystem（产物/文件读写）", desc: "允许读取或写入运行产物与上传文件（ctx.artifacts）" },
  { key: "browser", label: "browser（浏览器页面）", desc: "允许在需要页面的节点中访问当前 Playwright 页面（ctx.page）" },
  { key: "subprocess", label: "subprocess（子进程扩展）", desc: "声明节点包可能调用外部受控 CLI" },
];

const WIZARD_STEP_KEYS = ["1. 基础信息", "2. 共享配置", "3. 节点设计", "4. 沙箱试跑与发布"] as const;

const CONFIG_FIELD_KIND_OPTIONS = [
  { label: "文本 string", value: "string" },
  { label: "密钥 secret（加密）", value: "secret" },
  { label: "数字 number", value: "number" },
  { label: "开关 boolean", value: "boolean" },
  { label: "下拉 select", value: "select" },
  { label: "键值对 kv", value: "kv" },
] as const;

const PARAM_KIND_OPTIONS = [
  { label: "文本 string", value: "string" },
  { label: "数字 number", value: "number" },
  { label: "布尔 boolean", value: "boolean" },
  { label: "JSON", value: "json" },
  { label: "键值对 kv", value: "kv" },
  { label: "任意 any", value: "any" },
] as const;

const RESPONSE_FORMAT_OPTIONS = [
  { label: "JSON 响应", value: "json" },
  { label: "纯文本", value: "text" },
] as const;

const HTTP_AUTH_TYPE_OPTIONS = [
  { label: "无自动鉴权", value: "none" },
  { label: "Bearer Token", value: "bearer" },
  { label: "自定义 Header", value: "header" },
  { label: "Basic Auth", value: "basic" },
] as const;

const BODY_MODE_OPTIONS = [
  { label: "无请求体 (none)", value: "none" },
  { label: "JSON (application/json)", value: "json" },
  { label: "表单 (form)", value: "form" },
  { label: "纯文本 (text)", value: "text" },
  { label: "Multipart 文件/产物上传", value: "multipart" },
] as const;

function getDefaultPythonCode(): string {
  return [
    "async def run(ctx):",
    `    """${t("自定义 Python 节点入口。")}`,
    `    ${t("可用上下文：")}`,
    `    - ctx.inputs: ${t("节点入参字典")}`,
    `    - ctx.config: ${t("节点管理器中选择的连接配置方案")}`,
    `    - ctx.http: httpx.AsyncClient${t("（需声明 network 权限）")}`,
    `    - ctx.artifacts: ${t("产物读写（需声明 filesystem 权限）")}`,
    `    - ctx.log(msg): ${t("输出调试日志")}`,
    '    """',
    '    text = str(ctx.inputs.get("text") or "").strip()',
    '    prefix = str(ctx.config.get("prefix") or "")',
    `    ctx.log(f"${t("处理输入：")}{text}")`,
    '    return {"result": f"{prefix}{text}"}',
    "",
    "",
    "async def test_config(config):",
    `    """${t("可选：在节点管理器点击「测试连接」时调用。")}"""`,
    `    return "${t("配置参数校验通过")}"`,
    "",
  ].join("\n");
}

function sanitizeSlug(raw: string, fallback = "custom_node"): string {
  const cleaned = raw.replace(/[^a-zA-Z0-9_]/g, "_").toLowerCase().replace(/^[^a-z]+/, "");
  return cleaned || fallback;
}

function defaultHttpTemplate(): HttpTemplateSpecV2 {
  return {
    method: "GET",
    url: "{{$config.baseUrl}}/search",
    query: [{ key: "q", value: "{{$input.query}}" }],
    headers: [],
    auth: {
      type: "none",
      tokenExpr: "{{$config.apiKey}}",
      headerName: "X-API-Key",
      usernameExpr: "",
      passwordExpr: "",
    },
    bodyMode: "none",
    bodyJson: null,
    bodyForm: [],
    bodyText: "",
    multipartFields: [],
    responseFormat: "json",
    timeoutSeconds: 30,
    inheritBrowserSession: false,
    outputMappings: [
      { name: "status", type: "number", expression: "$response.status", required: true, description: t("HTTP 状态码") },
      { name: "data", type: "any", expression: "", required: false, description: t("响应数据") },
    ],
  };
}

function makeDefaultConfigSchema(title?: string): ConfigSchemaDefV2 {
  return {
    title: title ?? t("连接与鉴权配置"),
    description: t("在节点管理器配置连接参数与密钥，可在多个自定义节点间共享并设默认方案。"),
    supportsProfiles: true,
    allowNodeOverride: true,
    testable: true,
    fields: [
      {
        key: "baseUrl",
        label: t("服务 Base URL"),
        kind: "string",
        required: true,
        default: "",
        placeholder: "https://api.example.com",
      },
      {
        key: "apiKey",
        label: t("API Key（加密存储）"),
        kind: "secret",
        required: false,
        default: "",
        placeholder: t("输入访问密钥"),
      },
    ],
    testProbe: {
      method: "GET",
      path: "/",
      headers: [],
      expectedStatusMax: 399,
    },
  };
}

type StarterKind = "http_single" | "python_single" | "package_suite";

function createTemplateBundle(starter: StarterKind): NodeBundleV2 {
  const suffix = Math.random().toString(36).slice(2, 6);
  if (starter === "python_single") {
    const id = `custom.local.py_${suffix}`;
    return {
      manifest: {
        formatVersion: 2,
        coreContract: "1.0",
        kind: "single",
        id,
        name: t("自定义 Python 节点"),
        version: "1.0.0",
        description: t("通过 Python 逻辑处理数据或调用本地与网络能力。"),
        author: t("本地自定义"),
        icon: "BrainCircuit",
        themeColor: "#8b5cf6",
        permissions: ["network"],
        packageConfigSchema: null,
        dependencies: [],
        dependencyDigests: {},
      },
      nodes: [
        {
          id,
          slug: `py_${suffix}`,
          label: t("Python 数据处理"),
          description: t("执行自定义 Python 逻辑并返回结构化字段。"),
          category: "data",
          keywords: ["python", t("自定义"), t("脚本")],
          requiresPage: false,
          implementation: "python_handler",
          params: [
            { key: "text", label: t("输入文本"), kind: "string", required: true, default: "", placeholder: t("输入或引用上游字段") },
          ],
          outputs: [{ name: "result", type: "string", required: false, description: t("处理结果") }],
          configSchema: null,
          httpTemplate: null,
          pythonHandler: { code: getDefaultPythonCode(), entryFunction: "run", testFunction: "test_config" },
          composite: null,
        },
      ],
    };
  }
  if (starter === "package_suite") {
    const id = `custom.local.suite_${suffix}`;
    return {
      manifest: {
        formatVersion: 2,
        coreContract: "1.0",
        kind: "package",
        id,
        name: t("企业接口工具包"),
        version: "1.0.0",
        description: t("包含多个共享 Base URL 与加密 API Key 的 HTTP API 节点。"),
        author: t("本地自定义"),
        icon: "Send",
        themeColor: "#0ea5e9",
        permissions: ["network"],
        packageConfigSchema: makeDefaultConfigSchema(t("API 服务连接配置")),
        dependencies: [],
        dependencyDigests: {},
      },
      nodes: [
        {
          id: `${id}.search`,
          slug: "search",
          label: t("关键词查询接口"),
          description: t("向已配置的服务发送 GET 查询并映射字段。"),
          category: "network",
          keywords: ["http", "api", t("查询")],
          requiresPage: false,
          implementation: "http_template",
          params: [
            { key: "query", label: t("查询词"), kind: "string", required: true, default: "geefox", placeholder: t("输入关键词") },
          ],
          outputs: [],
          configSchema: null,
          httpTemplate: {
            ...defaultHttpTemplate(),
            auth: { type: "header", tokenExpr: "{{$config.apiKey}}", headerName: "X-API-Key", usernameExpr: "", passwordExpr: "" },
          },
          pythonHandler: null,
          composite: null,
        },
        {
          id: `${id}.submit`,
          slug: "submit",
          label: t("结果回传接口"),
          description: t("将采集结果通过 POST JSON 推送到服务接口。"),
          category: "network",
          keywords: ["http", "post", t("回传")],
          requiresPage: false,
          implementation: "http_template",
          params: [
            { key: "payload", label: t("提交数据 (JSON)"), kind: "json", required: true, default: {}, placeholder: "{}" },
          ],
          outputs: [],
          configSchema: null,
          httpTemplate: {
            ...defaultHttpTemplate(),
            method: "POST",
            url: "{{$config.baseUrl}}/submit",
            query: [],
            auth: { type: "header", tokenExpr: "{{$config.apiKey}}", headerName: "X-API-Key", usernameExpr: "", passwordExpr: "" },
            bodyMode: "json",
            bodyJson: { data: "{{$input.payload}}" },
          },
          pythonHandler: null,
          composite: null,
        },
      ],
    };
  }
  const id = `custom.local.http_${suffix}`;
  return {
    manifest: {
      formatVersion: 2,
      coreContract: "1.0",
      kind: "single",
      id,
      name: t("HTTP 接口节点"),
      version: "1.0.0",
      description: t("零代码将任意 REST / OCR / 校验 HTTP API 封装为工作流节点。"),
      author: t("本地自定义"),
      icon: "Send",
      themeColor: "#14b8a6",
      permissions: ["network"],
      packageConfigSchema: makeDefaultConfigSchema(t("接口服务配置")),
      dependencies: [],
      dependencyDigests: {},
    },
    nodes: [
      {
        id,
        slug: `http_${suffix}`,
        label: t("HTTP 模板调用"),
        description: t("发送 HTTP 请求并按 JMESPath 映射出参字段。"),
        category: "network",
        keywords: ["http", "api", t("自定义")],
        requiresPage: false,
        implementation: "http_template",
        params: [
          { key: "query", label: t("查询参数"), kind: "string", required: true, default: "hello", placeholder: t("输入查询参数") },
        ],
        outputs: [],
        configSchema: null,
        httpTemplate: {
          ...defaultHttpTemplate(),
          auth: { type: "header", tokenExpr: "{{$config.apiKey}}", headerName: "X-API-Key", usernameExpr: "", passwordExpr: "" },
        },
        pythonHandler: null,
        composite: null,
      },
    ],
  };
}

function seedInputsJson(node: CustomNodeDefV2 | undefined): string {
  if (!node) return "{}";
  const obj: Record<string, any> = {};
  for (const p of node.params) {
    if (p.default !== undefined && p.default !== null && p.default !== "") {
      obj[p.key] = p.default;
    } else if (p.kind === "number") obj[p.key] = 1;
    else if (p.kind === "boolean") obj[p.key] = true;
    else if (p.kind === "json") obj[p.key] = {};
    else if (p.kind === "kv") obj[p.key] = [];
    else obj[p.key] = p.placeholder || "test";
  }
  return JSON.stringify(obj, null, 2);
}

function seedConfigJson(schema: ConfigSchemaDefV2 | null | undefined): string {
  if (!schema || !schema.fields.length) return "{}";
  const obj: Record<string, any> = {};
  for (const f of schema.fields) {
    obj[f.key] = f.default !== undefined && f.default !== "" ? f.default : f.placeholder || "";
  }
  return JSON.stringify(obj, null, 2);
}

export function CustomNodeWizardModal({
  initialBundle,
  onClose,
  onInstalled,
}: {
  initialBundle?: NodeBundleV2 | null;
  onClose: () => void;
  onInstalled: (result: { packageId: string; version: string; nodeTypes: string[]; bundle: NodeBundleV2 }) => void;
}) {
  const { locale } = useI18n();
  const isEditing = Boolean(initialBundle);
  const initialVersion = initialBundle?.manifest.version ?? "";

  const [step, setStep] = useState<0 | 1 | 2 | 3>(0);
  const [starter, setStarter] = useState<StarterKind>("http_single");
  const [bundle, setBundle] = useState<NodeBundleV2>(() =>
    initialBundle ? structuredClone(initialBundle) : createTemplateBundle("http_single"),
  );
  const [activeNodeIdx, setActiveNodeIdx] = useState(0);
  const [bodyJsonDrafts, setBodyJsonDrafts] = useState<Record<string, string>>(() => {
    const initial: Record<string, string> = {};
    for (const nd of (initialBundle?.nodes ?? [])) {
      if (nd.httpTemplate?.bodyJson != null) {
        initial[nd.id] = typeof nd.httpTemplate.bodyJson === "string"
          ? nd.httpTemplate.bodyJson
          : JSON.stringify(nd.httpTemplate.bodyJson, null, 2);
      }
    }
    return initial;
  });

  const activeNode = bundle.nodes[activeNodeIdx] ?? bundle.nodes[0];
  const [testNodeId, setTestNodeId] = useState<string>(() => activeNode?.id ?? "");
  const [testConfigText, setTestConfigText] = useState<string>(() =>
    seedConfigJson(bundle.manifest.packageConfigSchema ?? activeNode?.configSchema),
  );
  const [testInputText, setTestInputText] = useState<string>(() => seedInputsJson(activeNode));
  const [overwriteSameVersion, setOverwriteSameVersion] = useState(isEditing);
  const [busy, setBusy] = useState(false);
  const [errorMsg, setErrorMsg] = useState("");
  const [testResult, setTestResult] = useState<BundleV2TestResult | null>(null);

  const effectiveTestNode = useMemo(
    () => bundle.nodes.find((n) => n.id === testNodeId) ?? bundle.nodes[0],
    [bundle.nodes, testNodeId],
  );

  const hasSharedConfig = Boolean(bundle.manifest.packageConfigSchema);
  const activeConfigSchema = bundle.manifest.packageConfigSchema;

  const updateManifest = (patch: Partial<NodeBundleV2["manifest"]>) => {
    setBundle((prev) => ({
      ...prev,
      manifest: { ...prev.manifest, ...patch },
    }));
  };

  const handleSelectStarter = (kind: StarterKind) => {
    setStarter(kind);
    const next = createTemplateBundle(kind);
    setBundle(next);
    setActiveNodeIdx(0);
    setTestNodeId(next.nodes[0].id);
    setTestConfigText(seedConfigJson(next.manifest.packageConfigSchema));
    setTestInputText(seedInputsJson(next.nodes[0]));
    setBodyJsonDrafts({});
    setTestResult(null);
    setErrorMsg("");
  };

  const handleManifestIdChange = (nextId: string) => {
    setBundle((prev) => {
      const nextNodes = prev.manifest.kind === "single" && prev.nodes.length === 1
        ? [{
            ...prev.nodes[0],
            id: nextId,
            slug: sanitizeSlug(nextId.split(".").at(-1) || prev.nodes[0].slug, prev.nodes[0].slug),
          }]
        : prev.nodes;
      return {
        ...prev,
        manifest: { ...prev.manifest, id: nextId },
        nodes: nextNodes,
      };
    });
  };

  const togglePermission = (perm: CustomPermission) => {
    const cur = bundle.manifest.permissions ?? [];
    const next = cur.includes(perm) ? cur.filter((p) => p !== perm) : [...cur, perm];
    updateManifest({ permissions: next });
  };

  const toggleSharedConfig = (enabled: boolean) => {
    if (!enabled) {
      updateManifest({ packageConfigSchema: null });
      return;
    }
    const nextSchema = makeDefaultConfigSchema(t("{name} 连接配置", { name: bundle.manifest.name || t("节点包") }));
    updateManifest({ packageConfigSchema: nextSchema });
    setTestConfigText(seedConfigJson(nextSchema));
  };

  const updateConfigSchema = (patch: Partial<ConfigSchemaDefV2>) => {
    if (!activeConfigSchema) return;
    updateManifest({ packageConfigSchema: { ...activeConfigSchema, ...patch } });
  };

  const addConfigField = (preset?: ConfigFieldSpec) => {
    if (!activeConfigSchema) return;
    const idx = activeConfigSchema.fields.length + 1;
    const field: ConfigFieldSpec = preset ?? {
      key: `field_${idx}`,
      label: t("配置项 {index}", { index: idx }),
      kind: "string",
      required: false,
      default: "",
      placeholder: "",
    };
    if (activeConfigSchema.fields.some((f) => f.key === field.key)) {
      field.key = `${field.key}_${idx}`;
    }
    updateConfigSchema({ fields: [...activeConfigSchema.fields, field] });
  };

  const updateConfigField = (idx: number, patch: Partial<ConfigFieldSpec>) => {
    if (!activeConfigSchema) return;
    const next = activeConfigSchema.fields.map((f, i) => (i === idx ? { ...f, ...patch } : f));
    updateConfigSchema({ fields: next });
  };

  const removeConfigField = (idx: number) => {
    if (!activeConfigSchema) return;
    updateConfigSchema({ fields: activeConfigSchema.fields.filter((_, i) => i !== idx) });
  };

  const updateActiveNode = (updater: (node: CustomNodeDefV2) => CustomNodeDefV2) => {
    setBundle((prev) => ({
      ...prev,
      nodes: prev.nodes.map((nd, i) => (i === activeNodeIdx ? updater(nd) : nd)),
    }));
  };

  const addNewNodeToBundle = () => {
    const idx = bundle.nodes.length + 1;
    const slug = `node_${idx}`;
    const nextNode: CustomNodeDefV2 = {
      id: `${bundle.manifest.id}.${slug}`,
      slug,
      label: t("自定义节点 {index}", { index: idx }),
      description: "",
      category: "network",
      keywords: [],
      requiresPage: false,
      implementation: "http_template",
      params: [{ key: "query", label: t("输入参数"), kind: "string", required: false, default: "", placeholder: "" }],
      outputs: [],
      configSchema: null,
      httpTemplate: defaultHttpTemplate(),
      pythonHandler: null,
      composite: null,
    };
    setBundle((prev) => ({
      ...prev,
      manifest: { ...prev.manifest, kind: "package" },
      nodes: [...prev.nodes, nextNode],
    }));
    setActiveNodeIdx(bundle.nodes.length);
  };

  const removeNodeAt = (idx: number) => {
    if (bundle.nodes.length <= 1) return;
    setBundle((prev) => ({
      ...prev,
      nodes: prev.nodes.filter((_, i) => i !== idx),
    }));
    setActiveNodeIdx((cur) => (cur >= idx && cur > 0 ? cur - 1 : cur));
  };

  const switchNodeImpl = (impl: "http_template" | "python_handler") => {
    updateActiveNode((nd) => {
      if (nd.implementation === "composite") return nd;
      return {
        ...nd,
        implementation: impl,
        httpTemplate: impl === "http_template" ? (nd.httpTemplate ?? defaultHttpTemplate()) : nd.httpTemplate,
        pythonHandler:
          impl === "python_handler"
            ? (nd.pythonHandler ?? { code: getDefaultPythonCode(), entryFunction: "run", testFunction: "test_config" })
            : nd.pythonHandler,
        outputs:
          impl === "python_handler" && !nd.outputs.length
            ? [{ name: "result", type: "any", required: false, description: t("处理结果") }]
            : nd.outputs,
      };
    });
    if (impl === "python_handler") {
      updateManifest({
        permissions: Array.from(new Set([...(bundle.manifest.permissions ?? [])])),
      });
    } else if (!bundle.manifest.permissions.includes("network")) {
      updateManifest({ permissions: [...bundle.manifest.permissions, "network"] });
    }
  };

  const materializeBundle = (): NodeBundleV2 => {
    const cloned: NodeBundleV2 = structuredClone(bundle);
    if (!NODE_ID_RE.test(cloned.manifest.id.trim())) {
      throw new Error(t("包 ID 格式需为 custom.<命名空间>.<名称>（小写字母/数字/下划线），例如 custom.local.my_api"));
    }
    if (!VERSION_RE.test(cloned.manifest.version.trim())) {
      throw new Error(t("版本号需为 x.y.z 语义化格式，例如 1.0.0"));
    }
    cloned.manifest.id = cloned.manifest.id.trim();
    cloned.manifest.version = cloned.manifest.version.trim();
    cloned.manifest.name = cloned.manifest.name.trim() || cloned.nodes[0]?.label || t("自定义节点");
    cloned.manifest.kind = cloned.nodes.length > 1 ? "package" : cloned.manifest.kind;

    for (const nd of cloned.nodes) {
      if (!NODE_ID_RE.test(nd.id.trim())) {
        throw new Error(t("节点「{name}」的 ID 格式无效：需形如 custom.local.xxx", { name: nd.label }));
      }
      if (!KEY_RE.test(nd.slug.trim())) {
        throw new Error(t("节点「{name}」的 slug「{slug}」只能包含字母、数字和下划线。", { name: nd.label, slug: nd.slug }));
      }
      if (nd.implementation === "http_template" && nd.httpTemplate) {
        const draft = bodyJsonDrafts[nd.id];
        if (nd.httpTemplate.bodyMode === "json" && draft !== undefined) {
          const trimmed = draft.trim();
          if (!trimmed) nd.httpTemplate.bodyJson = null;
          else {
            try {
              nd.httpTemplate.bodyJson = JSON.parse(trimmed);
            } catch {
              nd.httpTemplate.bodyJson = trimmed;
            }
          }
        }
      }
    }
    return cloned;
  };

  const goToStep = (nextStep: 0 | 1 | 2 | 3) => {
    setErrorMsg("");
    if (nextStep === 3) {
      const target = bundle.nodes.find((n) => n.id === testNodeId) ?? bundle.nodes[0];
      if (target && target.id !== testNodeId) setTestNodeId(target.id);
      if (!testInputText.trim() || testInputText.trim() === "{}") {
        setTestInputText(seedInputsJson(target));
      }
      if (bundle.manifest.packageConfigSchema && (testConfigText.trim() === "{}" || !testConfigText.trim())) {
        setTestConfigText(seedConfigJson(bundle.manifest.packageConfigSchema));
      }
    }
    setStep(nextStep);
  };

  const handleSandboxTest = async () => {
    setBusy(true);
    setErrorMsg("");
    setTestResult(null);
    try {
      const built = materializeBundle();
      const target = built.nodes.find((n) => n.id === (effectiveTestNode?.id ?? built.nodes[0].id)) ?? built.nodes[0];
      const parsedInputs = testInputText.trim() ? JSON.parse(testInputText) : {};
      if (!parsedInputs || typeof parsedInputs !== "object" || Array.isArray(parsedInputs)) {
        throw new Error(t("测试输入必须是一个 JSON 对象。"));
      }
      let parsedCfg: Record<string, any> | null = null;
      if (built.manifest.packageConfigSchema || target.configSchema) {
        parsedCfg = testConfigText.trim() ? JSON.parse(testConfigText) : {};
        if (!parsedCfg || typeof parsedCfg !== "object" || Array.isArray(parsedCfg)) {
          throw new Error(t("临时测试配置值必须是一个 JSON 对象。"));
        }
      }
      const res = await testCustomBundleV2({
        bundle: built,
        nodeId: target.id,
        inputs: parsedInputs,
        configValues: parsedCfg,
      });
      setTestResult(res);
    } catch (err) {
      setErrorMsg(err instanceof Error ? translateRuntimeMessage(err.message) : t("沙箱试跑失败。"));
    } finally {
      setBusy(false);
    }
  };

  const handleExportGfn = async () => {
    setBusy(true);
    setErrorMsg("");
    try {
      const built = materializeBundle();
      const blob = await exportCustomBundleV2(built);
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `${built.manifest.id}@${built.manifest.version}.gfn`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (err) {
      setErrorMsg(err instanceof Error ? translateRuntimeMessage(err.message) : t("导出 .gfn 失败。"));
    } finally {
      setBusy(false);
    }
  };

  const handleInstall = async () => {
    setBusy(true);
    setErrorMsg("");
    try {
      const built = materializeBundle();
      const allowOverwrite = Boolean(isEditing && built.manifest.version === initialVersion && overwriteSameVersion);
      const res = await installCustomBundleV2(built, allowOverwrite);
      onInstalled({
        packageId: res.packageId,
        version: res.version,
        nodeTypes: res.nodeTypes,
        bundle: built,
      });
    } catch (err) {
      setErrorMsg(err instanceof Error ? translateRuntimeMessage(err.message) : t("安装失败"));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      visible
      alignCenter
      footer={null}
      closable={false}
      maskClosable={!busy}
      unmountOnExit
      className="workbench-modal custom-wizard-modal"
      onCancel={() => { if (!busy) onClose(); }}
    >
      <div className="cnw-shell">
        <header className="cnw-header">
          <div className="cnw-title-wrap">
            <span className="node-symbol"><Sparkles size={16} /></span>
            <div>
              <h2>{isEditing ? t("编辑自定义节点包 · {name}", { name: bundle.manifest.name }) : t("创建自定义节点 / 节点包")}</h2>
              <p>{t("生成标准")} <code>.gfn v2</code> {t("本地包，支持共享配置、安全加密密钥与沙箱试跑。")}</p>
            </div>
          </div>
          <StudioButton type="button" className="studio-icon-button" aria-label={t("关闭创建向导")} onClick={() => { if (!busy) onClose(); }}>
            <X size={16} />
          </StudioButton>
        </header>

        <nav className="cnw-stepper" aria-label={t("创建步骤")}>
          {WIZARD_STEP_KEYS.map((label, idx) => (
            <button
              key={label}
              type="button"
              className="cnw-step-tab"
              data-active={step === idx}
              data-done={step > idx}
              onClick={() => goToStep(idx as 0 | 1 | 2 | 3)}
            >
              <span>{t(label)}</span>
            </button>
          ))}
        </nav>

        <div className="cnw-body">
          {errorMsg && (
            <div className="nm-banner is-error mb-3" role="alert">
              <AlertCircle size={14} /><span>{errorMsg}</span>
            </div>
          )}

          {/* STEP 1: Metadata & Templates */}
          {step === 0 && (
            <div className="cnw-panel">
              {!isEditing && (
                <section className="cnw-section">
                  <h3>{t("从模板快速开始")}</h3>
                  <div className="cnw-templates">
                    <button
                      type="button"
                      className="cnw-template-card"
                      data-active={starter === "http_single"}
                      onClick={() => handleSelectStarter("http_single")}
                    >
                      <Send size={17} />
                      <strong>{t("HTTP API 模板节点")}</strong>
                      <span>{t("零代码封装 REST / OCR / Webhook 接口与 JMESPath 提取")}</span>
                    </button>
                    <button
                      type="button"
                      className="cnw-template-card"
                      data-active={starter === "python_single"}
                      onClick={() => handleSelectStarter("python_single")}
                    >
                      <Code2 size={17} />
                      <strong>{t("Python 脚本节点")}</strong>
                      <span>{t("编写 async def run(ctx) 与可选连通性 test_config")}</span>
                    </button>
                    <button
                      type="button"
                      className="cnw-template-card"
                      data-active={starter === "package_suite"}
                      onClick={() => handleSelectStarter("package_suite")}
                    >
                      <Blocks size={17} />
                      <strong>{t("多节点工具包（含共享配置）")}</strong>
                      <span>{t("打包多个关联节点，统一共享 BaseURL 与加密 API Key")}</span>
                    </button>
                  </div>
                </section>
              )}

              <section className="cnw-section">
                <div className="cnw-grid-2">
                  <div className="cnw-field">
                    <label>{t("形态选择")}</label>
                    <div className="cnw-pill-group">
                      <StudioButton
                        type="button"
                        className="studio-button"
                        data-active={bundle.manifest.kind === "single"}
                        disabled={bundle.nodes.length > 1}
                        onClick={() => updateManifest({ kind: "single" })}
                      >
                        {t("单节点（1 个能力）")}
                      </StudioButton>
                      <StudioButton
                        type="button"
                        className="studio-button"
                        data-active={bundle.manifest.kind === "package"}
                        onClick={() => updateManifest({ kind: "package" })}
                      >
                        {t("节点包（可含多个节点）")}
                      </StudioButton>
                    </div>
                  </div>
                  <div className="cnw-field">
                    <label>{t("显示名称 *")}</label>
                    <Input
                      size="small"
                      value={bundle.manifest.name}
                      onChange={(name) => updateManifest({ name })}
                      placeholder={t("例如：内部 CRM 工具集")}
                    />
                  </div>
                  <div className="cnw-field">
                    <label>{t("唯一包 ID *（须以 custom. 开头）")}</label>
                    <Input
                      size="small"
                      value={bundle.manifest.id}
                      readOnly={isEditing}
                      onChange={handleManifestIdChange}
                      placeholder="custom.local.my_service"
                    />
                    {!NODE_ID_RE.test(bundle.manifest.id.trim()) && (
                      <small className="cnw-hint-warn">{t("格式示例：custom.local.my_tool（仅小写字母/数字/下划线）")}</small>
                    )}
                  </div>
                  <div className="cnw-grid-2-tight">
                    <div className="cnw-field">
                      <label>{t("版本号 *")}</label>
                      <Input
                        size="small"
                        value={bundle.manifest.version}
                        onChange={(version) => updateManifest({ version })}
                        placeholder="1.0.0"
                      />
                    </div>
                    <div className="cnw-field">
                      <label>{t("作者")}</label>
                      <Input
                        size="small"
                        value={bundle.manifest.author}
                        onChange={(author) => updateManifest({ author })}
                        placeholder={t("本地自定义")}
                      />
                    </div>
                  </div>
                </div>

                <div className="cnw-field">
                  <label>{t("功能说明")}</label>
                  <Input.TextArea
                    rows={2}
                    value={bundle.manifest.description}
                    onChange={(description) => updateManifest({ description })}
                    placeholder={t("简介此节点或节点包的用途及适用场景")}
                  />
                </div>

                <div className="cnw-grid-2">
                  <div className="cnw-field">
                    <label>{t("卡片图标与主题色")}</label>
                    <div className="cnw-style-row">
                      <div className="cnw-icon-choices">
                        {PACKAGE_ICON_CHOICES.map(({ key, Icon, label }) => (
                          <button
                            key={key}
                            type="button"
                            className="cnw-icon-choice"
                            title={t(label)}
                            data-active={bundle.manifest.icon === key}
                            onClick={() => updateManifest({ icon: key })}
                          >
                            <Icon size={15} />
                          </button>
                        ))}
                      </div>
                      <div className="cnw-color-choices">
                        {THEME_COLORS.map((color) => (
                          <button
                            key={color}
                            type="button"
                            className="cnw-color-dot"
                            aria-label={t("颜色 {color}", { color })}
                            data-active={bundle.manifest.themeColor === color}
                            style={{ backgroundColor: color }}
                            onClick={() => updateManifest({ themeColor: color })}
                          />
                        ))}
                      </div>
                    </div>
                  </div>

                  <div className="cnw-field">
                    <label>{t("运行时权限声明")}</label>
                    <div className="cnw-perm-list">
                      {PERMISSION_CHOICES.map((p) => (
                        <Checkbox
                          key={p.key}
                          checked={(bundle.manifest.permissions ?? []).includes(p.key)}
                          onChange={() => togglePermission(p.key)}
                        >
                          <span title={t(p.desc)}>{t(p.label)}</span>
                        </Checkbox>
                      ))}
                    </div>
                  </div>
                </div>
              </section>
            </div>
          )}

          {/* STEP 2: Package-level Shared Config */}
          {step === 1 && (
            <div className="cnw-panel">
              <div className="cnw-toggle-banner">
                <div>
                  <strong>{t("需要配置参数（共享连接 Profile）")}</strong>
                  <p>{t("开启后，用户须先在节点管理器填写配置方案并启用后才能编排使用；密文字段本机加密保存。")}</p>
                </div>
                <Switch checked={hasSharedConfig} onChange={toggleSharedConfig} />
              </div>

              {!hasSharedConfig ? (
                <div className="cnw-empty-box">
                  <CheckCircle2 size={22} />
                  <strong>{t("免配置即用")}</strong>
                  <p>{t("当前未配置共享参数；安装后节点包将直接处于「可用」状态。如需连接 URL、Token 或 API Key，可在上方打开开关。")}</p>
                </div>
              ) : activeConfigSchema && (
                <div className="cnw-config-editor">
                  <div className="cnw-grid-2">
                    <div className="cnw-field">
                      <label>{t("配置面板标题 *")}</label>
                      <Input
                        size="small"
                        value={activeConfigSchema.title}
                        onChange={(title) => updateConfigSchema({ title })}
                      />
                    </div>
                    <div className="cnw-field">
                      <label>{t("常用字段快捷追加")}</label>
                      <div className="cnw-preset-btns">
                        <StudioButton type="button" className="studio-button" onClick={() => addConfigField({
                          key: "baseUrl", label: t("服务 Base URL"), kind: "string", required: true, default: "", placeholder: "https://api.example.com",
                        })}>
                          + Base URL
                        </StudioButton>
                        <StudioButton type="button" className="studio-button" onClick={() => addConfigField({
                          key: "apiKey", label: t("API Key（加密）"), kind: "secret", required: true, default: "", placeholder: "sk-...",
                        })}>
                          {t("+ 加密 API Key")}
                        </StudioButton>
                        <StudioButton type="button" className="studio-button" onClick={() => addConfigField({
                          key: "defaultHeaders", label: t("默认请求头"), kind: "kv", required: false, default: [], placeholder: "",
                        })}>
                          {t("+ 默认 Header")}
                        </StudioButton>
                      </div>
                    </div>
                  </div>

                  <div className="cnw-field">
                    <label>{t("配置引导说明")}</label>
                    <Input
                      size="small"
                      value={activeConfigSchema.description}
                      onChange={(description) => updateConfigSchema({ description })}
                    />
                  </div>

                  <section className="cnw-section">
                    <div className="cnw-section-head">
                      <h3>{t("配置字段清单 ({count})", { count: activeConfigSchema.fields.length })}</h3>
                      <StudioButton type="button" className="studio-button" onClick={() => addConfigField()}>
                        <Plus size={13} /><span>{t("添加配置字段")}</span>
                      </StudioButton>
                    </div>
                    <div className="cnw-rows">
                      {activeConfigSchema.fields.map((field, idx) => (
                        <div key={idx} className="cnw-row-card">
                          <Input
                            size="small"
                            value={field.key}
                            placeholder={t("字段 Key（如 apiKey）")}
                            onChange={(key) => updateConfigField(idx, { key })}
                          />
                          <Input
                            size="small"
                            value={field.label}
                            placeholder={t("显示名称")}
                            onChange={(label) => updateConfigField(idx, { label })}
                          />
                          <Select
                            size="small"
                            value={field.kind}
                            onChange={(kind) => updateConfigField(idx, { kind: kind as ConfigFieldSpec["kind"] })}
                            options={CONFIG_FIELD_KIND_OPTIONS.map((opt) => ({ label: t(opt.label), value: opt.value }))}
                          />
                          <Input
                            size="small"
                            value={field.placeholder ?? ""}
                            placeholder={t("输入占位提示")}
                            onChange={(placeholder) => updateConfigField(idx, { placeholder })}
                          />
                          <Checkbox
                            checked={Boolean(field.required)}
                            onChange={(required) => updateConfigField(idx, { required })}
                          >
                            {t("必填")}
                          </Checkbox>
                          <StudioButton type="button" className="studio-icon-button" aria-label={t("删除配置字段")} onClick={() => removeConfigField(idx)}>
                            <Trash2 size={13} />
                          </StudioButton>
                        </div>
                      ))}
                    </div>
                  </section>

                  <section className="cnw-section">
                    <div className="cnw-section-head">
                      <h3>{t("连通性测试探针（HTTP）")}</h3>
                      <Switch
                        size="small"
                        checked={Boolean(activeConfigSchema.testable)}
                        onChange={(testable) => updateConfigSchema({
                          testable,
                          testProbe: testable ? (activeConfigSchema.testProbe ?? { method: "GET", path: "/", headers: [], expectedStatusMax: 399 }) : null,
                        })}
                      />
                    </div>
                    {activeConfigSchema.testable && (
                      <div className="cnw-grid-3">
                        <Select
                          size="small"
                          value={activeConfigSchema.testProbe?.method ?? "GET"}
                          onChange={(method) => updateConfigSchema({
                            testProbe: {
                              method: method as "GET" | "HEAD" | "OPTIONS" | "POST",
                              path: activeConfigSchema.testProbe?.path ?? "/",
                              headers: activeConfigSchema.testProbe?.headers ?? [],
                              expectedStatusMax: activeConfigSchema.testProbe?.expectedStatusMax ?? 399,
                            },
                          })}
                          options={["GET", "HEAD", "OPTIONS", "POST"].map((m) => ({ label: m, value: m }))}
                        />
                        <Input
                          size="small"
                          value={activeConfigSchema.testProbe?.path ?? "/"}
                          placeholder={t("探针路径或完整 URL，例如 /health")}
                          onChange={(path) => updateConfigSchema({
                            testProbe: {
                              method: activeConfigSchema.testProbe?.method ?? "GET",
                              path,
                              headers: activeConfigSchema.testProbe?.headers ?? [],
                              expectedStatusMax: activeConfigSchema.testProbe?.expectedStatusMax ?? 399,
                            },
                          })}
                        />
                        <InputNumber
                          size="small"
                          prefix={t("成功上限 HTTP <=")}
                          value={activeConfigSchema.testProbe?.expectedStatusMax ?? 399}
                          min={200}
                          max={599}
                          onChange={(val) => updateConfigSchema({
                            testProbe: {
                              method: activeConfigSchema.testProbe?.method ?? "GET",
                              path: activeConfigSchema.testProbe?.path ?? "/",
                              headers: activeConfigSchema.testProbe?.headers ?? [],
                              expectedStatusMax: Number(val ?? 399),
                            },
                          })}
                        />
                      </div>
                    )}
                  </section>
                </div>
              )}
            </div>
          )}

          {/* STEP 3: Node Definitions */}
          {step === 2 && activeNode && (
            <div className="cnw-nodes-layout">
              <aside className="cnw-nodes-list" aria-label={t("包内节点列表")}>
                <div className="cnw-nodes-list-head">
                  <span>{t("包内节点 ({count})", { count: bundle.nodes.length })}</span>
                  {bundle.manifest.kind === "package" || bundle.nodes.length >= 1 ? (
                    <StudioButton type="button" className="studio-button" onClick={addNewNodeToBundle}>
                      <Plus size={12} /><span>{t("添加")}</span>
                    </StudioButton>
                  ) : null}
                </div>
                {bundle.nodes.map((nd, idx) => (
                  <div
                    key={nd.id + idx}
                    className="cnw-node-item"
                    data-active={idx === activeNodeIdx}
                    onClick={() => setActiveNodeIdx(idx)}
                  >
                    <div className="min-w-0 flex-1">
                      <strong>{nd.label || nd.slug}</strong>
                      <code>{nd.implementation} · {nd.slug}</code>
                    </div>
                    {bundle.nodes.length > 1 && (
                      <StudioButton
                        type="button"
                        className="studio-icon-button"
                        aria-label={t("移除节点 {name}", { name: nd.label })}
                        onClick={(e) => {
                          e.stopPropagation();
                          removeNodeAt(idx);
                        }}
                      >
                        <Trash2 size={12} />
                      </StudioButton>
                    )}
                  </div>
                ))}
              </aside>

              <div className="cnw-node-editor">
                <div className="cnw-grid-2">
                  <div className="cnw-field">
                    <label>{t("节点显示名称 *")}</label>
                    <Input
                      size="small"
                      value={activeNode.label}
                      onChange={(label) => updateActiveNode((nd) => ({ ...nd, label }))}
                    />
                  </div>
                  <div className="cnw-field">
                    <label>{t("节点 ID *")}</label>
                    <Input
                      size="small"
                      value={activeNode.id}
                      onChange={(id) => updateActiveNode((nd) => ({ ...nd, id }))}
                      placeholder="custom.local.xxx"
                    />
                  </div>
                  <div className="cnw-field">
                    <label>{t("变量前缀 slug *")}</label>
                    <Input
                      size="small"
                      value={activeNode.slug}
                      onChange={(slug) => updateActiveNode((nd) => ({ ...nd, slug }))}
                      placeholder="my_step"
                    />
                  </div>
                  <div className="cnw-field">
                    <label>{t("所属编排分类")}</label>
                    <Select
                      size="small"
                      value={activeNode.category}
                      onChange={(category) => updateActiveNode((nd) => ({ ...nd, category: String(category) }))}
                      options={NODE_CATALOG.categories.map((c) => ({ label: localizeCategory(c, locale).label, value: c.key }))}
                    />
                  </div>
                </div>

                <div className="cnw-field">
                  <label>{t("节点描述（供画布提示与 Agent 理解）")}</label>
                  <Input
                    size="small"
                    value={activeNode.description}
                    onChange={(description) => updateActiveNode((nd) => ({ ...nd, description }))}
                  />
                </div>

                <div className="cnw-impl-bar">
                  <div className="cnw-pill-group">
                    <StudioButton
                      type="button"
                      className="studio-button"
                      disabled={activeNode.implementation === "composite"}
                      data-active={activeNode.implementation === "http_template"}
                      onClick={() => switchNodeImpl("http_template")}
                    >
                      <Send size={13} /><span>{t("HTTP API 模板")}</span>
                    </StudioButton>
                    <StudioButton
                      type="button"
                      className="studio-button"
                      disabled={activeNode.implementation === "composite"}
                      data-active={activeNode.implementation === "python_handler"}
                      onClick={() => switchNodeImpl("python_handler")}
                    >
                      <Code2 size={13} /><span>{t("Python 脚本")}</span>
                    </StudioButton>
                    {activeNode.implementation === "composite" && (
                      <StudioButton type="button" className="studio-button" data-active>
                        <span>{t("子图封装")}</span>
                      </StudioButton>
                    )}
                  </div>
                  <Checkbox
                    checked={activeNode.requiresPage}
                    onChange={(requiresPage) => updateActiveNode((nd) => ({ ...nd, requiresPage }))}
                  >
                    {t("运行前需要已打开浏览器页面")}
                  </Checkbox>
                </div>

                {/* Node Input Parameters */}
                <section className="cnw-section">
                  <div className="cnw-section-head">
                    <h3>{t("输入参数 ({count})", { count: activeNode.params.length })}</h3>
                    <StudioButton
                      type="button"
                      className="studio-button"
                      onClick={() => updateActiveNode((nd) => ({
                        ...nd,
                        params: [
                          ...nd.params,
                          {
                            key: `param_${nd.params.length + 1}`,
                            label: t("参数 {index}", { index: nd.params.length + 1 }),
                            kind: "string",
                            required: false,
                            default: "",
                            placeholder: "",
                          },
                        ],
                      }))}
                    >
                      <Plus size={12} /><span>{t("添加入参")}</span>
                    </StudioButton>
                  </div>
                  <div className="cnw-rows">
                    {activeNode.params.map((p, idx) => (
                      <div key={idx} className="cnw-row-card">
                        <Input
                          size="small"
                          value={p.key}
                          placeholder={t("参数 Key")}
                          onChange={(key) => updateActiveNode((nd) => ({
                            ...nd,
                            params: nd.params.map((it, i) => (i === idx ? { ...it, key } : it)),
                          }))}
                        />
                        <Input
                          size="small"
                          value={p.label}
                          placeholder={t("显示名称")}
                          onChange={(label) => updateActiveNode((nd) => ({
                            ...nd,
                            params: nd.params.map((it, i) => (i === idx ? { ...it, label } : it)),
                          }))}
                        />
                        <Select
                          size="small"
                          value={p.kind}
                          onChange={(kind) => updateActiveNode((nd) => ({
                            ...nd,
                            params: nd.params.map((it, i) => (i === idx ? { ...it, kind: kind as ParameterV2["kind"] } : it)),
                          }))}
                          options={PARAM_KIND_OPTIONS.map((opt) => ({ label: t(opt.label), value: opt.value }))}
                        />
                        <Input
                          size="small"
                          value={p.default == null ? "" : typeof p.default === "string" ? p.default : JSON.stringify(p.default)}
                          placeholder={t("默认值")}
                          onChange={(val) => updateActiveNode((nd) => ({
                            ...nd,
                            params: nd.params.map((it, i) => (i === idx ? { ...it, default: val } : it)),
                          }))}
                        />
                        <Checkbox
                          checked={p.required}
                          onChange={(required) => updateActiveNode((nd) => ({
                            ...nd,
                            params: nd.params.map((it, i) => (i === idx ? { ...it, required } : it)),
                          }))}
                        >
                          {t("必填")}
                        </Checkbox>
                        <StudioButton
                          type="button"
                          className="studio-icon-button"
                          aria-label={t("删除入参")}
                          onClick={() => updateActiveNode((nd) => ({
                            ...nd,
                            params: nd.params.filter((_, i) => i !== idx),
                          }))}
                        >
                          <Trash2 size={13} />
                        </StudioButton>
                      </div>
                    ))}
                  </div>
                </section>

                {/* Implementation Panel: HTTP Template */}
                {activeNode.implementation === "http_template" && activeNode.httpTemplate && (() => {
                  const tpl = activeNode.httpTemplate;
                  const setTpl = (patch: Partial<HttpTemplateSpecV2>) =>
                    updateActiveNode((nd) => ({ ...nd, httpTemplate: { ...(nd.httpTemplate ?? defaultHttpTemplate()), ...patch } }));
                  return (
                    <section className="cnw-section">
                      <h3>{t("HTTP 请求模板与字段映射")}</h3>
                      <p className="cnw-mini-note">
                        {t("支持使用")} <code>{`{{$input.${t("参数名")}}}`}</code> {t("引用入参，")}<code>{`{{$config.${t("配置键")}}}`}</code> {t("引用共享配置。")}
                      </p>
                      <div className="cnw-http-url-row">
                        <Select
                          size="small"
                          value={tpl.method}
                          onChange={(m) => setTpl({ method: m as HttpTemplateSpecV2["method"] })}
                          options={["GET", "POST", "PUT", "PATCH", "DELETE"].map((m) => ({ label: m, value: m }))}
                        />
                        <Input
                          size="small"
                          value={tpl.url}
                          onChange={(url) => setTpl({ url })}
                          placeholder={`https://api.example.com/v1/query ${t("或")} {{$config.baseUrl}}/search`}
                        />
                        <Select
                          size="small"
                          value={tpl.responseFormat}
                          onChange={(fmt) => setTpl({ responseFormat: fmt as "json" | "text" })}
                          options={RESPONSE_FORMAT_OPTIONS.map((opt) => ({ label: t(opt.label), value: opt.value }))}
                        />
                      </div>

                      <div className="cnw-grid-3">
                        <div className="cnw-field">
                          <label>{t("请求鉴权方式")}</label>
                          <Select
                            size="small"
                            value={tpl.auth.type}
                            onChange={(type) => setTpl({ auth: { ...tpl.auth, type: type as HttpTemplateSpecV2["auth"]["type"] } })}
                            options={HTTP_AUTH_TYPE_OPTIONS.map((opt) => ({ label: t(opt.label), value: opt.value }))}
                          />
                        </div>
                        {(tpl.auth.type === "bearer" || tpl.auth.type === "header") && (
                          <div className="cnw-field">
                            <label>{t("Token / Key 表达式")}</label>
                            <Input
                              size="small"
                              value={tpl.auth.tokenExpr}
                              onChange={(tokenExpr) => setTpl({ auth: { ...tpl.auth, tokenExpr } })}
                              placeholder="{{$config.apiKey}}"
                            />
                          </div>
                        )}
                        {tpl.auth.type === "header" && (
                          <div className="cnw-field">
                            <label>{t("Header 名称")}</label>
                            <Input
                              size="small"
                              value={tpl.auth.headerName}
                              onChange={(headerName) => setTpl({ auth: { ...tpl.auth, headerName } })}
                            />
                          </div>
                        )}
                      </div>

                      {/* Query Parameters */}
                      <div className="cnw-subblock">
                        <div className="cnw-section-head">
                          <span>{t("Query 参数 ({count})", { count: tpl.query.length })}</span>
                          <StudioButton type="button" className="studio-button" onClick={() => setTpl({ query: [...tpl.query, { key: "", value: "" }] })}>
                            <Plus size={12} /><span>{t("添加 Query")}</span>
                          </StudioButton>
                        </div>
                        {tpl.query.map((q, idx) => (
                          <div key={idx} className="cnw-kv-row">
                            <Input size="small" value={q.key} placeholder={t("参数名")} onChange={(key) => setTpl({ query: tpl.query.map((it, i) => (i === idx ? { ...it, key } : it)) })} />
                            <Input size="small" value={q.value} placeholder={`${t("值")} / {{$input.xxx}}`} onChange={(value) => setTpl({ query: tpl.query.map((it, i) => (i === idx ? { ...it, value } : it)) })} />
                            <StudioButton type="button" className="studio-icon-button" aria-label={t("删除 Query 参数")} onClick={() => setTpl({ query: tpl.query.filter((_, i) => i !== idx) })}>
                              <Trash2 size={13} />
                            </StudioButton>
                          </div>
                        ))}
                      </div>

                      {/* Request Body */}
                      {tpl.method !== "GET" && (
                        <div className="cnw-subblock">
                          <div className="cnw-section-head">
                            <span>{t("请求体类型")}</span>
                            <Select
                              size="small"
                              value={tpl.bodyMode}
                              onChange={(bm) => setTpl({ bodyMode: bm as HttpTemplateSpecV2["bodyMode"] })}
                              options={BODY_MODE_OPTIONS.map((opt) => ({ label: t(opt.label), value: opt.value }))}
                            />
                          </div>
                          {tpl.bodyMode === "json" && (
                            <textarea
                              rows={3}
                              className="nm-textarea font-mono"
                              value={bodyJsonDrafts[activeNode.id] ?? (tpl.bodyJson == null ? "{}" : typeof tpl.bodyJson === "string" ? tpl.bodyJson : JSON.stringify(tpl.bodyJson, null, 2))}
                              onChange={(e) => setBodyJsonDrafts((prev) => ({ ...prev, [activeNode.id]: e.target.value }))}
                              placeholder='{"query": "{{$input.query}}"}'
                            />
                          )}
                          {tpl.bodyMode === "text" && (
                            <textarea
                              rows={3}
                              className="nm-textarea font-mono"
                              value={tpl.bodyText}
                              onChange={(e) => setTpl({ bodyText: e.target.value })}
                            />
                          )}
                        </div>
                      )}

                      {/* JMESPath Output Mappings */}
                      <div className="cnw-subblock">
                        <div className="cnw-section-head">
                          <span>{t("出参字段映射 (JMESPath) ({count})", { count: tpl.outputMappings.length })}</span>
                          <StudioButton
                            type="button"
                            className="studio-button"
                            onClick={() => setTpl({
                              outputMappings: [
                                ...tpl.outputMappings,
                                { name: `field_${tpl.outputMappings.length + 1}`, type: "any", expression: "", required: false, description: "" },
                              ],
                            })}
                          >
                            <Plus size={12} /><span>{t("添加出参")}</span>
                          </StudioButton>
                        </div>
                        {tpl.outputMappings.map((om, idx) => (
                          <div key={idx} className="cnw-row-card">
                            <Input
                              size="small"
                              value={om.name}
                              placeholder={t("输出字段名")}
                              onChange={(name) => setTpl({ outputMappings: tpl.outputMappings.map((it, i) => (i === idx ? { ...it, name } : it)) })}
                            />
                            <Input
                              size="small"
                              value={om.expression}
                              placeholder={t("JMESPath，如 data.items 或 $response.status")}
                              onChange={(expression) => setTpl({ outputMappings: tpl.outputMappings.map((it, i) => (i === idx ? { ...it, expression } : it)) })}
                            />
                            <Select
                              size="small"
                              value={om.type}
                              onChange={(type) => setTpl({ outputMappings: tpl.outputMappings.map((it, i) => (i === idx ? { ...it, type: type as PrimitiveType } : it)) })}
                              options={[
                                { label: "any", value: "any" },
                                { label: "string", value: "string" },
                                { label: "number", value: "number" },
                                { label: "boolean", value: "boolean" },
                                { label: "array", value: "array" },
                                { label: "object", value: "object" },
                              ]}
                            />
                            <Checkbox
                              checked={om.required}
                              onChange={(required) => setTpl({ outputMappings: tpl.outputMappings.map((it, i) => (i === idx ? { ...it, required } : it)) })}
                            >
                              {t("必填")}
                            </Checkbox>
                            <StudioButton
                              type="button"
                              className="studio-icon-button"
                              aria-label={t("删除出参映射")}
                              onClick={() => setTpl({ outputMappings: tpl.outputMappings.filter((_, i) => i !== idx) })}
                            >
                              <Trash2 size={13} />
                            </StudioButton>
                          </div>
                        ))}
                      </div>
                    </section>
                  );
                })()}

                {/* Implementation Panel: Python Handler */}
                {activeNode.implementation === "python_handler" && activeNode.pythonHandler && (() => {
                  const py = activeNode.pythonHandler;
                  return (
                    <section className="cnw-section">
                      <h3>{t("Python 执行代码")}</h3>
                      <div className="cnw-grid-2">
                        <div className="cnw-field">
                          <label>{t("执行入口函数名")}</label>
                          <Input
                            size="small"
                            value={py.entryFunction}
                            onChange={(entryFunction) => updateActiveNode((nd) => ({ ...nd, pythonHandler: { ...py, entryFunction } }))}
                          />
                        </div>
                        <div className="cnw-field">
                          <label>{t("连接测试函数名（可选）")}</label>
                          <Input
                            size="small"
                            value={py.testFunction}
                            onChange={(testFunction) => updateActiveNode((nd) => ({ ...nd, pythonHandler: { ...py, testFunction } }))}
                          />
                        </div>
                      </div>
                      <textarea
                        rows={11}
                        className="nm-textarea cnw-code-editor font-mono"
                        value={py.code}
                        onChange={(e) => updateActiveNode((nd) => ({ ...nd, pythonHandler: { ...py, code: e.target.value } }))}
                      />
                      <div className="cnw-subblock">
                        <div className="cnw-section-head">
                          <span>{t("返回字段契约 ({count})", { count: activeNode.outputs.length })}</span>
                          <StudioButton
                            type="button"
                            className="studio-button"
                            onClick={() => updateActiveNode((nd) => ({
                              ...nd,
                              outputs: [...nd.outputs, { name: `out_${nd.outputs.length + 1}`, type: "any", required: false }],
                            }))}
                          >
                            <Plus size={12} /><span>{t("添加出参")}</span>
                          </StudioButton>
                        </div>
                        {activeNode.outputs.map((outField, idx) => (
                          <div key={idx} className="cnw-row-card">
                            <Input
                              size="small"
                              value={outField.name}
                              placeholder={t("字段名")}
                              onChange={(name) => updateActiveNode((nd) => ({
                                ...nd,
                                outputs: nd.outputs.map((it, i) => (i === idx ? { ...it, name } : it)),
                              }))}
                            />
                            <Select
                              size="small"
                              value={outField.type}
                              onChange={(type) => updateActiveNode((nd) => ({
                                ...nd,
                                outputs: nd.outputs.map((it, i) => (i === idx ? { ...it, type: type as PrimitiveType } : it)),
                              }))}
                              options={[
                                { label: "any", value: "any" },
                                { label: "string", value: "string" },
                                { label: "number", value: "number" },
                                { label: "boolean", value: "boolean" },
                                { label: "object", value: "object" },
                                { label: "array", value: "array" },
                              ]}
                            />
                            <Checkbox
                              checked={Boolean(outField.required)}
                              onChange={(required) => updateActiveNode((nd) => ({
                                ...nd,
                                outputs: nd.outputs.map((it, i) => (i === idx ? { ...it, required } : it)),
                              }))}
                            >
                              {t("必填")}
                            </Checkbox>
                            <StudioButton
                              type="button"
                              className="studio-icon-button"
                              aria-label={t("删除出参字段")}
                              onClick={() => updateActiveNode((nd) => ({
                                ...nd,
                                outputs: nd.outputs.filter((_, i) => i !== idx),
                              }))}
                            >
                              <Trash2 size={13} />
                            </StudioButton>
                          </div>
                        ))}
                      </div>
                    </section>
                  );
                })()}
              </div>
            </div>
          )}

          {/* STEP 4: Sandbox Trial & Publish */}
          {step === 3 && (
            <div className="cnw-panel">
              <div className="cnw-grid-2">
                <div className="cnw-field">
                  <label>{t("选择试跑节点")}</label>
                  <Select
                    size="small"
                    value={effectiveTestNode?.id}
                    onChange={(id) => {
                      const chosen = bundle.nodes.find((n) => n.id === id);
                      setTestNodeId(String(id));
                      setTestInputText(seedInputsJson(chosen));
                      setTestResult(null);
                    }}
                    options={bundle.nodes.map((n) => ({ label: `${n.label} (${n.slug})`, value: n.id }))}
                  />
                </div>
                <div className="cnw-summary-pills">
                  <span>{t("包标识：")} <code>{bundle.manifest.id}@{bundle.manifest.version}</code></span>
                  <span>{bundle.nodes.length === 1 ? t("共 1 个节点") : t("共 {count} 个节点", { count: bundle.nodes.length })}</span>
                  <span>{t("权限：{perms}", { perms: (bundle.manifest.permissions ?? []).join(", ") || t("无特殊权限") })}</span>
                </div>
              </div>

              {(bundle.manifest.packageConfigSchema || effectiveTestNode?.configSchema) && (
                <div className="cnw-field">
                  <label>{t("临时测试配置值 ($config JSON — 仅用于本次沙箱试跑)")}</label>
                  <textarea
                    rows={4}
                    className="nm-textarea font-mono"
                    value={testConfigText}
                    onChange={(e) => setTestConfigText(e.target.value)}
                  />
                </div>
              )}

              <div className="cnw-field">
                <label>{t("测试输入参数 ($input JSON)")}</label>
                <textarea
                  rows={4}
                  className="nm-textarea font-mono"
                  value={testInputText}
                  onChange={(e) => setTestInputText(e.target.value)}
                />
              </div>

              <div className="cnw-test-bar">
                <StudioButton type="button" className="studio-button primary-button" disabled={busy} onClick={() => void handleSandboxTest()}>
                  {busy ? <Loader2 size={14} className="animate-spin" /> : <Play size={14} />}
                  <span>{t("沙箱试跑")}</span>
                </StudioButton>
                {bundle.nodes.some((n) => n.implementation === "python_handler") ? (
                  <span className="cnw-risk-note"><ShieldAlert size={13} /> {t("包含本地 Python 代码执行，建议先试跑确认结果符合预期。")}</span>
                ) : null}
              </div>

              {testResult && (
                <div className={`cnw-sandbox-result ${testResult.status === "success" ? "is-ok" : "is-fail"}`} role="status">
                  <div className="cnw-sandbox-head">
                    {testResult.status === "success" ? <CheckCircle2 size={15} /> : <XCircle size={15} />}
                    <strong>
                      {testResult.status === "success"
                        ? t("试跑成功（{duration} ms）", { duration: testResult.durationMs })
                        : t("试跑失败（{duration} ms）", { duration: testResult.durationMs })}
                    </strong>
                  </div>
                  {testResult.error && <p className="cnw-sandbox-error">{translateRuntimeMessage(testResult.error)}</p>}
                  {!!testResult.logs?.length && (
                    <pre className="cnw-sandbox-logs">{testResult.logs.join("\n")}</pre>
                  )}
                  {testResult.output !== undefined && testResult.output !== null && (
                    <JsonViewer data={testResult.output} compact defaultExpandDepth={2} maxHeight={260} />
                  )}
                </div>
              )}
            </div>
          )}
        </div>

        <footer className="cnw-footer">
          <div className="cnw-footer-left">
            {step > 0 && (
              <StudioButton type="button" className="studio-button" disabled={busy} onClick={() => goToStep((step - 1) as 0 | 1 | 2)}>
                {t("上一步")}
              </StudioButton>
            )}
          </div>
          <div className="cnw-footer-right">
            {step < 3 ? (
              <StudioButton type="button" className="studio-button primary-button" onClick={() => goToStep((step + 1) as 1 | 2 | 3)}>
                <span>{t("下一步")}</span>
              </StudioButton>
            ) : (
              <>
                {isEditing && bundle.manifest.version === initialVersion && (
                  <Checkbox checked={overwriteSameVersion} onChange={setOverwriteSameVersion}>
                    {t("覆盖更新当前版本 ({version})", { version: initialVersion })}
                  </Checkbox>
                )}
                <StudioButton type="button" className="studio-button" disabled={busy} onClick={() => void handleExportGfn()}>
                  <Download size={14} /><span>{t("导出 .gfn")}</span>
                </StudioButton>
                <StudioButton type="button" className="studio-button primary-button" disabled={busy} onClick={() => void handleInstall()}>
                  {busy ? <Loader2 size={14} className="animate-spin" /> : <PackagePlus size={14} />}
                  <span>{t("安装到本地节点管理器")}</span>
                </StudioButton>
              </>
            )}
          </div>
        </footer>
      </div>
    </Modal>
  );
}
