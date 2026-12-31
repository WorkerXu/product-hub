"""Product Hub Attribute Engine V4 (M1 Routing + Extraction + M2 Grouping & Chunk Ledger).

Zero domain vocabulary is hardcoded anywhere in the V4 engine. All routing rules,
category definitions, attribute contracts, unit conversions, refinement families,
coarse derivation dictionaries, equivalence tables, and approved nickname rules come
strictly from the compiled V4 profile and frozen M2 release snapshot.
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
    ReplayInputConflictError,
    ReplayIntegrityError,
    get_active_replay_context,
    logical_call_scope,
    sha256_json,
)
from product_intel.store import ProductIntelStore
from product_intel.v4_checkpoint import Checkpoint
from product_intel.v4_extractor import extract_branch_attributes_v4
from product_intel.v4_fault_injection import V4FaultController, fault_record_scope
from product_intel.v4_grouping import apply_v4_m2_grouping, project_visual_evidence
from product_intel.v4_images import FirstImage
from product_intel.v4_ledger import DEFAULT_MAX_CHUNK_SIZE, build_v4_item_key, commit_v4_chunk
from product_intel.v4_m2_release import CompiledM2Release
from product_intel.v4_profile import CompiledV4Profile, scoped_profile
from product_intel.v4_router import extract_record_fields, route_record_v4
from product_intel.v4_single_pass_vlm import apply_single_pass_raw_grouping, extract_single_pass_vlm
from product_intel.v4_visual_admission import plan_visual_admission
from product_intel.v4_visual_completion import complete_visual, skip_visual, visual_protocol
from product_intel.v4_visual_config import validate_visual_release


class _InjectedFaultAbort(Exception):
    """Internal control-flow signal when an explicit A11 fault intentionally aborts a replay record early."""

    def __init__(self, cause: ModelClientError) -> None:
        super().__init__(str(cause))
        self.cause = cause


def _compact_v4_semantic_result(res: dict[str, Any]) -> dict[str, Any]:
    """Deterministic, timing-free M1 semantic summary for replay parity checks (pre-M2 projection)."""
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
        **({"visual": res["trace"]["visual"]} if "visual" in (res.get("trace") or {}) else {}),
        "imageNote": ((route_trace.get("trace") or {}).get("imageNote") if isinstance(route_trace.get("trace"), dict) else None),
        "imageProcessedSha256": (
            (route_trace.get("trace") or {}).get("imageProcessedSha256")
            if isinstance(route_trace.get("trace"), dict)
            else None
        ),
    }


def bind_visual_bundle(bundle, compiled, release, settings, *, images, routing=True, completion=True):
    """Validate immutable extraction inputs separately from the final M2 projection."""
    import platform
    import PIL
    from .v4_jobs import extraction_config

    models = {role: settings[role].get("model") for role in ("defaultModel", "advancedModel")}
    secondary = bool(settings["advancedModel"].get("enabled"))
    if not secondary:
        models["advancedModel"] = None
    switches = dict(
        useSecondary=secondary, includeImages=bool(images), engine="v4",
        visualContractDigest=compiled.visual_contract.digest,
        planningReleaseId=release.release_id, planningReleaseDigest=release.release_digest,
    )
    prefix_order = settings["defaultModel"].get("enablePrefixCacheOrdering", True)
    options = dict(
        routing=bool(images and routing), completion=bool(images and completion),
        samplingDigest=sha256_json([(settings[role].get("samplingOverride") or {},
                                    settings[role].get("enablePrefixCacheOrdering", prefix_order)) for role in models]),
    )
    key = (compiled.digests["bundleDigest"], models, switches, options)
    if key == bundle.visual_run_key:
        return
    switches = dict(switches, visualCompletion=visual_protocol(compiled))
    config = extraction_config(compiled, models={}, request={}, images=images)
    bundle.bind_visual_run(dict(
        config_digest=sha256_json(compiled.digests), prompt_digest=sha256_json(switches["visualCompletion"]),
        switches=switches, models=models, prep_params=compiled.pixel_params,
        routeTemplateDigest=config["routeTemplateDigest"], textTemplateDigests=config["textTemplateDigests"],
        routeTokens=220, textTokens=1536, options=options, python=platform.python_version(), pillow=PIL.__version__,
    ))
    bundle.visual_run_key = key


def _first_non_empty_str(mapping: dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        val = mapping.get(key)
        if val is None or isinstance(val, bool):
            continue
        s = str(val).strip()
        if s:
            return s
    return ""


def visual_binding(dataset, binding):
    return dict(
        datasetName=dataset, ruleId=binding.get("ruleId"),
        textFields=binding.get("textFields") or [], imageFields=binding.get("imageFields") or [],
        fieldContractsDigest=sha256_json(binding.get("fieldContracts") or {}),
    )


def v4_input(norm, binding, *, use_images=True) -> dict[str, Any]:
    ds = norm["datasetName"]
    payload = norm["payload"]
    from product_intel.service import extract_text_and_images_from_record
    txt, imgs = extract_text_and_images_from_record(
        payload,
        text_fields=binding.get("textFields") or None,
        image_fields=binding.get("imageFields") or None,
    )
    if not txt and norm.get("text"):
        txt = str(norm["text"])
    explicit_imgs = norm.get("images") or []
    merged_imgs: list[str] = []
    for im in [*explicit_imgs, *imgs]:
        if im and im not in merged_imgs:
            merged_imgs.append(im)
    v4_rec_in: dict[str, Any] = {
        "recordId": norm["id"],
        "sourceDataset": ds or "offline",
        "text": txt,
        "item": payload if isinstance(payload, dict) else None,
        "images": merged_imgs if use_images else [],
    }
    if not use_images:
        # Bindings can discover more references in the payload after this step.
        v4_rec_in["useImages"] = False
    for key in ("expectedImageSha256ByIndex", "ruleId", "cacheRefs"):
        if key in norm:
            v4_rec_in[key] = norm[key]
    v4_rec_in["explicitImages"] = list(explicit_imgs)
    v4_rec_in["explicitText"] = norm.get("text") or ""
    return v4_rec_in


def prepare_fields(compiled, record, binding, bmeta):
    field_texts, nested_kv, images = extract_record_fields(record, binding, binding_meta=bmeta)
    raw_item = record.get("item") if isinstance(record.get("item"), dict) else None
    content_hash = compute_content_hash(
        profile_id=compiled.profile_id,
        profile_version=compiled.profile_version,
        text="\n".join(f"{k}: {v}" for k, v in field_texts.items()),
        images=images,
        item=raw_item,
    )

    return field_texts, nested_kv, images, content_hash


async def _extract_single_v4_m1(
    *,
    compiled: CompiledV4Profile,
    record: dict[str, Any],
    model_client: ModelClient,
    http_client: httpx.AsyncClient | None = None,
    sem_primary: asyncio.Semaphore | None = None,
    sem_secondary: asyncio.Semaphore | None = None,
    allow_visual_routing: bool = True,
    allow_visual_completion: bool | None = None,
    use_images: bool = True,
    job_id: str | None = None,
    fault_controller: V4FaultController | None = None,
    strict_image_faults: bool = False,
    capture_m1_semantic_digest: bool = False,
    planning_release: CompiledM2Release | None = None,
    disable_cpu_rules: bool | None = None,
) -> dict[str, Any]:
    """Extract M1 and optional V4.2 side evidence without committing any item or group.

    Returns an internal bundle dict:
        {
            "result": <M1 item result dict>,
            "fieldTexts": <dict[str, str]>,
            "images": <list[str]>,
            "binding": <dict | None>,
            "sourceRevision": <str | None>,
            "m1SemanticDigest": <str | None>,
        }
    """
    t0 = time.perf_counter()
    mc_settings = getattr(model_client, "settings", None) or {}
    if disable_cpu_rules is None:
        disable_cpu_rules = bool(mc_settings.get("disableCpuRules"))
    single_pass_vlm = bool(mc_settings.get("singlePassVlm"))
    if single_pass_vlm:
        disable_cpu_rules = True
    if compiled.visual_contract:
        validate_visual_release(compiled.visual_contract, planning_release)
    record_id = _first_non_empty_str(record, ("recordId", "id", "record_id"))
    source_dataset = _first_non_empty_str(record, ("sourceDataset", "datasetName", "dataset_name", "source_dataset"))
    source_revision = _first_non_empty_str(record, ("sourceRevision", "source_revision")) or None
    binding = compiled.binding_for(source_dataset, record.get("ruleId")) if source_dataset else None
    if "recordedBinding" in record and not binding:
        binding = record["recordedBinding"]
        compiled = scoped_profile(compiled, binding)
    if binding and compiled.rule_bindings:
        compiled = scoped_profile(compiled, binding)
    bmeta = compiled.compiled_route.bindings_meta.get(source_dataset) if (compiled.compiled_route is not None and source_dataset) else None

    field_texts, nested_kv, images, content_hash = prepare_fields(
        compiled, record, binding, bmeta
    )
    if compiled.visual_contract and "expectedImages" in record and record["expectedImages"] != images:
        raise ReplayInputConflictError("Effective image order differs from the recorded input")
    use_images = use_images and record.get("useImages", True)
    if allow_visual_completion is None:
        # Existing callers disabled all image use with the sole routing flag.
        allow_visual_completion = allow_visual_routing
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
    bundle = getattr(model_client, "replay_bundle", None)
    eff_strict_image_faults = bool(strict_image_faults) and not (disable_cpu_rules and bundle is None)
    first_image = FirstImage(
        compiled, images, model_client, http_client,
        expected_sha=(expected_img_shas or {}).get(0), strict=eff_strict_image_faults,
    )
    plan = None
    projection = None
    cpu_ns = 0
    result = None
    call_tracker: dict[str, int] = {
        "calls9bText": 0,
        "calls9bVisual": 0,
        "calls4b": 0,
        "calls4bText": 0,
        "calls4bImage": 0,
    }
    failed_step: str | None = None

    if compiled.visual_contract and getattr(model_client, "replay_mode", "off") != "off" and not bundle:
        raise ValueError("v4.2 requires a v2 recording or replay bundle")
    need_scope = bundle is not None and get_active_replay_context() is None
    if need_scope:
        if compiled.visual_contract:
            bind_visual_bundle(bundle, compiled, planning_release, model_client.settings, images=use_images,
                               routing=allow_visual_routing, completion=allow_visual_completion)
        elif "visualCompletion" in (bundle.manifest.get("switches") or {}):
            raise ReplayIntegrityError("Visual replay requires a v4.2 profile")
        if not record_id:
            raise ValueError("Record is missing required id/recordId/record_id in record/replay mode.")
        frozen_input: dict[str, Any] = {
            "id": record_id,
            "datasetName": source_dataset,
            "payload": raw_item if isinstance(raw_item, dict) else {"text": record.get("text") or ""},
            "images": list(images),
        }
        if compiled.visual_contract:
            frozen_input.update(
                images=list(record.get("explicitImages", record.get("images") or [])),
                text=record.get("explicitText", record.get("text") or ""),
                effectiveImages=images,
            )
            if binding:
                frozen_input["effectiveBinding"] = visual_binding(source_dataset, binding)
            for key in ("ruleId", "cacheRefs"):
                if key in record:
                    frozen_input[key] = record[key]
        elif not isinstance(raw_item, dict) and record.get("text"):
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
        err_msg = err_type if compiled.visual_contract else str(exc)
        trace = {}
        if compiled.visual_contract and result is not None:
            trace = result["trace"]
        return {
            "recordId": record_id,
            "sourceDataset": source_dataset,
            "status": "failed",
            "category": "FAILED",
            "attributes": {},
            "groups": {},
            "oovEvidences": [],
            "matchedNodePath": [],
            "errorType": err_type,
            "failedStep": failed_step or "unknown",
            "errorMessage": err_msg,
            "calls": call_tracker,
            "spanStats": {"checked": 0, "directHit": 0, "fallbackHit": 0, "rejected": 0, "byAttr": {}},
            "contentHash": content_hash,
            "latencyMs": elapsed_ms,
            "trace": {
                **trace,
                **({"httpStatus": getattr(exc, "status_code", None)} if compiled.visual_contract else {}),
                "engine": "v4",
                "profileDigests": compiled.digests,
                "jobId": job_id,
                "failedStep": failed_step,
                "errorType": err_type,
                "errorMessage": err_msg,
            },
        }

    def _pack(res_obj: dict[str, Any]) -> dict[str, Any]:
        entry = {
            "result": res_obj,
            "fieldTexts": field_texts,
            "images": images,
            "binding": binding,
            "sourceRevision": source_revision,
            "m1SemanticDigest": None,
        }
        if compiled.visual_contract:
            visual = plan
            if visual is None:
                visual, _, _ = plan_visual_admission(compiled, planning_release, res_obj, field_texts, binding)
            if res_obj["status"] == "failed":
                skip_visual(visual, res_obj["failedStep"])
                visual["errorType"] = res_obj["errorType"]
            visual["image"] = first_image.audit
            res_obj["trace"].update(
                visual=visual, calls=dict(call_tracker), bindingRuleId=(binding or {}).get("ruleId"),
                visualEvidenceDigest=sha256_json(visual),
            )
            entry["earlyGroupingCpuNs"] = cpu_ns
            res_obj["latencyMs"] = round((time.perf_counter() - t0) * 1000, 2)
            if projection is not None and res_obj["status"] == "ok":
                projection["latencyMs"] = res_obj["latencyMs"]
                entry["textProjection"] = projection
                entry["projectionKey"] = _projection_key(compiled, planning_release, entry)
        verify = (compiled.visual_contract and need_scope and bundle.mode == "replay"
                  and not (fault_controller and fault_controller.was_fired(record_id)))
        if capture_m1_semantic_digest or verify:
            entry["m1SemanticDigest"] = sha256_json(_compact_v4_semantic_result(res_obj))
        if verify:
            recorded = bundle.get_recorded_semantic_result(record_id)
            if not recorded or recorded["result_digest"] != entry["m1SemanticDigest"]:
                raise ReplayIntegrityError(f"Visual replay semantic mismatch for {record_id}")
        return entry

    fault_cm: Any = fault_record_scope(record_id, fault_controller) if fault_controller is not None else nullcontext()

    try:
        with fault_cm, scope_cm as replay_ctx:
            try:
                if single_pass_vlm:
                    failed_step = "text_extract"
                    result = await extract_single_pass_vlm(
                        compiled=compiled,
                        record_id=record_id,
                        source_dataset=source_dataset,
                        field_texts=field_texts,
                        images=images,
                        content_hash=content_hash,
                        model_client=model_client,
                        http_client=http_client,
                        sem_primary=sem_primary,
                        use_images=use_images,
                        job_id=job_id,
                        audit_mode=str(mc_settings.get("singlePassAuditMode") or "strict"),
                        image_max_edge=int(mc_settings.get("imageMaxEdgePx") or 1024),
                    )
                    return {
                        "result": result,
                        "fieldTexts": field_texts,
                        "images": images,
                        "binding": binding,
                        "sourceRevision": source_revision,
                        "m1SemanticDigest": None,
                    }

                # Stage 1: Primary sale-object routing (CPU first, or direct model when disable_cpu_rules=True)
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
                    sem_primary=sem_primary,
                    sem_secondary=sem_secondary,
                    allow_visual_routing=use_images and allow_visual_routing,
                    first_image=first_image,
                    strict_image_faults=eff_strict_image_faults,
                    call_tracker=call_tracker,
                    disable_cpu_rules=bool(disable_cpu_rules),
                )
                for key in ("calls4b", "calls4bText", "calls4bImage"):
                    call_tracker[key] = route_res[key]
                category = str(route_res["category"])

                # Stage 2: Branch selection & single-pass structured + 9B pure-text extraction
                branch = compiled.branches_by_category.get(category)
                if branch is None or branch.terminal:
                    extract_res: dict[str, Any] = {
                        "attributes": {},
                        "oovEvidences": [],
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
                            disable_cpu_rules=bool(disable_cpu_rules),
                        )
                    call_tracker["calls9bText"] = extract_res["calls9bText"]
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
                    "oovEvidences": extract_res.get("oovEvidences") or [],
                    "matchedNodePath": node_path,
                    "calls": call_tracker,
                    "spanStats": extract_res["spanStats"],
                    "contentHash": content_hash,
                    "latencyMs": elapsed_ms,
                    "trace": {
                        "engine": "v4",
                        **({"disableCpuRules": True} if disable_cpu_rules else {}),
                        "profileDigests": compiled.digests,
                        "route": route_res,
                        "extract": extract_res["trace"],
                    },
                }

                if compiled.visual_contract:
                    plan, projection, cpu_ns = plan_visual_admission(
                        compiled, planning_release, result, field_texts, binding,
                    )
                    result["trace"]["visual"] = plan
                    failed_step = "visual"
                    await complete_visual(
                        compiled, result, first_image, model_client, sem_primary,
                        enabled=allow_visual_completion, use_images=use_images,
                    )

                # Record pre-M2 M1 semantic result into v2 replay bundle (per M2 design §7.1)
                entry = _pack(result)
                if replay_ctx is not None and bundle is not None and bundle.mode == "record":
                    bundle.commit_record(replay_ctx, semantic_result=_compact_v4_semantic_result(result))

                return entry

            except (ReplayError, ModelReplayMissError):
                raise
            except ModelClientError as exc:
                if compiled.visual_contract and exc.error_type == "image_fetch_failed":
                    failed_step = "image_fetch"
                if (
                    replay_ctx is not None
                    and bundle is not None
                    and bundle.mode == "replay"
                    and fault_controller is not None
                    and fault_controller.was_fired(record_id)
                ):
                    raise _InjectedFaultAbort(exc) from exc
                failed_result = _build_failed_result(exc)
                entry = _pack(failed_result)
                if replay_ctx is not None and bundle is not None and bundle.mode == "record":
                    bundle.commit_record(replay_ctx, semantic_result=_compact_v4_semantic_result(failed_result))
                return entry
    except _InjectedFaultAbort as abort_exc:
        return _pack(_build_failed_result(abort_exc.cause))


def _projection_key(compiled, release, entry):
    result = entry["result"]
    return sha256_json([
        compiled.digests["bundleDigest"], compiled.visual_contract.digest, release.release_digest,
        result["recordId"], result["sourceDataset"], result["contentHash"], result["category"],
        result["attributes"], result["oovEvidences"], list(entry["fieldTexts"].items()), entry["binding"],
    ])


def _check_visual_run(compiled, release, persist, *, store=None):
    if compiled.visual_contract:
        validate_visual_release(compiled.visual_contract, release)
        if persist and store is None:
            raise ValueError("Visual persistence requires a store")


def finalize_and_persist_v4_chunk(
    *,
    compiled: CompiledV4Profile,
    extracted_entries: list[dict[str, Any]],
    m2_release: CompiledM2Release | None = None,
    store: ProductIntelStore | None = None,
    persist_result: bool = False,
    compact_trace: bool = False,
    seed_declared_groups: bool = False,
    max_chunk_size: int = DEFAULT_MAX_CHUNK_SIZE,
    defer_wal_checkpoint: bool = False,
    checkpoint: Checkpoint | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Unified M2 grouping + chunked SQLite ledger write entrypoint.

    Shared by single-record (`run_single_v4`), batch (`run_batch_v4`), offline eval,
    and dry-run (`persist_result=False`, which computes the exact same logical group codes
    without writing to SQLite).
    """
    _check_visual_run(compiled, m2_release, persist_result, store=store)
    if checkpoint is not None:
        if not persist_result or store is None:
            raise ValueError("A checkpoint requires durable persistence")
        if compiled.digests != checkpoint.run.params["config"]["digests"]:
            raise ValueError("Extraction contract changed")
    t_gl_wall0 = time.perf_counter()
    t_gl_cpu0 = time.process_time()

    grouped_entries: list[dict[str, Any]] = []
    final_results: list[dict[str, Any]] = []

    t_grp_cpu0 = time.process_time()
    early_ms = sum(ent.get("earlyGroupingCpuNs", 0) for ent in extracted_entries) / 1_000_000
    for ent in extracted_entries:
        res = ent["result"]
        if isinstance((res.get("trace") or {}).get("singlePassVlm"), dict):
            res = apply_single_pass_raw_grouping(
                compiled=compiled,
                m2_release=m2_release,
                item_result=res,
            )
        elif (compiled.visual_contract and ent.get("textProjection") is not None
                and ent["projectionKey"] == _projection_key(compiled, m2_release, ent)):
            res = project_visual_evidence(compiled, m2_release, res, ent["textProjection"])
        elif m2_release is not None:
            res = apply_v4_m2_grouping(
                compiled=compiled,
                m2_release=m2_release,
                item_result=res,
                field_texts=ent["fieldTexts"],
                binding=ent["binding"],
            )
        if ent.get("m1SemanticDigest") is not None:
            res["_m1SemanticDigest"] = ent["m1SemanticDigest"]
        ik = build_v4_item_key(
            source_dataset=res.get("sourceDataset"),
            source_record_id=res.get("recordId"),
            content_hash=str(res.get("contentHash") or ""),
        )
        grouped_entries.append(
            {
                "result": res,
                "fieldTexts": ent["fieldTexts"],
                "images": ent["images"],
                "sourceRevision": ent.get("sourceRevision"),
                "inputDigest": ent.get("inputDigest"),
                "m1OovEvidences": ent["result"].get("oovEvidences") if compiled.visual_contract else None,
                "itemKey": ik,
            }
        )
        final_results.append(res)
    grouping_cpu_ms = round((time.process_time() - t_grp_cpu0) * 1000.0 + early_ms, 3)

    ledger_stats: dict[str, Any] = {
        "committedItems": 0,
        "newGroupsCreated": 0,
        "newAliasesCreated": 0,
        "cleanedDynamicGroups": 0,
        "observationsAdded": 0,
        "observationsRemoved": 0,
        "ledgerCommitWallMs": 0.0,
        "ledgerCommitCpuMs": 0.0,
    }
    if persist_result and store is not None:
        ledger_stats = commit_v4_chunk(
            store,
            profile_id=compiled.profile_id,
            profile_version=compiled.profile_version,
            items=grouped_entries,
            m2_release=m2_release,
            compact_trace=compact_trace,
            seed_declared_groups=seed_declared_groups,
            max_chunk_size=max_chunk_size,
            defer_wal_checkpoint=True,
            checkpoint=checkpoint,
        )

    gl_wall_ms = round((time.perf_counter() - t_gl_wall0) * 1000.0, 3)
    gl_cpu_ms = round((time.process_time() - t_gl_cpu0) * 1000.0 + early_ms, 3)

    stats = {
        **ledger_stats,
        **({"earlyGroupingCpuMs": round(early_ms, 3)} if compiled.visual_contract else {}),
        "groupingCpuMs": grouping_cpu_ms,
        "groupingAndLedgerWallMs": gl_wall_ms,
        "groupingAndLedgerCpuMs": gl_cpu_ms,
    }
    # Run periodic PASSIVE WAL checkpoint strictly AFTER chunk grouping+ledger timers close
    # (unless caller defers checkpoints explicitly to run between chunks).
    if persist_result and store is not None and not defer_wal_checkpoint:
        cp_after = store.maybe_checkpoint_wal(mode="PASSIVE", advance_counter=False)
        if cp_after is not None:
            existing_cps = list(stats.get("walCheckpoints") or [])
            existing_cps.append(cp_after)
            stats["walCheckpoints"] = existing_cps
    return final_results, stats


