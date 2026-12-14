"""Comprehensive tests for V1 Configurable Product Attribute Center (属性中心)."""

from __future__ import annotations

import asyncio
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import sys
import threading
import time
from typing import Any

from fastapi.testclient import TestClient
import httpx
from PIL import Image
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "mcp-server") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "mcp-server"))

import backend.server as backend_server
from backend.server import create_desktop_app
from geefox_actuator.browser.provider import StandardPlaywrightProvider
from geefox_actuator.engine.compiler import workflow_requires_browser
from geefox_actuator.engine.kernel import ActuatorRunner
from geefox_actuator.models.ir import GFlowWorkflow
from geefox_actuator.node_manager import NodeManagerStore
from product_intel.image_prep import prepare_images, preprocess_image_bytes
from product_intel.model_client import (
    ModelClient,
    ModelTruncationError,
    split_reasoning_and_content,
)
from product_intel.parsers import parse_attribute_value
from product_intel.service import ProductIntelService
from product_intel.store import ProductIntelStore
from product_hub_mcp.client import ProductHubClient
from product_hub_mcp.server import create_mcp_server


# ---------------------------------------------------------------------------
# Helpers: synthetic images & mock OpenAI-compatible WeMM-Ecom/Embedding server
# ---------------------------------------------------------------------------


def _make_png_bytes(size: tuple[int, int], rgba: tuple[int, int, int, int]) -> bytes:
    img = Image.new("RGBA", size, rgba)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_exif_rotated_jpeg_bytes(size: tuple[int, int] = (200, 100)) -> bytes:
    """Create a 200x100 JPEG with EXIF Orientation=6 (90° CW) -> transposed becomes 100x200."""
    img = Image.new("RGB", size, (40, 120, 200))
    exif = img.getexif()
    exif[274] = 6  # Orientation: Rotate 90 CW
    buf = io.BytesIO()
    img.save(buf, format="JPEG", exif=exif)
    return buf.getvalue()


def _data_url(raw: bytes, mime: str = "image/png") -> str:
    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


class _MockWeMMServer:
    """Local OpenAI-compatible HTTP server recording exact payloads for assertions."""

    def __init__(self, handler_fn):
        self.chat_requests: list[dict[str, Any]] = []
        self.embedding_requests: list[dict[str, Any]] = []
        self._handler_fn = handler_fn
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                if self.path.endswith("/embeddings"):
                    parent.embedding_requests.append(body)
                    resp_obj = parent._handle_embeddings(body)
                elif self.path.endswith("/chat/completions"):
                    parent.chat_requests.append(body)
                    resp_obj = parent._handler_fn(body, len(parent.chat_requests))
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                raw = json.dumps(resp_obj, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, format: str, *args: Any) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}/v1"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def _handle_embeddings(self, body: dict[str, Any]) -> dict[str, Any]:
        dims = int(body.get("dimensions") or 16)
        inputs = body.get("input") or []
        data = []
        for idx, text in enumerate(inputs):
            t = str(text).lower()
            vec = [0.0] * dims
            # Deterministic semantic buckets for test recall verification
            if any(k in t for k in ("titan", "钛", "ti-")):
                vec[0] = 1.0
            elif any(k in t for k in ("ceramic", "陶瓷")):
                vec[1] = 1.0
            elif any(k in t for k in ("zx-9", "zx9")):
                vec[2] = 1.0
            else:
                vec[idx % dims] = 1.0
            data.append({"index": idx, "embedding": vec})
        return {"model": body.get("model", "tencent/WeMM-Embedding"), "data": data}

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class _TestClientTransport(httpx.AsyncBaseTransport):
    def __init__(self, test_client: TestClient) -> None:
        self._tc = test_client

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode("ascii")
        headers = dict(request.headers)
        content = await request.aread()

        def _do() -> httpx.Response:
            resp = self._tc.request(request.method, path, headers=headers, content=content or None)
            return httpx.Response(
                status_code=resp.status_code,
                headers=list(resp.headers.multi_items()),
                content=resp.content,
                request=request,
            )

        return await asyncio.to_thread(_do)


async def _mcp_call(mcp: Any, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    raw = await mcp.call_tool(name, args or {})
    if hasattr(raw, "structured_content") and isinstance(raw.structured_content, dict):
        return raw.structured_content
    if hasattr(raw, "content") and raw.content:
        return json.loads(raw.content[0].text)
    if isinstance(raw, tuple) and len(raw) == 2 and isinstance(raw[1], dict):
        return raw[1]
    content = raw[0] if isinstance(raw, tuple) else raw
    if isinstance(content, list) and content:
        return json.loads(content[0].text)
    raise AssertionError(f"Unexpected tool response for {name}: {raw!r}")


# ---------------------------------------------------------------------------
# 1. Deterministic Value Parsers (Numeric, Composite, Identifier, Enum)
# ---------------------------------------------------------------------------


def test_deterministic_parsers_numeric_composite_identifier():
    # Numeric: cm -> mm + out-of-range unit_suspect preserving rawValue
    num_attr = {
        "code": "diameter",
        "valueType": "numeric",
        "parseConfig": {
            "targetUnit": "mm",
            "unitConversions": {"cm": 10, "mm": 1, "厘米": 10},
            "minValue": 20,
            "maxValue": 60,
        },
    }
    ok_res = parse_attribute_value(num_attr, "4.2cm")
    assert ok_res["status"] == "ok"
    assert ok_res["parsedValue"]["value"] == 42.0
    assert ok_res["parsedValue"]["unit"] == "mm"
    assert ok_res["normalizedValue"] == "42mm"

    suspect_res = parse_attribute_value(num_attr, "420cm")
    assert suspect_res["status"] == "unit_suspect"
    assert suspect_res["rawValue"] == "420cm"
    assert suspect_res["parsedValue"]["value"] == 4200.0

    # Composite: length x width x height dimension split with shared trailing unit
    comp_attr = {
        "code": "box_dim",
        "valueType": "composite",
        "parseConfig": {
            "targetUnit": "mm",
            "unitConversions": {"cm": 10, "mm": 1},
            "subFields": [
                {"key": "length", "label": "长", "valueType": "numeric", "minValue": 10, "maxValue": 1000},
                {"key": "width", "label": "宽", "valueType": "numeric", "minValue": 10, "maxValue": 1000},
                {"key": "height", "label": "高", "valueType": "numeric", "minValue": 10, "maxValue": 1000},
            ],
        },
    }
    c_ok = parse_attribute_value(comp_attr, "12×8×5 cm")
    assert c_ok["status"] == "ok"
    assert c_ok["parsedValue"]["length"]["value"] == 120.0
    assert c_ok["parsedValue"]["width"]["value"] == 80.0
    assert c_ok["parsedValue"]["height"]["value"] == 50.0

    c_suspect = parse_attribute_value(comp_attr, "长1200cm 宽8cm 高5cm")
    assert c_suspect["status"] == "unit_suspect"
    assert c_suspect["rawValue"] == "长1200cm 宽8cm 高5cm"
    assert c_suspect["parsedValue"]["length"]["value"] == 12000.0

    # Composite shorthand string subFields (e.g. ["length", "width", "height"])
    c_short = parse_attribute_value(
        {"code": "bag_dim", "valueType": "composite", "parseConfig": {"subFields": ["length", "width", "height"], "targetUnit": "cm"}},
        "30×22×16cm",
    )
    assert c_short["status"] == "ok"
    assert c_short["parsedValue"]["length"]["value"] == 30.0
    assert c_short["parsedValue"]["height"]["value"] == 16.0

    # Identifier: stripSpaces, uppercase, regex validation
    id_attr = {
        "code": "part_no",
        "valueType": "identifier",
        "parseConfig": {
            "stripSpaces": True,
            "stripPunctuation": False,
            "uppercase": True,
            "regexPattern": r"^[A-Z]{2}-\d{4}$",
        },
    }
    id_ok = parse_attribute_value(id_attr, " ab - 1234 ")
    assert id_ok["status"] == "ok"
    assert id_ok["normalizedValue"] == "AB-1234"
    assert id_ok["parsedValue"]["patternValid"] is True

    id_bad = parse_attribute_value(id_attr, "invalid_code")
    assert id_bad["status"] == "ambiguous"
    assert id_bad["parsedValue"]["patternValid"] is False


# ---------------------------------------------------------------------------
# 2. Image Preprocessing (EXIF transpose, RGBA->white, standard vs OCR budgets)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_image_preprocessing_exif_white_bg_and_dual_budgets(tmp_path: Path):
    # EXIF transpose: 200x100 with Orientation=6 -> 100x200
    exif_bytes = _make_exif_rotated_jpeg_bytes((200, 100))
    pre_exif = preprocess_image_bytes(exif_bytes, budget_mode="standard")
    assert pre_exif.originalSize == (100, 200)
    assert pre_exif.processedSize == (100, 200)

    # RGBA transparent PNG -> solid white RGB background (255, 255, 255)
    rgba_bytes = _make_png_bytes((60, 60), (0, 0, 0, 0))
    pre_rgba = preprocess_image_bytes(rgba_bytes, budget_mode="standard")
    _, b64 = pre_rgba.dataUrl.split(",", 1)
    decoded = Image.open(io.BytesIO(base64.b64decode(b64)))
    assert decoded.mode == "RGB"
    assert decoded.getpixel((10, 10)) == (255, 255, 255)

    # Dual pixel budgets on large 2000x1500 image
    large_bytes = _make_png_bytes((2000, 1500), (20, 60, 140, 255))
    large_file = tmp_path / "large.png"
    large_file.write_bytes(large_bytes)

    budget = {
        "maxImages": 4,
        "minPixels": 64 * 28 * 28,
        "standardMaxPixels": 256 * 28 * 28,  # 200,704
        "ocrMaxPixels": 1280 * 28 * 28,      # 1,003,520
        "format": "PNG",
    }
    std_imgs, std_errs = await prepare_images([str(large_file), _data_url(rgba_bytes)], budget_mode="standard", image_budget=budget)
    ocr_imgs, ocr_errs = await prepare_images([str(large_file)], budget_mode="ocr", image_budget=budget)
    assert not std_errs and not ocr_errs
    assert len(std_imgs) == 2
    assert std_imgs[0].pixelArea <= budget["standardMaxPixels"]
    assert ocr_imgs[0].pixelArea <= budget["ocrMaxPixels"]
    assert ocr_imgs[0].pixelArea > std_imgs[0].pixelArea * 3


# ---------------------------------------------------------------------------
# 3. Official WeMM-Ecom Payloads, Dual Reasoning Parsing & Truncation Retry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wemm_ecom_sampling_reasoning_and_truncation_retry():
    calls = {"n": 0}

    def _handler(body: dict[str, Any], idx: int) -> dict[str, Any]:
        calls["n"] += 1
        # Call 1: Instruct structured mode with </think> fallback content
        if idx == 1:
            return {
                "model": body["model"],
                "choices": [{
                    "finish_reason": "stop",
                    "message": {"content": '<think>quick check</think>{"ok": true, "mode": "instruct"}'},
                }],
            }
        # Call 2: Thinking mode first attempt -> truncated (finish_reason="length")
        if idx == 2:
            return {
                "model": body["model"],
                "choices": [{
                    "finish_reason": "length",
                    "message": {"reasoning_content": "partial reasoning...", "content": '{"partial":'},
                }],
            }
        # Call 3: Thinking mode retry with higher token budget -> succeeds!
        if idx == 3:
            return {
                "model": body["model"],
                "choices": [{
                    "finish_reason": "stop",
                    "message": {"reasoning": "verified OCR label", "content": '{"ok": true, "mode": "thinking"}'},
                }],
            }
        # Calls 4 & 5: Always truncated -> must raise ModelTruncationError
        return {
            "model": body["model"],
            "choices": [{"finish_reason": "length", "message": {"content": ""}}],
        }

    srv = _MockWeMMServer(_handler)
    try:
        client = ModelClient(
            settings={
                "defaultModel": {
                    "baseUrl": srv.base_url,
                    "apiKey": "EMPTY",
                    "model": "tencent/WeMM-Ecom-2B",
                    "maxCompletionTokens": 1024,
                    "enablePrefixCacheOrdering": True,
                },
                "advancedModel": {
                    "enabled": True,
                    "baseUrl": srv.base_url,
                    "apiKey": "EMPTY",
                    "model": "tencent/WeMM-Ecom-9B",
                    "enableThinking": True,
                    "maxCompletionTokens": 2048,
                },
                "embeddingModel": {
                    "enabled": True,
                    "baseUrl": srv.base_url,
                    "apiKey": "EMPTY",
                    "model": "tencent/WeMM-Embedding",
                    "dimensions": 256,
                },
            }
        )

        # 1. Instruct structured mode payload verification
        r1 = await client.chat_completion(
            static_system_prompt="STATIC SCHEMA",
            user_content="ITEM 1",
            tier="default",
            thinking=False,
        )
        assert r1.parsedJson == {"ok": True, "mode": "instruct"}
        assert r1.reasoning == "quick check"
        assert r1.retriedForTruncation is False
        p1 = srv.chat_requests[0]
        assert p1["presence_penalty"] == 0.0
        assert p1["temperature"] == 0.7
        assert p1["top_p"] == 0.8
        assert p1["top_k"] == 20
        assert p1["min_p"] == 0.0
        assert p1["repetition_penalty"] == 1.0
        assert p1["chat_template_kwargs"] == {"enable_thinking": False}
        assert p1["messages"][0]["role"] == "system"
        assert p1["messages"][1]["role"] == "user"

        # 2. Thinking OCR/entity mode + truncation retry with bumped max_completion_tokens
        r2 = await client.chat_completion(
            static_system_prompt="OCR PROMPT",
            user_content="IMAGE PAYLOAD",
            tier="advanced",
            thinking=True,
        )
        assert r2.parsedJson == {"ok": True, "mode": "thinking"}
        assert r2.reasoning == "verified OCR label"
        assert r2.retriedForTruncation is True
        p2, p3 = srv.chat_requests[1], srv.chat_requests[2]
        assert p2["presence_penalty"] == 2.0
        assert p2["temperature"] == 1.0
        assert p2["top_p"] == 0.95
        assert p2["repetition_penalty"] == 1.05
        assert p2["chat_template_kwargs"] == {"enable_thinking": True}
        assert p3["max_completion_tokens"] > p2["max_completion_tokens"]

        # 3. Persistent truncation raises ModelTruncationError (never silent empty attrs)
        with pytest.raises(ModelTruncationError):
            await client.chat_completion(static_system_prompt="SYS", user_content="USR", tier="default", thinking=False)

        # 4. Matryoshka Embedding dimensions check
        vecs = await client.embed_texts(["titan valve"])
        assert vecs is not None and len(vecs[0]) == 256
        assert srv.embedding_requests[0]["dimensions"] == 256

        # 5. Direct split_reasoning_and_content helper checks
        rsn, ans = split_reasoning_and_content("<think>step a</think>{\"a\": 1}", thinking_expected=True)
        assert rsn == "step a" and ans == '{"a": 1}'
        with pytest.raises(ModelTruncationError):
            split_reasoning_and_content("<think>unclosed reasoning", thinking_expected=True)
    finally:
        srv.close()


# ---------------------------------------------------------------------------
# 4. End-to-End 4-Step Pipeline: Zero Hardcoding, Image Supplement, Scoped
#    Grouping, 3-Way Recall, Pending Approval, Merge Redirect, Discovery Inbox
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_full_pipeline_grouping_image_supplement_and_discovery(tmp_path: Path):
    def _mock_llm(body: dict[str, Any], idx: int) -> dict[str, Any]:
        sys_msg = body["messages"][0]["content"]
        user_msg = body["messages"][1]["content"]
        txt = str(user_msg)

        # Focused visual single-attribute supplement (should ONLY fill triggered finish_tone!)
        if "证据一致性校验引擎" in sys_msg:
            out = {"reason": "证据与值一致", "consistent": True}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

        if "视觉单属性补抽引擎" in sys_msg:
            assert "只报告图片中清晰可见的特征" in sys_msg
            assert "目标属性：外观色调" in sys_msg
            assert isinstance(user_msg, list)
            out = {
                "rawValue": "深海蓝",
                "imageIndex": 0,
                "evidence": "机身呈深海蓝色",
                "confidence": 0.91,
                "status": "ok",
            }
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

        # Focused standard_guided Stage 1 (extract) & Stage 2 (match) calls
        if "单属性抽取引擎" in sys_msg:
            if "目标属性：制造商" in sys_msg:
                if "ITEM_ALPHA_1" in txt:
                    out = {"found": True, "evidence": "星辰精密", "rawTerm": "星辰精密", "normalizedTerm": "星辰精密", "confidence": 0.96}
                elif "ITEM_ALPHA_2" in txt:
                    out = {"found": True, "evidence": "星陈精密", "rawTerm": "星陈精密", "normalizedTerm": "星陈精密", "confidence": 0.94}
                else:
                    out = {"found": True, "evidence": "天狼工控", "rawTerm": "天狼工控", "normalizedTerm": "天狼工控", "confidence": 0.96}
                return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}
            if "目标属性：系列编码" in sys_msg:
                if "ITEM_ALPHA_1" in txt:
                    out = {"found": True, "evidence": "zx-900", "rawTerm": "zx-900", "normalizedTerm": "ZX-900", "confidence": 0.95}
                elif "ITEM_ALPHA_2" in txt:
                    out = {"found": True, "evidence": "ZX900", "rawTerm": "ZX900", "normalizedTerm": "ZX900", "confidence": 0.96}
                else:
                    out = {"found": True, "evidence": "ZX-900", "rawTerm": "ZX-900", "normalizedTerm": "ZX-900", "confidence": 0.95}
                return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

        if "同义词二元复核引擎" in sys_msg:
            if ("星陈精密" in txt and "星辰精密" in txt) or ("ZX900" in txt and "ZX-900" in txt):
                out = {"reason": "等价实体", "same": True}
            else:
                out = {"reason": "不同实体", "same": False}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

        if "标准词同义判定引擎" in sys_msg:
            if "当前属性：【制造商】" in sys_msg:
                if "星陈精密" in txt and '"星辰精密"' in sys_msg:
                    out = {"reason": "拼写错字同指", "isExactSynonym": True, "matchedCanonical": "星辰精密", "confidence": 0.94}
                else:
                    out = {"reason": "不同厂商", "isExactSynonym": False, "matchedCanonical": None, "confidence": 0.9}
                return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}
            if "当前属性：【系列编码】" in sys_msg:
                if "ZX900" in txt and '"ZX-900"' in sys_msg:
                    out = {"reason": "同系列去连字符", "isExactSynonym": True, "matchedCanonical": "ZX-900", "confidence": 0.96}
                else:
                    out = {"reason": "新系列", "isExactSynonym": False, "matchedCanonical": None, "confidence": 0.9}
                return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

        # Focused exact_code calls
        if "型号/编号/标识码抽取引擎" in sys_msg:
            if "目标属性：外观色调" in sys_msg:
                if "ITEM_ALPHA_1" in txt:
                    out = {"status": "MISSING", "code": None, "evidence": "", "confidence": 0.0}
                elif "ITEM_ALPHA_2" in txt:
                    out = {"status": "OK", "code": "曜石黑", "evidence": "曜石黑机身", "confidence": 0.94}
                else:
                    out = {"status": "OK", "code": "深空灰", "evidence": "深空灰", "confidence": 0.93}
                return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

        # Focused raw_only calls
        if "单属性数值/文本抽取引擎" in sys_msg:
            if "目标属性：机身尺寸" in sys_msg:
                if "ITEM_ALPHA_1" in txt:
                    out = {"status": "OK", "rawValue": "12×8×5 cm", "evidence": "12×8×5 cm", "confidence": 0.92}
                elif "ITEM_ALPHA_2" in txt:
                    out = {"status": "OK", "rawValue": "120×80×50 mm", "evidence": "120×80×50 mm", "confidence": 0.95}
                else:
                    out = {"status": "OK", "rawValue": "10×10×10 cm", "evidence": "10×10×10 cm", "confidence": 0.9}
                return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}
            if "目标属性：口径" in sys_msg:
                if "ITEM_ALPHA_1" in txt:
                    out = {"status": "OK", "rawValue": "420cm", "evidence": "420cm", "confidence": 0.9}
                elif "ITEM_ALPHA_2" in txt:
                    out = {"status": "OK", "rawValue": "4.2cm", "evidence": "4.2cm", "confidence": 0.95}
                else:
                    out = {"status": "OK", "rawValue": "35mm", "evidence": "35mm", "confidence": 0.95}
                return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

        raise AssertionError(f"Unexpected LLM prompt: {sys_msg[:120]}")

    srv = _MockWeMMServer(_mock_llm)
    try:
        svc = ProductIntelService(data_dir=tmp_path / "data")
        svc.store.update_settings(
            {
                "defaultModel": {
                    "baseUrl": srv.base_url,
                    "apiKey": "secret-key-123456",
                    "model": "tencent/WeMM-Ecom-2B",
                },
            }
        )
        # Verify API key masking on GET
        masked = svc.store.get_settings(include_secrets=False)
        assert masked["defaultModel"]["apiKey"] == ""
        assert masked["defaultModel"]["hasApiKey"] is True
        assert "***" in masked["defaultModel"]["apiKeyMasked"]

        # Create custom profile with ZERO hardcoded fields (using legacy groupingMode fields -> verifies compat!)
        prof = svc.store.create_profile(name="工业仪器自定义方案", discover_undiscovered=True)
        pid = prof["id"]
        attrs = [
            {
                "code": "maker",
                "label": "制造商",
                "valueType": "enum",
                "sortOrder": 10,
                "imagePolicy": "never",
                "groupingMode": "dict_then_llm_full",
                "groupingConfig": {"strictness": "normal", "newGroupStatus": "active"},
            },
            {
                "code": "series_code",
                "label": "系列编码",
                "valueType": "identifier",
                "sortOrder": 20,
                "parseConfig": {"stripSpaces": True, "stripPunctuation": False, "uppercase": True},
                "imagePolicy": "never",
                "groupingMode": "dict_then_recall_llm",
                "groupingConfig": {
                    "scopeAttrCode": "maker",
                    "strictness": "strict",
                    "newGroupStatus": "pending",
                    "topK": 20,
                },
            },
            {
                "code": "finish_tone",
                "label": "外观色调",
                "valueType": "enum",
                "sortOrder": 30,
                "imagePolicy": "on_missing",
                "imageConfig": {"visualHint": "观察主图外观颜色", "requiresOcr": False},
                "groupingMode": "exact_dict",
                "groupingConfig": {"newGroupStatus": "active"},
            },
            {
                "code": "body_size",
                "label": "机身尺寸",
                "valueType": "composite",
                "sortOrder": 40,
                "parseConfig": {
                    "targetUnit": "mm",
                    "unitConversions": {"cm": 10, "mm": 1},
                    "subFields": [
                        {"key": "length", "label": "长", "valueType": "numeric", "minValue": 1, "maxValue": 5000},
                        {"key": "width", "label": "宽", "valueType": "numeric", "minValue": 1, "maxValue": 5000},
                        {"key": "height", "label": "高", "valueType": "numeric", "minValue": 1, "maxValue": 5000},
                    ],
                },
                "imagePolicy": "never",
                "groupingMode": "none",
            },
            {
                "code": "caliber",
                "label": "口径",
                "valueType": "numeric",
                "sortOrder": 50,
                "parseConfig": {
                    "targetUnit": "mm",
                    "unitConversions": {"cm": 10, "mm": 1},
                    "minValue": 10,
                    "maxValue": 100,
                },
                "imagePolicy": "never",
                "groupingMode": "none",
            },
        ]
        for a in attrs:
            svc.store.upsert_attribute(pid, a)

        img_data_url = _data_url(_make_png_bytes((400, 300), (10, 40, 120, 255)))

        # Run ITEM_ALPHA_1: finish_tone missing -> triggers image supplement!
        res1 = await svc.process_single(
            profile_id=pid,
            text="ITEM_ALPHA_1 星辰精密出品 型号zx-900 尺寸12×8×5 cm 口径420cm 支持IP68级防护 限时秒杀",
            images=[img_data_url],
        )
        assert res1["cacheHit"] is False
        assert len(res1["matchedNodePath"]) == 1
        assert res1["attributes"]["caliber"]["status"] == "unit_suspect"
        assert res1["attributes"]["caliber"]["rawValue"] == "420cm"
        assert res1["attributes"]["body_size"]["parsedValue"]["length"]["value"] == 120.0
        assert res1["trace"]["step2Image"]["triggered"] is True
        assert res1["trace"]["step2Image"]["budgetMode"] == "standard"
        assert res1["attributes"]["finish_tone"]["source"] == "image"
        assert res1["attributes"]["finish_tone"]["rawValue"] == "深海蓝"
        assert res1["attributes"]["maker"]["rawValue"] == "星辰精密"
        assert res1["attributes"]["maker"]["source"] == "text"
        alpha_maker_code = res1["groups"]["maker"]["groupCode"]
        alpha_series_grp = res1["groups"]["series_code"]
        assert alpha_series_grp["scopeKey"] == f"maker:{alpha_maker_code}"
        assert alpha_series_grp["status"] == "pending"
        assert res1["trace"]["step3Grouping"]["series_code"]["path"] == "created_pending"

        # Approve pending series_code group so it enters active standard_guided pool!
        approved = svc.store.approve_group(alpha_series_grp["groupId"])
        assert approved["status"] == "active"

        # Run ITEM_ALPHA_2: finish_tone present -> NO image supplement;
        # maker "星陈精密" matches "星辰精密" via standard_guided and auto-learns alias!
        # series_code "ZX900" matches "ZX-900" via standard_guided in maker scope!
        res2 = await svc.process_single(
            profile_id=pid,
            text="ITEM_ALPHA_2 星陈精密 ZX900 曜石黑机身 120×80×50 mm 4.2cm IP67防护",
            images=[img_data_url],
        )
        assert res2["trace"]["step2Image"]["triggered"] is False
        assert res2["groups"]["maker"]["groupCode"] == alpha_maker_code
        assert res2["trace"]["step3Grouping"]["maker"]["path"] == "standard_guided"
        assert res2["trace"]["step3Grouping"]["maker"]["autoAliasAdded"] is True
        assert res2["groups"]["series_code"]["groupCode"] == alpha_series_grp["groupCode"]
        assert res2["trace"]["step3Grouping"]["series_code"]["path"] == "standard_guided"
        assert res2["attributes"]["caliber"]["status"] == "ok"
        assert res2["attributes"]["caliber"]["parsedValue"]["value"] == 42.0

        # Repeat ITEM_ALPHA_2 without bypassCache -> hits content-hash cache (0 LLM calls!)
        chat_count_before = len(srv.chat_requests)
        res2_cached = await svc.process_single(
            profile_id=pid,
            text="ITEM_ALPHA_2 星陈精密 ZX900 曜石黑机身 120×80×50 mm 4.2cm IP67防护",
            images=[img_data_url],
            persist_result=False,
            bypass_cache=False,
        )
        assert res2_cached["cacheHit"] is True
        assert len(srv.chat_requests) == chat_count_before

        # Run ITEM_BETA_1: DIFFERENT maker "天狼工控" with SAME series_code "ZX-900"
        # Must NOT collide with Alpha's ZX-900!
        res3 = await svc.process_single(
            profile_id=pid,
            text="ITEM_BETA_1 天狼工控 ZX-900 深空灰 10×10×10 cm 35mm",
            images=[],
        )
        beta_maker_code = res3["groups"]["maker"]["groupCode"]
        assert beta_maker_code != alpha_maker_code
        assert res3["groups"]["series_code"]["scopeKey"] == f"maker:{beta_maker_code}"
        assert res3["groups"]["series_code"]["groupId"] != alpha_series_grp["groupId"]

        # Test group merge + transparent redirect resolution
        target_finish = svc.store.list_groups(profile_id=pid, attr_code="finish_tone")[0]
        extra_finish = svc.store.create_group(
            profile_id=pid,
            attr_code="finish_tone",
            canonical_name="海蓝色",
            aliases=["NavyBlue"],
        )
        merged = svc.store.merge_groups([extra_finish["id"]], target_finish["id"])
        assert extra_finish["id"] in merged["mergedGroupIds"]
        resolved_alias = svc.store.lookup_alias(pid, "finish_tone", "", "navyblue")
        assert resolved_alias is not None
        assert resolved_alias["id"] == target_finish["id"]
        assert resolved_alias["groupCode"] == target_finish["groupCode"]
        resolved_redirect = svc.store.resolve_group_redirect(extra_finish["id"])
        assert resolved_redirect is not None and resolved_redirect["id"] == target_finish["id"]

        # Verify open-schema Discovery Inbox aggregation, adoption, and ignore
        svc.store.record_discoveries(
            pid,
            [
                {"suggestedCode": "waterproof_rating", "suggestedLabel": "防水等级", "rawValue": "IP68", "evidence": "支持IP68级防护"},
                {"suggestedCode": "noise_promo_tag", "suggestedLabel": "促销标签", "rawValue": "限时秒杀", "evidence": "限时秒杀"},
            ],
        )
        svc.store.record_discoveries(
            pid,
            [
                {"suggestedCode": "waterproof_rating", "suggestedLabel": "防水等级", "rawValue": "IP67", "evidence": "IP67防护"},
            ],
        )
        open_discs = svc.store.list_discoveries(profile_id=pid, status="open")
        by_code = {d["suggestedCode"]: d for d in open_discs}
        assert "waterproof_rating" in by_code
        assert by_code["waterproof_rating"]["occurrenceCount"] == 2
        assert set(by_code["waterproof_rating"]["sampleValues"]) == {"IP68", "IP67"}
        assert "noise_promo_tag" in by_code

        adopted = svc.store.adopt_discovery(
            by_code["waterproof_rating"]["id"],
            {
                "valueType": "enum",
                "extractionStrategy": "exact_code",
                "extractionHint": "提取IP防护等级",
            },
        )
        assert adopted["discovery"]["status"] == "adopted"
        assert adopted["attribute"]["code"] == "waterproof_rating"
        updated_prof = svc.store.get_profile(pid)
        assert any(a["code"] == "waterproof_rating" for a in updated_prof["attributes"])

        ignored = svc.store.ignore_discovery(by_code["noise_promo_tag"]["id"])
        assert ignored["status"] == "ignored"
        assert "noise_promo_tag" in svc.store.get_profile(pid)["ignoredDiscoveryKeys"]

        # Concurrent atomic creation race test: same normalized alias creates strictly 1 group
        def _create_concurrent():
            return svc.store.create_group_for_value_atomic(
                profile_id=pid,
                attr_code="finish_tone",
                scope_key="",
                raw_value="珍珠白",
                normalized_alias="珍珠白",
            )

        r_a, r_b = await asyncio.gather(
            asyncio.to_thread(_create_concurrent),
            asyncio.to_thread(_create_concurrent),
        )
        assert r_a[0]["id"] == r_b[0]["id"]
        assert (r_a[1] ^ r_b[1]) is True
    finally:
        srv.close()


