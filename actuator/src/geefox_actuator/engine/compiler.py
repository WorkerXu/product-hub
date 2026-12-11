"""GFlow IR Graph Compiler & Static Validator.

Modified 2026-12-09 for Product Hub: added `workflow_requires_browser()` helper
for browser-optional execution decoupling.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from geefox_actuator.models.ir import GFlowEdge, GFlowNode, GFlowWorkflow
from geefox_actuator.protocol import get_node_spec_map

_BROWSER_NODE_PREFIXES = ("page.", "interact.", "extract.", "cloak.")
_BROWSER_LOOP_MODES = frozenset({
    "whileNextExists",
    "whileElementExists",
    "forEachElement",
    "scrollToBottom",
})


def workflow_requires_browser(
    workflow_raw: GFlowWorkflow | dict[str, Any],
    *,
    node_specs: dict[str, dict[str, Any]] | None = None,
) -> bool:
    """Return True only when the workflow requires a browser runtime."""
    if isinstance(workflow_raw, dict) and str(workflow_raw.get("kind") or "").strip() == "code_flow":
        return False
    workflow = (
        workflow_raw
        if isinstance(workflow_raw, GFlowWorkflow)
        else GFlowWorkflow.model_validate(workflow_raw)
    )
    enabled_nodes = [node for node in workflow.nodes if not node.disabled]
    settings_mode = str((workflow.settings or {}).get("browserMode") or "").strip().lower()
    if settings_mode == "none":
        return False
    if settings_mode in ("always", "eager"):
        return True
    start_node = next((node for node in enabled_nodes if node.type == "flow.start"), None)
    if start_node is not None:
        browser_mode = str((start_node.config or {}).get("browserMode") or "lazy").strip().lower()
        if browser_mode == "none":
            return False
        if browser_mode in ("always", "eager"):
            return True

    specs = node_specs or {}
    for node in enabled_nodes:
        ntype = node.type
        cfg = node.config or {}
        if ntype.startswith(_BROWSER_NODE_PREFIXES):
            return True
        if ntype in ("wait.assert", "control.human_checkpoint"):
            return True
        if ntype == "wait.until":
            wait_mode = str(cfg.get("waitMode") or "selectorState").strip()
            if wait_mode != "delay":
                return True
        elif ntype == "code.script":
            runtime = str(cfg.get("runtime") or "browserJs").strip()
            if runtime != "purePython":
                return True
        elif ntype == "control.loop":
            loop_mode = str(cfg.get("loopMode") or "forEachData").strip()
            if loop_mode in _BROWSER_LOOP_MODES:
                return True
        elif ntype == "product.extract_and_group":
            continue
        elif ntype.startswith("custom."):
            spec = specs.get(ntype) or {}
            if spec.get("requiresPage") is True:
                return True
    return False


class LoopBreakSignal(Exception):
    def __init__(self, reason: str = "") -> None:
        super().__init__(reason)
        self.reason = reason


class LoopContinueSignal(Exception):
    def __init__(self, reason: str = "") -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class CompiledWorkflow:
    workflow: GFlowWorkflow
    nodes_by_id: dict[str, GFlowNode] = field(default_factory=dict)
    outgoing: dict[str, list[GFlowEdge]] = field(default_factory=dict)
    incoming: dict[str, list[GFlowEdge]] = field(default_factory=dict)
    children_by_parent: dict[str | None, list[GFlowNode]] = field(default_factory=dict)
    entry_node_id: str | None = None
    warnings: list[str] = field(default_factory=list)

    def next_targets(self, node_id: str, handle: str = "out") -> list[str]:
        edges = self.outgoing.get(node_id, [])
        # Do not follow edges crossing into a child container via "body"/"try" when looking for "out"
        matched = [
            e.target
            for e in edges
            if (e.sourceHandle or "out") == handle
            or (handle == "out" and (e.sourceHandle in ("", "default", "next", "output")))
        ]
        # Filter out children whose parentId differs from current node's parentId unless handle explicitly routes out
        cur_node = self.nodes_by_id.get(node_id)
        cur_parent = cur_node.parentId if cur_node else None
        result: list[str] = []
        for tid in matched:
            tnode = self.nodes_by_id.get(tid)
            if tnode and tnode.parentId == cur_parent:
                result.append(tid)
            elif handle in ("catch", "if_true", "else"):
                result.append(tid)
        return result

    def container_entry_ids(self, container_id: str) -> list[str]:
        children = [n for n in self.children_by_parent.get(container_id, []) if not n.disabled]
        if children:
            child_ids = {c.id for c in children}
            has_sibling_incoming = {
                e.target
                for e in self.workflow.edges
                if e.source in child_ids and e.target in child_ids
            }
            roots = [c for c in children if c.id not in has_sibling_incoming]
            roots.sort(key=lambda n: (n.position.y, n.position.x))
            return [r.id for r in roots]

        # Fallback: support explicit edge with sourceHandle in ("body", "try")
        edges = self.outgoing.get(container_id, [])
        return [e.target for e in edges if e.sourceHandle in ("body", "try")]


def compile_workflow(workflow: GFlowWorkflow, extension_types: set[str] | None = None) -> CompiledWorkflow:
    known_types = get_node_spec_map().keys() | (extension_types or set())
    compiled = CompiledWorkflow(workflow=workflow)

    seen_slugs: set[str] = set()
    for node in workflow.nodes:
        compiled.nodes_by_id[node.id] = node
        compiled.children_by_parent.setdefault(node.parentId, []).append(node)
        if node.type not in known_types:
            compiled.warnings.append(f"Unknown node type '{node.type}' on node '{node.id}'.")
        if node.slug in seen_slugs:
            compiled.warnings.append(f"Duplicate node slug '{node.slug}'; downstream references may shadow.")
        seen_slugs.add(node.slug)

    for edge in workflow.edges:
        if edge.source in compiled.nodes_by_id and edge.target in compiled.nodes_by_id:
            compiled.outgoing.setdefault(edge.source, []).append(edge)
            compiled.incoming.setdefault(edge.target, []).append(edge)

    top_nodes = [n for n in compiled.children_by_parent.get(None, []) if not n.disabled]
    start_nodes = [n for n in top_nodes if n.type == "flow.start"]
    if start_nodes:
        compiled.entry_node_id = start_nodes[0].id
    elif top_nodes:
        top_ids = {n.id for n in top_nodes}
        targets = {e.target for e in workflow.edges if e.source in top_ids and e.target in top_ids}
        roots = [n for n in top_nodes if n.id not in targets]
        roots.sort(key=lambda n: (n.position.x, n.position.y))
        compiled.entry_node_id = roots[0].id if roots else top_nodes[0].id

    return compiled
