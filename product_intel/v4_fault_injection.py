"""Deterministic offline A11 fault injection for Product Hub V4 (mock & replay modes).

Injects upstream faults without modifying the scorer, public lexicon, or core
record/replay infrastructure:
  - timeout
  - http_5xx
  - empty_response
  - bad_json
  - schema_reject
  - image_fetch_failed

In `mock` mode, faults are injected directly at the `httpx.AsyncBaseTransport` layer
(both LLM transport and image HTTP transport). In `replay` mode, LLM faults are routed
through a local offline `ModelClient` backed by `FaultInjectingTransport` so they exercise
the exact same strict HTTP/JSON/schema error path without network calls or changes to
`model_client.py` / `replay_bundle.py`.

Zero domain vocabulary is hardcoded in this module.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import json
from pathlib import Path
import random
from typing import Any, Iterator

import httpx

from product_intel.model_client import ModelClient
from product_intel.v4_extractor import _extract_structured_candidates, _has_unconsumed_text
from product_intel.v4_profile import CompiledV4Profile
from product_intel.v4_router import extract_record_fields, route_cpu


A11_FAULT_TYPES: tuple[str, ...] = (
    "timeout",
    "http_5xx",
    "empty_response",
    "bad_json",
    "schema_reject",
    "image_fetch_failed",
)

LLM_FAULT_TYPES: frozenset[str] = frozenset(
    {
        "timeout",
        "http_5xx",
        "http_500",
        "http_503",
        "http_400",
        "empty_response",
        "bad_json",
        "schema_reject",
        "truncation",
    }
)

IMAGE_FAULT_TYPES: frozenset[str] = frozenset({"image_fetch_failed"})

ALL_SUPPORTED_FAULT_TYPES: frozenset[str] = LLM_FAULT_TYPES | IMAGE_FAULT_TYPES


_ACTIVE_RECORD_ID: ContextVar[str | None] = ContextVar("v4_fault_record_id", default=None)
_ACTIVE_FAULT_CONTROLLER: ContextVar["V4FaultController | None"] = ContextVar("v4_fault_controller", default=None)


@dataclass(frozen=True, slots=True)
class V4FaultEntry:
    record_id: str
    fault_type: str
    scope: str = "record"
    attr_code: str | None = None
    target_stage: str | None = None  # "route" | "text_extract" | "image_fetch" | None


@dataclass(slots=True)
class V4FaultPlan:
    entries: list[V4FaultEntry]
    preset: str | None = None
    seed: int | None = None

    def to_attr_eval_manifest(self) -> dict[str, Any]:
        injections: list[dict[str, Any]] = []
        for ent in self.entries:
            row: dict[str, Any] = {
                "record_id": ent.record_id,
                "fault_type": ent.fault_type,
                "scope": ent.scope,
            }
            if ent.attr_code is not None:
                row["attr_code"] = ent.attr_code
            injections.append(row)
        out: dict[str, Any] = {
            "schema_version": "attr-fault-manifest-v3",
            "injections": injections,
        }
        if self.preset:
            out["preset"] = self.preset
        if self.seed is not None:
            out["seed"] = int(self.seed)
        return out

    def write_manifest(self, out_path: str | Path) -> Path:
        p = Path(out_path).expanduser().resolve()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(self.to_attr_eval_manifest(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return p


def load_v4_fault_plan(path: str | Path) -> V4FaultPlan:
    """Load an attr-eval compatible fault manifest JSON file into a V4FaultPlan."""
    p = Path(path).expanduser().resolve()
    raw = json.loads(p.read_text(encoding="utf-8"))
    items = raw.get("injections") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise ValueError(f"Fault manifest {p} must contain an 'injections' list.")
    entries: list[V4FaultEntry] = []
    for idx, entry in enumerate(items):
        if not isinstance(entry, dict):
            raise ValueError(f"Fault manifest entry [{idx}] in {p} must be a JSON object.")
        rid = str(entry.get("record_id") or "").strip()
        ftype = str(entry.get("fault_type") or "").strip()
        scope = str(entry.get("scope") or "record").strip()
        acode = str(entry["attr_code"]).strip() if entry.get("attr_code") else None
        if not rid or not ftype:
            raise ValueError(f"Fault manifest entry [{idx}] requires non-empty record_id and fault_type.")
        if ftype not in ALL_SUPPORTED_FAULT_TYPES:
            raise ValueError(
                f"Unsupported fault_type {ftype!r} at entry [{idx}]; supported={sorted(ALL_SUPPORTED_FAULT_TYPES)}"
            )
        if scope not in ("record", "attribute"):
            raise ValueError(f"Invalid fault scope {scope!r} at entry [{idx}].")
        entries.append(
            V4FaultEntry(
                record_id=rid,
                fault_type=ftype,
                scope=scope,
                attr_code=acode,
                target_stage=str(entry.get("target_stage") or "").strip() or None,
            )
        )
    return V4FaultPlan(
        entries=entries,
        preset=str(raw.get("preset")) if isinstance(raw, dict) and raw.get("preset") else None,
        seed=int(raw["seed"]) if isinstance(raw, dict) and raw.get("seed") is not None else None,
    )


class V4FaultController:
    """Stateful deterministic tracker mapping record_id -> scheduled fault and fired telemetry."""

    def __init__(self, plan: V4FaultPlan) -> None:
        self.plan = plan
        self._by_record: dict[str, V4FaultEntry] = {}
        for ent in plan.entries:
            if ent.record_id in self._by_record:
                raise ValueError(f"Duplicate fault injection scheduled for record_id '{ent.record_id}'.")
            self._by_record[ent.record_id] = ent
        self._fired: dict[str, dict[str, Any]] = {}

    @property
    def injected_record_ids(self) -> set[str]:
        return set(self._by_record.keys())

    def was_fired(self, record_id: str | None) -> bool:
        return bool(record_id and record_id in self._fired)

    def get_entry(self, record_id: str | None) -> V4FaultEntry | None:
        if not record_id:
            return None
        return self._by_record.get(record_id)

    def peek_llm_fault(self, record_id: str | None) -> V4FaultEntry | None:
        ent = self.get_entry(record_id)
        if ent is None or ent.fault_type not in LLM_FAULT_TYPES:
            return None
        return ent

    def consume_llm_fault(self, record_id: str | None, *, via: str = "transport") -> V4FaultEntry | None:
        ent = self.peek_llm_fault(record_id)
        if ent is None:
            return None
        self._fired[ent.record_id] = {
            "record_id": ent.record_id,
            "fault_type": ent.fault_type,
            "scope": ent.scope,
            "via": via,
        }
        return ent

    def peek_image_fault(self, record_id: str | None) -> V4FaultEntry | None:
        ent = self.get_entry(record_id)
        if ent is None or ent.fault_type not in IMAGE_FAULT_TYPES:
            return None
        return ent

    def consume_image_fault(self, record_id: str | None, *, via: str = "image_transport") -> V4FaultEntry | None:
        ent = self.peek_image_fault(record_id)
        if ent is None:
            return None
        self._fired[ent.record_id] = {
            "record_id": ent.record_id,
            "fault_type": ent.fault_type,
            "scope": ent.scope,
            "via": via,
        }
        return ent

    def summary(self) -> dict[str, Any]:
        planned = len(self._by_record)
        fired = len(self._fired)
        unfired = sorted(set(self._by_record.keys()) - set(self._fired.keys()))
        by_type: dict[str, dict[str, int]] = {}
        for rid, ent in self._by_record.items():
            b = by_type.setdefault(ent.fault_type, {"planned": 0, "fired": 0})
            b["planned"] += 1
            if rid in self._fired:
                b["fired"] += 1
        return {
            "preset": self.plan.preset,
            "seed": self.plan.seed,
            "plannedCount": planned,
            "firedCount": fired,
            "allFired": fired == planned,
            "unfiredRecordIds": unfired,
            "byFaultType": dict(sorted(by_type.items())),
        }


def get_active_fault_record_id() -> str | None:
    return _ACTIVE_RECORD_ID.get()


def get_active_fault_controller() -> V4FaultController | None:
    return _ACTIVE_FAULT_CONTROLLER.get()


@contextmanager
def fault_record_scope(record_id: str, controller: V4FaultController | None) -> Iterator[None]:
    """Bind current async task's record_id and fault controller via ContextVars."""
    tok_r = _ACTIVE_RECORD_ID.set(str(record_id or ""))
    tok_c = _ACTIVE_FAULT_CONTROLLER.set(controller)
    try:
        yield
    finally:
        _ACTIVE_FAULT_CONTROLLER.reset(tok_c)
        _ACTIVE_RECORD_ID.reset(tok_r)


