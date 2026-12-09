"""Pydantic v2 models for GFlow IR v1."""

from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field


class FallbackLocator(BaseModel):
    model_config = ConfigDict(extra="allow")

    strategy: Literal["css", "xpath", "role", "text", "label", "placeholder", "testId"] = "css"
    selector: str = ""
    roleName: str = ""
    exact: bool = False


class SmartLocator(BaseModel):
    model_config = ConfigDict(extra="allow")

    strategy: Literal["css", "xpath", "role", "text", "label", "placeholder", "testId"] = "css"
    selector: str = ""
    roleName: str = ""
    exact: bool = False
    frameChain: list[str] = Field(default_factory=list)
    withinScope: Literal["page", "loopElement"] = "page"
    hasText: str = ""
    hasSelector: str = ""
    visibleOnly: bool = False
    nth: Literal["first", "last", "index", "all"] = "first"
    index: int = 0
    fallbacks: list[FallbackLocator] = Field(default_factory=list)


class RuntimePolicy(BaseModel):
    model_config = ConfigDict(extra="allow")

    timeoutMs: int = 30000
    retryCount: int = 0
    retryBackoffMs: int = 1000
    onError: Literal["fail", "continue_with_null", "fallback_value"] = "fail"
    fallbackValue: Any = None
    jitterDelayMs: list[int] | None = None


class Position(BaseModel):
    x: float = 0.0
    y: float = 0.0


class TypeDescriptor(BaseModel):
    model_config = ConfigDict(extra="allow")

    type: Literal["string", "number", "boolean", "object", "array", "url", "any"] = "any"
    items: TypeDescriptor | None = None
    properties: list[FieldSchema] = Field(default_factory=list)


class FieldSchema(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str
    type: Literal["string", "number", "boolean", "object", "array", "url", "any"] = "string"
    description: str = ""
    required: bool = False
    default: Any = None
    items: TypeDescriptor | None = None
    properties: list[FieldSchema] = Field(default_factory=list)


class StateSlotDef(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str
    type: Literal["array", "object", "string", "number", "boolean"] = "array"
    initialValue: Any = None


class GFlowNode(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    slug: str
    type: str
    packageDigest: str | None = None
    label: str
    parentId: str | None = None
    position: Position = Field(default_factory=Position)
    width: float | None = None
    height: float | None = None
    disabled: bool = False
    config: dict[str, Any] = Field(default_factory=dict)
    policy: RuntimePolicy = Field(default_factory=RuntimePolicy)
    outputSchemaOverride: TypeDescriptor | None = None


class GFlowEdge(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    source: str
    target: str
    sourceHandle: str = "out"
    targetHandle: str = "in"
    label: str = ""


class GFlowWorkflow(BaseModel):
    model_config = ConfigDict(extra="allow")

    version: str = "1.0"
    id: str = "workflow_default"
    name: str = "Untitled Crawler Workflow"
    description: str = ""
    inputs: list[FieldSchema] = Field(default_factory=list)
    stateSchema: list[StateSlotDef] = Field(default_factory=list)
    nodes: list[GFlowNode] = Field(default_factory=list)
    edges: list[GFlowEdge] = Field(default_factory=list)