async def run_single_v4(
    *,
    compiled: CompiledV4Profile,
    record: dict[str, Any],
    model_client: ModelClient,
    http_client: httpx.AsyncClient | None = None,
    sem_primary: asyncio.Semaphore | None = None,
    sem_secondary: asyncio.Semaphore | None = None,
    allow_visual_routing: bool = True,
    allow_visual_completion: bool | None = None,
    use_images: bool = True,
    store: ProductIntelStore | None = None,
    persist_result: bool = False,
    job_id: str | None = None,
    fault_controller: V4FaultController | None = None,
    strict_image_faults: bool = False,
    m2_release: CompiledM2Release | None = None,
    planning_release: CompiledM2Release | None = None,
    compact_trace: bool = False,
    seed_declared_groups: bool = False,
    disable_cpu_rules: bool | None = None,
) -> dict[str, Any]:
    """Run one V4 record through extraction and the unified final projection."""
    _check_visual_run(compiled, m2_release, persist_result, store=store)
    ent = await _extract_single_v4_m1(
        compiled=compiled,
        planning_release=planning_release or m2_release,
        record=record,
        model_client=model_client,
        http_client=http_client,
        sem_primary=sem_primary,
        sem_secondary=sem_secondary,
        allow_visual_routing=allow_visual_routing,
        allow_visual_completion=allow_visual_completion,
        use_images=use_images,
        job_id=job_id,
        fault_controller=fault_controller,
        strict_image_faults=strict_image_faults,
        disable_cpu_rules=disable_cpu_rules,
    )
    final_items, _ = finalize_and_persist_v4_chunk(
        compiled=compiled,
        extracted_entries=[ent],
        m2_release=m2_release,
        store=store,
        persist_result=persist_result,
        compact_trace=compact_trace,
        seed_declared_groups=seed_declared_groups,
    )
    return final_items[0]


