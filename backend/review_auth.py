"""Trust proxy identity only at the real TCP boundary. Bind CSRF to that identity."""

from __future__ import annotations

import binascii
import hashlib
import hmac
import os
import posixpath
import re
import secrets
import time
from urllib.parse import urlsplit

from fastapi import HTTPException, Request, Response
from starlette.datastructures import Headers
from starlette.responses import JSONResponse

from backend.ws_session_auth import WsSessionCookieManager, parse_cookie_value, is_same_origin
from product_intel.v4_review_decisions import HumanBrowserSession, ReviewActor

PROXY = "proxy_authenticated"
LOCAL = "local_unauthenticated"
CSRF = "ph_csrf_token"
TTL = 43200
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
INTERNAL_MCP_SCOPE_KEY = "_ph_internal_mcp_token"


def _members(name):
    return {s.strip() for s in os.getenv("PRODUCT_HUB_" + name, "").split(",") if s.strip()}


def _allowed(name, user):
    members = _members(name)
    return user in members or "*" in members


def permissions(actor):
    decide = not actor.authenticated or _allowed("REVIEWERS", actor.operator)
    release = not actor.authenticated or _allowed("RELEASERS", actor.operator)
    return dict(
        canDecide=decide,
        canCreateConcept=decide,
        canSpotCheck=decide and actor.human,
        canRelease=release,
        canRollback=release,
    )


def _same_origin(value, scheme, host, referer=False):
    try:
        parts = urlsplit(value)
        return bool(
            value
            and parts.scheme == scheme
            and not parts.username
            and not parts.password
            and (referer or not (parts.path or parts.query or parts.fragment))
            and is_same_origin(value, host)
        )
    except ValueError:
        return False


