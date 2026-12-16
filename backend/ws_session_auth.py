"""Signed HttpOnly cookie helper for authenticating WebSocket handshakes after nginx Basic Auth.

WebKit browsers (iOS/iPadOS Safari and CriOS) omit cached HTTP Basic Auth credentials on
wss:// WebSocket upgrade handshakes, causing endless Basic Auth dialogs when entering
live-debug pages. When nginx validates Basic Auth on HTTP requests, it forwards the
authenticated username via a trusted internal header (X-Product-Hub-Remote-User). This
module issues a short-lived HMAC-SHA256 HttpOnly cookie that nginx validates via
`auth_request /_internal/auth/ws-cookie` (with same-origin Origin checking to prevent
Cross-Site WebSocket Hijacking).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
from pathlib import Path
import secrets
import time
from urllib.parse import urlsplit

COOKIE_NAME = "ph_ws_session"
DEFAULT_TTL_SECONDS = 12 * 3600
RENEW_THRESHOLD_SECONDS = 6 * 3600
SECRET_FILENAME = ".ws_session_secret"


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64url_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def parse_cookie_value(cookie_header: str | None, name: str = COOKIE_NAME) -> str | None:
    if not cookie_header:
        return None
    for chunk in cookie_header.split(";"):
        part = chunk.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        if k.strip() == name:
            return v.strip().strip('"')
    return None


def _normalize_host_port(host: str, default_port: int | None) -> tuple[str, int | None] | None:
    raw = host.strip().lower()
    if not raw or any(ch.isspace() for ch in raw):
        return None
    if raw.startswith("["):
        # IPv6 literal: [::1] or [::1]:8765
        end = raw.find("]")
        if end < 0:
            return None
        hostname = raw[: end + 1]
        rest = raw[end + 1 :]
        if not rest:
            return (hostname, default_port)
        if not rest.startswith(":"):
            return None
        try:
            port = int(rest[1:])
        except ValueError:
            return None
        return (hostname, port)
    if ":" in raw:
        hostname, port_str = raw.rsplit(":", 1)
        try:
            port = int(port_str)
        except ValueError:
            return None
        return (hostname, port)
    return (raw, default_port)


def is_same_origin(origin_header: str | None, host_header: str | None) -> bool:
    """Verify Origin matches Host to block Cross-Site WebSocket Hijacking (CSWSH)."""
    if not origin_header or not origin_header.strip():
        return True
    origin = origin_header.strip()
    if origin.lower() == "null" or not host_header or not host_header.strip():
        return False
    parsed = urlsplit(origin)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    origin_default_port = 443 if parsed.scheme == "https" else 80
    origin_host = parsed.hostname.lower()
    if ":" in origin_host and not origin_host.startswith("["):
        origin_host = f"[{origin_host}]"
    origin_port = parsed.port or origin_default_port

    expected = _normalize_host_port(host_header, origin_default_port)
    if expected is None:
        return False
    exp_host, exp_port = expected
    return origin_host == exp_host and origin_port == (exp_port or origin_default_port)


class WsSessionCookieManager:
    """Issues and validates HMAC-SHA256 signed cookies bound to an authenticated user."""

    def __init__(
        self,
        data_dir: Path,
        *,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        renew_threshold_seconds: int = RENEW_THRESHOLD_SECONDS,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.ttl_seconds = max(60, int(ttl_seconds))
        self.renew_threshold_seconds = max(30, min(int(renew_threshold_seconds), self.ttl_seconds))
        self._secret = self._load_or_create_secret()

    def _load_or_create_secret(self) -> bytes:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        path = self.data_dir / SECRET_FILENAME
        try:
            if path.is_file():
                raw = path.read_text(encoding="utf-8").strip()
                if len(raw) >= 32:
                    return bytes.fromhex(raw) if len(raw) == 64 else raw.encode("utf-8")
        except (OSError, ValueError):
            pass

        secret_hex = secrets.token_hex(32)
        tmp = self.data_dir / f"{SECRET_FILENAME}.{os.getpid()}.tmp"
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(secret_hex + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        return bytes.fromhex(secret_hex)

    def derive_csrf_key(self) -> bytes:
        return hmac.digest(self._secret, b"product-hub/csrf/v1", "sha256")

    def _sign(self, payload: str) -> str:
        digest = hmac.new(self._secret, payload.encode("ascii"), hashlib.sha256).digest()
        return _b64url_encode(digest)

    def issue_token(self, username: str, *, now: float | None = None) -> str:
        user = username.strip()
        if not user:
            raise ValueError("username must not be empty")
        ts = time.time() if now is None else now
        exp = int(ts) + self.ttl_seconds
        user_b64 = _b64url_encode(user.encode("utf-8"))
        payload = f"v1.{user_b64}.{exp}"
        sig = self._sign(payload)
        return f"{payload}.{sig}"

    def verify_token(self, token: str | None, *, now: float | None = None) -> tuple[str, int] | None:
        if not token or not token.isascii() or len(token) > 512:
            return None
        parts = token.split(".")
        if len(parts) != 4 or parts[0] != "v1":
            return None
        _, user_b64, exp_str, sig = parts
        if not user_b64 or not exp_str.isdigit() or not sig:
            return None
        payload = f"v1.{user_b64}.{exp_str}"
        expected_sig = self._sign(payload)
        if not hmac.compare_digest(sig, expected_sig):
            return None
        exp = int(exp_str)
        ts = time.time() if now is None else now
        if exp <= int(ts):
            return None
        try:
            username = _b64url_decode(user_b64).decode("utf-8").strip()
        except Exception:
            return None
        if not username:
            return None
        return (username, exp)

    def needs_cookie_refresh(
        self,
        cookie_header: str | None,
        username: str,
        *,
        now: float | None = None,
    ) -> bool:
        user = username.strip()
        if not user:
            return False
        token = parse_cookie_value(cookie_header, COOKIE_NAME)
        verified = self.verify_token(token, now=now)
        if verified is None:
            return True
        tok_user, exp = verified
        if tok_user != user:
            return True
        ts = time.time() if now is None else now
        return (exp - int(ts)) < self.renew_threshold_seconds

    def build_set_cookie_header(
        self,
        username: str,
        *,
        secure: bool,
        now: float | None = None,
    ) -> str:
        token = self.issue_token(username, now=now)
        parts = [
            f"{COOKIE_NAME}={token}",
            "Path=/",
            "HttpOnly",
            "SameSite=Lax",
            f"Max-Age={self.ttl_seconds}",
        ]
        if secure:
            parts.append("Secure")
        return "; ".join(parts)