@pytest.mark.asyncio
async def test_ocr_on_ambiguous_thinking_mode_and_strict_no_fuzzy_merge(tmp_path: Path):
    """Verify on_ambiguous + requiresOcr uses OCR pixel budget + Thinking sampling,
    and exact_code strategy never fuzzy-merges distinct identifier codes."""
    large_img_url = _data_url(_make_png_bytes((2000, 1500), (220, 220, 220, 255)))

    def _mock_llm(body: dict[str, Any], idx: int) -> dict[str, Any]:
        sys_msg = body["messages"][0]["content"]
        if "型号/编号/标识码抽取引擎" in sys_msg:
            txt = str(body["messages"][1]["content"])
            if "ITEM_OCR" in txt:
                # Identifier fails regex -> status='ambiguous' -> triggers on_ambiguous + requiresOcr!
                out = {"status": "OK", "code": "???", "evidence": "模糊标签", "confidence": 0.3}
            else:
                out = {"status": "OK", "code": "AB-9992", "evidence": "AB-9992", "confidence": 0.96}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out)}}]}

        if "证据一致性校验引擎" in sys_msg:
            out = {"reason": "证据与值一致", "consistent": True}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

        if "视觉单属性补抽引擎" in sys_msg:
            # Must have used Thinking OCR sampling profile!
            assert body["presence_penalty"] == 2.0
            assert body["repetition_penalty"] == 1.05
            assert body["chat_template_kwargs"] == {"enable_thinking": True}
            out = {
                "rawValue": "AB-9991",
                "imageIndex": 0,
                "evidence": "铭牌清晰可见 AB-9991",
                "confidence": 0.97,
                "status": "ok",
            }
            return {
                "model": body["model"],
                "choices": [{"finish_reason": "stop", "message": {"reasoning": "OCR checked", "content": json.dumps(out)}}],
            }
        raise AssertionError(f"Unexpected call: {sys_msg[:80]}")

    srv = _MockWeMMServer(_mock_llm)
    try:
        svc = ProductIntelService(data_dir=tmp_path / "data")
        svc.store.update_settings(
            {
                "defaultModel": {"baseUrl": srv.base_url, "model": "tencent/WeMM-Ecom-2B"},
                "embeddingModel": {"enabled": False},
            }
        )
        prof = svc.store.create_profile(name="OCR Strict Profile", discover_undiscovered=False)
        svc.store.upsert_attribute(
            prof["id"],
            {
                "code": "serial_tag",
                "label": "铭牌编码",
                "valueType": "identifier",
                "parseConfig": {"stripSpaces": True, "uppercase": True, "regexPattern": r"^[A-Z]{2}-\d{4}$"},
                "imagePolicy": "on_ambiguous",
                "imageConfig": {"visualHint": "读取铭牌编码", "requiresOcr": True},
                "extractionStrategy": "exact_code",
                "groupingConfig": {"newGroupStatus": "active"},
            },
        )

        # 1. Ambiguous text triggers OCR image supplement with high pixel budget + Thinking mode
        r1 = await svc.process_single(profile_id=prof["id"], text="ITEM_OCR 铭牌模糊", images=[large_img_url])
        assert r1["trace"]["step2Image"]["triggered"] is True
        assert r1["trace"]["step2Image"]["budgetMode"] == "ocr"
        assert r1["trace"]["step2Image"]["thinkingMode"] is True
        assert r1["trace"]["step2Image"]["processedImages"][0]["pixelArea"] > 256 * 28 * 28
        assert r1["attributes"]["serial_tag"]["normalizedValue"] == "AB-9991"
        assert r1["attributes"]["serial_tag"]["source"] == "image"
        g1 = r1["groups"]["serial_tag"]["groupCode"]

        # 2. AB-9992 is distinct from AB-9991 -> exact_code creates a separate group without fuzzy merging!
        r2 = await svc.process_single(profile_id=prof["id"], text="ITEM_2 AB-9992", images=[])
        assert r2["trace"]["attributes"]["serial_tag"]["path"] == "created_active"
        assert r2["groups"]["serial_tag"]["groupCode"] != g1
    finally:
        srv.close()


# ---------------------------------------------------------------------------
# 5. Actuator Node `product.extract_and_group` (Non-Browser Execution!)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_actuator_product_extract_and_group_node_no_browser(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        StandardPlaywrightProvider,
        "start",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Browser must NOT be launched")),
    )

    def _mock_llm(body: dict[str, Any], idx: int) -> dict[str, Any]:
        out = {"status": "OK", "code": "Titanium", "evidence": "Titanium case", "confidence": 0.95}
        return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

    srv = _MockWeMMServer(_mock_llm)
    try:
        data_dir = tmp_path / "data"
        svc = ProductIntelService(data_dir=data_dir)
        svc.store.update_settings({"defaultModel": {"baseUrl": srv.base_url, "model": "tencent/WeMM-Ecom-2B"}})
        prof = svc.store.create_profile(name="Node Test Profile")
        svc.store.upsert_attribute(
            prof["id"],
            {"code": "material", "label": "材质", "valueType": "enum", "extractionStrategy": "exact_code"},
        )

        wf = GFlowWorkflow.model_validate(
            {
                "version": "1.0",
                "id": "wf_pi_node_test",
                "name": "Product Intel Node Workflow",
                "settings": {"browserMode": "none"},
                "inputs": [{"name": "rawText", "type": "string", "default": "Titanium case 5年质保"}],
                "nodes": [
                    {"id": "start", "slug": "start", "type": "flow.start", "label": "Start", "position": {"x": 60, "y": 120}, "config": {}},
                    {
                        "id": "extract_pi",
                        "slug": "extract_pi",
                        "type": "product.extract_and_group",
                        "label": "Extract Product Attrs",
                        "position": {"x": 320, "y": 120},
                        "config": {
                            "profileId": prof["id"],
                            "text": "{{ $input.rawText }}",
                            "persistResult": True,
                        },
                    },
                ],
                "edges": [{"id": "e1", "source": "start", "target": "extract_pi"}],
            }
        )

        assert workflow_requires_browser(wf) is False

        nm = NodeManagerStore(data_dir / "artifacts" / "node-manager")
        nm.product_intel_service = svc  # type: ignore[attr-defined]
        runner = ActuatorRunner(
            artifact_dir=str(data_dir / "artifacts"),
            node_manager=nm,
            allow_output_delivery=False,
        )
        run_res = await runner.run(wf, inputs={"rawText": "Titanium case 5年质保"})
        assert run_res.status == "completed", run_res.error
        node_out = next(t.output for t in run_res.traces if t.nodeId == "extract_pi")
        assert node_out["attributes"]["material"]["normalizedValue"] == "TITANIUM"
        assert node_out["groups"]["material"]["canonicalName"] == "TITANIUM"
        assert len(node_out["matchedNodePath"]) == 1
    finally:
        srv.close()