class ReviewAuth:
    def __init__(self, data_dir, mode=None, secret=None, host=None):
        self.mode = mode if mode is not None else os.getenv("PRODUCT_HUB_AUTH_MODE", LOCAL)
        secret_hex = secret if secret is not None else os.getenv("PRODUCT_HUB_PROXY_SECRET", "")
        if self.mode == PROXY:
            try:
                decoded = binascii.unhexlify(secret_hex)
            except ValueError:
                decoded = b""
            if len(decoded) < 32:
                raise ValueError(
                    "PRODUCT_HUB_PROXY_SECRET must be an even-length random hex string "
                    "of at least 64 hex characters (32 decoded bytes)"
                )
        elif self.mode != LOCAL or (host or os.getenv("PRODUCT_HUB_HOST", "127.0.0.1")) not in (
            "127.0.0.1",
            "::1",
            "localhost",
        ):
            raise ValueError("local_unauthenticated requires loopback, or configure proxy_authenticated")
        self.secret = secret_hex.encode()
        self.ws = WsSessionCookieManager(data_dir)
        self.key = self.ws.derive_csrf_key()
        self._internal_mcp_token = object()

    @property
    def internal_mcp_token(self) -> object:
        return self._internal_mcp_token

    def _sign(self, payload):
        return hmac.new(self.key, payload.encode(), hashlib.sha256).hexdigest()

    def issue(self, subject, now):
        payload = f"v1.{subject}.{secrets.token_hex(16)}.{now + TTL}"
        return f"{payload}.{self._sign(payload)}"

    def check_token(self, token, subject, now):
        if not token or not re.fullmatch(r"v1\.[a-f0-9]{32}\.[a-f0-9]{32}\.[0-9]{1,12}\.[a-f0-9]{64}", token):
            return "csrf_token_invalid"
        payload, sig = token.rsplit(".", 1)
        if not hmac.compare_digest(self._sign(payload), sig) or int(payload.split(".")[-1]) <= now:
            return "csrf_token_invalid"
        if not hmac.compare_digest(payload.split(".")[1], subject):
            return "csrf_subject_mismatch"
        return None

    def check_write_csrf(self, method, headers, scheme, host, token, subject, now=None):
        if method.upper() not in WRITE_METHODS:
            return None
        if len(headers.getlist("sec-fetch-site")) > 1 or headers.get("sec-fetch-site", "same-origin") not in (
            "same-origin",
            "none",
        ):
            return "csrf_cross_site_blocked"
        for header in ("origin", "referer"):
            if header in headers:
                if len(headers.getlist(header)) != 1 or not _same_origin(
                    headers[header], scheme, host, header == "referer"
                ):
                    return f"csrf_{header}_mismatch"
                break
        if (
            not token
            or len(headers.getlist("x-product-hub-csrf")) != 1
            or not hmac.compare_digest(token.encode(), headers.get("x-product-hub-csrf", "").encode())
        ):
            return "csrf_token_invalid"
        return self.check_token(token, subject, int(time.time()) if now is None else now)

    async def dispatch(self, scope, receive, send, downstream):
        path = scope["path"]
        h = Headers(scope=scope)
        peer = (scope.get("client") or ("",))[0]
        trusted = (
            self.mode == PROXY
            and peer in ("127.0.0.1", "::1", "testclient")
            and len(h.getlist("x-product-hub-proxy-secret")) == 1
            and hmac.compare_digest(h["x-product-hub-proxy-secret"].encode(), self.secret)
        )
        user = (
            h.get("x-product-hub-remote-user", "").strip()
            if trusted and len(h.getlist("x-product-hub-remote-user")) == 1
            else ""
        )
        # Do not pass the proxy secret through to any business endpoint. In local
        # mode even an explicitly supplied forwarding header carries no authority.
        scope["headers"] = [
            (k, v)
            for k, v in scope["headers"]
            if k != b"x-product-hub-proxy-secret"
            and (
                trusted
                or not (
                    k.startswith((b"x-forwarded-", b"x-product-hub-remote-", b"x-original-"))
                    or k in (b"forwarded", b"x-real-ip", b"x-product-hub-auth-enabled")
                )
            )
        ]
        cookies = h.get("cookie")
        ws_token = parse_cookie_value(cookies)
        session = self.ws.verify_token(ws_token)
        internal = path == "/_internal/auth/ws-cookie"
        ws = scope["type"] == "websocket"
        method = str(scope.get("method") or "GET").upper()
        internal_mcp = (not ws) and (scope.get(INTERNAL_MCP_SCOPE_KEY) is self._internal_mcp_token)
        public = (
            (path == "/favicon.ico" and method in ("GET", "HEAD"))
            or path == "/mcp"
            or path.startswith("/mcp/")
        )
        scheme = h.get("x-forwarded-proto") if trusted else None
        scheme = scheme or {"ws": "http", "wss": "https"}.get(scope["scheme"], scope["scheme"])
        host = (h.get("x-forwarded-host") if trusted else None) or h.get("host")
        if ws:
            if self.mode == PROXY and (
                not trusted
                or not session
                or (user and session[0] != user)
                or ("origin" in h and not _same_origin(h["origin"], scheme, host))
            ):
                return await send({"type": "websocket.close", "code": 1008})
            return await downstream(scope, receive, send)

        async def deny(code, status_code=401):
            return await JSONResponse({"detail": {"code": code}}, status_code=status_code)(scope, receive, send)

        if internal:
            if not trusted:
                return await deny("untrusted_proxy_header")
            return await downstream(scope, receive, send)
        if internal_mcp:
            norm_path = posixpath.normpath(path) if path else "/"
            if norm_path == "/desktop/product-intel/review" or norm_path.startswith("/desktop/product-intel/review/"):
                return await deny("mcp_review_forbidden", status_code=403)
            return await downstream(scope, receive, send)
        if public:
            return await downstream(scope, receive, send)
        if self.mode == PROXY:
            if not trusted:
                return await deny("untrusted_proxy_header")
            # Health probes may omit user only on the trusted internal route.
            if not user and (path != "/health" or method not in ("GET", "HEAD")):
                return await deny("authentication_required")
            if ws_token is not None and (not session or session[0] != user):
                return await deny("invalid_session_cookie")
            if not user:
                return await downstream(scope, receive, send)
        elif peer not in ("127.0.0.1", "::1", "testclient"):
            return await deny("authentication_required")
        headers = []
        if user and self.ws.needs_cookie_refresh(cookies, user):
            headers.append(self.ws.build_set_cookie_header(user, secure=scheme == "https").encode())
        subject = hashlib.sha256((f"proxy:{user}" if user else "local:unauthenticated").encode()).hexdigest()[:32]
        token = parse_cookie_value(cookies, CSRF)
        now = int(time.time())
        if method in ("GET", "HEAD") and (
            self.check_token(token, subject, now) or int(token.split(".")[3]) - now < TTL // 2
        ):
            token = self.issue(subject, now)
            headers.append(
                (
                    f"{CSRF}={token}; Path=/; SameSite=Lax; Max-Age={TTL}" + ("; Secure" if scheme == "https" else "")
                ).encode()
            )
        csrf_error = self.check_write_csrf(method, h, scheme, host, token, subject, now)
        if csrf_error:
            return await deny(csrf_error, status_code=403)
        scope["review_auth"] = (self, user, scheme, host, token, subject)

        async def respond(message):
            if message["type"] == "http.response.start":
                message.setdefault("headers", []).extend((b"set-cookie", v) for v in headers)
            await send(message)

        return await downstream(scope, receive, respond)


