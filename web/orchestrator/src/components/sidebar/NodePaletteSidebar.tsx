import { StudioButton } from "@/components/ui/StudioButton";
import { DisclosureContent, DisclosureIndicator } from "@/components/ui/Disclosure";
import { Input, Modal, Tabs } from "@arco-design/web-react";
import { StudioSelect as Select } from "@/components/ui/StudioSelect";
import type { QuickNodeDrop } from "@/components/canvas/FlowCanvas";
import { useEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import {
  Blocks,
  Database,
  Layers,
  PackagePlus,
  Plus,
  Search,
  Sparkles,
  Trash2,
  X,
} from "lucide-react";
import { NODE_CATALOG, NODE_LIBRARY, NODE_SPEC_MAP, type GFlowNode, type NodeLibraryEntry } from "@/protocol/types";
import { BUILTIN_TEMPLATES } from "@/engine/templates";
import { copyWorkflow } from "@/engine/workflowDrafts";
import { isAgentEditing, useWorkflowStore } from "@/store/useWorkflowStore";
import { getNodeIcon } from "@/components/nodeVisuals";
import { removeNodePackage, useNodeCatalog } from "@/engine/nodePackages";
import { openNodeManager } from "@/store/useNodeManagerStore";
import { useI18n } from "@/i18n";
import { localizeCategory, localizeNodeSpec } from "@/i18n/nodeSpecsI18n";

type LibraryTab = "nodes" | "vars" | "templates";

function renderInlineCode(text: string) {
  return text.split("`").map((part, i) => (i % 2 ? <code key={i}>{part}</code> : <span key={i}>{part}</span>));
}

function nodeSize(type: string, node?: GFlowNode) {
  const container = NODE_SPEC_MAP[type]?.isContainer;
  return { width: node?.width ?? (container ? 480 : 264), height: node?.height ?? (container ? 240 : 136) };
}

function findInsertionPosition(type: string, x: number, startY: number, siblings: GFlowNode[]) {
  const { width, height } = nodeSize(type);
  let y = startY;
  for (const neighbor of [...siblings].sort((a, b) => a.position.y - b.position.y)) {
    const bounds = nodeSize(neighbor.type, neighbor);
    const horizontalCollision = x < neighbor.position.x + bounds.width + 24 && x + width + 24 > neighbor.position.x;
    const verticalCollision = y < neighbor.position.y + bounds.height + 24 && y + height + 24 > neighbor.position.y;
    if (horizontalCollision && verticalCollision) y = neighbor.position.y + bounds.height + 24;
  }
  return { x, y };
}

export function NodePaletteSidebar({ onInsert, onSearch, onClose, edgeId, quickDrop }: {
  onInsert: () => void; onSearch: () => void; onClose: () => void; edgeId: string | null; quickDrop: QuickNodeDrop | null;
}) {
  const { t, locale, translateRuntimeMessage } = useI18n();
  const [tab, setTab] = useState<"nodes" | "vars" | "templates">("nodes");
  const [search, setSearch] = useState("");
  const [templateSearch, setTemplateSearch] = useState("");
  const [onlyAvailable, setOnlyAvailable] = useState(false);
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});
  const searchInput = useRef<React.ComponentRef<typeof Input>>(null);
  const catalog = useNodeCatalog();
  const [packageError, setPackageError] = useState("");
  const [packageNotice, setPackageNotice] = useState("");
  const [packageBusy, setPackageBusy] = useState(false);
  const [remove, setRemove] = useState<NodeLibraryEntry | null>(null);
  const actuatorOnline = useWorkflowStore(state => state.actuatorOnline);
  const editingLocked = useWorkflowStore(state => state.isRunning || isAgentEditing(state));

  const workflow = useWorkflowStore((s) => s.workflow);
  const selectedNodeId = useWorkflowStore((s) => s.selectedNodeId);
  const addNode = useWorkflowStore((s) => s.addNode);
  const loadWorkflow = useWorkflowStore((s) => s.loadWorkflow);
  const updateWorkflowMeta = useWorkflowStore((s) => s.updateWorkflowMeta);
  const edge = workflow.edges.find(({ id }) => id === edgeId);

  useEffect(() => {
    if (!edgeId && !quickDrop) return;
    setTab("nodes");
    setSearch("");
    const frame = requestAnimationFrame(() => searchInput.current?.focus());
    return () => cancelAnimationFrame(frame);
  }, [edgeId, quickDrop]);

  const selectedNode = useMemo(
    () => workflow.nodes.find((n) => n.id === selectedNodeId) || null,
    [workflow.nodes, selectedNodeId]
  );

  useEffect(() => {
    const handleShortcut = (event: KeyboardEvent) => {
      const workbench = useWorkflowStore.getState();
      if (event.defaultPrevented || workbench.isRunning || isAgentEditing(workbench)) return;
      const target = event.target instanceof HTMLElement ? event.target : null;
      const editable = target?.closest("input, textarea, select, [contenteditable=true]");
      if (!((event.key.toLowerCase() === "k" && (event.ctrlKey || event.metaKey)) || (event.key === "/" && !editable))) return;
      if (target?.closest("[role=dialog]")) return;
      event.preventDefault();
      setTab("nodes");
      onSearch();
      requestAnimationFrame(() => searchInput.current?.focus());
    };
    window.addEventListener("keydown", handleShortcut);
    return () => window.removeEventListener("keydown", handleShortcut);
  }, [onSearch]);

  const filteredByCategory = useMemo(() => {
    const terms = search.toLowerCase().split(/\s+/).filter(Boolean);
    return NODE_CATALOG.categories
      .map((rawCat) => {
        const cat = localizeCategory(rawCat, locale);
        return {
          cat,
          nodes: NODE_LIBRARY
            .filter((rawNode) => {
              if (rawNode.category !== rawCat.key) return false;
              if (onlyAvailable && (rawNode.available === false || rawNode.availability?.usable === false)) return false;
              if (quickDrop && (rawNode.isEntry || (quickDrop.connection
                && ("sourceId" in quickDrop.connection ? !rawNode.hasInput : !rawNode.outputHandles.length)))) return false;
              const localized = localizeNodeSpec(rawNode, locale);
              const enLocalized = locale === "en-US" ? localized : localizeNodeSpec(rawNode, "en-US");
              const content = [
                rawCat.key,
                rawCat.label,
                rawCat.description,
                cat.label,
                cat.description,
                rawNode.type,
                rawNode.libraryId,
                rawNode.label,
                rawNode.description,
                ...(rawNode.keywords ?? []),
                ...rawNode.params.flatMap((param) => [param.label, ...(param.options ?? []).map((option) => option.label)]),
                localized.label,
                localized.description,
                ...(localized.keywords ?? []),
                ...localized.params.flatMap((param) => [param.label, ...(param.options ?? []).map((option) => option.label)]),
                enLocalized.label,
                enLocalized.description,
                ...(enLocalized.keywords ?? []),
                ...enLocalized.params.flatMap((param) => [param.label, ...(param.options ?? []).map((option) => option.label)]),
              ]
                .flat()
                .filter(Boolean)
                .join(" ")
                .toLowerCase();
              return terms.every((term) => content.includes(term));
            })
            .map((rawNode) => localizeNodeSpec(rawNode, locale)),
        };
      })
      .filter((g) => g.nodes.length > 0);
  }, [search, quickDrop, catalog, onlyAvailable, locale]);

  const filteredTemplates = useMemo(() => {
    const terms = templateSearch.trim().toLowerCase().split(/\s+/).filter(Boolean);
    if (!terms.length) return BUILTIN_TEMPLATES;
    return BUILTIN_TEMPLATES.filter((tpl) => {
      const content = [
        tpl.shortLabel,
        tpl.title,
        tpl.pattern,
        tpl.badge,
        tpl.description,
        ...tpl.realWorldScenarios,
      ]
        .filter(Boolean)
        .join(" ")
        .toLowerCase();
      return terms.every((term) => content.includes(term));
    });
  }, [templateSearch]);

  const removeSelected = async () => {
    if (!remove) return;
    const versions = catalog?.nodes.filter(spec => spec.packageId === remove.packageId) ?? [remove];
    setPackageBusy(true);
    setPackageError("");
    setPackageNotice("");
    try {
      for (const spec of versions) await removeNodePackage(spec.type);
      setPackageNotice(t("已移除 {label}", { label: localizeNodeSpec(remove, locale).label }));
    } catch (error) {
      setPackageError(error instanceof Error ? translateRuntimeMessage(error.message) : t("移除失败。"));
    } finally {
      setPackageBusy(false);
      setRemove(null);
    }
  };

  const handleQuickInsert = ({ type, libraryId }: NodeLibraryEntry) => {
    const isEntry = NODE_SPEC_MAP[type]?.isEntry;
    if (isEntry && workflow.nodes.some((n) => NODE_SPEC_MAP[n.type]?.isEntry)) return;
    if (quickDrop) {
      const { connection, parentId, position } = quickDrop;
      addNode(libraryId, position, parentId, connection);
      onInsert();
      return;
    }
    const output = (nodeType: string) => NODE_SPEC_MAP[nodeType]?.outputHandles.find((port) => port.id === "out")?.id;
    if (edgeId) {
      const from = workflow.nodes.find((node) => node.id === edge?.source);
      const to = workflow.nodes.find((node) => node.id === edge?.target);
      if (!edge || !from || !to || (from.parentId ?? null) !== (to.parentId ?? null)) return;
      const siblings = workflow.nodes.filter(({ parentId }) => (parentId ?? null) === (from.parentId ?? null));
      const position = findInsertionPosition(type, (from.position.x + to.position.x) / 2, (from.position.y + to.position.y) / 2, siblings);
      if (addNode(libraryId, position, from.parentId, undefined, edge.id)) onInsert();
      return;
    }
    if (selectedNode && !isEntry) {
      const selSpec = NODE_SPEC_MAP[selectedNode.type];
      if (selSpec?.isContainer) {
        const siblings = workflow.nodes.filter((c) => c.parentId === selectedNode.id);
        const lastSibling = siblings.at(-1);
        const handle = lastSibling && output(lastSibling.type);
        const x = siblings.reduce((right, s) => Math.max(right, s.position.x + nodeSize(s.type, s).width + 32), 36);
        addNode(
          libraryId,
          { x, y: 74 },
          selectedNode.id,
          lastSibling && handle ? { sourceId: lastSibling.id, handle } : undefined
        );
        onInsert();
        return;
      }
      const handle = output(selectedNode.type);
      const siblings = workflow.nodes.filter((n) => (n.parentId ?? null) === (selectedNode.parentId ?? null));
      const x = selectedNode.position.x + nodeSize(selectedNode.type, selectedNode).width + 44;
      addNode(
        libraryId,
        findInsertionPosition(type, x, selectedNode.position.y, siblings),
        selectedNode.parentId || null,
        handle ? { sourceId: selectedNode.id, handle } : undefined
      );
      onInsert();
      return;
    }
    addNode(libraryId, findInsertionPosition(type, 90, 180, workflow.nodes.filter((node) => !node.parentId)));
    onInsert();
  };

  return (
    <aside className="library-content" aria-label={t("节点库与模板")}>
      <div className="library-header">
        <div className="library-title"><Blocks size={18} /><h2>{quickDrop?.connection ? t("添加并连接节点") : quickDrop ? t("新增节点") : edgeId ? t("插入节点") : t("节点库")}</h2></div>
        {!quickDrop && !edgeId && tab === "nodes" && <StudioButton className="studio-button library-install"
          disabled={editingLocked} onClick={() => openNodeManager({ workflowContext: workflow })}>
          <PackagePlus size={14} />{t("安装节点")}
        </StudioButton>}
        <StudioButton className="studio-icon-button" aria-label={t("收起节点库")} title={t("收起节点库")}
          onClick={onClose}><X size={17} /></StudioButton>
      </div>
      {!quickDrop && <Tabs className="library-tabs menu-tabs" activeTab={tab} onChange={(id) => setTab(id as LibraryTab)}>
        {[
          { id: "nodes", label: t("节点"), icon: Blocks },
          { id: "vars", label: t("变量"), icon: Database },
          { id: "templates", label: t("模板"), icon: Layers },
        ].map(({ id, label, icon: Icon }) => (
          <Tabs.TabPane key={id} title={<span><Icon size={13} />{label}</span>} />
        ))}
      </Tabs>}

      {/* Tab 1: Node Palette */}
      {(tab === "nodes" || quickDrop) && (
        <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
          <div className="library-search-area">
            <Input
                className="library-search-control"
                prefix={<Search size={15} aria-hidden="true" />}
                suffix={!search && <kbd data-tooltip={t("搜索快捷键")}>/</kbd>}
                allowClear
                ref={searchInput}
                value={search}
                onChange={setSearch}
                onKeyDown={(e) => {
                  if (e.key === "Escape") {
                    e.stopPropagation();
                    if (quickDrop || !search) { onClose(); return; }
                    setSearch("");
                    searchInput.current?.blur();
                  }
                }}
                aria-label={t("搜索节点")}
                placeholder={t("搜索名称或能力")}
              />
            <StudioButton
              type="button"
              className={`studio-button library-only-available ${onlyAvailable ? "is-active" : ""}`}
              aria-pressed={onlyAvailable}
              onClick={() => setOnlyAvailable((v) => !v)}
              title={t("隐藏待配置或已停用的节点")}
            >
              {t("仅显示可用")}
            </StudioButton>
          </div>
          {packageError && <p className="library-package-feedback composite-error" role="alert">{packageError}</p>}
          {packageNotice && <p className="library-package-feedback" role="status">{packageNotice}</p>}

          <div className="library-groups">
            {!filteredByCategory.length && (
              <div className="library-empty">
                <Search size={22} /><strong>{t("没有匹配的节点")}</strong><span>{t("试试「表格」「键盘」或 Playwright 方法名。")}</span>
              </div>
            )}
            {filteredByCategory.map(({ cat, nodes }) => {
              const isClosed = !search.trim() && collapsed[cat.key];
              const CategoryIcon = getNodeIcon("", cat.key);
              return (
                <section key={cat.key} className="library-group" style={{ "--node-accent": cat.color } as CSSProperties}>
                  <StudioButton
                    type="button"
                    onClick={() => setCollapsed((p) => ({ ...p, [cat.key]: !p[cat.key] }))}
                    aria-expanded={!isClosed} aria-controls={`library-group-${cat.key}`}
                    className="library-group-label"
                  >
                    <CategoryIcon size={15} className="group-icon" /><span>{cat.label}</span>
                    <small>{nodes.length}</small>
                    <DisclosureIndicator />
                  </StudioButton>

                  <DisclosureContent id={`library-group-${cat.key}`} open={!isClosed}>
                    <div className="library-node-list">
                      {nodes.map((node) => {
                        const Icon = getNodeIcon(node.type, node.category);
                        const disabledByManager = node.availability?.usable === false;
                        const availabilityStatus = node.availability?.status;
                        const availabilityTag = availabilityStatus === "needs_config"
                          ? t("待配置")
                          : availabilityStatus === "config_invalid"
                            ? t("配置异常")
                            : availabilityStatus === "disabled"
                              ? t("已停用")
                              : "";
                        const unavailableByDrop = node.available === false || (edgeId
                          ? !node.hasInput || !node.outputHandles.some(({ id }) => id === "out") || !edge
                          : node.isEntry && workflow.nodes.some((n) => NODE_SPEC_MAP[n.type]?.isEntry));
                        const unavailable = unavailableByDrop || disabledByManager;
                        return (
                          <div className="library-node-row" key={node.libraryId} data-manager-disabled={disabledByManager ? "true" : undefined}>
                          <StudioButton type="button" draggable={!unavailable && !edgeId && !quickDrop}
                            aria-label={disabledByManager ? t("配置并启用{label}", { label: node.label }) : t("添加{label}", { label: node.label })}
                            aria-disabled={unavailableByDrop || undefined}
                            title={disabledByManager
                              ? t("{reason}（点击去节点管理器配置）", {
                                  reason: node.availability?.reason
                                    ? translateRuntimeMessage(node.availability.reason)
                                    : t("请先配置或启用此节点"),
                                })
                              : node.available === false
                                ? t("此封装节点缺少依赖")
                                : unavailableByDrop
                                  ? edgeId ? t("此节点需要常规输入和输出端口") : t("画布已有入口节点")
                                  : node.description}
                            onDragStart={(e) => {
                              if (unavailable) { e.preventDefault(); return; }
                              e.dataTransfer.setData("application/geefox-node", node.libraryId);
                              e.dataTransfer.setData("text/plain", node.libraryId);
                              e.dataTransfer.effectAllowed = "copy";
                            }}
                            onClick={() => {
                              if (disabledByManager) {
                                openNodeManager({
                                  packageId: node.managerPackageId || node.packageId || undefined,
                                  nodeType: node.type,
                                  openConfig: true,
                                  guideMessage: node.availability?.reason,
                                  workflowContext: workflow,
                                });
                                return;
                              }
                              if (!unavailable) handleQuickInsert(node);
                            }}
                            className="library-node">
                            <span className="library-node-icon"><Icon size={15} /></span>
                            <span className="library-node-copy"><strong>{node.label}</strong><code>{node.type}</code></span>
                            {disabledByManager && availabilityTag && (
                              <span className="library-node-status-tag" data-status={availabilityStatus}>{availabilityTag}</span>
                            )}
                            {!disabledByManager && !node.packageId && <Plus size={14} className="library-node-add" aria-hidden="true" />}
                          </StudioButton>
                          {node.packageId && !quickDrop && !edgeId && <StudioButton
                            className="studio-icon-button library-node-remove" disabled={editingLocked || !actuatorOnline || packageBusy}
                            aria-label={t("移除自定义节点 {label}", { label: node.label })} onClick={() => setRemove(node)}><X size={14} /></StudioButton>}
                          </div>
                        );
                      })}
                    </div>
                  </DisclosureContent>
                </section>
              );
            })}
          </div>
          {!edgeId && !quickDrop && <div className="library-hint">{t("点击添加，也可拖到画布")}</div>}
        </div>
      )}

      {tab === "vars" && !quickDrop && (
        <div className="library-vars">
          <section>
            <header><h3>{t("全局状态槽")} <code>$state</code></h3>
              <StudioButton className="studio-button variable-add" onClick={() => {
                const names = new Set(workflow.stateSchema.map(({ name }) => name));
                let index = workflow.stateSchema.length + 1;
                while (names.has("dataset_" + index)) index++;
                updateWorkflowMeta({ stateSchema: [...workflow.stateSchema,
                  { name: "dataset_" + index, type: "array", initialValue: [] }] });
              }}><Plus size={13} /> {t("新增")}</StudioButton>
            </header>
            {workflow.stateSchema.map((slot, index) => (
              <div key={index} className="library-variable-card">
                <div className="library-variable-field">
                  <span>{t("名称")}</span>
                  <Input aria-label={t("状态槽名称")} value={slot.name} onChange={(name) => updateWorkflowMeta({
                    stateSchema: workflow.stateSchema.map((entry, i) => i === index ? { ...entry, name } : entry),
                  })} />
                </div>
                <div className="library-variable-field">
                  <span>{t("类型")}</span>
                  <Select aria-label={t("状态槽类型")} value={slot.type} onChange={(type: typeof slot.type) => {
                    const initialValues = { array: [], object: {}, string: "", number: 0 };
                    updateWorkflowMeta({ stateSchema: workflow.stateSchema.map((entry, i) =>
                      i === index ? { ...entry, type, initialValue: initialValues[type as keyof typeof initialValues] } : entry) });
                  }}>
                    <Select.Option value="array">{t("数组")}</Select.Option>
                    <Select.Option value="object">{t("对象")}</Select.Option>
                    <Select.Option value="string">{t("文本")}</Select.Option>
                    <Select.Option value="number">{t("数字")}</Select.Option>
                  </Select>
                </div>
                <StudioButton className="studio-icon-button inspector-delete" aria-label={t("删除状态槽 {name}", { name: slot.name })}
                  onClick={() => updateWorkflowMeta({ stateSchema: workflow.stateSchema.filter((_, i) => i !== index) })}>
                  <Trash2 size={14} />
                </StudioButton>
              </div>
            ))}
          </section>

          <section>
            <header><h3>{t("启动参数")} <code>$input</code></h3>
              <StudioButton className="studio-button variable-add" onClick={() => {
                const names = new Set(workflow.inputs.map(({ name }) => name));
                let index = workflow.inputs.length + 1;
                while (names.has("param_" + index)) index++;
                updateWorkflowMeta({ inputs: [...workflow.inputs, { name: "param_" + index, type: "string", default: "" }] });
              }}><Plus size={13} /> {t("新增")}</StudioButton>
            </header>

            {workflow.inputs.map((input, index) => (
              <div key={index} className="library-variable-card">
                <div className="library-variable-field">
                  <span>{t("名称")}</span>
                  <Input aria-label={t("启动参数名称")} value={input.name} onChange={(name) => updateWorkflowMeta({
                    inputs: workflow.inputs.map((entry, i) => i === index ? { ...entry, name } : entry),
                  })} />
                </div>
                <div className="library-variable-field">
                  <span>{t("类型")}</span>
                  <Select aria-label={t("启动参数类型")} value={input.type} onChange={(type: typeof input.type) => updateWorkflowMeta({
                    inputs: workflow.inputs.map((entry, i) => i === index ? { ...entry, type } : entry),
                  })}>
                    <Select.Option value="string">{t("文本")}</Select.Option>
                    <Select.Option value="number">{t("数字")}</Select.Option>
                    <Select.Option value="boolean">{t("布尔值")}</Select.Option>
                    <Select.Option value="url">{t("网址")}</Select.Option>
                  </Select>
                </div>
                <StudioButton className="studio-icon-button inspector-delete" aria-label={t("删除启动参数 {name}", { name: input.name })}
                  onClick={() => updateWorkflowMeta({ inputs: workflow.inputs.filter((_, i) => i !== index) })}>
                  <Trash2 size={14} />
                </StudioButton>
                <div className="library-variable-field library-variable-default">
                  <span>{t("默认值")}</span>
                  <Input aria-label={t("启动参数默认值")} value={String(input.default ?? "")} onChange={(value) => updateWorkflowMeta({
                    inputs: workflow.inputs.map((entry, i) => i === index
                      ? { ...entry, default: input.type === "number" ? Number(value || 0) : value } : entry),
                  })} />
                </div>
              </div>
            ))}
          </section>
        </div>
      )}
      {/* Tab 3: Unified Starter Templates */}
      {tab === "templates" && !quickDrop && (
        <div className="library-templates">
          <div className="library-search-area">
            <Input
              className="library-search-control"
              prefix={<Search size={15} aria-hidden="true" />}
              allowClear
              value={templateSearch}
              onChange={setTemplateSearch}
              aria-label={t("搜索模板")}
              placeholder={t("搜索模板名称、场景或标识")}
            />
          </div>
          <p className="library-template-hint">
            {t("与 AI 副驾驶共用同一套标准编排模板：点击载入画布后，按目标网站替换网址与选择器即可。")}
          </p>
          <div className="library-template-list">
            {!filteredTemplates.length && (
              <div className="library-empty">
                <Search size={22} />
                <strong>{t("没有匹配的模板")}</strong>
                <span>{t("试试「详情」「翻页」「接口」「表格」或模板标识。")}</span>
              </div>
            )}
            {filteredTemplates.map((tpl) => (
              <article key={tpl.key} className="library-template-card">
                <button
                  type="button"
                  disabled={editingLocked}
                  onClick={() => {
                    if (!editingLocked) loadWorkflow(copyWorkflow(tpl.workflow));
                  }}
                  className="library-template-main"
                  title={tpl.title}
                >
                  <div className="library-template-head">
                    <strong>{tpl.shortLabel}</strong>
                    <span className="library-template-badge">{tpl.badge}</span>
                  </div>
                  <p className="library-template-desc">{renderInlineCode(tpl.description)}</p>
                  {tpl.realWorldScenarios[0] && (
                    <p className="library-template-scenario">
                      {renderInlineCode(t("场景：{scenario}", { scenario: tpl.realWorldScenarios[0] }))}
                    </p>
                  )}
                  <div className="library-template-footer">
                    <span className="library-template-action">
                      <Sparkles size={12} aria-hidden="true" />
                      {t("载入此流程 ({count} 个节点)", { count: tpl.nodeCount })}
                    </span>
                    <code className="library-template-key">{tpl.pattern}</code>
                  </div>
                </button>
                <details className="library-template-details">
                  <summary>{t("适配步骤与常见坑")}</summary>
                  {tpl.realWorldScenarios.length > 1 && (
                    <section>
                      <h4>{t("典型场景")}</h4>
                      <ul>
                        {tpl.realWorldScenarios.map((s) => (
                          <li key={s}>{renderInlineCode(s)}</li>
                        ))}
                      </ul>
                    </section>
                  )}
                  <section>
                    <h4>{t("适配步骤")}</h4>
                    <ol>
                      {tpl.adaptationChecklist.map((s) => (
                        <li key={s}>{renderInlineCode(s)}</li>
                      ))}
                    </ol>
                  </section>
                  <section>
                    <h4>{t("常见坑")}</h4>
                    <ul>
                      {tpl.pitfalls.map((s) => (
                        <li key={s}>{renderInlineCode(s)}</li>
                      ))}
                    </ul>
                  </section>
                </details>
              </article>
            ))}
          </div>
        </div>
      )}
      {remove && <Modal visible title={t("移除「{label}」", { label: localizeNodeSpec(remove, locale).label })} className="workbench-modal"
        okText={t("移除节点")} confirmLoading={packageBusy} onOk={() => void removeSelected()} onCancel={() => { if (!packageBusy) setRemove(null); }}>
        <p>{t("将移除此节点的所有已安装版本。引用它的流程和封装节点会保留内容，并提示重新安装依赖。")}</p>
      </Modal>}
    </aside>
  );
}
