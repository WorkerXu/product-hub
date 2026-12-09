"""Hybrid online-first + optional offline MMDB IPGEO resolver and database manager."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import ipaddress
import logging
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from geefox_actuator.browser.mmdb import MMDBReader, validate_mmdb_file
from geefox_actuator.browser.proxy import ProxySpec, httpx_proxy_url

logger = logging.getLogger(__name__)

GEOIP_DB_FILENAME = "GeoLite2-City.mmdb"
GEOIP_DB_URL = "https://github.com/P3TERX/GeoLite.mmdb/raw/download/GeoLite2-City.mmdb"
IP_ECHO_URLS: tuple[str, ...] = (
    "https://api.ipify.org",
    "https://checkip.amazonaws.com",
    "https://ifconfig.me/ip",
)

# ISO 3166-1 alpha-2 country code -> BCP-47 primary locale mapping (aligned with CloakBrowser)
COUNTRY_LOCALE_MAP: dict[str, str] = {
    "US": "en-US",
    "GB": "en-GB",
    "CA": "en-CA",
    "AU": "en-AU",
    "NZ": "en-NZ",
    "IE": "en-IE",
    "SG": "en-SG",
    "PH": "en-PH",
    "IN": "en-IN",
    "ZA": "en-ZA",
    "NG": "en-NG",
    "KE": "en-KE",
    "GH": "en-GH",
    "CN": "zh-CN",
    "HK": "zh-HK",
    "TW": "zh-TW",
    "MO": "zh-MO",
    "JP": "ja-JP",
    "KR": "ko-KR",
    "DE": "de-DE",
    "AT": "de-AT",
    "CH": "de-CH",
    "LI": "de-LI",
    "FR": "fr-FR",
    "BE": "fr-BE",
    "LU": "fr-LU",
    "MC": "fr-MC",
    "ES": "es-ES",
    "MX": "es-MX",
    "AR": "es-AR",
    "CO": "es-CO",
    "CL": "es-CL",
    "PE": "es-PE",
    "VE": "es-VE",
    "EC": "es-EC",
    "GT": "es-GT",
    "CU": "es-CU",
    "BO": "es-BO",
    "DO": "es-DO",
    "HN": "es-HN",
    "PY": "es-PY",
    "SV": "es-SV",
    "NI": "es-NI",
    "CR": "es-CR",
    "PA": "es-PA",
    "UY": "es-UY",
    "PR": "es-PR",
    "IT": "it-IT",
    "SM": "it-SM",
    "VA": "it-VA",
    "PT": "pt-PT",
    "BR": "pt-BR",
    "AO": "pt-AO",
    "MZ": "pt-MZ",
    "NL": "nl-NL",
    "PL": "pl-PL",
    "RU": "ru-RU",
    "BY": "be-BY",
    "UA": "uk-UA",
    "KZ": "kk-KZ",
    "UZ": "uz-UZ",
    "GE": "ka-GE",
    "AM": "hy-AM",
    "AZ": "az-AZ",
    "MD": "ro-MD",
    "TR": "tr-TR",
    "CY": "el-CY",
    "GR": "el-GR",
    "RO": "ro-RO",
    "BG": "bg-BG",
    "CZ": "cs-CZ",
    "SK": "sk-SK",
    "HU": "hu-HU",
    "RS": "sr-RS",
    "HR": "hr-HR",
    "SI": "sl-SI",
    "BA": "bs-BA",
    "MK": "mk-MK",
    "AL": "sq-AL",
    "ME": "sr-ME",
    "SE": "sv-SE",
    "NO": "nb-NO",
    "DK": "da-DK",
    "FI": "fi-FI",
    "IS": "is-IS",
    "EE": "et-EE",
    "LV": "lv-LV",
    "LT": "lt-LT",
    "IL": "he-IL",
    "SA": "ar-SA",
    "AE": "ar-AE",
    "EG": "ar-EG",
    "QA": "ar-QA",
    "KW": "ar-KW",
    "BH": "ar-BH",
    "OM": "ar-OM",
    "JO": "ar-JO",
    "LB": "ar-LB",
    "MA": "ar-MA",
    "TN": "ar-TN",
    "DZ": "ar-DZ",
    "IQ": "ar-IQ",
    "IR": "fa-IR",
    "PK": "ur-PK",
    "BD": "bn-BD",
    "LK": "si-LK",
    "NP": "ne-NP",
    "TH": "th-TH",
    "VN": "vi-VN",
    "ID": "id-ID",
    "MY": "ms-MY",
    "KH": "km-KH",
    "LA": "lo-LA",
    "MM": "my-MM",
    "MN": "mn-MN",
    "SC": "en-SC",
    "MU": "en-MU",
    "MT": "mt-MT",
    "ET": "am-ET",
    "TZ": "sw-TZ",
    "UG": "en-UG",
    "ZW": "en-ZW",
    "BW": "en-BW",
    "NA": "en-NA",
    "AF": "ps-AF",
    "JM": "en-JM",
    "TT": "en-TT",
    "BB": "en-BB",
    "BS": "en-BS",
    "BZ": "en-BZ",
    "FJ": "en-FJ",
    "PG": "en-PG",
    "BN": "ms-BN",
    "MV": "dv-MV",
}


def country_to_locale(country_code: str | None) -> str | None:
    if not country_code:
        return None
    clean = country_code.strip().upper()
    return COUNTRY_LOCALE_MAP.get(clean)


@dataclass
class GeoIpResult:
    exit_ip: str | None = None
    country_code: str | None = None
    timezone: str | None = None
    locale: str | None = None
    source: str = "none"

    def to_dict(self) -> dict[str, Any]:
        return {
            "exitIp": self.exit_ip,
            "countryCode": self.country_code,
            "timezone": self.timezone,
            "locale": self.locale,
            "source": self.source,
        }


_READER_LOCK = threading.RLock()
_READER_CACHE: dict[str, tuple[tuple[int, int], MMDBReader]] = {}


def close_cached_mmdb_readers(path: Path | None = None) -> None:
    """Close cached MMDB mmap handles so Windows file replacement/deletion succeeds."""
    with _READER_LOCK:
        if path is None:
            for _, reader in _READER_CACHE.values():
                reader.close()
            _READER_CACHE.clear()
            return
        norm = os.path.normcase(str(path.resolve()))
        entry = _READER_CACHE.pop(norm, None)
        if entry is not None:
            entry[1].close()


def _get_cached_mmdb_reader(db_path: Path) -> MMDBReader | None:
    try:
        resolved = db_path.resolve()
        stat_res = resolved.stat()
        stamp = (stat_res.st_mtime_ns, stat_res.st_size)
    except OSError:
        return None

    key = os.path.normcase(str(resolved))
    with _READER_LOCK:
        cached = _READER_CACHE.get(key)
        if cached is not None:
            cached_stamp, reader = cached
            if cached_stamp == stamp:
                return reader
            reader.close()
            _READER_CACHE.pop(key, None)
        try:
            reader = MMDBReader(resolved)
        except Exception as exc:
            logger.warning("Failed to open GeoIP MMDB %s: %s", resolved, exc)
            return None
        _READER_CACHE[key] = (stamp, reader)
        return reader


def find_offline_geoip_db(data_dir: Path | None = None) -> Path | None:
    """Locate an installed GeoLite2-City.mmdb if present."""
    candidates: list[Path] = []
    if data_dir is not None:
        candidates.append(Path(data_dir) / "geoip" / GEOIP_DB_FILENAME)
    candidates.extend([
        Path.home() / ".geefox-desktop" / "geoip" / GEOIP_DB_FILENAME,
        Path.home() / ".cloakbrowser" / "geoip" / GEOIP_DB_FILENAME,
    ])
    for candidate in candidates:
        try:
            if candidate.is_file() and candidate.stat().st_size > 0:
                return candidate
        except OSError:
            continue
    return None


def _lookup_offline_mmdb(db_path: Path, ip_str: str) -> tuple[str | None, str | None]:
    reader = _get_cached_mmdb_reader(db_path)
    if reader is None:
        return None, None
    try:
        return reader.lookup_geo(ip_str)
    except Exception as exc:
        logger.debug("Offline MMDB lookup failed for %s: %s", ip_str, exc)
        close_cached_mmdb_readers(db_path)
        return None, None


def _normalize_httpx_proxy(proxy_url: str | None) -> str | None:
    raw = str(proxy_url or "").strip()
    if not raw:
        return None
    if raw.lower().startswith("socks5h://"):
        return "socks5://" + raw[len("socks5h://"):]
    return raw


async def resolve_exit_ip(
    proxy_url: str | None = None,
    *,
    timeout_seconds: float = 5.0,
) -> str | None:
    """Discover current egress IP through *proxy_url* or directly."""
    px = _normalize_httpx_proxy(proxy_url)
    deadline = time.monotonic() + max(0.5, timeout_seconds)
    try:
        async with httpx.AsyncClient(proxy=px, follow_redirects=True, trust_env=False) as client:
            for url in IP_ECHO_URLS:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    resp = await client.get(url, timeout=min(3.5, remaining))
                    resp.raise_for_status()
                    candidate = resp.text.strip().splitlines()[0].strip()
                    ipaddress.ip_address(candidate)
                    return candidate
                except Exception:
                    continue
    except Exception as exc:
        logger.debug("Failed to initialize exit-IP client: %s", exc)
    return None


async def _resolve_online_geoip(
    proxy_url: str | None = None,
    *,
    timeout_seconds: float = 5.0,
) -> GeoIpResult:
    px = _normalize_httpx_proxy(proxy_url)
    deadline = time.monotonic() + max(0.5, timeout_seconds)
    endpoints = (
        ("https://ipwho.is/?fields=ip,success,country_code,timezone.id", "ipwho"),
        ("https://ipapi.co/json/", "ipapi"),
    )
    try:
        async with httpx.AsyncClient(
            proxy=px,
            follow_redirects=True,
            trust_env=False,
            headers={"User-Agent": "geefox-actuator/geoip"},
        ) as client:
            for url, kind in endpoints:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    resp = await client.get(url, timeout=min(4.0, remaining))
                    resp.raise_for_status()
                    data = resp.json()
                    if not isinstance(data, dict):
                        continue
                    if kind == "ipwho":
                        if data.get("success") is False:
                            continue
                        ip_val = str(data.get("ip") or "").strip()
                        cc = str(data.get("country_code") or "").strip().upper() or None
                        tz_raw = data.get("timezone")
                        tz = (
                            str(tz_raw.get("id") or "").strip() or None
                            if isinstance(tz_raw, dict)
                            else None
                        )
                    else:
                        if data.get("error"):
                            continue
                        ip_val = str(data.get("ip") or "").strip()
                        cc = str(data.get("country_code") or data.get("country") or "").strip().upper() or None
                        tz = str(data.get("timezone") or "").strip() or None

                    if ip_val:
                        ipaddress.ip_address(ip_val)
                    else:
                        ip_val = ""
                    if not (ip_val or cc or tz):
                        continue
                    return GeoIpResult(
                        exit_ip=ip_val or None,
                        country_code=cc,
                        timezone=tz,
                        locale=country_to_locale(cc),
                        source="online",
                    )
                except Exception:
                    continue
    except Exception as exc:
        logger.debug("Online GeoIP client error: %s", exc)
    return GeoIpResult()


async def resolve_geoip(
    proxy_spec: Any = None,
    *,
    proxy_url: str | None = None,
    data_dir: Path | None = None,
    force_refresh: bool = False,
    timeout_seconds: float = 5.0,
) -> GeoIpResult:
    """Resolve `(exit_ip, country_code, timezone, locale)` via cache -> offline MMDB -> online fallback.

    Default behavior is lightweight online resolution (L1 cache -> L3 online) unless the user
    explicitly downloaded the optional offline GeoLite2-City.mmdb database (L2).
    """
    if (
        not force_refresh
        and proxy_spec is not None
        and getattr(proxy_spec, "exit_ip", None)
        and (getattr(proxy_spec, "timezone", None) or getattr(proxy_spec, "country_code", None))
    ):
        cc = (getattr(proxy_spec, "country_code", None) or "").strip().upper() or None
        tz = (getattr(proxy_spec, "timezone", None) or "").strip() or None
        exit_ip = str(getattr(proxy_spec, "exit_ip", "")).strip() or None
        return GeoIpResult(
            exit_ip=exit_ip,
            country_code=cc,
            timezone=tz,
            locale=country_to_locale(cc),
            source="proxy_cache",
        )

    explicit_proxy_url = str(proxy_url or "").strip() or None
    deadline = time.monotonic() + max(0.5, timeout_seconds)
    discovered_ip: str | None = None

    async with AsyncExitStack() as stack:
        effective_proxy_url = explicit_proxy_url
        if effective_proxy_url is None and proxy_spec is not None:
            if isinstance(proxy_spec, ProxySpec):
                effective_proxy_url = await stack.enter_async_context(httpx_proxy_url(proxy_spec))
            elif hasattr(proxy_spec, "as_url"):
                effective_proxy_url = str(proxy_spec.as_url() or "").strip() or None

        db_path = find_offline_geoip_db(data_dir)
        if db_path is not None:
            discovered_ip = await resolve_exit_ip(
                effective_proxy_url, timeout_seconds=max(0.5, deadline - time.monotonic())
            )
            if discovered_ip:
                cc, tz = await asyncio.to_thread(_lookup_offline_mmdb, db_path, discovered_ip)
                if cc or tz:
                    return GeoIpResult(
                        exit_ip=discovered_ip,
                        country_code=cc,
                        timezone=tz,
                        locale=country_to_locale(cc),
                        source="offline_mmdb",
                    )

        remaining = max(0.5, deadline - time.monotonic())
        online_res = await _resolve_online_geoip(effective_proxy_url, timeout_seconds=remaining)
        if online_res.exit_ip or online_res.timezone or online_res.country_code:
            if not online_res.exit_ip and discovered_ip:
                online_res.exit_ip = discovered_ip
            return online_res

    if discovered_ip:
        return GeoIpResult(exit_ip=discovered_ip, source="online")
    return GeoIpResult()


class _CancelledGeoIpDownload(Exception):
    """Internal signal raised when an active MMDB download is cancelled."""


def _trust_env_for_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return host not in ("127.0.0.1", "localhost", "::1")


class GeoIpDbManager:
    """Thread-safe background downloader and lifecycle manager for optional GeoLite2-City.mmdb."""

    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.managed_path = self.data_dir / "geoip" / GEOIP_DB_FILENAME
        self._lock = threading.RLock()
        self._cancel_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._status: dict[str, Any] = {
            "state": "idle",
            "progress": 0,
            "downloadedBytes": 0,
            "totalBytes": 0,
            "speedBytesPerSec": 0,
            "message": "",
            "error": None,
        }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            base = dict(self._status)
        active_path = find_offline_geoip_db(self.data_dir)
        installed = active_path is not None
        managed = self.managed_path.is_file()
        size_bytes = 0
        updated_at: str | None = None
        if active_path is not None:
            try:
                st = active_path.stat()
                size_bytes = int(st.st_size)
                updated_at = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat()
            except OSError:
                pass
        return {
            **base,
            "installed": installed,
            "managed": managed,
            "mode": "offline_mmdb" if installed else "online",
            "path": str(active_path) if active_path is not None else str(self.managed_path),
            "sizeBytes": size_bytes,
            "updatedAt": updated_at,
        }

    def _update(self, **changes: Any) -> None:
        with self._lock:
            self._status.update(changes)

    def start_download(self, download_url: str | None = None) -> dict[str, Any]:
        with self._lock:
            if self._status.get("state") == "downloading" and self._thread and self._thread.is_alive():
                return self.snapshot()
            self._cancel_event = threading.Event()
            cancel_event = self._cancel_event
            self._status = {
                "state": "downloading",
                "progress": 3,
                "downloadedBytes": 0,
                "totalBytes": 0,
                "speedBytesPerSec": 0,
                "message": "正在连接离线 GeoIP 数据库下载源...",
                "error": None,
            }
            url = str(download_url or os.environ.get("GEEFOX_GEOIP_DB_URL") or GEOIP_DB_URL).strip()
            worker = threading.Thread(
                target=self._run_download,
                args=(cancel_event, url),
                name="geefox-geoip-download",
                daemon=True,
            )
            self._thread = worker
            worker.start()
        return self.snapshot()

    def cancel(self) -> dict[str, Any]:
        with self._lock:
            if self._status.get("state") == "downloading":
                self._cancel_event.set()
                self._status["message"] = "正在取消离线库下载..."
        return self.snapshot()

    def delete(self) -> dict[str, Any]:
        with self._lock:
            if self._status.get("state") == "downloading":
                raise RuntimeError("离线 GeoIP 库正在下载中，请先取消下载后再删除。")
            close_cached_mmdb_readers(self.managed_path)
            if self.managed_path.exists():
                self.managed_path.unlink(missing_ok=True)
            self._status = {
                "state": "idle",
                "progress": 0,
                "downloadedBytes": 0,
                "totalBytes": 0,
                "speedBytesPerSec": 0,
                "message": "",
                "error": None,
            }
        return self.snapshot()

    def _run_download(self, cancel_event: threading.Event, url: str) -> None:
        tmp_path: Path | None = None
        try:
            self.managed_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix="geoip-", suffix=".mmdb.tmp", dir=str(self.managed_path.parent)
            )
            os.close(fd)
            tmp_path = Path(tmp_name)

            downloaded = 0
            speed_window_start = time.monotonic()
            speed_window_bytes = 0
            smoothed_speed = 0

            with httpx.stream(
                "GET",
                url,
                follow_redirects=True,
                timeout=httpx.Timeout(connect=15.0, read=60.0, write=15.0, pool=15.0),
                headers={"User-Agent": "geefox-desktop"},
                trust_env=_trust_env_for_url(url),
            ) as resp:
                resp.raise_for_status()
                try:
                    total_bytes = max(0, int(resp.headers.get("content-length") or 0))
                except (TypeError, ValueError):
                    total_bytes = 0
                self._update(totalBytes=total_bytes, progress=5, message="正在下载离线 GeoIP 数据库...")

                with tmp_path.open("wb") as handle:
                    for chunk in resp.iter_bytes(chunk_size=65_536):
                        if cancel_event.is_set():
                            raise _CancelledGeoIpDownload()
                        if not chunk:
                            continue
                        handle.write(chunk)
                        downloaded += len(chunk)
                        speed_window_bytes += len(chunk)
                        now = time.monotonic()
                        elapsed = now - speed_window_start
                        if elapsed >= 0.25:
                            smoothed_speed = int(speed_window_bytes / elapsed)
                            speed_window_start = now
                            speed_window_bytes = 0
                        pct = (
                            5 + int((downloaded / total_bytes) * 85)
                            if total_bytes > 0
                            else min(88, 5 + downloaded // (1024 * 1024))
                        )
                        self._update(
                            downloadedBytes=downloaded,
                            totalBytes=total_bytes,
                            speedBytesPerSec=smoothed_speed,
                            progress=max(5, min(90, pct)),
                        )

            if cancel_event.is_set():
                raise _CancelledGeoIpDownload()

            self._update(progress=94, speedBytesPerSec=0, message="正在校验离线 GeoIP 数据库格式...")
            validate_mmdb_file(tmp_path)

            close_cached_mmdb_readers(self.managed_path)
            os.replace(tmp_path, self.managed_path)
            tmp_path = None

            self._update(
                state="completed",
                progress=100,
                downloadedBytes=downloaded,
                speedBytesPerSec=0,
                message="离线 GeoIP 数据库已就绪，后续将自动使用本地离线加速。",
                error=None,
            )
        except _CancelledGeoIpDownload:
            self._update(
                state="cancelled",
                progress=0,
                speedBytesPerSec=0,
                message="已取消离线 GeoIP 数据库下载。",
                error=None,
            )
        except Exception as exc:
            detail = str(exc).strip() or type(exc).__name__
            self._update(
                state="error",
                speedBytesPerSec=0,
                message="离线 GeoIP 数据库下载失败，将继续使用轻量在线解析。",
                error=detail,
            )
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
