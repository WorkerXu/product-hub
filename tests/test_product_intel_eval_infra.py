"""Unit & smoke tests for M0 evaluation infrastructure:
- ModelClient record / replay / off modes via env vars + SQLite cassette
- Canonical request hashing (model, messages, image raw bytes, sampling params)
- First-response-wins duplicate recording determinism
- Replay miss fail-closed handling (primary, secondary, visual, mixed batch)
- Deterministic mock model (`generate_mock_chat_response` / `MockModelTransport`)
- Offline evaluation runner & CLI smoke test (256 records, S3/S4/S5 output, replay & record-ids)

Uses a local in-process fake HTTP server (`127.0.0.1:0`) — never touches real GPU models.
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import sqlite3
import stat
import sys
import threading
from typing import Any, Callable, Iterator

import httpx
import pytest
from fastapi import FastAPI
from PIL import Image, ImageDraw

from backend.product_intel_routes import create_product_intel_router
from product_intel.llm_replay import (
    ENV_LLM_MODE,
    ENV_LLM_REPLAY_DB,
    LLMReplayStore,
    compute_chat_request_hash,
)
from product_intel.mock_model import MockModelTransport, generate_mock_chat_response
from product_intel.model_client import (
    ModelClient,
    ModelClientError,
    ModelHttpError,
    ModelJsonParseError,
    ModelReplayMissError,
    ModelSchemaError,
    ModelTruncationError,
)
from product_intel.offline_eval import (
    _INDIA_READONLY_FETCH_SCRIPT,
    _guard_temp_work_dir,
    export_profile_snapshot_from_sqlite,
    load_records_from_local_store,
    main as offline_eval_main,
    run_offline_eval,
)
from product_intel.schemas import DEFAULT_MODEL_SETTINGS
from product_intel.service import ProductIntelService
from product_intel.store import ProductIntelStore
from product_intel.v3_engine import ENV_INCLUDE_TIMING_MS, run_batch_v3


def _make_test_image_bytes(
    *,
    width: int = 240,
    height: int = 240,
    fill: tuple[int, int, int] = (40, 80, 170),
    fmt: str = "PNG",
) -> bytes:
    img = Image.new("RGB", (width, height), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle([30, 15, width - 30, height - 15], fill=(220, 200, 170), outline=(20, 20, 20), width=4)
    draw.ellipse([60, 60, width - 60, height - 60], fill=fill, outline=(10, 10, 10), width=5)
    draw.line([width // 2, height // 2, width // 2, 80], fill=(250, 250, 250), width=4)
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


def _make_data_url(raw_bytes: bytes, mime: str = "image/png") -> str:
    return f"data:{mime};base64," + base64.b64encode(raw_bytes).decode("ascii")


class _FakeOpenAIServer:
    """Thread-safe local fake OpenAI-compatible HTTP server on an ephemeral loopback port.

    Responder returns either a JSON-serializable dict (HTTP 200) or a `(status_code, body)`
    tuple where `body` may be a dict (JSON) or raw str/bytes (`text/plain`).
    """

    def __init__(
        self,
        responder: Callable[[dict[str, Any], int], dict[str, Any] | tuple[int, Any]],
    ) -> None:
        self._responder = responder
        self._lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url: str = ""

    def start(self) -> None:
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                if self.path.rstrip("/").endswith("/models"):
                    body = json.dumps({"object": "list", "data": [{"id": "fake-9b"}, {"id": "fake-4b"}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                payload = json.loads(raw.decode("utf-8"))
                with parent._lock:
                    call_idx = len(parent.requests)
                    parent.requests.append(payload)
                resp_spec = parent._responder(payload, call_idx)
                status = 200
                content_type = "application/json"
                if isinstance(resp_spec, tuple) and len(resp_spec) == 2:
                    status = int(resp_spec[0])
                    raw_body = resp_spec[1]
                    if isinstance(raw_body, bytes):
                        body = raw_body
                        content_type = "text/plain; charset=utf-8"
                    elif isinstance(raw_body, str):
                        body = raw_body.encode("utf-8")
                        content_type = "text/plain; charset=utf-8"
                    else:
                        body = json.dumps(raw_body, ensure_ascii=False).encode("utf-8")
                else:
                    body = json.dumps(resp_spec, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}/v1"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None


@contextmanager
def _running_fake_server(
    responder: Callable[[dict[str, Any], int], dict[str, Any] | tuple[int, Any]],
) -> Iterator[_FakeOpenAIServer]:
    srv = _FakeOpenAIServer(responder)
    srv.start()
    try:
        yield srv
    finally:
        srv.stop()


def _setup_test_profile(store: ProductIntelStore) -> dict[str, Any]:
    prof = store.create_profile(name="Eval Infra Test Profile", description="Test tree for eval infra")
    tree = store.get_profile_tree(prof["id"])
    root_id = tree["root"]["id"]
    store.upsert_attribute(
        prof["id"],
        {
            "nodeId": root_id,
            "code": "category",
            "label": "品类",
            "valueType": "enum",
            "imagePolicy": "never",
            "sourceFieldHints": ["category_name"],
            "groupingConfig": {"archetype": "route"},
        },
    )
    watch_node = store.create_tree_node(
        prof["id"],
        parent_node_id=root_id,
        name="腕表",
        route_attr_code="category",
        new_group_canonical_name="腕表",
    )
    wid = watch_node["id"]
    attrs = [
        {
            "code": "brand",
            "label": "品牌",
            "valueType": "text",
            "sourceFieldHints": ["brand_name"],
            "groupingConfig": {"archetype": "entity", "stripSuffixes": ["腕表", "手表"]},
        },
        {
            "code": "series",
            "label": "系列",
            "valueType": "text",
            "scopeAttrCodes": ["brand"],
            "sourceFieldHints": ["series_name"],
            "groupingConfig": {"archetype": "entity", "stripSuffixes": ["系列"]},
        },
        {
            "code": "model_code",
            "label": "型号",
            "valueType": "identifier",
            "sourceFieldHints": ["model"],
            "parseConfig": {"stripPrefixes": ["Ref.", "型号"], "minLen": 3, "uppercase": True, "rejectCjk": True, "requireDigit": True},
            "groupingConfig": {"archetype": "code"},
        },
        {
            "code": "case_diameter_mm",
            "label": "表径",
            "valueType": "numeric",
            "sourceFieldHints": ["case_diameter_raw"],
            "parseConfig": {"targetUnit": "mm", "unitConversions": {"mm": 1, "毫米": 1, "cm": 10}, "minValue": 12, "maxValue": 65},
            "groupingConfig": {"archetype": "measure"},
        },
        {
            "code": "case_material",
            "label": "表壳材质",
            "valueType": "composite",
            "sourceFieldHints": ["case_material"],
            "groupingConfig": {"archetype": "composite", "coordinateCompositeConcept": True, "excludeFacets": ["purity"]},
        },
        {
            "code": "dial_color",
            "label": "表盘颜色",
            "valueType": "enum",
            "sourceFieldHints": ["dial_color"],
            "imagePolicy": "on_missing",
            "imageConfig": {
                "targetRegion": "dial",
                "regionDescription": "inner watch dial face",
                "lightingSensitive": True,
                "minCropPx": 32,
                "valueField": "primaryHue",
                "visualSchema": {"primaryHue": ["蓝色", "黑色", "白色", "不确定"]},
                "observationValueRules": [{"when": {"primaryHue": "不确定"}, "abstain": True}],
            },
            "groupingConfig": {"archetype": "taxonomic"},
        },
    ]
    for idx, attr in enumerate(attrs):
        store.upsert_attribute(prof["id"], {"nodeId": wid, "sortOrder": idx, **attr})
    return store.get_profile(prof["id"])


def _make_settings(base_url: str, *, enable_secondary: bool = True) -> dict[str, Any]:
    return {
        **DEFAULT_MODEL_SETTINGS,
        "engineMode": "v3",
        "defaultModel": {
            **DEFAULT_MODEL_SETTINGS["defaultModel"],
            "baseUrl": base_url,
            "model": "WeMM-Ecom-9B-FP8",
        },
        "advancedModel": {
            **DEFAULT_MODEL_SETTINGS["advancedModel"],
            "enabled": enable_secondary,
            "baseUrl": base_url if enable_secondary else "",
            "model": "Qwen3-VL-4B-Instruct-FP8" if enable_secondary else "",
        },
    }


def test_request_hash_normalizes_images_by_bytes_and_tracks_sampling_params() -> None:
    img_bytes_a = _make_test_image_bytes(fill=(30, 60, 160), fmt="PNG")
    img_bytes_b = _make_test_image_bytes(fill=(160, 30, 30), fmt="PNG")

    b64_a = base64.b64encode(img_bytes_a).decode("ascii")
    # Same raw bytes with newline wrapping & different MIME label
    b64_a_wrapped = b64_a[:32] + "\n" + b64_a[32:64] + " \n" + b64_a[64:]

    def _payload(img_url: str, *, model: str = "WeMM-Ecom-9B-FP8", temp: float = 0.0, max_tok: int = 256) -> dict[str, Any]:
        return {
            "model": model,
            "messages": [
                {"role": "system", "content": "sys"},
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": img_url}},
                        {"type": "text", "text": "describe"},
                    ],
                },
            ],
            "max_completion_tokens": max_tok,
            "temperature": temp,
            "top_p": 0.8,
            "presence_penalty": 0.0,
            "top_k": 20,
            "min_p": 0.0,
            "repetition_penalty": 1.0,
            "chat_template_kwargs": {"enable_thinking": False},
        }

    h1, cj1 = compute_chat_request_hash(_payload(f"data:image/png;base64,{b64_a}"))
    h2, _ = compute_chat_request_hash(_payload(f"data:image/x-png;base64,{b64_a_wrapped}"))
    h_diff_img, _ = compute_chat_request_hash(_payload(_make_data_url(img_bytes_b)))
    h_diff_model, _ = compute_chat_request_hash(_payload(f"data:image/png;base64,{b64_a}", model="Qwen3-VL-4B-Instruct-FP8"))
    h_diff_temp, _ = compute_chat_request_hash(_payload(f"data:image/png;base64,{b64_a}", temp=0.7))
    h_diff_tok, _ = compute_chat_request_hash(_payload(f"data:image/png;base64,{b64_a}", max_tok=512))

    assert h1 == h2
    assert "image_sha256" in cj1
    assert b64_a[:24] not in cj1  # Raw base64 is not stored verbatim in canonical key
    assert h_diff_img != h1
    assert h_diff_model != h1
    assert h_diff_temp != h1
    assert h_diff_tok != h1


@pytest.mark.asyncio
async def test_model_client_off_record_first_wins_and_replay_via_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cassette = tmp_path / "cassette.sqlite"

    def responder(payload: dict[str, Any], call_idx: int) -> dict[str, Any]:
        return {
            "id": f"chatcmpl-{call_idx}",
            "model": payload["model"],
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": json.dumps({"seq": call_idx + 1, "ok": True}),
                    },
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }

    with _running_fake_server(responder) as srv:
        settings = _make_settings(srv.base_url, enable_secondary=False)

        # 1. Default `off` mode: hits HTTP server, does NOT create replay DB
        monkeypatch.delenv(ENV_LLM_MODE, raising=False)
        monkeypatch.delenv(ENV_LLM_REPLAY_DB, raising=False)
        client_off = ModelClient(settings=settings)
        try:
            r_off = await client_off.chat_completion(
                static_system_prompt="Return json",
                user_content="hello",
                expect_json=True,
                temperature_override=0.0,
            )
            assert r_off.parsedJson == {"seq": 1, "ok": True}
            assert not cassette.exists()
        finally:
            await client_off.aclose()

        # 2. `record` mode via env vars: records first response, second call still hits server
        #    but SQLite keeps the FIRST recorded response!
        monkeypatch.setenv(ENV_LLM_MODE, "record")
        monkeypatch.setenv(ENV_LLM_REPLAY_DB, str(cassette))
        client_rec = ModelClient(settings=settings)
        try:
            r_rec1 = await client_rec.chat_completion(
                static_system_prompt="Return json",
                user_content="hello",
                expect_json=True,
                temperature_override=0.0,
            )
            r_rec2 = await client_rec.chat_completion(
                static_system_prompt="Return json",
                user_content="hello",
                expect_json=True,
                temperature_override=0.0,
            )
            assert r_rec1.parsedJson == {"seq": 2, "ok": True}
            assert r_rec2.parsedJson == {"seq": 3, "ok": True}
        finally:
            await client_rec.aclose()

        assert len(srv.requests) == 3
        assert LLMReplayStore(cassette, read_only=True).count() == 1

    # Fake server is now STOPPED!
    # 3. `replay` mode via env vars: returns FIRST recorded response (seq=2), zero HTTP calls
    monkeypatch.setenv(ENV_LLM_MODE, "replay")
    monkeypatch.setenv(ENV_LLM_REPLAY_DB, str(cassette))
    client_rep = ModelClient(settings=settings)
    try:
        r_rep = await client_rep.chat_completion(
            static_system_prompt="Return json",
            user_content="hello",
            expect_json=True,
            temperature_override=0.0,
        )
        assert r_rep.parsedJson == {"seq": 2, "ok": True}

        # Unrecorded prompt MUST raise ModelReplayMissError
        with pytest.raises(ModelReplayMissError):
            await client_rep.chat_completion(
                static_system_prompt="Return json",
                user_content="never-recorded",
                expect_json=True,
                temperature_override=0.0,
            )
    finally:
        await client_rep.aclose()

    # Invalid env config raises ModelClientError loudly
    monkeypatch.setenv(ENV_LLM_MODE, "invalid_mode")
    with pytest.raises(ModelClientError):
        ModelClient(settings=settings)


@pytest.mark.asyncio
async def test_full_pipeline_record_then_replay_exact_parity_with_fake_http_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cassette = tmp_path / "pipeline_replay.db"
    img_url = _make_data_url(_make_test_image_bytes(fill=(30, 70, 180)))

    records = [
        {
            "recordId": "r1",
            "sourceDataset": "xbiao_watch_products",
            "text": "OMEGA 碟飞 Ref.424.13.40 40mm 精钢",
            "item": {
                "category_name": "腕表",
                "brand_name": "OMEGA/欧米茄",
                "series_name": "碟飞系列",
                "model": "Ref.424.13.40",
                "case_diameter_raw": "40毫米",
                "case_material": "精钢",
                "dial_color": "黑色",
            },
            "images": [],
        },
        {
            "recordId": "r2",
            "sourceDataset": "std_sku_products",
            "text": "欧米茄 碟飞 424.13.40 4.0cm 精钢",
            "item": {
                "category_name": "腕表",
                "brand_name": "欧米茄",
                "series_name": "碟飞",
                "model": "424.13.40",
                "case_diameter_raw": "4.0cm",
                "case_material": "精钢",
                # dial_color missing -> triggers ROI visual supplementation!
            },
            "images": [img_url],
        },
        {
            "recordId": "r3",
            "sourceDataset": "std_sku_products",
            "text": "Vesper 深海 WT-9001 41mm 精钢/玫瑰金",
            "item": {
                "category_name": "腕表",
                "brand_name": "Vesper/维斯珀",
                "series_name": "深海",
                "model": "WT-9001",
                "case_diameter_raw": "41mm",
                "case_material": "精钢/玫瑰金",
                "dial_color": "蓝色",
            },
            "images": [],
        },
    ]

    def fake_llm(payload: dict[str, Any], _call_idx: int) -> dict[str, Any]:
        return generate_mock_chat_response(payload)

    # Step A: RECORD against live fake HTTP server (both 9B + 4B enabled)
    with _running_fake_server(fake_llm) as srv:
        settings = _make_settings(srv.base_url, enable_secondary=True)
        monkeypatch.setenv(ENV_LLM_MODE, "record")
        monkeypatch.setenv(ENV_LLM_REPLAY_DB, str(cassette))

        svc_rec = ProductIntelService(tmp_path / "store_record")
        svc_rec.store.update_settings(settings)
        prof_rec = _setup_test_profile(svc_rec.store)
        out_rec = await svc_rec.process_batch_v3(
            profile_id=prof_rec["id"],
            items=records,
            concurrency=4,
            persist_result=True,
            use_secondary=True,
        )
        groups_rec = svc_rec.store.list_groups(profile_id=prof_rec["id"], exclude_merged=True, include_aliases=True)
        recorded_http_calls = len(srv.requests)

    assert recorded_http_calls > 0
    assert out_rec["succeededItems"] == 3
    assert out_rec["failedItems"] == 0
    # Verify both 9B and 4B requests were recorded in SQLite cassette
    models_seen = {req["model"] for req in srv.requests}
    assert "WeMM-Ecom-9B-FP8" in models_seen
    assert "Qwen3-VL-4B-Instruct-FP8" in models_seen

    # Step B: REPLAY with fake HTTP server completely shut down into a brand-new store
    monkeypatch.setenv(ENV_LLM_MODE, "replay")
    monkeypatch.setenv(ENV_LLM_REPLAY_DB, str(cassette))

    svc_rep = ProductIntelService(tmp_path / "store_replay")
    svc_rep.store.update_settings(settings)
    prof_rep = _setup_test_profile(svc_rep.store)
    out_rep = await svc_rep.process_batch_v3(
        profile_id=prof_rep["id"],
        items=records,
        concurrency=4,
        persist_result=True,
        use_secondary=True,
    )
    groups_rep = svc_rep.store.list_groups(profile_id=prof_rep["id"], exclude_merged=True, include_aliases=True)

    assert out_rep["succeededItems"] == out_rec["succeededItems"] == 3
    assert out_rep["failedItems"] == out_rec["failedItems"] == 0

    def _normalize_results(res_list: list[dict[str, Any]]) -> list[dict[str, Any]]:
        norm = []
        for r in res_list:
            norm.append({
                "recordId": r["recordId"],
                "status": r["status"],
                "attributes": r["attributes"],
                "groupNames": {
                    k: (v["canonicalName"] if isinstance(v, dict) and "canonicalName" in v else v)
                    for k, v in r["groups"].items()
                },
                "nodeNames": [hop["name"] for hop in r["matchedNodePath"]],
            })
        return norm

    def _normalize_groups(g_list: list[dict[str, Any]]) -> list[tuple[str, str, str, int, tuple[str, ...]]]:
        return sorted(
            (
                g["attrCode"],
                g["scopeKey"],
                g["canonicalName"],
                int(g["hitCount"]),
                tuple(sorted(a["rawAlias"] for a in g.get("aliases") or [])),
            )
            for g in g_list
        )

    assert _normalize_results(out_rep["results"]) == _normalize_results(out_rec["results"])
    assert _normalize_groups(groups_rep) == _normalize_groups(groups_rec)


@pytest.mark.asyncio
async def test_replay_miss_marks_record_failed_never_silent_success_or_other(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cassette = tmp_path / "partial_cassette.db"
    rec_known = {
        "recordId": "known_1",
        "sourceDataset": "xbiao_watch_products",
        "text": "OMEGA 碟飞 424.13.40 40mm 精钢 黑色",
        "item": {
            "category_name": "腕表",
            "brand_name": "欧米茄",
            "series_name": "碟飞",
            "model": "424.13.40",
            "case_diameter_raw": "40mm",
            "case_material": "精钢",
            "dial_color": "黑色",
        },
        "images": [],
    }
    rec_unknown = {
        "recordId": "unrecorded_2",
        "sourceDataset": "xbiao_watch_products",
        "text": "Patek Philippe 鹦鹉螺 5711/1A 40mm 精钢 蓝色",
        "item": {
            "category_name": "腕表",
            "brand_name": "百达翡丽",
            "series_name": "鹦鹉螺",
            "model": "5711/1A",
            "case_diameter_raw": "40mm",
            "case_material": "精钢",
            "dial_color": "蓝色",
        },
        "images": [],
    }

    # Record ONLY rec_known (with secondary enabled)
    with _running_fake_server(lambda payload, _: generate_mock_chat_response(payload)) as srv:
        settings = _make_settings(srv.base_url, enable_secondary=True)
        monkeypatch.setenv(ENV_LLM_MODE, "record")
        monkeypatch.setenv(ENV_LLM_REPLAY_DB, str(cassette))
        svc_rec = ProductIntelService(tmp_path / "rec_store")
        svc_rec.store.update_settings(settings)
        prof_rec = _setup_test_profile(svc_rec.store)
        res_rec = await svc_rec.process_batch_v3(
            profile_id=prof_rec["id"],
            items=[rec_known],
            concurrency=4,
            persist_result=True,
            use_secondary=True,
        )
        assert res_rec["succeededItems"] == 1

    # Case 1: Mixed batch in replay mode -> known_1 succeeds, unrecorded_2 fails explicitly!
    monkeypatch.setenv(ENV_LLM_MODE, "replay")
    monkeypatch.setenv(ENV_LLM_REPLAY_DB, str(cassette))

    svc_rep = ProductIntelService(tmp_path / "rep_store_mixed")
    svc_rep.store.update_settings(settings)
    prof_rep = _setup_test_profile(svc_rep.store)
    out = await svc_rep.process_batch_v3(
        profile_id=prof_rep["id"],
        items=[rec_known, rec_unknown],
        concurrency=4,
        persist_result=True,
        use_secondary=True,
    )
    assert out["succeededItems"] == 1
    assert out["failedItems"] == 1
    by_rid = {r["recordId"]: r for r in out["results"]}
    assert by_rid["known_1"]["status"] == "completed"
    assert by_rid["unrecorded_2"]["status"] == "failed"
    assert "Replay cache miss" in str(by_rid["unrecorded_2"].get("errorMessage") or "")
    assert by_rid["unrecorded_2"]["attributes"] == {}
    assert by_rid["unrecorded_2"]["groups"] == {}

    saved_failed = svc_rep.store.get_item(by_rid["unrecorded_2"]["itemId"])
    assert saved_failed["status"] == "failed"

    # Case 2: Empty/nonexistent cassette -> 100% failed, zero silent 'other'
    monkeypatch.setenv(ENV_LLM_REPLAY_DB, str(tmp_path / "does_not_exist.db"))
    svc_empty = ProductIntelService(tmp_path / "rep_store_empty")
    svc_empty.store.update_settings(settings)
    prof_empty = _setup_test_profile(svc_empty.store)
    out_empty = await svc_empty.process_batch_v3(
        profile_id=prof_empty["id"],
        items=[rec_known],
        concurrency=2,
        persist_result=True,
        use_secondary=True,
    )
    assert out_empty["succeededItems"] == 0
    assert out_empty["failedItems"] == 1
    assert out_empty["results"][0]["status"] == "failed"

    # Case 3: Partial miss (delete ONLY 4B recordings from cassette) -> MUST still fail, not silently degrade!
    store_rw = LLMReplayStore(cassette, read_only=False)
    try:
        conn = store_rw._connect_rw()
        deleted = conn.execute("DELETE FROM llm_recordings WHERE model = 'Qwen3-VL-4B-Instruct-FP8'").rowcount
        conn.commit()
        assert deleted > 0
    finally:
        store_rw.close()

    monkeypatch.setenv(ENV_LLM_REPLAY_DB, str(cassette))
    svc_part = ProductIntelService(tmp_path / "rep_store_partial")
    svc_part.store.update_settings(settings)
    prof_part = _setup_test_profile(svc_part.store)
    out_part = await svc_part.process_batch_v3(
        profile_id=prof_part["id"],
        items=[rec_known],
        concurrency=2,
        persist_result=True,
        use_secondary=True,
    )
    assert out_part["succeededItems"] == 0
    assert out_part["failedItems"] == 1
    assert out_part["results"][0]["status"] == "failed"
    assert "Replay cache miss" in str(out_part["results"][0].get("errorMessage") or "")


@pytest.mark.asyncio
async def test_mock_model_determinism_unit_and_pipeline(tmp_path: Path) -> None:
    # 1. Pure payload-level determinism across all major schemas
    sample_payloads = [
        {
            "model": "WeMM-Ecom-9B-FP8",
            "messages": [
                {"role": "system", "content": 'Declared route anchors:\n- "腕表"\n- "箱包"'},
                {"role": "user", "content": "Product listing:\n[category_name] 腕表\n[title] OMEGA 424.13.40"},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "route_classification",
                    "schema": {
                        "type": "object",
                        "properties": {
                            "saleObject": {"type": "string"},
                            "relation": {"type": "string", "enum": ["whole_product", "part_or_accessory", "other"]},
                            "matchedAnchor": {"anyOf": [{"type": "string", "enum": ["腕表", "箱包"]}, {"type": "null"}]},
                            "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                        },
                    },
                },
            },
        },
        {
            "model": "WeMM-Ecom-9B-FP8",
            "messages": [
                {
                    "role": "system",
                    "content": "- `brand` (品牌): type=entity | prefer_fields=brand_name\n- `model_code` (型号): type=code | prefer_fields=model\n- `case_material` (表壳材质): type=composite | composite=true | prefer_fields=case_material",
                },
                {
                    "role": "user",
                    "content": "Product listing:\n[brand_name] Aurelia/奥瑞拉\n[model] AUR-1001\n[case_material] 18K玫瑰金/精钢",
                },
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "joint_attribute_extraction",
                    "schema": {
                        "type": "object",
                        "properties": {
                            "brand": {"type": "object", "properties": {"span": {"type": "string"}, "dropped": {"type": "string"}, "value": {"type": "string"}}},
                            "model_code": {"type": "object", "properties": {"span": {"type": "string"}, "dropped": {"type": "string"}, "value": {"type": "string"}}},
                            "case_material": {"type": "object", "properties": {"span": {"type": "string"}, "dropped": {"type": "string"}, "value": {"type": "string"}, "components": {"type": "array"}}},
                        },
                    },
                },
            },
        },
        {
            "model": "WeMM-Ecom-9B-FP8",
            "messages": [{"role": "system", "content": "facet"}, {"role": "user", "content": "Value: 18K玫瑰金/精钢"}],
            "response_format": {"type": "json_schema", "json_schema": {"name": "facet_frame_cn", "schema": {"type": "object"}}},
        },
        {
            "model": "WeMM-Ecom-9B-FP8",
            "messages": [{"role": "system", "content": "probe"}, {"role": "user", "content": "X: 精钢\nY: 不锈钢"}],
            "response_format": {"type": "json_schema", "json_schema": {"name": "counterexample_probe", "schema": {"type": "object"}}},
        },
        {
            "model": "WeMM-Ecom-9B-FP8",
            "messages": [{"role": "system", "content": "entity"}, {"role": "user", "content": "Entity name: Aurelia/奥瑞拉"}],
            "response_format": {"type": "json_schema", "json_schema": {"name": "independent_bilingual_recall", "schema": {"type": "object"}}},
        },
    ]

    for pl in sample_payloads:
        first = generate_mock_chat_response(pl)
        for _ in range(5):
            assert generate_mock_chat_response(pl) == first

    # 2. Full pipeline determinism across two independent runs/stores
    items = [
        {
            "recordId": f"det_{i}",
            "sourceDataset": "xbiao_watch_products",
            "text": f"Brand{i % 4} Series{i % 6} REF{1000 + i} {38 + (i % 5)}mm",
            "item": {
                "category_name": "腕表",
                "brand_name": ["Aurelia/奥瑞拉", "奥瑞拉", "Solstice/索尔", "Vesper/维斯珀"][i % 4],
                "series_name": ["星环", "晨曦", "深海", "远航", "极光", "方舟"][i % 6],
                "model": f"REF-{1000 + i}",
                "case_diameter_raw": f"{38 + (i % 5)}mm",
                "case_material": ["精钢", "18K玫瑰金/精钢", "钛合金", "陶瓷"][i % 4],
                "dial_color": ["黑色", "蓝色", "白色", "银色"][i % 4],
            },
            "images": [],
        }
        for i in range(16)
    ]

    async def _run_once(sub: str) -> tuple[list[dict[str, Any]], list[tuple[Any, ...]]]:
        store = ProductIntelStore(tmp_path / sub)
        settings = _make_settings("http://mock.local/v1", enable_secondary=False)
        store.update_settings(settings)
        prof = _setup_test_profile(store)
        mc = ModelClient(settings=settings, transport=MockModelTransport(), replay_mode="off", pool_transport=True)
        try:
            out = await run_batch_v3(
                store=store,
                model_client=mc,
                profile=prof,
                records=items,
                concurrency=8,
                persist_result=True,
                use_secondary=False,
            )
        finally:
            await mc.aclose()
        grps = store.list_groups(profile_id=prof["id"], exclude_merged=True, include_aliases=True)
        summary_res = [
            {"recordId": r["recordId"], "status": r["status"], "attributes": r["attributes"]}
            for r in out["results"]
        ]
        summary_grps = sorted(
            (g["attrCode"], g["scopeKey"], g["canonicalName"], int(g["hitCount"]))
            for g in grps
        )
        return summary_res, summary_grps

    res_a, grps_a = await _run_once("det_a")
    res_b, grps_b = await _run_once("det_b")
    assert res_a == res_b
    assert grps_a == grps_b


@pytest.mark.asyncio
async def test_offline_eval_smoke_256_records_and_cli_replay(tmp_path: Path) -> None:
    # Build a reusable profile snapshot via a temporary SQLite store
    seed_dir = tmp_path / "seed_profile_store"
    seed_store = ProductIntelStore(seed_dir)
    seed_prof = _setup_test_profile(seed_store)
    snapshot = export_profile_snapshot_from_sqlite(seed_store.db_path, seed_prof["id"])
    profile_json = tmp_path / "profile_snapshot.json"
    profile_json.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")

    # Generate 256 synthetic watch records (8 full chunks of 32)
    brands = ["Solstice/索尔", "Vesper/维斯珀", "Aurelia/奥瑞拉", "Nordic/诺迪", "Caelum/凯伦", "Orbis/奥比斯", "Chronos/克罗诺", "Vela/维拉"]
    series_list = ["晨曦", "远航", "极速", "深海", "极光", "星环", "天穹", "匠心", "航海", "海湾"]
    materials = ["精钢", "18K玫瑰金", "18K玫瑰金/精钢", "钛合金", "陶瓷", "18K白金", "精钢/黄金"]
    colors = ["黑色", "蓝色", "白色", "银色", "绿色", "灰色"]

    records_jsonl = tmp_path / "smoke_256.jsonl"
    with records_jsonl.open("w", encoding="utf-8") as fh:
        for i in range(256):
            rec = {
                "id": f"rec_smoke_{i:04d}",
                "datasetName": "xbiao_watch_products",
                "payload": {
                    "category_name": "腕表",
                    "brand_name": brands[i % len(brands)],
                    "series_name": series_list[i % len(series_list)],
                    "model": f"MOD-{10000 + i}",
                    "case_diameter_raw": f"{36 + (i % 10)}mm",
                    "case_material": materials[i % len(materials)],
                    "dial_color": colors[i % len(colors)],
                    "title": f"{brands[i % len(brands)]} {series_list[i % len(series_list)]} MOD-{10000 + i}",
                },
            }
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    # 1. Run 256-record smoke benchmark in mock mode via run_offline_eval
    records = [json.loads(line) for line in records_jsonl.read_text(encoding="utf-8").splitlines() if line.strip()]
    report = await run_offline_eval(
        records=records,
        mode="mock",
        profile_snapshot=snapshot,
        chunk_size=32,
        concurrency=8,
        use_secondary=False,
        include_images=False,
        s5_page_size=20,
        s5_trials=5,
    )

    assert report["meta"]["mode"] == "mock"
    assert report["s4"]["totalRecordsInput"] == 256
    assert report["s4"]["processedRecords"] == 256
    assert report["s4"]["succeededRecords"] == 256
    assert report["s4"]["failedRecords"] == 0
    assert report["s4"]["finalGroupCount"] >= 256  # at least 256 distinct model_codes + brand/series/etc.
    assert report["s4"]["finalItemCount"] == 256
    assert report["s4"]["finalObservationCount"] > 256
    assert report["s4"]["totalCpuSec"] >= 0.0
    assert report["s4"]["totalWallSec"] > 0.0

    # S3 structure & metrics
    s3 = report["s3"]
    assert s3["chunkSize"] == 32
    assert s3["measuredFullChunksCount"] == 8
    assert s3["groupingAndLedgerCpuMs"]["p50"] >= 0.0
    assert s3["groupingAndLedgerCpuMs"]["p95"] >= s3["groupingAndLedgerCpuMs"]["p50"]
    assert s3["groupingAndLedgerCpuMs"]["max"] >= s3["groupingAndLedgerCpuMs"]["p95"]
    assert len(s3["trendByGroupCount"]) == 8
    assert s3["trendByGroupCount"][-1]["totalGroupsEnd"] == report["s4"]["finalGroupCount"]

    # S5 pagination structure & metrics
    s5 = report["s5"]
    assert s5["finalGroupCount"] == report["s4"]["finalGroupCount"]
    assert s5["cases"]["firstPage"]["returnedGroups"] == 20
    assert s5["cases"]["firstPage"]["reportedTotal"] == report["s4"]["finalGroupCount"]
    assert s5["cases"]["firstPage"]["totalPageMs"]["p50"] >= 0.0
    assert "largestAttrFirstPage" in s5["cases"]

    # Auto-created temp dir was cleaned up automatically
    assert not Path(report["meta"]["workDir"]).exists()

    # Verify production path guard refuses protected directories
    with pytest.raises(ValueError):
        _guard_temp_work_dir(Path("/opt/product-hub/data"))
    with pytest.raises(ValueError):
        _guard_temp_work_dir(Path("/root/attr-sealed/subdir"))


def test_offline_eval_cli_record_ids_and_replay(tmp_path: Path) -> None:
    seed_dir = tmp_path / "seed_profile_store"
    seed_store = ProductIntelStore(seed_dir)
    seed_prof = _setup_test_profile(seed_store)
    snapshot = export_profile_snapshot_from_sqlite(seed_store.db_path, seed_prof["id"])
    profile_json = tmp_path / "profile_snapshot.json"
    profile_json.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")

    records_jsonl = tmp_path / "cli_records.jsonl"
    with records_jsonl.open("w", encoding="utf-8") as fh:
        for i in range(24):
            rec = {
                "id": f"rec_cli_{i:04d}",
                "datasetName": "xbiao_watch_products",
                "payload": {
                    "category_name": "腕表",
                    "brand_name": ["Solstice/索尔", "Vesper/维斯珀", "Aurelia/奥瑞拉"][i % 3],
                    "series_name": ["晨曦", "深海", "星环"][i % 3],
                    "model": f"CLI-{2000 + i}",
                    "case_diameter_raw": f"{38 + (i % 4)}mm",
                    "case_material": ["精钢", "18K玫瑰金/精钢", "钛合金"][i % 3],
                    "dial_color": ["黑色", "蓝色", "白色"][i % 3],
                },
            }
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    subset_ids = [f"rec_cli_{i:04d}" for i in range(16)]
    ids_json = tmp_path / "subset_ids.json"
    ids_json.write_text(json.dumps({"recordIds": subset_ids}), encoding="utf-8")
    cassette_path = tmp_path / "cli_cassette.db"
    out_mock_json = tmp_path / "out_mock.json"
    out_replay_json = tmp_path / "out_replay.json"

    rc1 = offline_eval_main([
        "--records-jsonl", str(records_jsonl),
        "--record-ids", str(ids_json),
        "--profile-json", str(profile_json),
        "--mode", "mock",
        "--record-db", str(cassette_path),
        "--chunk-size", "8",
        "--progress-interval", "0",
        "--output", str(out_mock_json),
    ])
    assert rc1 == 0
    assert cassette_path.is_file()

    rc2 = offline_eval_main([
        "--records-jsonl", str(records_jsonl),
        "--record-ids", str(ids_json),
        "--profile-json", str(profile_json),
        "--mode", "replay",
        "--replay-db", str(cassette_path),
        "--no-images",
        "--chunk-size", "8",
        "--progress-interval", "0",
        "--output", str(out_replay_json),
    ])
    assert rc2 == 0

    rep_mock = json.loads(out_mock_json.read_text(encoding="utf-8"))
    rep_replay = json.loads(out_replay_json.read_text(encoding="utf-8"))
    assert rep_mock["s4"]["processedRecords"] == 16
    assert rep_replay["s4"]["processedRecords"] == 16
    assert rep_replay["s4"]["succeededRecords"] == 16
    assert rep_replay["s4"]["failedRecords"] == 0
    assert rep_replay["s4"]["groupCountsByAttr"] == rep_mock["s4"]["groupCountsByAttr"]

    # Also test --dataset + --limit input path via local JSONL
    out_ds_json = tmp_path / "out_ds.json"
    rc3 = offline_eval_main([
        "--records-jsonl", str(records_jsonl),
        "--dataset", "xbiao_watch_products",
        "--limit", "10",
        "--profile-json", str(profile_json),
        "--mode", "mock",
        "--chunk-size", "5",
        "--progress-interval", "0",
        "--output", str(out_ds_json),
    ])
    assert rc3 == 0
    rep_ds = json.loads(out_ds_json.read_text(encoding="utf-8"))
    assert rep_ds["s4"]["processedRecords"] == 10
    assert rep_ds["s3"]["measuredFullChunksCount"] == 2


@pytest.mark.asyncio
async def test_replay_reproduces_400_schema_downgrade_and_truncation_retry_chain(
    tmp_path: Path,
) -> None:
    """Verify non-2xx (400 schema rejection) + truncated (finish_reason=length) retry chain
    records every hop with status code & body, keeps first response on duplicates, and replays
    identically with zero HTTP calls."""
    schema_format = {
        "type": "json_schema",
        "json_schema": {"name": "audit_schema", "schema": {"type": "object"}},
    }
    call_kwargs = dict(
        static_system_prompt="Return JSON",
        user_content="Audit fallback chain",
        max_completion_tokens_override=32,
        response_format=schema_format,
    )

    for truncated in (False, True):
        cassette = tmp_path / f"retry_chain_{truncated}.db"
        invoked: list[tuple[bool, int]] = []

        def responder(payload: dict[str, Any], _call_idx: int) -> dict[str, Any] | tuple[int, Any]:
            invoked.append((bool(payload.get("response_format")), int(payload["max_completion_tokens"])))
            if payload.get("response_format"):
                return 400, {"error": "json_schema unsupported"}
            if truncated and len(invoked) == 2:
                return 200, {"choices": [{"finish_reason": "length", "message": {"content": ""}}]}
            return 200, {"choices": [{"finish_reason": "stop", "message": {"content": '{"ok": true}'}}]}

        with _running_fake_server(responder) as srv:
            settings = _make_settings(srv.base_url, enable_secondary=False)
            rec_client = ModelClient(settings=settings, replay_mode="record", replay_db_path=cassette)
            try:
                live = await rec_client.chat_completion(**call_kwargs)
            finally:
                await rec_client.aclose()

        expected_hops = [(True, 32), (False, 32), (False, 2080)] if truncated else [(True, 32), (False, 32)]
        assert invoked == expected_hops
        assert live.parsedJson == {"ok": True}
        assert live.retriedForTruncation is truncated

        # Verify SQLite cassette recorded every hop including the HTTP 400 response
        with sqlite3.connect(str(cassette)) as conn:
            statuses = sorted(int(r[0]) for r in conn.execute("SELECT http_status FROM llm_recordings").fetchall())
        assert statuses == ([200, 200, 400] if truncated else [200, 400])

        # Second record pass returning a different 200 response MUST preserve FIRST recorded results
        def second_responder(_payload: dict[str, Any], _call_idx: int) -> tuple[int, Any]:
            return 200, {"choices": [{"finish_reason": "stop", "message": {"content": '{"ok": "second"}'}}]}

        with _running_fake_server(second_responder) as srv2:
            settings2 = _make_settings(srv2.base_url, enable_secondary=False)
            rec_client2 = ModelClient(settings=settings2, replay_mode="record", replay_db_path=cassette)
            try:
                second_live = await rec_client2.chat_completion(**call_kwargs)
                assert second_live.parsedJson == {"ok": "second"}
            finally:
                await rec_client2.aclose()

        # Server is stopped: replay must follow the FIRST recorded 400 -> (length ->) stop chain
        replay_client = ModelClient(settings=settings, replay_mode="replay", replay_db_path=cassette)
        try:
            replayed = await replay_client.chat_completion(**call_kwargs)
        finally:
            await replay_client.aclose()

        assert replayed.parsedJson == live.parsedJson == {"ok": True}
        assert replayed.requestPayload == live.requestPayload
        assert "response_format" not in replayed.requestPayload
        assert replayed.retriedForTruncation is truncated

    # Also verify unrecoverable plain-text non-2xx (HTTP 502) replays identically as ModelHttpError
    err_cassette = tmp_path / "http_502.db"
    with _running_fake_server(lambda _p, _i: (502, "Bad Gateway Upstream")) as srv_err:
        err_settings = _make_settings(srv_err.base_url, enable_secondary=False)
        rec_err = ModelClient(settings=err_settings, replay_mode="record", replay_db_path=err_cassette)
        try:
            with pytest.raises(ModelHttpError) as live_exc:
                await rec_err.chat_completion(static_system_prompt="s", user_content="u")
        finally:
            await rec_err.aclose()
        assert live_exc.value.status_code == 502

    rep_err = ModelClient(settings=err_settings, replay_mode="replay", replay_db_path=err_cassette)
    try:
        with pytest.raises(ModelHttpError) as rep_exc:
            await rep_err.chat_completion(static_system_prompt="s", user_content="u")
    finally:
        await rep_err.aclose()
    assert rep_exc.value.status_code == 502
    assert "Bad Gateway Upstream" in str(rep_exc.value)


@pytest.mark.asyncio
async def test_strict_mode_record_and_replay_parity(tmp_path: Path) -> None:
    """Verify V4 strict_mode (no fallback, no retry, no JSON auto-repair) has exact record/replay parity."""
    cassette = tmp_path / "strict_parity.db"
    schema_format = {
        "type": "json_schema",
        "json_schema": {
            "name": "strict_item",
            "schema": {
                "type": "object",
                "required": ["brand"],
                "properties": {"brand": {"type": "string"}},
                "additionalProperties": False,
            },
        },
    }

    def responder(payload: dict[str, Any], _call_idx: int) -> tuple[int, Any]:
        user_msg = str(payload["messages"][-1]["content"])
        if user_msg == "ok":
            return 200, {"choices": [{"finish_reason": "stop", "message": {"content": '{"brand":"OMEGA"}'}}]}
        if user_msg == "err400":
            return 400, {"error": "schema unsupported"}
        if user_msg == "truncated":
            return 200, {"choices": [{"finish_reason": "length", "message": {"content": '{"brand":"OME'}}]}
        if user_msg == "bad_json":
            return 200, {"choices": [{"finish_reason": "stop", "message": {"content": '```json\n{"brand":"OMEGA"}\n```'}}]}
        if user_msg == "bad_schema":
            return 200, {"choices": [{"finish_reason": "stop", "message": {"content": '{"wrong":1}'}}]}
        return 500, "unexpected"

    with _running_fake_server(responder) as srv:
        settings = _make_settings(srv.base_url, enable_secondary=False)
        rec = ModelClient(settings=settings, replay_mode="record", replay_db_path=cassette)
        try:
            ok_live = await rec.chat_completion(
                static_system_prompt="Strict",
                user_content="ok",
                response_format=schema_format,
                strict_mode=True,
                required_json_keys=["brand"],
            )
            with pytest.raises(ModelHttpError) as e400_live:
                await rec.chat_completion(
                    static_system_prompt="Strict",
                    user_content="err400",
                    response_format=schema_format,
                    strict_mode=True,
                )
            with pytest.raises(ModelTruncationError):
                await rec.chat_completion(
                    static_system_prompt="Strict",
                    user_content="truncated",
                    response_format=schema_format,
                    strict_mode=True,
                )
            with pytest.raises(ModelJsonParseError):
                await rec.chat_completion(
                    static_system_prompt="Strict",
                    user_content="bad_json",
                    response_format=schema_format,
                    strict_mode=True,
                )
            with pytest.raises(ModelSchemaError):
                await rec.chat_completion(
                    static_system_prompt="Strict",
                    user_content="bad_schema",
                    response_format=schema_format,
                    strict_mode=True,
                    required_json_keys=["brand"],
                )
        finally:
            await rec.aclose()

        # Strict mode MUST NOT retry on 400 or truncation: exactly 5 HTTP calls for 5 prompts
        assert len(srv.requests) == 5
        assert e400_live.value.status_code == 400

    assert LLMReplayStore(cassette, read_only=True).count() == 5

    # Replay with fake server completely shut down: every outcome must match record mode
    rep = ModelClient(settings=settings, replay_mode="replay", replay_db_path=cassette)
    try:
        ok_rep = await rep.chat_completion(
            static_system_prompt="Strict",
            user_content="ok",
            response_format=schema_format,
            strict_mode=True,
            required_json_keys=["brand"],
        )
        assert ok_rep.parsedJson == ok_live.parsedJson == {"brand": "OMEGA"}
        assert ok_rep.content == ok_live.content
        assert ok_rep.requestPayload == ok_live.requestPayload
        assert ok_rep.retriedForTruncation is False

        with pytest.raises(ModelHttpError) as e400_rep:
            await rep.chat_completion(
                static_system_prompt="Strict",
                user_content="err400",
                response_format=schema_format,
                strict_mode=True,
            )
        assert e400_rep.value.status_code == 400

        with pytest.raises(ModelTruncationError):
            await rep.chat_completion(
                static_system_prompt="Strict",
                user_content="truncated",
                response_format=schema_format,
                strict_mode=True,
            )
        with pytest.raises(ModelJsonParseError):
            await rep.chat_completion(
                static_system_prompt="Strict",
                user_content="bad_json",
                response_format=schema_format,
                strict_mode=True,
            )
        with pytest.raises(ModelSchemaError):
            await rep.chat_completion(
                static_system_prompt="Strict",
                user_content="bad_schema",
                response_format=schema_format,
                strict_mode=True,
                required_json_keys=["brand"],
            )
        with pytest.raises(ModelReplayMissError):
            await rep.chat_completion(
                static_system_prompt="Strict",
                user_content="unrecorded_strict",
                response_format=schema_format,
                strict_mode=True,
            )
    finally:
        await rep.aclose()


@pytest.mark.asyncio
async def test_online_run_batch_response_omits_timing_ms_when_disabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify online POST /desktop/product-intel/run-batch returns exact pre-9d1e613 schema
    (no timingMs) when replay/timing flags are off, and emits timingMs only when explicitly enabled."""
    monkeypatch.delenv(ENV_LLM_MODE, raising=False)
    monkeypatch.delenv(ENV_LLM_REPLAY_DB, raising=False)
    monkeypatch.delenv(ENV_INCLUDE_TIMING_MS, raising=False)

    expected_pre_9d1e613_keys = {
        "engine",
        "profileId",
        "profileVersion",
        "totalItems",
        "succeededItems",
        "failedItems",
        "extractElapsedSec",
        "canonicalizeElapsedSec",
        "totalElapsedSec",
        "avgSecPerItem",
        "extractLlmCalls",
        "canonicalizeLlmCalls",
        "totalLlmCalls",
        "dictHitCount",
        "newGroupsCreated",
        "newAliasesCreated",
        "mergedGroupsCount",
        "canonicalizationTrace",
        "results",
    }

    with _running_fake_server(lambda payload, _: generate_mock_chat_response(payload)) as srv:
        svc = ProductIntelService(tmp_path / "online_store")
        settings = _make_settings(srv.base_url, enable_secondary=False)
        svc.store.update_settings(settings)
        prof = _setup_test_profile(svc.store)

        app = FastAPI()
        app.include_router(create_product_intel_router(svc))

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api_client:
            api_client.headers["X-Product-Hub-CSRF"] = (await api_client.get("/desktop/product-intel/csrf-token")).json()["csrfToken"]
            resp = await api_client.post(
                "/desktop/product-intel/run-batch",
                json={
                    "profileId": prof["id"],
                    "items": [
                        {
                            "recordId": "online_1",
                            "sourceDataset": "xbiao_watch_products",
                            "text": "OMEGA 碟飞 Ref.424.13.40 40mm 精钢 黑色",
                            "item": {
                                "category_name": "腕表",
                                "brand_name": "OMEGA/欧米茄",
                                "series_name": "碟飞",
                                "model": "424.13.40",
                                "case_diameter_raw": "40mm",
                                "case_material": "精钢",
                                "dial_color": "黑色",
                            },
                        }
                    ],
                    "concurrency": 2,
                    "persistResult": True,
                    "useSecondary": False,
                },
            )

        assert resp.status_code == 200
        body = resp.json()
        assert "timingMs" not in body
        assert set(body.keys()) == expected_pre_9d1e613_keys
        assert body["succeededItems"] == 1

        # Explicit opt-in via parameter enables timingMs (used by offline_eval)
        mc = ModelClient(settings=settings, replay_mode="off")
        try:
            out_opt_in = await run_batch_v3(
                store=svc.store,
                model_client=mc,
                profile=prof,
                records=[{"recordId": "opt_1", "text": "OMEGA 碟飞 40mm", "item": {"category_name": "腕表"}, "images": []}],
                concurrency=2,
                persist_result=False,
                use_secondary=False,
                include_timing_ms=True,
            )
            assert "timingMs" in out_opt_in
            assert "groupingAndLedgerCpuMs" in out_opt_in["timingMs"]
            assert "totalWallMs" in out_opt_in["timingMs"]

            # Explicit opt-in via env var also enables timingMs, while include_timing_ms=False overrides it
            monkeypatch.setenv(ENV_INCLUDE_TIMING_MS, "1")
            out_env = await run_batch_v3(
                store=svc.store,
                model_client=mc,
                profile=prof,
                records=[{"recordId": "opt_2", "text": "OMEGA 碟飞 40mm", "item": {"category_name": "腕表"}, "images": []}],
                concurrency=2,
                persist_result=False,
                use_secondary=False,
            )
            assert "timingMs" in out_env

            out_explicit_off = await run_batch_v3(
                store=svc.store,
                model_client=mc,
                profile=prof,
                records=[{"recordId": "opt_3", "text": "OMEGA 碟飞 40mm", "item": {"category_name": "腕表"}, "images": []}],
                concurrency=2,
                persist_result=False,
                use_secondary=False,
                include_timing_ms=False,
            )
            assert "timingMs" not in out_explicit_off
        finally:
            await mc.aclose()


