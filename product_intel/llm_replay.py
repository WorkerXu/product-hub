"""SQLite-backed record & replay layer for Product Hub LLM calls (9B / 4B).

Configured via environment variables (never stored in attribute/profile settings):
- PRODUCT_INTEL_LLM_MODE: "off" (default) | "record" | "replay"
- PRODUCT_INTEL_LLM_REPLAY_DB: path to the SQLite cassette file (required for record/replay)

Canonical request key hashes:
- model name
- normalized messages (image data URLs / local image files hashed by raw decoded bytes)
- sampling & generation parameters (max_completion_tokens, temperature, top_p,
  presence_penalty, top_k, min_p, repetition_penalty, chat_template_kwargs,
  response_format, logprobs, top_logprobs)

Duplicate recordings for the same canonical request hash preserve the FIRST recorded
response (`INSERT OR IGNORE`) to guarantee deterministic replay.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading
from typing import Any, Literal
from urllib.parse import unquote, urlparse

ReplayMode = Literal["off", "record", "replay"]

ENV_LLM_MODE = "PRODUCT_INTEL_LLM_MODE"
ENV_LLM_REPLAY_DB = "PRODUCT_INTEL_LLM_REPLAY_DB"

_VALID_MODES: frozenset[str] = frozenset({"off", "record", "replay"})


@dataclass(frozen=True, slots=True)
class RecordedResponse:
    """Raw HTTP response captured for a canonicalized chat completion request."""

    http_status: int
    response_text: str


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def resolve_replay_config(
    *,
    mode: str | None = None,
    db_path: str | Path | None = None,
) -> tuple[ReplayMode, Path | None]:
    """Resolve (mode, db_path) from explicit overrides or environment variables."""
    raw_mode = os.environ.get(ENV_LLM_MODE, "off") if mode is None else mode
    clean_mode = str(raw_mode or "off").strip().lower()
    if not clean_mode:
        clean_mode = "off"
    if clean_mode not in _VALID_MODES:
        raise ValueError(
            f"Invalid {ENV_LLM_MODE}='{raw_mode}'. Expected one of: off, record, replay."
        )

    raw_path = os.environ.get(ENV_LLM_REPLAY_DB, "") if db_path is None else str(db_path)
    clean_path = str(raw_path or "").strip()
    resolved_path = Path(clean_path).expanduser().resolve() if clean_path else None

    if clean_mode in ("record", "replay") and resolved_path is None:
        raise ValueError(
            f"{ENV_LLM_REPLAY_DB} must be set when {ENV_LLM_MODE}='{clean_mode}'."
        )

    return clean_mode, resolved_path  # type: ignore[return-value]


def _norm_float(value: Any) -> float | None:
    if value is None:
        return None
    f = float(value)
    return 0.0 if f == 0.0 else f


def _canonicalize_json_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return 0.0 if value == 0.0 else value
    if isinstance(value, (list, tuple)):
        return [_canonicalize_json_value(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _canonicalize_json_value(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    return str(value)


_PRECANONICAL_SCHEMAS: dict[int, tuple[dict[str, Any], Any]] = {}


def register_precanonical_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Cache the canonicalized form of an immutable compiled response_format schema."""
    if isinstance(schema, dict) and len(_PRECANONICAL_SCHEMAS) < 2048:
        _PRECANONICAL_SCHEMAS[id(schema)] = (schema, _canonicalize_json_value(schema))
    return schema


def _decode_data_url_bytes(url: str) -> bytes:
    header, sep, body = url.partition(",")
    if not sep:
        return url.encode("utf-8")
    if ";base64" in header.lower():
        try:
            # binascii.a2b_base64 (validate=False) strips ASCII whitespace in C; fall back on malformed padding.
            return base64.b64decode(body, validate=False)
        except Exception:
            compact = "".join(body.split())
            try:
                return base64.b64decode(compact, validate=False)
            except Exception:
                return body.encode("utf-8")
    return unquote(body).encode("utf-8")