def summarize_calls(results):
    """Count sends on successful and failed records alike."""
    calls_9b_text = sum(int((r.get("calls") or {}).get("calls9bText") or 0) for r in results)
    calls_9b_visual = sum(int((r.get("calls") or {}).get("calls9bVisual") or 0) for r in results)
    calls_4b = sum(int((r.get("calls") or {}).get("calls4b") or 0) for r in results)
    calls_4b_text = sum(int((r.get("calls") or {}).get("calls4bText") or 0) for r in results)
    calls_4b_image = sum(int((r.get("calls") or {}).get("calls4bImage") or 0) for r in results)
    # Cache hits, duplicate positions and reprojections retain the old trace
    # but have no current call tracker. A fresh CPU route has zeroed counters.
    cpu_routed = sum(
        1 for r in results
        if r.get("calls") and r["status"] == "ok"
        and ((r.get("trace") or {}).get("route") or {}).get("method") == "cpu"
    )

    denom = max(1, len(results))
    return {
        "calls9bText": calls_9b_text,
        "calls9bVisual": calls_9b_visual,
        "calls9bTotal": calls_9b_text + calls_9b_visual,
        "imageFetchCount": sum(bool(r.get("calls") and
                                    ((r.get("trace") or {}).get("visual") or {}).get("image", {}).get("firstUse"))
                               for r in results),
        "imageTriggeredCount": sum(bool((r.get("calls") or {}).get("calls4bImage")
                                        or (r.get("calls") or {}).get("calls9bVisual")) for r in results),
        "avg9bPerItem": round((calls_9b_text + calls_9b_visual) / denom, 4),
        "calls4bTotal": calls_4b,
        "calls4bText": calls_4b_text,
        "calls4bImage": calls_4b_image,
        "avg4bPerItem": round(calls_4b / denom, 4),
        "cpuRoutedCount": cpu_routed,
        "cpuRoutedRate": round(cpu_routed / denom, 4),
    }


