"""Proxy network models, URL parsing, local SOCKS4/SOCKS5 bridge, and egress testing."""

from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
import ipaddress
import re
import socket
import ssl
import time
from typing import Any, Awaitable, Callable
from urllib.parse import quote, unquote, urlsplit

import httpx
import socksio.socks5 as s5

VALID_PROXY_PROTOCOLS: tuple[str, ...] = ("http", "https", "socks5", "socks5h", "socks4")

IPV4_CHECK_URL = "https://api.ipify.org?format=json"
IPV4_FALLBACK_URLS: tuple[str, ...] = (
    "https://api.ipify.org?format=json",
    "https://myip.ipip.net/json",
    "http://ip.3322.net",
)
IPV6_CHECK_URL = "https://api6.ipify.org?format=json"
GEO_CHECK_TEMPLATE = "https://ipwho.is/{}?fields=ip,success,country_code,region,city,timezone.id"


@dataclass(slots=True)
class ProxySpec:
    """Normalized proxy specification used by BrowserSession, HTTP requests, and tests."""

    protocol: str
    host: str
    port: int
    username: str = ""
    password: str = ""
    bypass: str = ""
    relay_url: str = ""
    id: str | None = None
    name: str = ""
    country_code: str = ""
    timezone: str = ""
    exit_ip: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ProxySpec:
        last_test = data.get("lastTest") if isinstance(data.get("lastTest"), dict) else {}
        pool_cfg = data.get("poolConfig") if isinstance(data.get("poolConfig"), dict) else {}
        relay_url = str(data.get("relayUrl") or pool_cfg.get("relayProxyUrl") or "").strip()
        return cls(
            id=str(data.get("id") or "") or None,
            name=str(data.get("name") or ""),
            protocol=normalize_proxy_protocol(str(data.get("protocol") or "http")),
            host=str(data.get("host") or "").strip(),
            port=int(data.get("port") or 0),
            username=str(data.get("username") or ""),
            password=str(data.get("password") or ""),
            bypass=str(data.get("bypass") or "").strip(),
            relay_url=relay_url,
            country_code=str(data.get("countryCode") or last_test.get("countryCode") or ""),
            timezone=str(data.get("timezone") or last_test.get("timezone") or ""),
            exit_ip=str(data.get("exitIp") or last_test.get("ipv4") or last_test.get("ipv6") or ""),
        )

    @property
    def display_label(self) -> str:
        return self.name or f"{self.protocol.upper()} {self.host}:{self.port}"

    def as_url(self) -> str:
        """Return an httpx-compatible proxy URL for non-SOCKS4 transports."""
        return proxy_spec_to_httpx_url(self)

    def httpx_url(self) -> str:
        """Alias for `as_url()`."""
        return self.as_url()

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name or f"{self.protocol.upper()} {self.host}:{self.port}",
            "protocol": self.protocol,
            "host": self.host,
            "port": self.port,
            "countryCode": self.country_code or None,
            "timezone": self.timezone or None,
            "exitIp": self.exit_ip or None,
        }


@dataclass(slots=True)
class ProxyResolverContext:
    """Callback bundle letting Actuator resolve named proxy profiles & overrides."""

    resolve_profile: Callable[[str | None], dict[str, Any] | None]
    list_enabled_profiles: Callable[[str | None], list[dict[str, Any]]] = field(default=lambda _g=None: [])
    default_override: dict[str, Any] | None = None
    acquire_dynamic: Callable[..., Awaitable[ProxySpec]] | None = None
    report_failure: Callable[[str, str, str], Any] | None = None


def normalize_proxy_protocol(raw: str) -> str:
    proto = raw.strip().lower()
    if proto == "socks":
        proto = "socks5"
    if proto not in VALID_PROXY_PROTOCOLS:
        raise ValueError(f"不支持的代理协议：{raw!r}（仅支持 http / https / socks5 / socks5h / socks4）。")
    return proto