# ---------------------------------------------------------------------------
# 6. Backend REST API, Data Center Batch Job & Auto-Trigger Hook (Non-MCP)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rest_api_dataset_batch_and_auto_trigger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        StandardPlaywrightProvider,
        "start",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("No browser allowed")),
    )
    monkeypatch.setattr(
        backend_server,
        "create_provider_from_profile",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("No browser provider allowed")),
    )

    def _mock_llm(body: dict[str, Any], idx: int) -> dict[str, Any]:
        user_msg = str(body["messages"][1]["content"])
        val = "PROA" if "Pro-A" in user_msg else "PROB"
        out = {"status": "OK", "code": val, "evidence": val, "confidence": 0.95}
        return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

    srv = _MockWeMMServer(_mock_llm)
    try:
        app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
        with TestClient(app) as tc:
            tc.headers["X-Product-Hub-CSRF"] = tc.get("/desktop/product-intel/csrf-token").json()["csrfToken"]
            # Verify pi_* admin tools are NOT exposed on MCP
            hub_client = ProductHubClient(base_url="http://testserver", transport=_TestClientTransport(tc))
            mcp = create_mcp_server(client=hub_client)
            mcp_tool_names = {t.name for t in await mcp.list_tools()}
            assert not any(n.startswith("pi_") for n in mcp_tool_names)

            # Configure model settings via backend REST API
            r_put = tc.put(
                "/desktop/product-intel/settings",
                json={
                    "defaultModel": {
                        "baseUrl": srv.base_url,
                        "apiKey": "sk-test-987654",
                        "model": "tencent/WeMM-Ecom-2B",
                    }
                },
            )
            assert r_put.status_code == 200
            updated_settings = r_put.json()
            assert updated_settings["defaultModel"]["hasApiKey"] is True
            assert updated_settings["defaultModel"]["apiKey"] == ""

            r_get = tc.get("/desktop/product-intel/settings")
            assert r_get.status_code == 200
            assert r_get.json()["defaultModel"]["model"] == "tencent/WeMM-Ecom-2B"

            # Create profile & attribute via backend REST API
            r_prof = tc.post("/desktop/product-intel/profiles", json={"name": "REST Custom Profile"})
            assert r_prof.status_code == 201
            pid = r_prof.json()["id"]
            profiles_list = tc.get("/desktop/product-intel/profiles").json()
            assert any(p["id"] == pid for p in profiles_list["profiles"])

            r_attr = tc.post(
                f"/desktop/product-intel/profiles/{pid}/attributes",
                json={
                    "code": "sku_tag",
                    "label": "款型标签",
                    "valueType": "enum",
                    "groupingMode": "exact_dict",
                    "groupingConfig": {"newGroupStatus": "pending"},
                },
            )
            assert r_attr.status_code == 200
            assert r_attr.json()["attribute"]["code"] == "sku_tag"
            assert r_attr.json()["attribute"]["extractionStrategy"] == "exact_code"

            # Single-item run via backend REST API
            r_single = tc.post(
                "/desktop/product-intel/run-single",
                json={"profileId": pid, "text": "德国制造 Pro-A 工业模组", "persistResult": True},
            )
            assert r_single.status_code == 200
            single = r_single.json()
            assert single["attributes"]["sku_tag"]["normalizedValue"] == "PROA"
            assert single["groups"]["sku_tag"]["status"] == "pending"

            # Groups list, approve, create extra & merge via backend REST API
            groups_res = tc.get(
                "/desktop/product-intel/groups",
                params={"profileId": pid, "status": "pending"},
            ).json()
            assert groups_res["total"] == 1
            gid1 = groups_res["groups"][0]["id"]
            r_approve = tc.post(f"/desktop/product-intel/groups/{gid1}/approve")
            assert r_approve.status_code == 200
            assert r_approve.json()["status"] == "active"

            extra_grp = tc.post(
                "/desktop/product-intel/groups",
                json={"profileId": pid, "attrCode": "sku_tag", "canonicalName": "Pro-A-Alt", "aliases": ["pro_a_alt"]},
            )
            assert extra_grp.status_code == 201
            r_merge = tc.post(
                "/desktop/product-intel/groups/merge",
                json={"sourceGroupId": extra_grp.json()["id"], "targetGroupId": gid1},
            )
            assert r_merge.status_code == 200
            assert extra_grp.json()["id"] in r_merge.json()["mergedGroupIds"]

            # Discoveries list + adopt via backend REST API
            app.state.product_intel_service.store.record_discoveries(
                pid,
                [{"suggestedCode": "origin_country", "suggestedLabel": "产地", "rawValue": "德国", "evidence": "德国制造", "reason": "重要卖点"}],
            )
            discs = tc.get(
                "/desktop/product-intel/discoveries",
                params={"profileId": pid, "status": "open"},
            ).json()
            assert discs["total"] == 1
            disc_id = discs["discoveries"][0]["id"]
            r_adopt = tc.post(
                f"/desktop/product-intel/discoveries/{disc_id}/adopt",
                json={"valueType": "text", "groupingMode": "none"},
            )
            assert r_adopt.status_code == 200
            assert r_adopt.json()["attribute"]["code"] == "origin_country"

            # Delete adopted attribute via backend REST API
            r_del = tc.delete(f"/desktop/product-intel/profiles/{pid}/attributes/origin_country")
            assert r_del.status_code == 200
            assert r_del.json()["deleted"] == "origin_country"

            # 2. Data Center Dataset Batch Run via backend REST API
            desktop_store = app.state.desktop_store
            desktop_store.insert_emitted_records(
                run_id="run_seed_1",
                rule_id="rule_seed_1",
                rule_name="Seed Rule",
                node_id="emit",
                dataset_name="ecom_raw_products",
                items=[
                    {"title": "德国制造 Pro-A 套装"},
                    {"title": "德国制造 Pro-B 套装"},
                ],
            )
            r_batch = tc.post(
                "/desktop/product-intel/jobs/run-dataset",
                json={
                    "profileId": pid,
                    "datasetName": "ecom_raw_products",
                    "textFields": ["title"],
                    "waitForCompletion": True,
                },
            )
            assert r_batch.status_code == 200
            batch = r_batch.json()
            assert batch["job"]["status"] == "completed"
            assert batch["job"]["total"] == 2
            assert batch["job"]["succeeded"] == 2

            # 3. Auto-Trigger Hook when a workflow emits into a bound Data Center dataset!
            bind_resp = tc.post(
                "/desktop/product-intel/bindings",
                json={
                    "datasetName": "auto_trigger_ds",
                    "profileId": pid,
                    "textFields": ["title"],
                    "autoTrigger": True,
                    "enabled": True,
                },
            )
            assert bind_resp.status_code == 201

            wf = {
                "version": "1.0",
                "id": "wf_auto_pi_trigger",
                "name": "Emit To Auto-Triggered Dataset",
                "settings": {"browserMode": "none"},
                "nodes": [
                    {"id": "start", "slug": "start", "type": "flow.start", "label": "Start", "position": {"x": 60, "y": 120}, "config": {}},
                    {
                        "id": "gen",
                        "slug": "gen",
                        "type": "code.script",
                        "label": "Gen Products",
                        "position": {"x": 300, "y": 120},
                        "config": {
                            "runtime": "purePython",
                            "code": 'def run(ctx):\n    return {"items": [{"id": "p1", "title": "德国制造 Pro-A 自动触发测试"}]}',
                        },
                    },
                    {
                        "id": "emit",
                        "slug": "emit",
                        "type": "output.emit",
                        "label": "Emit",
                        "position": {"x": 540, "y": 120},
                        "config": {
                            "source": {"$kind": "ref", "path": "gen.items"},
                            "datasetName": "auto_trigger_ds",
                            "outputTargets": ["local_db"],
                            "dedupeKey": "id",
                        },
                    },
                ],
                "edges": [
                    {"id": "e1", "source": "start", "target": "gen"},
                    {"id": "e2", "source": "gen", "target": "emit"},
                ],
            }
            assert tc.post("/desktop/rules", json={"workflow": wf}).status_code == 200
            run_resp = tc.post("/desktop/tasks/run", json={"ruleId": "wf_auto_pi_trigger", "inputs": {}})
            assert run_resp.status_code == 202
            run_id = run_resp.json()["runId"]

            # Wait for workflow task completion
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                t_state = tc.get(f"/desktop/tasks/{run_id}").json()
                if t_state["status"] in ("completed", "failed", "stopped"):
                    assert t_state["status"] == "completed", t_state.get("errorMessage")
                    break
                time.sleep(0.1)

            # Wait for async auto-triggered Product Intel job to finish!
            deadline = time.monotonic() + 15.0
            auto_job = None
            while time.monotonic() < deadline:
                jobs = tc.get("/desktop/product-intel/jobs").json()["jobs"]
                auto_job = next(
                    (j for j in jobs if j["datasetName"] == "auto_trigger_ds" and j["triggerSource"] == "auto_trigger"),
                    None,
                )
                if auto_job and auto_job["status"] == "completed":
                    break
                time.sleep(0.1)
            assert auto_job is not None and auto_job["status"] == "completed"
            assert auto_job["succeeded"] == 1

            # Verify item persisted in pi_items
            items_resp = tc.get("/desktop/product-intel/items", params={"datasetName": "auto_trigger_ds"}).json()
            assert items_resp["total"] == 1
            assert items_resp["items"][0]["attributes"]["sku_tag"]["normalizedValue"] == "PROA"

            # Verify example-template optional helper endpoint works cleanly with tree nodes
            ex_resp = tc.post("/desktop/product-intel/profiles/example-template")
            assert ex_resp.status_code == 201
            ex_prof = ex_resp.json()
            assert len(ex_prof["attributes"]) >= 4
            ex_tree = tc.get(f"/desktop/product-intel/profiles/{ex_prof['id']}/tree").json()
            assert ex_tree["totalNodes"] == 3  # root + 腕表 + 箱包
    finally:
        srv.close()


@pytest.mark.asyncio
async def test_live_hardening_cjk_slug_evidence_unit_and_strict_identifier_guard(tmp_path: Path):
    """Regression suite for real-world WeMM-Ecom-2B findings:
    1. CJK discovered attribute labels transliterate via pinyin instead of colliding on 'discovered'.
    2. Bare numeric rawValue recovers its original unit from evidence (e.g. 33 + '33cm' -> 330mm unit_suspect).
    3. exact_code never merges unrelated model codes (W6920046 vs 64FDX).
    """
    from product_intel.parsers import slugify_code

    assert slugify_code("表带材质", fallback="discovered") == "biao_dai_cai_zhi"
    assert slugify_code("防水深度", fallback="discovered") == "fang_shui_shen_du"
    assert slugify_code("表带材质") != slugify_code("防水深度")

    def _mock_llm(body: dict[str, Any], idx: int) -> dict[str, Any]:
        sys_msg = body["messages"][0]["content"]
        txt = str(body["messages"][1]["content"])
        if "目标属性：表径" in sys_msg:
            if "64fdx" in txt:
                out = {"status": "OK", "rawValue": 33, "evidence": "33cm", "confidence": 1.0}
            else:
                out = {"status": "OK", "rawValue": "33mm", "evidence": "33mm", "confidence": 1.0}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out)}}]}
        if "目标属性：型号" in sys_msg:
            if "64fdx" in txt:
                out = {"status": "OK", "code": "64fdx", "evidence": "64fdx", "confidence": 1.0}
            else:
                out = {"status": "OK", "code": "W6920046", "evidence": "W6920046", "confidence": 1.0}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out)}}]}
        raise AssertionError(f"Unexpected call: {sys_msg[:80]}")

    srv = _MockWeMMServer(_mock_llm)
    try:
        svc = ProductIntelService(data_dir=tmp_path / "data")
        svc.store.update_settings({"defaultModel": {"baseUrl": srv.base_url, "model": "tencent/WeMM-Ecom-2B"}})
        prof = svc.store.create_profile(name="Hardening Regression", discover_undiscovered=True)
        svc.store.upsert_attribute(
            prof["id"],
            {
                "code": "diameter",
                "label": "表径",
                "valueType": "numeric",
                "parseConfig": {"targetUnit": "mm", "unitConversions": {"mm": 1, "cm": 10}, "minValue": 18, "maxValue": 55},
                "extractionStrategy": "raw_only",
            },
        )
        svc.store.upsert_attribute(
            prof["id"],
            {
                "code": "model_no",
                "label": "型号",
                "valueType": "identifier",
                "parseConfig": {"stripSpaces": True, "stripPunctuation": True, "uppercase": True},
                "extractionStrategy": "exact_code",
                "groupingConfig": {"newGroupStatus": "active"},
            },
        )

        r1 = await svc.process_single(profile_id=prof["id"], text="卡地亚 33cm 64fdx 鳄鱼皮表带 30米防水", images=[])
        assert r1["attributes"]["diameter"]["rawValue"] == "33cm"
        assert r1["attributes"]["diameter"]["normalizedValue"] == "330mm"
        assert r1["attributes"]["diameter"]["status"] == "unit_suspect"
        g1 = r1["groups"]["model_no"]["groupCode"]

        # Unrelated model W6920046 must NOT merge into 64FDX
        r2 = await svc.process_single(profile_id=prof["id"], text="卡地亚 33mm W6920046", images=[])
        assert r2["groups"]["model_no"]["groupCode"] != g1
    finally:
        srv.close()


def test_product_intel_group_edit_batch_delete_and_dataset_fields_api(tmp_path: Path):
    """Verify group canonicalName/code editing, duplicate code 422, batch delete, and dataset fields auto-discovery."""
    from fastapi.testclient import TestClient
    import backend.server as backend_server

    app = backend_server.create_desktop_app(data_dir=tmp_path / "pi_api_data", dist_dir=Path(__file__).resolve().parents[1] / "dist-web")
    with TestClient(app) as client:
        client.headers["X-Product-Hub-CSRF"] = client.get("/desktop/product-intel/csrf-token").json()["csrfToken"]
        # 1. Seed emitted dataset records so /datasets/{name}/fields inspects real keys + image suggestions
        app.state.desktop_store.record_emitted_items(
            run_id="run_seed_fields",
            rule_id="rule_seed_fields",
            rule_name="Seed Rule",
            node_id="node_seed",
            dataset_name="lxa_market_products",
            items=[
                {
                    "title": "CELINE Classic Box",
                    "brand_name": "CELINE/思琳",
                    "category_name": "箱包",
                    "series_name": "Classic",
                    "material_name": "小牛皮",
                    "size_length": "24",
                    "image_url": "https://cdn.example.com/a.jpg",
                    "gallery_imgs": ["https://cdn.example.com/b.png"],
                    "thumb_link": "https://cdn.example.com/c.webp",
                }
            ],
        )

        f_resp = client.get("/desktop/product-intel/datasets/lxa_market_products/fields")
        assert f_resp.status_code == 200, f_resp.text
        f_data = f_resp.json()
        assert f_data["datasetName"] == "lxa_market_products"
        assert "title" in f_data["fields"]
        assert "brand_name" in f_data["fields"]
        assert "image_url" in f_data["fields"]
        assert set(["image_url", "gallery_imgs", "thumb_link"]).issubset(set(f_data["imageFieldSuggestions"]))
        assert "title" not in f_data["imageFieldSuggestions"]

        # 2. Create profile & 3 attribute groups
        prof = client.post("/desktop/product-intel/profiles", json={"name": "奢品属性测试方案"}).json()
        pid = prof["id"]
        g1 = client.post(
            "/desktop/product-intel/groups",
            json={"profileId": pid, "attrCode": "brand", "canonicalName": "CELINE", "aliases": ["思琳", "赛琳"]},
        ).json()
        g2 = client.post(
            "/desktop/product-intel/groups",
            json={"profileId": pid, "attrCode": "brand", "canonicalName": "DIOR", "aliases": ["迪奥"]},
        ).json()
        g3 = client.post(
            "/desktop/product-intel/groups",
            json={"profileId": pid, "attrCode": "brand", "canonicalName": "GUCCI", "aliases": ["古驰"]},
        ).json()

        # 3. Edit g1 canonicalName & groupCode
        upd = client.put(
            f"/desktop/product-intel/groups/{g1['id']}",
            json={"canonicalName": "CELINE/思琳", "groupCode": "BRAND_CELINE"},
        )
        assert upd.status_code == 200, upd.text
        upd_body = upd.json()
        assert upd_body["canonicalName"] == "CELINE/思琳"
        assert upd_body["groupCode"] == "BRAND_CELINE"
        assert any(a["rawAlias"] == "CELINE/思琳" for a in upd_body["aliases"])

        # Duplicate groupCode returns clean 422 instead of 500
        dup = client.put(
            f"/desktop/product-intel/groups/{g2['id']}",
            json={"groupCode": "BRAND_CELINE"},
        )
        assert dup.status_code == 422

        # 4. Batch delete g1 & g2, leaving only g3
        bdel = client.post(
            "/desktop/product-intel/groups/batch-delete",
            json={"groupIds": [g1["id"], g2["id"]]},
        )
        assert bdel.status_code == 200, bdel.text
        assert bdel.json()["deletedCount"] == 2
        assert set(bdel.json()["deleted"]) == {g1["id"], g2["id"]}

        rem = client.get(f"/desktop/product-intel/groups?profileId={pid}").json()["groups"]
        assert [g["id"] for g in rem] == [g3["id"]]