async def run_batch_v4(
    *,
    compiled: CompiledV4Profile,
    records: list[dict[str, Any]],
    model_client: ModelClient,
    concurrency: int = 8,
    allow_visual_routing: bool = True,
    allow_visual_completion: bool | None = None,
    use_images: bool = True,
    store: ProductIntelStore | None = None,
    persist_result: bool = False,
    job_id: str | None = None,
    image_transport: httpx.AsyncBaseTransport | None = None,
    fault_controller: V4FaultController | None = None,
    strict_image_faults: bool = False,
    m2_release: CompiledM2Release | None = None,
    planning_release: CompiledM2Release | None = None,
    compact_trace: bool = True,
    seed_declared_groups: bool = False,
    max_chunk_size: int = DEFAULT_MAX_CHUNK_SIZE,
    capture_m1_semantic_digest: bool = False,
    defer_wal_checkpoint: bool = False,
    disable_cpu_rules: bool | None = None,
) -> dict[str, Any]:
    """Run V4 extraction across a batch of records, then apply unified M2 grouping & chunk ledger commit."""
    _check_visual_run(compiled, m2_release, persist_result, store=store)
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

    t_ext_wall0 = time.perf_counter()
    t_ext_cpu0 = time.process_time()

    needs_images = use_images and (allow_visual_routing or (compiled.visual_contract and allow_visual_completion))
    if getattr(model_client, "replay_mode", "off") == "replay" or not needs_images:
        image_pool = nullcontext()
    else:
        image_pool = httpx.AsyncClient(
            timeout=20.0, follow_redirects=True, trust_env=False,
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
            transport=image_transport if image_transport is not None else getattr(model_client, "image_transport", None),
        )
    async with image_pool as http_client:
        tasks = [
            _extract_single_v4_m1(
                compiled=compiled, planning_release=planning_release or m2_release, record=rec,
                model_client=model_client, http_client=http_client,
                sem_primary=sem_primary, sem_secondary=sem_secondary,
                allow_visual_routing=allow_visual_routing, allow_visual_completion=allow_visual_completion,
                use_images=use_images, job_id=job_id, fault_controller=fault_controller,
                strict_image_faults=strict_image_faults, capture_m1_semantic_digest=capture_m1_semantic_digest,
                disable_cpu_rules=disable_cpu_rules,
            )
            for rec in records
        ]
        extracted_entries = list(await asyncio.gather(*tasks))

    extract_wall_ms = round((time.perf_counter() - t_ext_wall0) * 1000.0, 3)
    extract_cpu_ms = round((time.process_time() - t_ext_cpu0) * 1000.0, 3)

    results, gl_stats = finalize_and_persist_v4_chunk(
        compiled=compiled,
        extracted_entries=extracted_entries,
        m2_release=m2_release,
        store=store,
        persist_result=persist_result,
        compact_trace=compact_trace,
        seed_declared_groups=seed_declared_groups,
        max_chunk_size=max_chunk_size,
        defer_wal_checkpoint=defer_wal_checkpoint,
    )

    wall_ms = round((time.perf_counter() - t_wall0) * 1000.0, 2)
    cpu_ms = round((time.process_time() - t_cpu0) * 1000.0, 2)

    total = len(results)
    succeeded = sum(1 for r in results if r["status"] == "ok")
    failed = total - succeeded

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

    return {
        "items": results,
        "totalItems": total,
        "succeededItems": succeeded,
        "failedItems": failed,
        "callStats": summarize_calls(results),
        "spanStats": {
            "checked": span_checked,
            "directHit": span_direct,
            "fallbackHit": span_fallback,
            "rejected": span_rejected,
            "rejectedRate": round(span_rejected / max(1, span_checked), 4) if span_checked else 0.0,
            "byAttr": span_by_attr,
        },
        "ledgerStats": gl_stats,
        "timingMs": {
            "wallMs": wall_ms,
            "cpuMs": cpu_ms,
            "extractWallMs": extract_wall_ms,
            "extractCpuMs": round(max(0, extract_cpu_ms - gl_stats.get("earlyGroupingCpuMs", 0)), 3),
            "groupingCpuMs": gl_stats["groupingCpuMs"],
            "ledgerCommitWallMs": gl_stats["ledgerCommitWallMs"],
            "ledgerCommitCpuMs": gl_stats["ledgerCommitCpuMs"],
            "groupingAndLedgerWallMs": gl_stats["groupingAndLedgerWallMs"],
            "groupingAndLedgerCpuMs": gl_stats["groupingAndLedgerCpuMs"],
        },
    }