def _format_host(host: str) -> str:
    cleaned = host.strip().strip("[]")
    if ":" in cleaned:
        return f"[{cleaned}]"
    return cleaned


def _validate_host_port(host: str, port: int) -> None:
    if not host or any(ch.isspace() for ch in host):
        raise ValueError("代理主机地址无效。")
    if not (1 <= int(port) <= 65535):
        raise ValueError("代理端口必须在 1–65535 之间。")


def parse_proxy_url(raw: str, *, default_protocol: str = "http", name: str = "") -> ProxySpec:
    """Parse common proxy notations:
    - protocol://[user[:pass]@]host:port
    - [user[:pass]@]host:port
    - host:port:user:pass
    """
    text = str(raw or "").strip()
    if not text:
        raise ValueError("代理地址不能为空。")
    fallback_proto = normalize_proxy_protocol(default_protocol)

    # Support optional leading alias delimiter (`备注|socks5://...` or `备注|127.0.0.1:7890`)
    if "|" in text:
        alias_part, rest_part = text.split("|", 1)
        if rest_part.strip() and "://" not in alias_part and "@" not in alias_part:
            if not name:
                name = alias_part.strip()
            text = rest_part.strip()

    if "://" in text:
        parsed = urlsplit(text)
        proto = normalize_proxy_protocol(parsed.scheme or fallback_proto)
        host = (parsed.hostname or "").strip()
        try:
            port = int(parsed.port or 0)
        except ValueError as exc:
            raise ValueError("代理端口格式无效。") from exc
        username = unquote(parsed.username or "")
        password = unquote(parsed.password or "")
        _validate_host_port(host, port)
        return ProxySpec(
            protocol=proto,
            host=host,
            port=port,
            username=username,
            password=password,
            name=name or f"{proto.upper()} {host}:{port}",
        )

    if "@" in text:
        parsed = urlsplit(f"{fallback_proto}://{text}")
        host = (parsed.hostname or "").strip()
        try:
            port = int(parsed.port or 0)
        except ValueError as exc:
            raise ValueError("代理端口格式无效。") from exc
        username = unquote(parsed.username or "")
        password = unquote(parsed.password or "")
        _validate_host_port(host, port)
        return ProxySpec(
            protocol=fallback_proto,
            host=host,
            port=port,
            username=username,
            password=password,
            name=name or f"{fallback_proto.upper()} {host}:{port}",
        )

    # Support `[ipv6]:port` without scheme
    ipv6_match = re.fullmatch(r"\[([0-9a-fA-F:]+)\]:(\d{1,5})(?::([^:]+):(.*))?", text)
    if ipv6_match:
        host = ipv6_match.group(1)
        port = int(ipv6_match.group(2))
        username = ipv6_match.group(3) or ""
        password = ipv6_match.group(4) or ""
        _validate_host_port(host, port)
        return ProxySpec(
            protocol=fallback_proto,
            host=host,
            port=port,
            username=username,
            password=password,
            name=name or f"{fallback_proto.upper()} [{host}]:{port}",
        )

    # Support `host:port:user:pass` or `host:port`
    parts = text.split(":", 3)
    if len(parts) == 2:
        host, port_str = parts
        if not port_str.isdigit():
            raise ValueError(f"无法解析代理端口：{text!r}")
        port = int(port_str)
        _validate_host_port(host, port)
        return ProxySpec(
            protocol=fallback_proto,
            host=host.strip(),
            port=port,
            name=name or f"{fallback_proto.upper()} {host.strip()}:{port}",
        )
    if len(parts) == 4 and parts[1].isdigit():
        host, port_str, username, password = parts
        port = int(port_str)
        _validate_host_port(host, port)
        return ProxySpec(
            protocol=fallback_proto,
            host=host.strip(),
            port=port,
            username=username,
            password=password,
            name=name or f"{fallback_proto.upper()} {host.strip()}:{port}",
        )

    raise ValueError(f"无法识别的代理格式：{text!r}")


