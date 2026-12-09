"""Bounded step previews and short-lived, in-memory replay context."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from playwright.async_api import Page

from geefox_actuator.engine.resolver import resolve_value
from geefox_actuator.engine.scope import ExecutionScope
from geefox_actuator.models.ir import GFlowNode
from geefox_actuator.protocol import get_node_spec_map

CHECKPOINT_TTL_SECONDS = 600
_PRIVATE_KEYS = {
    "apikey", "authorization", "password", "secret", "secretkey", "webhooksecret",
    "smtppassword", "connectionurl", "authheadername", "token", "cookie", "cookies",
    "cookiesjson", "proxyurl", "headers", "extraheaders", "code",
}


def sample_value(
    value: Any,
    depth: int = 4,
    *,
    text_previews: list[dict[str, Any]] | None = None,
    _path: tuple[str | int, ...] = (),
) -> Any:
    """Keep the original types visible while bounding context sent to the model."""
    if isinstance(value, str):
        if len(value) <= 600:
            return value
        if text_previews is not None:
            text_previews.append({"path": list(_path), "originalLength": len(value), "previewLength": 600})
        return value[:600] + "…"
    if isinstance(value, dict):
        if depth <= 0:
            return {"_fieldCount": len(value)}
        return {
            str(key): "[redacted]" if str(key).lower() in _PRIVATE_KEYS else sample_value(
                item, depth - 1, text_previews=text_previews, _path=(*_path, str(key))
            )
            for key, item in list(value.items())[:16]
        }
    if isinstance(value, (tuple, list)):
        if depth <= 0:
            return {"_itemCount": len(value)}
        return [
            sample_value(item, depth - 1, text_previews=text_previews, _path=(*_path, index))
            for index, item in enumerate(value[:3])
        ]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return f"<{type(value).__name__}>"


def inspect_step_inputs(node: GFlowNode, scope: ExecutionScope, page: Page | None,
                        spec: dict[str, Any] | None = None) -> dict[str, Any]:
    spec = spec if spec is not None else get_node_spec_map().get(node.type, {})
    config = {**spec.get("defaultConfig", {}), **node.config}
    configured = {}
    resolved = {}
    for key, value in config.items():
        if key.lower() in _PRIVATE_KEYS:
            continue
        configured[key] = sample_value(value, depth=2)
        try:
            resolved[key] = sample_value(resolve_value(value, scope), depth=2)
        except Exception as exc:
            resolved[key] = {"resolutionError": sample_value(str(exc))}
    loop = scope.to_eval_dict().get("$loop")
    return {
        "configuredInputs": configured,
        "resolvedInputs": resolved,
        "pageBefore": page.url if page else None,
        "iteration": loop.get("index") if isinstance(loop, dict) else None,
        "loopItem": sample_value(loop.get("item"), depth=2) if isinstance(loop, dict) else None,
    }


@dataclass(slots=True)
class StepCheckpoint:
    node_id: str
    parent_id: str | None
    scope: ExecutionScope
    page: Page | None
    page_url: str | None
    created_at: float
    composite_path: tuple[tuple[str, str, str, str | None, dict[str, Any]], ...] = ()
    page_version: str | None = None
    browser_revision: int | None = None

    @property
    def expired(self) -> bool:
        return time.monotonic() - self.created_at >= CHECKPOINT_TTL_SECONDS


class StepReplayError(ValueError):
    """The recorded scope or page cannot be reused for a one-step replay."""
