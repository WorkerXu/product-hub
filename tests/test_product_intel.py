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

        # Step 1: Text extraction
        if "Configured Attribute Schema" in sys_msg:
            txt = str(user_msg)
            if "ITEM_ALPHA_1" in txt:
                out = {
                    "attributes": {
                        "maker": {"rawValue": "星辰精密", "evidence": "星辰精密出品", "confidence": 0.96, "status": "ok"},
                        "series_code": {"rawValue": "zx-900", "evidence": "型号zx-900", "confidence": 0.95, "status": "ok"},
                        "finish_tone": {"rawValue": None, "evidence": "", "confidence": 0.0, "status": "missing"},
                        "body_size": {"rawValue": "12×8×5 cm", "evidence": "尺寸12×8×5 cm", "confidence": 0.92, "status": "ok"},
                        "caliber": {"rawValue": "420cm", "evidence": "口径420cm", "confidence": 0.9, "status": "ok"},
                    },
                    "discoveredAttributes": [
                        {
                            "suggestedCode": "waterproof_rating",
                            "suggestedLabel": "防水等级",
                            "rawValue": "IP68",
                            "evidence": "支持IP68级防护",
                            "reason": "高频技术参数",
                        },
                        {
                            "suggestedCode": "noise_promo_tag",
                            "suggestedLabel": "促销标签",
                            "rawValue": "限时秒杀",
                            "evidence": "限时秒杀",
                            "reason": "营销词",
                        },
                    ],
                }
            elif "ITEM_ALPHA_2" in txt:
                # Synonym maker ("星陈精密" -> pinyin matches "星辰精密"!) + same series_code in same brand
                out = {
                    "attributes": {
                        "maker": {"rawValue": "星陈精密", "evidence": "星陈精密", "confidence": 0.95, "status": "ok"},
                        "series_code": {"rawValue": "ZX900", "evidence": "ZX900", "confidence": 0.95, "status": "ok"},
                        "finish_tone": {"rawValue": "曜石黑", "evidence": "曜石黑机身", "confidence": 0.94, "status": "ok"},
                        "body_size": {"rawValue": "120×80×50 mm", "evidence": "120×80×50 mm", "confidence": 0.95, "status": "ok"},
                        "caliber": {"rawValue": "4.2cm", "evidence": "4.2cm", "confidence": 0.95, "status": "ok"},
                    },
                    "discoveredAttributes": [
                        {
                            "suggestedCode": "waterproof_rating",
                            "suggestedLabel": "防水等级",
                            "rawValue": "IP67",
                            "evidence": "IP67防护",
                            "reason": "高频技术参数",
                        },
                    ],
                }
            else:
                # ITEM_BETA_1: DIFFERENT maker ("天狼工控") with IDENTICAL series_code "ZX-900"!
                # Must stay isolated in a separate scope_key!
                out = {
                    "attributes": {
                        "maker": {"rawValue": "天狼工控", "evidence": "天狼工控", "confidence": 0.96, "status": "ok"},
                        "series_code": {"rawValue": "ZX-900", "evidence": "ZX-900", "confidence": 0.95, "status": "ok"},
                        "finish_tone": {"rawValue": "深空灰", "evidence": "深空灰", "confidence": 0.93, "status": "ok"},
                        "body_size": {"rawValue": "10×10×10 cm", "evidence": "10×10×10 cm", "confidence": 0.9, "status": "ok"},
                        "caliber": {"rawValue": "35mm", "evidence": "35mm", "confidence": 0.95, "status": "ok"},
                    },
                    "discoveredAttributes": [],
                }
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

        # Step 2: Visual image supplement (should ONLY fill triggered finish_tone!)
        if "Triggered Target Attributes" in sys_msg:
            assert "Report only text that is clearly legible" in sys_msg
            assert isinstance(user_msg, list)
            out = {
                "attributes": {
                    "finish_tone": {"rawValue": "深海蓝", "imageIndex": 0, "evidence": "机身呈深海蓝色", "confidence": 0.91, "status": "ok"},
                    # Attempt to overwrite non-triggered text field (engine MUST ignore this!)
                    "maker": {"rawValue": "HALLUCINATED_BRAND", "imageIndex": 0, "evidence": "fake", "confidence": 0.99, "status": "ok"},
                },
                "discoveredAttributes": [],
            }
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

        # Step 3a: Full catalog grouping (`dict_then_llm_full`)
        if "Active Groups Catalog" in sys_msg:
            u = json.loads(user_msg)
            val = u["value"]
            if val == "星陈精密":
                # Match existing maker group
                import re
                m = re.search(r'"groupCode":\s*"(MAKER_\d+)"', sys_msg)
                return {
                    "model": body["model"],
                    "choices": [{
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"decision": "MATCH", "groupCode": m.group(1), "confidence": 0.94, "reason": "同音拼写变体"})},
                    }],
                }
            return {
                "model": body["model"],
                "choices": [{
                    "finish_reason": "stop",
                    "message": {"content": json.dumps({"decision": "NEW", "canonicalName": val, "confidence": 0.92, "reason": "新实体"})},
                }],
            }

        # Step 3b: Recall grouping (`dict_then_recall_llm`)
        if "candidate-matching judge" in sys_msg:
            u = json.loads(user_msg)
            val = u["value"]
            cands = u.get("candidates") or []
            if val == "ZX900" and cands:
                # Return match to ZX-900 with high confidence
                return {
                    "model": body["model"],
                    "choices": [{
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"decision": "MATCH", "groupCode": cands[0]["groupCode"], "confidence": 0.96, "reason": "连字符写法一致"})},
                    }],
                }
            return {
                "model": body["model"],
                "choices": [{
                    "finish_reason": "stop",
                    "message": {"content": json.dumps({"decision": "NEW", "canonicalName": val, "confidence": 0.91, "reason": "新型号"})},
                }],
            }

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
                "embeddingModel": {
                    "enabled": True,
                    "baseUrl": srv.base_url,
                    "apiKey": "emb-secret-9999",
                    "model": "tencent/WeMM-Embedding",
                    "dimensions": 128,
                },
            }
        )
        # Verify API key masking on GET
        masked = svc.store.get_settings(include_secrets=False)
        assert masked["defaultModel"]["apiKey"] == ""
        assert masked["defaultModel"]["hasApiKey"] is True
        assert "***" in masked["defaultModel"]["apiKeyMasked"]

        # Create custom profile with ZERO hardcoded fields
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
        # Step 1 numeric out-of-range flagged unit_suspect while preserving rawValue
        assert res1["attributes"]["caliber"]["status"] == "unit_suspect"
        assert res1["attributes"]["caliber"]["rawValue"] == "420cm"
        # Step 1 composite split cm -> mm
        assert res1["attributes"]["body_size"]["parsedValue"]["length"]["value"] == 120.0
        # Step 2 image supplement filled finish_tone, did NOT overwrite maker!
        assert res1["trace"]["step2Image"]["triggered"] is True
        assert res1["trace"]["step2Image"]["budgetMode"] == "standard"
        assert res1["attributes"]["finish_tone"]["source"] == "image"
        assert res1["attributes"]["finish_tone"]["rawValue"] == "深海蓝"
        assert res1["attributes"]["maker"]["rawValue"] == "星辰精密"
        assert res1["attributes"]["maker"]["source"] == "text"
        # Step 3 grouping: maker active, series_code created_pending scoped under maker
        alpha_maker_code = res1["groups"]["maker"]["groupCode"]
        alpha_series_grp = res1["groups"]["series_code"]
        assert alpha_series_grp["scopeKey"] == f"maker:{alpha_maker_code}"
        assert alpha_series_grp["status"] == "pending"
        assert res1["trace"]["step3Grouping"]["series_code"]["path"] == "created_pending"

        # Approve pending series_code group so it enters active recall pool!
        approved = svc.store.approve_group(alpha_series_grp["groupId"])
        assert approved["status"] == "active"

        # Run ITEM_ALPHA_2: finish_tone present -> NO image supplement;
        # maker "星陈精密" matches "星辰精密" via dict_then_llm_full;
        # series_code "ZX900" recalls & matches "ZX-900" via dict_then_recall_llm!
        res2 = await svc.process_single(
            profile_id=pid,
            text="ITEM_ALPHA_2 星陈精密 ZX900 曜石黑机身 120×80×50 mm 4.2cm IP67防护",
            images=[img_data_url],
        )
        assert res2["trace"]["step2Image"]["triggered"] is False
        assert res2["groups"]["maker"]["groupCode"] == alpha_maker_code
        assert res2["trace"]["step3Grouping"]["maker"]["path"] == "llm_full"
        assert res2["groups"]["series_code"]["groupCode"] == alpha_series_grp["groupCode"]
        assert res2["trace"]["step3Grouping"]["series_code"]["path"] == "llm_recall"
        assert res2["trace"]["step3Grouping"]["series_code"]["recallStats"]["vectorUsed"] is True
        assert res2["attributes"]["caliber"]["status"] == "ok"
        assert res2["attributes"]["caliber"]["parsedValue"]["value"] == 42.0

        # Repeat ITEM_ALPHA_2 with bypassCache=True, persistResult=False -> value cache hit (0 LLM grouping calls!)
        chat_count_before = len(srv.chat_requests)
        res2_repeat = await svc.process_single(
            profile_id=pid,
            text="ITEM_ALPHA_2 星陈精密 ZX900 曜石黑机身 120×80×50 mm 4.2cm IP67防护",
            images=[img_data_url],
            persist_result=False,
            bypass_cache=True,
        )
        assert res2_repeat["itemId"] is None
        assert res2_repeat["trace"]["step3Grouping"]["maker"]["path"] == "cache_hit"
        assert res2_repeat["trace"]["step3Grouping"]["series_code"]["path"] == "cache_hit"
        # Only 1 LLM call (Step 1 text extraction), 0 grouping LLM calls!
        assert len(srv.chat_requests) == chat_count_before + 1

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
        # Looking up alias from old merged group transparently resolves to target!
        resolved_alias = svc.store.lookup_alias(pid, "finish_tone", "", "navyblue")
        assert resolved_alias is not None
        assert resolved_alias["id"] == target_finish["id"]
        assert resolved_alias["groupCode"] == target_finish["groupCode"]
        resolved_redirect = svc.store.resolve_group_redirect(extra_finish["id"])
        assert resolved_redirect is not None and resolved_redirect["id"] == target_finish["id"]

        # Verify open-schema Discovery Inbox aggregation, adoption, and ignore
        open_discs = svc.store.list_discoveries(profile_id=pid, status="open")
        by_code = {d["suggestedCode"]: d for d in open_discs}
        assert "waterproof_rating" in by_code
        assert by_code["waterproof_rating"]["occurrenceCount"] == 2
        assert set(by_code["waterproof_rating"]["sampleValues"]) == {"IP68", "IP67"}
        assert "noise_promo_tag" in by_code

        # Adopt waterproof_rating into formal profile attribute
        adopted = svc.store.adopt_discovery(
            by_code["waterproof_rating"]["id"],
            {
                "valueType": "enum",
                "groupingMode": "exact_dict",
                "extractionHint": "提取IP防护等级",
            },
        )
        assert adopted["discovery"]["status"] == "adopted"
        assert adopted["attribute"]["code"] == "waterproof_rating"
        updated_prof = svc.store.get_profile(pid)
        assert any(a["code"] == "waterproof_rating" for a in updated_prof["attributes"])

        # Ignore noise_promo_tag -> added to profile ignoredDiscoveryKeys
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
        assert (r_a[1] ^ r_b[1]) is True  # exactly one created, one won the race
    finally:
        srv.close()