def parse_bulk_proxies(text: str, *, default_protocol: str = "http") -> tuple[list[ProxySpec], list[dict[str, Any]]]:
    """Parse multi-line proxy text into valid ProxySpec entries and skipped line errors."""
    valid: list[ProxySpec] = []
    skipped: list[dict[str, Any]] = []
    for idx, line in enumerate(str(text or "").splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        try:
            valid.append(parse_proxy_url(stripped, default_protocol=default_protocol))
        except ValueError as exc:
            skipped.append({"line": idx, "raw": stripped[:160], "reason": str(exc)})
    return valid, skipped


def proxy_spec_to_httpx_url(spec: ProxySpec) -> str:
    """Format a ProxySpec as an httpx-compatible URL (supports http/https/socks5/socks5h)."""
    auth = ""
    if spec.username or spec.password:
        auth = f"{quote(spec.username, safe='')}:{quote(spec.password, safe='')}@"
    return f"{spec.protocol}://{auth}{_format_host(spec.host)}:{int(spec.port)}"


def proxy_spec_to_playwright_dict(spec: ProxySpec) -> dict[str, str]:
    """Format a ProxySpec for Playwright/Chromium `proxy` option."""
    server_proto = "socks5" if spec.protocol == "socks5h" else spec.protocol
    cfg: dict[str, str] = {"server": f"{server_proto}://{_format_host(spec.host)}:{int(spec.port)}"}
    if spec.username:
        cfg["username"] = spec.username
    if spec.password:
        cfg["password"] = spec.password
    if spec.bypass:
        cfg["bypass"] = spec.bypass
    return cfg


def needs_local_socks_bridge(spec: ProxySpec) -> bool:
    """Chromium does not support username/password auth on SOCKS5 or chained relay hops; bridge via local HTTP CONNECT."""
    if spec.relay_url:
        return True
    if spec.protocol == "socks4":
        return True
    return spec.protocol in ("socks5", "socks5h") and bool(spec.username or spec.password)


def needs_local_proxy_bridge_for_cdp(spec: ProxySpec) -> bool:
    """Direct Chromium `--proxy-server` flags cannot carry credentials or relay hops safely; route through loopback bridge."""
    if needs_local_socks_bridge(spec):
        return True
    if spec.protocol == "https":
        return True
    return bool(spec.username or spec.password)


async def _open_raw_http_connect(
    relay_spec: ProxySpec,
    target_host: str,
    target_port: int,
    *,
    timeout_s: float = 10.0,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    ssl_ctx = ssl.create_default_context() if relay_spec.protocol == "https" else None
    u_reader, u_writer = await asyncio.wait_for(
        asyncio.open_connection(relay_spec.host, int(relay_spec.port), ssl=ssl_ctx),
        timeout=timeout_s,
    )
    try:
        authority = f"{_format_host(target_host)}:{int(target_port)}"
        req_lines = [f"CONNECT {authority} HTTP/1.1", f"Host: {authority}"]
        if relay_spec.username or relay_spec.password:
            token = base64.b64encode(f"{relay_spec.username}:{relay_spec.password}".encode("utf-8")).decode("ascii")
            req_lines.append(f"Proxy-Authorization: Basic {token}")
        req_lines.extend(["", ""])
        u_writer.write("\r\n".join(req_lines).encode("latin-1"))
        await u_writer.drain()
        reply_head = await asyncio.wait_for(u_reader.readuntil(b"\r\n\r\n"), timeout=timeout_s)
        status_line = reply_head.decode("latin-1", errors="replace").split("\r\n", 1)[0]
        parts = status_line.split(" ", 2)
        code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
        if not (200 <= code < 300):
            raise RuntimeError(f"前置中转 HTTP 代理 CONNECT 失败：{status_line}")
        return u_reader, u_writer
    except BaseException:
        u_writer.close()
        with suppress(OSError):
            await u_writer.wait_closed()
        raise


async def _open_tcp_stream(
    host: str,
    port: int,
    *,
    relay_url: str = "",
    timeout_s: float = 10.0,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    clean_relay = str(relay_url or "").strip()
    if not clean_relay:
        return await asyncio.wait_for(asyncio.open_connection(host, int(port)), timeout=timeout_s)
    relay_spec = parse_proxy_url(clean_relay, default_protocol="socks5")
    relay_spec.relay_url = ""
    if relay_spec.protocol in ("http", "https"):
        return await _open_raw_http_connect(relay_spec, host, int(port), timeout_s=timeout_s)
    if relay_spec.protocol == "socks4":
        return await _connect_upstream_socks4(relay_spec, host, int(port), timeout_s=timeout_s)
    return await _connect_upstream_socks5(relay_spec, host, int(port), timeout_s=timeout_s)


async def _relay_streams(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
) -> None:
    try:
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
    except (OSError, asyncio.CancelledError):
        pass
    finally:
        with suppress(OSError):
            if writer.can_write_eof():
                writer.write_eof()


async def _connect_upstream_socks5(
    spec: ProxySpec,
    target_host: str,
    target_port: int,
    *,
    timeout_s: float = 10.0,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    u_reader, u_writer = await _open_tcp_stream(
        spec.host,
        int(spec.port),
        relay_url=spec.relay_url,
        timeout_s=timeout_s,
    )
    try:
        conn = s5.SOCKS5Connection()
        methods = [s5.SOCKS5AuthMethod.NO_AUTH_REQUIRED]
        if spec.username or spec.password:
            methods.append(s5.SOCKS5AuthMethod.USERNAME_PASSWORD)
        conn.send(s5.SOCKS5AuthMethodsRequest(methods))
        u_writer.write(conn.data_to_send())
        await u_writer.drain()

        auth_reply_raw = await asyncio.wait_for(u_reader.readexactly(2), timeout=timeout_s)
        auth_reply = conn.receive_data(auth_reply_raw)
        if isinstance(auth_reply, s5.SOCKS5AuthReply) and auth_reply.method == s5.SOCKS5AuthMethod.NO_ACCEPTABLE_METHODS:
            raise RuntimeError("SOCKS5 代理拒绝了认证方式。")

        if conn.state == s5.SOCKS5State.CLIENT_WAITING_FOR_USERNAME_PASSWORD:
            conn.send(
                s5.SOCKS5UsernamePasswordRequest(
                    spec.username.encode("utf-8"),
                    spec.password.encode("utf-8"),
                )
            )
            u_writer.write(conn.data_to_send())
            await u_writer.drain()
            up_reply_raw = await asyncio.wait_for(u_reader.readexactly(2), timeout=timeout_s)
            up_reply = conn.receive_data(up_reply_raw)
            if isinstance(up_reply, s5.SOCKS5UsernamePasswordReply) and not up_reply.success:
                raise RuntimeError("SOCKS5 代理用户名或密码认证失败。")

        conn.send(s5.SOCKS5CommandRequest.from_address(s5.SOCKS5Command.CONNECT, (target_host, int(target_port))))
        u_writer.write(conn.data_to_send())
        await u_writer.drain()

        head = await asyncio.wait_for(u_reader.readexactly(4), timeout=timeout_s)
        atyp = head[3]
        if atyp == 1:
            tail = await asyncio.wait_for(u_reader.readexactly(4 + 2), timeout=timeout_s)
        elif atyp == 3:
            alen = await asyncio.wait_for(u_reader.readexactly(1), timeout=timeout_s)
            tail = alen + await asyncio.wait_for(u_reader.readexactly(alen[0] + 2), timeout=timeout_s)
        elif atyp == 4:
            tail = await asyncio.wait_for(u_reader.readexactly(16 + 2), timeout=timeout_s)
        else:
            raise RuntimeError(f"SOCKS5 代理返回了未知地址类型：{atyp}")
        cmd_reply = conn.receive_data(head + tail)
        if isinstance(cmd_reply, s5.SOCKS5Reply) and cmd_reply.reply_code != s5.SOCKS5ReplyCode.SUCCEEDED:
            raise RuntimeError(f"SOCKS5 代理建连失败（code={cmd_reply.reply_code}）。")
        return u_reader, u_writer
    except BaseException:
        u_writer.close()
        with suppress(OSError):
            await u_writer.wait_closed()
        raise


async def _connect_upstream_socks4(
    spec: ProxySpec,
    target_host: str,
    target_port: int,
    *,
    timeout_s: float = 10.0,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    u_reader, u_writer = await _open_tcp_stream(
        spec.host,
        int(spec.port),
        relay_url=spec.relay_url,
        timeout_s=timeout_s,
    )
    try:
        user_bytes = spec.username.encode("utf-8", errors="replace")
        try:
            ipv4_bytes = ipaddress.IPv4Address(target_host).packed
            pkt = (
                bytes([4, 1])
                + int(target_port).to_bytes(2, "big")
                + ipv4_bytes
                + user_bytes
                + b"\x00"
            )
        except ipaddress.AddressValueError:
            # SOCKS4a domain name extension: 0.0.0.1 + domain\0
            pkt = (
                bytes([4, 1])
                + int(target_port).to_bytes(2, "big")
                + b"\x00\x00\x00\x01"
                + user_bytes
                + b"\x00"
                + target_host.encode("idna")
                + b"\x00"
            )
        u_writer.write(pkt)
        await u_writer.drain()
        rep = await asyncio.wait_for(u_reader.readexactly(8), timeout=timeout_s)
        if len(rep) < 2 or rep[1] != 0x5A:
            raise RuntimeError(f"SOCKS4 代理连接失败（status={rep[1] if len(rep) > 1 else 'eof'}）。")
        return u_reader, u_writer
    except BaseException:
        u_writer.close()
        with suppress(OSError):
            await u_writer.wait_closed()
        raise


def _parse_host_port(authority: str, default_port: int) -> tuple[str, int]:
    text = authority.strip()
    if text.startswith("["):
        end = text.find("]")
        host = text[1:end] if end != -1 else text
        rest = text[end + 1 :] if end != -1 else ""
        if rest.startswith(":") and rest[1:].isdigit():
            return host, int(rest[1:])
        return host, default_port
    if ":" in text:
        host, port_s = text.rsplit(":", 1)
        if port_s.isdigit():
            return host, int(port_s)
    return text, default_port


class LocalProxyBridge:
    """Translates local unauthenticated HTTP CONNECT/HTTP proxy requests into upstream SOCKS4/SOCKS5 or HTTP(S) proxies."""

    def __init__(self, spec: ProxySpec) -> None:
        self.spec = spec
        self._server: asyncio.AbstractServer | None = None
        self.port: int = 0
        self._tasks: set[asyncio.Task[Any]] = set()
        self._writers: set[asyncio.StreamWriter] = set()

    @property
    def local_http_url(self) -> str:
        if not self.port:
            raise RuntimeError("LocalProxyBridge 尚未启动。")
        return f"http://127.0.0.1:{self.port}"

    async def start(self) -> str:
        if self._server is not None and self.port:
            return self.local_http_url
        self._server = await asyncio.start_server(self._handle_client, "127.0.0.1", 0)
        sock = self._server.sockets[0]
        self.port = int(sock.getsockname()[1])
        return self.local_http_url

    def _proxy_auth_header(self) -> str | None:
        if not (self.spec.username or self.spec.password):
            return None
        token = base64.b64encode(f"{self.spec.username}:{self.spec.password}".encode("utf-8")).decode("ascii")
        return f"Proxy-Authorization: Basic {token}"

    async def _open_upstream_http_proxy(self, *, timeout_s: float = 10.0) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        ssl_ctx = ssl.create_default_context() if self.spec.protocol == "https" else None
        if not self.spec.relay_url:
            return await asyncio.wait_for(
                asyncio.open_connection(self.spec.host, int(self.spec.port), ssl=ssl_ctx),
                timeout=timeout_s,
            )
        u_reader, u_writer = await _open_tcp_stream(
            self.spec.host,
            int(self.spec.port),
            relay_url=self.spec.relay_url,
            timeout_s=timeout_s,
        )
        if ssl_ctx is not None:
            try:
                await asyncio.wait_for(
                    u_writer.start_tls(ssl_ctx, server_hostname=self.spec.host),
                    timeout=timeout_s,
                )
            except BaseException:
                u_writer.close()
                with suppress(OSError):
                    await u_writer.wait_closed()
                raise
        return u_reader, u_writer

    async def _connect_upstream_http_connect(
        self,
        target_host: str,
        target_port: int,
        *,
        timeout_s: float = 10.0,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        u_reader, u_writer = await self._open_upstream_http_proxy(timeout_s=timeout_s)
        try:
            authority = f"{_format_host(target_host)}:{int(target_port)}"
            req_lines = [f"CONNECT {authority} HTTP/1.1", f"Host: {authority}"]
            auth_hdr = self._proxy_auth_header()
            if auth_hdr:
                req_lines.append(auth_hdr)
            req_lines.extend(["", ""])
            u_writer.write("\r\n".join(req_lines).encode("latin-1"))
            await u_writer.drain()
            reply_head = await asyncio.wait_for(u_reader.readuntil(b"\r\n\r\n"), timeout=timeout_s)
            status_line = reply_head.decode("latin-1", errors="replace").split("\r\n", 1)[0]
            parts = status_line.split(" ", 2)
            code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
            if not (200 <= code < 300):
                raise RuntimeError(f"上游 HTTP 代理 CONNECT 失败：{status_line}")
            return u_reader, u_writer
        except BaseException:
            u_writer.close()
            with suppress(OSError):
                await u_writer.wait_closed()
            raise

    async def _connect_upstream(self, host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if self.spec.protocol in ("http", "https"):
            return await self._connect_upstream_http_connect(host, port)
        if self.spec.protocol == "socks4":
            return await _connect_upstream_socks4(self.spec, host, port)
        return await _connect_upstream_socks5(self.spec, host, port)

    async def _handle_client(self, c_reader: asyncio.StreamReader, c_writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        self._writers.add(c_writer)
        u_writer: asyncio.StreamWriter | None = None
        try:
            head_bytes = await asyncio.wait_for(c_reader.readuntil(b"\r\n\r\n"), timeout=10.0)
            lines = head_bytes.decode("latin-1").split("\r\n")
            if not lines or " " not in lines[0]:
                c_writer.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                await c_writer.drain()
                return
            method, target, version = (lines[0].split(" ", 2) + ["HTTP/1.1"])[:3]
            headers_raw = lines[1:-2]

            if method.upper() == "CONNECT":
                host, port = _parse_host_port(target, 443)
                u_reader, u_writer = await self._connect_upstream(host, port)
                c_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await c_writer.drain()
            elif self.spec.protocol in ("http", "https"):
                parsed = urlsplit(target)
                host = parsed.hostname or ""
                if not host:
                    for h in headers_raw:
                        if h.lower().startswith("host:"):
                            host, port = _parse_host_port(h.split(":", 1)[1], 80)
                            break
                    else:
                        c_writer.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                        await c_writer.drain()
                        return
                    abs_target = f"http://{_format_host(host)}:{port}{target if target.startswith('/') else '/' + target}"
                else:
                    abs_target = target
                u_reader, u_writer = await self._open_upstream_http_proxy()
                filtered_headers = [
                    h for h in headers_raw
                    if not h.lower().startswith(("proxy-connection:", "proxy-authorization:"))
                ]
                auth_hdr = self._proxy_auth_header()
                if auth_hdr:
                    filtered_headers.append(auth_hdr)
                rebuilt = "\r\n".join([f"{method} {abs_target} {version}", *filtered_headers, "", ""]).encode("latin-1")
                u_writer.write(rebuilt)
                await u_writer.drain()
            else:
                parsed = urlsplit(target)
                host = parsed.hostname or ""
                if not host:
                    for h in headers_raw:
                        if h.lower().startswith("host:"):
                            host, port = _parse_host_port(h.split(":", 1)[1], 80)
                            break
                    else:
                        c_writer.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                        await c_writer.drain()
                        return
                else:
                    port = int(parsed.port or (443 if parsed.scheme == "https" else 80))
                u_reader, u_writer = await self._connect_upstream(host, port)
                rel_path = parsed.path or "/"
                if parsed.query:
                    rel_path = f"{rel_path}?{parsed.query}"
                filtered_headers = [
                    h for h in headers_raw
                    if not h.lower().startswith(("proxy-connection:", "proxy-authorization:"))
                ]
                rebuilt = "\r\n".join([f"{method} {rel_path} {version}", *filtered_headers, "", ""]).encode("latin-1")
                u_writer.write(rebuilt)
                await u_writer.drain()

            await asyncio.gather(
                _relay_streams(c_reader, u_writer),
                _relay_streams(u_reader, c_writer),
                return_exceptions=True,
            )
        except Exception:
            with suppress(OSError):
                c_writer.write(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
                await c_writer.drain()
        finally:
            if task is not None:
                self._tasks.discard(task)
            self._writers.discard(c_writer)
            with suppress(Exception):
                c_writer.close()
            if u_writer is not None:
                with suppress(Exception):
                    u_writer.close()
                with suppress(BaseException):
                    await asyncio.wait_for(u_writer.wait_closed(), timeout=0.5)
            with suppress(BaseException):
                await asyncio.wait_for(c_writer.wait_closed(), timeout=0.5)

    async def close(self) -> None:
        server = self._server
        self._server = None
        self.port = 0
        if server is not None:
            with suppress(OSError):
                server.close()
        # Abort open client transports & cancel handler tasks BEFORE server.wait_closed():
        # on Python 3.12+, Server.wait_closed() blocks until all active client handlers exit,
        # which otherwise deadlocks when Chromium still holds open keep-alive proxy sockets.
        for w in list(self._writers):
            with suppress(Exception):
                transport = w.transport
                if transport is not None:
                    transport.abort()
                else:
                    w.close()
        self._writers.clear()
        tasks = list(self._tasks)
        for t in tasks:
            t.cancel()
        if tasks:
            with suppress(BaseException):
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=2.0)
            self._tasks.clear()
        if server is not None:
            with suppress(BaseException):
                await asyncio.wait_for(server.wait_closed(), timeout=2.0)


@asynccontextmanager
async def httpx_proxy_url(spec: ProxySpec | None):
    """Yield an httpx-compatible proxy URL (spinning up LocalProxyBridge for SOCKS4 or chained relay proxies)."""
    if spec is None:
        yield None
        return
    if spec.protocol == "socks4" or bool(spec.relay_url):
        bridge = LocalProxyBridge(spec)
        try:
            yield await bridge.start()
        finally:
            await bridge.close()
        return
    yield proxy_spec_to_httpx_url(spec)


def _extract_ip_from_probe_response(resp: httpx.Response) -> str:
    text = (resp.text or "").strip()
    if not text:
        raise ValueError("未返回有效 IP")
    try:
        data = resp.json()
        if isinstance(data, dict):
            nested = data.get("data")
            cand = (
                data.get("ip")
                or (nested.get("ip") if isinstance(nested, dict) else None)
                or data.get("query")
            )
            if cand:
                ip_val = str(cand).strip()
                ipaddress.ip_address(ip_val)
                return ip_val
    except ValueError:
        pass
    first_token = text.splitlines()[0].strip()
    ipaddress.ip_address(first_token)
    return first_token


async def test_proxy_egress(spec: ProxySpec, *, timeout_s: float = 8.0) -> dict[str, Any]:
    """Probe proxy connectivity, IPv4/IPv6 egress IPs, latency, and IP geolocation."""
    async with httpx_proxy_url(spec) as proxy_url:
        async def _probe_ip(urls: tuple[str, ...]) -> tuple[str | None, int | None, str | None]:
            last_err: str | None = None
            for url in urls:
                t0 = time.perf_counter()
                try:
                    async with httpx.AsyncClient(proxy=proxy_url, timeout=timeout_s, trust_env=False) as client:
                        resp = await client.get(url)
                        resp.raise_for_status()
                        ip_val = _extract_ip_from_probe_response(resp)
                        return ip_val, max(1, round((time.perf_counter() - t0) * 1000)), None
                except Exception as exc:
                    last_err = str(exc) or type(exc).__name__
            return None, None, last_err

        (ipv4, lat4, err4), (ipv6, lat6, err6) = await asyncio.gather(
            _probe_ip(IPV4_FALLBACK_URLS),
            _probe_ip((IPV6_CHECK_URL,)),
        )
        ok = bool(ipv4 or ipv6)
        target_ip = ipv4 or ipv6
        country_code: str | None = None
        region: str | None = None
        city: str | None = None
        tz_id: str | None = None

        if target_ip:
            geo_url = GEO_CHECK_TEMPLATE.format(quote(target_ip, safe=""))
            geo_data: dict[str, Any] | None = None
            for geo_proxy in (proxy_url, None):
                try:
                    async with httpx.AsyncClient(proxy=geo_proxy, timeout=6.0, trust_env=False) as client:
                        resp = await client.get(geo_url)
                        resp.raise_for_status()
                        candidate = resp.json()
                        if isinstance(candidate, dict) and candidate.get("success", True):
                            geo_data = candidate
                            break
                except Exception:
                    continue
            if isinstance(geo_data, dict):
                country_code = str(geo_data.get("country_code") or "").strip() or None
                region = str(geo_data.get("region") or "").strip() or None
                city = str(geo_data.get("city") or "").strip() or None
                tz_obj = geo_data.get("timezone")
                if isinstance(tz_obj, dict):
                    tz_id = str(tz_obj.get("id") or "").strip() or None

        latency_ms = lat4 if lat4 is not None else lat6
        err_msg = None if ok else (err4 or err6 or "无法通过代理访问出口检测接口")
        return {
            "ok": ok,
            "ipv4": ipv4,
            "ipv6": ipv6,
            "ipv4LatencyMs": lat4,
            "ipv6LatencyMs": lat6,
            "latencyMs": latency_ms,
            "countryCode": country_code,
            "region": region,
            "city": city,
            "timezone": tz_id,
            "checkedAt": datetime.now(timezone.utc).isoformat(),
            "error": err_msg,
        }


test_proxy_egress.__test__ = False  # type: ignore[attr-defined]


def resolve_proxy_spec_from_context(
    *,
    mode: str,
    profile_id: str | None,
    custom_url: str,
    proxy_context: ProxyResolverContext | None,
    fallback_spec: ProxySpec | None = None,
) -> ProxySpec | None:
    """Resolve an effective ProxySpec from node parameters and runtime context."""
    normalized_mode = (mode or "inherit").strip().lower()
    if normalized_mode == "direct":
        return None
    if normalized_mode == "profile":
        pid = str(profile_id or "").strip()
        if not pid:
            raise ValueError("请选择一个已配置的代理网络，或将代理模式切换为跟随/直连。")
        if proxy_context is None:
            raise RuntimeError("当前运行环境未挂载桌面端代理配置库，无法按代理名称/ID解析。")
        raw_profile = proxy_context.resolve_profile(pid)
        if raw_profile is None:
            raise ValueError(f"找不到或已停用指定的代理配置 ({pid})。")
        return ProxySpec.from_dict(raw_profile)
    if normalized_mode == "custom":
        raw_url = str(custom_url or "").strip()
        if not raw_url:
            raise ValueError("自定义代理模式下，代理地址不能为空。")
        return parse_proxy_url(raw_url)
    # "inherit"
    return fallback_spec