def test_offline_readonly_fetch_does_not_initialize_or_construct_desktop_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify offline MySQL & SQLite emitted_records fetch is strictly read-only:
    never constructs DesktopStore, never runs DDL/migrations, never commits, and never writes files."""
    import backend.db_adapter as dba
    import backend.store as backend_store_mod

    # Remote fetch script must not reference DesktopStore or backend.store at all
    assert "DesktopStore" not in _INDIA_READONLY_FETCH_SCRIPT
    assert "backend.store" not in _INDIA_READONLY_FETCH_SCRIPT

    # Poison DesktopStore so any accidental instantiation fails loudly
    def _forbid_desktop_store(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("DesktopStore must NOT be instantiated during offline read-only fetch")

    monkeypatch.setattr(backend_store_mod, "DesktopStore", _forbid_desktop_store)

    # 1. Fake MySQL backend backed by in-memory SQLite table `ph_emitted_records`
    mem_db = sqlite3.connect(":memory:")
    mem_db.execute(
        """
        CREATE TABLE ph_emitted_records (
            id TEXT PRIMARY KEY,
            dataset_name TEXT NOT NULL,
            emitted_at TEXT NOT NULL,
            record_index INTEGER NOT NULL,
            payload_json TEXT NOT NULL
        )
        """
    )
    sample_rows = [
        ("r_1", "std_sku_products", "2026-12-01T00:00:01Z", 0, json.dumps({"category_name": "腕表", "title": "OMEGA 1"}, ensure_ascii=False)),
        ("r_2", "std_sku_products", "2026-12-01T00:00:02Z", 1, json.dumps({"category_name": "箱包", "title": "LV 2"}, ensure_ascii=False)),
        ("r_3", "std_sku_products", "2026-12-01T00:00:03Z", 2, json.dumps({"category_name": "腕表", "title": "Rolex 3"}, ensure_ascii=False)),
    ]
    mem_db.executemany("INSERT INTO ph_emitted_records VALUES (?, ?, ?, ?, ?)", sample_rows)
    mem_db.commit()

    recorded_connections: list[dict[str, Any]] = []

    class _FakeMySQLCursor:
        def __init__(self, state: dict[str, Any]) -> None:
            self._state = state
            self.description: Any = None
            self.rowcount: int = 0
            self._rows: list[tuple[Any, ...]] = []

        def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
            norm = " ".join(sql.strip().split()).upper()
            self._state["sqls"].append(sql)
            if norm == "SET SESSION TRANSACTION READ ONLY":
                self._state["session_read_only"] = True
                return
            if norm == "START TRANSACTION READ ONLY":
                self._state["tx_read_only"] = True
                return
            assert norm.startswith("SELECT "), f"Non-SELECT SQL forbidden on read-only connection: {sql}"
            assert self._state["session_read_only"] and self._state["tx_read_only"], (
                "SELECT executed before READ ONLY transaction mode was enabled"
            )
            sqlite_sql = sql.replace("%s", "?").replace("%%", "%")
            cur = mem_db.execute(sqlite_sql, params)
            self.description = cur.description
            self._rows = cur.fetchall()
            self.rowcount = len(self._rows)

        def fetchall(self) -> list[tuple[Any, ...]]:
            return list(self._rows)

        def fetchone(self) -> tuple[Any, ...] | None:
            return self._rows[0] if self._rows else None

    class _FakeMySQLConn:
        def __init__(self, state: dict[str, Any]) -> None:
            self._state = state

        def cursor(self) -> _FakeMySQLCursor:
            return _FakeMySQLCursor(self._state)

        def commit(self) -> None:
            self._state["commit_calls"] += 1
            raise AssertionError("commit() must NEVER be called on a read-only fetch connection")

        def rollback(self) -> None:
            self._state["rollback_calls"] += 1

        def close(self) -> None:
            self._state["closed"] = True

    def _fake_open_remote(cfg: dict[str, Any], *, timeout_sec: int = 8) -> _FakeMySQLConn:
        state = {
            "cfg": dict(cfg),
            "timeout_sec": int(timeout_sec),
            "sqls": [],
            "session_read_only": False,
            "tx_read_only": False,
            "commit_calls": 0,
            "rollback_calls": 0,
            "closed": False,
        }
        recorded_connections.append(state)
        return _FakeMySQLConn(state)

    monkeypatch.setattr(dba, "_open_remote_connection", _fake_open_remote)

    mysql_dir = tmp_path / "mysql_data_dir"
    mysql_dir.mkdir()
    (mysql_dir / "storage-config.json").write_text(
        json.dumps({
            "engine": "mysql",
            "host": "127.0.0.1",
            "port": 3306,
            "database": "product_hub_test",
            "username": "ro_reader",
            "password": "secret",
            "tablePrefix": "ph_",
        }),
        encoding="utf-8",
    )

    def _run_remote_script(req_payload: dict[str, Any]) -> list[dict[str, Any]]:
        buf_in = io.StringIO(json.dumps(req_payload))
        buf_out = io.StringIO()
        old_in, old_out = sys.stdin, sys.stdout
        sys.stdin, sys.stdout = buf_in, buf_out
        try:
            exec(compile(_INDIA_READONLY_FETCH_SCRIPT, "<india_readonly_fetch>", "exec"), {"__name__": "__main__"})
        finally:
            sys.stdin, sys.stdout = old_in, old_out
        return [json.loads(line) for line in buf_out.getvalue().splitlines() if line.strip()]

    # Execute remote script for record_ids & dataset_specs + category_filter
    recs_by_id = _run_remote_script({
        "data_dir": str(mysql_dir),
        "timeout_sec": 900,
        "record_ids": ["r_3", "r_1"],
        "dataset_specs": [],
        "category_filter": [],
    })
    assert [r["id"] for r in recs_by_id] == ["r_3", "r_1"]

    recs_by_ds = _run_remote_script({
        "data_dir": str(mysql_dir),
        "timeout_sec": 900,
        "record_ids": [],
        "dataset_specs": [["std_sku_products", 10]],
        "category_filter": ["腕表"],
    })
    assert [r["id"] for r in recs_by_ds] == ["r_1", "r_3"]

    # Also test local load_records_from_local_store against the MySQL-configured data dir
    local_mysql_recs = load_records_from_local_store(mysql_dir, dataset="std_sku_products", limit=2)
    assert [r["id"] for r in local_mysql_recs] == ["r_1", "r_2"]

    assert len(recorded_connections) == 3
    for st in recorded_connections:
        assert st["session_read_only"] is True
        assert st["tx_read_only"] is True
        assert st["commit_calls"] == 0
        assert st["rollback_calls"] == 1
        assert st["closed"] is True
        assert st["timeout_sec"] == 900

    # Zero files created inside data_dir (no desktop.db, no secret.key, no shared_modules/)
    assert sorted(p.name for p in mysql_dir.iterdir()) == ["storage-config.json"]
    mem_db.close()

    # 2. SQLite read-only path against a read-only file & directory (no WAL/SHM/init possible)
    sqlite_dir = tmp_path / "sqlite_ro_dir"
    sqlite_dir.mkdir()
    sqlite_db = sqlite_dir / "desktop.db"
    with sqlite3.connect(str(sqlite_db)) as conn:
        conn.execute(
            """
            CREATE TABLE emitted_records (
                id TEXT PRIMARY KEY,
                dataset_name TEXT NOT NULL,
                emitted_at TEXT NOT NULL,
                record_index INTEGER NOT NULL,
                payload_json TEXT NOT NULL
            )
            """
        )
        conn.executemany("INSERT INTO emitted_records VALUES (?, ?, ?, ?, ?)", sample_rows)
        conn.commit()

    sqlite_db.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
    sqlite_dir.chmod(stat.S_IRUSR | stat.S_IXUSR | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)
    try:
        ro_local = load_records_from_local_store(sqlite_dir, record_ids=["r_2", "r_1"])
        assert [r["id"] for r in ro_local] == ["r_2", "r_1"]

        ro_remote = _run_remote_script({
            "data_dir": str(sqlite_dir),
            "timeout_sec": 900,
            "record_ids": [],
            "dataset_specs": [["std_sku_products", 2]],
            "category_filter": [],
        })
        assert [r["id"] for r in ro_remote] == ["r_1", "r_2"]
        assert sorted(p.name for p in sqlite_dir.iterdir()) == ["desktop.db"]
    finally:
        sqlite_dir.chmod(0o755)
        sqlite_db.chmod(0o644)
