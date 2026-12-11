"""Unit & API tests for Product Hub streaming backfill recordFilter, outage pause, cancel & resume."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sqlite3
from typing import Any

from fastapi import FastAPI
import httpx
import pytest

from backend.product_intel_routes import create_product_intel_router
from product_intel.service import ProductIntelService
from product_intel.store import ProductIntelStore


def _make_chat_response(payload_obj: Any, model: str = "mock-primary") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-stream-ops",
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(payload_obj, ensure_ascii=False),
                    },
                }
            ],
            "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
        },
    )


class _MockCursorDesktopStore:
    """In-memory mock of DesktopStore cursor pagination recording every query call."""

    def __init__(self, rows: list[dict[str, Any]], *, fail_after_calls: int | None = None) -> None:
        self.rows = list(rows)
        self.fail_after_calls = fail_after_calls
        self.cursor_calls: list[dict[str, Any]] = []
        self.legacy_calls: int = 0

    def query_emitted_records(self, **kwargs: Any) -> dict[str, Any]:
        self.legacy_calls += 1
        offset = int(kwargs.get("offset") or 0)
        limit = int(kwargs.get("limit") or 200)
        return {"records": self.rows[offset : offset + limit], "total": len(self.rows)}

    def query_emitted_records_cursor(
        self,
        *,
        dataset_name: str,
        rule_id: str | None = None,
        after_emitted_at: str | None = None,
        after_record_index: int | None = None,
        after_id: str | None = None,
        offset: int = 0,
        limit: int = 256,
    ) -> dict[str, Any]:
        self.cursor_calls.append(
            {
                "dataset_name": dataset_name,
                "rule_id": rule_id,
                "after_emitted_at": after_emitted_at,
                "after_record_index": after_record_index,
                "after_id": after_id,
                "offset": offset,
                "limit": limit,
            }
        )
        if self.fail_after_calls is not None and len(self.cursor_calls) > self.fail_after_calls:
            raise RuntimeError("simulated cursor db outage")

        filtered = self.rows
        if rule_id:
            filtered = [r for r in filtered if r.get("ruleId") == rule_id]

        if after_emitted_at:
            aid = after_id or ""
            if after_record_index is not None and aid:
                rem = [
                    r
                    for r in filtered
                    if (r["emittedAt"], int(r.get("recordIndex") or 0), r["id"])
                    > (after_emitted_at, int(after_record_index), aid)
                ]
            elif aid:
                rem = [r for r in filtered if (r["emittedAt"], r["id"]) > (after_emitted_at, aid)]
            else:
                rem = [r for r in filtered if r["emittedAt"] > after_emitted_at]
        else:
            rem = filtered[offset:]

        page = rem[:limit]
        nxt = None
        if page:
            last = page[-1]
            nxt = {
                "afterEmittedAt": last["emittedAt"],
                "afterRecordIndex": int(last.get("recordIndex") or 0),
                "afterRecordId": last["id"],
            }
        return {"records": page, "nextCursor": nxt, "hasMore": len(rem) > len(page)}


def _setup_simple_profile(
    store: ProductIntelStore,
    *,
    engine_mode: str = "v3",
    primary_url: str = "http://primary.mock/v1",
    advanced_enabled: bool = False,
    advanced_url: str = "http://secondary.mock/v1",
) -> dict[str, Any]:
    prof = store.create_profile(name="Stream Ops Test Profile", description="Minimal raw_only profile")
    root_id = store.get_profile_tree(prof["id"])["root"]["id"]
    store.upsert_attribute(
        prof["id"],
        {
            "nodeId": root_id,
            "code": "item_code",
            "label": "编码",
            "valueType": "text",
            "extractionStrategy": "raw_only",
            "groupingMode": "none",
            "groupingConfig": {"archetype": "raw"},
        },
    )
    store.update_settings(
        {
            "defaultModel": {"baseUrl": primary_url, "model": "mock-primary"},
            "advancedModel": {
                "enabled": advanced_enabled,
                "baseUrl": advanced_url,
                "model": "mock-secondary" if advanced_enabled else "",
                "enableThinking": False,
            },
            "engineMode": engine_mode,
        }
    )
    return store.get_profile(prof["id"])


def _make_rows(
    count: int,
    *,
    payload_fn: Any | None = None,
    rule_id: str | None = None,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for i in range(count):
        payload = payload_fn(i) if payload_fn else {"title": f"Item {i:04d}", "item_code": f"CODE-{i:04d}"}
        rows.append(
            {
                "id": f"rec_{i:04d}",
                "ruleId": rule_id,
                "emittedAt": f"2026-12-11T00:{i // 60:02d}:{i % 60:02d}Z",
                "recordIndex": i % 5,
                "payload": payload,
            }
        )
    return rows


def _make_mock_model_handler(state: dict[str, Any]):
    def handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        is_secondary = "secondary.mock" in url_str
        if request.method == "GET" and request.url.path.endswith("/models"):
            state.setdefault("probe_urls", []).append(url_str)
            if is_secondary and state.get("secondary_down"):
                if state.get("secondary_connect_error"):
                    raise httpx.ConnectError("secondary connection refused")
                return httpx.Response(503, json={"error": "secondary unavailable"})
            if not is_secondary and state.get("primary_down"):
                if state.get("primary_connect_error"):
                    raise httpx.ConnectError("primary connection refused")
                return httpx.Response(503, json={"error": "primary unavailable"})
            return httpx.Response(200, json={"data": [{"id": "mock-model"}]})

        body = json.loads(request.content.decode("utf-8"))
        model = body.get("model", "mock-primary")
        msgs = body.get("messages") or []
        user_content = msgs[-1]["content"] if msgs else ""
        if isinstance(user_content, list):
            user_content = " ".join(p.get("text", "") for p in user_content if isinstance(p, dict))
        state.setdefault("chat_texts", []).append(user_content)
        if not is_secondary:
            state.setdefault("primary_chat_texts", []).append(user_content)

        on_chat = state.get("on_chat")
        if callable(on_chat):
            override_resp = on_chat(request, body, user_content, state)
            if override_resp is not None:
                return override_resp

        if state.get("fail_all_chat"):
            return httpx.Response(503, json={"error": "inference error"})

        return _make_chat_response(
            {"item_code": {"span": user_content[:24], "dropped": "", "value": user_content[:24]}},
            model=model,
        )

    return handler


def _build_app(svc: ProductIntelService) -> FastAPI:
    app = FastAPI()
    app.include_router(create_product_intel_router(svc, desktop_store=svc.desktop_store))
    return app


async def test_record_filter_skips_before_cache_and_routes_to_stream(tmp_path: Path):
    rows = [
        {"id": "rec_00", "emittedAt": "2026-12-11T00:00:00Z", "recordIndex": 0, "payload": {"cat": "  alpha ", "env": "prod", "tier": 1, "title": "A0"}},
        {"id": "rec_01", "emittedAt": "2026-12-11T00:00:01Z", "recordIndex": 0, "payload": {"cat": "beta", "env": "prod", "tier": 1, "title": "B1"}},
        {"id": "rec_02", "emittedAt": "2026-12-11T00:00:02Z", "recordIndex": 0, "payload": {"cat": "alpha", "env": "staging", "tier": 1, "title": "A2"}},
        {"id": "rec_03", "emittedAt": "2026-12-11T00:00:03Z", "recordIndex": 0, "payload": {"cat": "gamma", "env": "prod", "tier": 2, "title": "G3"}},
        {"id": "rec_04", "emittedAt": "2026-12-11T00:00:04Z", "recordIndex": 0, "payload": {"cat": "alpha", "env": None, "tier": 1, "title": "A4"}},
        {"id": "rec_05", "emittedAt": "2026-12-11T00:00:05Z", "recordIndex": 0, "payload": {"env": "prod", "tier": 1, "title": "MissingCat5"}},
        {"id": "rec_06", "emittedAt": "2026-12-11T00:00:06Z", "recordIndex": 0, "payload": {"cat": "beta", "env": "test", "tier": 3, "title": "B6"}},
    ]
    desktop_store = _MockCursorDesktopStore(rows)
    state: dict[str, Any] = {}
    svc = ProductIntelService(
        tmp_path / "filter_test",
        desktop_store=desktop_store,
        transport=httpx.MockTransport(_make_mock_model_handler(state)),
    )
    # Deliberately keep engineMode="v2" and default limit=200 to prove recordFilter always routes through stream path
    prof = _setup_simple_profile(svc.store, engine_mode="v2")

    cache_lookup_count = 0
    orig_find_cached = svc.store.find_cached_item

    def spy_find_cached(profile_id: str, profile_version: int, content_hash: str):
        nonlocal cache_lookup_count
        cache_lookup_count += 1
        return orig_find_cached(profile_id, profile_version, content_hash)

    svc.store.find_cached_item = spy_find_cached  # type: ignore[method-assign]

    app = _build_app(svc)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # Invalid op must be rejected by Pydantic validation (422)
        bad_resp = await client.post(
            "/desktop/product-intel/jobs/run-dataset",
            json={
                "profileId": prof["id"],
                "datasetName": "ds_filter",
                "recordFilter": [{"field": "cat", "op": "regex", "values": ["alpha"]}],
                "waitForCompletion": True,
            },
        )
        assert bad_resp.status_code == 422

        # AND-combined clauses exercising in, ne, not_in, eq with whitespace & numeric value
        resp = await client.post(
            "/desktop/product-intel/jobs/run-dataset",
            json={
                "profileId": prof["id"],
                "datasetName": "ds_filter",
                "textFields": ["title"],
                "limit": 200,
                "recordFilter": [
                    {"field": "cat", "op": "in", "values": ["alpha", " beta "]},
                    {"field": "env", "op": "not_in", "values": ["staging", "test"]},
                    {"field": "tier", "op": "eq", "values": ["1"]},
                    {"field": "cat", "op": "ne", "values": ["gamma"]},
                ],
                "waitForCompletion": True,
            },
        )
        assert resp.status_code == 200
        job = resp.json()["job"]

    # Matches: rec_00 (alpha/prod/1), rec_01 (beta/prod/1), rec_04 (alpha/None/1).
    # Skipped: rec_02 (env=staging), rec_03 (cat=gamma, tier=2), rec_05 (missing cat), rec_06 (env=test, tier=3).
    assert desktop_store.legacy_calls == 0
    assert len(desktop_store.cursor_calls) >= 1
    assert job["status"] == "completed"
    assert job["processed"] == 3
    assert job["succeeded"] == 3
    assert job["failed"] == 0
    assert job["skippedCount"] == 4
    # Cache check ran ONLY for the 3 matching records, never for the 4 skipped ones!
    assert cache_lookup_count == 3
    # Only matching records were sent to the model and persisted
    assert len(state["chat_texts"]) == 3
    assert all(tok not in " ".join(state["chat_texts"]) for tok in ("A2", "G3", "MissingCat5", "B6"))
    saved_items = svc.store.list_items(profile_id=prof["id"], limit=50)["items"]
    assert {it["sourceRecordId"] for it in saved_items} == {"rec_00", "rec_01", "rec_04"}


async def test_pause_on_pre_chunk_outage_and_resume_from_cursor(tmp_path: Path):
    rows = _make_rows(70, rule_id="rule_a")
    desktop_store = _MockCursorDesktopStore(rows)
    state: dict[str, Any] = {"primary_down": False, "secondary_down": False}

    def on_chat(_req: httpx.Request, _body: dict[str, Any], _txt: str, st: dict[str, Any]) -> httpx.Response | None:
        # After chunk 0 (32 primary calls) finishes, mark primary unreachable before chunk 1's pre-chunk probe!
        if len(st.get("primary_chat_texts") or []) >= 32:
            st["primary_down"] = True
            st["primary_connect_error"] = True
        return None

    state["on_chat"] = on_chat

    svc = ProductIntelService(
        tmp_path / "pause_resume",
        desktop_store=desktop_store,
        transport=httpx.MockTransport(_make_mock_model_handler(state)),
    )
    prof = _setup_simple_profile(svc.store, engine_mode="v3", advanced_enabled=True)

    app = _build_app(svc)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        r1 = await client.post(
            "/desktop/product-intel/jobs/run-dataset",
            json={
                "profileId": prof["id"],
                "datasetName": "ds_big",
                "ruleId": "rule_a",
                "textFields": ["title", "item_code"],
                "imageFields": ["img"],
                "limit": 0,
                "bypassCache": False,
                "waitForCompletion": True,
            },
        )
        assert r1.status_code == 200
        paused_job = r1.json()["job"]

        assert paused_job["status"] == "paused"
        assert paused_job["processed"] == 32
        assert paused_job["succeeded"] == 32
        assert paused_job["failed"] == 0
        assert paused_job["errorMessage"]
        assert paused_job["resumeCursor"] is not None
        assert paused_job["resumeCursor"]["afterRecordId"] == "rec_0031"
        assert paused_job["resumeCursor"]["afterEmittedAt"] == rows[31]["emittedAt"]
        assert paused_job["jobParams"] == {
            "datasetName": "ds_big",
            "ruleId": "rule_a",
            "textFields": ["title", "item_code"],
            "imageFields": ["img"],
            "recordFilter": None,
            "limit": 0,
            "bypassCache": False,
        }
        # Both primary and secondary endpoints were probed before chunk 0
        assert "http://primary.mock/v1/models" in state["probe_urls"]
        assert "http://secondary.mock/v1/models" in state["probe_urls"]

        # Restore endpoint and resume via POST /jobs/{job_id}/resume
        state["primary_down"] = False
        state["primary_connect_error"] = False
        state["on_chat"] = None
        cursor_calls_before = len(desktop_store.cursor_calls)

        r2 = await client.post(f"/desktop/product-intel/jobs/{paused_job['id']}/resume?waitForCompletion=true")
        assert r2.status_code == 200
        resumed_job = r2.json()["job"]

    assert resumed_job["id"] != paused_job["id"]
    assert resumed_job["triggerSource"] == "resume"
    assert resumed_job["resumedFrom"] == paused_job["id"]
    assert resumed_job["status"] == "completed"
    assert resumed_job["processed"] == 38
    assert resumed_job["succeeded"] == 38
    assert resumed_job["failed"] == 0

    # Verify resume queried desktop_store starting from the stored cursor!
    resume_query = desktop_store.cursor_calls[cursor_calls_before]
    assert resume_query["after_emitted_at"] == rows[31]["emittedAt"]
    assert resume_query["after_id"] == "rec_0031"
    assert resume_query["rule_id"] == "rule_a"

    # All 70 records processed exactly once on primary model (no duplicates, no gaps)
    assert len(state["primary_chat_texts"]) == 70
    saved = svc.store.list_items(profile_id=prof["id"], limit=200)["items"]
    assert len(saved) == 70
    assert {it["sourceRecordId"] for it in saved} == {f"rec_{i:04d}" for i in range(70)}


async def test_pause_on_secondary_outage_only_when_enabled(tmp_path: Path):
    rows = _make_rows(10)
    desktop_store = _MockCursorDesktopStore(rows)
    state: dict[str, Any] = {"primary_down": False, "secondary_down": True, "secondary_connect_error": True}
    svc = ProductIntelService(
        tmp_path / "sec_outage",
        desktop_store=desktop_store,
        transport=httpx.MockTransport(_make_mock_model_handler(state)),
    )
    prof = _setup_simple_profile(svc.store, engine_mode="v3", advanced_enabled=True)

    # Secondary enabled + down => pauses before chunk 0 with zero chat calls and zero failed items
    job_paused = await svc.start_dataset_batch(
        profile_id=prof["id"],
        dataset_name="ds_sec",
        limit=0,
        wait_for_completion=True,
    )
    assert job_paused["status"] == "paused"
    assert job_paused["processed"] == 0
    assert job_paused["failed"] == 0
    assert job_paused["resumeCursor"] == {
        "afterEmittedAt": None,
        "afterRecordIndex": None,
        "afterRecordId": None,
        "offset": 0,
    }
    assert len(state.get("chat_texts") or []) == 0

    # Disable advancedModel => dead secondary URL is NOT probed, resuming succeeds
    svc.store.update_settings({"advancedModel": {"enabled": False}})
    job_resumed = await svc.resume_job(job_paused["id"], wait_for_completion=True)
    assert job_resumed["status"] == "completed"
    assert job_resumed["resumedFrom"] == job_paused["id"]
    assert job_resumed["processed"] == 10
    assert job_resumed["succeeded"] == 10


async def test_pause_after_mid_chunk_all_failed_outage_vs_healthy_errors(tmp_path: Path):
    # Case A: model goes down mid-chunk (pre-chunk probe passed, all items in chunk 1 fail, post-chunk probe fails)
    rows = _make_rows(45)
    desktop_store = _MockCursorDesktopStore(rows)
    state: dict[str, Any] = {"primary_down": False, "fail_all_chat": False}

    def on_chat(_req: httpx.Request, _body: dict[str, Any], _txt: str, st: dict[str, Any]) -> httpx.Response | None:
        # Let chunk 0 (32 items) pass; on chunk 1's first chat call, crash the server!
        if len(st["chat_texts"]) > 32:
            st["primary_down"] = True
            return httpx.Response(503, json={"error": "server crashed mid-chunk"})
        return None

    state["on_chat"] = on_chat
    svc = ProductIntelService(
        tmp_path / "mid_chunk_outage",
        desktop_store=desktop_store,
        transport=httpx.MockTransport(_make_mock_model_handler(state)),
    )
    prof = _setup_simple_profile(svc.store, engine_mode="v3")

    paused = await svc.start_dataset_batch(
        profile_id=prof["id"],
        dataset_name="ds_mid",
        limit=0,
        wait_for_completion=True,
    )
    assert paused["status"] == "paused"
    assert paused["processed"] == 32
    assert paused["succeeded"] == 32
    assert paused["failed"] == 0  # chunk 1 MUST NOT be counted as failed!
    assert paused["resumeCursor"]["afterRecordId"] == "rec_0031"

    # Bring server back up and resume -> remaining 13 items succeed cleanly
    state["primary_down"] = False
    state["on_chat"] = None
    resumed = await svc.resume_job(paused["id"], wait_for_completion=True)
    assert resumed["status"] == "completed"
    assert resumed["processed"] == 13
    assert resumed["succeeded"] == 13
    assert resumed["failed"] == 0

    # Case B: endpoints ARE reachable (/models returns 200), but every item in chunk fails -> counts as failed, NOT paused
    state_b: dict[str, Any] = {"primary_down": False, "fail_all_chat": True}
    svc_b = ProductIntelService(
        tmp_path / "healthy_fail",
        desktop_store=_MockCursorDesktopStore(_make_rows(5)),
        transport=httpx.MockTransport(_make_mock_model_handler(state_b)),
    )
    prof_b = _setup_simple_profile(svc_b.store, engine_mode="v3")
    failed_job = await svc_b.start_dataset_batch(
        profile_id=prof_b["id"],
        dataset_name="ds_fail",
        limit=0,
        wait_for_completion=True,
    )
    assert failed_job["status"] == "failed"
    assert failed_job["processed"] == 5
    assert failed_job["failed"] == 5
    assert failed_job["succeeded"] == 0


async def test_cancel_at_chunk_boundary_and_resume_preserves_filter(tmp_path: Path):
    # 80 rows: even indices have tag="keep" (40 matching rows = 32 in chunk 0 + 8 in chunk 1), odd have tag="drop"
    rows = _make_rows(
        80,
        payload_fn=lambda i: {"tag": "keep" if i % 2 == 0 else "drop", "title": f"Item {i:04d}"},
    )
    desktop_store = _MockCursorDesktopStore(rows)
    state: dict[str, Any] = {}
    svc = ProductIntelService(
        tmp_path / "cancel_resume",
        desktop_store=desktop_store,
        transport=httpx.MockTransport(_make_mock_model_handler(state)),
    )
    prof = _setup_simple_profile(svc.store, engine_mode="v3")

    chunk0_started = asyncio.Event()
    allow_chunk0_finish = asyncio.Event()
    orig_process_batch_v3 = svc.process_batch_v3
    batch_calls = 0

    async def gated_process_batch_v3(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal batch_calls
        batch_calls += 1
        if batch_calls == 1:
            chunk0_started.set()
            await allow_chunk0_finish.wait()
        return await orig_process_batch_v3(*args, **kwargs)

    svc.process_batch_v3 = gated_process_batch_v3  # type: ignore[method-assign]

    app = _build_app(svc)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        start_resp = await client.post(
            "/desktop/product-intel/jobs/run-dataset",
            json={
                "profileId": prof["id"],
                "datasetName": "ds_cancel",
                "recordFilter": [{"field": "tag", "op": "eq", "values": ["keep"]}],
                "limit": 0,
                "waitForCompletion": False,
            },
        )
        assert start_resp.status_code == 200
        job_id = start_resp.json()["job"]["id"]

        await asyncio.wait_for(chunk0_started.wait(), timeout=5.0)

        cancel_resp = await client.post(f"/desktop/product-intel/jobs/{job_id}/cancel")
        assert cancel_resp.status_code == 200
        assert cancel_resp.json()["job"]["cancelRequested"] is True

        allow_chunk0_finish.set()
        await svc.wait_background_jobs(timeout=10.0)

        cancelled_job = (await client.get(f"/desktop/product-intel/jobs/{job_id}")).json()
        assert cancelled_job["status"] == "cancelled"
        assert cancelled_job["processed"] == 32
        assert cancelled_job["succeeded"] == 32
        assert cancelled_job["failed"] == 0
        # 32 matching records are even indices 0, 2, ..., 62; 31 odd records between them (1, 3, ..., 61) were skipped
        assert cancelled_job["skippedCount"] == 31
        assert cancelled_job["resumeCursor"] is not None
        assert cancelled_job["resumeCursor"]["afterRecordId"] == "rec_0062"
        assert batch_calls == 1  # chunk 1 MUST NOT have run!

        # Resume with NO request body (background mode), then await background jobs
        resume_resp = await client.post(f"/desktop/product-intel/jobs/{job_id}/resume")
        assert resume_resp.status_code == 200
        new_job = resume_resp.json()["job"]
        assert new_job["id"] != job_id
        assert new_job["triggerSource"] == "resume"
        assert new_job["resumedFrom"] == job_id

        await svc.wait_background_jobs(timeout=10.0)
        done_job = (await client.get(f"/desktop/product-intel/jobs/{new_job['id']}")).json()

    # Remaining indices 63..79: 8 even ("keep") + 9 odd ("drop")
    assert done_job["status"] == "completed"
    assert done_job["processed"] == 8
    assert done_job["succeeded"] == 8
    assert done_job["skippedCount"] == 9
    assert done_job["failed"] == 0
    assert batch_calls == 2


async def test_resume_from_failed_job_and_control_error_cases(tmp_path: Path):
    # 300 rows = 2 pages (256 + 44). Fail on page 2 query -> job fails with page 1's cursor stored!
    rows = _make_rows(300)
    desktop_store = _MockCursorDesktopStore(rows, fail_after_calls=1)
    state: dict[str, Any] = {}
    svc = ProductIntelService(
        tmp_path / "failed_resume",
        desktop_store=desktop_store,
        transport=httpx.MockTransport(_make_mock_model_handler(state)),
    )
    prof = _setup_simple_profile(svc.store, engine_mode="v3")
    app = _build_app(svc)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        r_fail = await client.post(
            "/desktop/product-intel/jobs/run-dataset",
            json={
                "profileId": prof["id"],
                "datasetName": "ds_fail_resume",
                "limit": 0,
                "waitForCompletion": True,
            },
        )
        assert r_fail.status_code == 200
        failed_job = r_fail.json()["job"]
        assert failed_job["status"] == "failed"
        assert failed_job["processed"] == 256
        assert failed_job["resumeCursor"]["afterRecordId"] == "rec_0255"

        # Restore cursor store and resume the failed job
        desktop_store.fail_after_calls = None
        r_res = await client.post(
            f"/desktop/product-intel/jobs/{failed_job['id']}/resume",
            json={"waitForCompletion": True},
        )
        assert r_res.status_code == 200
        resumed = r_res.json()["job"]
        assert resumed["status"] == "completed"
        assert resumed["triggerSource"] == "resume"
        assert resumed["resumedFrom"] == failed_job["id"]
        assert resumed["processed"] == 44
        assert resumed["succeeded"] == 44

        # Control endpoint error handling
        assert (await client.post("/desktop/product-intel/jobs/pijob_missing/cancel")).status_code == 404
        assert (await client.post("/desktop/product-intel/jobs/pijob_missing/resume")).status_code == 404
        assert (await client.post(f"/desktop/product-intel/jobs/{resumed['id']}/cancel")).status_code == 422
        assert (await client.post(f"/desktop/product-intel/jobs/{resumed['id']}/resume")).status_code == 422

        # Failed job with NO stored cursor cannot be resumed (422)
        legacy_failed = svc.store.create_job(profile_id=prof["id"], dataset_name="ds_legacy", total=1)
        svc.store.update_job(legacy_failed["id"], status="failed")
        assert (await client.post(f"/desktop/product-intel/jobs/{legacy_failed['id']}/resume")).status_code == 422


def test_pi_jobs_additive_migration_idempotent(tmp_path: Path):
    data_dir = tmp_path / "legacy_jobs_db"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "product_intel.db"
    now = "2026-12-10T00:00:00Z"

    with sqlite3.connect(str(db_path)) as conn:
        conn.executescript(
            """
            CREATE TABLE pi_profiles (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
                parent_profile_id TEXT, discover_undiscovered INTEGER NOT NULL DEFAULT 1,
                ignored_discovery_keys_json TEXT NOT NULL DEFAULT '[]', version INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE pi_jobs (
                id TEXT PRIMARY KEY, profile_id TEXT NOT NULL, dataset_name TEXT NOT NULL, rule_id TEXT,
                binding_id TEXT, trigger_source TEXT NOT NULL DEFAULT 'manual', status TEXT NOT NULL DEFAULT 'queued',
                total INTEGER NOT NULL DEFAULT 0, processed INTEGER NOT NULL DEFAULT 0, succeeded INTEGER NOT NULL DEFAULT 0,
                failed INTEGER NOT NULL DEFAULT 0, cache_hit_count INTEGER NOT NULL DEFAULT 0,
                image_triggered_count INTEGER NOT NULL DEFAULT 0, dict_hit_count INTEGER NOT NULL DEFAULT 0,
                llm_group_calls INTEGER NOT NULL DEFAULT 0, new_groups_created INTEGER NOT NULL DEFAULT 0,
                discoveries_found INTEGER NOT NULL DEFAULT 0, error_message TEXT,
                started_at TEXT, finished_at TEXT, created_at TEXT NOT NULL
            );
            """
        )
        conn.execute(
            "INSERT INTO pi_profiles VALUES ('prof_1', 'P', '', NULL, 1, '[]', 1, ?, ?)",
            (now, now),
        )
        conn.execute(
            """
            INSERT INTO pi_jobs (
                id, profile_id, dataset_name, status, total, processed, succeeded, created_at
            ) VALUES ('pijob_legacy_1', 'prof_1', 'ds_old', 'completed', 5, 5, 5, ?)
            """,
            (now,),
        )

    store1 = ProductIntelStore(data_dir)
    store2 = ProductIntelStore(data_dir)
    job = store2.get_job("pijob_legacy_1")
    assert job["skippedCount"] == 0
    assert job["resumeCursor"] is None
    assert job["jobParams"] is None
    assert job["resumedFrom"] is None
    assert job["cancelRequested"] is False

    updated = store1.update_job(
        "pijob_legacy_1",
        skippedCount=12,
        resumeCursor={"afterEmittedAt": now, "afterRecordIndex": 0, "afterRecordId": "r1", "offset": 0},
        jobParams={"datasetName": "ds_old", "limit": 0},
        resumedFrom="pijob_prev",
        cancelRequested=True,
    )
    assert updated["skippedCount"] == 12
    assert updated["resumeCursor"]["afterRecordId"] == "r1"
    assert updated["jobParams"]["datasetName"] == "ds_old"
    assert updated["resumedFrom"] == "pijob_prev"
    assert updated["cancelRequested"] is True
