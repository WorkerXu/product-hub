import { t } from "@/i18n";
import {
  CATEGORY_MAP,
  FieldSchema,
  GFlowNode,
  GFlowWorkflow,
  NODE_SPEC_MAP,
  nodeDisplayName,
  PrimitiveType,
  StructuredFieldSpec,
  TypeDescriptor,
} from "@/protocol/types";

export interface ScopeTreeItem {
  id: string;
  label: string;
  path: string;
  type: PrimitiveType;
  badge: string;
  color: string;
  samplePreview?: string;
  children?: ScopeTreeItem[];
}

export interface ScopeGroup {
  groupKey: string;
  groupTitle: string;
  groupSubtitle: string;
  color: string;
  items: ScopeTreeItem[];
}

function formatPreview(val: unknown): string | undefined {
  if (val === undefined) return undefined;
  if (val === null) return "null";
  if (typeof val === "string") return val.length > 48 ? `"${val.slice(0, 48)}…"` : `"${val}"`;
  if (typeof val === "number" || typeof val === "boolean") return String(val);
  if (Array.isArray(val)) return `Array(${val.length})`;
  if (typeof val === "object") {
    const keys = Object.keys(val as Record<string, unknown>);
    return `{ ${keys.slice(0, 4).join(", ")}${keys.length > 4 ? ", …" : ""} }`;
  }
  return String(val);
}

export function inferNodeOutputSchema(node: GFlowNode): TypeDescriptor {
  if (node.outputSchemaOverride) return node.outputSchemaOverride;
  const spec = NODE_SPEC_MAP[node.type];

  if (node.type === "extract.structured") {
    const fields: StructuredFieldSpec[] = Array.isArray(node.config?.fields) ? node.config.fields : [];
    const props: FieldSchema[] = fields
      .filter((f) => f && f.name)
      .map((f) => {
        let fieldType: PrimitiveType = f.type || "string";
        if (f.source === "resolvedUrl") fieldType = "url";
        if (Array.isArray(f.transforms)) {
          if (f.transforms.includes("toNumber") || f.transforms.includes("toInt")) fieldType = "number";
          if (f.transforms.includes("parseJson")) fieldType = "any";
        }
        if (f.multiple) {
          return {
            name: f.name,
            type: "array",
            items: { type: fieldType },
          };
        }
        return { name: f.name, type: fieldType };
      });

    if (node.config?.mode === "single") {
      return { type: "object", properties: props };
    }
    return {
      type: "object",
      properties: [
        {
          name: "items",
          type: "array",
          items: { type: "object", properties: props },
        },
        { name: "count", type: "number" },
      ],
    };
  }

  if (node.type === "extract.scalar") {
    const target = node.config?.target || "text";
    if (target === "count") return { type: "number" };
    if (target === "isVisible") return { type: "boolean" };
    if (target === "pageUrl" || target === "resolvedUrl") {
      return node.config?.multiple ? { type: "array", items: { type: "url" } } : { type: "url" };
    }
    if (target === "cookies") return { type: "array", items: { type: "object" } };
    if (node.config?.multiple) return { type: "array", items: { type: "string" } };
    return { type: "string" };
  }

  if (node.type === "code.script") {
    const declared: string[] = Array.isArray(node.config?.declaredFields) ? node.config.declaredFields : [];
    if (declared.length > 0) {
      return {
        type: "object",
        properties: declared.filter(Boolean).map((name) => ({ name, type: "any" as PrimitiveType })),
      };
    }
    return { type: "any" };
  }

  if (node.type === "extract.element_info" && typeof node.config.inspect !== "object") {
    const value: FieldSchema = (node.config.inspect ?? "boundingBox") === "boundingBox"
      ? { name: "value", type: "object", properties: ["x", "y", "width", "height"].map((name) => ({ name, type: "number" })) }
      : { name: "value", type: "string" };
    return { type: "object", properties: [{ name: "format", type: "string" }, value] };
  }

  return spec?.outputSchema || { type: "any" };
}

