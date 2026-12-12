"""OpenAI-compatible LLM & Embedding client tuned for WeMM-Ecom & WeMM-Embedding.

Implements:
- Default + optional Advanced LLM routing + optional Matryoshka Embedding profile
- Official WeMM-Ecom sampling profiles:
  * Instruct structured mode (presence_penalty=0.0, enable_thinking=False)
  * Thinking OCR/entity mode (presence_penalty=2.0, repetition_penalty=1.05, enable_thinking=True)
- Dual reasoning parsing (`message.reasoning` / `message.reasoning_content` AND `</think>` fallback)
- Strict truncation guard (`finish_reason == "length"` or empty final content -> retry once with higher token budget)
- Prefix-cache friendly message ordering (static system prompt + schema/catalog at top, dynamic item at bottom)
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
import time
from typing import Any, Literal

import httpx

from product_intel.llm_replay import (
    LLMReplayStore,
    ReplayMode,
    compute_chat_request_hash,
    resolve_replay_config,
)
from product_intel.schemas import (
    DEFAULT_MODEL_SETTINGS,
    WEMM_INSTRUCT_STRUCTURED_SAMPLING,
    WEMM_THINKING_OCR_SAMPLING,
)


class ModelClientError(RuntimeError):
    """Base error raised on LLM/Embedding transport or protocol failures."""


class ModelTruncationError(ModelClientError):
    """Raised when generation stops with finish_reason='length' or empty/unclosed answer."""


class ModelReplayMissError(ModelClientError):
    """Raised in replay mode when a canonicalized chat request is not found in the cassette."""


@dataclass(slots=True)
class ChatCompletionResult:
    content: str
    reasoning: str
    parsedJson: Any
    model: str
    tier: Literal["default", "advanced"]
    thinkingMode: bool
    finishReason: str
    retriedForTruncation: bool
    usage: dict[str, Any]
    latencyMs: float
    requestPayload: dict[str, Any]
    logprobs: list[dict[str, Any]] | None = None


def _normalize_base_url(base_url: str) -> str:
    clean = str(base_url or "").strip().rstrip("/")
    if not clean:
        raise ModelClientError("Model baseUrl is not configured.")
    return clean


def split_reasoning_and_content(
    raw_content: str | None,
    *,
    parsed_reasoning: str | None = None,
    thinking_expected: bool = False,
) -> tuple[str, str]:
    """Extract (reasoning, final_content) supporting both --reasoning-parser and raw </think> tags."""
    reasoning_parts: list[str] = []
    if parsed_reasoning and parsed_reasoning.strip():
        reasoning_parts.append(parsed_reasoning.strip())

    text = raw_content or ""
    if "</think>" in text:
        before, _, after = text.partition("</think>")
        inner = before.strip()
        if inner.startswith("<think>"):
            inner = inner[len("<think>"):].strip()
        if inner:
            reasoning_parts.append(inner)
        final_text = after.strip()
    elif "<think>" in text:
        # Unclosed <think> block means generation ran out of tokens during thinking!
        raise ModelTruncationError("Generation ended inside an unclosed <think> block.")
    else:
        final_text = text.strip()

    if not final_text:
        raise ModelTruncationError(
            "Model returned empty final content"
            + (" (thinking mode enabled)" if thinking_expected else "")
            + "."
        )
    return "\n\n".join(reasoning_parts), final_text


def _repair_unescaped_inner_quotes(candidate: str) -> str:
    """Best-effort repair for LLM JSON strings containing unescaped ASCII double quotes
    (e.g. `{"reason": "均归入"精钢"类目", "same": true}`). Only used after standard parsing fails.
    """
    out: list[str] = []
    in_str = False
    escaped = False
    n = len(candidate)
    for i, ch in enumerate(candidate):
        if escaped:
            out.append(ch)
            escaped = False
            continue
        if ch == "\\" and in_str:
            out.append(ch)
            escaped = True
            continue
        if ch == '"':
            if not in_str:
                in_str = True
                out.append(ch)
            else:
                # Look ahead to next non-whitespace char: a closing quote must precede JSON structural punctuation
                j = i + 1
                while j < n and candidate[j] in " \t\r\n":
                    j += 1
                if j >= n or candidate[j] in ",}]:":
                    in_str = False
                    out.append(ch)
                else:
                    out.append('\\"')
        else:
            out.append(ch)
    return "".join(out)


def extract_json_from_text(text: str) -> Any:
    """Parse JSON object/array from model output, tolerating fenced markdown blocks."""
    cleaned = (text or "").strip()
    if not cleaned:
        raise ModelClientError("Empty model output; cannot parse JSON.")

    # Direct parse first
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass

    # Fenced ```json ... ``` or ``` ... ```
    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned, flags=re.IGNORECASE)
    if fence_match:
        candidate = fence_match.group(1).strip()
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            pass

    # Balanced outermost { ... } or [ ... ]
    for open_ch, close_ch in (("{", "}"), ("[", "]")):
        start = cleaned.find(open_ch)
        end = cleaned.rfind(close_ch)
        if start != -1 and end > start:
            candidate = cleaned[start : end + 1]
            try:
                return json.loads(candidate)
            except json.JSONDecodeError:
                pass
            # Retry after escaping stray unescaped quotes inside string values
            try:
                return json.loads(_repair_unescaped_inner_quotes(candidate))
            except json.JSONDecodeError:
                pass
        # Tolerate trailing extra brace/text (e.g. `{"consistent": true}}`) via streaming raw_decode
        if start != -1:
            for src in (cleaned[start:], _repair_unescaped_inner_quotes(cleaned[start:])):
                try:
                    obj, _ = json.JSONDecoder().raw_decode(src)
                    if isinstance(obj, (dict, list)):
                        return obj
                except json.JSONDecodeError:
                    continue

    raise ModelClientError(f"Failed to parse JSON from model output: {cleaned[:280]}")


def _l2_normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 1e-12:
        return vec
    return [v / norm for v in vec]


class ModelClient:
    """OpenAI-compatible async HTTP client for WeMM-Ecom & WeMM-Embedding."""

    def __init__(
        self,
        settings: dict[str, Any] | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        replay_mode: str | None = None,
        replay_db_path: str | Path | None = None,
        pool_transport: bool = False,
    ) -> None:
        self._settings = settings or DEFAULT_MODEL_SETTINGS
        self._transport = transport
        self._pool_transport = bool(pool_transport)
        self._shared_client: httpx.AsyncClient | None = None
        try:
            self._replay_mode, self._replay_db_path = resolve_replay_config(
                mode=replay_mode,
                db_path=replay_db_path,
            )
        except ValueError as exc:
            raise ModelClientError(str(exc)) from exc
        self._replay_store: LLMReplayStore | None = None
        if self._replay_mode == "record" and self._replay_db_path is not None:
            self._replay_store = LLMReplayStore(self._replay_db_path, read_only=False)
        elif self._replay_mode == "replay" and self._replay_db_path is not None:
            self._replay_store = LLMReplayStore(self._replay_db_path, read_only=True)

    @property
    def replay_mode(self) -> ReplayMode:
        return self._replay_mode

    @property
    def replay_db_path(self) -> Path | None:
        return self._replay_db_path

    async def aclose(self) -> None:
        try:
            if self._shared_client is not None:
                try:
                    await self._shared_client.aclose()
                finally:
                    self._shared_client = None
        finally:
            if self._replay_store is not None:
                self._replay_store.close()

    def has_secondary_model(self) -> bool:
        adv_cfg = self._settings.get("advancedModel") or {}
        return bool(
            adv_cfg.get("enabled")
            and str(adv_cfg.get("baseUrl") or "").strip()
            and str(adv_cfg.get("model") or "").strip()
        )

    def update_settings(self, settings: dict[str, Any]) -> None:
        self._settings = settings

    @property
    def settings(self) -> dict[str, Any]:
        return self._settings

    def _resolve_chat_endpoint(
        self,
        tier: Literal["default", "advanced"] = "default",
        override: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], Literal["default", "advanced"]]:
        default_cfg = dict(DEFAULT_MODEL_SETTINGS["defaultModel"])
        default_cfg.update(self._settings.get("defaultModel") or {})

        if tier == "advanced":
            adv_cfg = dict(DEFAULT_MODEL_SETTINGS["advancedModel"])
            adv_cfg.update(self._settings.get("advancedModel") or {})
            if adv_cfg.get("enabled") and str(adv_cfg.get("baseUrl") or "").strip() and str(adv_cfg.get("model") or "").strip():
                cfg = adv_cfg
                resolved_tier: Literal["default", "advanced"] = "advanced"
            else:
                cfg = default_cfg
                resolved_tier = "default"
        else:
            cfg = default_cfg
            resolved_tier = "default"

        if override:
            for k, v in override.items():
                if v is not None:
                    cfg[k] = v
        return cfg, resolved_tier

    def is_embedding_configured(self) -> bool:
        emb = self._settings.get("embeddingModel") or {}
        return bool(
            emb.get("enabled")
            and str(emb.get("baseUrl") or "").strip()
            and str(emb.get("model") or "").strip()
        )

    def build_sampling_profile(
        self,
        *,
        thinking: bool = False,
        sampling_override: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return OpenAI-compatible sampling kwargs (defaulting to WeMM-Ecom profiles with optional per-mode overrides)."""
        base = dict(WEMM_THINKING_OCR_SAMPLING if thinking else WEMM_INSTRUCT_STRUCTURED_SAMPLING)
        override = sampling_override or {}
        # Guard: apply instruct overrides only when thinking=False, and thinking overrides only when
        # thinking=True & override explicitly targets thinking mode; never let override flip the requested mode.
        if (not thinking) or bool(override.get("enable_thinking")):
            for key, val in override.items():
                if key == "enable_thinking" or val is None:
                    continue
                base[key] = val

        enable_thinking = bool(thinking)
        return {
            "temperature": float(base["temperature"]),
            "top_p": float(base["top_p"]),
            "presence_penalty": float(base["presence_penalty"]),
            "extra_body": {
                "top_k": int(base["top_k"]),
                "min_p": float(base["min_p"]),
                "repetition_penalty": float(base["repetition_penalty"]),
                "chat_template_kwargs": {"enable_thinking": enable_thinking},
            },
        }

    def build_chat_request_body(
        self,
        *,
        messages: list[dict[str, Any]],
        model: str,
        max_completion_tokens: int,
        thinking: bool = False,
        sampling_override: dict[str, Any] | None = None,
        response_format: dict[str, Any] | None = None,
        logprobs: bool = False,
        top_logprobs: int = 0,
        temperature_override: float | None = None,
    ) -> dict[str, Any]:
        """Build JSON body for OpenAI-compatible /chat/completions (vLLM / SGLang)."""
        sampling = self.build_sampling_profile(thinking=thinking, sampling_override=sampling_override)
        extra_body = sampling["extra_body"]
        temp_val = float(temperature_override) if temperature_override is not None else sampling["temperature"]
        # vLLM & SGLang OpenAI-compatible servers accept extra_body keys merged at top level
        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "max_completion_tokens": int(max_completion_tokens),
            "temperature": temp_val,
            "top_p": sampling["top_p"],
            "presence_penalty": sampling["presence_penalty"],
            "top_k": extra_body["top_k"],
            "min_p": extra_body["min_p"],
            "repetition_penalty": extra_body["repetition_penalty"],
            "chat_template_kwargs": dict(extra_body["chat_template_kwargs"]),
        }
        if response_format is not None:
            body["response_format"] = response_format
        if logprobs:
            body["logprobs"] = True
            if top_logprobs > 0:
                body["top_logprobs"] = int(top_logprobs)
        return body

    def build_prefix_cached_messages(
        self,
        *,
        static_system_prompt: str,
        user_content: str | list[dict[str, Any]],
        enable_prefix_cache_ordering: bool | None = None,
    ) -> list[dict[str, Any]]:
        """Order static system/schema prompt first and dynamic single-product input last."""
        use_prefix = (
            bool((self._settings.get("defaultModel") or {}).get("enablePrefixCacheOrdering", True))
            if enable_prefix_cache_ordering is None
            else bool(enable_prefix_cache_ordering)
        )
        if use_prefix:
            return [
                {"role": "system", "content": static_system_prompt},
                {"role": "user", "content": user_content},
            ]
        # Fallback combined single user message when explicitly disabled
        if isinstance(user_content, list):
            return [{"role": "user", "content": [{"type": "text", "text": static_system_prompt}, *user_content]}]
        return [{"role": "user", "content": f"{static_system_prompt}\n\n{user_content}"}]

    def _make_async_client(self, timeout: float) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {
            "timeout": timeout,
            "trust_env": False,
            "limits": httpx.Limits(max_connections=96, max_keepalive_connections=64),
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.AsyncClient(**kwargs)

    def _get_pooled_client(self, timeout: float) -> tuple[httpx.AsyncClient, bool]:
        """Return (client, should_close). Uses persistent pool when no mock transport is injected (or pool_transport=True)."""
        if self._transport is not None and not self._pool_transport:
            return self._make_async_client(timeout), True
        if self._shared_client is None or self._shared_client.is_closed:
            self._shared_client = self._make_async_client(max(timeout, 120.0))
        return self._shared_client, False

    async def chat_completion(
        self,
        *,
        static_system_prompt: str,
        user_content: str | list[dict[str, Any]],
        tier: Literal["default", "advanced"] = "default",
        thinking: bool | None = None,
        expect_json: bool = True,
        max_completion_tokens_override: int | None = None,
        endpoint_override: dict[str, Any] | None = None,
        retry_on_truncation: bool = True,
        response_format: dict[str, Any] | None = None,
        logprobs: bool = False,
        top_logprobs: int = 0,
        temperature_override: float | None = None,
    ) -> ChatCompletionResult:
        cfg, resolved_tier = self._resolve_chat_endpoint(tier, override=endpoint_override)
        model = str(cfg.get("model") or "").strip()
        if not model:
            raise ModelClientError(f"Model name is not configured for tier '{resolved_tier}'.")
        if self._replay_mode == "replay":
            base_url = str(cfg.get("baseUrl") or "").strip().rstrip("/")
        else:
            base_url = _normalize_base_url(cfg.get("baseUrl", ""))
        api_key = str(cfg.get("apiKey") or "").strip() or "EMPTY"
        timeout = float(cfg.get("timeoutSeconds") or 90.0)
        base_max_tokens = int(
            max_completion_tokens_override
            or cfg.get("maxCompletionTokens")
            or (8192 if resolved_tier == "advanced" else 4096)
        )
        use_thinking = (
            bool(thinking)
            if thinking is not None
            else (bool(cfg.get("enableThinking", True)) if resolved_tier == "advanced" else False)
        )
        sampling_override = cfg.get("samplingOverride") if isinstance(cfg.get("samplingOverride"), dict) else None
        messages = self.build_prefix_cached_messages(
            static_system_prompt=static_system_prompt,
            user_content=user_content,
            enable_prefix_cache_ordering=cfg.get("enablePrefixCacheOrdering"),
        )

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        url = f"{base_url}/chat/completions"

        started = time.perf_counter()
        retried = False
        attempt_tokens = base_max_tokens
        active_response_format = response_format
        last_error: Exception | None = None

        max_attempts = 2 if retry_on_truncation else 1
        client: httpx.AsyncClient | None = None
        should_close = False
        if self._replay_mode != "replay":
            client, should_close = self._get_pooled_client(timeout)
        try:
            for attempt in range(max_attempts):
                payload = self.build_chat_request_body(
                    messages=messages,
                    model=model,
                    max_completion_tokens=attempt_tokens,
                    thinking=use_thinking,
                    sampling_override=sampling_override,
                    response_format=active_response_format,
                    logprobs=logprobs,
                    top_logprobs=top_logprobs,
                    temperature_override=temperature_override,
                )

                if self._replay_mode == "replay":
                    req_hash, _ = compute_chat_request_hash(payload)
                    recorded = self._replay_store.get(req_hash) if self._replay_store is not None else None
                    if recorded is None:
                        raise ModelReplayMissError(
                            f"Replay cache miss for tier='{resolved_tier}', model='{model}', "
                            f"request_hash='{req_hash}'."
                        )
                    data = recorded
                else:
                    req_hash = ""
                    canonical_req_json = ""
                    if self._replay_mode == "record":
                        req_hash, canonical_req_json = compute_chat_request_hash(payload)

                    assert client is not None
                    try:
                        resp = await client.post(url, headers=headers, json=payload, timeout=timeout)
                    except httpx.HTTPError as exc:
                        raise ModelClientError(f"Failed to call model endpoint {url}: {exc}") from exc

                    # Graceful fallback if backend rejects json_schema response_format
                    if resp.status_code == 400 and active_response_format is not None:
                        active_response_format = None
                        payload = self.build_chat_request_body(
                            messages=messages,
                            model=model,
                            max_completion_tokens=attempt_tokens,
                            thinking=use_thinking,
                            sampling_override=sampling_override,
                            response_format=None,
                            logprobs=logprobs,
                            top_logprobs=top_logprobs,
                            temperature_override=temperature_override,
                        )
                        try:
                            resp = await client.post(url, headers=headers, json=payload, timeout=timeout)
                        except httpx.HTTPError as exc:
                            raise ModelClientError(f"Failed to call model endpoint {url}: {exc}") from exc

                    if resp.status_code >= 400:
                        raise ModelClientError(f"Model endpoint returned HTTP {resp.status_code}: {resp.text[:500]}")
                    try:
                        data = resp.json()
                    except Exception as exc:
                        raise ModelClientError(f"Invalid JSON response from model endpoint: {exc}") from exc

                    if self._replay_mode == "record" and self._replay_store is not None and isinstance(data, dict):
                        self._replay_store.record_first(
                            request_hash=req_hash,
                            model=model,
                            tier=resolved_tier,
                            canonical_request_json=canonical_req_json,
                            response_data=data,
                            http_status=resp.status_code,
                        )

                choices = data.get("choices") or []
                if not choices:
                    raise ModelClientError("Model response contained no choices.")
                choice = choices[0]
                finish_reason = str(choice.get("finish_reason") or "")
                message = choice.get("message") or {}
                parsed_reasoning = message.get("reasoning") or message.get("reasoning_content")
                raw_content = message.get("content")
                raw_logprobs = (choice.get("logprobs") or {}).get("content") if isinstance(choice.get("logprobs"), dict) else None

                try:
                    if finish_reason == "length":
                        raise ModelTruncationError(
                            f"Generation truncated (finish_reason='length') at max_completion_tokens={attempt_tokens}."
                        )
                    reasoning, final_content = split_reasoning_and_content(
                        raw_content,
                        parsed_reasoning=parsed_reasoning,
                        thinking_expected=use_thinking,
                    )
                    parsed_json = extract_json_from_text(final_content) if expect_json else None
                    latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
                    return ChatCompletionResult(
                        content=final_content,
                        reasoning=reasoning,
                        parsedJson=parsed_json,
                        model=str(data.get("model") or model),
                        tier=resolved_tier,
                        thinkingMode=use_thinking,
                        finishReason=finish_reason or "stop",
                        retriedForTruncation=retried,
                        usage=dict(data.get("usage") or {}),
                        latencyMs=latency_ms,
                        requestPayload=payload,
                        logprobs=raw_logprobs if isinstance(raw_logprobs, list) else None,
                    )
                except ModelTruncationError as exc:
                    last_error = exc
                    if attempt == 0:
                        retried = True
                        attempt_tokens = min(max(attempt_tokens * 2, attempt_tokens + 2048), 32768)
                        continue
                    raise
        finally:
            if should_close and client is not None:
                await client.aclose()

        raise last_error or ModelTruncationError("Model completion truncated after retry.")

    async def embed_texts(
        self,
        texts: list[str],
        *,
        override: dict[str, Any] | None = None,
    ) -> list[list[float]] | None:
        """Compute L2-normalized embeddings via OpenAI-compatible /embeddings (supports Matryoshka dims)."""
        emb_cfg = dict(DEFAULT_MODEL_SETTINGS["embeddingModel"])
        emb_cfg.update(self._settings.get("embeddingModel") or {})
        if override:
            for k, v in override.items():
                if v is not None:
                    emb_cfg[k] = v

        if not override and not emb_cfg.get("enabled"):
            return None
        base_url = str(emb_cfg.get("baseUrl") or "").strip().rstrip("/")
        model = str(emb_cfg.get("model") or "").strip()
        if not base_url or not model:
            if override:
                raise ModelClientError("Embedding baseUrl and model are required.")
            return None
        if not texts:
            return []

        api_key = str(emb_cfg.get("apiKey") or "").strip() or "EMPTY"
        timeout = float(emb_cfg.get("timeoutSeconds") or 45.0)
        body: dict[str, Any] = {
            "model": model,
            "input": texts,
        }
        dims = emb_cfg.get("dimensions")
        if dims is not None and int(dims) > 0:
            body["dimensions"] = int(dims)

        url = f"{base_url}/embeddings"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        async with self._make_async_client(timeout) as client:
            try:
                resp = await client.post(url, headers=headers, json=body)
            except httpx.HTTPError as exc:
                raise ModelClientError(f"Failed to call embedding endpoint {url}: {exc}") from exc

        if resp.status_code >= 400:
            raise ModelClientError(f"Embedding endpoint returned HTTP {resp.status_code}: {resp.text[:500]}")
        data = resp.json()
        rows = sorted(data.get("data") or [], key=lambda item: int(item.get("index", 0)))
        if len(rows) != len(texts):
            raise ModelClientError(f"Embedding count mismatch: expected {len(texts)}, got {len(rows)}.")
        vectors: list[list[float]] = []
        for row in rows:
            vec = [float(x) for x in (row.get("embedding") or [])]
            if not vec:
                raise ModelClientError("Received empty embedding vector.")
            vectors.append(_l2_normalize(vec))
        return vectors

    def _required_health_endpoints(self) -> list[tuple[str, str, str]]:
        """Return (tier, base_url, api_key) for defaultModel and enabled advancedModel."""
        endpoints: list[tuple[str, str, str]] = []
        default_cfg = dict(DEFAULT_MODEL_SETTINGS["defaultModel"])
        default_cfg.update(self._settings.get("defaultModel") or {})
        default_url = str(default_cfg.get("baseUrl") or "").strip().rstrip("/")
        default_key = str(default_cfg.get("apiKey") or "").strip() or "EMPTY"
        endpoints.append(("default", default_url, default_key))

        adv_cfg = dict(DEFAULT_MODEL_SETTINGS["advancedModel"])
        adv_cfg.update(self._settings.get("advancedModel") or {})
        if adv_cfg.get("enabled"):
            adv_url = str(adv_cfg.get("baseUrl") or "").strip().rstrip("/")
            adv_key = str(adv_cfg.get("apiKey") or "").strip() or "EMPTY"
            endpoints.append(("advanced", adv_url, adv_key))
        return endpoints

    async def check_endpoints_health(self, *, timeout: float = 5.0) -> tuple[bool, str | None]:
        """Probe configured model endpoints with GET {baseUrl}/models.

        Returns (True, None) if all required endpoints respond 2xx, else (False, reason).
        In offline replay mode, returns (True, None) without contacting network endpoints.
        """
        if self._replay_mode == "replay":
            return True, None
        endpoints = self._required_health_endpoints()
        seen: set[tuple[str, str]] = set()
        async with self._make_async_client(timeout) as client:
            for tier, base_url, api_key in endpoints:
                if not base_url:
                    return False, f"Model endpoint ({tier}) baseUrl is not configured."
                dedup_key = (base_url, api_key)
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)
                url = f"{base_url}/models"
                headers = {"Authorization": f"Bearer {api_key}"}
                try:
                    resp = await client.get(url, headers=headers, timeout=timeout)
                except Exception as exc:
                    return False, f"Model endpoint ({tier}) unreachable at {url}: {exc}"
                if resp.status_code < 200 or resp.status_code >= 300:
                    return False, f"Model endpoint ({tier}) unhealthy at {url}: HTTP {resp.status_code}"
        return True, None

    async def test_connection(
        self,
        target: Literal["default", "advanced", "embedding"] = "default",
        override: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        started = time.perf_counter()
        try:
            if target == "embedding":
                vecs = await self.embed_texts(["connectivity probe"], override=override or {"enabled": True})
                latency = round((time.perf_counter() - started) * 1000.0, 2)
                dim = len(vecs[0]) if vecs else 0
                return {
                    "ok": True,
                    "target": target,
                    "latencyMs": latency,
                    "dimensions": dim,
                    "message": f"Embedding 连接正常（维度 {dim}）",
                }
            res = await self.chat_completion(
                static_system_prompt='You are a connectivity check. Reply strictly with JSON: {"ok": true}.',
                user_content="ping",
                tier="advanced" if target == "advanced" else "default",
                thinking=False,
                expect_json=True,
                max_completion_tokens_override=128,
                endpoint_override=override,
            )
            return {
                "ok": True,
                "target": target,
                "model": res.model,
                "latencyMs": res.latencyMs,
                "sample": res.parsedJson,
                "message": f"模型连接正常（{res.model}，{res.latencyMs:.0f} ms）",
            }
        except Exception as exc:
            return {
                "ok": False,
                "target": target,
                "latencyMs": round((time.perf_counter() - started) * 1000.0, 2),
                "error": str(exc),
                "message": f"连接测试失败：{exc}",
            }