@lru_cache(maxsize=64)
def _hash_data_url_cached(clean: str) -> str:
    return "bytes:" + hashlib.sha256(_decode_data_url_bytes(clean)).hexdigest()


def hash_image_reference_bytes(url: str) -> str:
    """Compute a deterministic SHA-256 digest of an image reference's raw byte content.

    - `data:...`: decodes payload to raw bytes and hashes bytes (independent of MIME alias/whitespace).
    - `file://...` or existing local file path: reads raw file bytes and hashes bytes.
    - Remote URLs (`http://`/`https://`) or unresolved strings: hashes normalized URL string
      with `url:` prefix (never performs network I/O during hashing).
    """
    clean = str(url or "").strip()
    if clean.startswith("data:"):
        return _hash_data_url_cached(clean)
    if clean.startswith("file://"):
        parsed = urlparse(clean)
        path = Path(unquote(parsed.path))
        if path.is_file():
            return "bytes:" + hashlib.sha256(path.read_bytes()).hexdigest()
    elif clean and not clean.startswith(("http://", "https://")):
        try:
            path = Path(clean).expanduser()
            if path.is_file():
                return "bytes:" + hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            pass
    return "url:" + hashlib.sha256(clean.encode("utf-8")).hexdigest()


def _canonicalize_message_content(content: Any) -> Any:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[Any] = []
        for item in content:
            if isinstance(item, dict):
                ptype = str(item.get("type") or "")
                if ptype == "text":
                    parts.append({"type": "text", "text": str(item.get("text") or "")})
                    continue
                if ptype == "image_url":
                    img_obj = item.get("image_url")
                    if isinstance(img_obj, dict):
                        img_url = str(img_obj.get("url") or "")
                        detail = img_obj.get("detail")
                    else:
                        img_url = str(img_obj or "")
                        detail = None
                    part_out: dict[str, Any] = {
                        "type": "image_url",
                        "image_sha256": hash_image_reference_bytes(img_url),
                    }
                    if detail is not None:
                        part_out["detail"] = str(detail)
                    parts.append(part_out)
                    continue
                parts.append(_canonicalize_json_value(item))
            else:
                parts.append(_canonicalize_json_value(item))
        return parts
    return _canonicalize_json_value(content)


