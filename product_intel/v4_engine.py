"""Product Hub Attribute Engine V4 (M1: Routing + Structured/Text Extraction + Strict Fault Handling).

Zero domain vocabulary is hardcoded anywhere in the V4 engine. All routing rules,
category definitions, attribute contracts, unit conversions, refinement families,
and coarse derivation dictionaries come strictly from the compiled V4 profile.
"""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
import time
from typing import Any

import httpx

from product_intel.extractor import compute_content_hash
from product_intel.model_client import ModelClient, ModelClientError, ModelReplayMissError
from product_intel.replay_bundle import (
    ReplayError,
    get_active_replay_context,
    logical_call_scope,
)
from product_intel.store import ProductIntelStore
from product_intel.v4_extractor import extract_branch_attributes_v4
from product_intel.v4_fault_injection import V4FaultController, fault_record_scope
from product_intel.v4_profile import CompiledV4Profile
from product_intel.v4_router import extract_record_fields, route_record_v4


class _InjectedFaultAbort(Exception):
    """Internal control-flow signal when an explicit A11 fault intentionally aborts a replay record early."""

    def __init__(self, cause: ModelClientError) -> None:
        super().__init__(str(cause))
        self.cause = cause


def _compact_v4_semantic_result(res: dict[str, Any]) -> dict[str, Any]:
    """Deterministic, timing-free semantic summary for replay parity checks."""
    route_trace = (res.get("trace") or {}).get("route") or {}
    return {
        "recordId": res.get("recordId"),
        "status": res.get("status"),
        "category": res.get("category"),
        "attributes": res.get("attributes") or {},
        "groups": res.get("groups") or {},
        "calls": res.get("calls") or {},
        "errorType": res.get("errorType"),
        "failedStep": res.get("failedStep"),
        "routeMethod": route_trace.get("method"),
        "imageNote": ((route_trace.get("trace") or {}).get("imageNote") if isinstance(route_trace.get("trace"), dict) else None),
        "imageProcessedSha256": (
            (route_trace.get("trace") or {}).get("imageProcessedSha256")
            if isinstance(route_trace.get("trace"), dict)
            else None
        ),
    }


