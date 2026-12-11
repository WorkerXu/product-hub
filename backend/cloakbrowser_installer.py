"""Official-aligned CloakBrowser installer with streaming progress and SHA-256 verification."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
from typing import Any, Callable
from urllib.parse import urlsplit
import uuid
import zipfile

import httpx

DEFAULT_RELEASES_API = "https://api.github.com/repos/CloakHQ/CloakBrowser/releases?per_page=100"
INSTALL_TIMEOUT = httpx.Timeout(connect=15.0, read=60.0, write=15.0, pool=15.0)
TRANSIENT_RENAME_ATTEMPTS = 10
TRANSIENT_RENAME_DELAY = 0.25

# Official open-source baseline releases from CloakHQ/CloakBrowser (used only if GitHub API is unreachable).
FALLBACK_RELEASES: dict[str, tuple[str, str, str | None]] = {
    "windows-x64": (
        "146.0.7680.177.5",
        "https://github.com/CloakHQ/CloakBrowser/releases/download/chromium-v146.0.7680.177.5/cloakbrowser-windows-x64.zip",
        "b213795cb32c3169f766c74ce1d0275fc89d3df256de39c04da7fb4c23b7fdbe",
    ),
    "linux-x64": (
        "146.0.7680.177.5",
        "https://github.com/CloakHQ/CloakBrowser/releases/download/chromium-v146.0.7680.177.5/cloakbrowser-linux-x64.tar.gz",
        "4a12bcde95fa1bb1beef2b41ab5e5c27c36be78e3be3d0dac8c64d705216670e",
    ),
    "linux-arm64": (
        "146.0.7680.177.4",
        "https://github.com/CloakHQ/CloakBrowser/releases/download/chromium-v146.0.7680.177.4/cloakbrowser-linux-arm64.tar.gz",
        None,
    ),
    "darwin-arm64": (
        "145.0.7632.109.2",
        "https://github.com/CloakHQ/CloakBrowser/releases/download/chromium-v145.0.7632.109.2/cloakbrowser-darwin-arm64.tar.gz",
        None,
    ),
    "darwin-x64": (
        "145.0.7632.109.2",
        "https://github.com/CloakHQ/CloakBrowser/releases/download/chromium-v145.0.7632.109.2/cloakbrowser-darwin-x64.tar.gz",
        None,
    ),
}


class _CancelledInstall(Exception):
    """Raised internally when an active installation is cancelled."""


@dataclass
class InstallStatus:
    state: str = "idle"
    phase: str = "idle"
    progress: int = 0
    downloadedBytes: int = 0
    totalBytes: int = 0
    speedBytesPerSec: int = 0
    version: str | None = None
    message: str = ""
    error: str | None = None
    executablePath: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def get_cloakbrowser_cache_dir() -> Path:
    custom = os.environ.get("CLOAKBROWSER_CACHE_DIR")
    if custom:
        return Path(custom).expanduser()
    return Path.home() / ".cloakbrowser"


def get_platform_spec() -> tuple[str, str, str]:
    system = platform.system()
    machine = platform.machine().lower()
    if system == "Windows" and machine in ("amd64", "x86_64", "x64"):
        return ("windows-x64", "cloakbrowser-windows-x64.zip", "chrome.exe")
    if system == "Linux" and machine in ("x86_64", "amd64"):
        return ("linux-x64", "cloakbrowser-linux-x64.tar.gz", "chrome")
    if system == "Linux" and machine in ("aarch64", "arm64"):
        return ("linux-arm64", "cloakbrowser-linux-arm64.tar.gz", "chrome")
    if system == "Darwin" and machine in ("arm64", "aarch64"):
        return ("darwin-arm64", "cloakbrowser-darwin-arm64.tar.gz", "Chromium.app/Contents/MacOS/Chromium")
    if system == "Darwin" and machine in ("x86_64", "amd64"):
        return ("darwin-x64", "cloakbrowser-darwin-x64.tar.gz", "Chromium.app/Contents/MacOS/Chromium")
    raise RuntimeError(f"当前系统架构不支持自动安装 CloakBrowser（{system} {platform.machine()}）。")


def _parse_checksums(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in text.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2:
            continue
        digest, name = parts[0].lower(), parts[1].lstrip("*")
        if len(digest) == 64 and all(ch in "0123456789abcdef" for ch in digest):
            result[name] = digest
    return result


def _extract_version_from_tag(tag: str) -> str:
    cleaned = tag.strip()
    if cleaned.startswith("chromium-v"):
        cleaned = cleaned[len("chromium-v"):]
    match = re.search(r"\d+(?:\.\d+)+", cleaned)
    return match.group(0) if match else cleaned


def _trust_env_for_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return host not in ("127.0.0.1", "localhost", "::1")


def _resolve_release(platform_tag: str, archive_name: str) -> tuple[str, str, str | None]:
    override_api = os.environ.get("GEEFOX_CLOAKBROWSER_RELEASES_API")
    api_url = override_api or DEFAULT_RELEASES_API
    try:
        with httpx.Client(
            follow_redirects=True,
            timeout=15.0,
            headers={"User-Agent": "geefox-desktop"},
            trust_env=_trust_env_for_url(api_url),
        ) as client:
            resp = client.get(api_url)
            resp.raise_for_status()
            releases = resp.json()
            if isinstance(releases, dict):
                releases = [releases]
            if not isinstance(releases, list):
                raise RuntimeError("CloakBrowser 版本列表格式无效。")
            for rel in releases:
                if not isinstance(rel, dict) or rel.get("draft"):
                    continue
                tag_name = str(rel.get("tag_name") or "").strip().lower()
                if tag_name.endswith("-pro"):
                    continue
                assets = rel.get("assets") or []
                archive_asset = next((a for a in assets if a.get("name") == archive_name and a.get("browser_download_url")), None)
                if not archive_asset:
                    continue
                version = _extract_version_from_tag(str(rel.get("tag_name") or "latest"))
                expected_sha: str | None = None
                sums_asset = next((a for a in assets if a.get("name") == "SHA256SUMS" and a.get("browser_download_url")), None)
                if sums_asset:
                    sums_url = str(sums_asset["browser_download_url"])
                    sums_resp = httpx.get(
                        sums_url,
                        follow_redirects=True,
                        timeout=15.0,
                        headers={"User-Agent": "geefox-desktop"},
                        trust_env=_trust_env_for_url(sums_url),
                    )
                    sums_resp.raise_for_status()
                    expected_sha = _parse_checksums(sums_resp.text).get(archive_name)
                    if expected_sha is None:
                        raise RuntimeError(f"官方 SHA256SUMS 缺少 {archive_name} 校验记录。")
                return version, str(archive_asset["browser_download_url"]), expected_sha
        raise RuntimeError(f"未在 CloakBrowser 发布版本中找到 {archive_name}。")
    except Exception:
        if override_api:
            raise
        fallback = FALLBACK_RELEASES.get(platform_tag)
        if not fallback:
            raise
        return fallback


def _validate_member_path(name: str) -> None:
    candidate = Path(name)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise RuntimeError(f"压缩包包含不安全的路径：{name}")


def _flatten_single_subdir(staging_dir: Path) -> None:
    entries = list(staging_dir.iterdir())
    if len(entries) != 1 or not entries[0].is_dir() or entries[0].name.endswith(".app"):
        return
    wrapper = entries[0]
    for child in list(wrapper.iterdir()):
        shutil.move(str(child), str(staging_dir / child.name))
    wrapper.rmdir()


def _rename_dir_with_retry(source: Path, destination: Path) -> None:
    for attempt in range(1, TRANSIENT_RENAME_ATTEMPTS + 1):
        try:
            source.rename(destination)
            return
        except PermissionError:
            if platform.system() != "Windows" or attempt == TRANSIENT_RENAME_ATTEMPTS or destination.exists():
                raise
            time.sleep(TRANSIENT_RENAME_DELAY)


class CloakBrowserInstaller:
    """Thread-safe background CloakBrowser downloader, verifier, and extractor."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._status = InstallStatus()
        self._cancel_event = threading.Event()
        self._thread: threading.Thread | None = None

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return self._status.to_dict()

    def _update(self, **changes: Any) -> None:
        with self._lock:
            for key, value in changes.items():
                setattr(self._status, key, value)

    def start(self, *, on_complete: Callable[[str], None] | None = None) -> dict[str, Any]:
        with self._lock:
            if self._status.state == "running" and self._thread and self._thread.is_alive():
                return self._status.to_dict()
            self._cancel_event = threading.Event()
            self._status = InstallStatus(
                state="running",
                phase="resolving",
                progress=3,
                message="正在获取 CloakBrowser 官方版本信息...",
            )
            cancel_event = self._cancel_event
            worker = threading.Thread(
                target=self._run,
                args=(cancel_event, on_complete),
                name="geefox-cloakbrowser-install",
                daemon=True,
            )
            self._thread = worker
            worker.start()
            return self._status.to_dict()

    def cancel(self) -> dict[str, Any]:
        with self._lock:
            if self._status.state == "running":
                self._cancel_event.set()
                self._status.message = "正在取消安装..."
            return self._status.to_dict()

    def _check_cancelled(self, cancel_event: threading.Event) -> None:
        if cancel_event.is_set():
            raise _CancelledInstall()

    def _run(
        self,
        cancel_event: threading.Event,
        on_complete: Callable[[str], None] | None,
    ) -> None:
        archive_path: Path | None = None
        staging_dir: Path | None = None
        stale_dirs: list[Path] = []
        try:
            platform_tag, archive_name, rel_binary = get_platform_spec()
            self._check_cancelled(cancel_event)

            version, download_url, expected_sha = _resolve_release(platform_tag, archive_name)
            cache_dir = get_cloakbrowser_cache_dir()
            dest_dir = cache_dir / f"chromium-{version}"
            target_binary = dest_dir / rel_binary

            if target_binary.is_file():
                if on_complete:
                    on_complete(str(target_binary))
                self._update(
                    state="completed",
                    phase="completed",
                    progress=100,
                    version=version,
                    speedBytesPerSec=0,
                    message=f"CloakBrowser {version} 已就绪。",
                    error=None,
                    executablePath=str(target_binary),
                )
                return

            cache_dir.mkdir(parents=True, exist_ok=True)
            suffix = ".zip" if archive_name.endswith(".zip") else ".tar.gz"
            fd, tmp_name = tempfile.mkstemp(prefix="cloakbrowser-", suffix=suffix, dir=str(cache_dir))
            os.close(fd)
            archive_path = Path(tmp_name)

            self._update(
                phase="downloading",
                progress=5,
                version=version,
                downloadedBytes=0,
                totalBytes=0,
                speedBytesPerSec=0,
                message=f"正在下载 CloakBrowser {version}...",
            )

            sha256 = hashlib.sha256()
            downloaded = 0
            speed_window_start = time.monotonic()
            speed_window_bytes = 0
            smoothed_speed = 0

            with httpx.stream(
                "GET",
                download_url,
                follow_redirects=True,
                timeout=INSTALL_TIMEOUT,
                headers={"User-Agent": "geefox-desktop"},
                trust_env=_trust_env_for_url(download_url),
            ) as response:
                response.raise_for_status()
                try:
                    total_bytes = max(0, int(response.headers.get("content-length") or 0))
                except (TypeError, ValueError):
                    total_bytes = 0
                self._update(totalBytes=total_bytes)

                with open(archive_path, "wb") as handle:
                    for chunk in response.iter_bytes():
                        self._check_cancelled(cancel_event)
                        if not chunk:
                            continue
                        handle.write(chunk)
                        sha256.update(chunk)
                        downloaded += len(chunk)
                        speed_window_bytes += len(chunk)

                        now = time.monotonic()
                        elapsed = now - speed_window_start
                        if elapsed >= 0.25:
                            smoothed_speed = int(speed_window_bytes / elapsed)
                            speed_window_start = now
                            speed_window_bytes = 0

                        pct = 5 + int((downloaded / total_bytes) * 77) if total_bytes > 0 else min(80, 5 + downloaded // (5 * 1024 * 1024))
                        self._update(
                            downloadedBytes=downloaded,
                            totalBytes=total_bytes,
                            speedBytesPerSec=smoothed_speed,
                            progress=max(5, min(82, pct)),
                        )

            self._check_cancelled(cancel_event)
            self._update(
                phase="verifying",
                progress=85,
                downloadedBytes=downloaded,
                speedBytesPerSec=0,
                message="正在校验安装包完整性...",
            )

            if expected_sha:
                actual_sha = sha256.hexdigest().lower()
                if actual_sha != expected_sha.lower():
                    raise RuntimeError(f"CloakBrowser 安装包校验失败（期望 {expected_sha[:12]}，实际 {actual_sha[:12]}）。")

            self._check_cancelled(cancel_event)
            staging_dir = dest_dir.with_name(f"{dest_dir.name}.partial-{uuid.uuid4().hex}")
            staging_dir.mkdir(parents=True, exist_ok=True)
            self._update(phase="extracting", progress=88, message="正在解压 CloakBrowser 运行文件...")

            if archive_name.endswith(".zip"):
                self._extract_zip(archive_path, staging_dir, cancel_event)
            else:
                self._extract_tar(archive_path, staging_dir, cancel_event)

            _flatten_single_subdir(staging_dir)
            staged_binary = staging_dir / rel_binary
            if not staged_binary.is_file():
                raise RuntimeError("解压完成，但未找到 CloakBrowser 可执行文件。")

            if platform.system() != "Windows":
                staged_binary.chmod(staged_binary.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            if platform.system() == "Darwin":
                subprocess.run(
                    ["xattr", "-dr", "com.apple.quarantine", str(staging_dir)],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )

            self._check_cancelled(cancel_event)
            if dest_dir.exists():
                stale_dir = dest_dir.with_name(f"{dest_dir.name}.stale-{uuid.uuid4().hex}")
                _rename_dir_with_retry(dest_dir, stale_dir)
                stale_dirs.append(stale_dir)

            _rename_dir_with_retry(staging_dir, dest_dir)
            staging_dir = None

            if not target_binary.is_file():
                raise RuntimeError(f"CloakBrowser 安装路径缺失：{target_binary}")

            if on_complete:
                on_complete(str(target_binary))

            self._update(
                state="completed",
                phase="completed",
                progress=100,
                speedBytesPerSec=0,
                version=version,
                message=f"CloakBrowser {version} 安装完成。",
                error=None,
                executablePath=str(target_binary),
            )
        except _CancelledInstall:
            self._update(
                state="cancelled",
                phase="cancelled",
                speedBytesPerSec=0,
                message="已取消安装。",
                error=None,
            )
        except Exception as exc:
            detail = str(exc).strip() or type(exc).__name__
            self._update(
                state="error",
                phase="error",
                speedBytesPerSec=0,
                message="CloakBrowser 安装失败。",
                error=detail,
            )
        finally:
            if archive_path is not None:
                archive_path.unlink(missing_ok=True)
            if staging_dir is not None:
                shutil.rmtree(staging_dir, ignore_errors=True)
            for stale_dir in stale_dirs:
                shutil.rmtree(stale_dir, ignore_errors=True)

    def _extract_zip(self, archive_path: Path, dest_dir: Path, cancel_event: threading.Event) -> None:
        dest_root = dest_dir.resolve()
        with zipfile.ZipFile(archive_path, "r") as zf:
            infos = zf.infolist()
            total = max(1, len(infos))
            for idx, info in enumerate(infos, 1):
                self._check_cancelled(cancel_event)
                _validate_member_path(info.filename)
                target = (dest_root / info.filename).resolve()
                if dest_root != target and dest_root not in target.parents:
                    raise RuntimeError(f"压缩包路径越界：{info.filename}")
                mode = (info.external_attr >> 16) & 0o170000
                if stat.S_ISLNK(mode):
                    raise RuntimeError(f"压缩包包含不支持的符号链接：{info.filename}")
                zf.extract(info, dest_root)
                if idx % 20 == 0 or idx == total:
                    self._update(progress=88 + int((idx / total) * 10))

    def _extract_tar(self, archive_path: Path, dest_dir: Path, cancel_event: threading.Event) -> None:
        dest_root = dest_dir.resolve()
        with tarfile.open(archive_path, "r:gz") as tf:
            members = tf.getmembers()
            total = max(1, len(members))
            for idx, member in enumerate(members, 1):
                self._check_cancelled(cancel_event)
                _validate_member_path(member.name)
                target = (dest_root / member.name).resolve()
                if dest_root != target and dest_root not in target.parents:
                    raise RuntimeError(f"压缩包路径越界：{member.name}")
                if member.issym() or member.islnk():
                    link_raw = member.linkname
                    if not link_raw or Path(link_raw).is_absolute():
                        raise RuntimeError(f"压缩包包含不安全的绝对链接：{member.name} -> {link_raw}")
                    base = target.parent if member.issym() else dest_root
                    resolved_link = (base / link_raw).resolve()
                    if resolved_link != dest_root and dest_root not in resolved_link.parents:
                        raise RuntimeError(f"压缩包包含越界链接成员：{member.name} -> {link_raw}")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if target.exists() or target.is_symlink():
                        target.unlink()
                    if member.issym():
                        os.symlink(link_raw, target, target_is_directory=resolved_link.is_dir())
                    else:
                        if not resolved_link.exists():
                            raise RuntimeError(f"压缩包硬链接目标缺失：{member.name} -> {link_raw}")
                        os.link(resolved_link, target)
                else:
                    tf.extract(member, dest_root, filter="data")
                if idx % 20 == 0 or idx == total:
                    self._update(progress=88 + int((idx / total) * 10))