def _canonicalize_messages(messages: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not isinstance(messages, list):
        return out
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        norm_msg: dict[str, Any] = {
            "role": str(msg.get("role") or ""),
            "content": _canonicalize_message_content(msg.get("content")),
        }
        if msg.get("name") is not None:
            norm_msg["name"] = str(msg["name"])
        out.append(norm_msg)
    return out


def canonicalize_chat_request(payload: dict[str, Any]) -> dict[str, Any]:
    """Return a canonical, JSON-serializable representation of a chat completion request."""
    rf = payload.get("response_format")
    hit = _PRECANONICAL_SCHEMAS.get(id(rf)) if isinstance(rf, dict) else None
    canon_rf = hit[1] if (hit is not None and hit[0] is rf) else _canonicalize_json_value(rf)
    sampling: dict[str, Any] = {
        "max_completion_tokens": int(payload.get("max_completion_tokens") or 0),
        "temperature": _norm_float(payload.get("temperature")),
        "top_p": _norm_float(payload.get("top_p")),
        "presence_penalty": _norm_float(payload.get("presence_penalty")),
        "top_k": int(payload["top_k"]) if payload.get("top_k") is not None else None,
        "min_p": _norm_float(payload.get("min_p")),
        "repetition_penalty": _norm_float(payload.get("repetition_penalty")),
        "chat_template_kwargs": _canonicalize_json_value(payload.get("chat_template_kwargs")),
        "response_format": canon_rf,
        "logprobs": bool(payload.get("logprobs", False)),
        "top_logprobs": int(payload["top_logprobs"]) if payload.get("top_logprobs") else 0,
    }
    # Absent on original requests. Even a null key would invalidate existing hashes.
    if "frequency_penalty" in payload:
        sampling["frequency_penalty"] = _norm_float(payload["frequency_penalty"])
    return {
        "v": 1,
        "model": str(payload.get("model") or "").strip(),
        "messages": _canonicalize_messages(payload.get("messages") or []),
        "sampling": sampling,
    }


def compute_chat_request_hash(payload: dict[str, Any]) -> tuple[str, str]:
    """Return `(sha256_hex, canonical_request_json)` for an OpenAI chat completion payload."""
    canonical = canonicalize_chat_request(payload)
    canonical_json = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()
    return digest, canonical_json


class LLMReplayStore:
    """Thread-safe SQLite cassette store for recording and replaying LLM responses."""

    def __init__(self, db_path: str | Path, *, read_only: bool = False) -> None:
        self.db_path = Path(db_path).expanduser().resolve()
        self.read_only = bool(read_only)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        if not self.read_only:
            self._ensure_initialized()

    def _connect_rw(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=15000;")
        self._conn = conn
        return conn

    def _connect_ro(self) -> sqlite3.Connection | None:
        if self._conn is not None:
            return self._conn
        if not self.db_path.is_file():
            return None
        uri = f"{self.db_path.as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000;")
        self._conn = conn
        return conn

    def _ensure_initialized(self) -> None:
        with self._lock:
            conn = self._connect_rw()
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS llm_recordings (
                    request_hash TEXT PRIMARY KEY,
                    model TEXT NOT NULL,
                    tier TEXT NOT NULL DEFAULT '',
                    canonical_request_json TEXT NOT NULL,
                    response_json TEXT NOT NULL,
                    http_status INTEGER NOT NULL DEFAULT 200,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_llm_recordings_model
                    ON llm_recordings (model);
                """
            )
            conn.commit()

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None

    def get_response(self, request_hash: str) -> RecordedResponse | None:
        """Fetch recorded `(http_status, response_text)` for `request_hash`, or None on cache miss."""
        with self._lock:
            conn = self._connect_ro() if self.read_only else self._connect_rw()
            if conn is None:
                return None
            try:
                row = conn.execute(
                    "SELECT http_status, response_json FROM llm_recordings WHERE request_hash = ?",
                    (request_hash,),
                ).fetchone()
            except sqlite3.OperationalError:
                return None
            if row is None:
                return None
            return RecordedResponse(
                http_status=int(row["http_status"]),
                response_text=str(row["response_json"]),
            )

    def get(self, request_hash: str) -> dict[str, Any] | None:
        """Fetch recorded OpenAI JSON response for `request_hash`, or None on cache miss."""
        rec = self.get_response(request_hash)
        if rec is None:
            return None
        return json.loads(rec.response_text)

    def record_first(
        self,
        *,
        request_hash: str,
        model: str,
        tier: str,
        canonical_request_json: str,
        response_data: Any = None,
        response_text: str | None = None,
        http_status: int = 200,
    ) -> bool:
        """Insert a recording if `request_hash` is not already present (first response wins).

        Records both 2xx (including truncated/malformed) and non-2xx HTTP responses along with
        their status codes so replay reproduces the exact downgrade and retry path.
        Returns True if inserted, False if an existing recording was preserved.
        """
        if self.read_only:
            raise RuntimeError("Cannot record into a read-only LLMReplayStore.")
        if response_text is not None:
            serialized_body = str(response_text)
        else:
            serialized_body = json.dumps(response_data, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            conn = self._connect_rw()
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO llm_recordings (
                    request_hash, model, tier, canonical_request_json,
                    response_json, http_status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request_hash,
                    str(model or ""),
                    str(tier or ""),
                    canonical_request_json,
                    serialized_body,
                    int(http_status),
                    _utc_now_iso(),
                ),
            )
            conn.commit()
            return cur.rowcount > 0

    def count(self) -> int:
        with self._lock:
            conn = self._connect_ro() if self.read_only else self._connect_rw()
            if conn is None:
                return 0
            try:
                row = conn.execute("SELECT COUNT(*) AS cnt FROM llm_recordings").fetchone()
                return int(row["cnt"]) if row is not None else 0
            except sqlite3.OperationalError:
                return 0
