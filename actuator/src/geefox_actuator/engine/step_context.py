"""Resolve prerequisite paths and reuse live state for interactive step runs."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any

from geefox_actuator.engine.compiler import CompiledWorkflow, compile_workflow
from geefox_actuator.engine.debug import StepCheckpoint
from geefox_actuator.models.ir import GFlowNode, GFlowWorkflow


@dataclass(slots=True)
class StepBoundary:
    checkpoint: StepCheckpoint
    signature: tuple[Any, ...]
    handle: str
    browser_revision: int


@dataclass(slots=True)
class StepHistory:
    workflow_id: str
    inputs: dict[str, Any]
    boundaries: dict[str, StepBoundary] = field(default_factory=dict)

    def remember(self, boundary: StepBoundary) -> None:
        key = boundary.checkpoint.node_id
        self.boundaries.pop(key, None)
        self.boundaries[key] = boundary
        if len(self.boundaries) > 20:
            self.boundaries.pop(next(iter(self.boundaries)))


def parent_scopes(compiled: CompiledWorkflow, node_id: str) -> set[str | None]:
    scopes: set[str | None] = {None}
    node = compiled.nodes_by_id[node_id]
    while node.parentId and node.parentId not in scopes:
        scopes.add(node.parentId)
        parent = compiled.nodes_by_id.get(node.parentId)
        if parent is None:
            break
        node = parent
    return scopes


def step_path(compiled: CompiledWorkflow, node_id: str, *, include_target_body: bool = True) -> set[str]:
    """Collect routing ancestors plus complete bodies of prerequisite containers."""
    containing = parent_scopes(compiled, node_id)
    path: set[str] = set()
    pending = [node_id]
    while pending:
        key = pending.pop()
        if key in path or key not in compiled.nodes_by_id:
            continue
        path.add(key)
        node = compiled.nodes_by_id[key]
        if node.parentId:
            pending.append(node.parentId)
        for edge in compiled.incoming.get(key, []):
            handle = edge.sourceHandle or "out"
            if handle in ("default", "next", "output"):
                handle = "out"
            if key in compiled.next_targets(edge.source, handle) or (
                handle in ("body", "try") and key in compiled.container_entry_ids(edge.source)
            ):
                pending.append(edge.source)
        if key not in containing and (key != node_id or include_target_body):
            pending.extend(child.id for child in compiled.children_by_parent.get(key, []) if not child.disabled)
    return path


def step_signature(compiled: CompiledWorkflow, path: set[str]) -> tuple[Any, ...]:
    workflow = compiled.workflow
    declarations = ([item.model_dump() for item in workflow.inputs],
                    [item.model_dump() for item in workflow.stateSchema])
    nodes = [compiled.nodes_by_id[key].model_dump(exclude={"position", "width", "height", "label"})
             for key in sorted(path)]
    edges = [(edge.source, edge.sourceHandle, edge.target) for edge in workflow.edges
             if edge.source in path and edge.target in path]
    container_entries = [compiled.container_entry_ids(key) for key in sorted(path)
                         if key in compiled.children_by_parent]
    return declarations, nodes, edges, container_entries


def picker_navigation(workflow: GFlowWorkflow, node_id: str) -> GFlowNode | None:
    """Find the page opener that supplies a node's preview, including unfinished canvases."""
    compiled = compile_workflow(workflow)
    target = compiled.nodes_by_id.get(node_id)
    if target is None:
        return None

    scopes = parent_scopes(compiled, node_id)

    def opens_page(node: GFlowNode) -> bool:
        return not node.disabled and (
            (node.type == "page.navigate" and node.config.get("action", "goto") == "goto")
            or (node.id in scopes and node.type == "page.tab_scope" and node.config.get("mode", "newTab") == "newTab")
        )

    pending = deque([target.id])
    visited: set[str] = set()
    while pending:
        current = compiled.nodes_by_id.get(pending.popleft())
        if current is None or current.id in visited:
            continue
        visited.add(current.id)
        if current.id != target.id and opens_page(current):
            return current
        for edge in compiled.incoming.get(current.id, ()):
            if current.id in compiled.next_targets(edge.source, edge.sourceHandle or "out"):
                pending.append(edge.source)
        if current.parentId:
            pending.append(current.parentId)

    # A newly placed, unconnected node can still use the last page navigation in its scope.
    if compiled.incoming.get(target.id):
        return None
    earlier = workflow.nodes[:workflow.nodes.index(target)]
    return next((node for node in reversed(earlier)
                 if node.parentId == target.parentId and node.type == "page.navigate" and opens_page(node)), None)


class StepReached(Exception):
    """Interrupt an interactive prefix after the target has executed."""