function buildSchemaChildren(
  basePath: string,
  descriptor: TypeDescriptor | undefined,
  sampleVal: any,
  color: string,
  depth = 0
): ScopeTreeItem[] {
  if (!descriptor || depth > 3) return [];

  if (descriptor.type === "object" && descriptor.properties && descriptor.properties.length > 0) {
    return descriptor.properties.map((prop) => {
      const childPath = `${basePath}.${prop.name}`;
      const childSample = sampleVal && typeof sampleVal === "object" ? sampleVal[prop.name] : undefined;
      const subDesc: TypeDescriptor = {
        type: prop.type,
        items: prop.items,
        properties: prop.properties,
      };
      return {
        id: childPath,
        label: prop.name,
        path: childPath,
        type: prop.type,
        badge: prop.type,
        color,
        samplePreview: formatPreview(childSample),
        children: buildSchemaChildren(childPath, subDesc, childSample, color, depth + 1),
      };
    });
  }

  if (descriptor.type === "array") {
    const firstSample = Array.isArray(sampleVal) && sampleVal.length > 0 ? sampleVal[0] : undefined;
    const itemChildren = descriptor.items
      ? buildSchemaChildren(`${basePath}.0`, descriptor.items, firstSample, color, depth + 1)
      : [];
    return [
      {
        id: `${basePath}.0`,
        label: t("[0] 首条元素"),
        path: `${basePath}.0`,
        type: descriptor.items?.type || "any",
        badge: descriptor.items?.type || "item",
        color,
        samplePreview: formatPreview(firstSample),
        children: itemChildren,
      },
    ];
  }

  // Dynamic object keys from an executed node are available in the variable picker.
  if ((descriptor.type === "any" || descriptor.type === "object") &&
    sampleVal && typeof sampleVal === "object" && !Array.isArray(sampleVal)) {
    return Object.entries(sampleVal)
      .filter(([name]) => name && !/[.\[\]]/.test(name))
      .slice(0, 12)
      .map(([k, v]) => ({
        id: `${basePath}.${k}`,
        label: k,
        path: `${basePath}.${k}`,
        type: (Array.isArray(v) ? "array" : typeof v === "number" ? "number" : typeof v === "boolean" ? "boolean" : "string") as PrimitiveType,
        badge: Array.isArray(v) ? "array" : typeof v,
        color,
        samplePreview: formatPreview(v),
      }));
  }

  return [];
}

function resolveSchemaAtPath(
  path: string,
  workflow: GFlowWorkflow
): TypeDescriptor | undefined {
  const parts = path.trim().split(".").filter(Boolean);
  if (parts.length === 0) return undefined;
  const head = parts[0];
  const node = workflow.nodes.find((n) => n.slug === head || n.id === head);
  if (!node) return undefined;

  let cur: TypeDescriptor | undefined = inferNodeOutputSchema(node);
  for (let i = 1; i < parts.length; i++) {
    if (!cur) return undefined;
    const p = parts[i];
    if (cur.type === "object" && cur.properties) {
      const found: FieldSchema | undefined = cur.properties.find((prop) => prop.name === p);
      if (!found) return undefined;
      cur = { type: found.type, items: found.items, properties: found.properties };
    } else if (cur.type === "array" && /^\d+$/.test(p)) {
      cur = cur.items;
    } else {
      return undefined;
    }
  }
  return cur;
}

/**
 * Strictly computes reachable upstream ancestor nodes & enclosing lexical containers
 * for `targetNodeId` so downstream/unrelated nodes NEVER pollute the Variable Picker.
 */
