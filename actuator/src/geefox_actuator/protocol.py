"""Protocol loader for shared GFlow JSON schemas and node specifications."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any


def _find_protocol_dir() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "protocol"
        if (candidate / "node-specs.json").exists():
            return candidate
    raise FileNotFoundError("Could not locate 'protocol/node-specs.json' in parent directories.")


@lru_cache(maxsize=1)
def load_node_specs() -> dict[str, Any]:
    path = _find_protocol_dir() / "node-specs.json"
    return json.loads(path.read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def get_node_spec_map() -> dict[str, dict[str, Any]]:
    specs = load_node_specs()
    return {node["type"]: node for node in specs.get("nodes", [])}


@lru_cache(maxsize=1)
def load_workflow_schema() -> dict[str, Any]:
    path = _find_protocol_dir() / "gflow.v1.schema.json"
    return json.loads(path.read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def load_workflow_templates() -> dict[str, Any]:
    path = _find_protocol_dir() / "workflow-templates.json"
    return json.loads(path.read_text(encoding="utf-8"))