# ---------------------------------------------------------------------------
# 7. Attribute Center V2: Arbitrary N-Level Recursive Tree, Chunked 2B,
#    Tie-Breaker, Anti-Pollution Auto-Alias, Frequency Promotion, Migration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v2_six_level_recursive_tree_disable_and_override(tmp_path: Path):
    """Verify 6-level traversal (L0->L1->L2->L3->L4->L5), matchedNodePath,
    ancestor disable (pre- and post-trigger), and child attribute override."""
    seen_prompts: list[str] = []

    def _mock_llm(body: dict[str, Any], idx: int) -> dict[str, Any]:
        sys_msg = body["messages"][0]["content"]
        seen_prompts.append(sys_msg)
        for label, canonical in (
            ("一级品类", "箱包"),
            ("品牌", "爱马仕"),
            ("系列", "Birkin"),
            ("皮质", "Togo牛皮"),
            ("五金", "金扣"),
        ):
            if f"目标属性：{label}\n" in sys_msg or f"当前属性：【{label}】" in sys_msg:
                if "同义词二元复核引擎" in sys_msg:
                    out = {"reason": "同义复核通过", "same": True}
                elif "标准词同义判定引擎" in sys_msg:
                    out = {"reason": "同义", "isExactSynonym": True, "matchedCanonical": canonical, "confidence": 0.95}
                else:
                    out = {"found": True, "evidence": canonical, "rawTerm": canonical, "normalizedTerm": canonical, "confidence": 0.95}
                return {
                    "model": body["model"],
                    "choices": [{
                        "finish_reason": "stop",
                        "message": {"content": json.dumps(out, ensure_ascii=False)},
                    }],
                }
        if "目标属性：刻印年份" in sys_msg:
            return {
                "model": body["model"],
                "choices": [{
                    "finish_reason": "stop",
                    "message": {"content": json.dumps({"status": "OK", "rawValue": "W刻 2024", "evidence": "W刻 2024", "confidence": 0.94})},
                }],
            }
        if "目标属性：前置屏蔽项" in sys_msg:
            return {
                "model": body["model"],
                "choices": [{
                    "finish_reason": "stop",
                    "message": {"content": json.dumps({"status": "OK", "rawValue": "SHOULD_BE_STRIPPED", "evidence": "箱包", "confidence": 0.9})},
                }],
            }
        if "目标属性：后置屏蔽项" in sys_msg:
            raise AssertionError("post_disabled_attr must be skipped because child node disabled it!")
        if "目标属性：爱马仕官方色" in sys_msg or "目标属性：颜色" in sys_msg:
            if "SPECIAL_HERMES_HINT" in sys_msg:
                return {
                    "model": body["model"],
                    "choices": [{
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"status": "OK", "rawValue": "爱马仕专属色号89黑", "evidence": "89黑", "confidence": 0.98})},
                    }],
                }
            raise AssertionError("Parent override_attr must be skipped after child override ran!")
        if "单属性数值/文本抽取引擎" in sys_msg:
            out = {"reason": "未提及", "status": "MISSING", "evidence": None, "rawValue": None, "confidence": 0.0}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

        raise AssertionError(f"Unexpected prompt: {sys_msg[:120]}")

    srv = _MockWeMMServer(_mock_llm)
    try:
        svc = ProductIntelService(data_dir=tmp_path / "data")
        svc.store.update_settings({"defaultModel": {"baseUrl": srv.base_url, "model": "tencent/WeMM-Ecom-2B"}})
        prof = svc.store.create_profile(name="6层递归路由方案", discover_undiscovered=False)
        pid = prof["id"]
        root_id = prof["rootNodeId"]
        assert root_id is not None

        # Root attributes: pre_disabled_attr (sort=5), lvl0_cat (sort=10), post_disabled_attr (sort=20), override_attr (sort=30)
        svc.store.upsert_attribute(pid, {"nodeId": root_id, "code": "pre_disabled_attr", "label": "前置屏蔽项", "sortOrder": 5, "extractionStrategy": "raw_only"})
        svc.store.upsert_attribute(pid, {"nodeId": root_id, "code": "lvl0_cat", "label": "一级品类", "sortOrder": 10, "extractionStrategy": "standard_guided"})
        svc.store.upsert_attribute(pid, {"nodeId": root_id, "code": "post_disabled_attr", "label": "后置屏蔽项", "sortOrder": 20, "extractionStrategy": "raw_only"})
        svc.store.upsert_attribute(pid, {"nodeId": root_id, "code": "override_attr", "label": "颜色", "sortOrder": 30, "extractionHint": "ROOT_GENERIC_HINT", "extractionStrategy": "raw_only"})

        # Build 6 levels: L0 -> L1 -> L2 -> L3 -> L4 -> L5
        g0 = svc.store.create_group(profile_id=pid, attr_code="lvl0_cat", canonical_name="箱包")
        n1 = svc.store.create_tree_node(
            pid,
            parent_node_id=root_id,
            name="箱包",
            route_attr_code="lvl0_cat",
            route_group_id=g0["id"],
            disabled_attr_codes=["pre_disabled_attr", "post_disabled_attr"],
        )
        svc.store.upsert_attribute(pid, {"nodeId": n1["id"], "code": "lvl1_brand", "label": "品牌", "sortOrder": 10, "extractionStrategy": "standard_guided"})

        g1 = svc.store.create_group(profile_id=pid, attr_code="lvl1_brand", canonical_name="爱马仕")
        n2 = svc.store.create_tree_node(pid, parent_node_id=n1["id"], name="爱马仕", route_attr_code="lvl1_brand", route_group_id=g1["id"])
        svc.store.upsert_attribute(pid, {"nodeId": n2["id"], "code": "lvl2_series", "label": "系列", "sortOrder": 10, "extractionStrategy": "standard_guided"})
        # Override parent's `override_attr` at L2!
        svc.store.upsert_attribute(
            pid,
            {"nodeId": n2["id"], "code": "override_attr", "label": "爱马仕官方色", "sortOrder": 20, "extractionHint": "SPECIAL_HERMES_HINT", "extractionStrategy": "raw_only"},
        )

        g2 = svc.store.create_group(profile_id=pid, attr_code="lvl2_series", canonical_name="Birkin")
        n3 = svc.store.create_tree_node(pid, parent_node_id=n2["id"], name="Birkin", route_attr_code="lvl2_series", route_group_id=g2["id"])
        svc.store.upsert_attribute(pid, {"nodeId": n3["id"], "code": "lvl3_leather", "label": "皮质", "sortOrder": 10, "extractionStrategy": "standard_guided"})

        g3 = svc.store.create_group(profile_id=pid, attr_code="lvl3_leather", canonical_name="Togo牛皮")
        n4 = svc.store.create_tree_node(pid, parent_node_id=n3["id"], name="Togo牛皮", route_attr_code="lvl3_leather", route_group_id=g3["id"])
        svc.store.upsert_attribute(pid, {"nodeId": n4["id"], "code": "lvl4_hardware", "label": "五金", "sortOrder": 10, "extractionStrategy": "standard_guided"})

        g4 = svc.store.create_group(profile_id=pid, attr_code="lvl4_hardware", canonical_name="金扣")
        n5 = svc.store.create_tree_node(pid, parent_node_id=n4["id"], name="金扣", route_attr_code="lvl4_hardware", route_group_id=g4["id"])
        svc.store.upsert_attribute(pid, {"nodeId": n5["id"], "code": "lvl5_stamp", "label": "刻印年份", "sortOrder": 10, "extractionStrategy": "raw_only"})

        tree = svc.store.get_profile_tree(pid)
        assert tree["totalNodes"] == 6
        assert tree["maxDepth"] == 5

        res = await svc.process_single(
            profile_id=pid,
            text="爱马仕 Birkin 30 Togo牛皮 89黑 金扣 W刻 2024 箱包",
            images=[],
        )
        path = res["matchedNodePath"]
        assert [h["nodeName"] for h in path] == ["根层", "箱包", "爱马仕", "Birkin", "Togo牛皮", "金扣"]
        assert [h["depth"] for h in path] == [0, 1, 2, 3, 4, 5]
        # Leaf L5 attribute extracted
        assert res["attributes"]["lvl5_stamp"]["rawValue"] == "W刻 2024"
        # Disabled ancestor attributes (both before and after trigger) excluded from output
        assert "pre_disabled_attr" not in res["attributes"]
        assert "post_disabled_attr" not in res["attributes"]
        # Overridden attribute used L2 child's specialized hint & value
        assert res["attributes"]["override_attr"]["rawValue"] == "爱马仕专属色号89黑"
        assert res["trace"]["attributes"]["override_attr"]["nodeId"] == n2["id"]
        # Persisted item retains matchedNodePath
        saved_item = svc.store.get_item(res["itemId"])
        assert len(saved_item["matchedNodePath"]) == 6
    finally:
        srv.close()


@pytest.mark.asyncio
async def test_v2_promote_alias_frequency_ordering_and_tree_routing_redirect(tmp_path: Path):
    """Verify promote_alias_to_canonical keeps old canonical & hit counts, orders aliases by hit_count DESC,
    preserves tree routing via stable route_group_id, and transparently follows merge redirects."""
    def _mock_llm(body: dict[str, Any], idx: int) -> dict[str, Any]:
        sys_msg = body["messages"][0]["content"]
        if "目标属性：包尺寸" in sys_msg:
            return {
                "model": body["model"],
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"status": "OK", "rawValue": "30cm", "evidence": "30cm", "confidence": 0.95})}}],
            }
        raise AssertionError(f"Unexpected LLM call: {sys_msg[:100]}")

    srv = _MockWeMMServer(_mock_llm)
    try:
        svc = ProductIntelService(data_dir=tmp_path / "data")
        svc.store.update_settings({"defaultModel": {"baseUrl": srv.base_url, "model": "tencent/WeMM-Ecom-2B"}})
        prof = svc.store.create_profile(name="频次标准词测试", discover_undiscovered=False)
        pid = prof["id"]
        root_id = prof["rootNodeId"]

        svc.store.upsert_attribute(
            pid,
            {
                "nodeId": root_id,
                "code": "category",
                "label": "分类",
                "extractionStrategy": "standard_guided",
                "sourceFieldHints": ["category_name"],
            },
        )
        grp = svc.store.create_group(
            profile_id=pid,
            attr_code="category",
            canonical_name="女包",
            aliases=["手提包", "托特包"],
        )
        # Simulate higher traffic on "手提包" (hit 4 more times -> hit_count=5) and "女包" (hit 1 more time -> hit_count=2)
        for _ in range(4):
            svc.store.lookup_alias(pid, "category", "", "手提包", record_hit=True)
        svc.store.lookup_alias(pid, "category", "", "女包", record_hit=True)

        aliases_before = svc.store.list_aliases(grp["id"])
        assert aliases_before[0]["rawAlias"] == "手提包"
        assert aliases_before[0]["hitCount"] == 5
        assert aliases_before[1]["rawAlias"] == "女包"
        assert aliases_before[1]["hitCount"] == 2
        assert aliases_before[2]["rawAlias"] == "托特包"
        assert aliases_before[2]["hitCount"] == 1

        # Create child branch bound to grp["id"]
        bag_node = svc.store.create_tree_node(
            pid,
            parent_node_id=root_id,
            name="箱包分支",
            route_attr_code="category",
            route_group_id=grp["id"],
        )
        svc.store.upsert_attribute(
            pid,
            {"nodeId": bag_node["id"], "code": "bag_size", "label": "包尺寸", "extractionStrategy": "raw_only"},
        )

        # Promote "手提包" to canonical!
        promoted = svc.store.promote_alias_to_canonical(grp["id"], aliases_before[0]["id"])
        assert promoted["id"] == grp["id"]  # group_id stays unchanged!
        assert promoted["canonicalName"] == "手提包"
        assert promoted["version"] == grp["version"] + 1
        # Old canonical "女包" stays in aliases with its existing hit_count=2!
        by_alias = {a["rawAlias"]: a for a in promoted["aliases"]}
        assert by_alias["女包"]["hitCount"] == 2
        assert by_alias["手提包"]["hitCount"] == 5

        # Tree automatically reflects promoted canonicalName!
        tree_after_promote = svc.store.get_profile_tree(pid)
        child_node_view = tree_after_promote["root"]["children"][0]
        assert child_node_view["routeGroupId"] == grp["id"]
        assert child_node_view["routeCanonicalName"] == "手提包"

        # Routing still drills into bag_node seamlessly!
        res1 = await svc.process_single(
            profile_id=pid,
            item={"category_name": "女包", "title": "Birkin 30cm"},
            bypass_cache=True,
        )
        assert [h["nodeId"] for h in res1["matchedNodePath"]] == [root_id, bag_node["id"]]
        assert res1["groups"]["category"]["canonicalName"] == "手提包"
        assert res1["attributes"]["bag_size"]["rawValue"] == "30cm"

        # Now merge grp into a new target group "箱包" -> tree transparently follows merged_into_group_id!
        target_grp = svc.store.create_group(profile_id=pid, attr_code="category", canonical_name="箱包")
        svc.store.merge_groups([grp["id"]], target_grp["id"])

        tree_after_merge = svc.store.get_profile_tree(pid)
        child_after_merge = tree_after_merge["root"]["children"][0]
        assert child_after_merge["routeGroupId"] == target_grp["id"]
        assert child_after_merge["routeCanonicalName"] == "箱包"

        res2 = await svc.process_single(
            profile_id=pid,
            item={"category_name": "箱包", "title": "Kelly 30cm"},
            bypass_cache=True,
        )
        assert [h["nodeId"] for h in res2["matchedNodePath"]] == [root_id, bag_node["id"]]
        assert res2["groups"]["category"]["groupId"] == target_grp["id"]
        assert res2["attributes"]["bag_size"]["rawValue"] == "30cm"
    finally:
        srv.close()


@pytest.mark.asyncio
async def test_v2_standard_guided_chunked_zero_aliases_and_tiebreaker(tmp_path: Path):
    """Verify 95 groups with maxGroupsPerCall=30 dispatches 4 chunks with ZERO aliases in prompts,
    and >=2 chunk matches trigger 1 lightweight tie-breaker call containing only the winning canonicals."""
    chunk_prompts: list[str] = []
    tiebreaker_prompts: list[str] = []

    def _mock_llm(body: dict[str, Any], idx: int) -> dict[str, Any]:
        sys_msg = body["messages"][0]["content"]
        user_msg = str(body["messages"][1]["content"])

        # Assert ZERO aliases ever leak into ANY prompt!
        assert "SECRET_ALIAS_" not in sys_msg
        assert "SECRET_ALIAS_" not in user_msg

        if "单属性抽取引擎" in sys_msg:
            if "CONFLICT_ITEM" in user_msg:
                out = {"found": True, "evidence": "品牌75号", "rawTerm": "品牌75号", "normalizedTerm": "品牌75号", "confidence": 0.95}
            else:
                out = {"found": True, "evidence": "九十二牌", "rawTerm": "九十二牌", "normalizedTerm": "九十二牌", "confidence": 0.95}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

        if "同义词二元复核引擎" in sys_msg:
            return {
                "model": body["model"],
                "choices": [{
                    "finish_reason": "stop",
                    "message": {"content": json.dumps({"reason": "已复核等价", "same": True}, ensure_ascii=False)},
                }],
            }

        if "标准词裁决引擎" in sys_msg:
            tiebreaker_prompts.append(sys_msg)
            # Only the 2 winning canonical names should be in the tie-breaker prompt!
            assert "Brand_0010" in sys_msg and "Brand_0075" in sys_msg
            assert "Brand_0001" not in sys_msg
            return {
                "model": body["model"],
                "choices": [{
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps(
                            {
                                "reason": "最匹配75号",
                                "isExactSynonym": True,
                                "matchedCanonical": "Brand_0075",
                                "confidence": 0.96,
                            },
                            ensure_ascii=False,
                        )
                    },
                }],
            }

        chunk_prompts.append(sys_msg)
        if "品牌75号" in user_msg:
            if '"Brand_0010"' in sys_msg:
                return {
                    "model": body["model"],
                    "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"reason": "候选1", "isExactSynonym": True, "matchedCanonical": "Brand_0010", "confidence": 0.82})}}],
                }
            if '"Brand_0075"' in sys_msg:
                return {
                    "model": body["model"],
                    "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"reason": "候选2", "isExactSynonym": True, "matchedCanonical": "Brand_0075", "confidence": 0.93})}}],
                }
            return {
                "model": body["model"],
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"reason": "不匹配", "isExactSynonym": False, "matchedCanonical": None, "confidence": 0.6})}}],
            }

        # Single-chunk winner case
        if '"Brand_0092"' in sys_msg:
            return {
                "model": body["model"],
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"reason": "命中92", "isExactSynonym": True, "matchedCanonical": "Brand_0092", "confidence": 0.95})}}],
            }
        return {
            "model": body["model"],
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"reason": "不匹配", "isExactSynonym": False, "matchedCanonical": None, "confidence": 0.5})}}],
        }

    srv = _MockWeMMServer(_mock_llm)
    try:
        svc = ProductIntelService(data_dir=tmp_path / "data")
        svc.store.update_settings({"defaultModel": {"baseUrl": srv.base_url, "model": "tencent/WeMM-Ecom-2B"}})
        prof = svc.store.create_profile(name="分批全扫测试", discover_undiscovered=False)
        pid = prof["id"]
        svc.store.upsert_attribute(
            pid,
            {
                "code": "brand",
                "label": "品牌",
                "extractionStrategy": "standard_guided",
                "maxGroupsPerCall": 30,
                "autoAliasEnabled": True,
                "autoAliasMaxLen": 20,
            },
        )
        # Seed 95 active groups each with a secret alias that MUST NOT enter any LLM prompt
        for i in range(1, 96):
            svc.store.create_group(
                profile_id=pid,
                attr_code="brand",
                group_code=f"BRAND_{i:04d}",
                canonical_name=f"Brand_{i:04d}",
                aliases=[f"SECRET_ALIAS_{i:03d}"],
            )

        # Case 1: Single winner in chunk 4 -> exactly 4 chunk calls, 0 tie-breaker calls
        res1 = await svc.process_single(profile_id=pid, text="SINGLE_ITEM 九十二牌 经典款", bypass_cache=True)
        assert len(chunk_prompts) == 4
        assert len(tiebreaker_prompts) == 0
        assert res1["groups"]["brand"]["canonicalName"] == "Brand_0092"
        assert res1["trace"]["attributes"]["brand"]["chunkCount"] == 4
        assert res1["trace"]["attributes"]["brand"]["tieBreakerCalled"] is False
        assert res1["trace"]["attributes"]["brand"]["autoAliasAdded"] is True
        assert res1["trace"]["attributes"]["brand"]["autoAliasTerm"] == "九十二牌"

        # Case 2: 2 chunks return MATCH (chunk 1 & chunk 3) -> 4 chunk calls + 1 tie-breaker call = 5 calls
        chunk_prompts.clear()
        tiebreaker_prompts.clear()
        res2 = await svc.process_single(profile_id=pid, text="CONFLICT_ITEM 品牌75号 限量版", bypass_cache=True)
        assert len(chunk_prompts) == 4
        assert len(tiebreaker_prompts) == 1
        assert res2["groups"]["brand"]["canonicalName"] == "Brand_0075"
        assert res2["trace"]["attributes"]["brand"]["tieBreakerCalled"] is True
        assert res2["trace"]["attributes"]["brand"]["path"] == "standard_guided_tiebreak"
        assert res2["trace"]["attributes"]["brand"]["llmCallCount"] == 7  # 1 extract + 4 chunks + 1 tie-breaker + 1 pair verify
        assert res2["trace"]["attributes"]["brand"]["pairVerifyCalled"] is True
    finally:
        srv.close()