export function computeReachableScopeGroups(
  targetNodeId: string | null,
  workflow: GFlowWorkflow,
  pinnedSamples: Record<string, any>
): ScopeGroup[] {
  if (!targetNodeId) return [];
  const nodeMap = new Map(workflow.nodes.map((n) => [n.id, n]));
  const targetNode = nodeMap.get(targetNodeId);
  if (!targetNode) return [];

  // 1. Collect enclosing container chain (innermost -> outermost)
  const containerChain: GFlowNode[] = [];
  let curParentId = targetNode.parentId || null;
  const seenParents = new Set<string>();
  while (curParentId && !seenParents.has(curParentId)) {
    seenParents.add(curParentId);
    const pNode = nodeMap.get(curParentId);
    if (!pNode) break;
    containerChain.push(pNode);
    curParentId = pNode.parentId || null;
  }

  // 2. Collect topological ancestors via reverse BFS from targetNode AND its enclosing containers
  const incoming = new Map<string, Array<{ source: string; handle: string }>>();
  for (const e of workflow.edges) {
    const arr = incoming.get(e.target) || [];
    arr.push({ source: e.source, handle: e.sourceHandle || "out" });
    incoming.set(e.target, arr);
  }

  const reachableIds = new Set<string>();
  let isInCatchBranch = false;
  const seeds = [targetNodeId, ...containerChain.map((c) => c.id)];
  const queue = [...seeds];
  const visited = new Set<string>(seeds);

  while (queue.length > 0) {
    const curr = queue.shift()!;
    for (const edge of incoming.get(curr) || []) {
      if (edge.handle === "catch") {
        isInCatchBranch = true;
      }
      if (!visited.has(edge.source)) {
        visited.add(edge.source);
        reachableIds.add(edge.source);
        queue.push(edge.source);
      } else if (edge.source !== targetNodeId) {
        reachableIds.add(edge.source);
      }
    }
  }

  // Never include the target node itself or its own enclosing containers as ordinary node outputs if they haven't finished yet
  for (const c of containerChain) {
    reachableIds.delete(c.id);
  }
  reachableIds.delete(targetNodeId);

  const groups: ScopeGroup[] = [];

  const buildCloakItems = (color: string): ScopeTreeItem[] => ([
    { id: "$cloak.seed", label: "seed", path: "$cloak.seed", type: "number", badge: "number", color },
    { id: "$cloak.platform", label: "platform", path: "$cloak.platform", type: "string", badge: "string", color },
    { id: "$cloak.profileName", label: "profileName", path: "$cloak.profileName", type: "string", badge: "string", color },
    { id: "$cloak.timezone", label: "timezone", path: "$cloak.timezone", type: "string", badge: "string", color },
    { id: "$cloak.locale", label: "locale", path: "$cloak.locale", type: "string", badge: "string", color },
    { id: "$cloak.exitIp", label: "exitIp", path: "$cloak.exitIp", type: "string", badge: "string", color },
    { id: "$cloak.webrtcIp", label: "webrtcIp", path: "$cloak.webrtcIp", type: "string", badge: "string", color },
  ]);

  const inferItemsDesc = (itemsCfg: any): TypeDescriptor => {
    const refPath = itemsCfg && typeof itemsCfg === "object" && itemsCfg.$kind === "ref" ? String(itemsCfg.path || "") : "";
    if (!refPath) return { type: "any" };
    const resolvedArr = resolveSchemaAtPath(refPath, workflow);
    if (resolvedArr?.type === "array" && resolvedArr.items) return resolvedArr.items;
    if (resolvedArr?.type === "object" && resolvedArr.properties?.some((p) => p.name === "items")) {
      const inner = resolvedArr.properties.find((p) => p.name === "items");
      if (inner?.items) return inner.items;
    }
    return { type: "any" };
  };

  // Group A: Enclosing Loop / Cloak / Catch Scopes (highest relevance when inside a container!)
  for (const container of containerChain) {
    if (container.type === "control.loop") {
      let itemDesc: TypeDescriptor = { type: "any" };
      const loopMode = container.config?.loopMode || "forEachData";
      if (loopMode === "forEachData") {
        itemDesc = inferItemsDesc(container.config?.items);
      } else if (loopMode === "pagination") {
        itemDesc = {
          type: "object",
          properties: [
            { name: "page", type: "number" },
            { name: "url", type: "url" },
          ],
        };
      }

      const loopColor = "#db2777";
      const itemPath = `${container.slug}.item`;
      groups.push({
        groupKey: `loop_${container.id}`,
        groupTitle: t("循环作用域 · {label}", { label: nodeDisplayName(container) }),
        groupSubtitle: `#${container.slug}`,
        color: loopColor,
        items: [
          {
            id: itemPath,
            label: t("item (当前迭代项)"),
            path: itemPath,
            type: itemDesc.type,
            badge: itemDesc.type,
            color: loopColor,
            children: buildSchemaChildren(itemPath, itemDesc, undefined, loopColor),
          },
          {
            id: `${container.slug}.index`,
            label: t("index (当前下标 0..N)"),
            path: `${container.slug}.index`,
            type: "number",
            badge: "number",
            color: loopColor,
          },
          {
            id: `${container.slug}.page`,
            label: t("page (当前页码 1..N)"),
            path: `${container.slug}.page`,
            type: "number",
            badge: "number",
            color: loopColor,
          },
        ],
      });
    } else if (container.type === "cloak.profile_scope") {
      const cloakColor = "#10b981";
      groups.push({
        groupKey: `cloak_${container.id}`,
        groupTitle: t("Cloak 指纹上下文 ($cloak)"),
        groupSubtitle: `#${container.slug}`,
        color: cloakColor,
        items: buildCloakItems(cloakColor),
      });
    } else if (container.type === "cloak.swarm_pool") {
      const cloakColor = "#10b981";
      const itemDesc = inferItemsDesc(container.config?.items);
      const itemPath = `${container.slug}.item`;
      groups.push({
        groupKey: `swarm_${container.id}`,
        groupTitle: t("多指纹并发上下文 ($swarm)"),
        groupSubtitle: `#${container.slug}`,
        color: cloakColor,
        items: [
          {
            id: itemPath,
            label: t("item (当前并发任务项)"),
            path: itemPath,
            type: itemDesc.type,
            badge: itemDesc.type,
            color: cloakColor,
            children: buildSchemaChildren(itemPath, itemDesc, undefined, cloakColor),
          },
          {
            id: `${container.slug}.index`,
            label: t("index (任务序号 0..N)"),
            path: `${container.slug}.index`,
            type: "number",
            badge: "number",
            color: cloakColor,
          },
          { id: "$swarm.workerId", label: "workerId", path: "$swarm.workerId", type: "string", badge: "string", color: cloakColor },
          { id: "$swarm.slot", label: "slot", path: "$swarm.slot", type: "number", badge: "number", color: cloakColor },
          { id: "$swarm.index", label: "index", path: "$swarm.index", type: "number", badge: "number", color: cloakColor },
          { id: "$swarm.attempt", label: "attempt", path: "$swarm.attempt", type: "number", badge: "number", color: cloakColor },
        ],
      });
      groups.push({
        groupKey: `cloak_${container.id}`,
        groupTitle: t("Cloak 指纹上下文 ($cloak)"),
        groupSubtitle: `#${container.slug}`,
        color: cloakColor,
        items: buildCloakItems(cloakColor),
      });
    }
  }

  if (isInCatchBranch) {
    const errColor = "#f59e0b";
    groups.push({
      groupKey: "catch_error",
      groupTitle: t("异常捕获上下文 ($error)"),
      groupSubtitle: t("Catch 分支专用"),
      color: errColor,
      items: [
        {
          id: "$error.message",
          label: t("message (报错详情)"),
          path: "$error.message",
          type: "string",
          badge: "string",
          color: errColor,
        },
        {
          id: "$error.nodeSlug",
          label: t("nodeSlug (出错节点标识)"),
          path: "$error.nodeSlug",
          type: "string",
          badge: "string",
          color: errColor,
        },
      ],
    });
  }

  // Group B: Reachable Upstream Nodes (in workflow order)
  const upstreamNodes = workflow.nodes.filter((n) => reachableIds.has(n.id));
  for (const upNode of upstreamNodes) {
    const spec = NODE_SPEC_MAP[upNode.type];
    const cat = spec ? CATEGORY_MAP[spec.category] : undefined;
    const color = cat?.color || "#3b82f6";
    const schema = inferNodeOutputSchema(upNode);
    const sample = pinnedSamples[upNode.id];
    const children = buildSchemaChildren(upNode.slug, schema, sample, color);

    groups.push({
      groupKey: `node_${upNode.id}`,
      groupTitle: nodeDisplayName(upNode),
      groupSubtitle: `#${upNode.slug} · ${upNode.type}`,
      color,
      items: [
        {
          id: upNode.slug,
          label: t("{slug} (节点整体输出)", { slug: upNode.slug }),
          path: upNode.slug,
          type: schema.type,
          badge: schema.type,
          color,
          samplePreview: formatPreview(sample),
          children,
        },
      ],
    });
  }

  // Group C: Workflow Global State ($state) & Inputs ($input)
  const stateItems: ScopeTreeItem[] = (workflow.stateSchema || []).map((slot) => {
    // Infer element schema if any data.transform writes to this stateKey!
    let itemSchema: TypeDescriptor | undefined;
    const writer = workflow.nodes.find(
      (n) =>
        n.type === "data.transform" &&
        n.config?.stateKey === slot.name &&
        n.config?.inputValue?.$kind === "ref"
    );
    if (writer?.config?.inputValue?.path) {
      const srcDesc = resolveSchemaAtPath(writer.config.inputValue.path, workflow);
      if (srcDesc?.type === "array") itemSchema = srcDesc.items;
      else if (srcDesc) itemSchema = srcDesc;
    }
    const desc: TypeDescriptor =
      slot.type === "array" ? { type: "array", items: itemSchema || { type: "any" } } : { type: slot.type };
    const path = `$state.${slot.name}`;
    return {
      id: path,
      label: slot.name,
      path,
      type: slot.type,
      badge: slot.type,
      color: "#9333ea",
      children: buildSchemaChildren(path, desc, undefined, "#9333ea"),
    };
  });

  if (stateItems.length > 0) {
    groups.push({
      groupKey: "workflow_state",
      groupTitle: t("全局状态槽 ($state)"),
      groupSubtitle: t("跨循环协程安全持久化"),
      color: "#9333ea",
      items: stateItems,
    });
  }

  if (workflow.inputs && workflow.inputs.length > 0) {
    groups.push({
      groupKey: "workflow_inputs",
      groupTitle: t("工作流外部入参 ($input)"),
      groupSubtitle: t("启动时动态注入"),
      color: "#0ea5e9",
      items: workflow.inputs.map((inp) => ({
        id: `$input.${inp.name}`,
        label: inp.name,
        path: `$input.${inp.name}`,
        type: inp.type,
        badge: inp.type,
        color: "#0ea5e9",
        samplePreview: formatPreview(inp.default),
      })),
    });
  }

  return groups;
}