def _first_non_empty_str(mapping: dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        val = mapping.get(key)
        if val is None or isinstance(val, bool):
            continue
        s = str(val).strip()
        if s:
            return s
    return ""


async def run_single_v4(
    *,
    compiled: CompiledV4Profile,
    record: dict[str, Any],
    model_client: ModelClient,
    http_client: httpx.AsyncClient | None = None,
    sem_primary: asyncio.Semaphore | None = None,
    sem_secondary: asyncio.Semaphore | None = None,
    allow_visual_routing: bool = True,
    store: ProductIntelStore | None = None,
    persist_result: bool = False,
    job_id: str | None = None,
    fault_controller: V4FaultController | None = None,
    strict_image_faults: bool = False,
) -> dict[str, Any]:
    """Run V4 M1 single-record path: binding -> route -> branch structured/text extraction -> strict fault handling."""
    t0 = time.perf_counter()
    record_id = _first_non_empty_str(record, ("recordId", "id", "record_id"))
    source_dataset = _first_non_empty_str(record, ("sourceDataset", "datasetName", "dataset_name", "source_dataset"))
    binding = compiled.bindings_by_dataset.get(source_dataset) if source_dataset else None

    field_texts, nested_kv, images = extract_record_fields(record, binding)
    raw_item = record.get("item") if isinstance(record.get("item"), dict) else None
    raw_exp_img_shas = record.get("expectedImageSha256ByIndex")
    if raw_exp_img_shas is None:
        raw_exp_img_shas = record.get("expected_image_sha256_by_index")
    expected_img_shas: dict[int, str] | None = (
        {
            int(k): str(v).strip()
            for k, v in raw_exp_img_shas.items()
            if v is not None and str(v).strip()
        }
        if isinstance(raw_exp_img_shas, dict)
        else None
    )
    content_hash = compute_content_hash(
        profile_id=compiled.profile_id,
        profile_version=compiled.profile_version,
        text="\n".join(f"{k}: {v}" for k, v in field_texts.items()),
        images=images,
        item=raw_item,
    )

    calls_4b = 0
    calls_4b_text = 0
    calls_4b_image = 0
    calls_9b_text = 0
    call_tracker: dict[str, int] = {
        "calls9bText": 0,
        "calls9bVisual": 0,
        "calls4b": 0,
        "calls4bText": 0,
        "calls4bImage": 0,
    }
    failed_step: str | None = None

    bundle = getattr(model_client, "replay_bundle", None)
    need_scope = bundle is not None and get_active_replay_context() is None
    if need_scope:
        if not record_id:
            raise ValueError("Record is missing required id/recordId/record_id in record/replay mode.")
        frozen_input: dict[str, Any] = {
            "id": record_id,
            "datasetName": source_dataset,
            "payload": raw_item if isinstance(raw_item, dict) else {"text": record.get("text") or ""},
            "images": list(images),
        }
        if not isinstance(raw_item, dict) and record.get("text"):
            frozen_input["text"] = str(record.get("text") or "")
        if expected_img_shas is not None:
            frozen_input["expectedImageSha256ByIndex"] = {str(k): v for k, v in expected_img_shas.items()}
        scope_cm: Any = bundle.record_scope(
            record_id,
            input_record=frozen_input,
            dataset_name=source_dataset,
            expected_image_sha256_by_index=expected_img_shas,
            auto_commit=False,
        )
    else:
        scope_cm = nullcontext(None)

    def _build_failed_result(exc: ModelClientError) -> dict[str, Any]:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        err_type = getattr(exc, "error_type", "client_error")
        err_msg = str(exc)
        eff_calls_4b = max(calls_4b, int(call_tracker.get("calls4b", 0)))
        eff_calls_4b_text = max(calls_4b_text, int(call_tracker.get("calls4bText", 0)))
        eff_calls_4b_image = max(calls_4b_image, int(call_tracker.get("calls4bImage", 0)))
        eff_calls_9b_text = max(calls_9b_text, int(call_tracker.get("calls9bText", 0)))

        failed_result: dict[str, Any] = {
            "recordId": record_id,
            "sourceDataset": source_dataset,
            "status": "failed",
            "category": "FAILED",
            "attributes": {},
            "groups": {},
            "matchedNodePath": [],
            "errorType": err_type,
            "failedStep": failed_step or "unknown",
            "errorMessage": err_msg,
            "calls": {
                "calls9bText": eff_calls_9b_text,
                "calls9bVisual": 0,
                "calls4b": eff_calls_4b,
                "calls4bText": eff_calls_4b_text,
                "calls4bImage": eff_calls_4b_image,
            },
            "spanStats": {"checked": 0, "directHit": 0, "fallbackHit": 0, "rejected": 0, "byAttr": {}},
            "contentHash": content_hash,
            "latencyMs": elapsed_ms,
            "trace": {
                "engine": "v4",
                "profileDigests": compiled.digests,
                "jobId": job_id,
                "failedStep": failed_step,
                "errorType": err_type,
                "errorMessage": err_msg,
            },
        }
        if persist_result and store is not None:
            saved = store.save_item(
                profile_id=compiled.profile_id,
                profile_version=compiled.profile_version,
                input_text="\n".join(f"{k}: {v}" for k, v in field_texts.items()),
                input_images=images,
                attributes={},
                groups={},
                discovered_attributes=[],
                trace=failed_result["trace"],
                content_hash=content_hash,
                image_triggered=False,
                matched_node_path=[],
                source_dataset=source_dataset or None,
                source_record_id=record_id or None,
                status="failed",
                error_message=f"[{failed_step}:{err_type}] {err_msg}",
            )
            failed_result["itemId"] = saved["id"]
        return failed_result

    fault_cm: Any = fault_record_scope(record_id, fault_controller) if fault_controller is not None else nullcontext()

    try:
        with fault_cm, scope_cm as replay_ctx:
            try:
                # Stage 1: Primary sale-object routing (CPU first, at most 1x 4B)
                failed_step = "route"
                route_res = await route_record_v4(
                    compiled=compiled,
                    record=record,
                    field_texts=field_texts,
                    nested_kv=nested_kv,
                    images=images,
                    binding=binding,
                    model_client=model_client,
                    http_client=http_client,
                    sem_secondary=sem_secondary,
                    allow_visual_routing=allow_visual_routing,
                    strict_image_faults=strict_image_faults,
                    call_tracker=call_tracker,
                )
                calls_4b = int(route_res.get("calls4b") or 0)
                calls_4b_text = int(route_res.get("calls4bText") or 0)
                calls_4b_image = int(route_res.get("calls4bImage") or 0)
                category = str(route_res["category"])

                # Stage 2: Branch selection & single-pass structured + 9B pure-text extraction
                branch = compiled.branches_by_category.get(category)
                if branch is None or branch.terminal:
                    extract_res: dict[str, Any] = {
                        "attributes": {},
                        "calls9bText": 0,
                        "textSkipped": True,
                        "spanStats": {"checked": 0, "directHit": 0, "fallbackHit": 0, "rejected": 0, "byAttr": {}},
                        "trace": {"terminal": bool(branch and branch.terminal), "branchMatched": branch is not None},
                    }
                    node_path = (
                        [
                            {"nodeId": compiled.root_node_id, "name": "root", "depth": 0},
                            {
                                "nodeId": branch.node_id,
                                "name": branch.name,
                                "depth": 1,
                                "routeAttrCode": branch.route_attr_code,
                                "routeGroupName": branch.route_canonical_name,
                                "terminal": True,
                            },
                        ]
                        if branch is not None
                        else [{"nodeId": compiled.root_node_id, "name": "root", "depth": 0}]
                    )
                else:
                    failed_step = "text_extract"
                    with logical_call_scope("v4.text_extract"):
                        extract_res = await extract_branch_attributes_v4(
                            compiled=compiled,
                            branch=branch,
                            record=record,
                            field_texts=field_texts,
                            nested_kv=nested_kv,
                            binding=binding,
                            model_client=model_client,
                            sem_primary=sem_primary,
                            call_tracker=call_tracker,
                        )
                    calls_9b_text = int(extract_res.get("calls9bText") or 0)
                    node_path = [
                        {"nodeId": compiled.root_node_id, "name": "root", "depth": 0},
                        {
                            "nodeId": branch.node_id,
                            "name": branch.name,
                            "depth": 1,
                            "routeAttrCode": branch.route_attr_code,
                            "routeGroupName": branch.route_canonical_name,
                            "terminal": False,
                        },
                    ]

                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                result: dict[str, Any] = {
                    "recordId": record_id,
                    "sourceDataset": source_dataset,
                    "status": "ok",
                    "category": category,
                    "attributes": extract_res["attributes"],
                    "groups": {},
                    "matchedNodePath": node_path,
                    "calls": {
                        "calls9bText": calls_9b_text,
                        "calls9bVisual": 0,
                        "calls4b": calls_4b,
                        "calls4bText": calls_4b_text,
                        "calls4bImage": calls_4b_image,
                    },
                    "spanStats": extract_res["spanStats"],
                    "contentHash": content_hash,
                    "latencyMs": elapsed_ms,
                    "trace": {
                        "engine": "v4",
                        "profileDigests": compiled.digests,
                        "route": route_res,
                        "extract": extract_res["trace"],
                    },
                }

                if persist_result and store is not None:
                    saved = store.save_item(
                        profile_id=compiled.profile_id,
                        profile_version=compiled.profile_version,
                        input_text="\n".join(f"{k}: {v}" for k, v in field_texts.items()),
                        input_images=images,
                        attributes=result["attributes"],
                        groups=result["groups"],
                        discovered_attributes=[],
                        trace=result["trace"],
                        content_hash=content_hash,
                        image_triggered=bool(calls_4b_image > 0),
                        matched_node_path=node_path,
                        source_dataset=source_dataset or None,
                        source_record_id=record_id or None,
                        status="completed",
                        error_message=None,
                    )
                    result["itemId"] = saved["id"]

                if replay_ctx is not None and bundle is not None and bundle.mode == "record":
                    bundle.commit_record(replay_ctx, semantic_result=_compact_v4_semantic_result(result))

                return result

            except (ReplayError, ModelReplayMissError):
                # Replay misses & integrity failures must abort offline experiments immediately
                raise
            except ModelClientError as exc:
                if (
                    replay_ctx is not None
                    and bundle is not None
                    and bundle.mode == "replay"
                    and fault_controller is not None
                    and fault_controller.was_fired(record_id)
                ):
                    raise _InjectedFaultAbort(exc) from exc
                failed_result = _build_failed_result(exc)
                if replay_ctx is not None and bundle is not None and bundle.mode == "record":
                    bundle.commit_record(replay_ctx, semantic_result=_compact_v4_semantic_result(failed_result))
                return failed_result
    except _InjectedFaultAbort as abort_exc:
        return _build_failed_result(abort_exc.cause)


async def run_batch_v4(
    *,
    compiled: CompiledV4Profile,
    records: list[dict[str, Any]],
    model_client: ModelClient,
    concurrency: int = 8,
    allow_visual_routing: bool = True,
    store: ProductIntelStore | None = None,
    persist_result: bool = False,
    job_id: str | None = None,
    image_transport: httpx.AsyncBaseTransport | None = None,
    fault_controller: V4FaultController | None = None,
    strict_image_faults: bool = False,
) -> dict[str, Any]:
    """Run V4 M1 extraction across a batch of records with shared semaphores and aggregated stats."""
    if getattr(model_client, "replay_bundle", None) is not None:
        seen_ids: set[str] = set()
        for idx, rec in enumerate(records):
            rid = _first_non_empty_str(rec, ("recordId", "id", "record_id")) if isinstance(rec, dict) else ""
            if not rid:
                raise ValueError(f"Record at index {idx} is missing required id/recordId/record_id in record/replay mode.")
            if rid in seen_ids:
                raise ValueError(f"Duplicate record id '{rid}' in batch at index {idx}.")
            seen_ids.add(rid)

    t_wall0 = time.perf_counter()
    t_cpu0 = time.process_time()

    sem_primary = asyncio.Semaphore(max(1, int(concurrency)))
    sem_secondary = asyncio.Semaphore(max(1, int(concurrency)))

    if getattr(model_client, "replay_mode", "off") == "replay":
        # Strictly offline path: never instantiate httpx.AsyncClient in replay mode!
        tasks = [
            run_single_v4(
                compiled=compiled,
                record=rec,
                model_client=model_client,
                http_client=None,
                sem_primary=sem_primary,
                sem_secondary=sem_secondary,
                allow_visual_routing=allow_visual_routing,
                store=store,
                persist_result=persist_result,
                job_id=job_id,
                fault_controller=fault_controller,
                strict_image_faults=strict_image_faults,
            )
            for rec in records
        ]
        results = await asyncio.gather(*tasks)
    else:
        client_kwargs: dict[str, Any] = {
            "timeout": 20.0,
            "follow_redirects": True,
            "limits": httpx.Limits(max_connections=32, max_keepalive_connections=16),
        }
        if image_transport is not None:
            client_kwargs["transport"] = image_transport
        async with httpx.AsyncClient(**client_kwargs) as http_client:
            tasks = [
                run_single_v4(
                    compiled=compiled,
                    record=rec,
                    model_client=model_client,
                    http_client=http_client,
                    sem_primary=sem_primary,
                    sem_secondary=sem_secondary,
                    allow_visual_routing=allow_visual_routing,
                    store=store,
                    persist_result=persist_result,
                    job_id=job_id,
                    fault_controller=fault_controller,
                    strict_image_faults=strict_image_faults,
                )
                for rec in records
            ]
            results = await asyncio.gather(*tasks)

    wall_ms = round((time.perf_counter() - t_wall0) * 1000.0, 2)
    cpu_ms = round((time.process_time() - t_cpu0) * 1000.0, 2)

    total = len(results)
    succeeded = sum(1 for r in results if r["status"] == "ok")
    failed = total - succeeded

    calls_9b_text = sum(int((r.get("calls") or {}).get("calls9bText") or 0) for r in results)
    calls_9b_visual = sum(int((r.get("calls") or {}).get("calls9bVisual") or 0) for r in results)
    calls_4b = sum(int((r.get("calls") or {}).get("calls4b") or 0) for r in results)
    calls_4b_text = sum(int((r.get("calls") or {}).get("calls4bText") or 0) for r in results)
    calls_4b_image = sum(int((r.get("calls") or {}).get("calls4bImage") or 0) for r in results)
    cpu_routed = sum(
        1 for r in results
        if r["status"] == "ok" and ((r.get("trace") or {}).get("route") or {}).get("method") == "cpu"
    )

    span_checked = 0
    span_direct = 0
    span_fallback = 0
    span_rejected = 0
    span_by_attr: dict[str, dict[str, int]] = {}
    for r in results:
        ss = r.get("spanStats") or {}
        span_checked += int(ss.get("checked") or 0)
        span_direct += int(ss.get("directHit") or 0)
        span_fallback += int(ss.get("fallbackHit") or 0)
        span_rejected += int(ss.get("rejected") or 0)
        for ac, st in (ss.get("byAttr") or {}).items():
            dst = span_by_attr.setdefault(ac, {"checked": 0, "directHit": 0, "fallbackHit": 0, "rejected": 0})
            for k in ("checked", "directHit", "fallbackHit", "rejected"):
                dst[k] += int(st.get(k) or 0)

    denom = max(1, total)
    return {
        "items": results,
        "totalItems": total,
        "succeededItems": succeeded,
        "failedItems": failed,
        "callStats": {
            "calls9bText": calls_9b_text,
            "calls9bVisual": calls_9b_visual,
            "calls9bTotal": calls_9b_text + calls_9b_visual,
            "avg9bPerItem": round((calls_9b_text + calls_9b_visual) / denom, 4),
            "calls4bTotal": calls_4b,
            "calls4bText": calls_4b_text,
            "calls4bImage": calls_4b_image,
            "avg4bPerItem": round(calls_4b / denom, 4),
            "cpuRoutedCount": cpu_routed,
            "cpuRoutedRate": round(cpu_routed / denom, 4),
        },
        "spanStats": {
            "checked": span_checked,
            "directHit": span_direct,
            "fallbackHit": span_fallback,
            "rejected": span_rejected,
            "rejectedRate": round(span_rejected / max(1, span_checked), 4) if span_checked else 0.0,
            "byAttr": span_by_attr,
        },
        "timingMs": {
            "wallMs": wall_ms,
            "cpuMs": cpu_ms,
        },
    }
