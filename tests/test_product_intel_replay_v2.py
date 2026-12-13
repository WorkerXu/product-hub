"""Comprehensive tests for full-fidelity reproducible record & replay (replay-bundle-v2).

Covers every requirement in docs/design/attr-m0-redesign.md Section 6 & review risk #4:
- All 9 synthetic transport scenarios (success, first-fail-then-available, partial multi-image fail,
  small image, corrupt image, no image, same URL different bytes, 400->truncation->200, timeout)
- Cold offline replay TWICE with chmod 0444 read-only bundle, URL mutated, original files deleted,
  network/SSH blocked (0 network calls), and encode_pil_image blocked (0 Pillow re-encoding drift)
- ContextVar isolation under async concurrency, shuffled order, and subset replay (A8/A9)
- Integrity errors (deleted event, corrupt blob, hash mismatch, unconsumed event, wrong version)
  penetrating v4_router / image_prep / v4_engine broad except blocks
- Signed-input SHA-256 conflict & atomic commit retry isolation
- Offline CLI guard refusing SSH/MySQL in replay mode
- Default `off` mode leaves online behavior completely unchanged
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import stat
from typing import Any
from unittest.mock import patch

import httpx
from PIL import Image, ImageDraw
import pytest

import product_intel.image_prep as image_prep_mod
from product_intel.image_prep import acquire_and_prepare_image, prepare_images
from product_intel.model_client import (
    ModelClient,
    ModelReplayMissError,
    ModelTimeoutError,
)
import product_intel.model_client as model_client_mod
from product_intel.offline_eval import (
    load_records_from_jsonl,
    main as offline_eval_main,
    run_offline_eval,
    run_offline_eval_v4,
)
from product_intel.replay_bundle import (
    OLD_BUNDLE_UNORDERED_SNAPSHOT_ERROR,
    REPLAY_BUNDLE_FORMAT_VERSION,
    RecordReplayContext,
    ReplayBundle,
    ReplayInputConflictError,
    ReplayIntegrityError,
    ReplayOfflineGuardError,
    canonical_json_dumps,
    get_active_replay_context,
    logical_call_scope,
    sha256_bytes,
    sha256_json,
)
from product_intel.schemas import DEFAULT_MODEL_SETTINGS
from product_intel.v4_engine import run_batch_v4, run_single_v4
from product_intel.v4_profile import DEFAULT_V4_PROFILE_DIR, compile_v4_bundle, load_v4_bundle_from_dir


def _make_png(width: int = 200, height: int = 200, fill: tuple[int, int, int] = (30, 90, 200)) -> bytes:
    img = Image.new("RGB", (width, height), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle([20, 20, width - 20, height - 20], fill=fill, outline=(10, 10, 10), width=3)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _chat_ok_json(obj: dict[str, Any], *, finish_reason: str = "stop", model: str = "fake-model") -> dict[str, Any]:
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": json.dumps(obj, ensure_ascii=False)},
                "finish_reason": finish_reason,
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
    }


def _route_resp(cat: str, sale_obj: str = "item") -> dict[str, Any]:
    return _chat_ok_json(
        {
            "saleObject": sale_obj,
            "evidence": "synthetic",
            "relation": "whole_product" if cat != "非主品类" else "out_of_scope",
            "category": cat,
            "textImageConflict": False,
            "confidence": "high",
        }
    )


def _extract_resp_for_body(body: dict[str, Any], *, text_blob: str = "") -> dict[str, Any]:
    schema = ((body.get("response_format") or {}).get("json_schema") or {}).get("schema") or {}
    props = schema.get("properties") or {}
    out: dict[str, Any] = {}
    for code, sub in props.items():
        sub_props = (sub or {}).get("properties") or {}
        if "values" in sub_props:
            out[code] = {"source_field": "", "span": "", "values": []}
        elif code == "brand" and "Starshore" in text_blob:
            out[code] = {"source_field": "title", "span": "Starshore", "value": "Starshore"}
        else:
            out[code] = {"source_field": "", "span": "", "value": None}
    return _chat_ok_json(out)


def test_full_v4_record_and_double_cold_offline_replay_with_url_change_and_deleted_file(tmp_path: Path) -> None:
    """Record 8 diverse V4 records (attached URL, attached local file, first-fail URL, small img,
    corrupt img, no img, same-URL different bytes, transport timeout), mutate URL & delete file,
    forbid network & Pillow re-encode, and cold-replay TWICE verifying exact item-by-item parity."""
    bundle_path = tmp_path / "v4_full_bundle.sqlite"
    local_img_file = tmp_path / "local_watch.png"
    img_a = _make_png(220, 220, (20, 40, 180))
    img_b = _make_png(220, 220, (190, 30, 50))
    img_c = _make_png(220, 220, (30, 160, 60))
    img_small = _make_png(48, 48, (90, 90, 90))
    local_img_file.write_bytes(img_a)

    # Stateful synthetic image HTTP server:
    # - /flaky.png fails with 503 during record, then succeeds with 200 later!
    # - /same.png serves img_b on call 1 and img_c on call 2 (same URL, different bytes!)
    # - /good.png serves img_a during record, then changes to img_c later!
    img_phase = {"mode": "record", "same_calls": 0}

    def image_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/good.png":
            return httpx.Response(200, content=img_a if img_phase["mode"] == "record" else img_c, headers={"Content-Type": "image/png"})
        if path == "/flaky.png":
            if img_phase["mode"] == "record":
                return httpx.Response(503, text="upstream temporarily unavailable")
            return httpx.Response(200, content=img_b, headers={"Content-Type": "image/png"})
        if path == "/small.png":
            return httpx.Response(200, content=img_small, headers={"Content-Type": "image/png"})
        if path == "/corrupt.png":
            return httpx.Response(200, content=b"NOT_A_VALID_IMAGE_BYTES_12345", headers={"Content-Type": "image/jpeg"})
        if path == "/same.png":
            img_phase["same_calls"] += 1
            body = img_b if img_phase["same_calls"] == 1 else img_c
            return httpx.Response(200, content=body, headers={"Content-Type": "image/png"})
        return httpx.Response(404, text="not found")

    # Synthetic LLM server: detects image vs text routing and injects timeout on rec_timeout
    def llm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        msgs = body.get("messages") or []
        user_content = msgs[-1].get("content")
        is_image_call = isinstance(user_content, list)
        text_blob = (
            " ".join(str(p.get("text") or "") for p in user_content if isinstance(p, dict))
            if is_image_call
            else str(user_content)
        )
        if "TRIGGER_TIMEOUT" in text_blob:
            raise httpx.ReadTimeout("simulated model timeout")
        # Route call vs extract call
        schema_name = ((body.get("response_format") or {}).get("json_schema") or {}).get("name") or ""
        if schema_name == "v4_route_classification":
            if is_image_call:
                return httpx.Response(200, json=_route_resp("箱包", "handbag"))
            return httpx.Response(200, json=_route_resp("首饰/饰品", "pendant"))
        return httpx.Response(200, json=_extract_resp_for_body(body, text_blob=text_blob))

    # All records use mixed std_sku "饰品" with brand+model only so CPU escalates to 4B with needImage=True!
    records = [
        {
            "id": "rec_url_ok",
            "datasetName": "std_sku_products",
            "payload": {"category_name": "首饰", "parent_category_name": "饰品", "title": "Starshore M101"},
            "images": ["http://img.synthetic.local/good.png"],
        },
        {
            "id": "rec_file_ok",
            "datasetName": "std_sku_products",
            "payload": {"category_name": "首饰", "parent_category_name": "饰品", "title": "Starshore M102"},
            "images": [str(local_img_file)],
        },
        {
            "id": "rec_flaky_fail",
            "datasetName": "std_sku_products",
            "payload": {"category_name": "首饰", "parent_category_name": "饰品", "title": "Starshore M103"},
            "images": ["http://img.synthetic.local/flaky.png"],
        },
        {
            "id": "rec_small_img",
            "datasetName": "std_sku_products",
            "payload": {"category_name": "首饰", "parent_category_name": "饰品", "title": "Starshore M104"},
            "images": ["http://img.synthetic.local/small.png"],
        },
        {
            "id": "rec_corrupt_img",
            "datasetName": "std_sku_products",
            "payload": {"category_name": "首饰", "parent_category_name": "饰品", "title": "Starshore M105"},
            "images": ["http://img.synthetic.local/corrupt.png"],
        },
        {
            "id": "rec_no_img",
            "datasetName": "std_sku_products",
            "payload": {"category_name": "首饰", "parent_category_name": "饰品", "title": "Starshore M106"},
            "images": [],
        },
        {
            "id": "rec_same_url_1",
            "datasetName": "std_sku_products",
            "payload": {"category_name": "首饰", "parent_category_name": "饰品", "title": "Starshore M107"},
            "images": ["http://img.synthetic.local/same.png"],
        },
        {
            "id": "rec_same_url_2",
            "datasetName": "std_sku_products",
            "payload": {"category_name": "首饰", "parent_category_name": "饰品", "title": "Starshore M108"},
            "images": ["http://img.synthetic.local/same.png"],
        },
        {
            "id": "rec_timeout",
            "datasetName": "std_sku_products",
            "payload": {"category_name": "首饰", "parent_category_name": "饰品", "title": "Starshore TRIGGER_TIMEOUT"},
            "images": [],
        },
        {
            "id": "rec_cpu_zero_llm",
            "datasetName": "xbiao_watch_products",
            "payload": {"title": "星岸 腕表 表径40mm", "brand_name": "星岸", "case_diameter_raw": "40mm"},
            "images": [],
        },
    ]

    pred_rec_path = tmp_path / "preds_record.jsonl"
    rep_record = asyncio.run(
        run_offline_eval_v4(
            records=records,
            mode="record",
            record_db_path=bundle_path,
            replay_format="v2",
            concurrency=1,  # deterministic same.png call order 1->img_b, 2->img_c
            include_images=True,
            export_predictions_path=pred_rec_path,
            transport=httpx.MockTransport(llm_handler),
            image_transport=httpx.MockTransport(image_handler),
        )
    )
    assert rep_record["meta"]["bundleFormat"] == REPLAY_BUNDLE_FORMAT_VERSION
    assert rep_record["meta"]["v2IntegrityCertified"] is True
    assert rep_record["summary"]["totalRecords"] == 10
    assert rep_record["summary"]["succeededRecords"] == 9
    assert rep_record["summary"]["failedRecords"] == 1  # rec_timeout

    # Verify bundle stored SHA-256 deduplicated blobs AND distinct processed blobs for same_url_1 vs same_url_2
    ro_b = ReplayBundle.open_readonly(bundle_path, verify=True)
    try:
        ev_s1 = ro_b.get_committed_record_events("rec_same_url_1")
        ev_s2 = ro_b.get_committed_record_events("rec_same_url_2")
        assert ev_s1[0].payload["raw_sha256"] == sha256_bytes(img_b)
        assert ev_s2[0].payload["raw_sha256"] == sha256_bytes(img_c)
        assert ev_s1[0].payload["processed_sha256"] != ev_s2[0].payload["processed_sha256"]

        # Corrupt image still saved its raw bytes!
        ev_corrupt = ro_b.get_committed_record_events("rec_corrupt_img")
        assert ev_corrupt[0].payload["status"] == "decode_error"
        assert ev_corrupt[0].payload["raw_sha256"] == sha256_bytes(b"NOT_A_VALID_IMAGE_BYTES_12345")

        # Flaky URL recorded HTTP 503 failure and fallback_text_only branch!
        ev_flaky = ro_b.get_committed_record_events("rec_flaky_fail")
        assert ev_flaky[0].payload["status"] == "download_http_error"
        assert ev_flaky[0].payload["http_status"] == 503
        assert ev_flaky[0].payload["branch"] == "fallback_text_only"

        # Small image recorded size_gate_skipped and raw_sha256!
        ev_small = ro_b.get_committed_record_events("rec_small_img")
        assert ev_small[0].payload["status"] == "size_gate_skipped"
        assert ev_small[0].payload["original_size"] == [48, 48]

        # Timeout recorded llm timeout event!
        ev_to = ro_b.get_committed_record_events("rec_timeout")
        assert any(e.event_kind == "llm" and e.payload["outcome"] == "timeout" for e in ev_to)
    finally:
        ro_b.close()

    # Now MUTATE external world:
    # 1. URL /good.png now serves DIFFERENT bytes, /flaky.png is now 200 OK!
    img_phase["mode"] = "mutated_after_record"
    # 2. DELETE the original local image file!
    local_img_file.unlink()
    assert not local_img_file.exists()
    # 3. Make bundle read-only (chmod 0444)!
    bundle_path.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)

    network_calls = {"count": 0}
    encode_calls = {"count": 0}

    class _ForbidAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            network_calls["count"] += 1
            raise AssertionError("Network httpx.AsyncClient MUST NOT be created in offline replay mode!")

    def _forbid_encode(*args: Any, **kwargs: Any) -> Any:
        encode_calls["count"] += 1
        raise AssertionError("encode_pil_image MUST NOT be called in replay mode (must reuse stored bytes)!")

    pred_replay_1 = tmp_path / "preds_replay_1.jsonl"
    pred_replay_2 = tmp_path / "preds_replay_2.jsonl"

    try:
        with (
            patch("httpx.AsyncClient", _ForbidAsyncClient),
            patch.object(image_prep_mod, "encode_pil_image", _forbid_encode),
        ):
            # Cold Replay #1 (concurrent!)
            rep1 = asyncio.run(
                run_offline_eval_v4(
                    records=records,
                    mode="replay",
                    replay_db_path=bundle_path,
                    replay_format="v2",
                    strict_manifest_records=True,
                    concurrency=8,
                    include_images=True,
                    export_predictions_path=pred_replay_1,
                )
            )
            # Cold Replay #2 (shuffled order + from frozen bundle snapshots with records=None!)
            rep2 = asyncio.run(
                run_offline_eval_v4(
                    records=None,
                    mode="replay",
                    replay_db_path=bundle_path,
                    replay_format="v2",
                    strict_manifest_records=True,
                    concurrency=8,
                    include_images=True,
                    export_predictions_path=pred_replay_2,
                )
            )
    finally:
        bundle_path.chmod(stat.S_IRUSR | stat.S_IWUSR)

    assert network_calls["count"] == 0
    assert encode_calls["count"] == 0

    for rep in (rep1, rep2):
        assert rep["meta"]["v2IntegrityCertified"] is True
        assert rep["replayParity"]["checkedRecords"] == 10
        assert rep["replayParity"]["matchedRecords"] == 10
        assert rep["replayParity"]["mismatchedRecords"] == 0

    # Predictions MUST match line-by-line across record, cold replay #1, and cold replay #2!
    rec_lines = pred_rec_path.read_text(encoding="utf-8")
    r1_lines = pred_replay_1.read_text(encoding="utf-8")
    r2_lines = pred_replay_2.read_text(encoding="utf-8")
    assert r1_lines == rec_lines
    assert r2_lines == rec_lines

    # Specifically verify rec_flaky_fail kept its text-only category ("首饰/饰品"), NOT the mutated image category ("箱包")!
    by_id = {json.loads(line)["record_id"]: json.loads(line) for line in r1_lines.splitlines() if line.strip()}
    assert by_id["rec_url_ok"]["category"] == "箱包"
    assert by_id["rec_file_ok"]["category"] == "箱包"
    assert by_id["rec_flaky_fail"]["category"] == "首饰/饰品"
    assert by_id["rec_small_img"]["category"] == "首饰/饰品"
    assert by_id["rec_corrupt_img"]["category"] == "首饰/饰品"
    assert by_id["rec_no_img"]["category"] == "首饰/饰品"
    assert by_id["rec_timeout"]["item_status"] == "FAILED"


def test_partial_multi_image_failure_and_schema_reject_truncation_retry_replay(tmp_path: Path) -> None:
    """Verify partial multi-image failures (`prepare_images`) and ordered 400 -> truncation -> 200 replay."""
    bundle_path = tmp_path / "multi_and_retry.sqlite"
    good_png = _make_png(180, 180, (100, 150, 50))

    def img_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/i0.png":
            return httpx.Response(500, text="server error")
        if req.url.path == "/i1.png":
            return httpx.Response(200, content=good_png, headers={"Content-Type": "image/png"})
        if req.url.path == "/i2.png":
            return httpx.Response(200, content=b"CORRUPT", headers={"Content-Type": "image/png"})
        return httpx.Response(404)

    # Sequence of 3 responses for ONE chat_completion call:
    # 1. HTTP 400 (schema reject -> fallback without response_format)
    # 2. HTTP 200 finish_reason="length" (truncation -> retry with doubled max_completion_tokens)
    # 3. HTTP 200 valid JSON
    llm_seq = {"n": 0}

    def llm_handler(req: httpx.Request) -> httpx.Response:
        llm_seq["n"] += 1
        if llm_seq["n"] == 1:
            return httpx.Response(400, text="unsupported response_format")
        if llm_seq["n"] == 2:
            return httpx.Response(200, json=_chat_ok_json({"partial": True}, finish_reason="length"))
        return httpx.Response(200, json=_chat_ok_json({"ok": True, "seq": 3}, finish_reason="stop"))

    async def _run_scenario(mode: str, bundle: ReplayBundle) -> tuple[list[str], list[dict[str, Any]], dict[str, Any]]:
        settings = {
            **DEFAULT_MODEL_SETTINGS,
            "defaultModel": {
                **DEFAULT_MODEL_SETTINGS["defaultModel"],
                "baseUrl": "http://mock.local/v1",
                "model": "fake-9b",
            },
        }
        mc = ModelClient(
            settings=settings,
            transport=httpx.MockTransport(llm_handler) if mode == "record" else None,
            replay_bundle=bundle,
        )
        try:
            with bundle.record_scope("rec_combo"):
                async with httpx.AsyncClient(transport=httpx.MockTransport(img_handler)) as img_cli:
                    with logical_call_scope("multi_img"):
                        prepped, errs = await prepare_images(
                            [
                                "http://img.local/i0.png",
                                "http://img.local/i1.png",
                                "http://img.local/i2.png",
                            ],
                            http_client=img_cli if mode == "record" else None,
                        )
                with logical_call_scope("retry_call"):
                    res = await mc.chat_completion(
                        static_system_prompt="Return JSON.",
                        user_content="test",
                        expect_json=True,
                        retry_on_truncation=True,
                        strict_mode=False,
                        response_format={"type": "json_schema", "json_schema": {"name": "x", "schema": {"type": "object"}}},
                    )
            return [p.sha256 for p in prepped], errs, {"parsed": res.parsedJson, "retried": res.retriedForTruncation}
        finally:
            await mc.aclose()

    rec_b = ReplayBundle.open_for_record(bundle_path)
    try:
        shas_rec, errs_rec, llm_rec = asyncio.run(_run_scenario("record", rec_b))
        rec_b.seal_manifest(expected_record_ids=["rec_combo"])
    finally:
        rec_b.close()

    assert len(shas_rec) == 1
    assert len(errs_rec) == 2
    assert llm_rec == {"parsed": {"ok": True, "seq": 3}, "retried": True}

    # Replay offline twice -> exact same prepared SHA-256, errors, and retry sequence!
    for _ in range(2):
        ro_b = ReplayBundle.open_readonly(bundle_path, verify=True)
        try:
            shas_rep, errs_rep, llm_rep = asyncio.run(_run_scenario("replay", ro_b))
            assert shas_rep == shas_rec
            assert len(errs_rep) == 2
            assert llm_rep == llm_rec
        finally:
            ro_b.close()


def test_concurrency_subset_and_shuffled_order_replay_with_contextvar(tmp_path: Path) -> None:
    """Verify ContextVar isolates 16 concurrent records and supports 50+50 subset & reversed replay."""
    bundle_path = tmp_path / "concurrent_bundle.sqlite"
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))

    # Build 12 distinct images and records with distinct colors so any cross-talk is caught immediately
    imgs = [_make_png(160, 160, (10 + i * 18, 50, 200 - i * 10)) for i in range(12)]
    records = [
        {
            "recordId": f"conc_{i:02d}",
            "sourceDataset": "std_sku_products",
            "item": {"category_name": "首饰", "parent_category_name": "饰品", "title": f"Starshore C{i:02d}"},
            "images": [f"http://img.local/c{i:02d}.png"],
        }
        for i in range(12)
    ]

    def img_handler(req: httpx.Request) -> httpx.Response:
        idx = int(req.url.path.strip("/c.png"))
        return httpx.Response(200, content=imgs[idx], headers={"Content-Type": "image/png"})

    def llm_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        schema_name = ((body.get("response_format") or {}).get("json_schema") or {}).get("name") or ""
        if schema_name == "v4_route_classification":
            return httpx.Response(200, json=_route_resp("箱包", "bag"))
        return httpx.Response(200, json=_extract_resp_for_body(body))

    settings = {
        **DEFAULT_MODEL_SETTINGS,
        "defaultModel": {**DEFAULT_MODEL_SETTINGS["defaultModel"], "baseUrl": "http://mock.local/v1", "model": "m9b"},
        "advancedModel": {**DEFAULT_MODEL_SETTINGS["advancedModel"], "enabled": True, "baseUrl": "http://mock.local/v1", "model": "m4b"},
    }

    rec_b = ReplayBundle.open_for_record(bundle_path)
    mc_rec = ModelClient(settings=settings, transport=httpx.MockTransport(llm_handler), replay_bundle=rec_b)
    try:
        out_rec = asyncio.run(
            run_batch_v4(
                compiled=compiled,
                records=records,
                model_client=mc_rec,
                concurrency=12,
                allow_visual_routing=True,
                image_transport=httpx.MockTransport(img_handler),
            )
        )
        rec_b.seal_manifest(expected_record_ids=[r["recordId"] for r in records])
    finally:
        asyncio.run(mc_rec.aclose())
        rec_b.close()

    rec_by_id = {x["recordId"]: x["trace"]["route"]["trace"]["imageProcessedSha256"] for x in out_rec["items"]}
    assert len(set(rec_by_id.values())) == 12  # All 12 got their own unique processed image SHA-256!

    # Replay in two 6+6 subsets AND reversed order under concurrency=12!
    ro_b = ReplayBundle.open_readonly(bundle_path, verify=True)
    mc_rep = ModelClient(settings=settings, replay_bundle=ro_b)
    try:
        sub1 = asyncio.run(run_batch_v4(compiled=compiled, records=records[:6], model_client=mc_rep, concurrency=6))
        sub2 = asyncio.run(run_batch_v4(compiled=compiled, records=records[6:], model_client=mc_rep, concurrency=6))
        rev = asyncio.run(run_batch_v4(compiled=compiled, records=list(reversed(records)), model_client=mc_rep, concurrency=12))
    finally:
        asyncio.run(mc_rep.aclose())
        ro_b.close()

    split_by_id = {
        x["recordId"]: x["trace"]["route"]["trace"]["imageProcessedSha256"]
        for x in [*sub1["items"], *sub2["items"]]
    }
    rev_by_id = {x["recordId"]: x["trace"]["route"]["trace"]["imageProcessedSha256"] for x in rev["items"]}
    assert split_by_id == rec_by_id
    assert rev_by_id == rec_by_id


def test_integrity_errors_penetrate_broad_excepts_on_deleted_event_corrupt_blob_and_unconsumed(tmp_path: Path) -> None:
    """Deleting an event, corrupting a blob, or leaving an unconsumed event MUST raise ReplayIntegrityError
    and NEVER be swallowed by v4_router / image_prep / v4_engine."""
    base_bundle = tmp_path / "base.sqlite"
    img_ok = _make_png(180, 180, (120, 40, 210))

    def img_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/fail.png":
            return httpx.Response(503, text="down")
        return httpx.Response(200, content=img_ok, headers={"Content-Type": "image/png"})

    def llm_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        schema_name = ((body.get("response_format") or {}).get("json_schema") or {}).get("name") or ""
        if schema_name == "v4_route_classification":
            return httpx.Response(200, json=_route_resp("非主品类", "box"))
        return httpx.Response(200, json=_extract_resp_for_body(body))

    records = [
        {
            "id": "r_img_ok",
            "datasetName": "std_sku_products",
            "payload": {"category_name": "首饰", "parent_category_name": "饰品", "title": "Starshore X1"},
            "images": ["http://img.local/ok.png"],
        },
        {
            "id": "r_img_fail",
            "datasetName": "std_sku_products",
            "payload": {"category_name": "首饰", "parent_category_name": "饰品", "title": "Starshore X2"},
            "images": ["http://img.local/fail.png"],
        },
    ]

    asyncio.run(
        run_offline_eval_v4(
            records=records,
            mode="record",
            record_db_path=base_bundle,
            replay_format="v2",
            include_images=True,
            transport=httpx.MockTransport(llm_handler),
            image_transport=httpx.MockTransport(img_handler),
        )
    )

    # 1. Deliberately DELETE the image failure event -> fails verify_integrity AND penetrates v4_router at runtime!
    del_bundle = tmp_path / "deleted_event.sqlite"
    del_bundle.write_bytes(base_bundle.read_bytes())
    conn = sqlite3.connect(str(del_bundle))
    conn.execute("DELETE FROM record_events WHERE record_id = 'r_img_fail' AND event_kind = 'image'")
    conn.commit()
    conn.close()

    with pytest.raises(ReplayIntegrityError):
        asyncio.run(run_offline_eval_v4(records=records, mode="replay", replay_db_path=del_bundle, replay_format="v2"))

    # Even if opened with verify=False, runtime execution MUST still fail & penetrate v4_router except Exception!
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))
    ro_del = ReplayBundle.open_readonly(del_bundle, verify=False)
    mc_del = ModelClient(
        settings={
            **DEFAULT_MODEL_SETTINGS,
            "defaultModel": {**DEFAULT_MODEL_SETTINGS["defaultModel"], "model": "tencent/WeMM-Ecom-9B-FP8"},
            "advancedModel": {**DEFAULT_MODEL_SETTINGS["advancedModel"], "enabled": True, "baseUrl": "http://x/v1", "model": "Qwen/Qwen3-VL-4B-Instruct-FP8"},
        },
        replay_bundle=ro_del,
    )
    try:
        with pytest.raises((ReplayIntegrityError, ModelReplayMissError)):
            asyncio.run(
                run_single_v4(
                    compiled=compiled,
                    record={
                        "recordId": "r_img_fail",
                        "sourceDataset": "std_sku_products",
                        "item": records[1]["payload"],
                        "images": records[1]["images"],
                    },
                    model_client=mc_del,
                    allow_visual_routing=True,
                )
            )
    finally:
        asyncio.run(mc_del.aclose())
        ro_del.close()

    # 2. Deliberately CORRUPT one byte of stored media_blobs -> ReplayIntegrityError!
    corrupt_bundle = tmp_path / "corrupt_blob.sqlite"
    corrupt_bundle.write_bytes(base_bundle.read_bytes())
    conn = sqlite3.connect(str(corrupt_bundle))
    row = conn.execute("SELECT sha256, data FROM media_blobs LIMIT 1").fetchone()
    assert row is not None
    tampered = bytearray(row[1])
    tampered[0] ^= 0xFF
    conn.execute("UPDATE media_blobs SET data = ? WHERE sha256 = ?", (sqlite3.Binary(bytes(tampered)), row[0]))
    conn.commit()
    conn.close()

    with pytest.raises(ReplayIntegrityError, match="Corrupted"):
        ReplayBundle.open_readonly(corrupt_bundle, verify=True)

    # Even with verify=False, runtime blob read inside v4_router MUST penetrate except Exception!
    ro_cor = ReplayBundle.open_readonly(corrupt_bundle, verify=False)
    mc_cor = ModelClient(
        settings={
            **DEFAULT_MODEL_SETTINGS,
            "defaultModel": {**DEFAULT_MODEL_SETTINGS["defaultModel"], "model": "tencent/WeMM-Ecom-9B-FP8"},
            "advancedModel": {**DEFAULT_MODEL_SETTINGS["advancedModel"], "enabled": True, "baseUrl": "http://x/v1", "model": "Qwen/Qwen3-VL-4B-Instruct-FP8"},
        },
        replay_bundle=ro_cor,
    )
    try:
        with pytest.raises(ReplayIntegrityError, match="Corrupted"):
            asyncio.run(
                run_single_v4(
                    compiled=compiled,
                    record={
                        "recordId": "r_img_ok",
                        "sourceDataset": "std_sku_products",
                        "item": records[0]["payload"],
                        "images": records[0]["images"],
                    },
                    model_client=mc_cor,
                    allow_visual_routing=True,
                )
            )
    finally:
        asyncio.run(mc_cor.aclose())
        ro_cor.close()

    # 3. Extra UNCONSUMED trailing event -> raises ReplayIntegrityError!
    uncons_bundle = tmp_path / "unconsumed.sqlite"
    uncons_bundle.write_bytes(base_bundle.read_bytes())
    conn = sqlite3.connect(str(uncons_bundle))
    conn.row_factory = sqlite3.Row
    crow = conn.execute("SELECT attempt_id, event_count, llm_event_count FROM record_commits WHERE record_id = 'r_img_ok'").fetchone()
    assert crow is not None
    next_seq = int(crow["event_count"])
    conn.execute(
        """
        INSERT INTO record_events (record_id, attempt_id, event_seq, event_kind, logical_call, attempt_seq, payload_json, created_at)
        VALUES ('r_img_ok', ?, ?, 'llm', 'v4.extra', 0, ?, '2026-12-12T00:00:00Z')
        """,
        (int(crow["attempt_id"]), next_seq, canonical_json_dumps({"request_hash": "deadbeef", "model": "m", "tier": "default", "outcome": "http_response", "http_status": 200, "response_text": "{}"})),
    )
    conn.execute(
        "UPDATE record_commits SET event_count = ?, llm_event_count = ? WHERE record_id = 'r_img_ok'",
        (next_seq + 1, int(crow["llm_event_count"]) + 1),
    )
    conn.execute("UPDATE bundle_manifest SET sealed = 0 WHERE id = 1")
    conn.commit()
    conn.close()

    with pytest.raises(ReplayIntegrityError, match="Unconsumed replay events"):
        asyncio.run(
            run_offline_eval_v4(
                records=[records[0]],
                mode="replay",
                replay_db_path=uncons_bundle,
                replay_format="v2",
                include_images=True,
            )
        )


def test_signed_input_conflict_atomic_retry_offline_cli_guard_and_default_off(tmp_path: Path) -> None:
    """Verify signed-input SHA-256 conflict, atomic retry commit, offline CLI SSH guard, and default `off`."""
    # 1. Signed input conflict aborts without committing record
    b_path = tmp_path / "signed.sqlite"
    img_bytes = _make_png(160, 160, (10, 200, 10))
    b_rec = ReplayBundle.open_for_record(b_path)
    try:
        with pytest.raises(ReplayInputConflictError):
            with b_rec.record_scope("r_conflict", expected_image_sha256_by_index={0: "0" * 64}):
                async def _go() -> None:
                    async with httpx.AsyncClient(
                        transport=httpx.MockTransport(lambda req: httpx.Response(200, content=img_bytes))
                    ) as cli:
                        await acquire_and_prepare_image("http://img.local/x.png", http_client=cli)
                asyncio.run(_go())
        # Must NOT have committed r_conflict!
        with pytest.raises(ReplayIntegrityError):
            b_rec.get_committed_record_events("r_conflict")

        # Retry with correct expected SHA-256 commits cleanly as attempt_id = 1
        with b_rec.record_scope("r_conflict", expected_image_sha256_by_index={0: sha256_bytes(img_bytes)}):
            async def _go_ok() -> None:
                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(lambda req: httpx.Response(200, content=img_bytes))
                ) as cli:
                    res = await acquire_and_prepare_image("http://img.local/x.png", http_client=cli)
                    assert res.status == "attached"
            asyncio.run(_go_ok())
        assert len(b_rec.get_committed_record_events("r_conflict")) == 1
    finally:
        b_rec.close()

    # 2. Offline CLI guard refuses SSH/MySQL in replay mode BEFORE calling subprocess/ssh
    with patch("product_intel.offline_eval.fetch_records_from_india_ssh") as mock_ssh:
        with pytest.raises(ReplayOfflineGuardError):
            offline_eval_main(
                [
                    "--engine",
                    "v4",
                    "--mode",
                    "replay",
                    "--replay-db",
                    str(tmp_path / "nonexistent.sqlite"),
                    "--dataset",
                    "xbiao_watch_products",
                    "--limit",
                    "5",
                ]
            )
        mock_ssh.assert_not_called()

    with patch("product_intel.offline_eval.export_profile_snapshot_from_india_ssh") as mock_prof_ssh:
        with pytest.raises(ReplayOfflineGuardError):
            offline_eval_main(
                [
                    "--engine",
                    "v4",
                    "--mode",
                    "replay",
                    "--replay-db",
                    str(b_path),
                    "--clone-profile-from-india",
                    "prof_1",
                ]
            )
        mock_prof_ssh.assert_not_called()

    # 3. Default `off` mode: ContextVar is None, online behavior completely unchanged
    assert get_active_replay_context() is None
    f_img = tmp_path / "off_mode.png"
    f_img.write_bytes(img_bytes)
    res_off = asyncio.run(acquire_and_prepare_image(str(f_img), min_short_edge_px=100))
    assert res_off.status == "attached"
    assert res_off.prepared is not None
    assert res_off.rawSha256 == sha256_bytes(img_bytes)


def test_duplicate_request_hash_order_shared_blob_dir_and_offline_cli_from_frozen_bundle(tmp_path: Path) -> None:
    """Verify:
    1. Identical request_hash called twice preserves both distinct responses in order (no v1 overwrite).
    2. External SHA-256 shared_blob_dirs resolution & corruption detection.
    3. Offline CLI `--engine v4 --mode replay --replay-db <v2_bundle>` runs from frozen snapshots
       with ZERO network/SSH calls and includes 0-LLM CPU-routed terminal records.
    """
    # 1. Same request_hash returning 2 distinct responses in sequence
    dup_bundle = tmp_path / "dup_hash.sqlite"
    call_cnt = {"n": 0}

    def dup_handler(req: httpx.Request) -> httpx.Response:
        call_cnt["n"] += 1
        return httpx.Response(200, json=_chat_ok_json({"attempt": call_cnt["n"]}))

    settings = {
        **DEFAULT_MODEL_SETTINGS,
        "defaultModel": {**DEFAULT_MODEL_SETTINGS["defaultModel"], "baseUrl": "http://mock.local/v1", "model": "m9b"},
    }
    b_dup = ReplayBundle.open_for_record(dup_bundle)
    mc_dup = ModelClient(settings=settings, transport=httpx.MockTransport(dup_handler), replay_bundle=b_dup)
    try:
        with b_dup.record_scope("rec_dup"):
            r1 = asyncio.run(
                mc_dup.chat_completion(
                    static_system_prompt="Return JSON.",
                    user_content="identical payload",
                    expect_json=True,
                )
            )
            r2 = asyncio.run(
                mc_dup.chat_completion(
                    static_system_prompt="Return JSON.",
                    user_content="identical payload",
                    expect_json=True,
                )
            )
        b_dup.seal_manifest(expected_record_ids=["rec_dup"])
    finally:
        asyncio.run(mc_dup.aclose())
        b_dup.close()

    assert r1.parsedJson == {"attempt": 1}
    assert r2.parsedJson == {"attempt": 2}

    ro_dup = ReplayBundle.open_readonly(dup_bundle, verify=True)
    mc_dup_rep = ModelClient(settings=settings, replay_bundle=ro_dup)
    try:
        with ro_dup.record_scope("rec_dup"):
            p1 = asyncio.run(
                mc_dup_rep.chat_completion(
                    static_system_prompt="Return JSON.",
                    user_content="identical payload",
                    expect_json=True,
                )
            )
            p2 = asyncio.run(
                mc_dup_rep.chat_completion(
                    static_system_prompt="Return JSON.",
                    user_content="identical payload",
                    expect_json=True,
                )
            )
    finally:
        asyncio.run(mc_dup_rep.aclose())
        ro_dup.close()

    assert p1.parsedJson == {"attempt": 1}
    assert p2.parsedJson == {"attempt": 2}

    # 2. Shared external SHA-256 blob dir + corruption check
    sb_bundle = tmp_path / "shared_blob.sqlite"
    shared_dir = tmp_path / "shared_blobs"
    img_raw = _make_png(160, 160, (80, 120, 200))
    raw_sha = sha256_bytes(img_raw)

    b_sb = ReplayBundle.open_for_record(sb_bundle)
    try:
        with b_sb.record_scope("r_sb"):
            async def _fetch_sb() -> None:
                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(lambda req: httpx.Response(200, content=img_raw))
                ) as cli:
                    res = await acquire_and_prepare_image("http://img.local/sb.png", http_client=cli)
                    assert res.status == "attached"
            asyncio.run(_fetch_sb())
    finally:
        b_sb.close()

    # Move raw blob out of SQLite into external shared_blobs/<sha[:2]>/<sha>
    ext_blob_file = shared_dir / raw_sha[:2] / raw_sha
    ext_blob_file.parent.mkdir(parents=True, exist_ok=True)
    ext_blob_file.write_bytes(img_raw)
    conn = sqlite3.connect(str(sb_bundle))
    conn.execute("DELETE FROM media_blobs WHERE sha256 = ?", (raw_sha,))
    conn.commit()
    conn.close()

    # Without shared_blob_dirs -> missing blob error!
    with pytest.raises(ReplayIntegrityError, match="Missing media blob"):
        ReplayBundle.open_readonly(sb_bundle, verify=True)

    # With shared_blob_dirs -> verifies cleanly!
    ro_sb = ReplayBundle.open_readonly(sb_bundle, shared_blob_dirs=[shared_dir], verify=True)
    ro_sb.close()

    # Corrupting external blob -> ReplayIntegrityError!
    ext_blob_file.write_bytes(b"corrupted_external_bytes")
    with pytest.raises(ReplayIntegrityError, match="Corrupted external shared blob"):
        ReplayBundle.open_readonly(sb_bundle, shared_blob_dirs=[shared_dir], verify=True)

    # 3. Offline CLI `--mode replay` directly from frozen v2 bundle (including 0-LLM record!)
    cli_bundle = tmp_path / "cli_v2.sqlite"
    cli_out = tmp_path / "cli_report.json"
    cli_preds = tmp_path / "cli_preds.jsonl"
    cli_records = [
        {
            "id": "cli_zero_llm",
            "datasetName": "ahs_unmapped_sku_products",
            "payload": {"title": "瓷器 茶杯 茶具套装"},
            "images": [],
        },
        {
            "id": "cli_watch",
            "datasetName": "xbiao_watch_products",
            "payload": {"title": "星岸 腕表 40mm", "brand_name": "星岸", "case_diameter_raw": "40mm"},
            "images": [],
        },
    ]
    asyncio.run(
        run_offline_eval_v4(
            records=cli_records,
            mode="record",
            record_db_path=cli_bundle,
            replay_format="v2",
            include_images=False,
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, json=_extract_resp_for_body(json.loads(req.content.decode("utf-8"))))
            ),
        )
    )
    # Confirm cli_zero_llm really had 0 LLM events committed
    ro_cli = ReplayBundle.open_readonly(cli_bundle, verify=True)
    try:
        zero_evs = ro_cli.get_committed_record_events("cli_zero_llm")
        assert len(zero_evs) == 0
    finally:
        ro_cli.close()

    with patch("product_intel.offline_eval.fetch_records_from_india_ssh") as mock_ssh:
        rc = offline_eval_main(
            [
                "--engine",
                "v4",
                "--mode",
                "replay",
                "--replay-db",
                str(cli_bundle),
                "--no-images",
                "--strict-manifest-records",
                "--export-predictions",
                str(cli_preds),
                "--output",
                str(cli_out),
            ]
        )
        assert rc == 0
        mock_ssh.assert_not_called()
    rep_cli = json.loads(cli_out.read_text(encoding="utf-8"))
    assert rep_cli["meta"]["v2IntegrityCertified"] is True
    assert rep_cli["replayParity"]["matchedRecords"] == 2
    assert rep_cli["replayParity"]["mismatchedRecords"] == 0
    assert len([ln for ln in cli_preds.read_text(encoding="utf-8").splitlines() if ln.strip()]) == 2


def test_frozen_input_preserves_non_alpha_order_expected_shas_multi_image_and_double_cold_replay(
    tmp_path: Path,
) -> None:
    """Defect 1 & 2 regression:
    - Non-alphabetical top-level & nested payload keys (including std_sku properties_map/arguments_map,
      xbiao raw_specs, and unbound dataset keys)
    - Snake-case `record_id` & `dataset_name` input records
    - `expectedImageSha256ByIndex` preserved in frozen snapshots & verified on replay
    - Multi-image inputs & image failure branches (503, decode_error)
    - Record -> disable network & Pillow re-encode -> cold-replay TWICE using ONLY the bundle
      (no --records-jsonl), verifying byte-exact request hashes, event sequences, and predictions.
    """
    bundle_path = tmp_path / "non_alpha_frozen.sqlite"
    jsonl_path = tmp_path / "synthetic_inputs.jsonl"

    img0 = _make_png(220, 220, (25, 80, 190))
    img1 = _make_png(220, 220, (180, 40, 60))
    img2 = _make_png(220, 220, (40, 170, 90))
    corrupt_bytes = b"SYNTHETIC_CORRUPT_IMAGE_PAYLOAD_XYZ"

    sha0 = sha256_bytes(img0)
    sha1 = sha256_bytes(img1)
    sha2 = sha256_bytes(img2)
    sha_corrupt = sha256_bytes(corrupt_bytes)

    # Deliberately non-alphabetical keys at both top-level and nested map levels!
    raw_jsonl_entries: list[dict[str, Any]] = [
        {
            "record_id": "syn_nested_multi_ok",
            "dataset_name": "std_sku_products",
            "payload": {
                "z_extra": "尾部字段",
                "title": "Starshore M901",
                "category_name": "首饰",
                "parent_category_name": "饰品",
                "properties_map": {
                    "颜色": "黑色",
                    "材质": "小牛皮",
                    "品牌": "Starshore",
                    "风格": "简约",
                },
                "arguments_map": {
                    "产地": "意大利",
                    "工艺": "手工",
                },
                "image_urls": ["http://img.syn.local/multi2.png"],
            },
            "images": [
                "http://img.syn.local/multi0.png",
                "http://img.syn.local/multi1.png",
            ],
            "expectedImageSha256ByIndex": {
                "0": sha0,
                "1": sha1,
                "2": sha2,
            },
        },
        {
            "record_id": "syn_unbound_non_alpha_img_fail",
            "dataset_name": "synthetic_unbound_ds",
            "payload": {
                "zeta_field": "深蓝表盘",
                "title": "Starshore X200",
                "alpha_field": "精钢表壳",
                "mid_nested": {
                    "z_sub": "第二项",
                    "a_sub": "第一项",
                },
            },
            "images": [
                "http://img.syn.local/flaky503.png",
                "http://img.syn.local/multi1.png",
            ],
            "expectedImageSha256ByIndex": {
                "1": sha1,
            },
        },
        {
            "record_id": "syn_watch_raw_specs_non_alpha",
            "dataset_name": "xbiao_watch_products",
            "payload": {
                "title": "Starshore 月舟系列 精钢 自动机械 腕表",
                "brand_name": "Starshore",
                "raw_specs": {
                    "防水深度": "50米",
                    "表壳材质": "316L精钢",
                    "表径": "40mm",
                    "机芯类型": "自动机械",
                },
            },
            "images": [],
        },
        {
            "record_id": "syn_corrupt_img_branch",
            "dataset_name": "std_sku_products",
            "payload": {
                "title": "Starshore M904",
                "category_name": "首饰",
                "parent_category_name": "饰品",
                "properties_map": {
                    "颜色": "银灰",
                    "材质": "精钢",
                },
            },
            "images": [
                "http://img.syn.local/corrupt.png",
                "http://img.syn.local/multi0.png",
            ],
            "expectedImageSha256ByIndex": {
                "0": sha_corrupt,
                "1": sha0,
            },
        },
    ]

    with jsonl_path.open("w", encoding="utf-8") as fh:
        for entry in raw_jsonl_entries:
            fh.write(json.dumps(entry, ensure_ascii=False, sort_keys=False, separators=(",", ":")) + "\n")

    # Sanity-check our synthetic keys really are non-alphabetical!
    assert list(raw_jsonl_entries[0]["payload"]["properties_map"].keys()) != sorted(
        raw_jsonl_entries[0]["payload"]["properties_map"].keys()
    )
    assert list(raw_jsonl_entries[1]["payload"].keys()) != sorted(raw_jsonl_entries[1]["payload"].keys())
    assert list(raw_jsonl_entries[2]["payload"]["raw_specs"].keys()) != sorted(
        raw_jsonl_entries[2]["payload"]["raw_specs"].keys()
    )

    img_phase = {"mode": "record"}

    def image_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/multi0.png":
            return httpx.Response(200, content=img0 if img_phase["mode"] == "record" else img2, headers={"Content-Type": "image/png"})
        if path == "/multi1.png":
            return httpx.Response(200, content=img1, headers={"Content-Type": "image/png"})
        if path == "/multi2.png":
            return httpx.Response(200, content=img2, headers={"Content-Type": "image/png"})
        if path == "/flaky503.png":
            if img_phase["mode"] == "record":
                return httpx.Response(503, text="temporary failure")
            return httpx.Response(200, content=img0, headers={"Content-Type": "image/png"})
        if path == "/corrupt.png":
            return httpx.Response(200, content=corrupt_bytes, headers={"Content-Type": "image/jpeg"})
        return httpx.Response(404)

    def llm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        msgs = body.get("messages") or []
        user_content = msgs[-1].get("content")
        is_image_call = isinstance(user_content, list)
        text_blob = (
            " ".join(str(p.get("text") or "") for p in user_content if isinstance(p, dict))
            if is_image_call
            else str(user_content)
        )
        schema_name = ((body.get("response_format") or {}).get("json_schema") or {}).get("name") or ""
        if schema_name == "v4_route_classification":
            if is_image_call:
                return httpx.Response(200, json=_route_resp("箱包", "handbag"))
            return httpx.Response(200, json=_route_resp("腕表", "watch"))
        return httpx.Response(200, json=_extract_resp_for_body(body, text_blob=text_blob))

    loaded_records = load_records_from_jsonl(jsonl_path, require_id=True)
    assert [r["id"] for r in loaded_records] == [e["record_id"] for e in raw_jsonl_entries]
    assert [r["datasetName"] for r in loaded_records] == [e["dataset_name"] for e in raw_jsonl_entries]

    pred_rec_path = tmp_path / "preds_rec.jsonl"
    rec_req_hashes_by_id: dict[str, list[str]] = {}
    orig_compute_hash = model_client_mod.compute_chat_request_hash

    def _spy_compute_hash(payload: dict[str, Any]) -> tuple[str, str]:
        digest, cjson = orig_compute_hash(payload)
        ctx = get_active_replay_context()
        if ctx is not None:
            rec_req_hashes_by_id.setdefault(ctx.record_id, []).append(digest)
        return digest, cjson

    with patch.object(model_client_mod, "compute_chat_request_hash", side_effect=_spy_compute_hash):
        rep_record = asyncio.run(
            run_offline_eval_v4(
                records=loaded_records,
                mode="record",
                record_db_path=bundle_path,
                replay_format="v2",
                concurrency=4,
                include_images=True,
                default_model_name="WeMM-Ecom-9B-FP8",
                advanced_model_name="Qwen3-VL-4B-Instruct-FP8",
                export_predictions_path=pred_rec_path,
                transport=httpx.MockTransport(llm_handler),
                image_transport=httpx.MockTransport(image_handler),
            )
        )

    assert rep_record["summary"]["totalRecords"] == 4
    assert rep_record["summary"]["succeededRecords"] == 4
    # Confirm EVERY record made at least one LLM call (and specifically v4.text_extract ran!)
    for rid in [e["record_id"] for e in raw_jsonl_entries]:
        assert len(rec_req_hashes_by_id.get(rid) or []) >= 1

    # Verify stored input_snapshots preserve exact key order, expectedImageSha256ByIndex, images, and record_sha256
    conn = sqlite3.connect(str(bundle_path))
    conn.row_factory = sqlite3.Row
    try:
        snap_rows = {
            str(r["record_id"]): r
            for r in conn.execute(
                "SELECT record_id, record_json, record_sha256, order_preserved FROM input_snapshots"
            ).fetchall()
        }
        assert set(snap_rows.keys()) == {e["record_id"] for e in raw_jsonl_entries}
        for rid, srow in snap_rows.items():
            raw_txt = str(srow["record_json"])
            assert sha256_bytes(raw_txt.encode("utf-8")) == str(srow["record_sha256"])
            assert int(srow["order_preserved"]) == 1
        snap0 = json.loads(str(snap_rows["syn_nested_multi_ok"]["record_json"]))
        assert list(snap0["payload"].keys()) == list(raw_jsonl_entries[0]["payload"].keys())
        assert list(snap0["payload"]["properties_map"].keys()) == ["颜色", "材质", "品牌", "风格"]
        assert list(snap0["payload"]["arguments_map"].keys()) == ["产地", "工艺"]
        assert snap0["images"] == [
            "http://img.syn.local/multi0.png",
            "http://img.syn.local/multi1.png",
            "http://img.syn.local/multi2.png",
        ]
        assert snap0["expectedImageSha256ByIndex"] == {"0": sha0, "1": sha1, "2": sha2}

        snap1 = json.loads(str(snap_rows["syn_unbound_non_alpha_img_fail"]["record_json"]))
        assert list(snap1["payload"].keys()) == ["zeta_field", "title", "alpha_field", "mid_nested"]
        assert list(snap1["payload"]["mid_nested"].keys()) == ["z_sub", "a_sub"]
        assert snap1["expectedImageSha256ByIndex"] == {"1": sha1}

        snap2 = json.loads(str(snap_rows["syn_watch_raw_specs_non_alpha"]["record_json"]))
        assert list(snap2["payload"]["raw_specs"].keys()) == ["防水深度", "表壳材质", "表径", "机芯类型"]
    finally:
        conn.close()

    # Collect recorded event streams & check load_frozen_input_records round-trip
    ro_inspect = ReplayBundle.open_readonly(bundle_path, verify=True)
    try:
        recorded_events_by_id = {
            rid: [
                (e.event_seq, e.event_kind, e.logical_call, e.attempt_seq, e.payload)
                for e in ro_inspect.get_committed_record_events(rid)
            ]
            for rid in [e["record_id"] for e in raw_jsonl_entries]
        }
        frozen_loaded = ro_inspect.load_frozen_input_records()
        assert frozen_loaded[0]["expectedImageSha256ByIndex"] == {0: sha0, 1: sha1, 2: sha2}
        assert list(frozen_loaded[0]["payload"]["properties_map"].keys()) == ["颜色", "材质", "品牌", "风格"]
    finally:
        ro_inspect.close()

    # Now mutate external world, delete input JSONL, make bundle read-only, forbid ALL network & Pillow re-encode!
    img_phase["mode"] = "mutated"
    jsonl_path.unlink()
    bundle_path.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)

    network_calls = {"count": 0}
    encode_calls = {"count": 0}

    class _ForbidAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            network_calls["count"] += 1
            raise AssertionError("httpx.AsyncClient MUST NOT be constructed in offline replay!")

    def _forbid_encode(*args: Any, **kwargs: Any) -> Any:
        encode_calls["count"] += 1
        raise AssertionError("encode_pil_image MUST NOT be called in offline replay!")

    orig_consume = RecordReplayContext.consume_event

    def _run_traced_replay(via_cli: bool, pred_out: Path, report_out: Path) -> tuple[dict[str, list[str]], dict[str, list[Any]]]:
        seen_hashes: dict[str, list[str]] = {}
        seen_events: dict[str, list[Any]] = {}

        def _spy_hash(payload: dict[str, Any]) -> tuple[str, str]:
            digest, cjson = orig_compute_hash(payload)
            ctx = get_active_replay_context()
            if ctx is not None:
                seen_hashes.setdefault(ctx.record_id, []).append(digest)
            return digest, cjson

        def _spy_consume(self: RecordReplayContext, *, expected_kind: Any, logical_call: str | None) -> Any:
            ev = orig_consume(self, expected_kind=expected_kind, logical_call=logical_call)
            seen_events.setdefault(self.record_id, []).append(
                (ev.event_seq, ev.event_kind, ev.logical_call, ev.attempt_seq, ev.payload)
            )
            return ev

        with (
            patch("httpx.AsyncClient", _ForbidAsyncClient),
            patch.object(image_prep_mod, "encode_pil_image", _forbid_encode),
            patch.object(model_client_mod, "compute_chat_request_hash", side_effect=_spy_hash),
            patch.object(RecordReplayContext, "consume_event", _spy_consume),
        ):
            if via_cli:
                rc = offline_eval_main(
                    [
                        "--engine",
                        "v4",
                        "--mode",
                        "replay",
                        "--replay-db",
                        str(bundle_path),
                        "--strict-manifest-records",
                        "--default-model",
                        "WeMM-Ecom-9B-FP8",
                        "--advanced-model",
                        "Qwen3-VL-4B-Instruct-FP8",
                        "--concurrency",
                        "4",
                        "--export-predictions",
                        str(pred_out),
                        "--output",
                        str(report_out),
                    ]
                )
                assert rc == 0
                rep = json.loads(report_out.read_text(encoding="utf-8"))
            else:
                rep = asyncio.run(
                    run_offline_eval_v4(
                        records=None,
                        mode="replay",
                        replay_db_path=bundle_path,
                        replay_format="v2",
                        strict_manifest_records=True,
                        concurrency=4,
                        include_images=True,
                        default_model_name="WeMM-Ecom-9B-FP8",
                        advanced_model_name="Qwen3-VL-4B-Instruct-FP8",
                        export_predictions_path=pred_out,
                    )
                )
            assert rep["meta"]["v2IntegrityCertified"] is True
            assert rep["replayParity"]["checkedRecords"] == 4
            assert rep["replayParity"]["matchedRecords"] == 4
            assert rep["replayParity"]["mismatchedRecords"] == 0
        return seen_hashes, seen_events

    pred_rep1 = tmp_path / "preds_cold_replay_1.jsonl"
    pred_rep2 = tmp_path / "preds_cold_replay_2.jsonl"
    try:
        r1_hashes, r1_events = _run_traced_replay(True, pred_rep1, tmp_path / "rep1.json")
        r2_hashes, r2_events = _run_traced_replay(False, pred_rep2, tmp_path / "rep2.json")
    finally:
        bundle_path.chmod(stat.S_IRUSR | stat.S_IWUSR)

    assert network_calls["count"] == 0
    assert encode_calls["count"] == 0

    # Request hashes, event sequences, AND predictions match item-by-item across record & both cold replays!
    assert r1_hashes == rec_req_hashes_by_id
    assert r2_hashes == rec_req_hashes_by_id
    assert r1_events == recorded_events_by_id
    assert r2_events == recorded_events_by_id
    assert pred_rep1.read_text(encoding="utf-8") == pred_rec_path.read_text(encoding="utf-8")
    assert pred_rep2.read_text(encoding="utf-8") == pred_rec_path.read_text(encoding="utf-8")

    # Verify multi-image `prepare_images` with expectedImageSha256ByIndex & mixed failure branches
    multi_bundle = tmp_path / "multi_prepare_frozen.sqlite"
    multi_rec_input = {
        "id": "rec_multi_prep",
        "datasetName": "std_sku_products",
        "payload": {"z_k": "v1", "a_k": "v2"},
        "images": [
            "http://img.syn.local/flaky503.png",
            "http://img.syn.local/multi1.png",
            "http://img.syn.local/corrupt.png",
        ],
        "expectedImageSha256ByIndex": {1: sha1, 2: sha_corrupt},
    }
    img_phase["mode"] = "record"
    b_multi = ReplayBundle.open_for_record(multi_bundle)
    try:
        with b_multi.record_scope(
            "rec_multi_prep",
            input_record=multi_rec_input,
            dataset_name="std_sku_products",
            expected_image_sha256_by_index={1: sha1, 2: sha_corrupt},
        ):
            async def _rec_multi() -> tuple[list[str], list[dict[str, Any]]]:
                async with httpx.AsyncClient(transport=httpx.MockTransport(image_handler)) as cli:
                    with logical_call_scope("multi_fetch"):
                        prepped, errs = await prepare_images(multi_rec_input["images"], http_client=cli)
                        return [p.sha256 for p in prepped], errs

            shas_rec, errs_rec = asyncio.run(_rec_multi())
        b_multi.seal_manifest(expected_record_ids=["rec_multi_prep"])
    finally:
        b_multi.close()

    assert len(shas_rec) == 1
    assert len(errs_rec) == 2

    # Cold-replay multi-image from frozen snapshot twice (zero network), plus verify conflicting expected SHA fails!
    for _ in range(2):
        ro_m = ReplayBundle.open_readonly(multi_bundle, verify=True)
        try:
            frozen_m = ro_m.load_frozen_input_records()
            assert len(frozen_m) == 1
            assert list(frozen_m[0]["payload"].keys()) == ["z_k", "a_k"]
            assert frozen_m[0]["expectedImageSha256ByIndex"] == {1: sha1, 2: sha_corrupt}
            with (
                patch("httpx.AsyncClient", _ForbidAsyncClient),
                ro_m.record_scope(
                    frozen_m[0]["id"],
                    expected_image_sha256_by_index=frozen_m[0]["expectedImageSha256ByIndex"],
                ),
            ):
                with logical_call_scope("multi_fetch"):
                    prepped_r, errs_r = asyncio.run(prepare_images(frozen_m[0]["images"], http_client=None))
            assert [p.sha256 for p in prepped_r] == shas_rec
            assert len(errs_r) == 2
        finally:
            ro_m.close()

    # Passing a wrong expectedImageSha256ByIndex on replay raises ReplayInputConflictError
    ro_m2 = ReplayBundle.open_readonly(multi_bundle, verify=True)
    try:
        with pytest.raises(ReplayInputConflictError):
            with ro_m2.record_scope("rec_multi_prep", expected_image_sha256_by_index={1: "f" * 64}):
                with logical_call_scope("multi_fetch"):
                    asyncio.run(prepare_images(multi_rec_input["images"], http_client=None))
    finally:
        ro_m2.close()


def test_tamper_single_event_or_single_byte_fails_frozen_replay(tmp_path: Path) -> None:
    """Deleting 1 event or flipping 1 byte in input_snapshots, record_events, or media_blobs MUST fail."""
    base_bundle = tmp_path / "tamper_base.sqlite"
    img_ok = _make_png(180, 180, (50, 120, 210))

    records = [
        {
            "record_id": "tamper_r1",
            "dataset_name": "std_sku_products",
            "payload": {
                "title": "Starshore T1",
                "category_name": "首饰",
                "parent_category_name": "饰品",
                "properties_map": {"颜色": "蓝色", "材质": "精钢"},
            },
            "images": ["http://img.tamper.local/ok.png"],
            "expectedImageSha256ByIndex": {"0": sha256_bytes(img_ok)},
        }
    ]

    def llm_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        schema_name = ((body.get("response_format") or {}).get("json_schema") or {}).get("name") or ""
        if schema_name == "v4_route_classification":
            return httpx.Response(200, json=_route_resp("箱包", "bag"))
        return httpx.Response(200, json=_extract_resp_for_body(body))

    asyncio.run(
        run_offline_eval_v4(
            records=records,
            mode="record",
            record_db_path=base_bundle,
            replay_format="v2",
            include_images=True,
            transport=httpx.MockTransport(llm_handler),
            image_transport=httpx.MockTransport(
                lambda req: httpx.Response(200, content=img_ok, headers={"Content-Type": "image/png"})
            ),
        )
    )

    # 1. Delete one event -> ReplayIntegrityError
    b_del = tmp_path / "tamper_del_event.sqlite"
    b_del.write_bytes(base_bundle.read_bytes())
    conn = sqlite3.connect(str(b_del))
    conn.execute("DELETE FROM record_events WHERE record_id = 'tamper_r1' AND event_seq = 0")
    conn.commit()
    conn.close()
    with pytest.raises(ReplayIntegrityError):
        asyncio.run(run_offline_eval_v4(records=None, mode="replay", replay_db_path=b_del, replay_format="v2"))

    # 2. Flip 1 byte in input_snapshots.record_json (without updating record_sha256) -> ReplayIntegrityError
    b_snap_byte = tmp_path / "tamper_snap_byte.sqlite"
    b_snap_byte.write_bytes(base_bundle.read_bytes())
    conn = sqlite3.connect(str(b_snap_byte))
    old_snap = str(conn.execute("SELECT record_json FROM input_snapshots WHERE record_id = 'tamper_r1'").fetchone()[0])
    mutated_snap = old_snap.replace("蓝色", "红色", 1)
    assert mutated_snap != old_snap
    conn.execute("UPDATE input_snapshots SET record_json = ? WHERE record_id = 'tamper_r1'", (mutated_snap,))
    conn.commit()
    conn.close()
    with pytest.raises(ReplayIntegrityError, match="Corrupted input_snapshot"):
        asyncio.run(run_offline_eval_v4(records=None, mode="replay", replay_db_path=b_snap_byte, replay_format="v2"))

    # 3. Flip 1 byte in input_snapshots.record_json AND recompute record_sha256 -> caught by bundle_sha256!
    b_snap_rehash = tmp_path / "tamper_snap_rehash.sqlite"
    b_snap_rehash.write_bytes(b_snap_byte.read_bytes())
    conn = sqlite3.connect(str(b_snap_rehash))
    conn.execute(
        "UPDATE input_snapshots SET record_sha256 = ? WHERE record_id = 'tamper_r1'",
        (sha256_bytes(mutated_snap.encode("utf-8")),),
    )
    conn.commit()
    conn.close()
    with pytest.raises(ReplayIntegrityError, match="overall SHA-256 mismatch"):
        asyncio.run(run_offline_eval_v4(records=None, mode="replay", replay_db_path=b_snap_rehash, replay_format="v2"))

    # 4. Flip 1 byte in record_events.payload_json -> ReplayIntegrityError
    b_ev_byte = tmp_path / "tamper_event_byte.sqlite"
    b_ev_byte.write_bytes(base_bundle.read_bytes())
    conn = sqlite3.connect(str(b_ev_byte))
    old_ev = str(conn.execute("SELECT payload_json FROM record_events WHERE record_id = 'tamper_r1' AND event_seq = 1").fetchone()[0])
    mutated_ev = old_ev[:-1] + (" " if old_ev[-1] != " " else "}")
    conn.execute(
        "UPDATE record_events SET payload_json = ? WHERE record_id = 'tamper_r1' AND event_seq = 1",
        (mutated_ev,),
    )
    conn.commit()
    conn.close()
    with pytest.raises(ReplayIntegrityError):
        asyncio.run(run_offline_eval_v4(records=None, mode="replay", replay_db_path=b_ev_byte, replay_format="v2"))

    # 5. Flip 1 byte in media_blobs.data -> ReplayIntegrityError
    b_blob_byte = tmp_path / "tamper_blob_byte.sqlite"
    b_blob_byte.write_bytes(base_bundle.read_bytes())
    conn = sqlite3.connect(str(b_blob_byte))
    brow = conn.execute("SELECT sha256, data FROM media_blobs LIMIT 1").fetchone()
    assert brow is not None
    raw_ba = bytearray(brow[1])
    raw_ba[-1] ^= 0x01
    conn.execute("UPDATE media_blobs SET data = ? WHERE sha256 = ?", (sqlite3.Binary(bytes(raw_ba)), brow[0]))
    conn.commit()
    conn.close()
    with pytest.raises(ReplayIntegrityError, match="Corrupted media"):
        asyncio.run(run_offline_eval_v4(records=None, mode="replay", replay_db_path=b_blob_byte, replay_format="v2"))


def test_legacy_sorted_bundle_rejects_frozen_replay_but_replays_with_records_jsonl(tmp_path: Path) -> None:
    """Old v2 bundles whose input_snapshots were saved sorted MUST raise a clear error when replayed
    without --records-jsonl, while continuing to replay faithfully when --records-jsonl is provided."""
    new_bundle = tmp_path / "new_bundle.sqlite"
    legacy_bundle = tmp_path / "legacy_sorted_bundle.sqlite"
    orig_jsonl = tmp_path / "orig_inputs.jsonl"

    raw_entry = {
        "record_id": "legacy_rec_1",
        "dataset_name": "std_sku_products",
        "payload": {
            "title": "Starshore L100",
            "category_name": "首饰",
            "parent_category_name": "饰品",
            "properties_map": {
                "颜色": "黑色",
                "材质": "小牛皮",
                "品牌": "Starshore",
            },
        },
        "images": [],
    }
    orig_jsonl.write_text(
        json.dumps(raw_entry, ensure_ascii=False, sort_keys=False, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )

    def llm_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        schema_name = ((body.get("response_format") or {}).get("json_schema") or {}).get("name") or ""
        if schema_name == "v4_route_classification":
            return httpx.Response(200, json=_route_resp("箱包", "bag"))
        return httpx.Response(200, json=_extract_resp_for_body(body))

    pred_rec = tmp_path / "pred_rec.jsonl"
    asyncio.run(
        run_offline_eval_v4(
            records=load_records_from_jsonl(orig_jsonl, require_id=True),
            mode="record",
            record_db_path=new_bundle,
            replay_format="v2",
            include_images=False,
            default_model_name="WeMM-Ecom-9B-FP8",
            advanced_model_name="Qwen3-VL-4B-Instruct-FP8",
            export_predictions_path=pred_rec,
            transport=httpx.MockTransport(llm_handler),
        )
    )

    # Convert a copy into an EXACT legacy (6785d84-era) bundle:
    # - input_snapshots without order_preserved column & with canonical_json_dumps (sorted) record_json
    # - manifest_json without input_snapshot_order_preserved / bundle_digest_version
    # - bundle_sha256 computed with legacy digest_version=1 formula
    legacy_bundle.write_bytes(new_bundle.read_bytes())
    conn = sqlite3.connect(str(legacy_bundle))
    conn.row_factory = sqlite3.Row
    try:
        old_snaps = conn.execute(
            "SELECT record_id, dataset_name, record_json, created_at FROM input_snapshots"
        ).fetchall()
        conn.execute("DROP TABLE input_snapshots")
        conn.execute(
            """
            CREATE TABLE input_snapshots (
                record_id TEXT PRIMARY KEY,
                dataset_name TEXT NOT NULL DEFAULT '',
                record_json TEXT NOT NULL,
                record_sha256 TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        for s in old_snaps:
            sorted_json = canonical_json_dumps(json.loads(str(s["record_json"])))
            sorted_sha = hashlib.sha256(sorted_json.encode("utf-8")).hexdigest()
            conn.execute(
                "INSERT INTO input_snapshots (record_id, dataset_name, record_json, record_sha256, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (s["record_id"], s["dataset_name"], sorted_json, sorted_sha, s["created_at"]),
            )

        mrow = conn.execute("SELECT manifest_json FROM bundle_manifest WHERE id = 1").fetchone()
        manifest_obj = json.loads(str(mrow["manifest_json"]))
        manifest_obj.pop("input_snapshot_order_preserved", None)
        manifest_obj.pop("bundle_digest_version", None)
        mjson = canonical_json_dumps(manifest_obj)
        msha = hashlib.sha256(mjson.encode("utf-8")).hexdigest()

        # Recompute exact legacy v1 bundle_sha256
        commits = conn.execute(
            "SELECT record_id, attempt_id, event_count, image_event_count, llm_event_count, result_digest "
            "FROM record_commits ORDER BY record_id ASC"
        ).fetchall()
        ev_digest_rows = []
        for c in commits:
            evs = conn.execute(
                "SELECT event_seq, event_kind, logical_call, attempt_seq, payload_json "
                "FROM record_events WHERE record_id = ? AND attempt_id = ? ORDER BY event_seq ASC",
                (c["record_id"], int(c["attempt_id"])),
            ).fetchall()
            ev_digest_rows.append(
                {
                    "record_id": str(c["record_id"]),
                    "attempt_id": int(c["attempt_id"]),
                    "event_count": int(c["event_count"]),
                    "image_event_count": int(c["image_event_count"]),
                    "llm_event_count": int(c["llm_event_count"]),
                    "result_digest": str(c["result_digest"]),
                    "events_sha256": sha256_json(
                        [
                            [int(e["event_seq"]), str(e["event_kind"]), str(e["logical_call"]), int(e["attempt_seq"]), str(e["payload_json"])]
                            for e in evs
                        ]
                    ),
                }
            )
        blob_shas = [str(r["sha256"]) for r in conn.execute("SELECT sha256 FROM media_blobs ORDER BY sha256 ASC").fetchall()]
        legacy_bsha = sha256_json(
            {
                "format_version": REPLAY_BUNDLE_FORMAT_VERSION,
                "manifest_sha256": msha,
                "commits": ev_digest_rows,
                "blobs": blob_shas,
            }
        )
        conn.execute(
            "UPDATE bundle_manifest SET manifest_json = ?, manifest_sha256 = ?, bundle_sha256 = ? WHERE id = 1",
            (mjson, msha, legacy_bsha),
        )
        conn.commit()
    finally:
        conn.close()

    # 1. Reading frozen snapshots from legacy bundle MUST fail clearly with the required message
    ro_leg = ReplayBundle.open_readonly(legacy_bundle, verify=True)
    try:
        with pytest.raises(ReplayIntegrityError, match=OLD_BUNDLE_UNORDERED_SNAPSHOT_ERROR):
            ro_leg.load_frozen_input_records()
    finally:
        ro_leg.close()

    # Also fails even with verify=False!
    ro_leg_noverify = ReplayBundle.open_readonly(legacy_bundle, verify=False)
    try:
        with pytest.raises(ReplayIntegrityError, match=OLD_BUNDLE_UNORDERED_SNAPSHOT_ERROR):
            ro_leg_noverify.load_frozen_input_records()
    finally:
        ro_leg_noverify.close()

    # Fails via run_offline_eval_v4(records=None)
    with pytest.raises(ReplayIntegrityError, match=OLD_BUNDLE_UNORDERED_SNAPSHOT_ERROR):
        asyncio.run(
            run_offline_eval_v4(
                records=None,
                mode="replay",
                replay_db_path=legacy_bundle,
                replay_format="v2",
                include_images=False,
            )
        )

    # Fails via CLI without --records-jsonl
    with pytest.raises(ReplayIntegrityError, match=OLD_BUNDLE_UNORDERED_SNAPSHOT_ERROR):
        offline_eval_main(
            [
                "--engine",
                "v4",
                "--mode",
                "replay",
                "--replay-db",
                str(legacy_bundle),
                "--no-images",
            ]
        )

    # 2. Replaying the SAME legacy bundle WITH --records-jsonl succeeds with 0 network calls!
    pred_leg_replay = tmp_path / "pred_legacy_replay.jsonl"
    out_leg_report = tmp_path / "legacy_report.json"

    class _ForbidClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise AssertionError("No network calls allowed during legacy replay!")

    with patch("httpx.AsyncClient", _ForbidClient):
        rc = offline_eval_main(
            [
                "--engine",
                "v4",
                "--mode",
                "replay",
                "--replay-db",
                str(legacy_bundle),
                "--records-jsonl",
                str(orig_jsonl),
                "--no-images",
                "--default-model",
                "WeMM-Ecom-9B-FP8",
                "--advanced-model",
                "Qwen3-VL-4B-Instruct-FP8",
                "--export-predictions",
                str(pred_leg_replay),
                "--output",
                str(out_leg_report),
            ]
        )
    assert rc == 0
    rep_leg = json.loads(out_leg_report.read_text(encoding="utf-8"))
    assert rep_leg["replayParity"]["matchedRecords"] == 1
    assert rep_leg["replayParity"]["mismatchedRecords"] == 0
    assert pred_leg_replay.read_text(encoding="utf-8") == pred_rec.read_text(encoding="utf-8")


def test_record_id_alias_missing_id_and_duplicate_id_validation(tmp_path: Path) -> None:
    """Defect 2 regression:
    - `record_id` & `dataset_name` snake_case aliases work across payload, payload_json, and flat records
    - Missing/blank id raises ValueError in record and replay modes (no silent rec_0 numbering)
    - Mock mode preserves rec_0 auto-numbering for missing id
    - Duplicate id (including across `id` / `record_id` aliases) raises ValueError in all modes
    """
    # 1. `record_id` and `dataset_name` aliases across all 3 shapes
    alias_jsonl = tmp_path / "alias.jsonl"
    alias_rows = [
        {
            "record_id": "snake_payload_01",
            "dataset_name": "std_sku_products",
            "payload": {"title": "Starshore A"},
        },
        {
            "record_id": "snake_payload_json_02",
            "dataset_name": "xbiao_watch_products",
            "payload_json": json.dumps({"title": "Starshore B"}, ensure_ascii=False),
        },
        {
            "record_id": "snake_flat_03",
            "dataset_name": "lxa_market_products",
            "title": "Starshore C",
        },
        {
            "id": "   ",
            "record_id": 0,
            "dataset_name": "std_sku_products",
            "payload": {"title": "Starshore Zero"},
        },
    ]
    alias_jsonl.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in alias_rows) + "\n",
        encoding="utf-8",
    )
    loaded_alias = load_records_from_jsonl(alias_jsonl, require_id=True)
    assert [r["id"] for r in loaded_alias] == [
        "snake_payload_01",
        "snake_payload_json_02",
        "snake_flat_03",
        "0",
    ]
    assert [r["datasetName"] for r in loaded_alias] == [
        "std_sku_products",
        "xbiao_watch_products",
        "lxa_market_products",
        "std_sku_products",
    ]

    # 2. Missing id (or blank whitespace id) -> ValueError in record & replay modes; auto-numbered in mock mode
    missing_jsonl = tmp_path / "missing_id.jsonl"
    missing_rows = [
        {"dataset_name": "xbiao_watch_products", "payload": {"title": "星岸 腕表 40mm", "brand_name": "星岸", "case_diameter_raw": "40mm"}},
        {"id": "   ", "dataset_name": "xbiao_watch_products", "payload": {"title": "星岸 腕表 38mm", "brand_name": "星岸", "case_diameter_raw": "38mm"}},
    ]
    missing_jsonl.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in missing_rows) + "\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="missing required id"):
        load_records_from_jsonl(missing_jsonl, require_id=True)

    # Record mode rejects missing id BEFORE creating bundle file
    uncreated_bundle = tmp_path / "should_not_exist.sqlite"
    with pytest.raises(ValueError, match="missing required id"):
        asyncio.run(
            run_offline_eval_v4(
                records=missing_rows,
                mode="record",
                record_db_path=uncreated_bundle,
                include_images=False,
            )
        )
    assert not uncreated_bundle.exists()

    # CLI record mode rejects missing id
    with pytest.raises(ValueError, match="missing required id"):
        offline_eval_main(
            [
                "--engine",
                "v4",
                "--mode",
                "record",
                "--records-jsonl",
                str(missing_jsonl),
                "--record-db",
                str(uncreated_bundle),
                "--no-images",
            ]
        )
    assert not uncreated_bundle.exists()

    # Replay mode rejects missing id (both API and CLI)
    valid_bundle = tmp_path / "valid_for_id_check.sqlite"
    asyncio.run(
        run_offline_eval_v4(
            records=[
                {
                    "record_id": "ok_rec_1",
                    "dataset_name": "ahs_unmapped_sku_products",
                    "payload": {"title": "瓷器 茶杯 茶具套装"},
                }
            ],
            mode="record",
            record_db_path=valid_bundle,
            include_images=False,
        )
    )
    with pytest.raises(ValueError, match="missing required id"):
        asyncio.run(
            run_offline_eval_v4(
                records=missing_rows,
                mode="replay",
                replay_db_path=valid_bundle,
                include_images=False,
            )
        )
    with pytest.raises(ValueError, match="missing required id"):
        offline_eval_main(
            [
                "--engine",
                "v4",
                "--mode",
                "replay",
                "--replay-db",
                str(valid_bundle),
                "--records-jsonl",
                str(missing_jsonl),
                "--no-images",
            ]
        )
    with pytest.raises(ValueError, match="missing required id"):
        asyncio.run(
            run_offline_eval(
                records=missing_rows,
                mode="replay",
                replay_db_path=valid_bundle,
                include_images=False,
            )
        )

    # Mock mode preserves rec_0, rec_1 auto-numbering!
    mock_loaded = load_records_from_jsonl(missing_jsonl, require_id=False)
    assert [r["id"] for r in mock_loaded] == ["rec_0", "rec_1"]
    pred_mock = tmp_path / "mock_missing_id_preds.jsonl"
    rep_mock = asyncio.run(
        run_offline_eval_v4(
            records=missing_rows,
            mode="mock",
            include_images=False,
            export_predictions_path=pred_mock,
        )
    )
    assert rep_mock["summary"]["succeededRecords"] == 2
    mock_pred_ids = [json.loads(ln)["record_id"] for ln in pred_mock.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert mock_pred_ids == ["rec_0", "rec_1"]

    # 3. Duplicate IDs (direct & across id/record_id alias) raise ValueError in ALL modes
    dup_jsonl = tmp_path / "dup_id.jsonl"
    dup_rows = [
        {"id": "dup_001", "dataset_name": "ahs_unmapped_sku_products", "payload": {"title": "瓷器 茶杯"}},
        {"record_id": "dup_001", "dataset_name": "ahs_unmapped_sku_products", "payload": {"title": "瓷器 茶壶"}},
    ]
    dup_jsonl.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in dup_rows) + "\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="Duplicate record id"):
        load_records_from_jsonl(dup_jsonl, require_id=True)
    with pytest.raises(ValueError, match="Duplicate record id"):
        load_records_from_jsonl(dup_jsonl, require_id=False)
    with pytest.raises(ValueError, match="Duplicate record id"):
        load_records_from_jsonl(dup_jsonl, record_ids=["dup_001"], require_id=True)

    for eval_mode in ("record", "replay", "mock"):
        with pytest.raises(ValueError, match="Duplicate record id"):
            asyncio.run(
                run_offline_eval_v4(
                    records=dup_rows,
                    mode=eval_mode,  # type: ignore[arg-type]
                    record_db_path=tmp_path / f"dup_{eval_mode}.sqlite" if eval_mode == "record" else None,
                    replay_db_path=valid_bundle if eval_mode == "replay" else None,
                    include_images=False,
                )
            )

    # Direct run_batch_v4 with replay_bundle also rejects missing id and duplicate id
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))
    ro_v = ReplayBundle.open_readonly(valid_bundle, verify=True)
    mc_v = ModelClient(settings=DEFAULT_MODEL_SETTINGS, replay_bundle=ro_v)
    try:
        with pytest.raises(ValueError, match="missing required id"):
            asyncio.run(run_batch_v4(compiled=compiled, records=[{"item": {"title": "x"}}], model_client=mc_v))
        with pytest.raises(ValueError, match="Duplicate record id"):
            asyncio.run(
                run_batch_v4(
                    compiled=compiled,
                    records=[{"record_id": "ok_rec_1", "item": {"title": "x"}}, {"recordId": "ok_rec_1", "item": {"title": "y"}}],
                    model_client=mc_v,
                )
            )
    finally:
        asyncio.run(mc_v.aclose())
        ro_v.close()