@pytest.mark.asyncio
async def test_ocr_on_ambiguous_thinking_mode_and_strict_no_fuzzy_merge(tmp_path: Path):
    """Verify on_ambiguous + requiresOcr uses OCR pixel budget + Thinking sampling,
    and strictness='strict' prefers NEW over low-confidence fuzzy merge without embeddings."""
    large_img_url = _data_url(_make_png_bytes((2000, 1500), (220, 220, 220, 255)))

    def _mock_llm(body: dict[str, Any], idx: int) -> dict[str, Any]:
        sys_msg = body["messages"][0]["content"]
        if "Configured Attribute Schema" in sys_msg:
            txt = str(body["messages"][1]["content"])
            if "ITEM_OCR" in txt:
                # Identifier fails regex -> status='ambiguous' -> triggers on_ambiguous + requiresOcr!
                out = {
                    "attributes": {
                        "serial_tag": {"rawValue": "???", "evidence": "模糊标签", "confidence": 0.3, "status": "ambiguous"},
                    },
                    "discoveredAttributes": [],
                }
            else:
                out = {
                    "attributes": {
                        "serial_tag": {"rawValue": "AB-9992", "evidence": "AB-9992", "confidence": 0.96, "status": "ok"},
                    },
                    "discoveredAttributes": [],
                }
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out)}}]}

        if "Triggered Target Attributes" in sys_msg:
            # Must have used Thinking OCR sampling profile!
            assert body["presence_penalty"] == 2.0
            assert body["repetition_penalty"] == 1.05
            assert body["chat_template_kwargs"] == {"enable_thinking": True}
            out = {
                "attributes": {
                    "serial_tag": {"rawValue": "AB-9991", "imageIndex": 0, "evidence": "铭牌清晰可见 AB-9991", "confidence": 0.97, "status": "ok"},
                },
                "discoveredAttributes": [],
            }
            return {
                "model": body["model"],
                "choices": [{"finish_reason": "stop", "message": {"reasoning": "OCR checked", "content": json.dumps(out)}}],
            }

        # Candidate-matching judge returns low-confidence MATCH -> strict mode MUST override to NEW!
        if "candidate-matching judge" in sys_msg:
            u = json.loads(body["messages"][1]["content"])
            cands = u.get("candidates") or []
            return {
                "model": body["model"],
                "choices": [{
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps({
                            "decision": "MATCH",
                            "groupCode": cands[0]["groupCode"],
                            "confidence": 0.72,  # Below strict threshold 0.85!
                            "reason": "similar prefix",
                        })
                    },
                }],
            }
        raise AssertionError(f"Unexpected call: {sys_msg[:80]}")

    srv = _MockWeMMServer(_mock_llm)
    try:
        svc = ProductIntelService(data_dir=tmp_path / "data")
        # Embedding intentionally DISABLED -> verifies graceful lexical/alias fallback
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
                "groupingMode": "dict_then_recall_llm",
                "groupingConfig": {"strictness": "strict", "newGroupStatus": "active", "topK": 10},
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

        # 2. AB-9992 recalls AB-9991 via lexical/alias fallback (vectorUsed=False),
        # LLM returns low-confidence 0.72 MATCH -> strictness="strict" overrides to NEW!
        r2 = await svc.process_single(profile_id=prof["id"], text="ITEM_2 AB-9992", images=[])
        assert r2["trace"]["step3Grouping"]["serial_tag"]["recallStats"]["vectorUsed"] is False
        assert r2["trace"]["step3Grouping"]["serial_tag"]["path"] == "created_active"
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
        out = {
            "attributes": {
                "material": {"rawValue": "Titanium", "evidence": "Titanium case", "confidence": 0.95, "status": "ok"},
            },
            "discoveredAttributes": [
                {"suggestedCode": "warranty_years", "suggestedLabel": "质保年限", "rawValue": "5年", "evidence": "5年质保", "reason": "售后规格"}
            ],
        }
        return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}

    srv = _MockWeMMServer(_mock_llm)
    try:
        data_dir = tmp_path / "data"
        svc = ProductIntelService(data_dir=data_dir)
        svc.store.update_settings({"defaultModel": {"baseUrl": srv.base_url, "model": "tencent/WeMM-Ecom-2B"}})
        prof = svc.store.create_profile(name="Node Test Profile")
        svc.store.upsert_attribute(
            prof["id"],
            {"code": "material", "label": "材质", "valueType": "enum", "groupingMode": "exact_dict"},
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
        assert node_out["attributes"]["material"]["normalizedValue"] == "Titanium"
        assert node_out["groups"]["material"]["canonicalName"] == "Titanium"
        assert len(node_out["discoveredAttributes"]) == 1
        assert node_out["discoveredAttributes"][0]["suggestedCode"] == "warranty_years"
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
        sys_msg = body["messages"][0]["content"]
        user_msg = str(body["messages"][1]["content"])
        if "Configured Attribute Schema" in sys_msg:
            val = "Pro-A" if "Pro-A" in user_msg else "Pro-B"
            out = {
                "attributes": {
                    "sku_tag": {"rawValue": val, "evidence": val, "confidence": 0.95, "status": "ok"},
                },
                "discoveredAttributes": [
                    {"suggestedCode": "origin_country", "suggestedLabel": "产地", "rawValue": "德国", "evidence": "德国制造", "reason": "重要卖点"}
                ],
            }
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}]}
        return {
            "model": body["model"],
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"decision": "NEW", "canonicalName": "NEW", "confidence": 0.9})}}],
        }

    srv = _MockWeMMServer(_mock_llm)
    try:
        app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
        with TestClient(app) as tc:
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

            # Single-item run via backend REST API
            r_single = tc.post(
                "/desktop/product-intel/run-single",
                json={"profileId": pid, "text": "德国制造 Pro-A 工业模组", "persistResult": True},
            )
            assert r_single.status_code == 200
            single = r_single.json()
            assert single["attributes"]["sku_tag"]["normalizedValue"] == "Pro-A"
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
            assert items_resp["items"][0]["attributes"]["sku_tag"]["normalizedValue"] == "Pro-A"

            # Verify example-template optional helper endpoint works cleanly
            ex_resp = tc.post("/desktop/product-intel/profiles/example-template")
            assert ex_resp.status_code == 201
            assert len(ex_resp.json()["attributes"]) >= 4
    finally:
        srv.close()