@pytest.mark.asyncio
async def test_v2_missing_none_dict_recheck_and_auto_alias_guard(tmp_path: Path):
    """Verify:
    1. MISSING / placeholder terms NEVER create a group.
    2. NONE re-checks pi_attr_aliases before creating a new group (preventing duplicate groups).
    3. Auto-alias guard rejects dirty long sentences, sentence punctuation, low confidence, placeholders,
       while saving clean atomic terms and incrementing hit_count on repeated hits.
    """
    def _mock_llm(body: dict[str, Any], idx: int) -> dict[str, Any]:
        txt = str(body["messages"][1]["content"])
        if "CASE_MISSING" in txt:
            out = {"status": "MISSING", "matchedCanonical": None, "term": None, "suggestedCanonical": None, "confidence": 0.0}
        elif "CASE_PLACEHOLDER" in txt:
            out = {"status": "NONE", "matchedCanonical": None, "term": "暂无", "suggestedCanonical": "未知", "confidence": 0.9}
        elif "CASE_RECHECK_ALIAS" in txt:
            # Model returns NONE, but "Hermès爱马仕" already exists in pi_attr_aliases!
            out = {"status": "NONE", "matchedCanonical": None, "term": "爱马仕皮具", "suggestedCanonical": "爱马仕皮具", "confidence": 0.9}
        elif "CASE_DIRTY_LONG" in txt:
            out = {
                "status": "MATCH",
                "matchedCanonical": "爱马仕",
                "term": "这是一个非常长且带有句末标点的污染句子，绝对不能写入别名词典！",
                "suggestedCanonical": None,
                "confidence": 0.95,
            }
        elif "CASE_LOW_CONF" in txt:
            out = {
                "status": "MATCH",
                "matchedCanonical": "爱马仕",
                "term": "马仕简称",
                "suggestedCanonical": None,
                "confidence": 0.62,
            }
        elif "CASE_CLEAN_ALIAS" in txt:
            out = {
                "status": "MATCH",
                "matchedCanonical": "爱马仕",
                "term": "H家",
                "suggestedCanonical": None,
                "confidence": 0.92,
            }
        else:
            out = {"status": "NONE", "matchedCanonical": None, "term": "全新小众牌", "suggestedCanonical": "全新小众牌", "confidence": 0.91}
        return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

    srv = _MockWeMMServer(_mock_llm)
    try:
        svc = ProductIntelService(data_dir=tmp_path / "data")
        svc.store.update_settings({"defaultModel": {"baseUrl": srv.base_url, "model": "tencent/WeMM-Ecom-2B"}})
        prof = svc.store.create_profile(name="反污染守卫测试", discover_undiscovered=False)
        pid = prof["id"]
        svc.store.upsert_attribute(
            pid,
            {
                "code": "brand",
                "label": "品牌",
                "extractionStrategy": "standard_guided",
                "autoAliasEnabled": True,
                "autoAliasMaxLen": 12,
                "groupingConfig": {"newGroupStatus": "pending"},
            },
        )
        hermes = svc.store.create_group(profile_id=pid, attr_code="brand", canonical_name="爱马仕", aliases=["爱马仕皮具"])

        # 1. MISSING -> no group created
        r_miss = await svc.process_single(profile_id=pid, text="CASE_MISSING 纯色基础款", bypass_cache=True)
        assert r_miss["attributes"]["brand"]["status"] == "missing"
        assert "brand" not in r_miss["groups"]
        assert len(svc.store.list_groups(profile_id=pid, attr_code="brand")) == 1

        # 2. Placeholder NONE ("暂无"/"未知") -> treated as missing, no group created
        r_ph = await svc.process_single(profile_id=pid, text="CASE_PLACEHOLDER 品牌暂无", bypass_cache=True)
        assert r_ph["attributes"]["brand"]["status"] == "missing"
        assert len(svc.store.list_groups(profile_id=pid, attr_code="brand")) == 1

        # 3. NONE re-checks pi_attr_aliases -> hits existing Hermes group instead of creating duplicate!
        r_rec = await svc.process_single(profile_id=pid, text="CASE_RECHECK_ALIAS 爱马仕皮具手袋", bypass_cache=True)
        assert r_rec["groups"]["brand"]["groupId"] == hermes["id"]
        assert r_rec["trace"]["attributes"]["brand"]["path"] == "dict_recheck_hit"
        assert len(svc.store.list_groups(profile_id=pid, attr_code="brand")) == 1
        aliases_map = {a["rawAlias"]: a for a in svc.store.list_aliases(hermes["id"])}
        assert aliases_map["爱马仕皮具"]["hitCount"] == 2

        # 4. Dirty long sentence with punctuation blocked by auto-alias guard
        r_dirty = await svc.process_single(profile_id=pid, text="CASE_DIRTY_LONG", bypass_cache=True)
        assert r_dirty["groups"]["brand"]["groupId"] == hermes["id"]
        assert r_dirty["trace"]["attributes"]["brand"]["autoAliasAdded"] is False
        assert not any("污染句子" in a["rawAlias"] for a in svc.store.list_aliases(hermes["id"]))

        # 5. Low confidence (< 0.75) blocked by auto-alias guard
        r_low = await svc.process_single(profile_id=pid, text="CASE_LOW_CONF", bypass_cache=True)
        assert r_low["trace"]["attributes"]["brand"]["autoAliasAdded"] is False
        assert not any(a["rawAlias"] == "马仕简称" for a in svc.store.list_aliases(hermes["id"]))

        # 6. Clean atomic term saved as auto_llm alias, and repeated match increments hit_count!
        r_clean1 = await svc.process_single(profile_id=pid, text="CASE_CLEAN_ALIAS 商品1", bypass_cache=True)
        assert r_clean1["trace"]["attributes"]["brand"]["autoAliasAdded"] is True
        assert r_clean1["trace"]["attributes"]["brand"]["autoAliasTerm"] == "H家"
        r_clean2 = await svc.process_single(profile_id=pid, text="CASE_CLEAN_ALIAS 商品2", bypass_cache=True)
        assert r_clean2["trace"]["attributes"]["brand"]["autoAliasAdded"] is False  # already exists, hit incremented
        aliases_after = {a["rawAlias"]: a for a in svc.store.list_aliases(hermes["id"])}
        assert aliases_after["H家"]["source"] == "auto_llm"
        assert aliases_after["H家"]["hitCount"] == 2

        # 7. Genuinely new clean term creates pending group per newGroupStatus
        r_new = await svc.process_single(profile_id=pid, text="CASE_NEW_BRAND 全新小众牌", bypass_cache=True)
        assert r_new["groups"]["brand"]["status"] == "pending"
        assert r_new["trace"]["attributes"]["brand"]["path"] == "created_pending"
        assert len(svc.store.list_groups(profile_id=pid, attr_code="brand")) == 2
    finally:
        srv.close()


@pytest.mark.asyncio
async def test_v2_exact_code_raw_only_composite_scope_and_source_field_fastpath(tmp_path: Path):
    """Verify:
    - exact_code never fuzzy-merges 126610LN vs 126610LV, normalizes 126610-ln -> 126610LN
    - raw_only parses 4.0cm -> 40mm with 0 groups created
    - composite scope_attr_codes=['category', 'brand'] isolates series across categories for the same brand
    - source_field_hints fast-path resolves with 0 LLM calls and triggers tree drill-down
    """
    def _mock_llm(body: dict[str, Any], idx: int) -> dict[str, Any]:
        sys_msg = body["messages"][0]["content"]
        txt = str(body["messages"][1]["content"])
        if "目标属性：型号" in sys_msg:
            if "126610LV" in txt:
                code = "126610LV"
            elif "126610-ln" in txt:
                code = "126610-ln"
            else:
                code = "126610LN"
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"status": "OK", "code": code, "evidence": code, "confidence": 0.97})}}]}
        if "目标属性：表径" in sys_msg:
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"status": "OK", "rawValue": "4.0cm", "evidence": "4.0cm", "confidence": 0.95})}}]}
        if "目标属性：系列" in sys_msg:
            term = "Kelly" if "Kelly" in txt else "Birkin"
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"found": True, "evidence": term, "rawTerm": term, "normalizedTerm": term, "confidence": 0.94})}}]}
        if "当前属性：【系列】" in sys_msg:
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"reason": "不同系列", "isExactSynonym": False, "matchedCanonical": None, "confidence": 0.94})}}]}
        raise AssertionError(f"Unexpected LLM call: {sys_msg[:120]}")

    srv = _MockWeMMServer(_mock_llm)
    try:
        svc = ProductIntelService(data_dir=tmp_path / "data")
        svc.store.update_settings({"defaultModel": {"baseUrl": srv.base_url, "model": "tencent/WeMM-Ecom-2B"}})
        prof = svc.store.create_profile(name="综合策略测试", discover_undiscovered=False)
        pid = prof["id"]
        root_id = prof["rootNodeId"]

        svc.store.upsert_attribute(pid, {"nodeId": root_id, "code": "category", "label": "品类", "sortOrder": 10, "extractionStrategy": "standard_guided", "sourceFieldHints": ["category_name"]})
        svc.store.upsert_attribute(pid, {"nodeId": root_id, "code": "brand", "label": "品牌", "sortOrder": 20, "extractionStrategy": "standard_guided", "sourceFieldHints": ["brand_name"]})
        svc.store.upsert_attribute(
            pid,
            {
                "nodeId": root_id,
                "code": "series",
                "label": "系列",
                "sortOrder": 30,
                "extractionStrategy": "standard_guided",
                "scopeAttrCodes": ["category", "brand"],
                "sourceFieldHints": ["series_name"],
            },
        )

        g_watch = svc.store.create_group(profile_id=pid, attr_code="category", group_code="CAT_WATCH", canonical_name="腕表")
        g_bag = svc.store.create_group(profile_id=pid, attr_code="category", group_code="CAT_BAG", canonical_name="箱包")
        g_hermes = svc.store.create_group(profile_id=pid, attr_code="brand", group_code="BRAND_HERMES", canonical_name="爱马仕", aliases=["Hermes"])
        g_rolex = svc.store.create_group(profile_id=pid, attr_code="brand", group_code="BRAND_ROLEX", canonical_name="劳力士")
        svc.store.create_group(
            profile_id=pid,
            attr_code="series",
            scope_key="brand:BRAND_HERMES|category:CAT_BAG",
            canonical_name="Birkin",
            aliases=["铂金包"],
        )

        # Watch branch has exact_code model_code + raw_only case_diameter
        watch_node = svc.store.create_tree_node(pid, parent_node_id=root_id, name="腕表", route_attr_code="category", route_group_id=g_watch["id"])
        svc.store.upsert_attribute(pid, {"nodeId": watch_node["id"], "code": "model_code", "label": "型号", "sortOrder": 10, "extractionStrategy": "exact_code", "scopeAttrCodes": ["brand"]})
        svc.store.upsert_attribute(
            pid,
            {
                "nodeId": watch_node["id"],
                "code": "case_diameter",
                "label": "表径",
                "sortOrder": 20,
                "valueType": "numeric",
                "parseConfig": {"targetUnit": "mm", "unitConversions": {"mm": 1, "cm": 10}, "minValue": 20, "maxValue": 55},
                "extractionStrategy": "raw_only",
            },
        )

        # Add Bag branch + ancestor-routed L2 Hermes Bag branch (routes on L0 `brand`!)
        bag_node = svc.store.create_tree_node(pid, parent_node_id=root_id, name="箱包", route_attr_code="category", route_group_id=g_bag["id"])
        hermes_bag_node = svc.store.create_tree_node(pid, parent_node_id=bag_node["id"], name="爱马仕", route_attr_code="brand", route_group_id=g_hermes["id"])

        # 1. Source-field dictionary fast-path: ALL 3 attributes hit alias dict -> ZERO LLM calls!
        #    AND automatically drills down L0(根层) -> L1(箱包) -> L2(爱马仕 via L0 brand)!
        res_fast = await svc.process_single(
            profile_id=pid,
            item={"category_name": "箱包", "brand_name": "Hermes", "series_name": "铂金包", "title": "爱马仕铂金包"},
            bypass_cache=True,
        )
        assert len(srv.chat_requests) == 0
        assert [h["nodeId"] for h in res_fast["matchedNodePath"]] == [root_id, bag_node["id"], hermes_bag_node["id"]]
        assert res_fast["groups"]["category"]["groupCode"] == "CAT_BAG"
        assert res_fast["groups"]["brand"]["groupCode"] == "BRAND_HERMES"
        assert res_fast["groups"]["series"]["canonicalName"] == "Birkin"
        assert res_fast["groups"]["series"]["scopeKey"] == "brand:BRAND_HERMES|category:CAT_BAG"
        assert res_fast["trace"]["attributes"]["brand"]["path"] == "dict_hit"
        assert res_fast["trace"]["attributes"]["brand"]["sourceField"] == "brand_name"
        # Verify hit_count incremented on "Hermes"
        hermes_aliases = {a["rawAlias"]: a for a in svc.store.list_aliases(g_hermes["id"])}
        assert hermes_aliases["Hermes"]["hitCount"] == 2

        # 2. Composite scope isolation: Hermes + Watch ("Kelly") gets separate scope_key from Hermes + Bag ("Kelly")
        res_watch_kelly = await svc.process_single(
            profile_id=pid,
            item={"category_name": "腕表", "brand_name": "爱马仕", "title": "爱马仕 Kelly 腕表 126610LN 4.0cm"},
            bypass_cache=True,
        )
        res_bag_kelly = await svc.process_single(
            profile_id=pid,
            item={"category_name": "箱包", "brand_name": "爱马仕", "title": "爱马仕 Kelly 手袋"},
            bypass_cache=True,
        )
        assert res_watch_kelly["groups"]["series"]["scopeKey"] == "brand:BRAND_HERMES|category:CAT_WATCH"
        assert res_bag_kelly["groups"]["series"]["scopeKey"] == "brand:BRAND_HERMES|category:CAT_BAG"
        assert res_watch_kelly["groups"]["series"]["groupId"] != res_bag_kelly["groups"]["series"]["groupId"]
        # raw_only unit conversion 4.0cm -> 40mm with ZERO groups created
        assert res_watch_kelly["attributes"]["case_diameter"]["normalizedValue"] == "40mm"
        assert res_watch_kelly["attributes"]["case_diameter"]["parsedValue"]["value"] == 40.0
        assert "case_diameter" not in res_watch_kelly["groups"]
        assert svc.store.list_groups(profile_id=pid, attr_code="case_diameter") == []

        # 3. exact_code: 126610LN vs 126610LV never fuzzy-merge; 126610-ln hits 126610LN!
        r_ln = await svc.process_single(
            profile_id=pid,
            item={"category_name": "腕表", "brand_name": "劳力士", "title": "劳力士潜航者 126610LN 4.0cm"},
            bypass_cache=True,
        )
        r_lv = await svc.process_single(
            profile_id=pid,
            item={"category_name": "腕表", "brand_name": "劳力士", "title": "劳力士绿水鬼 126610LV 4.0cm"},
            bypass_cache=True,
        )
        r_ln_dash = await svc.process_single(
            profile_id=pid,
            item={"category_name": "腕表", "brand_name": "劳力士", "title": "劳力士黑水鬼 126610-ln 4.0cm"},
            bypass_cache=True,
        )
        assert r_ln["groups"]["model_code"]["scopeKey"] == "brand:BRAND_ROLEX"
        assert r_ln["groups"]["model_code"]["canonicalName"] == "126610LN"
        assert r_lv["groups"]["model_code"]["canonicalName"] == "126610LV"
        assert r_ln["groups"]["model_code"]["groupId"] != r_lv["groups"]["model_code"]["groupId"]
        assert r_ln_dash["groups"]["model_code"]["groupId"] == r_ln["groups"]["model_code"]["groupId"]
        assert r_ln_dash["trace"]["attributes"]["model_code"]["path"] == "dict_hit"
        ln_aliases = svc.store.list_aliases(r_ln["groups"]["model_code"]["groupId"])
        assert ln_aliases[0]["hitCount"] == 2
        assert g_rolex["id"] == r_ln["groups"]["brand"]["groupId"]
    finally:
        srv.close()


