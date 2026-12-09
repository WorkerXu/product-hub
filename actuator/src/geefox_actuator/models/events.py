"""Execution trace, streaming event, and browser recon models."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal
from pydantic import BaseModel, Field


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


class StepTrace(BaseModel):
    nodeId: str
    slug: str
    nodeType: str
    label: str
    status: Literal["running", "success", "error", "skipped"]
    startedAt: str = Field(default_factory=utc_now_iso)
    durationMs: float = 0.0
    output: Any = None
    error: str | None = None
    pageUrl: str | None = None
    iteration: int | None = None
    diagnostics: dict[str, Any] | None = None
    inputPreview: dict[str, Any] | None = None
    checkpointId: str | None = None
    screenshotArtifact: dict[str, Any] | None = None
    children: list[StepTrace] | None = None
    workerMeta: dict[str, Any] | None = None


class ActuatorEvent(BaseModel):
    event: Literal[
        "run.started",
        "run.completed",
        "run.failed",
        "run.stopped",
        "node.started",
        "node.completed",
        "node.failed",
        "node.skipped",
        "node.paused",
        "node.waiting_human",
        "node.resumed",
        "loop.iteration",
        "item.emitted",
        "viewport.frame",
        "log",
    ]
    runId: str
    sessionId: str | None = None
    nodeId: str | None = None
    slug: str | None = None
    nodeType: str | None = None
    label: str | None = None
    durationMs: float | None = None
    output: Any = None
    error: str | None = None
    pageUrl: str | None = None
    screenshotBase64: str | None = None
    checkpointPrompt: dict[str, Any] | None = None
    message: str | None = None
    timestamp: str = Field(default_factory=utc_now_iso)


class WorkflowRunResult(BaseModel):
    runId: str
    workflowId: str
    status: Literal["completed", "failed", "stopped"]
    durationMs: float
    datasets: dict[str, list[Any]] = Field(default_factory=dict)
    state: dict[str, Any] = Field(default_factory=dict)
    nodeOutputs: dict[str, Any] = Field(default_factory=dict)
    traces: list[StepTrace] = Field(default_factory=list)
    artifacts: list[dict[str, Any]] = Field(default_factory=list)
    error: str | None = None
    dryRunMeta: dict[str, Any] | None = None


class LocatorTestResult(BaseModel):
    matchedCount: int
    usedFallbackIndex: int | None = None
    resolvedSelectorSummary: str
    samples: list[dict[str, Any]] = Field(default_factory=list)
    screenshotBase64: str | None = None
    error: str | None = None