@pytest.mark.asyncio
async def test_live_hardening_cjk_slug_evidence_unit_and_strict_identifier_guard(tmp_path: Path):
    """Regression suite for 3 real-world WeMM-Ecom-2B findings:
    1. CJK discovered attribute labels transliterate via pinyin instead of colliding on 'discovered'.
    2. Bare numeric rawValue recovers its original unit from evidence (e.g. 33 + '33cm' -> 330mm unit_suspect).
    3. Strict identifier grouping rejects unrelated model codes (W6920046 vs 64FDX) even if LLM hallucinates MATCH.
    """
    from product_intel.parsers import slugify_code

    assert slugify_code("表带材质", fallback="discovered") == "biao_dai_cai_zhi"
    assert slugify_code("防水深度", fallback="discovered") == "fang_shui_shen_du"
    assert slugify_code("表带材质") != slugify_code("防水深度")

    def _mock_llm(body: dict[str, Any], idx: int) -> dict[str, Any]:
        sys_msg = body["messages"][0]["content"]
        if "Configured Attribute Schema" in sys_msg:
            txt = str(body["messages"][1]["content"])
            if "64fdx" in txt:
                out = {
                    "attributes": {
                        "diameter": {"rawValue": 33, "evidence": "33cm", "confidence": 1.0, "status": "ok"},
                        "model_no": {"rawValue": "64fdx", "evidence": "64fdx", "confidence": 1.0, "status": "ok"},
                    },
                    "discoveredAttributes": [
                        {"suggestedCode": "表带材质", "suggestedLabel": "表带材质", "rawValue": "鳄鱼皮", "evidence": "鳄鱼皮表带", "reason": "重要特征"},
                        {"suggestedCode": "防水深度", "suggestedLabel": "防水深度", "rawValue": "30米", "evidence": "30米防水", "reason": "重要特征"},
                    ],
                }
            else:
                out = {
                    "attributes": {
                        "diameter": {"rawValue": "33mm", "evidence": "33mm", "confidence": 1.0, "status": "ok"},
                        "model_no": {"rawValue": "W6920046", "evidence": "W6920046", "confidence": 1.0, "status": "ok"},
                    },
                    "discoveredAttributes": [],
                }
            return {"model": body["model"], "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out)}}]}

        if "candidate-matching judge" in sys_msg:
            # Simulate a 2B hallucinated MATCH with confidence=1.0 on completely unrelated model codes
            u = json.loads(body["messages"][1]["content"])
            cands = u.get("candidates") or []
            return {
                "model": body["model"],
                "choices": [{
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps({
                            "decision": "MATCH",
                            "groupCode": cands[0]["groupCode"],
                            "confidence": 1.0,
                            "reason": "hallucinated match",
                        })
                    },
                }],
            }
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
                "groupingMode": "none",
            },
        )
        svc.store.upsert_attribute(
            prof["id"],
            {
                "code": "model_no",
                "label": "型号",
                "valueType": "identifier",
                "parseConfig": {"stripSpaces": True, "stripPunctuation": True, "uppercase": True},
                "groupingMode": "dict_then_recall_llm",
                "groupingConfig": {"strictness": "strict", "newGroupStatus": "active", "topK": 15},
            },
        )

        r1 = await svc.process_single(profile_id=prof["id"], text="卡地亚 33cm 64fdx 鳄鱼皮表带 30米防水", images=[])
        assert r1["attributes"]["diameter"]["rawValue"] == "33cm"
        assert r1["attributes"]["diameter"]["normalizedValue"] == "330mm"
        assert r1["attributes"]["diameter"]["status"] == "unit_suspect"
        disc_codes = {d["suggestedCode"] for d in r1["discoveredAttributes"]}
        assert disc_codes == {"biao_dai_cai_zhi", "fang_shui_shen_du"}
        g1 = r1["groups"]["model_no"]["groupCode"]

        # Unrelated model W6920046 must NOT recall or merge into 64FDX
        r2 = await svc.process_single(profile_id=prof["id"], text="卡地亚 33mm W6920046", images=[])
        assert r2["groups"]["model_no"]["groupCode"] != g1
        assert r2["trace"]["step3Grouping"]["model_no"]["llmCalled"] is False
    finally:
        srv.close()


def test_product_intel_group_edit_batch_delete_and_dataset_fields_api(tmp_path: Path):
    """Verify group canonicalName/code editing, duplicate code 422, batch delete, and dataset fields auto-discovery."""
    from fastapi.testclient import TestClient
    import backend.server as backend_server

    app = backend_server.create_desktop_app(data_dir=tmp_path / "pi_api_data", dist_dir=Path(__file__).resolve().parents[1] / "dist-web")
    with TestClient(app) as client:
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