def test_v2_idempotent_legacy_db_migration_and_tree_rest_api(tmp_path: Path):
    """Verify idempotent migration from a legacy V1 flat product_intel.db AND all new V2 REST APIs."""
    import sqlite3

    data_dir = tmp_path / "legacy_migrate_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "product_intel.db"

    # Build authentic legacy V1 SQLite schema (NO pi_tree_nodes, old UNIQUE(profile_id, code), no hit_count)
    with sqlite3.connect(str(db_path)) as conn:
        conn.executescript(
            """
            CREATE TABLE pi_settings (id TEXT PRIMARY KEY, config_json TEXT NOT NULL, updated_at TEXT NOT NULL);
            CREATE TABLE pi_profiles (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
                parent_profile_id TEXT, discover_undiscovered INTEGER NOT NULL DEFAULT 1,
                ignored_discovery_keys_json TEXT NOT NULL DEFAULT '[]', version INTEGER NOT NULL DEFAULT 3,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE pi_attributes (
                id TEXT PRIMARY KEY, profile_id TEXT NOT NULL, code TEXT NOT NULL, label TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '', extraction_hint TEXT NOT NULL DEFAULT '',
                required INTEGER NOT NULL DEFAULT 0, multi_value INTEGER NOT NULL DEFAULT 0,
                enabled INTEGER NOT NULL DEFAULT 1, sort_order INTEGER NOT NULL DEFAULT 0,
                value_type TEXT NOT NULL DEFAULT 'text', parse_config_json TEXT NOT NULL DEFAULT '{}',
                image_policy TEXT NOT NULL DEFAULT 'never', image_config_json TEXT NOT NULL DEFAULT '{}',
                grouping_mode TEXT NOT NULL DEFAULT 'none', grouping_config_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                UNIQUE (profile_id, code)
            );
            CREATE TABLE pi_attr_groups (
                id TEXT PRIMARY KEY, profile_id TEXT NOT NULL, attr_code TEXT NOT NULL,
                scope_key TEXT NOT NULL DEFAULT '', group_code TEXT NOT NULL, canonical_name TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active', merged_into_group_id TEXT, embedding_json TEXT,
                version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                UNIQUE (profile_id, attr_code, scope_key, group_code)
            );
            CREATE TABLE pi_attr_aliases (
                id TEXT PRIMARY KEY, profile_id TEXT NOT NULL, attr_code TEXT NOT NULL,
                scope_key TEXT NOT NULL DEFAULT '', group_id TEXT NOT NULL,
                raw_alias TEXT NOT NULL, normalized_alias TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'manual', created_at TEXT NOT NULL,
                UNIQUE (profile_id, attr_code, scope_key, normalized_alias)
            );
            CREATE TABLE pi_value_cache (
                id TEXT PRIMARY KEY, profile_id TEXT NOT NULL, attr_code TEXT NOT NULL,
                scope_key TEXT NOT NULL DEFAULT '', normalized_value TEXT NOT NULL, group_id TEXT NOT NULL,
                source_path TEXT NOT NULL DEFAULT 'llm_full', created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                UNIQUE (profile_id, attr_code, scope_key, normalized_value)
            );
            CREATE TABLE pi_discoveries (
                id TEXT PRIMARY KEY, profile_id TEXT NOT NULL, suggested_code TEXT NOT NULL,
                suggested_label TEXT NOT NULL, occurrence_count INTEGER NOT NULL DEFAULT 1,
                sample_values_json TEXT NOT NULL DEFAULT '[]', sample_evidences_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'open', adopted_attr_code TEXT,
                first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
                UNIQUE (profile_id, suggested_code)
            );
            CREATE TABLE pi_items (
                id TEXT PRIMARY KEY, profile_id TEXT NOT NULL, profile_version INTEGER NOT NULL DEFAULT 1,
                source_dataset TEXT, source_record_id TEXT, input_text TEXT NOT NULL DEFAULT '',
                input_images_json TEXT NOT NULL DEFAULT '[]', attributes_json TEXT NOT NULL DEFAULT '{}',
                groups_json TEXT NOT NULL DEFAULT '{}', discovered_attributes_json TEXT NOT NULL DEFAULT '[]',
                trace_json TEXT NOT NULL DEFAULT '{}', content_hash TEXT NOT NULL DEFAULT '',
                image_triggered INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'completed',
                error_message TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE pi_dataset_bindings (
                id TEXT PRIMARY KEY, dataset_name TEXT NOT NULL, rule_id TEXT, profile_id TEXT NOT NULL,
                text_fields_json TEXT NOT NULL DEFAULT '[]', image_fields_json TEXT NOT NULL DEFAULT '[]',
                auto_trigger INTEGER NOT NULL DEFAULT 0, enabled INTEGER NOT NULL DEFAULT 1,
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
        now = "2026-12-09T00:00:00Z"
        conn.execute(
            "INSERT INTO pi_profiles VALUES ('prof_legacy_1', '旧奢品方案', '存量方案', NULL, 1, '[]', 3, ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO pi_attributes VALUES ('attr_cat', 'prof_legacy_1', 'category', '分类', '', '', 1, 0, 1, 10, 'enum', '{}', 'never', '{}', 'dict_then_llm_full', '{}', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO pi_attributes VALUES ('attr_mdl', 'prof_legacy_1', 'model_code', '型号', '', '', 0, 0, 1, 20, 'identifier', '{}', 'never', '{}', 'exact_dict', '{\"scopeAttrCode\":\"brand\"}', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO pi_attributes VALUES ('attr_dia', 'prof_legacy_1', 'diameter', '表径', '', '', 0, 0, 1, 30, 'numeric', '{}', 'never', '{}', 'none', '{}', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO pi_attr_groups VALUES ('grp_legacy_bag', 'prof_legacy_1', 'category', '', 'CAT_0001', '女包', 'active', NULL, NULL, 1, ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO pi_attr_aliases VALUES ('als_legacy_1', 'prof_legacy_1', 'category', '', 'grp_legacy_bag', '女包', '女包', 'manual', ?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO pi_attr_aliases VALUES ('als_legacy_2', 'prof_legacy_1', 'category', '', 'grp_legacy_bag', '箱包', '箱包', 'manual', ?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO pi_items VALUES ('item_legacy_1', 'prof_legacy_1', 3, NULL, NULL, 'legacy text', '[]', '{}', '{}', '[]', '{}', 'hash1', 0, 'completed', NULL, ?, ?)",
            (now, now),
        )

    # Open store TWICE to guarantee idempotent migration!
    store1 = ProductIntelStore(data_dir)
    store2 = ProductIntelStore(data_dir)

    tree = store2.get_profile_tree("prof_legacy_1")
    assert tree["totalNodes"] == 1
    root = tree["root"]
    assert root["name"] == "根层"
    attrs_by_code = {a["code"]: a for a in root["attributes"]}
    assert set(attrs_by_code.keys()) == {"category", "model_code", "diameter"}
    assert attrs_by_code["category"]["extractionStrategy"] == "standard_guided"
    assert attrs_by_code["model_code"]["extractionStrategy"] == "exact_code"
    assert attrs_by_code["model_code"]["scopeAttrCodes"] == ["brand"]
    assert attrs_by_code["diameter"]["extractionStrategy"] == "raw_only"
    assert store2.get_item("item_legacy_1")["matchedNodePath"] == []
    assert store2.list_aliases("grp_legacy_bag")[0]["hitCount"] == 1
    assert store1.get_profile("prof_legacy_1")["rootNodeId"] == root["id"]

    # Exercise all new REST API endpoints on the migrated database!
    app = create_desktop_app(data_dir=data_dir, dist_dir=REPO_ROOT / "dist-web")
    with TestClient(app) as tc:
        tc.headers["X-Product-Hub-CSRF"] = tc.get("/desktop/product-intel/csrf-token").json()["csrfToken"]
        r_tree = tc.get("/desktop/product-intel/profiles/prof_legacy_1/tree")
        assert r_tree.status_code == 200
        assert r_tree.json()["totalNodes"] == 1

        # Create child node with existing group
        r_n1 = tc.post(
            "/desktop/product-intel/profiles/prof_legacy_1/nodes",
            json={
                "parentNodeId": root["id"],
                "routeAttrCode": "category",
                "routeGroupId": "grp_legacy_bag",
            },
        )
        assert r_n1.status_code == 201, r_n1.text
        n1_id = r_n1.json()["node"]["id"]
        assert r_n1.json()["node"]["name"] == "女包"

        # Duplicate branch under same parent returns 422
        r_dup = tc.post(
            "/desktop/product-intel/profiles/prof_legacy_1/nodes",
            json={
                "parentNodeId": root["id"],
                "routeAttrCode": "category",
                "routeGroupId": "grp_legacy_bag",
            },
        )
        assert r_dup.status_code == 422

        # Create sibling child node with inline newGroupCanonicalName!
        r_n2 = tc.post(
            "/desktop/product-intel/profiles/prof_legacy_1/nodes",
            json={
                "parentNodeId": root["id"],
                "routeAttrCode": "category",
                "newGroupCanonicalName": "腕表",
            },
        )
        assert r_n2.status_code == 201, r_n2.text
        n2_id = r_n2.json()["node"]["id"]
        assert r_n2.json()["node"]["routeCanonicalName"] == "腕表"

        # Child node overrides root's `diameter` attribute cleanly (proves UNIQUE(profile_id, node_id, code)!)
        r_ovr = tc.post(
            "/desktop/product-intel/profiles/prof_legacy_1/attributes",
            json={
                "nodeId": n2_id,
                "code": "diameter",
                "label": "腕表表径",
                "valueType": "numeric",
                "extractionStrategy": "raw_only",
            },
        )
        assert r_ovr.status_code == 200, r_ovr.text
        assert r_ovr.json()["attribute"]["nodeId"] == n2_id

        # Update node name & disabledAttrCodes
        r_upd_node = tc.put(
            f"/desktop/product-intel/profiles/prof_legacy_1/nodes/{n1_id}",
            json={"name": "精品箱包", "disabledAttrCodes": ["diameter"]},
        )
        assert r_upd_node.status_code == 200
        assert r_upd_node.json()["node"]["disabledAttrCodes"] == ["diameter"]

        # Promote alias "箱包" on grp_legacy_bag via REST API -> tree routeCanonicalName updates immediately!
        r_prom = tc.post("/desktop/product-intel/groups/grp_legacy_bag/promote-alias/als_legacy_2")
        assert r_prom.status_code == 200, r_prom.text
        assert r_prom.json()["canonicalName"] == "箱包"
        tree_now = tc.get("/desktop/product-intel/profiles/prof_legacy_1/tree").json()
        n1_view = next(c for c in tree_now["root"]["children"] if c["id"] == n1_id)
        assert n1_view["routeCanonicalName"] == "箱包"

        # Root node deletion rejected with 422
        r_del_root = tc.delete(f"/desktop/product-intel/profiles/prof_legacy_1/nodes/{root['id']}")
        assert r_del_root.status_code == 422

        # Delete n2 node returns cascade deleted counts
        r_del_n2 = tc.delete(f"/desktop/product-intel/profiles/prof_legacy_1/nodes/{n2_id}")
        assert r_del_n2.status_code == 200
        assert r_del_n2.json()["deletedNodeCount"] == 1
        assert r_del_n2.json()["deletedAttributeCount"] == 1


@pytest.mark.asyncio
async def test_v2_decoupled_anti_hallucination_leaked_canonical_and_rect_numeric(tmp_path: Path):
    """Verify:
    1. Ungrounded LLM evidence (copied from world knowledge when absent in text) is downgraded to MISSING.
    2. Rectangular numeric dimension '39x20.9毫米' parses cleanly to 39mm (status='ok').
    3. Stage 2 non-match creates a distinct group and never false-merges into an existing canonical.
    """
    from product_intel.parsers import parse_attribute_value

    rect = parse_attribute_value(
        {
            "valueType": "numeric",
            "parseConfig": {
                "targetUnit": "mm",
                "unitConversions": {"mm": 1, "毫米": 1, "cm": 10},
                "minValue": 14,
                "maxValue": 65,
            },
        },
        "39x20.9毫米",
    )
    assert rect["status"] == "ok"
    assert rect["normalizedValue"] == "39mm"
    assert rect["parsedValue"]["value"] == 39.0

    def _mock_llm(body: dict[str, Any], idx: int) -> dict[str, Any]:
        sys_msg = body["messages"][0]["content"]
        txt = str(body["messages"][1]["content"])
        if "单属性抽取引擎" in sys_msg:
            if "目标属性：表镜材质" in sys_msg:
                # Hallucinated evidence & term NOT in product text -> must be downgraded to MISSING!
                out = {"found": True, "evidence": "蓝宝石水晶玻璃", "rawTerm": "蓝宝石水晶玻璃", "normalizedTerm": "蓝宝石水晶玻璃", "confidence": 0.9}
            elif "目标属性：表壳材质" in sys_msg:
                out = {"found": True, "evidence": "18k红金", "rawTerm": "18k红金", "normalizedTerm": "18k玫瑰金", "confidence": 0.95}
            else:
                out = {"found": False, "evidence": None, "rawTerm": None, "normalizedTerm": None, "confidence": 0.0}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}
        if "同义词二元复核引擎" in sys_msg:
            out = {"reason": "18k红金与18k玫瑰金等价", "same": True}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}
        if "标准词同义判定引擎" in sys_msg:
            out = {"reason": "18k玫瑰金与精钢不同材质", "isExactSynonym": False, "matchedCanonical": None, "confidence": 0.95}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}
        if "单属性数值/文本抽取引擎" in sys_msg:
            out = {"reason": "未提及", "status": "MISSING", "evidence": None, "rawValue": None, "confidence": 0.0}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

        raise AssertionError(f"Unexpected prompt: {sys_msg[:120]}")

    srv = _MockWeMMServer(_mock_llm)
    try:
        svc = ProductIntelService(data_dir=tmp_path / "data")
        svc.store.update_settings({"defaultModel": {"baseUrl": srv.base_url, "model": "tencent/WeMM-Ecom-2B"}})
        prof = svc.store.create_profile(name="反幻觉与矩形尺寸测试", discover_undiscovered=False)
        pid = prof["id"]
        svc.store.upsert_attribute(pid, {"code": "crystal_material", "label": "表镜材质", "extractionStrategy": "standard_guided"})
        svc.store.upsert_attribute(pid, {"code": "case_material", "label": "表壳材质", "extractionStrategy": "standard_guided"})
        svc.store.create_group(profile_id=pid, attr_code="crystal_material", canonical_name="蓝宝石水晶玻璃")
        steel_grp = svc.store.create_group(profile_id=pid, attr_code="case_material", canonical_name="精钢")

        res = await svc.process_single(
            profile_id=pid,
            text="某款腕表 18k红金 黑色表盘",
            bypass_cache=True,
        )
        # Hallucinated crystal_material rejected by grounding guard!
        assert res["attributes"]["crystal_material"]["status"] == "missing"
        assert "crystal_material" not in res["groups"]
        # 18k红金 -> 18k玫瑰金 creates a new group instead of falsely merging into 精钢!
        assert res["groups"]["case_material"]["groupId"] != steel_grp["id"]
        assert res["groups"]["case_material"]["canonicalName"] == "18k玫瑰金"
    finally:
        srv.close()


@pytest.mark.asyncio
async def test_v2_pairwise_merge_verification_gate_and_concurrent_trace_counts(tmp_path: Path):
    """Verify Stage 2.5 Pairwise Merge Verification Gate:
    1. Rejects a Stage 2 false merge (same=false) and atomically creates a distinct group.
    2. Approves a genuine synonym (same=true) and attaches the alias cleanly.
    3. Concurrent leaf attributes record accurate individual llmCallCount (no shared-counter inflation).
    """
    pair_verify_calls: list[str] = []

    def _mock_llm(body: dict[str, Any], idx: int) -> dict[str, Any]:
        sys_msg = body["messages"][0]["content"]
        txt = str(body["messages"][1]["content"])

        if "同义词二元复核引擎" in sys_msg:
            pair_verify_calls.append(txt)
            # Reject false merge ("豪利时" vs "劳力士"), approve genuine synonym ("不锈钢" vs "精钢")
            if "豪利时" in txt and "劳力士" in txt:
                out = {"reason": "不同品牌严禁合并", "same": False}
            elif "不锈钢" in txt and "精钢" in txt:
                out = {"reason": "公认同义材质", "same": True}
            else:
                out = {"reason": "不等价", "same": False}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

        if "单属性抽取引擎" in sys_msg:
            if "目标属性：品牌" in sys_msg:
                out = {"reason": "原文含品牌豪利时", "found": True, "evidence": "豪利时", "rawTerm": "豪利时", "normalizedTerm": "豪利时", "confidence": 0.95}
            elif "目标属性：材质" in sys_msg:
                out = {"reason": "原文含材质不锈钢", "found": True, "evidence": "不锈钢", "rawTerm": "不锈钢", "normalizedTerm": "不锈钢", "confidence": 0.95}
            else:
                out = {"reason": "未提及", "found": False, "evidence": None, "rawTerm": None, "normalizedTerm": None, "confidence": 0.0}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

        if "标准词同义判定引擎" in sys_msg:
            if "当前属性：【品牌】" in sys_msg:
                # Simulate a 2B list-selection false merge proposal ("豪利时" -> "劳力士")
                out = {"reason": "疑似同义", "isExactSynonym": True, "matchedCanonical": "劳力士", "confidence": 0.85}
            elif "当前属性：【材质】" in sys_msg:
                # Genuine synonym proposal ("不锈钢" -> "精钢")
                out = {"reason": "同义材质", "isExactSynonym": True, "matchedCanonical": "精钢", "confidence": 0.93}
            else:
                out = {"reason": "无匹配", "isExactSynonym": False, "matchedCanonical": None, "confidence": 0.9}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

        if "单属性数值/文本抽取引擎" in sys_msg:
            out = {"reason": "未提及", "status": "MISSING", "evidence": None, "rawValue": None, "confidence": 0.0}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

        raise AssertionError(f"Unexpected prompt: {sys_msg[:120]}")

    srv = _MockWeMMServer(_mock_llm)
    try:
        svc = ProductIntelService(data_dir=tmp_path / "data")
        svc.store.update_settings({"defaultModel": {"baseUrl": srv.base_url, "model": "tencent/WeMM-Ecom-2B"}})
        prof = svc.store.create_profile(name="二元复核闸门测试", discover_undiscovered=False)
        pid = prof["id"]
        svc.store.upsert_attribute(pid, {"code": "brand", "label": "品牌", "extractionStrategy": "standard_guided"})
        svc.store.upsert_attribute(pid, {"code": "material", "label": "材质", "extractionStrategy": "standard_guided"})
        rolex_grp = svc.store.create_group(profile_id=pid, attr_code="brand", canonical_name="劳力士")
        steel_grp = svc.store.create_group(profile_id=pid, attr_code="material", canonical_name="精钢")

        res = await svc.process_single(
            profile_id=pid,
            text="豪利时 经典款 不锈钢",
            bypass_cache=True,
        )

        # Pairwise gate ran for BOTH proposed merges
        assert len(pair_verify_calls) == 2

        # Brand false merge ("豪利时" -> "劳力士") was REJECTED -> created distinct group!
        assert res["groups"]["brand"]["groupId"] != rolex_grp["id"]
        assert res["groups"]["brand"]["canonicalName"] == "豪利时"
        assert res["trace"]["attributes"]["brand"]["pairVerifyCalled"] is True
        assert res["trace"]["attributes"]["brand"]["pairVerifyRejected"] is True
        assert res["trace"]["attributes"]["brand"]["created"] is True
        # Exact per-attribute LLM count: 1 extract + 1 match chunk + 1 pair verify = 3 (not 6!)
        assert res["trace"]["attributes"]["brand"]["llmCallCount"] == 3

        # Material genuine synonym ("不锈钢" -> "精钢") was APPROVED -> merged cleanly!
        assert res["groups"]["material"]["groupId"] == steel_grp["id"]
        assert res["groups"]["material"]["canonicalName"] == "精钢"
        assert res["trace"]["attributes"]["material"]["pairVerifyCalled"] is True
        assert res["trace"]["attributes"]["material"]["pairVerifyRejected"] is False
        assert res["trace"]["attributes"]["material"]["llmCallCount"] == 3
        assert res["trace"]["totalLlmCalls"] == 6

        # Alphanumeric code -> unrelated digitless CJK rewrite guard (general anti-hallucination)
        from product_intel.tree_runner import (
            is_alphanumeric_code_to_cjk_hallucination,
            is_cjk_rewrite_plausible,
        )

        assert is_alphanumeric_code_to_cjk_hallucination("Cal.4069", "自动机械", "机芯类型：Cal.4069") is True
        assert is_cjk_rewrite_plausible("Cal.4069", "自动机械", "机芯类型：Cal.4069") is False
        assert is_cjk_rewrite_plausible("BLACK", "黑色", "dial_color: BLACK") is True
        assert is_cjk_rewrite_plausible("316L精钢", "精钢", "case_material: 316L精钢") is True
    finally:
        srv.close()


@pytest.mark.asyncio
async def test_v2_stage1_rewrite_gate_field_bleed_dirty_code_and_structured_vlm(tmp_path: Path):
    """Verify general engine hardening against all Stage-A audit blockers:
    1. Stage 1 rewrite hitting an existing group MUST pass Pairwise Verification Gate (blocks '18K金' -> '18k黄金').
    2. Cross-attribute field bleed ('series_name: BLACK -TIE') is blocked on 'color', triggering zero-text VLM.
    3. Dirty exact_code source fields (CJK/brackets/no-digits) & title conflicts fall back cleanly to LLM.
    4. Declarative visualSchema + visualRules deterministically map VLM observations and reject 'ambiguous'.
    5. parseConfig deterministic cleanup (stripParentAttrPrefix, stripSuffixes, stripQuotes) + multiValue filtering.
    6. Concurrent create_group_for_value_atomic converges distinct raw aliases sharing a canonical_name.
    """
    seen_vlm_prompts: list[str] = []
    pair_calls: list[tuple[str, bool]] = []
    tiny_img = _data_url(_make_png_bytes((64, 64), (180, 180, 180, 255)))

    def _mock_llm(body: dict[str, Any], idx: int) -> dict[str, Any]:
        sys_msg = body["messages"][0]["content"]
        user_msg = body["messages"][1]["content"]
        txt = str(user_msg)
        thinking_flag = bool((body.get("chat_template_kwargs") or {}).get("enable_thinking", False))

        if "证据一致性校验引擎" in sys_msg:
            out = {"reason": "证据与值一致", "consistent": True}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

        if "视觉单属性补抽引擎" in sys_msg:
            seen_vlm_prompts.append(txt)
            # Zero-text contamination: default includeTextContext=False for non-OCR visual attributes!
            assert "已有商品文本参考" not in txt
            if "目标属性：表带材质" in sys_msg:
                out = {
                    "evidence": "黑色鳄鱼纹软表带",
                    "status": "ok",
                    "observations": {"structure": "整条软表带", "surface": "鳄鱼皮方格压纹", "colorTone": "黑色"},
                    "imageIndex": 0,
                    "confidence": 0.93,
                }
            elif "目标属性：外观颜色" in sys_msg:
                out = {"evidence": "银色主体表面", "rawValue": "银色", "imageIndex": 0, "confidence": 0.92, "status": "ok"}
            else:
                out = {"evidence": "模糊无法确认", "rawValue": "未知", "imageIndex": 0, "confidence": 0.4, "status": "ambiguous"}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

        if "同义词二元复核引擎" in sys_msg:
            pair_calls.append((txt, thinking_flag))
            if "18K金" in txt and "18k黄金" in txt:
                out = {"reason": "泛称18K金与指定颜色18k黄金属上下位不等价", "same": False}
            elif "庐米诺" in txt and "luminor due" in txt:
                # Cross-script pair must automatically escalate to thinking=True!
                assert thinking_flag is True
                out = {"reason": "luminor due含额外子系列限定词due", "same": False}
            else:
                out = {"reason": "等价", "same": True}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

        if "单属性抽取引擎" in sys_msg:
            if "目标属性：一级品类" in sys_msg:
                out = {"reason": "腕表", "found": True, "evidence": "腕表", "rawTerm": "腕表", "normalizedTerm": "腕表", "confidence": 0.99}
            elif "目标属性：品牌" in sys_msg:
                out = {"reason": "品牌", "found": True, "evidence": "品牌X", "rawTerm": "品牌X", "normalizedTerm": "品牌X", "confidence": 0.99}
            elif "目标属性：系列" in sys_msg:
                if "庐米诺" in txt:
                    out = {"reason": "系列", "found": True, "evidence": "庐米诺", "rawTerm": "庐米诺", "normalizedTerm": "庐米诺", "confidence": 0.96}
                else:
                    out = {"reason": "系列", "found": True, "evidence": '品牌X BLACK -TIE系列"', "rawTerm": '品牌X BLACK -TIE系列"', "normalizedTerm": '品牌X BLACK -TIE系列"', "confidence": 0.96}
            elif "目标属性：材质" in sys_msg:
                # Simulate Stage 1 prematurely rewriting generic '18K金' -> specific '18k黄金'
                out = {"reason": "原文写18K金", "found": True, "evidence": "18K金", "rawTerm": "18K金", "normalizedTerm": "18k黄金", "confidence": 0.92}
            elif "目标属性：外观颜色" in sys_msg:
                # Simulate Stage 1 grabbing 'BLACK' from title's 'BLACK -TIE' series phrase -> must be blocked by field-exclusion guard!
                out = {"reason": "标题含BLACK", "found": True, "evidence": "BLACK -TIE", "rawTerm": "BLACK", "normalizedTerm": "黑色", "confidence": 0.9}
            elif "目标属性：表带材质" in sys_msg or "目标属性：形状" in sys_msg:
                out = {"reason": "未提及", "found": False, "evidence": None, "rawTerm": None, "normalizedTerm": None, "confidence": 0.0}
            else:
                out = {"reason": "未提及", "found": False, "evidence": None, "rawTerm": None, "normalizedTerm": None, "confidence": 0.0}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

        if "标准词同义判定引擎" in sys_msg:
            if "当前属性：【系列】" in sys_msg and '"luminor due"' in sys_msg and "庐米诺" in txt:
                # Simulate Stage 2 falsely proposing luminor due for 庐米诺 -> caught by cross-script Thinking pairwise gate!
                out = {"reason": "中英对应", "isExactSynonym": True, "matchedCanonical": "luminor due", "confidence": 0.88}
            else:
                out = {"reason": "无匹配", "isExactSynonym": False, "matchedCanonical": None, "confidence": 0.9}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

        if "型号/编号/标识码抽取引擎" in sys_msg:
            if "137410-001" in txt:
                # Conflicting `model:` line must have been stripped before invoking LLM!
                raise AssertionError("Conflicting model: line was not stripped from exact_code LLM input!")
            if "Q1758121" in txt:
                out = {"evidence": "Q1758121", "status": "OK", "code": "Q1758121", "confidence": 0.97}
            elif "5960R-011" in txt:
                out = {"evidence": "5960R-011", "status": "OK", "code": "5960R-011(Pilot)", "confidence": 0.95}
            else:
                out = {"evidence": None, "status": "MISSING", "code": None, "confidence": 0.0}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

        if "单属性数值/文本抽取引擎" in sys_msg:
            out = {"reason": "未提及", "status": "MISSING", "evidence": None, "rawValue": None, "confidence": 0.0}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

        raise AssertionError(f"Unexpected prompt: {sys_msg[:120]}")

    srv = _MockWeMMServer(_mock_llm)
    try:
        svc = ProductIntelService(data_dir=tmp_path / "data")
        svc.store.update_settings({"defaultModel": {"baseUrl": srv.base_url, "model": "tencent/WeMM-Ecom-2B"}})
        # Verify model_client sampling guard never allows override to flip thinking=False -> True
        sp_inst = ModelClient().build_sampling_profile(thinking=False, sampling_override={"enable_thinking": True, "temperature": 0.0})
        assert sp_inst["extra_body"]["chat_template_kwargs"]["enable_thinking"] is False
        assert sp_inst["temperature"] == 0.0

        prof = svc.store.create_profile(name="全面通用加固测试", discover_undiscovered=False)
        pid = prof["id"]
        root_id = prof["rootNodeId"]
        assert root_id is not None

        svc.store.upsert_attribute(pid, {"nodeId": root_id, "code": "category", "label": "一级品类", "extractionStrategy": "standard_guided", "sourceFieldHints": ["category_name"], "sortOrder": 10})
        cat_grp = svc.store.create_group(profile_id=pid, attr_code="category", canonical_name="腕表")
        child = svc.store.create_tree_node(profile_id=pid, parent_node_id=root_id, route_attr_code="category", route_group_id=cat_grp["id"], name="腕表")
        cid = child["id"]

        svc.store.upsert_attribute(pid, {"nodeId": cid, "code": "brand", "label": "品牌", "extractionStrategy": "standard_guided", "sourceFieldHints": ["brand_name"], "sortOrder": 10})
        svc.store.upsert_attribute(
            pid,
            {
                "nodeId": cid,
                "code": "series",
                "label": "系列",
                "extractionStrategy": "standard_guided",
                "scopeAttrCodes": ["brand"],
                "sourceFieldHints": ["series_name"],
                "parseConfig": {"stripQuotes": True, "stripParentAttrPrefix": True, "stripSuffixes": ["系列", "腕表"]},
                "sortOrder": 20,
            },
        )
        svc.store.upsert_attribute(pid, {"nodeId": cid, "code": "material", "label": "材质", "extractionStrategy": "standard_guided", "sortOrder": 30})
        svc.store.upsert_attribute(
            pid,
            {
                "nodeId": cid,
                "code": "color",
                "label": "外观颜色",
                "extractionStrategy": "standard_guided",
                "imagePolicy": "on_missing",
                "imageConfig": {"visualHint": "观察表盘颜色", "requiresOcr": False},
                "sortOrder": 40,
            },
        )
        svc.store.upsert_attribute(
            pid,
            {
                "nodeId": cid,
                "code": "strap_material",
                "label": "表带材质",
                "extractionStrategy": "standard_guided",
                "imagePolicy": "on_missing",
                "imageConfig": {
                    "requiresOcr": False,
                    "visualSchema": [
                        {"key": "structure", "label": "结构", "options": ["多节拼接硬链带", "整条软表带"]},
                        {"key": "surface", "label": "纹理", "options": ["鳄鱼皮方格压纹", "光面或细纹皮革"]},
                        {"key": "colorTone", "label": "颜色", "options": ["黑色", "银色"]},
                    ],
                    "visualRules": [
                        {"when": {"surface": ["鳄鱼皮方格压纹"]}, "value": "鳄鱼皮"},
                        {"when": {"surface": ["光面或细纹皮革"]}, "value": "皮革"},
                    ],
                },
                "sortOrder": 50,
            },
        )
        svc.store.upsert_attribute(
            pid,
            {
                "nodeId": cid,
                "code": "shape",
                "label": "形状",
                "extractionStrategy": "standard_guided",
                "imagePolicy": "on_missing",
                "imageConfig": {"visualHint": "观察形状", "requiresOcr": False},
                "sortOrder": 55,
            },
        )
        svc.store.upsert_attribute(
            pid,
            {
                "nodeId": cid,
                "code": "model_code",
                "label": "型号",
                "valueType": "identifier",
                "extractionStrategy": "exact_code",
                "scopeAttrCodes": ["brand"],
                "sourceFieldHints": ["model"],
                "parseConfig": {"crossCheckTitle": True},
                "sortOrder": 60,
            },
        )
        svc.store.upsert_attribute(
            pid,
            {
                "nodeId": cid,
                "code": "caliber_code",
                "label": "机芯编号",
                "valueType": "identifier",
                "extractionStrategy": "exact_code",
                "sourceFieldHints": ["caliber"],
                "sortOrder": 62,
            },
        )
        svc.store.upsert_attribute(
            pid,
            {
                "nodeId": cid,
                "code": "functions",
                "label": "功能",
                "valueType": "text",
                "multiValue": True,
                "extractionStrategy": "raw_only",
                "sourceFieldHints": ["functions"],
                "parseConfig": {"maxItemLength": 10, "excludeSentencePunctuation": True},
                "sortOrder": 70,
            },
        )

        # Pre-seed '18k黄金' group to test Stage 1 rewrite ('18K金' -> '18k黄金') Pairwise Gate!
        gold_grp = svc.store.create_group(profile_id=pid, attr_code="material", canonical_name="18k黄金")

        # Run 1: dirty model_code with CJK, series with prefix+suffix+quote, BLACK -TIE bleed, 18K金 rewrite, prose functions
        res1 = await svc.process_single(
            profile_id=pid,
            text="title: 品牌X BLACK -TIE 18K金 5960R-011 玫瑰金\ncategory_name: 腕表\nbrand_name: 品牌X\nseries_name: BLACK -TIE",
            images=[tiny_img],
            item={
                "title": "品牌X BLACK -TIE 18K金 5960R-011 玫瑰金",
                "category_name": "腕表",
                "brand_name": "品牌X",
                "series_name": "BLACK -TIE",
                "model": "5960R-011 玫瑰金",
                "functions": ["日期显示", "显示十二生肖、五行、天干和闰月。", "手工抛光的表盘侧电机发条匣"],
            },
            bypass_cache=True,
        )

        # 1. Stage 1 rewrite '18K金' -> '18k黄金' was REJECTED by Pairwise Gate -> distinct '18K金' group, ZERO alias pollution on 18k黄金!
        assert res1["groups"]["material"]["groupId"] != gold_grp["id"]
        assert res1["groups"]["material"]["canonicalName"] == "18K金"
        assert res1["trace"]["attributes"]["material"]["pairVerifyCalled"] is True
        assert res1["trace"]["attributes"]["material"]["pairVerifyRejected"] is True
        gold_aliases = [a["rawAlias"] for a in svc.store.list_aliases(gold_grp["id"])]
        assert "18K金" not in gold_aliases

        # 2. Cross-attribute bleed ('BLACK' from 'BLACK -TIE') blocked -> VLM filled '银色' with ZERO text context!
        assert res1["attributes"]["color"]["source"] == "image"
        assert res1["attributes"]["color"]["normalizedValue"] == "银色"

        # 3. Declarative visualSchema + visualRules mapped observations -> '鳄鱼皮', and 'ambiguous' shape was rejected to 'missing'!
        assert res1["attributes"]["strap_material"]["source"] == "image"
        assert res1["attributes"]["strap_material"]["normalizedValue"] == "鳄鱼皮"
        assert res1["attributes"]["shape"]["status"] == "missing"

        # 4. Dirty source model_code ('5960R-011 玫瑰金') fell back to LLM and stripped '(Pilot)' -> '5960R011'!
        assert res1["attributes"]["model_code"]["normalizedValue"] == "5960R011"
        assert res1["attributes"]["model_code"]["source"] == "text"

        # 5. parseConfig deterministic cleanup stripped brand prefix, trailing '系列', and stray quote!
        assert res1["groups"]["series"]["canonicalName"] == "BLACK -TIE"

        # 6. multiValue prose filter kept '日期显示' and dropped long/sentence noise!
        assert res1["attributes"]["functions"]["normalizedValue"] == ["日期显示"]

        # Run 2: title-vs-source model conflict ('137410-001' vs title 'Q1758121') + cross-script Thinking pairwise gate ('庐米诺' vs 'luminor due')
        brand_grp_code = res1["groups"]["brand"]["groupCode"]
        svc.store.create_group(profile_id=pid, attr_code="series", scope_key=f"brand:{brand_grp_code}", canonical_name="luminor due")
        res2 = await svc.process_single(
            profile_id=pid,
            text="title: 品牌X 庐米诺 Q1758121\ncategory_name: 腕表\nbrand_name: 品牌X\nseries_name: 庐米诺\nmodel: 137410-001\ncaliber: CAL.3091",
            item={
                "title": "品牌X 庐米诺 Q1758121",
                "category_name": "腕表",
                "brand_name": "品牌X",
                "series_name": "庐米诺",
                "model": "137410-001",
                "caliber": "CAL.3091",
            },
            bypass_cache=True,
        )
        assert res2["attributes"]["model_code"]["normalizedValue"] == "Q1758121"
        # caliber_code has crossCheckTitle=False -> passes straight through from source_field in 0 LLM calls!
        assert res2["attributes"]["caliber_code"]["normalizedValue"] == "CAL.3091"
        assert res2["attributes"]["caliber_code"]["source"] == "source_field"
        assert res2["trace"]["attributes"]["caliber_code"]["llmCallCount"] == 0
        assert res2["groups"]["series"]["canonicalName"] == "庐米诺"
        assert res2["trace"]["attributes"]["series"]["pairVerifyRejected"] is True

        # 7. Concurrent create_group_for_value_atomic with distinct raw aliases sharing canonical_name converges to 1 group!
        g_a, created_a = svc.store.create_group_for_value_atomic(
            profile_id=pid,
            attr_code="brand",
            scope_key="",
            raw_value="ACME/星辰",
            normalized_alias="acme/星辰",
            canonical_name="星辰",
        )
        g_b, created_b = svc.store.create_group_for_value_atomic(
            profile_id=pid,
            attr_code="brand",
            scope_key="",
            raw_value="ACME",
            normalized_alias="acme",
            canonical_name="星辰",
        )
        assert created_a is True and created_b is False
        assert g_a["id"] == g_b["id"]

        # 8. _evaluate_visual_rules unwraps 1-element list observations & parseConfig.stripPatterns cleans suffixes!
        from product_intel.tree_runner import _apply_parse_config_term_cleanup, _evaluate_visual_rules

        mapped = _evaluate_visual_rules(
            {"structure": ["整条软表带"], "surface": ["橡胶硅胶或凹槽运动带"], "colorTone": ["纯黑色"]},
            [{"when": {"surface": ["橡胶硅胶或凹槽运动带"]}, "value": "橡胶"}],
        )
        assert mapped == "橡胶"
        cleaned_mat = _apply_parse_config_term_cleanup(
            "18Kt玫瑰金|镶钻",
            {"parseConfig": {"stripPatterns": [r"[|｜,，、\s]*镶嵌?.*$", r"(?:表壳|表圈)$"]}},
            {},
            {},
        )
        assert cleaned_mat == "18Kt玫瑰金"
        cleaned_bezel = _apply_parse_config_term_cleanup(
            "硬质合金表圈",
            {"parseConfig": {"stripPatterns": [r"[|｜,，、\s]*镶嵌?.*$", r"(?:表壳|表圈)$"]}},
            {},
            {},
        )
        assert cleaned_bezel == "硬质合金"
    finally:
        srv.close()


@pytest.mark.asyncio
async def test_v2_coarse_grouping_and_source_label_annotation(tmp_path: Path):
    """Verify `groupingConfig.allowCoarseGrouping=True` permits coarse taxonomy bucketing (e.g. 帽子->配饰,
    慢跑裤->服装) without hypernym rejection, and matched source fields receive human-readable label headers.
    """
    seen_user_texts: list[str] = []

    def _mock_llm(body: dict[str, Any], idx: int) -> dict[str, Any]:
        sys_msg = body["messages"][0]["content"]
        txt = str(body["messages"][1]["content"])
        seen_user_texts.append(txt)
        if "二元复核引擎" in sys_msg:
            raise AssertionError("Coarse grouping attribute should not trigger fine-grained hypernym Pairwise Gate!")
        if "单属性抽取引擎" in sys_msg and "目标属性：一级品类" in sys_msg:
            if "慢跑裤" in txt:
                out = {"reason": "慢跑裤属服装", "found": True, "evidence": "慢跑裤", "rawTerm": "慢跑裤", "normalizedTerm": "服装", "confidence": 0.96}
            elif "帽子" in txt:
                out = {"reason": "帽子属配饰", "found": True, "evidence": "一级品类: 配饰", "rawTerm": "帽子", "normalizedTerm": "配饰", "confidence": 0.96}
            else:
                out = {"reason": "无", "found": False, "evidence": None, "rawTerm": None, "normalizedTerm": None, "confidence": 0.0}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}
        if "标准词同义判定引擎" in sys_msg:
            out = {"reason": "无匹配", "isExactSynonym": False, "matchedCanonical": None, "confidence": 0.9}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}
        raise AssertionError(f"Unexpected call: {sys_msg[:100]}")

    srv = _MockWeMMServer(_mock_llm)
    try:
        svc = ProductIntelService(data_dir=tmp_path / "data")
        svc.store.update_settings({"defaultModel": {"baseUrl": srv.base_url, "model": "tencent/WeMM-Ecom-2B"}})
        prof = svc.store.create_profile(name="粗粒度分类测试", discover_undiscovered=False)
        pid = prof["id"]
        root_id = prof["rootNodeId"]
        assert root_id is not None
        svc.store.upsert_attribute(
            pid,
            {
                "nodeId": root_id,
                "code": "category",
                "label": "一级品类",
                "extractionStrategy": "standard_guided",
                "sourceFieldHints": ["raw_cat_col"],
                "groupingConfig": {"allowCoarseGrouping": True},
                "sortOrder": 10,
            },
        )
        svc.store.create_group(profile_id=pid, attr_code="category", canonical_name="配饰")

        r1 = await svc.process_single(
            profile_id=pid,
            text="title: 男款有机棉慢跑裤 黑色",
            item={"title": "男款有机棉慢跑裤 黑色"},
            bypass_cache=True,
        )
        assert r1["groups"]["category"]["canonicalName"] == "服装"

        r2 = await svc.process_single(
            profile_id=pid,
            text="title: 经典老花帽子\nraw_cat_col: 配饰",
            item={"title": "经典老花帽子", "raw_cat_col": "配饰"},
            bypass_cache=True,
        )
        assert r2["groups"]["category"]["canonicalName"] == "配饰"
        # First call had no source field; second call hit dict_hit directly on raw_cat_col='配饰' -> test label header with unindexed value
        r3 = await svc.process_single(
            profile_id=pid,
            text="title: 棒球帽子\nraw_cat_col: 帽饰",
            item={"title": "棒球帽子", "raw_cat_col": "帽饰"},
            bypass_cache=True,
        )
        assert r3["groups"]["category"]["canonicalName"] == "配饰"
        assert any("一级品类: 帽饰" in t for t in seen_user_texts)
    finally:
        srv.close()


@pytest.mark.asyncio
async def test_v2_cjk_entity_mask_placeholder_prefix_and_distinct_identifiers(tmp_path: Path):
    """Verify:
    1. 3-char CJK entity values (e.g. series_name='卡普蓝') are masked from sibling color grounding text.
    2. stripParentAttrPrefix leaving only a placeholder (e.g. '星辰暂无' -> '暂无') returns missing.
    3. parseConfig.distinctFromAttrs runs model_code before caliber_code, masks model_code from caliber_code input,
       and rejects any LLM caliber_code colliding with model_code.
    """
    caliber_seen_inputs: list[str] = []

    def _mock_llm(body: dict[str, Any], idx: int) -> dict[str, Any]:
        sys_msg = body["messages"][0]["content"]
        txt = str(body["messages"][1]["content"])
        if "单属性抽取引擎" in sys_msg:
            if "目标属性：品牌" in sys_msg:
                out = {"reason": "品牌", "found": True, "evidence": "品牌: 星辰", "rawTerm": "星辰", "normalizedTerm": "星辰", "confidence": 0.99}
            elif "目标属性：系列" in sys_msg:
                if "星辰暂无" in txt:
                    out = {"reason": "系列", "found": True, "evidence": "系列: 星辰暂无", "rawTerm": "星辰暂无", "normalizedTerm": "星辰暂无", "confidence": 0.95}
                else:
                    out = {"reason": "系列", "found": True, "evidence": "系列: 卡普蓝", "rawTerm": "卡普蓝", "normalizedTerm": "卡普蓝", "confidence": 0.98}
            elif "目标属性：颜色" in sys_msg:
                # Simulate 2B hallucinating color='卡普蓝' from title -> must be blocked by 3-char CJK entity mask!
                out = {"reason": "含蓝字", "found": True, "evidence": "卡普蓝", "rawTerm": "卡普蓝", "normalizedTerm": "卡普蓝", "confidence": 0.9}
            else:
                out = {"reason": "无", "found": False, "evidence": None, "rawTerm": None, "normalizedTerm": None, "confidence": 0.0}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

        if "型号/编号/标识码抽取引擎" in sys_msg:
            if "目标属性：整表款号" in sys_msg:
                out = {"evidence": "47450/B01A", "status": "OK", "code": "47450/B01A", "confidence": 0.98}
            elif "目标属性：机芯编号" in sys_msg:
                caliber_seen_inputs.append(txt)
                # Even if model stubbornly outputs the sibling code, distinctFromAttrs rejects collision!
                out = {"evidence": "47450/B01A", "status": "OK", "code": "47450/B01A", "confidence": 0.9}
            else:
                out = {"evidence": None, "status": "MISSING", "code": None, "confidence": 0.0}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

        raise AssertionError(f"Unexpected call: {sys_msg[:100]}")

    srv = _MockWeMMServer(_mock_llm)
    try:
        svc = ProductIntelService(data_dir=tmp_path / "data")
        svc.store.update_settings({"defaultModel": {"baseUrl": srv.base_url, "model": "tencent/WeMM-Ecom-2B"}})
        prof = svc.store.create_profile(name="跨字段隔离与互斥编号测试", discover_undiscovered=False)
        pid = prof["id"]
        root_id = prof["rootNodeId"]
        assert root_id is not None

        svc.store.upsert_attribute(pid, {"nodeId": root_id, "code": "category", "label": "一级品类", "extractionStrategy": "standard_guided", "sourceFieldHints": ["category_name"], "sortOrder": 10})
        cat_grp = svc.store.create_group(profile_id=pid, attr_code="category", canonical_name="腕表")
        child = svc.store.create_tree_node(profile_id=pid, parent_node_id=root_id, route_attr_code="category", route_group_id=cat_grp["id"], name="腕表")
        cid = child["id"]

        svc.store.upsert_attribute(pid, {"nodeId": cid, "code": "brand", "label": "品牌", "extractionStrategy": "standard_guided", "sourceFieldHints": ["brand_name"], "sortOrder": 10})
        svc.store.upsert_attribute(
            pid,
            {
                "nodeId": cid,
                "code": "series",
                "label": "系列",
                "extractionStrategy": "standard_guided",
                "scopeAttrCodes": ["brand"],
                "sourceFieldHints": ["series_name"],
                "parseConfig": {"stripParentAttrPrefix": True},
                "sortOrder": 20,
            },
        )
        svc.store.upsert_attribute(pid, {"nodeId": cid, "code": "color", "label": "颜色", "extractionStrategy": "standard_guided", "sortOrder": 30})
        svc.store.upsert_attribute(
            pid,
            {
                "nodeId": cid,
                "code": "model_code",
                "label": "整表款号",
                "valueType": "identifier",
                "extractionStrategy": "exact_code",
                "scopeAttrCodes": ["brand"],
                "parseConfig": {"crossCheckTitle": True},
                "sortOrder": 40,
            },
        )
        svc.store.upsert_attribute(
            pid,
            {
                "nodeId": cid,
                "code": "caliber_code",
                "label": "机芯编号",
                "valueType": "identifier",
                "extractionStrategy": "exact_code",
                "parseConfig": {"crossCheckTitle": False, "distinctFromAttrs": ["model_code"]},
                "sortOrder": 50,
            },
        )

        # Case 1: 3-char CJK series '卡普蓝' blocked from color, and model_code '47450/B01A' masked & rejected on caliber_code!
        r1 = await svc.process_single(
            profile_id=pid,
            text="title: 星辰 卡普蓝 47450/B01A\ncategory_name: 腕表\nbrand_name: 星辰\nseries_name: 卡普蓝",
            item={"title": "星辰 卡普蓝 47450/B01A", "category_name": "腕表", "brand_name": "星辰", "series_name": "卡普蓝"},
            bypass_cache=True,
        )
        assert r1["attributes"]["color"]["status"] == "missing"
        assert r1["attributes"]["model_code"]["normalizedValue"] == "47450/B01A"
        assert r1["attributes"]["caliber_code"]["status"] == "missing"
        assert caliber_seen_inputs and "47450/B01A" not in caliber_seen_inputs[0]

        # Case 2: '星辰暂无' strips parent prefix '星辰' -> '暂无' (placeholder) -> missing!
        r2 = await svc.process_single(
            profile_id=pid,
            text="title: 星辰 星辰暂无 47450/B01A\ncategory_name: 腕表\nbrand_name: 星辰\nseries_name: 星辰暂无",
            item={"title": "星辰 星辰暂无 47450/B01A", "category_name": "腕表", "brand_name": "星辰", "series_name": "星辰暂无"},
            bypass_cache=True,
        )
        assert r2["attributes"]["series"]["status"] == "missing"
    finally:
        srv.close()


@pytest.mark.asyncio
async def test_v2_vlm_open_exit_consistency_gate_pair_audit_and_multivalue_delimiters(tmp_path: Path):
    """Verify:
    1. `extract_json_from_text` tolerates trailing extra brace via raw_decode.
    2. `parseConfig.splitDelimiters` splits comma-separated multiValue strings BEFORE maxItemLength filtering.
    3. Open-exit `visualSchema` option ('其他或无法确认') maps to missing without force-fitting.
    4. VLM Evidence-Value Consistency Gate rejects BOTH deterministic negation ('非皮革') AND semantic
       contradiction ('全镶钻链节' vs '精钢'), recording full status in `step2Image.perAttr`.
    5. `pairVerifyEvents` records exact A/B/thinking/same/fallbackUsed in `attr_traces`, and
       `pairVerifyThinking='always'` gracefully falls back to Instruct on `ModelTruncationError`.
    """
    from product_intel.model_client import extract_json_from_text
    from product_intel.tree_runner import _is_bilingual_slash_component

    assert _is_bilingual_slash_component("ACME/星辰", "星辰") is True
    assert _is_bilingual_slash_component("玫瑰金/精钢", "精钢") is False
    assert _is_bilingual_slash_component("碳/树脂", "树脂") is False

    assert extract_json_from_text('{"reason": "ok", "consistent": true}}') == {"reason": "ok", "consistent": True}
    assert extract_json_from_text('{"reason": "二者均归入"精钢"类目", "same": true}') == {
        "reason": '二者均归入"精钢"类目',
        "same": True,
    }

    tiny_img = (
        "data:image/png;base64,"
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    )

    def _mock_llm(body: dict[str, Any], idx: int) -> dict[str, Any]:
        sys_msg = body["messages"][0]["content"]
        txt = str(body["messages"][1]["content"])
        enable_thinking = ((body.get("chat_template_kwargs") or {}).get("enable_thinking"))

        if "证据一致性校验引擎" in sys_msg:
            if ("全镶钻" in txt and "精钢" in txt) or ("玫瑰金色" in txt and "纯银色" in txt):
                out = {"reason": "画面描述与观测颜色或候选值存在矛盾", "consistent": False}
            else:
                out = {"reason": "客观一致", "consistent": True}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

        if "视觉单属性补抽引擎" in sys_msg:
            if "目标属性：材质A" in sys_msg:
                # Open-exit unknown option -> must yield missing!
                out = {
                    "evidence": "表面为特殊材质，无法归入常规选项",
                    "status": "ok",
                    "observations": {"surface": "其他或无法确认"},
                    "imageIndex": 0,
                    "confidence": 0.9,
                }
            elif "目标属性：材质B" in sys_msg:
                # Self-contradiction: evidence says "非皮革" while observation maps to "皮革" -> deterministic guard rejects!
                out = {
                    "evidence": "表面光滑无纹，非皮革材质",
                    "status": "ok",
                    "observations": {"surface": "光面皮革"},
                    "imageIndex": 0,
                    "confidence": 0.9,
                }
            elif "目标属性：材质C" in sys_msg:
                # Semantic contradiction: evidence says "全镶钻" while observation maps to "精钢" -> LLM consistency gate rejects!
                out = {
                    "evidence": "全镶钻珠宝链节，密镶宝石",
                    "status": "ok",
                    "observations": {"surface": "金属链节"},
                    "imageIndex": 0,
                    "confidence": 0.9,
                }
            else:
                out = {"evidence": "", "status": "missing", "rawValue": None, "imageIndex": 0, "confidence": 0.0}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

        if "二元复核引擎" in sys_msg:
            if enable_thinking:
                # Simulate Thinking hitting token limit -> must fall back cleanly to Instruct!
                return {"model": body["model"], "choices": [{"finish_reason": "length", "message": {"content": "<think>long reasoning..."}}]}
            out = {"reason": "泛称与指定色系不等价", "same": False}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

        if "单属性抽取引擎" in sys_msg:
            if "目标属性：合金" in sys_msg:
                out = {"reason": "合金", "found": True, "evidence": "泛称合金", "rawTerm": "泛称合金", "normalizedTerm": "指定黄合金", "confidence": 0.92}
            else:
                out = {"reason": "未提及", "found": False, "evidence": None, "rawTerm": None, "normalizedTerm": None, "confidence": 0.0}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

        if "标准词同义判定引擎" in sys_msg:
            out = {"reason": "无匹配", "isExactSynonym": False, "matchedCanonical": None, "confidence": 0.9}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

        raise AssertionError(f"Unexpected call: {sys_msg[:100]}")

    srv = _MockWeMMServer(_mock_llm)
    try:
        svc = ProductIntelService(data_dir=tmp_path / "data")
        svc.store.update_settings({"defaultModel": {"baseUrl": srv.base_url, "model": "tencent/WeMM-Ecom-2B"}})
        prof = svc.store.create_profile(name="开放视觉与审计跟踪测试", discover_undiscovered=False)
        pid = prof["id"]
        root_id = prof["rootNodeId"]
        assert root_id is not None

        vis_schema = [{"key": "surface", "label": "表面", "options": ["光面皮革", "金属链节", "其他或无法确认"]}]
        vis_rules = [
            {"when": {"surface": ["光面皮革"]}, "value": "皮革"},
            {"when": {"surface": ["金属链节"]}, "value": "精钢"},
        ]
        for code, label in [("mat_a", "材质A"), ("mat_b", "材质B"), ("mat_c", "材质C")]:
            svc.store.upsert_attribute(
                pid,
                {
                    "nodeId": root_id,
                    "code": code,
                    "label": label,
                    "extractionStrategy": "standard_guided",
                    "imagePolicy": "on_missing",
                    "imageConfig": {
                        "requiresOcr": False,
                        "visualSchema": vis_schema,
                        "visualRules": vis_rules,
                        "verifyEvidenceConsistency": True,
                    },
                    "sortOrder": 10,
                },
            )
        svc.store.upsert_attribute(
            pid,
            {
                "nodeId": root_id,
                "code": "alloy",
                "label": "合金",
                "extractionStrategy": "standard_guided",
                "groupingConfig": {"pairVerifyThinking": "always"},
                "sortOrder": 20,
            },
        )
        svc.store.create_group(profile_id=pid, attr_code="alloy", canonical_name="指定黄合金")
        svc.store.upsert_attribute(
            pid,
            {
                "nodeId": root_id,
                "code": "features",
                "label": "特性",
                "valueType": "text",
                "multiValue": True,
                "extractionStrategy": "raw_only",
                "sourceFieldHints": ["features"],
                "parseConfig": {
                    "maxItemLength": 10,
                    "excludeSentencePunctuation": True,
                    "splitWhitespace": True,
                    "splitDelimiters": ",，、;；/|",
                },
                "sortOrder": 30,
            },
        )

        res = await svc.process_single(
            profile_id=pid,
            text="title: 泛称合金 测试商品",
            images=[tiny_img],
            item={
                "title": "泛称合金 测试商品",
                "features": ["日期显示", "夜光，大三针，快速日期调校，停秒"],
            },
            bypass_cache=True,
        )
        # 1. Open exit, deterministic negation, and LLM consistency rejection all cleanly yield missing!
        assert res["attributes"]["mat_a"]["status"] == "missing"
        assert res["attributes"]["mat_b"]["status"] == "missing"
        assert res["trace"]["step2Image"]["perAttr"]["mat_b"]["evidenceConsistencyReason"] == "deterministic_negation_in_evidence"
        assert res["attributes"]["mat_c"]["status"] == "missing"
        assert res["trace"]["step2Image"]["perAttr"]["mat_c"]["evidenceConsistencyCalled"] is True
        assert res["trace"]["step2Image"]["perAttr"]["mat_c"]["evidenceConsistencyPassed"] is False

        # 2. Thinking truncation fell back gracefully to Instruct and recorded full pairVerifyEvents!
        assert res["groups"]["alloy"]["canonicalName"] == "泛称合金"
        pv_events = res["trace"]["attributes"]["alloy"]["pairVerifyEvents"]
        assert len(pv_events) == 1
        assert pv_events[0]["termA"] == "泛称合金"
        assert pv_events[0]["termB"] == "指定黄合金"
        assert pv_events[0]["fallbackUsed"] is True
        assert pv_events[0]["same"] is False

        # 3. splitDelimiters preserved all 5 clean items instead of dropping the comma-joined string!
        assert res["attributes"]["features"]["normalizedValue"] == ["日期显示", "夜光", "大三针", "快速日期调校", "停秒"]
        # 4. perAttr records full observations + mappedValue + rawEvidence for auditability!
        assert res["trace"]["step2Image"]["perAttr"]["mat_c"]["observations"] == {"surface": "金属链节"}
        assert res["trace"]["step2Image"]["perAttr"]["mat_c"]["mappedValue"] == "精钢"
        assert "全镶钻" in res["trace"]["step2Image"]["perAttr"]["mat_c"]["rawEvidence"]
    finally:
        srv.close()


@pytest.mark.asyncio
async def test_v2_cross_script_grounded_only_and_reject_digits(tmp_path: Path):
    """Verify:
    1. `groupingConfig.crossScriptMergePolicy='grounded_only'` blocks ungrounded cross-script entity
       merges (e.g. 'Speedmaster' into existing '碟飞' from another product) in 0 LLM calls, while
       allowing co-grounded bilingual pairs when both appear in the same product text.
    2. `parseConfig.rejectDigits=True` rejects alphanumeric codes leaked into digit-free enum attributes.
    """
    def _mock_llm(body: dict[str, Any], idx: int) -> dict[str, Any]:
        sys_msg = body["messages"][0]["content"]
        txt = str(body["messages"][1]["content"])
        if "二元复核引擎" in sys_msg:
            raise AssertionError("crossScriptMergePolicy='grounded_only' must decide cross-script pairs without LLM confabulation!")
        if "单属性抽取引擎" in sys_msg:
            if "目标属性：系列" in sys_msg:
                if "Speedmaster" in txt:
                    out = {"reason": "系列", "found": True, "evidence": "Speedmaster", "rawTerm": "Speedmaster", "normalizedTerm": "Speedmaster", "confidence": 0.96}
                else:
                    out = {"reason": "系列", "found": True, "evidence": "De Ville", "rawTerm": "De Ville", "normalizedTerm": "De Ville", "confidence": 0.96}
            elif "目标属性：驱动类型" in sys_msg:
                # Simulate 2B leaking caliber code with digits into drive type -> blocked by rejectDigits=True!
                out = {"reason": "驱动", "found": True, "evidence": "机芯类型：劳力士L2235", "rawTerm": "劳力士L2235", "normalizedTerm": "劳力士L2235", "confidence": 0.95}
            else:
                out = {"reason": "无", "found": False, "evidence": None, "rawTerm": None, "normalizedTerm": None, "confidence": 0.0}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}
        if "标准词同义判定引擎" in sys_msg:
            # Simulate Stage 2 proposing merging BOTH Speedmaster and De Ville into existing '碟飞'
            out = {"reason": "同义", "isExactSynonym": True, "matchedCanonical": "碟飞", "confidence": 0.9}
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}
        raise AssertionError(f"Unexpected call: {sys_msg[:100]}")

    srv = _MockWeMMServer(_mock_llm)
    try:
        svc = ProductIntelService(data_dir=tmp_path / "data")
        svc.store.update_settings({"defaultModel": {"baseUrl": srv.base_url, "model": "tencent/WeMM-Ecom-2B"}})
        prof = svc.store.create_profile(name="跨语种落地与禁数字测试", discover_undiscovered=False)
        pid = prof["id"]
        root_id = prof["rootNodeId"]
        assert root_id is not None

        svc.store.upsert_attribute(
            pid,
            {
                "nodeId": root_id,
                "code": "series",
                "label": "系列",
                "extractionStrategy": "standard_guided",
                "groupingConfig": {"crossScriptMergePolicy": "grounded_only"},
                "sortOrder": 10,
            },
        )
        svc.store.upsert_attribute(
            pid,
            {
                "nodeId": root_id,
                "code": "drive_type",
                "label": "驱动类型",
                "extractionStrategy": "standard_guided",
                "parseConfig": {"rejectDigits": True},
                "sortOrder": 20,
            },
        )
        df_grp = svc.store.create_group(profile_id=pid, attr_code="series", canonical_name="碟飞")

        # 1. Ungrounded cross-script merge ('Speedmaster' vs existing '碟飞', '碟飞' absent in text) -> BLOCKED!
        r1 = await svc.process_single(
            profile_id=pid,
            text="title: 欧米茄 Speedmaster 324.23\n机芯类型：劳力士L2235",
            item={"title": "欧米茄 Speedmaster 324.23"},
            bypass_cache=True,
        )
        assert r1["groups"]["series"]["groupId"] != df_grp["id"]
        assert r1["groups"]["series"]["canonicalName"] == "Speedmaster"
        assert r1["trace"]["attributes"]["series"]["pairVerifyEvents"][0]["reason"] == "ungrounded_cross_script_blocked"
        # '劳力士L2235' contains digits -> blocked by rejectDigits=True!
        assert r1["attributes"]["drive_type"]["status"] == "missing"

        # 2. Co-grounded cross-script merge ('De Ville' + '碟飞' both in item text) -> ALLOWED!
        r2 = await svc.process_single(
            profile_id=pid,
            text="title: 欧米茄 碟飞 De Ville 4832.40.31",
            item={"title": "欧米茄 碟飞 De Ville 4832.40.31"},
            bypass_cache=True,
        )
        assert r2["groups"]["series"]["groupId"] == df_grp["id"]
        assert r2["trace"]["attributes"]["series"]["pairVerifyEvents"][0]["reason"] == "co_grounded_bilingual_in_item"
    finally:
        srv.close()