def ensure_csrf_token(request: Request, response: Response, auth: ReviewAuth) -> str:
    response.headers["Cache-Control"] = "no-store"
    ctx = request.scope.get("review_auth")
    if ctx is not None:
        _, _, _, _, token, _ = ctx
        if token:
            return token
    subject = hashlib.sha256(b"local:unauthenticated").hexdigest()[:32]
    token = request.cookies.get(CSRF)
    now = int(time.time())
    if auth.check_token(token, subject, now):
        token = auth.issue(subject, now)
        response.set_cookie(CSRF, token, max_age=TTL, samesite="lax", secure=request.url.scheme == "https")
    return token


def authorize(request: Request, auth: ReviewAuth):
    h = request.headers
    ctx = request.scope.get("review_auth")
    if ctx is None:
        # Bare ASGI router (offline benchmarks and unit tests) has no trusted proxy.
        if auth.mode != LOCAL or not request.client or request.client.host not in ("127.0.0.1", "::1", "testclient"):
            raise HTTPException(401, {"code": "authentication_required"})
        subject = hashlib.sha256(b"local:unauthenticated").hexdigest()[:32]
        ctx = (auth, "", request.url.scheme, h.get("host"), request.cookies.get(CSRF), subject)
    auth, user, scheme, host, token, subject = ctx
    path = request.scope["route"].path.removeprefix("/desktop/product-intel")
    write = request.method.upper() in WRITE_METHODS
    if write:
        csrf_error = auth.check_write_csrf(request.method, h, scheme, host, token, subject)
        if csrf_error:
            raise HTTPException(403, {"code": csrf_error})
    ai = user and (_allowed("AI_OPERATORS", user) or user.startswith(("ai:", "agent:")))
    cls = ReviewActor if ai else HumanBrowserSession
    actor = cls(user or "本机未认证", auth.mode, bool(user))
    if path.startswith(("/review/", "/csrf-token")) or (not write and path.startswith("/jobs/")):
        if user and _members("REVIEW_VIEWERS") and not _allowed("REVIEW_VIEWERS", user):
            raise HTTPException(403, {"code": "forbidden_review_permission"})
        if write and path.startswith("/review/") and path != "/review/releases/preview":
            release = path.startswith("/review/releases")
            if not permissions(actor)["canRelease" if release else "canDecide"]:
                raise HTTPException(
                    403, {"code": "forbidden_release_permission" if release else "forbidden_review_permission"}
                )
    request.state.actor = actor
    request.state.csrf = token
    request.state.subject = subject
    request.state.auth = auth