def _build_llm_fault_outcome(fault_type: str, request: httpx.Request) -> httpx.Response:
    """Synthesize a deterministic upstream HTTP fault or malformed response for strict ModelClient."""
    if fault_type == "timeout":
        raise httpx.ReadTimeout(f"Injected A11 timeout fault on {request.url}", request=request)
    if fault_type in ("http_5xx", "http_503"):
        return httpx.Response(503, text="Injected A11 503 service unavailable", request=request)
    if fault_type == "http_500":
        return httpx.Response(500, text="Injected A11 500 internal server error", request=request)
    if fault_type == "http_400":
        return httpx.Response(400, text="Injected A11 400 schema rejection", request=request)
    if fault_type == "empty_response":
        return httpx.Response(
            200,
            json={
                "id": "cmpl_a11_empty",
                "object": "chat.completion",
                "model": "fault_injected",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": ""}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 0, "total_tokens": 10},
            },
            request=request,
        )
    if fault_type == "bad_json":
        return httpx.Response(
            200,
            json={
                "id": "cmpl_a11_bad_json",
                "object": "chat.completion",
                "model": "fault_injected",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": '{"malformed_json": '},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
            request=request,
        )
    if fault_type == "schema_reject":
        return httpx.Response(
            200,
            json={
                "id": "cmpl_a11_schema_reject",
                "object": "chat.completion",
                "model": "fault_injected",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": '{"__unexpected_schema_violation__": true}'},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 8, "total_tokens": 18},
            },
            request=request,
        )
    if fault_type == "truncation":
        return httpx.Response(
            200,
            json={
                "id": "cmpl_a11_truncation",
                "object": "chat.completion",
                "model": "fault_injected",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": '{"truncated": true}'},
                        "finish_reason": "length",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
            },
            request=request,
        )
    raise ValueError(f"Unsupported LLM fault type: {fault_type!r}")


class FaultInjectingTransport(httpx.AsyncBaseTransport):
    """httpx transport wrapper that deterministically injects LLM faults per active record_id."""

    def __init__(
        self,
        inner: httpx.AsyncBaseTransport | None,
        controller: V4FaultController,
    ) -> None:
        self._inner = inner
        self._controller = controller

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        rid = get_active_fault_record_id()
        ent = self._controller.consume_llm_fault(rid, via="http_transport")
        if ent is not None:
            return _build_llm_fault_outcome(ent.fault_type, request)
        if self._inner is None:
            raise RuntimeError(f"FaultInjectingTransport invoked without inner transport for non-faulted record '{rid}'.")
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        if self._inner is not None:
            await self._inner.aclose()


_SYNTHETIC_OK_PNG_BYTES: bytes | None = None


def _get_synthetic_ok_png_bytes() -> bytes:
    """Lazily generate a valid 128x128 RGB PNG for offline mock non-faulted image fetches."""
    global _SYNTHETIC_OK_PNG_BYTES
    if _SYNTHETIC_OK_PNG_BYTES is None:
        from io import BytesIO
        from PIL import Image

        buf = BytesIO()
        Image.new("RGB", (128, 128), color=(180, 180, 180)).save(buf, format="PNG")
        _SYNTHETIC_OK_PNG_BYTES = buf.getvalue()
    return _SYNTHETIC_OK_PNG_BYTES


class FaultInjectingImageTransport(httpx.AsyncBaseTransport):
    """httpx image transport wrapper that deterministically injects image_fetch_failed faults."""

    def __init__(
        self,
        inner: httpx.AsyncBaseTransport | None,
        controller: V4FaultController,
    ) -> None:
        self._inner = inner
        self._controller = controller

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        rid = get_active_fault_record_id()
        ent = self._controller.consume_image_fault(rid, via="image_transport")
        if ent is not None:
            return httpx.Response(503, text=f"Injected A11 image_fetch_failed (503) for '{rid}'", request=request)
        if self._inner is None:
            return httpx.Response(
                200,
                content=_get_synthetic_ok_png_bytes(),
                headers={"content-type": "image/png"},
                request=request,
            )
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        if self._inner is not None:
            await self._inner.aclose()


class FaultInjectingModelClient:
    """Replay-compatible ModelClient proxy that routes faulted records through real strict ModelClient parsing."""

    def __init__(self, inner: ModelClient, controller: V4FaultController) -> None:
        self._inner = inner
        self._controller = controller
        self._fault_transport = FaultInjectingTransport(None, controller)
        offline_settings = dict(inner.settings or {})
        if isinstance(offline_settings.get("defaultModel"), dict):
            offline_settings["defaultModel"] = {
                **offline_settings["defaultModel"],
                "baseUrl": "http://fault-inject.offline.local/v1",
            }
        if isinstance(offline_settings.get("advancedModel"), dict) and offline_settings["advancedModel"].get("enabled"):
            offline_settings["advancedModel"] = {
                **offline_settings["advancedModel"],
                "baseUrl": "http://fault-inject.offline.local/v1",
            }
        self._fault_client = ModelClient(
            settings=offline_settings,
            transport=self._fault_transport,
            replay_mode="off",
            pool_transport=True,
        )

    @property
    def replay_mode(self) -> Any:
        return self._inner.replay_mode

    @property
    def replay_db_path(self) -> Any:
        return self._inner.replay_db_path

    @property
    def replay_bundle(self) -> Any:
        return self._inner.replay_bundle

    @property
    def settings(self) -> dict[str, Any]:
        return self._inner.settings

    def has_secondary_model(self) -> bool:
        return self._inner.has_secondary_model()

    async def chat_completion(self, *args: Any, **kwargs: Any) -> Any:
        rid = get_active_fault_record_id()
        if self._controller.peek_llm_fault(rid) is not None:
            return await self._fault_client.chat_completion(*args, **kwargs)
        return await self._inner.chat_completion(*args, **kwargs)

    async def aclose(self) -> None:
        try:
            await self._fault_client.aclose()
        finally:
            await self._inner.aclose()


def _extract_id_ds_payload(raw: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    rid = str(raw.get("recordId") or raw.get("id") or raw.get("record_id") or "").strip()
    ds = str(raw.get("sourceDataset") or raw.get("datasetName") or raw.get("dataset_name") or "").strip()
    item = raw.get("item") if isinstance(raw.get("item"), dict) else (raw.get("payload") if isinstance(raw.get("payload"), dict) else raw)
    v4_rec: dict[str, Any] = {
        "recordId": rid,
        "sourceDataset": ds,
        "item": item if isinstance(item, dict) else None,
        "images": list(raw.get("images") or []),
    }
    if raw.get("text"):
        v4_rec["text"] = str(raw["text"])
    return rid, ds, v4_rec


def build_a11_fault_plan(
    compiled: CompiledV4Profile,
    records: list[dict[str, Any]],
    *,
    use_images: bool = True,
    fault_types: tuple[str, ...] | list[str] = A11_FAULT_TYPES,
    count_per_type: int = 1,
    seed: int = 42,
    preset: str = "a11",
) -> V4FaultPlan:
    """Deterministically plan A11 fault injections onto records guaranteed to trigger the targeted call."""
    types_clean = [str(t).strip() for t in fault_types if str(t).strip()]
    for ft in types_clean:
        if ft not in ALL_SUPPORTED_FAULT_TYPES:
            raise ValueError(f"Unsupported fault type {ft!r}; supported={sorted(ALL_SUPPORTED_FAULT_TYPES)}")
    n_per = max(1, int(count_per_type))
    route_hints = [str(h) for h in (compiled.route_attr.get("sourceFieldHints") or []) if str(h)]

    image_route_ids: list[str] = []
    llm_route_ids: list[str] = []
    llm_extract_ids: list[str] = []

    for raw in records:
        rid, ds, v4_rec = _extract_id_ds_payload(raw)
        if not rid:
            continue
        binding = compiled.bindings_by_dataset.get(ds) if ds else None
        field_texts, nested_kv, rec_imgs = extract_record_fields(v4_rec, binding)
        all_imgs = [im for im in [*(v4_rec.get("images") or []), *rec_imgs] if im]
        cpu_res = route_cpu(compiled, v4_rec, field_texts, nested_kv, binding)
        if not cpu_res["resolved"]:
            llm_route_ids.append(rid)
            if use_images and cpu_res.get("needImage") and all_imgs:
                image_route_ids.append(rid)
            continue
        cat = str(cpu_res["category"])
        branch = compiled.branches_by_category.get(cat)
        if branch is None or branch.terminal:
            continue
        cands, consumed, rej_fields = _extract_structured_candidates(
            compiled, branch, v4_rec.get("item"), field_texts, nested_kv, binding
        )
        locked = {c for c, v in cands.items() if v.get("locked")}
        pending = [a for a in branch.effective_attrs if str(a["code"]) not in locked]
        if pending and _has_unconsumed_text(field_texts, cands, consumed, rej_fields, branch, binding, route_hints):
            llm_extract_ids.append(rid)

    rng = random.Random(int(seed))
    img_pool = sorted(set(image_route_ids))
    route_pool = sorted(set(llm_route_ids))
    extract_pool = sorted(set(llm_extract_ids))
    rng.shuffle(img_pool)
    rng.shuffle(route_pool)
    rng.shuffle(extract_pool)

    used: set[str] = set()
    entries: list[V4FaultEntry] = []

    # Assign image faults first so they get priority over visual-routing records
    if "image_fetch_failed" in types_clean:
        picked_img: list[str] = []
        for rid in img_pool:
            if rid not in used:
                used.add(rid)
                picked_img.append(rid)
                if len(picked_img) >= n_per:
                    break
        if len(picked_img) < n_per:
            raise ValueError(
                f"Cannot plan {n_per} 'image_fetch_failed' fault(s): only {len(picked_img)} record(s) trigger "
                f"visual routing with an image (use_images={use_images}). Pass --images and ensure the input "
                f"set contains at least {n_per} ambiguous record(s) with images."
            )
        for rid in picked_img:
            entries.append(
                V4FaultEntry(
                    record_id=rid,
                    fault_type="image_fetch_failed",
                    scope="record",
                    target_stage="image_fetch",
                )
            )

    # Interleave route_pool and extract_pool so LLM faults test BOTH 4B routing and 9B extraction when available
    llm_candidates: list[tuple[str, str]] = []
    ri = 0
    ei = 0
    while ri < len(route_pool) or ei < len(extract_pool):
        if ei < len(extract_pool):
            llm_candidates.append((extract_pool[ei], "text_extract"))
            ei += 1
        if ri < len(route_pool):
            llm_candidates.append((route_pool[ri], "route"))
            ri += 1

    llm_types = [t for t in types_clean if t != "image_fetch_failed"]
    for ft in llm_types:
        picked = 0
        for rid, stage in llm_candidates:
            if rid in used:
                continue
            used.add(rid)
            entries.append(
                V4FaultEntry(
                    record_id=rid,
                    fault_type=ft,
                    scope="record",
                    target_stage=stage,
                )
            )
            picked += 1
            if picked >= n_per:
                break
        if picked < n_per:
            raise ValueError(
                f"Cannot plan {n_per} '{ft}' fault(s): insufficient eligible records triggering LLM calls "
                f"(found {len(llm_candidates)} total eligible LLM records, {len(used)} already assigned)."
            )

    # Deterministic manifest order: preserve requested fault_types order
    type_order = {ft: idx for idx, ft in enumerate(types_clean)}
    entries.sort(key=lambda e: (type_order.get(e.fault_type, 999), e.record_id))
    return V4FaultPlan(entries=entries, preset=preset, seed=int(seed))
