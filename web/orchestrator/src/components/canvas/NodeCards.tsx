import React, { memo, useRef, useState, type CSSProperties } from "react";
import {
  AlertTriangle,
  Braces,
  CheckCircle2,
  Loader2,
  Plus,
  XCircle,
} from "lucide-react";
import { CATEGORY_MAP, GFlowNode, NODE_SPEC_MAP, nodeDisplayName } from "@/protocol/types";
import { useNodeCatalog } from "@/engine/nodePackages";
import { isAgentEditing, useWorkflowStore } from "@/store/useWorkflowStore";
import { getNodeIcon } from "@/components/nodeVisuals";
import { formatDuration } from "@/engine/formatDuration";
import { StudioButton } from "@/components/ui/StudioButton";
import { DisclosureIndicator } from "@/components/ui/Disclosure";
import { useI18n, t, type AppLocale } from "@/i18n";
import { localizeNodeSpec } from "@/i18n/nodeSpecsI18n";

const NODE_CARD_HEIGHT = 76;
export const NODE_CARD_WIDTH = 240;
const BRANCH_ROW_HEIGHT = 22;
const nodeColors: Record<string, string> = {
  context: "#3263e8", interact: "#245dce", wait: "#a96120",
  extract: "#128077", control: "#6554c8", data: "#7851d3",
  network: "#0284c7", ai_doc: "#7c3aed", storage: "#d97706",
  cloak: "#10b981",
};
export const nodeCardHeight = (branches: number) => branches > 1 ? NODE_CARD_HEIGHT + 8 + BRANCH_ROW_HEIGHT * branches : NODE_CARD_HEIGHT;
export const branchPortY = (index: number) => NODE_CARD_HEIGHT + 4 + BRANCH_ROW_HEIGHT * (index + 0.5);

function variableTag(path: string) {
  return <span className="flow-binding-tag" data-tooltip={path}>
    <Braces size={11} aria-hidden="true" /><code>{path}</code>
  </span>;
}

function templateSummary(text: string): React.ReactNode {
  const tokens = [...text.matchAll(/\{\{\s*(.+?)\s*\}\}|\$\{\s*([^{}]+?)\s*\}/g)];
  if (!tokens.length) return text;
  let end = 0;
  const parts = tokens.map((token) => {
    const preceding = text.slice(end, token.index);
    end = token.index + token[0].length;
    return <React.Fragment key={token.index}>{preceding}{variableTag((token[1] ?? token[2]).trim())}</React.Fragment>;
  });
  return <>{parts}{text.slice(end)}</>;
}

function displayBinding(value: unknown): React.ReactNode {
  if (value == null || value === "") return null;
  if (typeof value !== "object") return templateSummary(String(value));
  const binding = value as { $kind?: unknown; path?: unknown; expr?: unknown; template?: unknown };
  if (binding.$kind === "ref" && typeof binding.path === "string" && binding.path) return variableTag(binding.path);
  if (binding.$kind === "expr" && typeof binding.expr === "string" && binding.expr) return variableTag(binding.expr);
  if (binding.$kind === "template" && typeof binding.template === "string" && binding.template) return templateSummary(binding.template);
  return null;
}

