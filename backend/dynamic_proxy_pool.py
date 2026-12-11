"""Native Dynamic Proxy Pool manager with KDL DPS and generic HTTP API providers."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import logging
import threading
import time
from typing import Any, Callable
from urllib.parse import urlencode, urlsplit

import httpx

from backend.code_flow_security import SecretRedactor
from backend.store import (
    DEFAULT_KDL_BASE_URL,
    DesktopStore,
    normalize_dynamic_pool_config,
)
from geefox_actuator.browser.proxy import (
    ProxySpec,
    normalize_proxy_protocol,
    parse_proxy_url,
)

log = logging.getLogger(__name__)


def format_endpoint_key(host: str, port: int) -> str:
    clean = str(host or "").strip().strip("[]")
    if ":" in clean:
        return f"[{clean}]:{int(port)}"
    return f"{clean}:{int(port)}"


def extract_endpoint_key(proxy_url_or_hostport: str) -> str:
    """Normalize a proxy URL or `host:port` string to canonical `host:port` (or `[ipv6]:port`)."""
    raw = str(proxy_url_or_hostport or "").strip()
    if not raw:
        return ""
    try:
        spec = parse_proxy_url(raw, default_protocol="http")
        return format_endpoint_key(spec.host, spec.port)
    except ValueError:
        pass
    if "://" in raw:
        parsed = urlsplit(raw)
        if parsed.hostname and parsed.port:
            return format_endpoint_key(parsed.hostname, int(parsed.port))
    return raw


def collect_proxy_profile_secrets(profile: dict[str, Any] | None, spec: ProxySpec | None = None) -> list[str]:
    """Collect raw secret strings from a proxy profile and/or ProxySpec for log/error redaction."""
    values: list[str] = []
    if isinstance(profile, dict):
        pw = str(profile.get("password") or "")
        if pw:
            values.append(pw)
        psec = profile.get("providerSecrets")
        if isinstance(psec, dict):
            for v in psec.values():
                if isinstance(v, str) and v.strip():
                    values.append(v)
        pcfg = profile.get("poolConfig")
        if isinstance(pcfg, dict):
            rurl = str(pcfg.get("relayProxyUrl") or "").strip()
            if rurl:
                try:
                    rspec = parse_proxy_url(rurl, default_protocol="socks5")
                    if rspec.password:
                        values.append(rspec.password)
                except ValueError:
                    pass
    if spec is not None and spec.password:
        values.append(spec.password)
    if spec is not None and spec.relay_url:
        try:
            rspec = parse_proxy_url(spec.relay_url, default_protocol="socks5")
            if rspec.password:
                values.append(rspec.password)
        except ValueError:
            pass
    return values


def register_proxy_secrets(
    redactor: SecretRedactor | None,
    profile: dict[str, Any] | None = None,
    spec: ProxySpec | None = None,
) -> None:
    """Register proxy password and provider secrets in a SecretRedactor."""
    if redactor is None:
        return
    for val in collect_proxy_profile_secrets(profile, spec):
        redactor.register(val)


def sanitize_proxy_error(error: Any, profile: dict[str, Any] | None = None, spec: ProxySpec | None = None) -> str:
    """Ensure error messages never leak raw proxy passwords or provider secrets."""
    msg = str(error or "").strip() or type(error).__name__
    secrets = collect_proxy_profile_secrets(profile, spec)
    if not secrets:
        return msg
    redactor = SecretRedactor(secrets)
    # Also handle short secrets (<6 chars) that SecretRedactor intentionally skips for general text
    out = redactor.redact_text(msg)
    for sec in sorted(set(secrets), key=len, reverse=True):
        if len(sec) >= 4 and sec in out:
            out = out.replace(sec, "***")
    return out


def compute_kdl_signature(
    method: str,
    path: str,
    params: dict[str, Any],
    secret_key: str,
) -> str:
    """Compute KDL DPS HMAC-SHA1 base64 signature over `<METHOD><path>?<sorted_urlencoded_params>`."""
    sorted_items = sorted(((str(k), str(v)) for k, v in params.items()), key=lambda kv: kv[0])
    query_str = urlencode(sorted_items)
    sign_str = f"{method.upper()}{path}?{query_str}"
    digest = hmac.new(secret_key.encode("utf-8"), sign_str.encode("utf-8"), hashlib.sha1).digest()
    return base64.b64encode(digest).decode("ascii")


def extract_json_dot_path(payload: Any, path: str) -> Any:
    """Traverse nested dicts/lists via a dot-separated path (e.g. `data.proxy_list` or `items.0.addr`)."""
    clean = str(path or "").strip()
    if not clean:
        return payload
    cur = payload
    for segment in clean.split("."):
        seg = segment.strip()
        if not seg:
            continue
        if isinstance(cur, dict):
            if seg not in cur:
                return None
            cur = cur[seg]
        elif isinstance(cur, list) and seg.isdigit():
            idx = int(seg)
            if 0 <= idx < len(cur):
                cur = cur[idx]
            else:
                return None
        else:
            return None
    return cur


def _parse_int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


@dataclass(slots=True)
class PoolFetchResult:
    specs: list[ProxySpec]
    order_left_count: int | None = None


@dataclass(slots=True)
class PoolLeaseEntry:
    spec: ProxySpec
    endpoint: str
    fetched_at: float
    expires_at: float
    expires_at_wall: str
    fail_count: int = 0


@dataclass
class ProfilePoolState:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    entries: list[PoolLeaseEntry] = field(default_factory=list)
    session_bindings: dict[str, str] = field(default_factory=dict)
    rr_cursor: int = 0
    pool_size: int = 5
    quota_warn_threshold: int = 100
    order_left_count: int | None = None
    last_fetch_at: str | None = None
    last_error: str | None = None
    evicted_count: int = 0


class KdlDpsProvider:
    """KuaiDaiLi Private Proxy (DPS) `/api/getdps` HMAC-SHA1 provider."""

    kind = "kdl_dps"

    async def fetch(
        self,
        profile: dict[str, Any],
        *,
        count: int,
        client: httpx.AsyncClient,
        now_wall: Callable[[], float] = time.time,
    ) -> PoolFetchResult:
        pool_cfg = profile.get("poolConfig") if isinstance(profile.get("poolConfig"), dict) else {}
        secrets = profile.get("providerSecrets") if isinstance(profile.get("providerSecrets"), dict) else {}

        secret_id = str(secrets.get("secretId") or "").strip()
        secret_key = str(secrets.get("secretKey") or "").strip()
        if not secret_id or not secret_key:
            raise ValueError("快代理 KDL DPS 缺少 secretId 或 secretKey 凭据，请在代理配置中填写。")

        base_url = str(pool_cfg.get("baseUrl") or DEFAULT_KDL_BASE_URL).strip().rstrip("/")
        parsed = urlsplit(base_url)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
            raise ValueError("快代理 KDL API 地址无效。")
        origin = f"{parsed.scheme}://{parsed.netloc}"
        api_path = parsed.path if (parsed.path and parsed.path != "/") else "/api/getdps"

        profile_proto = normalize_proxy_protocol(str(profile.get("protocol") or "socks5"))
        raw_pt = pool_cfg.get("kdlPt")
        kdl_pt = int(raw_pt) if raw_pt in (1, 2, "1", "2") else (1 if profile_proto in ("http", "https") else 2)

        params: dict[str, Any] = {
            "format": "json",
            "num": max(1, int(count)),
            "pt": kdl_pt,
            "secret_id": secret_id,
            "sign_type": "hmacsha1",
            "timestamp": int(now_wall()),
        }
        signature = compute_kdl_signature("GET", api_path, params, secret_key)
        sorted_items = sorted(((str(k), str(v)) for k, v in params.items()), key=lambda kv: kv[0])
        sorted_items.append(("signature", signature))
        request_url = f"{origin}{api_path}?{urlencode(sorted_items)}"

        resp = await client.get(request_url)
        try:
            body = resp.json()
        except Exception as exc:
            snippet = (resp.text or "")[:200]
            raise RuntimeError(f"快代理响应解析失败（HTTP {resp.status_code}）：{snippet}") from exc

        if not isinstance(body, dict):
            raise RuntimeError(f"快代理返回了非预期 JSON 响应（HTTP {resp.status_code}）。")

        code = body.get("code")
        data = body.get("data")
        msg = str(body.get("msg") or "").strip()
        if code != 0 or not isinstance(data, dict):
            raise RuntimeError(f"快代理提取失败（code={code}）：{msg or '上游未返回可用数据'}")

        raw_list = data.get("proxy_list")
        if not isinstance(raw_list, list) or not raw_list:
            raise RuntimeError("快代理返回的 proxy_list 为空。")

        if kdl_pt == 2:
            eff_proto = "socks5h" if profile_proto == "socks5h" else "socks5"
        else:
            eff_proto = "https" if profile_proto == "https" else "http"

        fallback_user = str(profile.get("username") or "").strip()
        fallback_pass = str(profile.get("password") or "")
        bypass = str(profile.get("bypass") or "").strip()
        relay_url = str(pool_cfg.get("relayProxyUrl") or "").strip()
        prof_id = str(profile.get("id") or "") or None
        prof_name = str(profile.get("name") or "")

        specs: list[ProxySpec] = []
        for raw_item in raw_list:
            text = str(raw_item or "").strip()
            if not text:
                continue
            spec = parse_proxy_url(text, default_protocol=eff_proto, name=prof_name)
            spec.id = prof_id
            spec.name = prof_name or spec.name
            if not spec.username and fallback_user:
                spec.username = fallback_user
            if not spec.password and fallback_pass:
                spec.password = fallback_pass
            if bypass and not spec.bypass:
                spec.bypass = bypass
            if relay_url:
                spec.relay_url = relay_url
            specs.append(spec)

        if not specs:
            raise RuntimeError("快代理返回的 proxy_list 中没有有效代理节点。")

        order_left = _parse_int_or_none(data.get("order_left_count"))
        return PoolFetchResult(specs=specs, order_left_count=order_left)


class GenericHttpApiProvider:
    """Generic HTTP GET/POST dynamic proxy extraction API provider (`json` or `text_lines`)."""

    kind = "generic_http_api"

    @staticmethod
    def _parse_json_item(
        item: Any,
        *,
        default_protocol: str,
        prof_id: str | None,
        prof_name: str,
        fallback_user: str,
        fallback_pass: str,
        bypass: str,
    ) -> ProxySpec | None:
        if isinstance(item, str):
            text = item.strip()
            if not text:
                return None
            spec = parse_proxy_url(text, default_protocol=default_protocol, name=prof_name)
        elif isinstance(item, dict):
            direct_url = str(item.get("proxy") or item.get("url") or item.get("endpoint") or "").strip()
            if direct_url:
                spec = parse_proxy_url(direct_url, default_protocol=default_protocol, name=prof_name)
            else:
                host = str(item.get("host") or item.get("ip") or "").strip()
                raw_port = item.get("port")
                if not host or raw_port in (None, ""):
                    raise ValueError(f"代理 JSON 项缺少 host/ip 或 port：{list(item.keys())}")
                proto = normalize_proxy_protocol(str(item.get("protocol") or item.get("scheme") or default_protocol))
                port = int(raw_port)
                if not (1 <= port <= 65535):
                    raise ValueError(f"代理端口无效：{port}")
                spec = ProxySpec(
                    protocol=proto,
                    host=host,
                    port=port,
                    username=str(item.get("username") or item.get("user") or "").strip(),
                    password=str(item.get("password") or item.get("pass") or ""),
                    name=prof_name,
                )
        else:
            return None

        spec.id = prof_id
        spec.name = prof_name or spec.name
        if not spec.username and fallback_user:
            spec.username = fallback_user
        if not spec.password and fallback_pass:
            spec.password = fallback_pass
        if bypass and not spec.bypass:
            spec.bypass = bypass
        return spec

    async def fetch(
        self,
        profile: dict[str, Any],
        *,
        count: int,
        client: httpx.AsyncClient,
        now_wall: Callable[[], float] = time.time,
    ) -> PoolFetchResult:
        del now_wall
        pool_cfg = profile.get("poolConfig") if isinstance(profile.get("poolConfig"), dict) else {}
        secrets = profile.get("providerSecrets") if isinstance(profile.get("providerSecrets"), dict) else {}

        fetch_url = str(pool_cfg.get("fetchUrl") or "").strip()
        if not fetch_url:
            raise ValueError("通用 HTTP 提取 API 缺少 fetchUrl。")

        method = str(pool_cfg.get("method") or "GET").strip().upper()
        if method not in ("GET", "POST"):
            raise ValueError(f"不支持的 HTTP 提取方法：{method}")

        api_token = str(secrets.get("apiToken") or "").strip()
        auth_header = str(secrets.get("authHeader") or "").strip()

        req_url = fetch_url.replace("{num}", str(max(1, int(count)))).replace("{count}", str(max(1, int(count))))
        token_used = False
        if api_token:
            if "{apiToken}" in req_url or "{token}" in req_url:
                req_url = req_url.replace("{apiToken}", api_token).replace("{token}", api_token)
                token_used = True

        headers: dict[str, str] = {}
        raw_headers = pool_cfg.get("headers") if isinstance(pool_cfg.get("headers"), dict) else {}
        for hk, hv in raw_headers.items():
            k = str(hk or "").strip()
            if not k:
                continue
            val = str(hv or "")
            if api_token and ("{apiToken}" in val or "{token}" in val):
                val = val.replace("{apiToken}", api_token).replace("{token}", api_token)
                token_used = True
            headers[k] = val

        if auth_header:
            if ":" in auth_header:
                h_name, h_val = auth_header.split(":", 1)
                h_name = h_name.strip()
                if h_name:
                    headers[h_name] = h_val.strip()
            else:
                headers["Authorization"] = auth_header

        if api_token and not token_used:
            has_auth = any(k.lower() == "authorization" for k in headers)
            if not has_auth:
                headers["Authorization"] = f"Bearer {api_token}"

        resp = await client.request(method, req_url, headers=headers)
        if resp.status_code >= 400:
            snippet = (resp.text or "")[:200]
            raise RuntimeError(f"代理提取接口返回 HTTP {resp.status_code}：{snippet}")

        response_format = str(pool_cfg.get("responseFormat") or "text_lines").strip().lower()
        default_proto = normalize_proxy_protocol(
            str(pool_cfg.get("defaultProtocol") or profile.get("protocol") or "http")
        )
        fallback_user = str(profile.get("username") or "").strip()
        fallback_pass = str(profile.get("password") or "")
        bypass = str(profile.get("bypass") or "").strip()
        prof_id = str(profile.get("id") or "") or None
        prof_name = str(profile.get("name") or "")

        specs: list[ProxySpec] = []
        order_left: int | None = None

        if response_format == "json":
            try:
                payload = resp.json()
            except Exception as exc:
                snippet = (resp.text or "")[:200]
                raise RuntimeError(f"代理提取接口返回的不是有效 JSON：{snippet}") from exc

            list_path = str(pool_cfg.get("listJsonPath") or "").strip()
            raw_items = extract_json_dot_path(payload, list_path)
            if not isinstance(raw_items, list):
                raise RuntimeError(
                    f"JSON 路径 '{list_path or '$'}' 未提取到代理列表（实际类型：{type(raw_items).__name__}）。"
                )
            for item in raw_items:
                parsed_spec = self._parse_json_item(
                    item,
                    default_protocol=default_proto,
                    prof_id=prof_id,
                    prof_name=prof_name,
                    fallback_user=fallback_user,
                    fallback_pass=fallback_pass,
                    bypass=bypass,
                )
                if parsed_spec is not None:
                    specs.append(parsed_spec)

            quota_path = str(pool_cfg.get("quotaJsonPath") or "").strip()
            if quota_path:
                order_left = _parse_int_or_none(extract_json_dot_path(payload, quota_path))
        elif response_format == "text_lines":
            for raw_line in (resp.text or "").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                spec = parse_proxy_url(line, default_protocol=default_proto, name=prof_name)
                spec.id = prof_id
                spec.name = prof_name or spec.name
                if not spec.username and fallback_user:
                    spec.username = fallback_user
                if not spec.password and fallback_pass:
                    spec.password = fallback_pass
                if bypass and not spec.bypass:
                    spec.bypass = bypass
                specs.append(spec)
        else:
            raise ValueError(f"不支持的响应格式：{response_format}")

        if not specs:
            raise RuntimeError("代理提取接口未返回任何有效代理节点。")

        relay_url = str(pool_cfg.get("relayProxyUrl") or "").strip()
        if relay_url:
            for s in specs:
                s.relay_url = relay_url

        return PoolFetchResult(specs=specs, order_left_count=order_left)


class DynamicProxyPoolManager:
    """Async-first, single-flight dynamic proxy pool manager with thread-safe telemetry."""

    def __init__(
        self,
        store: DesktopStore | None = None,
        *,
        http_client_factory: Callable[[], httpx.AsyncClient] | None = None,
        monotonic_fn: Callable[[], float] = time.monotonic,
        wall_clock_fn: Callable[[], float] = time.time,
        fetch_timeout_s: float = 15.0,
    ) -> None:
        self.store = store
        self._http_client_factory = http_client_factory
        self._monotonic = monotonic_fn
        self._wall_clock = wall_clock_fn
        self._fetch_timeout_s = float(fetch_timeout_s)
        self._meta_lock = threading.RLock()
        self._states: dict[str, ProfilePoolState] = {}
        self._providers: dict[str, Any] = {
            "kdl_dps": KdlDpsProvider(),
            "generic_http_api": GenericHttpApiProvider(),
        }

    def _get_or_create_state(self, profile_id: str, pool_cfg: dict[str, Any] | None = None) -> ProfilePoolState:
        with self._meta_lock:
            state = self._states.get(profile_id)
            if state is None:
                state = ProfilePoolState()
                self._states[profile_id] = state
            if isinstance(pool_cfg, dict):
                if pool_cfg.get("poolSize") is not None:
                    state.pool_size = int(pool_cfg["poolSize"])
                if pool_cfg.get("quotaWarnThreshold") is not None:
                    state.quota_warn_threshold = int(pool_cfg["quotaWarnThreshold"])
            return state

    def _get_provider(self, provider_kind: str) -> Any:
        kind = str(provider_kind or "").strip().lower()
        provider = self._providers.get(kind)
        if provider is None:
            raise ValueError(f"不支持的动态代理提供商：{provider_kind!r}")
        return provider

    def _prune_expired_locked(self, state: ProfilePoolState, now_mono: float) -> int:
        before = len(state.entries)
        live = [e for e in state.entries if e.expires_at > now_mono]
        if len(live) != before:
            state.entries = live
            live_eps = {e.endpoint for e in live}
            stale_keys = [sk for sk, ep in state.session_bindings.items() if ep not in live_eps]
            for sk in stale_keys:
                state.session_bindings.pop(sk, None)
        return before - len(live)

    async def _fetch_from_provider(self, profile: dict[str, Any], *, count: int) -> PoolFetchResult:
        provider = self._get_provider(str(profile.get("providerKind") or ""))
        if self._http_client_factory is not None:
            client = self._http_client_factory()
            async with client:
                return await provider.fetch(profile, count=count, client=client, now_wall=self._wall_clock)
        pool_cfg = profile.get("poolConfig") if isinstance(profile.get("poolConfig"), dict) else {}
        relay_url = str(pool_cfg.get("relayProxyUrl") or "").strip() or None
        client_kwargs: dict[str, Any] = {"timeout": self._fetch_timeout_s, "trust_env": False}
        if relay_url:
            client_kwargs["proxy"] = relay_url
        async with httpx.AsyncClient(**client_kwargs) as client:
            return await provider.fetch(profile, count=count, client=client, now_wall=self._wall_clock)

    def _build_entries(
        self,
        specs: list[ProxySpec],
        *,
        ttl_seconds: int,
        refresh_buffer_seconds: int,
    ) -> list[PoolLeaseEntry]:
        now_mono = self._monotonic()
        now_wall_dt = datetime.fromtimestamp(self._wall_clock(), tz=timezone.utc)
        eff_ttl = max(1.0, float(ttl_seconds - refresh_buffer_seconds))
        exp_mono = now_mono + eff_ttl
        exp_wall = (now_wall_dt + timedelta(seconds=eff_ttl)).isoformat()
        entries: list[PoolLeaseEntry] = []
        seen: set[str] = set()
        for spec in specs:
            ep = format_endpoint_key(spec.host, spec.port)
            if ep in seen:
                continue
            seen.add(ep)
            entries.append(
                PoolLeaseEntry(
                    spec=spec,
                    endpoint=ep,
                    fetched_at=now_mono,
                    expires_at=exp_mono,
                    expires_at_wall=exp_wall,
                )
            )
        return entries

    def _normalize_profile_pool(self, profile: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        if str(profile.get("sourceType") or "static") != "dynamic_pool":
            raise ValueError("该代理配置不是动态代理池。")
        provider_kind = str(profile.get("providerKind") or "").strip().lower()
        raw_cfg = profile.get("poolConfig") if isinstance(profile.get("poolConfig"), dict) else {}
        eff_proto, norm_cfg = normalize_dynamic_pool_config(
            provider_kind,
            raw_cfg,
            protocol=str(profile.get("protocol") or "") or None,
        )
        return eff_proto, norm_cfg

    async def acquire(
        self,
        profile: dict[str, Any],
        *,
        session_key: str | None = None,
        force_rotate: bool = False,
        min_fetch_count: int | None = None,
    ) -> ProxySpec:
        """Acquire a live ProxySpec lease from the dynamic pool (single-flight refill per profile)."""
        _, pool_cfg = self._normalize_profile_pool(profile)
        profile_id = str(profile.get("id") or "").strip()
        if not profile_id:
            # Unsaved profile -> direct ephemeral fetch of 1
            res = await self._fetch_from_provider(profile, count=1)
            return res.specs[0]

        pool_size = int(pool_cfg["poolSize"])
        ttl_seconds = int(pool_cfg["ttlSeconds"])
        refresh_buffer = int(pool_cfg["refreshBufferSeconds"])
        rotation_policy = str(pool_cfg["rotationPolicy"])
        skey = str(session_key or "").strip() or None

        state = self._get_or_create_state(profile_id, pool_cfg)

        async with state.lock:
            now_mono = self._monotonic()
            with self._meta_lock:
                self._prune_expired_locked(state, now_mono)

                # 1. Sticky / per-task fast-path if already bound to a healthy live lease
                if rotation_policy in ("sticky_session", "per_task") and skey and not force_rotate:
                    bound_ep = state.session_bindings.get(skey)
                    if bound_ep:
                        for entry in state.entries:
                            if entry.endpoint == bound_ep:
                                return entry.spec

                # 2. Force-rotate evicts the session's previous lease immediately.
                # For a brand-new named session (prev_ep is None), never evict another
                # active session's live lease — allocate an unbound lease or fetch 1 on demand.
                avoid_endpoint: str | None = None
                if force_rotate:
                    prev_ep = state.session_bindings.pop(skey, None) if skey else None
                    if prev_ep:
                        avoid_endpoint = prev_ep
                        before = len(state.entries)
                        state.entries = [e for e in state.entries if e.endpoint != prev_ep]
                        if len(state.entries) < before:
                            state.evicted_count += 1
                        stale_keys = [k for k, ep in state.session_bindings.items() if ep == prev_ep]
                        for k in stale_keys:
                            state.session_bindings.pop(k, None)
                    elif not skey and state.entries:
                        evicted = state.entries.pop(0)
                        avoid_endpoint = evicted.endpoint
                        state.evicted_count += 1
                        stale_keys = [k for k, ep in state.session_bindings.items() if ep == evicted.endpoint]
                        for k in stale_keys:
                            state.session_bindings.pop(k, None)

                live_count = len(state.entries)
                candidates_now = [e for e in state.entries if e.endpoint != avoid_endpoint]
                if min_fetch_count is not None:
                    need = max(0, int(min_fetch_count) - len(candidates_now))
                elif rotation_policy == "per_request":
                    need = max(0, pool_size - live_count)
                else:
                    # On-demand quota-preserving refill for sticky_session / per_task:
                    # only fetch 1 IP when no unbound live lease is available and pool_size allows it.
                    if not candidates_now:
                        need = 1
                    elif skey is not None:
                        bound_eps = set(state.session_bindings.values())
                        has_unbound = any(e.endpoint not in bound_eps for e in candidates_now)
                        need = 1 if (not has_unbound and live_count < pool_size) else 0
                    else:
                        need = 0

            # 3. Single-flight refill when pool is empty or below target size
            if need > 0:
                try:
                    fetch_res = await self._fetch_from_provider(profile, count=need)
                    new_entries = self._build_entries(
                        fetch_res.specs,
                        ttl_seconds=ttl_seconds,
                        refresh_buffer_seconds=refresh_buffer,
                    )
                    now_wall_iso = datetime.fromtimestamp(self._wall_clock(), tz=timezone.utc).isoformat()
                    with self._meta_lock:
                        self._prune_expired_locked(state, self._monotonic())
                        by_ep = {e.endpoint: e for e in state.entries}
                        for ne in new_entries:
                            by_ep[ne.endpoint] = ne
                        state.entries = list(by_ep.values())[:pool_size]
                        state.last_fetch_at = now_wall_iso
                        state.last_error = None
                        if fetch_res.order_left_count is not None:
                            state.order_left_count = fetch_res.order_left_count
                except Exception as exc:
                    safe_err = sanitize_proxy_error(exc, profile)
                    with self._meta_lock:
                        state.last_error = safe_err
                        remaining = list(state.entries)
                    if not remaining:
                        raise RuntimeError(safe_err) from exc
                    log.warning(
                        "Dynamic proxy pool '%s' refill failed (%s); serving from %d live cached lease(s).",
                        profile_id,
                        safe_err,
                        len(remaining),
                    )

            # 4. Select a lease according to rotationPolicy
            with self._meta_lock:
                self._prune_expired_locked(state, self._monotonic())
                if not state.entries:
                    raise RuntimeError(state.last_error or "动态代理池中暂无可用节点。")

                candidates = [e for e in state.entries if e.endpoint != avoid_endpoint] or list(state.entries)
                if rotation_policy == "per_request":
                    chosen = candidates[state.rr_cursor % len(candidates)]
                    state.rr_cursor += 1
                else:
                    # Prefer an entry not already bound to another session if available
                    bound_eps = set(state.session_bindings.values())
                    unbound = [e for e in candidates if e.endpoint not in bound_eps]
                    pick_pool = unbound if unbound else candidates
                    chosen = pick_pool[state.rr_cursor % len(pick_pool)]
                    state.rr_cursor += 1
                    if skey:
                        state.session_bindings[skey] = chosen.endpoint
                return chosen.spec

    async def acquire_for_test(
        self,
        profile: dict[str, Any],
        *,
        ephemeral: bool = False,
    ) -> tuple[ProxySpec, int | None]:
        """Acquire one live IP for connectivity testing without over-consuming quota."""
        self._normalize_profile_pool(profile)
        profile_id = str(profile.get("id") or "").strip()
        if ephemeral or not profile_id:
            res = await self._fetch_from_provider(profile, count=1)
            return res.specs[0], res.order_left_count

        spec = await self.acquire(profile, session_key=None, force_rotate=False, min_fetch_count=1)
        with self._meta_lock:
            state = self._states.get(profile_id)
            order_left = state.order_left_count if state is not None else None
        return spec, order_left

    async def refresh_pool(
        self,
        profile: dict[str, Any],
        *,
        force_replace: bool = False,
    ) -> dict[str, Any]:
        """Refill pool up to `poolSize` (or replace with fresh entries if already full / `force_replace=True`)."""
        _, pool_cfg = self._normalize_profile_pool(profile)
        profile_id = str(profile.get("id") or "").strip()
        if not profile_id:
            raise ValueError("缺少代理配置 ID。")

        pool_size = int(pool_cfg["poolSize"])
        ttl_seconds = int(pool_cfg["ttlSeconds"])
        refresh_buffer = int(pool_cfg["refreshBufferSeconds"])
        state = self._get_or_create_state(profile_id, pool_cfg)

        async with state.lock:
            with self._meta_lock:
                self._prune_expired_locked(state, self._monotonic())
                current_count = len(state.entries)
            replace = bool(force_replace) or current_count >= pool_size
            fetch_count = pool_size if replace else max(1, pool_size - current_count)
            try:
                fetch_res = await self._fetch_from_provider(profile, count=fetch_count)
            except Exception as exc:
                safe_err = sanitize_proxy_error(exc, profile)
                with self._meta_lock:
                    state.last_error = safe_err
                raise RuntimeError(safe_err) from exc

            new_entries = self._build_entries(
                fetch_res.specs,
                ttl_seconds=ttl_seconds,
                refresh_buffer_seconds=refresh_buffer,
            )
            now_wall_iso = datetime.fromtimestamp(self._wall_clock(), tz=timezone.utc).isoformat()
            with self._meta_lock:
                if replace:
                    state.entries = new_entries[:pool_size]
                    state.session_bindings.clear()
                    state.rr_cursor = 0
                else:
                    self._prune_expired_locked(state, self._monotonic())
                    by_ep = {e.endpoint: e for e in state.entries}
                    for ne in new_entries:
                        by_ep[ne.endpoint] = ne
                    state.entries = list(by_ep.values())[:pool_size]
                state.last_fetch_at = now_wall_iso
                state.last_error = None
                if fetch_res.order_left_count is not None:
                    state.order_left_count = fetch_res.order_left_count

        return self.get_pool_status(profile_id, pool_config=pool_cfg)

    def report_failure(
        self,
        profile_id: str,
        proxy_url_or_hostport: str,
        reason: str = "",
    ) -> bool:
        """Immediately evict a failed/blocked proxy endpoint from the profile's live pool."""
        pid = str(profile_id or "").strip()
        target_ep = extract_endpoint_key(proxy_url_or_hostport)
        if not pid or not target_ep:
            return False
        with self._meta_lock:
            state = self._states.get(pid)
            if state is None:
                return False
            self._prune_expired_locked(state, self._monotonic())
            before = len(state.entries)
            kept: list[PoolLeaseEntry] = []
            for entry in state.entries:
                if entry.endpoint == target_ep:
                    entry.fail_count += 1
                    continue
                kept.append(entry)
            evicted = len(kept) < before
            state.entries = kept
            if evicted:
                state.evicted_count += 1
            stale_keys = [sk for sk, ep in state.session_bindings.items() if ep == target_ep]
            for sk in stale_keys:
                state.session_bindings.pop(sk, None)
        if evicted:
            log.info(
                "Evicted dynamic proxy lease %s from pool '%s' (reason=%s)",
                target_ep,
                pid,
                (reason or "failure")[:160],
            )
        return evicted

    def release_sessions_by_prefixes(self, prefixes: tuple[str, ...] | list[str]) -> int:
        """Unbind session_keys matching any prefix without evicting healthy leases so future runs can reuse remaining TTL."""
        cleaned = tuple(str(p).strip() for p in prefixes if str(p).strip())
        if not cleaned:
            return 0
        released = 0
        with self._meta_lock:
            for state in self._states.values():
                to_drop = [
                    sk
                    for sk in state.session_bindings
                    if any(sk == prefix or sk.startswith(prefix) for prefix in cleaned)
                ]
                for sk in to_drop:
                    state.session_bindings.pop(sk, None)
                    released += 1
        return released

    def clear_pool(
        self,
        profile_id: str,
        *,
        drop_state: bool = False,
        pool_config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Clear all active leases and session bindings for a profile."""
        pid = str(profile_id or "").strip()
        with self._meta_lock:
            if drop_state:
                self._states.pop(pid, None)
            else:
                state = self._states.get(pid)
                if state is not None:
                    state.entries.clear()
                    state.session_bindings.clear()
                    state.rr_cursor = 0
                    state.last_error = None
        return self.get_pool_status(pid, pool_config=pool_config)

    def get_pool_status(
        self,
        profile_id: str,
        *,
        pool_config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Thread-safe snapshot of live pool telemetry (contains zero raw credentials)."""
        pid = str(profile_id or "").strip()
        cfg = pool_config if isinstance(pool_config, dict) else {}
        with self._meta_lock:
            state = self._states.get(pid)
            if state is not None:
                self._prune_expired_locked(state, self._monotonic())
                pool_size = int(cfg.get("poolSize") or state.pool_size or 5)
                warn_threshold = int(
                    cfg["quotaWarnThreshold"]
                    if cfg.get("quotaWarnThreshold") is not None
                    else state.quota_warn_threshold
                )
                order_left = state.order_left_count
                low_warn = bool(order_left is not None and warn_threshold > 0 and order_left <= warn_threshold)
                return {
                    "activeCount": len(state.entries),
                    "poolSize": pool_size,
                    "orderLeftCount": order_left,
                    "lowQuotaWarning": low_warn,
                    "lastFetchAt": state.last_fetch_at,
                    "lastError": state.last_error,
                    "evictedCount": state.evicted_count,
                    "leases": [
                        {
                            "endpoint": e.endpoint,
                            "protocol": e.spec.protocol,
                            "expiresAt": e.expires_at_wall,
                            "failCount": e.fail_count,
                        }
                        for e in state.entries
                    ],
                }

        pool_size = int(cfg.get("poolSize") or 5)
        return {
            "activeCount": 0,
            "poolSize": pool_size,
            "orderLeftCount": None,
            "lowQuotaWarning": False,
            "lastFetchAt": None,
            "lastError": None,
            "evictedCount": 0,
            "leases": [],
        }