function summarizeNodeConfig(node: GFlowNode, locale: AppLocale): React.ReactNode {
  const cfg = node.config || {};
  if (node.type === "flow.start") {
    if (cfg.browserMode === "none") return t("无浏览器轻量模式");
    const blocked = Array.isArray(cfg.blockResources) && cfg.blockResources.length > 0
      ? ` · ${t("屏蔽 {count} 类资源", { count: cfg.blockResources.length })}`
      : "";
    const fpTag = cfg.fingerprintMode && cfg.fingerprintMode !== "inherit"
      ? ` · ${cfg.fingerprintMode === "random_per_run" ? t("随机指纹") : cfg.fingerprintMode === "profile_persistent" ? t("持久指纹") : t("固定种子")}`
      : "";
    return `${cfg.viewportWidth || 1440}×${cfg.viewportHeight || 900}${blocked}${fpTag}`;
  }
  if (node.type === "page.navigate") {
    if (cfg.action && cfg.action !== "goto") return t("动作: {action}", { action: cfg.action });
    return displayBinding(cfg.url) || t("未填写 URL");
  }
  if (node.type === "extract.structured") {
    const sel = cfg.mode === "list" ? cfg.containerLocator?.selector || t("未设定容器") : t("当前页面单对象");
    const count = Array.isArray(cfg.fields) ? cfg.fields.length : 0;
    return count ? `${sel} · ${t("{count} 个字段", { count })}` : sel;
  }
  if (node.type === "data.transform") {
    if (cfg.operation === "composeObject") {
      const cnt = Array.isArray(cfg.fields) ? cfg.fields.length : 0;
      return t("组装新对象 ({count} 个字段)", { count: cnt });
    }
    if (cfg.operation === "jmespath") return <>JMESPath: {displayBinding(cfg.expression) ?? "*"}</>;
    const target = typeof cfg.stateKey === "string" && !/\{\{|\$\{/.test(cfg.stateKey)
      ? variableTag(`$state.${cfg.stateKey || "items"}`) : displayBinding(cfg.stateKey);
    return <>{displayBinding(cfg.operation) ?? t("未选择操作")} → {target ?? variableTag("$state.items")}</>;
  }
  if (node.type === "output.emit") {
    const src = displayBinding(cfg.source);
    return <>{t("数据集")} · {displayBinding(cfg.datasetName) ?? "default"}{src && <> · {src}</>}</>;
  }
  if (node.type === "code.script") {
    if (cfg.runtime === "purePython") return t("Python 纯脚本 (不启浏览器)");
    return cfg.runtime === "playwrightPython" ? "Python Playwright (async def run)" : "Browser JS (page.evaluate)";
  }
  if (node.type === "page.emulate") {
    return cfg.operation === "media" ? `${cfg.media === "null" ? t("默认媒体") : cfg.media} · ${cfg.colorScheme === "null" ? t("默认配色") : cfg.colorScheme}`
      : <>{displayBinding(cfg.width)} × {displayBinding(cfg.height)} px</>;
  }
  if (node.type === "page.storage") return <>{displayBinding(cfg.storage) ?? "localStorage"} · {displayBinding(cfg.key) ?? t("待填键名")}</>;
  if (node.type === "interact.keyboard") return cfg.operation === "insertText" ? t("插入文本") : displayBinding(cfg.key);
  if (node.type === "interact.pointer") {
    return cfg.operation === "wheel" ? <>{t("滚轮")} {displayBinding(cfg.deltaX)} / {displayBinding(cfg.deltaY)}</>
      : <>{cfg.operation === "move" ? t("移动") : t("点击")} · ({displayBinding(cfg.x)}, {displayBinding(cfg.y)})</>;
  }
  if (node.type === "control.human_checkpoint") {
    return <>{t("人工介入")} · {displayBinding(cfg.title) ?? t("等待操作完成")}</>;
  }
  if (node.type === "data.text_parse") {
    return <>{t("文本解析")} ({cfg.operation || "regexExtract"})</>;
  }
  if (node.type === "data.batch") {
    return <>{t("批量聚合")} · {displayBinding(cfg.items) ?? t("未绑定列表")}</>;
  }
  if (node.type === "net.http_request") {
    return <>{cfg.method || "GET"} {displayBinding(cfg.url) ?? t("未填 URL")}</>;
  }
  if (node.type === "net.proxy") {
    if (cfg.action === "direct") return t("切回本机直连");
    if (cfg.action === "rotate") return `${t("轮换代理")}${cfg.groupName ? ` · ${cfg.groupName}` : ""}`;
    if (cfg.action === "custom") return <>{t("自定义")} · {displayBinding(cfg.proxyUrl) ?? t("未填地址")}</>;
    return cfg.proxyProfileId === "__default__" ? t("切换默认代理") : `${t("切换代理")}${cfg.proxyProfileId ? ` · ${cfg.proxyProfileId}` : ""}`;
  }
  if (node.type === "net.notify") {
    return <>{t("消息推送")} · {displayBinding(cfg.title) ?? t("消息通知")}</>;
  }
  if (node.type === "io.cache") {
    return <>{cfg.operation || "filterNew"} · {displayBinding(cfg.key || cfg.keys) ?? (cfg.namespace || "default")}</>;
  }
  if (node.type === "doc.parse") {
    return <>{t("文档解析")} ({cfg.format || "auto"})</>;
  }
  if (node.type === "ai.llm") {
    return <>{t("大模型")} ({cfg.outputMode || "text"}) · {displayBinding(cfg.prompt) ?? t("未填提示词")}</>;
  }
  if (node.type === "doc.ocr") {
    return <>{t("图像识别")} · {displayBinding(cfg.artifactId || cfg.filePath || cfg.base64Data) ?? t("未绑定图像")}</>;
  }
  if (node.type === "product.extract_and_group") {
    return <>{t("属性抽取归组")} · {displayBinding(cfg.profileId) ?? t("未选方案")}</>;
  }
  if (node.type === "io.file") {
    return <>{t("文件")} ({cfg.operation || "readJson"}) · {displayBinding(cfg.path) ?? t("未填路径")}</>;
  }
  if (node.type === "io.database") {
    return <>{t("数据库")} ({cfg.operation || "query"}) · {displayBinding(cfg.table || cfg.sql) ?? t("未配置")}</>;
  }
  if (node.type === "system.shell") {
    return <>{t("系统命令")} · {displayBinding(cfg.command) ?? t("未填写命令")}</>;
  }
  if (node.type === "cloak.identity_switch") {
    if (cfg.mode === "fixed") return <>{t("固定指纹")} · #{displayBinding(cfg.seed) ?? t("待填")}</>;
    if (cfg.mode === "profile") return <>{t("命名档案")} · {displayBinding(cfg.profileName) ?? t("待选")}</>;
    if (cfg.mode === "refresh_geoip") return t("刷新代理 IPGEO 与 WebRTC");
    return t("切换随机指纹身份");
  }
  if (node.type === "cloak.fingerprint_probe") {
    const parts: string[] = [];
    if (cfg.checkExitIp !== false) parts.push(t("出口 IP"));
    if (cfg.checkWebRtcLeak !== false) parts.push(t("WebRTC"));
    if (cfg.failOnMismatch) parts.push(t("严格校验"));
    return parts.length ? `${t("环境自检")} · ${parts.join(" · ")}` : t("采集当前指纹特征");
  }
  if (node.type === "cloak.human_action") {
    const act = String(cfg.action || "browse_warmup");
    if (act === "silent_wait") {
      return `${t("无 CDP 静默等待")} · ${cfg.minMs ?? 800}~${cfg.maxMs ?? 2200}ms`;
    }
    if (act === "browse_warmup") {
      return `${t("浏览预热")} · ${cfg.minMs ?? 1500}~${cfg.maxMs ?? 3200}ms`;
    }
    if (act === "human_click") return <>{t("拟人点击")} · {cfg.locator?.selector || t("待选元素")}</>;
    if (act === "human_hover") return <>{t("拟人悬停")} · {cfg.locator?.selector || t("待选元素")}</>;
    if (act === "human_type") return <>{t("拟人输入")} · {displayBinding(cfg.text) ?? t("待填文本")}</>;
    if (act === "human_scroll") return `${t("拟人滚动")} · (${cfg.deltaX ?? 0}, ${cfg.deltaY ?? 600})`;
    return `${t("高阶拟人行为")} · ${act}`;
  }
  if (cfg.locator?.selector) {
    return `${cfg.locator.strategy || "css"}: ${cfg.locator.selector}`;
  }
  if (cfg.urlPattern) {
    return `URL: ${cfg.urlPattern}`;
  }
  const rawSpec = NODE_SPEC_MAP[node.type];
  if (node.type === "extract.scalar" && typeof cfg.target === "string" && rawSpec) {
    const scalarSpec = localizeNodeSpec({ ...rawSpec, preset: { target: cfg.target } } as typeof rawSpec & { preset: { target: string } }, locale);
    if (scalarSpec.description) return scalarSpec.description;
  }
  return (rawSpec ? localizeNodeSpec(rawSpec, locale).description : undefined) || node.type;
}

function formatSampleBadge(sample: any): string {
  if (sample === undefined || sample === null) return t("完成");
  if (Array.isArray(sample)) return t("{count} 条", { count: sample.length });
  if (typeof sample === "object") {
    if (typeof sample.succeeded === "number" && typeof sample.totalTasks === "number") {
      return t("{succeeded}/{total} 成功", { succeeded: sample.succeeded, total: sample.totalTasks });
    }
    if (sample.seed != null && sample.identityMode) return `#${sample.seed}`;
    if (Array.isArray(sample.items)) return t("{count} 条", { count: sample.items.length });
    if (typeof sample.emittedCount === "number") return t("已输出 {count} 条", { count: sample.emittedCount });
    if (typeof sample.totalInState === "number") return t("累计 {count} 条", { count: sample.totalInState });
    if (typeof sample.iterations === "number") return t("{count} 轮", { count: sample.iterations });
  }
  return t("完成");
}

interface CardProps { node: GFlowNode; selected: boolean }

export const ActionNodeCard = memo(({ node: gNode, selected }: CardProps) => {
  const { t, locale, translateRuntimeMessage } = useI18n();
  useNodeCatalog();
  const rawSpec = NODE_SPEC_MAP[gNode.type];
  const spec = rawSpec ? localizeNodeSpec(rawSpec, locale) : undefined;
  const cat = spec ? CATEGORY_MAP[spec.category] : undefined;
  const color = (spec?.category ? nodeColors[spec.category] : undefined) || cat?.color || "var(--accent)";
  const Icon = getNodeIcon(gNode.type, spec?.category);

  const status = useWorkflowStore((s) => s.nodeStatuses[gNode.id] || "idle");
  const duration = useWorkflowStore((s) => s.nodeDurations[gNode.id]);
  const errorMsg = useWorkflowStore((s) => s.nodeErrors[gNode.id]);
  const sample = useWorkflowStore((s) => s.pinnedSamples[gNode.id]);

  const unavailable = !gNode.disabled && spec?.availability?.usable === false;
  const unavailLabel = spec?.availability?.status === "needs_config"
    ? t("待配置")
    : spec?.availability?.status === "config_invalid"
      ? t("配置异常")
      : spec?.availability?.status === "engine_missing"
        ? t("缺少引擎")
        : t("已停用");
  const handles = spec?.outputHandles || [{ id: "out", label: t("输出") }];
  const summary = status === "error" ? (errorMsg ? translateRuntimeMessage(errorMsg) : t("执行失败")) : summarizeNodeConfig(gNode, locale);

  return (
    <div className="flow-card" data-selected={selected} data-status={status} data-unavailable={unavailable ? "true" : undefined}
      style={{ "--node-accent": color, "--node-body-height": `${NODE_CARD_HEIGHT}px`,
        "--branch-row-height": `${BRANCH_ROW_HEIGHT}px` } as CSSProperties}>
      <div className="flow-card-body">
        <div className="flow-card-head">
          <span className="node-symbol"><Icon size={19} strokeWidth={1.8} /></span>
          <div className="flow-card-title">
            <strong data-tooltip={nodeDisplayName(gNode)}>{nodeDisplayName(gNode)}</strong>
            <span className="flow-card-summary" data-tooltip={typeof summary === "string" ? summary : undefined}>
              {typeof summary === "string" && status !== "error" ? templateSummary(summary) : summary}
            </span>
          </div>
          {status === "running" && <Loader2 size={16} className="shrink-0 animate-spin text-blue-300" aria-label={t("运行中")} />}
          {status === "success" && <CheckCircle2 size={16} className="shrink-0 text-emerald-300" aria-label={t("完成")} />}
          {status === "error" && <XCircle size={16} className="shrink-0 text-rose-300" aria-label={t("执行错误")} />}
        </div>

        {status === "success" && <span className="node-execution-readout" data-tooltip={formatSampleBadge(sample)}>
          {duration === undefined ? formatSampleBadge(sample) : formatDuration(duration)}
        </span>}
        {status === "skipped" && <span className="node-execution-readout text-amber-300">{t("已跳过")}</span>}
        {unavailable && (
          <span className="flow-card-unavailable-badge" data-tooltip={spec?.availability?.reason ? translateRuntimeMessage(spec.availability.reason) : unavailLabel}>
            <AlertTriangle size={12} /> {unavailLabel}
          </span>
        )}
      </div>

      {handles.length > 1 && (
        <div className="flow-card-branches">
          {handles.map((handle) => (
            <span key={handle.id}>{handle.label}</span>
          ))}
        </div>
      )}
    </div>
  );
});

export const ContainerNodeCard = memo(({ node: gNode, selected }: CardProps) => {
  const { t, locale, translateRuntimeMessage } = useI18n();
  const rawSpec = NODE_SPEC_MAP[gNode.type];
  const spec = rawSpec ? localizeNodeSpec(rawSpec, locale) : undefined;
  const cat = spec ? CATEGORY_MAP[spec.category] : undefined;
  const color = (spec?.category ? nodeColors[spec.category] : undefined) || cat?.color || "var(--accent)";
  const Icon = getNodeIcon(gNode.type, spec?.category);
  const editingLocked = useWorkflowStore((s) => s.isRunning || isAgentEditing(s));
  const status = useWorkflowStore((s) => s.nodeStatuses[gNode.id] || "idle");
  const sample = useWorkflowStore((s) => s.pinnedSamples[gNode.id]);
  const handles = spec?.outputHandles ?? [];
  const hasBranches = handles.length > 1;
  const collapsed = useWorkflowStore((s) => s.collapsedContainers.has(gNode.id));
  const count = useWorkflowStore((s) => s.workflow.nodes.filter((node) => node.parentId === gNode.id).length);
  const iteration = useWorkflowStore((s) => s.loopIterations[gNode.id]);
  const unavailable = !gNode.disabled && spec?.availability?.usable === false;
  const unavailLabel = spec?.availability?.status === "engine_missing"
    ? t("缺少引擎")
    : spec?.availability?.status === "needs_config"
      ? t("待配置")
      : t("已停用");

  const resize = useRef<{ x: number; y: number; scale: number; width: number; height: number;
    minWidth: number; minHeight: number; draggable: HTMLElement | null } | null>(null);
  const [previewSize, setPreviewSize] = useState<{ width: number; height: number } | null>(null);

  let subtitle: React.ReactNode = "";
  if (gNode.type === "control.loop") {
    const mode = gNode.config?.loopMode || "forEachData";
    if (mode === "pagination") {
      subtitle = t("自动翻页 · 下一页: {selector} · 上限 {max} 页", {
        selector: gNode.config?.nextPageLocator?.selector || t("未配"),
        max: gNode.config?.maxIterations || 10,
      });
    } else if (mode === "forEachData") {
      subtitle = <>{t("遍历")} {displayBinding(gNode.config?.items) ?? (Array.isArray(gNode.config?.items) ? t("{count} 项", { count: gNode.config.items.length }) : t("未绑定"))}
        {" · "}{variableTag(`${gNode.slug}.item`)}</>;
    } else {
      subtitle = <>{t("循环模式")} · {displayBinding(mode) ?? t("未选择模式")} · {variableTag(`${gNode.slug}.index`)}</>;
    }
  } else if (gNode.type === "page.tab_scope") {
    subtitle =
      gNode.config?.mode === "capturePopup"
        ? t("捕获点击弹窗 (expect_popup) · 结束自动关页")
        : <>{t("新标签页")} · {displayBinding(gNode.config?.url) || t("空白页")}</>;
  } else if (gNode.type === "control.try_catch") {
    subtitle = t("异常保护作用域：内部任意节点报错自动转入右侧 Catch 分支");
  } else if (gNode.type === "cloak.profile_scope") {
    const idMode = String(gNode.config?.identityMode || "ephemeral_random");
    const identityLabel = idMode === "vault_profile"
      ? <>{t("命名档案")} · {displayBinding(gNode.config?.profileName) ?? t("未命名")}</>
      : idMode === "ephemeral_fixed"
        ? <>{t("固定种子")} · #{displayBinding(gNode.config?.seed) ?? t("待填")}</>
        : t("临时随机指纹");
    const pxMode = String(gNode.config?.proxyMode || "inherit");
    const pxTag = pxMode === "direct"
      ? t("直连")
      : pxMode === "profile"
        ? t("指定代理")
        : pxMode === "custom"
          ? t("自定义代理")
          : null;
    subtitle = <>{identityLabel}{pxTag ? ` · ${pxTag}` : ""} · {variableTag("$cloak")}</>;
  } else if (gNode.type === "cloak.swarm_pool") {
    const dMode = String(gNode.config?.dispatchMode || "worker_pool");
    const dLabel = dMode === "per_item"
      ? t("每条独立指纹")
      : dMode === "multi_identity"
        ? t("多身份并发")
        : t("Worker 池");
    const conc = Number(gNode.config?.concurrency || 2);
    const idStrat = String(gNode.config?.identityStrategy || "ephemeral_random");
    const idLabel = idStrat === "vault_profiles"
      ? t("档案库")
      : idStrat === "seed_list"
        ? t("种子列表")
        : t("随机指纹");
    subtitle = <>{dLabel} · {t("并发 {count}", { count: conc })} · {idLabel} · {variableTag("$cloak")} · {variableTag("$swarm")}</>;
  }

  const handleQuickAddChild = (e: React.MouseEvent) => {
    e.stopPropagation();
    const { addNode, workflow } = useWorkflowStore.getState();
    const defaultChildType =
      gNode.type === "control.loop" ? "extract.structured" : "page.navigate";
    const rightmost = workflow.nodes.filter((n) => n.parentId === gNode.id)
      .reduce((right, child) => Math.max(right, child.position.x + (child.width ?? 264) + 32), 40);
    addNode(defaultChildType, { x: rightmost, y: 74 }, gNode.id);
  };

  const getLimits = () => {
    const state = useWorkflowStore.getState();
    const children = state.workflow.nodes.filter((node) => node.parentId === gNode.id);
    return {
      minWidth: children.reduce((max, node) => Math.max(max, node.position.x + (node.width ??
        (NODE_SPEC_MAP[node.type]?.isContainer ? 480 : NODE_CARD_WIDTH)) + 16), 440),
      minHeight: children.reduce((max, node) => Math.max(max, node.position.y + (node.height ??
        (NODE_SPEC_MAP[node.type]?.isContainer ? 240 : nodeCardHeight(NODE_SPEC_MAP[node.type]?.outputHandles.length ?? 0))) + 12), 210),
    };
  };

  const changeSize = ({ width, height }: { width: number; height: number }) => {
    const state = useWorkflowStore.getState();
    const current = state.workflow.nodes.find((node) => node.id === gNode.id);
    if (!current || (width === (current.width ?? 480) && height === (current.height ?? 240))) return;
    state.checkpointWorkflow();
    state.updateNodeDimensions(gNode.id, width, height);
  };

  const measureResize = (event: React.PointerEvent) => {
    const start = resize.current;
    if (!start) return null;
    return {
      width: Math.max(start.minWidth, Math.round(start.width + (event.clientX - start.x) / start.scale)),
      height: Math.max(start.minHeight, Math.round(start.height + (event.clientY - start.y) / start.scale)),
    };
  };

  const endResize = () => {
    const host = resize.current?.draggable;
    if (host) host.draggable = true;
    resize.current = null;
    setPreviewSize(null);
  };

  return (
    <div className="flow-container" data-selected={selected} data-status={status} data-branches={hasBranches} data-collapsed={collapsed}
      style={{ "--node-accent": color, ...previewSize } as CSSProperties}>
      <div className="flow-container-head">
        <span className="node-symbol"><Icon size={19} strokeWidth={1.8} /></span>
        <div className="min-w-0 flex-1">
          <div className="flow-container-title">
            <strong className="truncate">{nodeDisplayName(gNode)}</strong>
            {status === "success" && (
              <span className="text-emerald-400">
                ✓ {formatSampleBadge(sample)}
              </span>
            )}
            {status === "running" && <span className="text-blue-300">{iteration ? t("第 {count} 轮", { count: iteration }) : t("运行中")}</span>}
            {status === "error" && <span className="text-rose-300">{t("执行失败")}</span>}
            {unavailable && (
              <span className="flow-card-unavailable-badge" data-tooltip={spec?.availability?.reason ? translateRuntimeMessage(spec.availability.reason) : unavailLabel}>
                <AlertTriangle size={12} /> {unavailLabel}
              </span>
            )}
          </div>
          <div className="flow-container-summary truncate" data-tooltip={!collapsed && typeof subtitle === "string" ? subtitle : undefined}>
            {collapsed ? t("{count} 个步骤", { count }) : typeof subtitle === "string" ? templateSummary(subtitle) : subtitle}
          </div>
        </div>
        {!collapsed && <StudioButton
          type="button"
          onClick={handleQuickAddChild}
          disabled={editingLocked}
          className="nodrag studio-button container-add"
          title={t("在此作用域容器内新增子节点")}
        >
          <Plus size={14} /> {t("子节点")}
        </StudioButton>}
        <StudioButton className="nodrag studio-icon-button container-toggle" aria-expanded={!collapsed}
          aria-label={collapsed ? t("展开容器") : t("收起容器")} title={collapsed ? t("展开容器") : t("收起容器")}
          onMouseDown={(event) => event.stopPropagation()} onClick={(event) => {
            event.stopPropagation();
            useWorkflowStore.getState().toggleContainer(gNode.id);
          }}><DisclosureIndicator /></StudioButton>
      </div>
      {hasBranches && <div className="flow-container-branches">
        {handles.map((handle) => <span key={handle.id}>{handle.label}</span>)}
      </div>}
      {!editingLocked && !collapsed && <button type="button" className="container-resize nodrag" aria-label={t("调整容器大小")}
        onDragStart={(event) => event.preventDefault()}
        onMouseDown={(event) => event.stopPropagation()}
        onClick={(event) => event.stopPropagation()}
        onPointerDown={(event) => {
          if (event.button !== 0) return;
          event.preventDefault();
          event.stopPropagation();
          event.currentTarget.setPointerCapture(event.pointerId);
          const container = event.currentTarget.parentElement!;
          const host = container.closest<HTMLElement>(".geefox-flow-node[draggable=true]");
          if (host) host.draggable = false;
          resize.current = { x: event.clientX, y: event.clientY, width: container.offsetWidth, height: container.offsetHeight,
            scale: container.getBoundingClientRect().width / container.offsetWidth || 1, draggable: host, ...getLimits() };
        }}
        onPointerMove={(event) => {
          if (resize.current) setPreviewSize(measureResize(event));
        }}
        onPointerUp={(event) => {
          event.stopPropagation();
          const size = measureResize(event);
          if (size && resize.current && (event.clientX !== resize.current.x || event.clientY !== resize.current.y)) changeSize(size);
          endResize();
        }}
        onLostPointerCapture={endResize}
        onKeyDown={(event) => {
          const delta: Record<string, [number, number]> = { ArrowRight: [20, 0], ArrowLeft: [-20, 0], ArrowUp: [0, -20], ArrowDown: [0, 20] };
          if (!delta[event.key]) return;
          event.preventDefault();
          event.stopPropagation();
          const [dx, dy] = delta[event.key];
          const { minWidth, minHeight } = getLimits();
          changeSize({ width: Math.max(minWidth, (gNode.width ?? 480) + dx),
            height: Math.max(minHeight, (gNode.height ?? 240) + dy) });
        }} />}
    </div>
  );
});
