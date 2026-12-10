"""Desktop browser connection modes and persistent profile ownership."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from typing import Any, Callable
from urllib.parse import quote, urlsplit, urlunsplit
from uuid import uuid4
import httpx
from playwright.async_api import Browser, BrowserContext, Playwright, async_playwright

import geefox_actuator.browser.provider as core_provider_mod
import geefox_actuator.browser.session as core_session_mod
from geefox_actuator.browser.fingerprint import (
    build_cloakbrowser_launch_plan,
    merge_fingerprint_configs,
    normalize_fingerprint_config,
)
from geefox_actuator.browser.geoip import resolve_geoip
from geefox_actuator.browser.provider import BrowserProvider


LOCAL_BROWSER_KINDS = ("local-chrome", "local-edge")
logger = logging.getLogger(__name__)


def runtime_connection_mode(kind: str, mode: str) -> str:
    if kind == "extension-bridge":
        return "connect"
    if kind == "cloakbrowser":
        return "launch"
    if mode == "connect" and kind in LOCAL_BROWSER_KINDS:
        return "local-cdp"
    return mode


def _candidate_paths(kind: str) -> list[Path]:
    home = Path.home()
    local_app = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
    prog = Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
    prog86 = Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"))

    if kind == "local-chrome":
        if sys.platform == "win32":
            return [
                prog / "Google" / "Chrome" / "Application" / "chrome.exe",
                prog86 / "Google" / "Chrome" / "Application" / "chrome.exe",
                local_app / "Google" / "Chrome" / "Application" / "chrome.exe",
            ]
        if sys.platform == "darwin":
            return [Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")]
        return [
            Path(p)
            for p in (
                shutil.which("google-chrome"),
                shutil.which("google-chrome-stable"),
            )
            if p
        ]

    if kind == "local-edge":
        if sys.platform == "win32":
            return [
                prog86 / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                prog / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                local_app / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            ]
        if sys.platform == "darwin":
            return [Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge")]
        return [Path(p) for p in (shutil.which("microsoft-edge"), shutil.which("microsoft-edge-stable")) if p]

    if kind == "cloakbrowser":
        env_bin = os.environ.get("GEEFOX_CLOAKBROWSER_PATH") or os.environ.get("CLOAKBROWSER_BINARY_PATH")
        paths: list[Path] = []
        if env_bin:
            paths.append(Path(env_bin))
        cloak_dirs = [
            home / ".cloakbrowser",
            home / ".cache" / "cloakbrowser",
            local_app / "cloakbrowser",
            home / ".geefox-desktop" / "browsers" / "cloakbrowser",
        ]
        cache_dir = os.environ.get("CLOAKBROWSER_CACHE_DIR")
        if cache_dir:
            cloak_dirs.insert(0, Path(cache_dir))
        exe_names = ("chrome.exe", "chromium.exe", "cloakbrowser.exe") if sys.platform == "win32" else ("chrome", "chromium", "cloakbrowser")
        if sys.platform == "darwin":
            exe_names += ("Chromium.app/Contents/MacOS/Chromium",)
        for base in cloak_dirs:
            for name in exe_names:
                paths.append(base / name)
            try:
                children = sorted(
                    (
                        child
                        for child in base.iterdir()
                        if child.is_dir()
                        and not child.name.startswith(".")
                        and ".partial-" not in child.name
                        and ".stale-" not in child.name
                        and not child.name.lower().endswith("-pro")
                    ),
                    key=lambda child: (tuple(int(part) for part in re.findall(r"\d+", child.name)), child.name),
                    reverse=True,
                )
                for child in children:
                    for name in exe_names:
                        paths.extend((child / name, child / "bin" / name))
            except OSError:
                continue
        return paths

    return []


def detect_executable_path(kind: str) -> str | None:
    for candidate in _candidate_paths(kind):
        if path := browser_executable_file(candidate):
            return path
    return None


def browser_executable_file(path: str | Path) -> str | None:
    try:
        candidate = Path(path).expanduser()
        if candidate.is_file():
            return str(candidate)
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def discover_local_browsers() -> dict[str, dict[str, Any]]:
    chrome_path = detect_executable_path("local-chrome")
    edge_path = detect_executable_path("local-edge")
    cloak_path = detect_executable_path("cloakbrowser")
    cloak_pkg = False
    try:
        import importlib.util

        cloak_pkg = importlib.util.find_spec("cloakbrowser") is not None
    except Exception:
        cloak_pkg = False

    return {
        "local-chrome": {
            "installed": chrome_path is not None,
            "executablePath": chrome_path,
            "channel": "chrome",
        },
        "local-edge": {
            "installed": edge_path is not None,
            "executablePath": edge_path,
            "channel": "msedge",
        },
        "cloakbrowser": {
            "installed": cloak_path is not None,
            "packageInstalled": cloak_pkg,
            "executablePath": cloak_path,
            "channel": None,
        },
    }


def _user_browser_data_dir(kind: str) -> Path | None:
    home = Path.home()
    local_app = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
    if kind in ("chrome", "local-chrome"):
        if sys.platform == "win32":
            return local_app / "Google" / "Chrome" / "User Data"
        if sys.platform == "darwin":
            return home / "Library" / "Application Support" / "Google" / "Chrome"
        return home / ".config" / "google-chrome"
    if kind in ("edge", "local-edge"):
        if sys.platform == "win32":
            return local_app / "Microsoft" / "Edge" / "User Data"
        if sys.platform == "darwin":
            return home / "Library" / "Application Support" / "Microsoft Edge"
        return home / ".config" / "microsoft-edge"
    return None


def discover_user_browser_profiles(kind: str) -> list[dict[str, str]]:
    """Read-only scan of native Chrome/Edge `Local State` profile metadata."""
    data_dir = _user_browser_data_dir(kind)
    if data_dir is None:
        return []
    local_state = data_dir / "Local State"
    if not local_state.is_file():
        return []
    try:
        raw = json.loads(local_state.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return []
    info_cache = raw.get("profile", {}).get("info_cache") if isinstance(raw, dict) else None
    if not isinstance(info_cache, dict):
        return []
    profiles: list[dict[str, str]] = []
    for directory, entry in info_cache.items():
        if not isinstance(entry, dict) or not directory:
            continue
        display_name = str(entry.get("name") or entry.get("shortcut_name") or directory).strip() or str(directory)
        user_name = str(entry.get("user_name") or entry.get("gaia_name") or "").strip()
        profiles.append({
            "directory": str(directory),
            "name": display_name,
            "userName": user_name,
        })
    profiles.sort(key=lambda item: (0 if item["directory"] == "Default" else 1, item["directory"].lower()))
    return profiles


def resolve_user_browser_executable(
    browser_kind: str = "auto",
    executable_path: str | None = None,
) -> tuple[str, str]:
    """Return `(resolved_kind, executable_path)` for Chrome/Edge user browsers."""
    custom = str(executable_path or "").strip()
    if custom:
        found = browser_executable_file(custom)
        if not found:
            raise FileNotFoundError(f"配置的浏览器可执行文件不存在：{custom}")
        norm_kind = "edge" if ("edge" in browser_kind.lower() or "msedge" in found.lower()) else "chrome"
        return norm_kind, found

    normalized = str(browser_kind or "auto").strip().lower()
    if normalized in ("chrome", "local-chrome"):
        candidates = [("chrome", "local-chrome")]
    elif normalized in ("edge", "local-edge"):
        candidates = [("edge", "local-edge")]
    else:
        candidates = [("chrome", "local-chrome"), ("edge", "local-edge")]

    for short_kind, local_kind in candidates:
        path = detect_executable_path(local_kind)
        if path:
            return short_kind, path
    raise FileNotFoundError("未在本机检测到已安装的 Chrome 或 Edge 浏览器。")


_CLEAN_ENV_EXACT_KEYS = frozenset({
    "CHROME_CRASHPAD_PIPE_NAME",
    "PYTHONHOME",
    "PYTHONPATH",
    "PYTHONUTF8",
    "PYTHONIOENCODING",
    "PYTHONNOUSERSITE",
    "VIRTUAL_ENV",
})
_CLEAN_ENV_PREFIXES = ("ELECTRON_", "GEEFOX_", "UV_")


def _clean_user_browser_env() -> dict[str, str]:
    """Return a clean environment stripped of Electron, Crashpad, and GeeFox vars."""
    return {
        key: value
        for key, value in os.environ.items()
        if key.upper() not in _CLEAN_ENV_EXACT_KEYS
        and not key.upper().startswith(_CLEAN_ENV_PREFIXES)
    }


def _find_session_explorer_pid() -> int:
    if sys.platform != "win32":
        return 0
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    my_sid = wintypes.DWORD(0)
    if not kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(my_sid)):
        return 0

    hwnd = user32.GetShellWindow()
    if hwnd:
        shell_pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(shell_pid))
        if shell_pid.value:
            shell_sid = wintypes.DWORD(0)
            if (
                kernel32.ProcessIdToSessionId(shell_pid.value, ctypes.byref(shell_sid))
                and shell_sid.value == my_sid.value
            ):
                return int(shell_pid.value)

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    snap = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
    if not snap or snap == wintypes.HANDLE(-1).value:
        return 0
    try:
        pe = _PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if not kernel32.Process32FirstW(snap, ctypes.byref(pe)):
            return 0
        while True:
            if pe.szExeFile.lower() == "explorer.exe":
                psid = wintypes.DWORD(0)
                if (
                    kernel32.ProcessIdToSessionId(pe.th32ProcessID, ctypes.byref(psid))
                    and psid.value == my_sid.value
                ):
                    return int(pe.th32ProcessID)
            if not kernel32.Process32NextW(snap, ctypes.byref(pe)):
                break
    finally:
        kernel32.CloseHandle(snap)
    return 0


def _launch_windows_via_explorer(
    args: list[str],
    env: dict[str, str],
    cwd: str,
) -> bool:
    """Spawn a detached Windows process parented by the current session's explorer.exe."""
    if sys.platform != "win32":
        return False
    exp_pid = _find_session_explorer_pid()
    if not exp_pid:
        return False

    class _STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR),
            ("lpTitle", wintypes.LPWSTR),
            ("dwX", wintypes.DWORD),
            ("dwY", wintypes.DWORD),
            ("dwXSize", wintypes.DWORD),
            ("dwYSize", wintypes.DWORD),
            ("dwXCountChars", wintypes.DWORD),
            ("dwYCountChars", wintypes.DWORD),
            ("dwFillAttribute", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("wShowWindow", wintypes.WORD),
            ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.c_void_p),
            ("hStdInput", wintypes.HANDLE),
            ("hStdOutput", wintypes.HANDLE),
            ("hStdError", wintypes.HANDLE),
        ]

    class _STARTUPINFOEXW(ctypes.Structure):
        _fields_ = [("StartupInfo", _STARTUPINFOW), ("lpAttributeList", ctypes.c_void_p)]

    class _PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", wintypes.HANDLE),
            ("hThread", wintypes.HANDLE),
            ("dwProcessId", wintypes.DWORD),
            ("dwThreadId", wintypes.DWORD),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.InitializeProcThreadAttributeList.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_size_t),
    ]
    kernel32.InitializeProcThreadAttributeList.restype = wintypes.BOOL
    kernel32.UpdateProcThreadAttribute.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, ctypes.c_size_t, ctypes.c_void_p,
        ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p,
    ]
    kernel32.UpdateProcThreadAttribute.restype = wintypes.BOOL
    kernel32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
    kernel32.DeleteProcThreadAttributeList.restype = None
    kernel32.CreateProcessW.argtypes = [
        wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
        wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
        ctypes.c_void_p, ctypes.POINTER(_PROCESS_INFORMATION),
    ]
    kernel32.CreateProcessW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    h_exp = kernel32.OpenProcess(0x0080, False, exp_pid)  # PROCESS_CREATE_PROCESS
    if not h_exp:
        return False

    attr_buf = None
    attr_initialized = False
    pi = _PROCESS_INFORMATION()
    try:
        attr_size = ctypes.c_size_t(0)
        kernel32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(attr_size))
        if not attr_size.value:
            return False
        attr_buf = ctypes.create_string_buffer(attr_size.value)
        if not kernel32.InitializeProcThreadAttributeList(attr_buf, 1, 0, ctypes.byref(attr_size)):
            return False
        attr_initialized = True

        parent_handle = wintypes.HANDLE(h_exp)
        if not kernel32.UpdateProcThreadAttribute(
            attr_buf,
            0,
            0x00020000,  # PROC_THREAD_ATTRIBUTE_PARENT_PROCESS
            ctypes.byref(parent_handle),
            ctypes.sizeof(parent_handle),
            None,
            None,
        ):
            return False

        env_entries = [
            f"{k}={v}\0"
            for k, v in sorted(env.items(), key=lambda kv: kv[0].upper())
            if k and "=" not in k and "\0" not in k and "\0" not in v
        ]
        env_block = "".join(env_entries) + "\0"
        env_buf = ctypes.create_unicode_buffer(env_block)
        cmd_buf = ctypes.create_unicode_buffer(subprocess.list2cmdline(args))

        si = _STARTUPINFOEXW()
        si.StartupInfo.cb = ctypes.sizeof(_STARTUPINFOEXW)
        si.StartupInfo.dwFlags = 0x00000001  # STARTF_USESHOWWINDOW
        si.StartupInfo.wShowWindow = 1       # SW_SHOWNORMAL
        si.lpAttributeList = ctypes.cast(attr_buf, ctypes.c_void_p)

        creation_flags = (
            0x00080000    # EXTENDED_STARTUPINFO_PRESENT
            | 0x00000200  # CREATE_NEW_PROCESS_GROUP
            | 0x00000400  # CREATE_UNICODE_ENVIRONMENT
        )
        ok = kernel32.CreateProcessW(
            args[0],
            cmd_buf,
            None,
            None,
            False,
            creation_flags,
            ctypes.cast(env_buf, ctypes.c_void_p),
            cwd,
            ctypes.byref(si),
            ctypes.byref(pi),
        )
        if not ok:
            logger.warning("CreateProcessW via explorer.exe failed: winerr=%s", ctypes.get_last_error())
            return False
        return True
    finally:
        if pi.hThread:
            kernel32.CloseHandle(pi.hThread)
        if pi.hProcess:
            kernel32.CloseHandle(pi.hProcess)
        if attr_initialized and attr_buf is not None:
            kernel32.DeleteProcThreadAttributeList(attr_buf)
        kernel32.CloseHandle(h_exp)


def launch_user_browser_for_wake(
    browser_kind: str,
    profile_directory: str,
    wake_url: str,
    executable_path: str | None = None,
) -> dict[str, Any]:
    """Open user's native browser profile to the wake URL without debugging flags."""
    resolved_kind, exe_path = resolve_user_browser_executable(browser_kind, executable_path)
    args = [exe_path]
    prof = str(profile_directory or "").strip()
    if prof:
        args.append(f"--profile-directory={prof}")
    args.append(wake_url)
    clean_env = _clean_user_browser_env()
    cwd_path = Path.home()
    cwd = str(cwd_path if cwd_path.is_dir() else Path(exe_path).parent)

    if sys.platform == "win32":
        if not _launch_windows_via_explorer(args, clean_env, cwd):
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = 1  # SW_SHOWNORMAL
            breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
            new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            try:
                subprocess.Popen(
                    args,
                    env=clean_env,
                    cwd=cwd,
                    close_fds=True,
                    startupinfo=startupinfo,
                    creationflags=breakaway | new_group,
                )
            except OSError:
                subprocess.Popen(
                    args,
                    env=clean_env,
                    cwd=cwd,
                    close_fds=True,
                    startupinfo=startupinfo,
                    creationflags=new_group,
                )
    else:
        subprocess.Popen(
            args,
            env=clean_env,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    return {
        "browserKind": resolved_kind,
        "executablePath": exe_path,
        "profileDirectory": prof,
    }


def _read_devtools_port_file(path: Path) -> str:
    try:
        return path.read_text(encoding="ascii")
    except (OSError, UnicodeError):
        return ""


class LocalBrowserExited(RuntimeError):
    def __init__(self) -> None:
        super().__init__("本地浏览器已退出。请检查浏览器路径，或确认资料目录未被其他浏览器占用。")


async def _wait_for_local_debug_endpoint(
    port_file: Path, previous: str, process: asyncio.subprocess.Process,
) -> str:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if process.returncode is not None:
            raise LocalBrowserExited()
        contents = _read_devtools_port_file(port_file)
        lines = contents.splitlines()
        if contents != previous and len(lines) >= 2:
            port, endpoint = lines[0].strip(), lines[1].strip()
            if (re.fullmatch(r"[0-9]{1,5}", port) and 0 < int(port) <= 65535
                    and re.fullmatch(r"/devtools/browser/[a-zA-Z0-9-]+", endpoint)):
                return f"ws://127.0.0.1:{port}{endpoint}"
        await asyncio.sleep(0.1)
    raise RuntimeError("本地浏览器未开放调试接口。请检查资料目录和浏览器调试设置。")


def _available_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


async def _wait_for_explicit_debug_endpoint(port: int, process: asyncio.subprocess.Process) -> str:
    deadline = time.monotonic() + 20
    async with httpx.AsyncClient(trust_env=False, timeout=1.0) as client:
        while time.monotonic() < deadline:
            if process.returncode is not None:
                raise LocalBrowserExited()
            try:
                resp = await client.get(f"http://127.0.0.1:{port}/json/version")
                if resp.is_success:
                    data = resp.json()
                    if isinstance(data, dict) and data.get("webSocketDebuggerUrl"):
                        return str(data["webSocketDebuggerUrl"])
            except (httpx.HTTPError, ValueError):
                pass
            await asyncio.sleep(0.1)
    raise RuntimeError("本地浏览器未开放调试接口。请检查资料目录和浏览器调试设置。")


async def _stop_managed_browser(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        with suppress(ProcessLookupError):
            process.terminate()
        try:
            await asyncio.wait_for(process.wait(), 3)
        except TimeoutError:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()


def _resolve_local_cdp_executable(options: dict[str, Any]) -> str:
    configured = str(options.get("executable_path") or "").strip()
    if configured:
        found = browser_executable_file(configured)
        if found:
            return found
        raise ValueError(f"浏览器可执行文件不存在：{configured}")
    channel = str(options.get("channel") or "").strip().lower()
    if channel == "chrome":
        found = detect_executable_path("local-chrome")
        if found:
            return found
    elif channel == "msedge":
        found = detect_executable_path("local-edge")
        if found:
            return found
    kind = str(options.get("kind") or "").strip().lower()
    if kind in ("local-chrome", "local-edge", "cloakbrowser"):
        found = detect_executable_path(kind)
        if found:
            return found
    raise ValueError("找不到配置的浏览器可执行文件，无法以 CDP 模式启动。")


async def _open_local_cdp(
    playwright: Playwright, directory: Path, options: dict[str, Any], *, explicit_port: bool,
) -> tuple[Browser, asyncio.subprocess.Process, str]:
    executable = _resolve_local_cdp_executable(options)
    port = _available_local_port() if explicit_port else 0
    port_file = directory / "DevToolsActivePort"
    previous = "" if port else _read_devtools_port_file(port_file)
    ignore_set = {str(a).strip() for a in (options.get("ignore_default_args") or ()) if isinstance(a, str) and a.strip()}
    arguments = [
        f"--user-data-dir={directory}",
        "--remote-debugging-address=127.0.0.1",
        f"--remote-debugging-port={port}",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if sys.platform == "win32" and "--no-sandbox" not in ignore_set:
        # Electron-spawned Windows Chrome needs --no-sandbox (matching Playwright launch) so renderers initialize.
        arguments.append("--no-sandbox")
    if options.get("headless"):
        arguments.append("--headless=new")
    proxy_cfg = options.get("proxy")
    if isinstance(proxy_cfg, dict) and proxy_cfg.get("server"):
        arguments.append(f"--proxy-server={proxy_cfg['server']}")
        if proxy_cfg.get("bypass"):
            arguments.append(f"--proxy-bypass-list={proxy_cfg['bypass']}")
    for extra in (options.get("args") or ()):
        arg = str(extra or "").strip()
        if not arg or arg in ignore_set or arg in arguments:
            continue
        if arg.startswith(("--user-data-dir=", "--remote-debugging-port=", "--remote-debugging-address=")):
            continue
        arguments.append(arg)
    process = await asyncio.create_subprocess_exec(
        executable, *arguments, "about:blank",
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )
    try:
        if port:
            endpoint = await _wait_for_explicit_debug_endpoint(port, process)
        else:
            endpoint = await _wait_for_local_debug_endpoint(port_file, previous, process)
        browser = await playwright.chromium.connect_over_cdp(endpoint, timeout=15000)
        if not browser.contexts or process.returncode is not None:
            raise RuntimeError("刚启动的本地浏览器没有可用会话。")
        # Match the debug server to the process we own before allowing shutdown via CDP.
        session = await browser.new_browser_cdp_session()
        try:
            details = await asyncio.wait_for(session.send("SystemInfo.getProcessInfo"), 8)
        finally:
            await session.detach()
        if not any(item["type"] == "browser" and item["id"] == process.pid for item in details["processInfo"]):
            raise RuntimeError("调试接口与本次启动的浏览器进程不匹配。")
        return browser, process, endpoint
    except BaseException:
        await _stop_managed_browser(process)
        raise


def _merge_storage_entries(current, before, after, key):
    current = {key(item): item for item in current}
    before = {key(item): item for item in before}
    after = {key(item): item for item in after}
    for item_key in before.keys() - after.keys():
        if current.get(item_key) == before[item_key]:
            current.pop(item_key, None)
    for item_key, item in after.items():
        if before.get(item_key) != item:
            current[item_key] = item
    return list(current.values())


def _merge_browser_storage(current: dict, before: dict, after: dict) -> dict:
    def cookie_key(cookie):
        return tuple(cookie.get(field) for field in ("name", "domain", "path", "partitionKey"))

    def by_origin(state):
        return {value["origin"]: value for value in state["origins"]}

    current_origins, before_origins, after_origins = map(by_origin, (current, before, after))
    for origin in before_origins.keys() | after_origins.keys():
        saved = current_origins.get(origin, {})
        old, new = before_origins.get(origin, {}), after_origins.get(origin, {})
        entry = {"origin": origin}
        for field in ("localStorage", "indexedDB"):
            entries = _merge_storage_entries(saved.get(field, []), old.get(field, []), new.get(field, []),
                                             lambda item: item["name"])
            if entries or field == "localStorage":
                entry[field] = entries
        if entry["localStorage"] or entry.get("indexedDB"):
            current_origins[origin] = entry
        else:
            current_origins.pop(origin, None)
    return {
        "cookies": _merge_storage_entries(current["cookies"], before["cookies"], after["cookies"], cookie_key),
        "origins": list(current_origins.values()),
    }


def _protect_browser_storage(contents: bytes, *, encrypt: bool) -> bytes:
    if sys.platform != "win32":
        return contents  # The state file is created with owner-only permissions on POSIX.
    import ctypes
    from ctypes import wintypes

    class DataBlob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    process = crypt32.CryptProtectData if encrypt else crypt32.CryptUnprotectData
    process.argtypes = (ctypes.POINTER(DataBlob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                        ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DataBlob))
    process.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
    kernel32.LocalFree.restype = ctypes.c_void_p
    buffer = ctypes.create_string_buffer(contents)
    source = DataBlob(len(contents), ctypes.addressof(buffer))
    target = DataBlob()
    if not process(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        kernel32.LocalFree(target.data)


def _extract_playwright_driver_proc(playwright: Any) -> asyncio.subprocess.Process | None:
    """Return the underlying Playwright Node driver subprocess if available."""
    stop_fn = getattr(playwright, "stop", None)
    cm = getattr(stop_fn, "__self__", None)
    client = getattr(cm, "_client", None)
    transport = getattr(client, "_transport", None)
    proc = getattr(transport, "_proc", None)
    if proc is not None and getattr(proc, "pid", None):
        return proc
    return None


def _collect_descendant_pids_linux(root_pid: int) -> list[int]:
    """Collect descendant PIDs (deepest children first) via /proc on Linux."""
    if not sys.platform.startswith("linux") or root_pid <= 1:
        return []
    children_map: dict[int, list[int]] = {}
    proc_root = Path("/proc")
    try:
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            try:
                stat_text = (entry / "stat").read_text(encoding="utf-8", errors="ignore")
                rparen = stat_text.rfind(")")
                if rparen == -1:
                    continue
                fields = stat_text[rparen + 2 :].split()
                if len(fields) >= 2:
                    ppid = int(fields[1])
                    children_map.setdefault(ppid, []).append(pid)
            except (OSError, ValueError):
                continue
    except OSError:
        return []

    ordered: list[int] = []
    stack = [root_pid]
    visited: set[int] = {root_pid}
    while stack:
        cur = stack.pop()
        for child in children_map.get(cur, ()):
            if child not in visited:
                visited.add(child)
                ordered.append(child)
                stack.append(child)
    ordered.reverse()
    return ordered


def _kill_processes_using_profile_dir(directory: Path) -> int:
    """Best-effort kill of any lingering Chromium process still bound to an ephemeral profile dir."""
    if not sys.platform.startswith("linux"):
        return 0
    needle = f"--user-data-dir={Path(directory).expanduser().resolve()}".encode("utf-8", errors="ignore")
    my_pid = os.getpid()
    killed = 0
    proc_root = Path("/proc")
    try:
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid == my_pid or pid <= 1:
                continue
            try:
                raw_cmd = (entry / "cmdline").read_bytes()
            except OSError:
                continue
            if needle in raw_cmd:
                with suppress(ProcessLookupError, PermissionError, OSError):
                    os.kill(pid, signal.SIGKILL)
                    killed += 1
    except OSError:
        return killed
    return killed


async def _force_kill_playwright_driver(
    driver_proc: asyncio.subprocess.Process | None,
    driver_pid: int | None,
    ephemeral_dir: Path | None = None,
) -> None:
    """Force-kill a wedged Playwright driver and its Chromium subtree to prevent orphan RAM leaks."""
    pid = int(driver_pid or getattr(driver_proc, "pid", 0) or 0)
    if pid > 1 and pid != os.getpid():
        if sys.platform == "win32":
            with suppress(Exception):
                await asyncio.to_thread(
                    subprocess.run,
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                )
        else:
            descendants = await asyncio.to_thread(_collect_descendant_pids_linux, pid)
            for child_pid in descendants:
                with suppress(ProcessLookupError, PermissionError, OSError):
                    os.kill(child_pid, signal.SIGKILL)
            with suppress(ProcessLookupError, PermissionError, OSError):
                os.kill(pid, signal.SIGKILL)
    if driver_proc is not None and driver_proc.returncode is None:
        with suppress(ProcessLookupError, OSError):
            driver_proc.kill()
        with suppress(Exception):
            await asyncio.wait_for(driver_proc.wait(), timeout=2.0)
    if ephemeral_dir is not None:
        await asyncio.to_thread(_kill_processes_using_profile_dir, ephemeral_dir)


def _remove_dir_best_effort(directory: Path) -> None:
    if not directory.exists():
        return
    for attempt in range(4):
        shutil.rmtree(directory, ignore_errors=True)
        if not directory.exists():
            return
        if attempt < 3:
            time.sleep(0.15)


def cleanup_stale_ephemeral_profiles(data_dir: str | Path) -> int:
    """Remove leftover temporary profile directories under `<data_dir>/ephemeral-profiles`."""
    eph_root = Path(data_dir).expanduser().resolve() / "ephemeral-profiles"
    if not eph_root.is_dir():
        return 0
    removed = 0
    for child in list(eph_root.iterdir()):
        try:
            if child.is_dir():
                _remove_dir_best_effort(child)
                if not child.exists():
                    removed += 1
            else:
                child.unlink(missing_ok=True)
                removed += 1
        except OSError:
            continue
    return removed


@dataclass(eq=False)
class _ProfileContext:
    playwright: Playwright
    context: BrowserContext
    options: dict[str, Any]
    cdp_browser: Browser | None = None
    cdp_process: asyncio.subprocess.Process | None = None
    references: int = 1
    closed: bool = False
    storage: dict | None = None
    ephemeral_dir: Path | None = None
    isolated: bool = False
    cdp_endpoint: str | None = None

    def is_connected(self) -> bool:
        browser = self.cdp_browser or self.context.browser
        return (not self.closed and (self.cdp_process is None or self.cdp_process.returncode is None)
                and browser is not None and browser.is_connected())

    async def close(self) -> None:
        driver_proc = _extract_playwright_driver_proc(self.playwright)
        driver_pid = getattr(driver_proc, "pid", None)
        try:
            try:
                if self.cdp_process is None:
                    if not self.closed:
                        with suppress(Exception):
                            await asyncio.wait_for(self.context.close(), timeout=6.0)
                else:
                    if self.cdp_browser is not None and self.cdp_browser.is_connected():
                        with suppress(Exception):
                            session = await self.cdp_browser.new_browser_cdp_session()
                            await asyncio.wait_for(session.send("Browser.close"), 2)
                    try:
                        await asyncio.wait_for(self.cdp_process.wait(), 2)
                    except TimeoutError:
                        await _stop_managed_browser(self.cdp_process)
            finally:
                stop_failed = False
                try:
                    await asyncio.wait_for(self.playwright.stop(), timeout=5.0)
                except Exception:
                    stop_failed = True
                if stop_failed or (driver_proc is not None and driver_proc.returncode is None):
                    await _force_kill_playwright_driver(driver_proc, driver_pid, self.ephemeral_dir)
                elif self.ephemeral_dir is not None:
                    await asyncio.to_thread(_kill_processes_using_profile_dir, self.ephemeral_dir)
        finally:
            if self.ephemeral_dir is not None:
                await asyncio.to_thread(_remove_dir_best_effort, self.ephemeral_dir)


class DesktopBrowserPool:
    """Reuse persistent browser processes while supporting isolated CloakBrowser instances."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._profiles: dict[str, _ProfileContext] = {}
        self._isolated: set[_ProfileContext] = set()

    @staticmethod
    def _load_protected_storage(directory: Path) -> dict | None:
        storage_file = directory / "geefox-storage.dat"
        try:
            loaded = json.loads(_protect_browser_storage(storage_file.read_bytes(), encrypt=False))
            if all(isinstance(loaded.get(key), list) for key in ("cookies", "origins")):
                return loaded
        except (OSError, ValueError, AttributeError):
            pass
        return None

    async def acquire_isolated(
        self,
        directory: Path,
        launch_options: dict[str, Any],
        *,
        cleanup_on_close: bool = True,
        load_storage_from: Path | None = None,
        use_local_cdp: bool = False,
        explicit_cdp_port: bool = False,
    ) -> _ProfileContext:
        resolved_dir = Path(directory).expanduser().resolve()
        playwright: Playwright | None = None
        profile: _ProfileContext | None = None
        try:
            await asyncio.to_thread(resolved_dir.mkdir, parents=True, exist_ok=True)
            playwright = await async_playwright().start()
            if use_local_cdp:
                browser, process, endpoint = await _open_local_cdp(
                    playwright,
                    resolved_dir,
                    launch_options,
                    explicit_port=explicit_cdp_port,
                )
                profile = _ProfileContext(
                    playwright,
                    browser.contexts[0],
                    {"mode": "local-cdp", "isolated": True, **launch_options},
                    cdp_browser=browser,
                    cdp_process=process,
                    ephemeral_dir=resolved_dir if cleanup_on_close else None,
                    isolated=True,
                    cdp_endpoint=endpoint,
                )
            else:
                pw_options = {k: v for k, v in launch_options.items() if k != "kind"}
                context = await playwright.chromium.launch_persistent_context(
                    str(resolved_dir), **pw_options, timeout=25000,
                )
                profile = _ProfileContext(
                    playwright,
                    context,
                    {"mode": "launch", "isolated": True, **pw_options},
                    ephemeral_dir=resolved_dir if cleanup_on_close else None,
                    isolated=True,
                )
            if load_storage_from is not None:
                profile.storage = self._load_protected_storage(load_storage_from)
            profile.context.on("close", lambda _: setattr(profile, "closed", True))
            async with self._lock:
                self._isolated.add(profile)
            return profile
        except BaseException:
            if profile is not None:
                with suppress(Exception):
                    await profile.close()
            else:
                if playwright is not None:
                    driver_proc = _extract_playwright_driver_proc(playwright)
                    driver_pid = getattr(driver_proc, "pid", None)
                    stop_failed = False
                    try:
                        await asyncio.wait_for(playwright.stop(), timeout=5.0)
                    except Exception:
                        stop_failed = True
                    if stop_failed or (driver_proc is not None and driver_proc.returncode is None):
                        await _force_kill_playwright_driver(
                            driver_proc,
                            driver_pid,
                            resolved_dir if cleanup_on_close else None,
                        )
                if cleanup_on_close:
                    await asyncio.to_thread(_remove_dir_best_effort, resolved_dir)
            raise

    async def acquire(
        self, directory: Path, mode: str, launch_options: dict[str, Any], *, explicit_cdp_port: bool = False,
    ) -> _ProfileContext:
        key = os.path.normcase(str(directory))
        profile_options = {"mode": mode, "explicit_cdp_port": explicit_cdp_port, **launch_options}
        async with self._lock:
            existing = self._profiles.get(key)
            if existing and not existing.is_connected():
                self._profiles.pop(key)
                await existing.close()
                existing = None
            if existing:
                if existing.options != profile_options:
                    raise RuntimeError("此浏览器配置目录仍有会话在使用。关闭旧会话后再使用新的启动参数。")
                existing.references += 1
                return existing

            directory.mkdir(parents=True, exist_ok=True)
            playwright = await async_playwright().start()
            profile = None
            try:
                if mode == "local-cdp":
                    try:
                        browser, process, endpoint = await _open_local_cdp(
                            playwright, directory, launch_options, explicit_port=explicit_cdp_port,
                        )
                    except LocalBrowserExited:
                        # Chromium can release a profile lock shortly after its previous process exits.
                        await asyncio.sleep(0.35)
                        browser, process, endpoint = await _open_local_cdp(
                            playwright, directory, launch_options, explicit_port=explicit_cdp_port,
                        )
                    profile = _ProfileContext(
                        playwright, browser.contexts[0], profile_options, browser, process, cdp_endpoint=endpoint,
                    )
                else:
                    context = await playwright.chromium.launch_persistent_context(
                        str(directory), **launch_options, timeout=20000,
                    )
                    profile = _ProfileContext(playwright, context, profile_options)
                profile.storage = self._load_protected_storage(directory)
                if profile.storage is None:
                    profile.storage = await profile.context.storage_state(indexed_db=True)
            except BaseException:
                if profile is not None:
                    await profile.close()
                else:
                    await playwright.stop()
                raise
            profile.context.on("close", lambda _: setattr(profile, "closed", True))
            self._profiles[key] = profile
            return profile

    async def persist_storage_to_dir(self, directory: Path, before: dict, after: dict) -> None:
        if before == after:
            return
        async with self._lock:
            directory.mkdir(parents=True, exist_ok=True)
            current = self._load_protected_storage(directory) or before
            merged = _merge_browser_storage(current, before, after)
            key = os.path.normcase(str(directory))
            if (existing := self._profiles.get(key)) is not None:
                existing.storage = merged
            target = directory / "geefox-storage.dat"
            temporary = directory / f"geefox-storage-{uuid4().hex}.tmp"
            try:
                contents = json.dumps(merged, ensure_ascii=False).encode("utf-8")
                protected = _protect_browser_storage(contents, encrypt=True)
                with os.fdopen(os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600), "wb") as file:
                    file.write(protected)
                temporary.replace(target)
            finally:
                temporary.unlink(missing_ok=True)

    async def persist_storage(self, directory: Path, profile: _ProfileContext, before: dict, after: dict) -> None:
        if before == after or profile.isolated:
            return
        async with self._lock:
            if self._profiles.get(os.path.normcase(str(directory))) is not profile or profile.storage is None:
                return
            profile.storage = _merge_browser_storage(profile.storage, before, after)
            target = directory / "geefox-storage.dat"
            temporary = directory / f"geefox-storage-{uuid4().hex}.tmp"
            try:
                contents = json.dumps(profile.storage, ensure_ascii=False).encode("utf-8")
                protected = _protect_browser_storage(contents, encrypt=True)
                with os.fdopen(os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600), "wb") as file:
                    file.write(protected)
                temporary.replace(target)
            finally:
                temporary.unlink(missing_ok=True)

    async def release(self, directory: Path, profile: _ProfileContext) -> None:
        if profile.isolated:
            async with self._lock:
                self._isolated.discard(profile)
            await profile.close()
            return
        key = os.path.normcase(str(directory))
        to_close: _ProfileContext | None = None
        async with self._lock:
            if self._profiles.get(key) is not profile:
                return
            profile.references -= 1
            if profile.references:
                return
            self._profiles.pop(key)
            to_close = profile
        if to_close is not None:
            await to_close.close()

    async def close_all(self) -> None:
        async with self._lock:
            shared = list(self._profiles.values())
            isolated = list(self._isolated)
            self._profiles.clear()
            self._isolated.clear()
        for prof in (*shared, *isolated):
            with suppress(Exception):
                await prof.close()


class DesktopChromiumProvider(BrowserProvider):
    """Connect to a CDP browser or launch exactly the configured local profile."""

    def __init__(
        self,
        *,
        mode: str,
        headless: bool,
        channel: str | None,
        executable_path: str | None,
        cdp_endpoint: str,
        user_data_dir: str,
        proxy_url: str,
        pool: DesktopBrowserPool,
        kind: str = "local-chrome",
        fingerprint_config: dict[str, Any] | None = None,
        data_dir: Path | None = None,
        force_ephemeral: bool = False,
        load_storage_snapshot: bool = False,
        expose_cdp: bool = False,
    ) -> None:
        self.mode = mode
        self.headless = headless
        self.channel = channel
        self.executable_path = executable_path
        self.cdp_endpoint = cdp_endpoint
        self.user_data_dir = user_data_dir
        self.proxy_url = proxy_url
        self._pool = pool
        self.kind = kind
        self.fingerprint_config = (
            normalize_fingerprint_config(fingerprint_config)
            if kind == "cloakbrowser" or fingerprint_config is not None
            else None
        )
        self.data_dir = Path(data_dir).expanduser().resolve() if data_dir is not None else None
        self.force_ephemeral = force_ephemeral
        self.load_storage_snapshot = load_storage_snapshot
        self.expose_cdp = expose_cdp
        self.default_profile_name: str | None = None
        self.active_fingerprint: dict[str, Any] | None = None
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._profile: _ProfileContext | None = None
        self._directory: Path | None = None
        self._storage_target_dir: Path | None = None
        self._direct_context = False
        self._context: BrowserContext | None = None
        self._initial_storage: dict | None = None
        self._context_closed = False
        self._proxy_bridge: Any = None

    @property
    def cdp_ws_url(self) -> str | None:
        if not self.expose_cdp or self._profile is None or not self._profile.is_connected():
            return None
        return self._profile.cdp_endpoint

    @property
    def reuse_existing_blank_page(self) -> bool:
        return self._direct_context

    async def _resolve_runtime_playwright_proxy(self) -> dict[str, str] | None:
        raw = str(self.proxy_url or "").strip()
        if not raw:
            return None
        from geefox_actuator.browser.proxy import LocalProxyBridge, needs_local_socks_bridge, parse_proxy_url, proxy_spec_to_playwright_dict

        spec = parse_proxy_url(raw, name="运行环境代理")
        if needs_local_socks_bridge(spec):
            if self._proxy_bridge is None:
                self._proxy_bridge = LocalProxyBridge(spec)
                await self._proxy_bridge.start()
            return {"server": self._proxy_bridge.local_http_url}
        return proxy_spec_to_playwright_dict(spec)

    async def _resolve_cdp_launch_proxy(
        self,
        *,
        explicit_proxy: dict[str, Any] | None,
        has_proxy_kwarg: bool,
        proxy_spec: Any,
    ) -> dict[str, str] | None:
        from geefox_actuator.browser.proxy import (
            LocalProxyBridge,
            ProxySpec,
            needs_local_proxy_bridge_for_cdp,
            parse_proxy_url,
            proxy_spec_to_playwright_dict,
        )

        spec: ProxySpec | None = None
        if isinstance(proxy_spec, ProxySpec):
            spec = proxy_spec
        elif isinstance(explicit_proxy, dict) and explicit_proxy.get("server"):
            server_raw = str(explicit_proxy["server"]).strip()
            spec = parse_proxy_url(server_raw, name="代理")
            if explicit_proxy.get("username") and not spec.username:
                spec.username = str(explicit_proxy["username"])
            if explicit_proxy.get("password") and not spec.password:
                spec.password = str(explicit_proxy["password"])
            if explicit_proxy.get("bypass") and not spec.bypass:
                spec.bypass = str(explicit_proxy["bypass"]).strip()
        elif not has_proxy_kwarg and str(self.proxy_url or "").strip():
            spec = parse_proxy_url(str(self.proxy_url).strip(), name="运行环境代理")

        if spec is None:
            return None

        if needs_local_proxy_bridge_for_cdp(spec):
            if self._proxy_bridge is not None:
                with suppress(Exception):
                    await self._proxy_bridge.close()
                self._proxy_bridge = None
            bridge = LocalProxyBridge(spec)
            await bridge.start()
            self._proxy_bridge = bridge
            cfg: dict[str, str] = {"server": bridge.local_http_url}
            if spec.bypass:
                cfg["bypass"] = spec.bypass
            return cfg
        return proxy_spec_to_playwright_dict(spec)

    @staticmethod
    async def _apply_initial_storage_to_context(context: BrowserContext, storage: dict[str, Any] | None) -> None:
        if not isinstance(storage, dict):
            return
        cookies = [c for c in (storage.get("cookies") or []) if isinstance(c, dict) and c.get("name")]
        if cookies:
            try:
                await context.add_cookies(cookies)
            except Exception:
                for ck in cookies:
                    with suppress(Exception):
                        await context.add_cookies([ck])
        origin_map: dict[str, list[dict[str, str]]] = {}
        for item in (storage.get("origins") or []):
            if not isinstance(item, dict):
                continue
            origin = str(item.get("origin") or "").strip()
            ls_items = [
                {"name": str(e["name"]), "value": str(e.get("value") or "")}
                for e in (item.get("localStorage") or [])
                if isinstance(e, dict) and e.get("name") is not None
            ]
            if origin and ls_items:
                origin_map[origin] = ls_items
        if origin_map:
            seed_json = json.dumps(origin_map, ensure_ascii=False)
            script = (
                "(() => {"
                f"const seeds = {seed_json};"
                "try {"
                "  const entries = seeds[window.location.origin];"
                "  if (!entries) return;"
                "  const flag = '__ph_storage_seeded__';"
                "  if (window.sessionStorage.getItem(flag)) return;"
                "  for (const item of entries) {"
                "    if (window.localStorage.getItem(item.name) === null) {"
                "      window.localStorage.setItem(item.name, item.value);"
                "    }"
                "  }"
                "  window.sessionStorage.setItem(flag, '1');"
                "} catch (_) {}"
                "})();"
            )
            with suppress(Exception):
                await context.add_init_script(script)

    def can_reuse_for(self, provider: DesktopChromiumProvider) -> bool:
        fields = (
            "mode", "headless", "channel", "executable_path",
            "cdp_endpoint", "user_data_dir", "proxy_url", "kind", "fingerprint_config",
            "force_ephemeral", "load_storage_snapshot", "expose_cdp",
        )
        if any(getattr(self, field) != getattr(provider, field) for field in fields):
            return False
        if self._context_closed or (self._profile is not None and not self._profile.is_connected()):
            return False
        return self._browser is None or self._browser.is_connected()

    def _track_context(self, context: BrowserContext) -> BrowserContext:
        self._context = context
        self._context_closed = False
        context.on("close", lambda _: setattr(self, "_context_closed", True))
        return context

    def validate(self) -> None:
        if self.expose_cdp:
            if self.mode == "connect" or self.kind == "extension-bridge":
                raise ValueError(
                    "原生 Playwright CDP 逃生舱仅支持本机托管启动的 Chromium/CloakBrowser 运行环境，"
                    "不支持外部 CDP 连接或 Product Hub 插件连接。"
                )
            _resolve_local_cdp_executable({
                "executable_path": self.executable_path,
                "channel": self.channel,
                "kind": self.kind,
            })
            return
        if self.mode == "connect":
            parsed = urlsplit(self.cdp_endpoint)
            if parsed.scheme not in ("http", "https", "ws", "wss") or not parsed.hostname:
                raise ValueError("请输入有效的 HTTP 或 WebSocket CDP 地址。")
        elif self.mode in ("launch", "local-cdp"):
            if not self.user_data_dir and not (self.force_ephemeral and self.data_dir is not None):
                raise ValueError("请为启动模式配置独立的浏览器数据目录。")
            if self.executable_path and not browser_executable_file(self.executable_path):
                raise ValueError("浏览器可执行文件不存在，请检查路径。")
            if not self.executable_path and (self.mode == "local-cdp" or not self.channel):
                raise ValueError("找不到配置的浏览器，请选择已安装的可执行文件。")
        else:
            raise ValueError("浏览器连接方式无效。")

    async def start(self) -> Browser:
        if self.mode != "connect":
            raise RuntimeError("本地启动模式通过持久化浏览器上下文创建标签页。")
        if self._browser and self._browser.is_connected():
            return self._browser
        self.validate()
        if self._playwright:
            await self._playwright.stop()
            self._playwright = None
        playwright = await async_playwright().start()
        try:
            self._browser = await playwright.chromium.connect_over_cdp(self.cdp_endpoint, timeout=10000)
            if not self._browser.contexts:
                raise RuntimeError("目标浏览器没有可用的默认上下文。")
        except Exception as exc:
            await playwright.stop()
            self._browser = None
            raise RuntimeError(f"CDP 连接失败：{str(exc).splitlines()[0]}") from exc
        except BaseException:
            await playwright.stop()
            self._browser = None
            raise
        self._playwright = playwright
        return self._browser

    async def new_context(self, **context_kwargs: Any) -> BrowserContext:
        fp_override = context_kwargs.pop("fingerprint_config", None)
        proxy_spec = context_kwargs.pop("proxy_spec", None)
        force_geoip_refresh = bool(context_kwargs.pop("force_geoip_refresh", False))
        custom_profile_dir = context_kwargs.pop("custom_profile_dir", None)
        profile_name = context_kwargs.pop("profile_name", None) or self.default_profile_name

        if self._context is not None:
            return self._context
        has_proxy_kwarg = "proxy" in context_kwargs
        explicit_proxy = context_kwargs.pop("proxy", None)
        if explicit_proxy is not None:
            context_kwargs["proxy"] = explicit_proxy
        elif not has_proxy_kwarg and self.proxy_url:
            rt_proxy = await self._resolve_runtime_playwright_proxy()
            if rt_proxy:
                context_kwargs["proxy"] = rt_proxy

        if self.mode == "connect":
            browser = await self.start()
            try:
                initial = await browser.contexts[0].storage_state(indexed_db=True)
                return self._track_context(await browser.new_context(**context_kwargs, storage_state=initial))
            except BaseException:
                await self.close()
                raise

        if not (self.kind == "cloakbrowser" and self.force_ephemeral and self.data_dir is not None):
            self.validate()
        elif self.executable_path and not browser_executable_file(self.executable_path):
            raise ValueError("浏览器可执行文件不存在，请检查路径。")
        elif not self.executable_path:
            raise ValueError("找不到配置的浏览器，请选择已安装的可执行文件。")

        raw_dir = (
            custom_profile_dir
            or self.user_data_dir
            or str((self.data_dir or Path.home() / ".geefox-desktop") / "profiles" / f"{self.kind}-profile-01")
        )
        directory = Path(raw_dir).expanduser().resolve()
        eph_base = self.data_dir or directory.parent

        if self.expose_cdp:
            self.validate()
            cdp_proxy = await self._resolve_cdp_launch_proxy(
                explicit_proxy=explicit_proxy if isinstance(explicit_proxy, dict) else None,
                has_proxy_kwarg=has_proxy_kwarg,
                proxy_spec=proxy_spec,
            )
            explicit_storage = context_kwargs.pop("storage_state", None)
            context_kwargs.pop("proxy", None)

            if self.kind == "cloakbrowser":
                fp_cfg = merge_fingerprint_configs(self.fingerprint_config, fp_override)
                effective_proxy_url = None
                if proxy_spec is not None and hasattr(proxy_spec, "as_url"):
                    effective_proxy_url = proxy_spec.as_url()
                elif not has_proxy_kwarg and self.proxy_url:
                    effective_proxy_url = self.proxy_url.strip() or None
                elif isinstance(cdp_proxy, dict) and cdp_proxy.get("server"):
                    effective_proxy_url = str(cdp_proxy["server"]).strip() or None

                has_proxy = bool(effective_proxy_url or cdp_proxy)
                geoip_mode = fp_cfg["geoipMode"]
                webrtc_mode = fp_cfg["webrtcMode"]
                need_geoip = (
                    geoip_mode == "auto"
                    or (geoip_mode == "proxy_only" and has_proxy)
                    or (webrtc_mode == "auto" and has_proxy)
                )
                geoip_res = None
                if need_geoip:
                    geoip_res = await resolve_geoip(
                        proxy_spec,
                        proxy_url=effective_proxy_url,
                        data_dir=self.data_dir,
                        force_refresh=force_geoip_refresh,
                    )

                is_persistent_mode = (
                    (not self.force_ephemeral)
                    and (custom_profile_dir is not None or fp_cfg["seedMode"] == "profile_persistent")
                )
                cloak_launch, sanitized_ctx, resolved_fp = build_cloakbrowser_launch_plan(
                    config=fp_cfg,
                    headless=self.headless,
                    base_context_kwargs=context_kwargs,
                    geoip=geoip_res,
                    persistent_dir=directory if is_persistent_mode else None,
                    ephemeral=not is_persistent_mode,
                    profile_name=profile_name,
                )
                self.active_fingerprint = resolved_fp.to_dict()
                options: dict[str, Any] = {
                    "headless": self.headless,
                    "executable_path": self.executable_path,
                    "kind": self.kind,
                    **cloak_launch,
                }
                if cdp_proxy:
                    options["proxy"] = cdp_proxy
                should_load_from = (
                    directory
                    if (is_persistent_mode or (self.force_ephemeral and self.load_storage_snapshot))
                    else None
                )
                storage_target = directory if is_persistent_mode else None
                apply_ctx_opts = sanitized_ctx
            else:
                options = {
                    "headless": self.headless,
                    "kind": self.kind,
                }
                if self.executable_path:
                    options["executable_path"] = self.executable_path
                if self.channel:
                    options["channel"] = self.channel
                if cdp_proxy:
                    options["proxy"] = cdp_proxy
                should_load_from = (
                    directory
                    if (not self.force_ephemeral or self.load_storage_snapshot)
                    else None
                )
                storage_target = None if self.force_ephemeral else directory
                apply_ctx_opts = context_kwargs

            eph_dir = eph_base / "ephemeral-profiles" / f"cdp-{self.kind}-{uuid4().hex[:12]}"
            self._profile = await self._pool.acquire_isolated(
                eph_dir,
                options,
                cleanup_on_close=True,
                load_storage_from=should_load_from,
                use_local_cdp=True,
                explicit_cdp_port=True,
            )
            self._directory = eph_dir
            self._storage_target_dir = storage_target
            self._direct_context = True
            self._initial_storage = (
                explicit_storage
                if isinstance(explicit_storage, dict)
                else self._profile.storage
            )
            context = self._profile.context
            try:
                if self._initial_storage is not None:
                    await self._apply_initial_storage_to_context(context, self._initial_storage)
                extra_headers = apply_ctx_opts.get("extra_http_headers")
                if isinstance(extra_headers, dict) and extra_headers:
                    await context.set_extra_http_headers({str(k): str(v) for k, v in extra_headers.items()})
                return self._track_context(context)
            except BaseException:
                await self.close()
                raise

        if self.kind == "cloakbrowser":
            fp_cfg = merge_fingerprint_configs(self.fingerprint_config, fp_override)
            effective_proxy_url: str | None = None
            if proxy_spec is not None and hasattr(proxy_spec, "as_url"):
                effective_proxy_url = proxy_spec.as_url()
            elif isinstance(context_kwargs.get("proxy"), dict) and context_kwargs["proxy"].get("server"):
                px_dict = context_kwargs["proxy"]
                server_url = str(px_dict["server"]).strip()
                px_user = str(px_dict.get("username") or "")
                px_pass = str(px_dict.get("password") or "")
                if px_user or px_pass:
                    parsed_px = urlsplit(server_url)
                    auth = quote(px_user, safe="")
                    if px_pass:
                        auth = f"{auth}:{quote(px_pass, safe='')}"
                    hostport = parsed_px.netloc.split("@")[-1]
                    effective_proxy_url = urlunsplit((parsed_px.scheme, f"{auth}@{hostport}", parsed_px.path, parsed_px.query, parsed_px.fragment))
                else:
                    effective_proxy_url = server_url
            elif not has_proxy_kwarg and self.proxy_url:
                effective_proxy_url = self.proxy_url.strip() or None

            has_proxy = bool(effective_proxy_url or context_kwargs.get("proxy"))
            geoip_mode = fp_cfg["geoipMode"]
            webrtc_mode = fp_cfg["webrtcMode"]
            need_geoip = (
                geoip_mode == "auto"
                or (geoip_mode == "proxy_only" and has_proxy)
                or (webrtc_mode == "auto" and has_proxy)
            )
            geoip_res = None
            if need_geoip:
                geoip_res = await resolve_geoip(
                    proxy_spec,
                    proxy_url=effective_proxy_url,
                    data_dir=self.data_dir,
                    force_refresh=force_geoip_refresh,
                )

            if custom_profile_dir is not None:
                use_ephemeral = False
            elif self.force_ephemeral:
                use_ephemeral = True
            else:
                use_ephemeral = fp_cfg["seedMode"] != "profile_persistent"

            cloak_launch, sanitized_ctx, resolved_fp = build_cloakbrowser_launch_plan(
                config=fp_cfg,
                headless=self.headless,
                base_context_kwargs=context_kwargs,
                geoip=geoip_res,
                persistent_dir=None if use_ephemeral else directory,
                ephemeral=use_ephemeral,
                profile_name=profile_name,
            )
            self.active_fingerprint = resolved_fp.to_dict()
            options = {
                "headless": self.headless,
                "executable_path": self.executable_path,
                **cloak_launch,
            }
            if use_ephemeral:
                eph_dir = eph_base / "ephemeral-profiles" / f"cloak-{uuid4().hex[:12]}"
                load_from = directory if (self.force_ephemeral and self.load_storage_snapshot) else None
                self._profile = await self._pool.acquire_isolated(
                    eph_dir, options, cleanup_on_close=True, load_storage_from=load_from,
                )
                self._directory = eph_dir
                self._initial_storage = self._profile.storage
            else:
                try:
                    self._profile = await self._pool.acquire(directory, self.mode, options, explicit_cdp_port=False)
                    self._directory = directory
                    self._initial_storage = self._profile.storage
                except RuntimeError:
                    # Persistent profile is already open with different launch flags; isolate cleanly.
                    eph_dir = eph_base / "ephemeral-profiles" / f"cloak-{uuid4().hex[:12]}"
                    self._profile = await self._pool.acquire_isolated(
                        eph_dir, options, cleanup_on_close=True, load_storage_from=directory,
                    )
                    self._directory = eph_dir
                    self._initial_storage = self._profile.storage
                    if isinstance(self.active_fingerprint, dict):
                        self.active_fingerprint["ephemeral"] = True

            browser = self._profile.cdp_browser or self._profile.context.browser
            try:
                if browser is None:
                    raise RuntimeError("此 Chromium 浏览器无法创建独立的会话上下文。")
                if "storage_state" not in sanitized_ctx and self._initial_storage is not None:
                    sanitized_ctx["storage_state"] = self._initial_storage
                return self._track_context(await browser.new_context(**sanitized_ctx))
            except BaseException:
                await self.close()
                raise

        options = {"headless": self.headless}
        if self.executable_path:
            options["executable_path"] = self.executable_path
        elif self.channel:
            options["channel"] = self.channel
        if self.force_ephemeral:
            eph_dir = eph_base / "ephemeral-profiles" / f"{self.kind}-{uuid4().hex[:12]}"
            load_from = directory if self.load_storage_snapshot else None
            self._profile = await self._pool.acquire_isolated(
                eph_dir,
                options,
                cleanup_on_close=True,
                load_storage_from=load_from,
            )
            self._directory = eph_dir
        else:
            self._profile = await self._pool.acquire(
                directory, self.mode, options,
                explicit_cdp_port=self.mode == "local-cdp" and self.channel in ("chrome", "msedge") and not self.headless,
            )
            self._directory = directory
        browser = self._profile.cdp_browser or self._profile.context.browser
        self._initial_storage = self._profile.storage
        try:
            if browser is None:
                raise RuntimeError("此 Chromium 浏览器无法创建独立的会话上下文。")
            if "storage_state" not in context_kwargs and self._initial_storage is not None:
                context_kwargs["storage_state"] = self._initial_storage
            return self._track_context(await browser.new_context(**context_kwargs))
        except BaseException:
            await self.close()
            raise

    async def recreate_context(self, old_context: BrowserContext | None, **context_kwargs: Any) -> BrowserContext:
        fp_override = context_kwargs.pop("fingerprint_config", None)
        proxy_spec = context_kwargs.pop("proxy_spec", None)
        force_geoip_refresh = bool(context_kwargs.pop("force_geoip_refresh", False))
        custom_profile_dir = context_kwargs.pop("custom_profile_dir", None)
        profile_name = context_kwargs.pop("profile_name", None) or self.default_profile_name

        if self.expose_cdp or (self.kind == "cloakbrowser" and self.mode != "connect"):
            return await self.recreate_browser(
                old_context,
                fingerprint_config=fp_override,
                proxy_spec=proxy_spec,
                force_geoip_refresh=force_geoip_refresh,
                custom_profile_dir=custom_profile_dir,
                profile_name=profile_name,
                **context_kwargs,
            )

        has_proxy_kwarg = "proxy" in context_kwargs
        explicit_proxy = context_kwargs.pop("proxy", None)
        if explicit_proxy is not None:
            context_kwargs["proxy"] = explicit_proxy
        elif not has_proxy_kwarg and self.proxy_url:
            rt_proxy = await self._resolve_runtime_playwright_proxy()
            if rt_proxy:
                context_kwargs["proxy"] = rt_proxy

        if old_context is not None:
            with suppress(Exception):
                await old_context.close()
        self._context = None

        if self.mode == "connect":
            browser = await self.start()
            if "storage_state" not in context_kwargs:
                with suppress(Exception):
                    context_kwargs["storage_state"] = await browser.contexts[0].storage_state(indexed_db=True)
            return self._track_context(await browser.new_context(**context_kwargs))

        if self._profile is None:
            return await self.new_context(**context_kwargs)
        browser = self._profile.cdp_browser or self._profile.context.browser
        if browser is None:
            raise RuntimeError("此 Chromium 浏览器无法重建独立的会话上下文。")
        if "storage_state" not in context_kwargs and self._initial_storage is not None:
            context_kwargs["storage_state"] = self._initial_storage
        return self._track_context(await browser.new_context(**context_kwargs))

    async def recreate_browser(self, old_context: BrowserContext | None, **context_kwargs: Any) -> BrowserContext:
        """Close the active context & Chromium process and relaunch with fresh flags."""
        if old_context is not None and old_context is not self._context:
            with suppress(Exception):
                await old_context.close()
        await self.close()
        return await self.new_context(**context_kwargs)

    def spawn_isolated(
        self,
        *,
        fingerprint_config: dict[str, Any] | None = None,
        proxy_url: str | None = None,
        user_data_dir: str | None = None,
        force_ephemeral: bool = True,
        profile_name: str | None = None,
    ) -> DesktopChromiumProvider:
        """Create an isolated child provider sharing this CloakBrowser executable & pool."""
        merged_fp = (
            merge_fingerprint_configs(self.fingerprint_config, fingerprint_config)
            if self.kind == "cloakbrowser" or fingerprint_config is not None
            else None
        )
        child = DesktopChromiumProvider(
            mode=self.mode,
            headless=self.headless,
            channel=self.channel,
            executable_path=self.executable_path,
            cdp_endpoint=self.cdp_endpoint,
            user_data_dir=user_data_dir if user_data_dir is not None else self.user_data_dir,
            proxy_url=proxy_url if proxy_url is not None else self.proxy_url,
            pool=self._pool,
            kind=self.kind,
            fingerprint_config=merged_fp,
            data_dir=self.data_dir,
            force_ephemeral=force_ephemeral,
        )
        child.default_profile_name = profile_name
        return child

    def owns_context(self, context: BrowserContext) -> bool:
        # The provider snapshots storage before closing the isolated context.
        return False

    async def close(self) -> None:
        profile, directory = self._profile, self._directory
        storage_target, direct_ctx = self._storage_target_dir, self._direct_context
        playwright, context, initial = self._playwright, self._context, self._initial_storage
        bridge = self._proxy_bridge
        self._profile = self._directory = self._playwright = self._browser = None
        self._storage_target_dir = None
        self._direct_context = False
        self._context = self._initial_storage = None
        self._proxy_bridge = None
        try:
            if context is not None:
                try:
                    if not self.force_ephemeral and profile is not None and not profile.closed:
                        if direct_ctx and storage_target is not None:
                            after = await context.storage_state(indexed_db=True)
                            before = initial if isinstance(initial, dict) else {"cookies": [], "origins": []}
                            await self._pool.persist_storage_to_dir(storage_target, before, after)
                        elif not direct_ctx and directory is not None and initial is not None:
                            after = await context.storage_state(indexed_db=True)
                            await self._pool.persist_storage(directory, profile, initial, after)
                except Exception as error:
                    logger.warning("Could not preserve browser storage: %s", type(error).__name__)
                finally:
                    if not direct_ctx:
                        with suppress(Exception):
                            await asyncio.wait_for(context.close(), timeout=5.0)
        finally:
            if bridge is not None:
                with suppress(Exception):
                    await bridge.close()
            if profile and directory:
                await self._pool.release(directory, profile)
            if playwright:
                await playwright.stop()


def create_provider_from_profile(
    profile: dict[str, Any],
    *,
    pool: DesktopBrowserPool | None = None,
    data_dir: str | Path | None = None,
    extension_hub: Any = None,
    force_ephemeral: bool = False,
    load_storage_snapshot: bool = False,
    expose_cdp: bool = False,
) -> BrowserProvider:
    kind = str(profile.get("kind") or "local-chrome")
    if kind == "extension-bridge":
        if expose_cdp:
            raise ValueError(
                "Product Hub 插件连接不支持原生 Playwright CDP 逃生舱（browserCdpEnabled=true），"
                "请使用 ctx.browser.* API 或切换为 Chromium/CloakBrowser 运行环境。"
            )
        from .extension_bridge import ExtensionBrowserProvider, normalize_extension_config

        raw_ext = profile.get("extensionConfig")
        if raw_ext is None and isinstance(profile.get("fingerprintConfig"), dict):
            raw_ext = profile.get("fingerprintConfig")
        configured = str(profile.get("executablePath") or "").strip()
        return ExtensionBrowserProvider(
            extension_hub,
            extension_config=normalize_extension_config(raw_ext if isinstance(raw_ext, dict) else None),
            executable_path=configured or None,
        )

    configured = str(profile.get("executablePath") or "").strip()
    executable_path = (browser_executable_file(configured) or configured) if configured else detect_executable_path(kind)
    mode = runtime_connection_mode(kind, str(profile.get("connectionMode") or ("connect" if kind == "cdp" else "launch")))
    if mode == "local-cdp" and kind not in LOCAL_BROWSER_KINDS:
        raise ValueError("本地 CDP 启动适用于本机 Chrome 和 Edge。")
    if expose_cdp and mode == "connect":
        raise ValueError(
            "外部 CDP 连接模式不支持原生 Playwright CDP 逃生舱（browserCdpEnabled=true），"
            "请切换为托管启动的 Chromium/CloakBrowser 运行环境。"
        )
    raw_fp = profile.get("fingerprintConfig")
    return DesktopChromiumProvider(
        mode=mode,
        headless=bool(profile.get("headless", True)),
        channel={"local-chrome": "chrome", "local-edge": "msedge"}.get(kind),
        executable_path=executable_path,
        cdp_endpoint=str(profile.get("cdpEndpoint") or "").strip(),
        user_data_dir=str(profile.get("userDataDir") or "").strip(),
        proxy_url=str(profile.get("proxyUrl") or "").strip(),
        pool=pool if pool is not None else DesktopBrowserPool(),
        kind=kind,
        fingerprint_config=raw_fp if isinstance(raw_fp, dict) else None,
        data_dir=Path(data_dir).expanduser().resolve() if data_dir is not None else None,
        force_ephemeral=force_ephemeral,
        load_storage_snapshot=load_storage_snapshot,
        expose_cdp=expose_cdp,
    )


_CLOAK_PROBE_JS = """() => {
  let webglVendor = null;
  let webglRenderer = null;
  try {
    const canvas = document.createElement('canvas');
    const gl = canvas.getContext('webgl') || canvas.getContext('experimental-webgl');
    if (gl) {
      const dbg = gl.getExtension('WEBGL_debug_renderer_info');
      if (dbg) {
        webglVendor = gl.getParameter(dbg.UNMASKED_VENDOR_WEBGL) || null;
        webglRenderer = gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL) || null;
      } else {
        webglVendor = gl.getParameter(gl.VENDOR) || null;
        webglRenderer = gl.getParameter(gl.RENDERER) || null;
      }
    }
  } catch (e) {}
  let tz = null;
  try { tz = Intl.DateTimeFormat().resolvedOptions().timeZone || null; } catch (e) {}
  return {
    ua: navigator.userAgent,
    webdriver: navigator.webdriver ?? null,
    platform: navigator.platform || null,
    hardwareConcurrency: navigator.hardwareConcurrency ?? null,
    deviceMemory: navigator.deviceMemory ?? null,
    languages: Array.isArray(navigator.languages) ? navigator.languages : (navigator.language ? [navigator.language] : []),
    detectedTimezone: tz,
    webglVendor,
    webglRenderer,
    screen: { width: screen.width, height: screen.height, dpr: window.devicePixelRatio || 1 },
  };
}"""


async def probe_browser_profile(
    profile: dict[str, Any],
    *,
    live_launch: bool = False,
    pool: DesktopBrowserPool | None = None,
    data_dir: str | Path | None = None,
    extension_hub: Any = None,
) -> dict[str, Any]:
    provider = create_provider_from_profile(
        profile,
        pool=pool,
        data_dir=data_dir,
        extension_hub=extension_hub,
    )
    report: dict[str, Any] = {
        "mode": getattr(provider, "mode", "connect"),
        "checkedAt": datetime.now(timezone.utc).isoformat(),
    }
    page = None
    try:
        provider.validate()
        if not live_launch:
            if provider.kind == "extension-bridge":
                report["extensionConnected"] = bool(
                    extension_hub is not None and extension_hub.pick_client(getattr(provider, "target_browser", "auto")) is not None
                )
            return {**report, "status": "not-tested"}

        started = time.perf_counter()
        context = await provider.new_context()
        page = await context.new_page()
        session = await context.new_cdp_session(page)
        try:
            version = await session.send("Browser.getVersion")
        finally:
            await session.detach()
        if provider.kind == "cloakbrowser":
            try:
                details = await page.evaluate(_CLOAK_PROBE_JS)
            except Exception:
                details = await page.evaluate("() => ({ua: navigator.userAgent, webdriver: navigator.webdriver ?? null})")
        else:
            details = await page.evaluate("() => ({ua: navigator.userAgent, webdriver: navigator.webdriver ?? null})")
        user_agent = str(details.get("ua") or "")
        match = re.search(r"Edg/([0-9.]+)", user_agent)
        browser_version = f"Edge {match[1]}" if match else str(version.get("product") or "Chromium")
        is_ext = provider.kind == "extension-bridge"
        result: dict[str, Any] = {
            **report,
            "status": "online",
            "latencyMs": round((time.perf_counter() - started) * 1000, 1),
            "kernelVersion": browser_version,
            "webdriver": details["webdriver"],
            "headless": (
                False
                if is_ext
                else (provider.headless if provider.mode != "connect" else (True if "HeadlessChrome" in user_agent else None))
            ),
        }
        if is_ext:
            result["extensionConnected"] = True
            ext_client = getattr(provider, "_client", None)
            if ext_client is not None:
                result["targetBrowser"] = ext_client.browser_name
                result["extensionVersion"] = ext_client.extension_version
        if provider.kind == "cloakbrowser":
            active_fp = dict(provider.active_fingerprint or {})
            result["fingerprint"] = {
                **active_fp,
                "detectedPlatform": details.get("platform"),
                "hardwareConcurrency": details.get("hardwareConcurrency"),
                "deviceMemory": details.get("deviceMemory"),
                "languages": details.get("languages"),
                "detectedTimezone": details.get("detectedTimezone"),
                "webglVendor": details.get("webglVendor"),
                "webglRenderer": details.get("webglRenderer"),
                "screen": details.get("screen"),
            }
        return result
    except Exception as exc:
        return {**report, "status": "error", "error": str(exc).splitlines()[0]}
    finally:
        if page is not None:
            with suppress(Exception):
                await page.close()
        with suppress(Exception):
            await provider.close()


_core_create_browser_provider = core_provider_mod.create_browser_provider


def bind_desktop_runtime_hook(
    get_active_profile: Callable[[], dict[str, Any]],
    pool: DesktopBrowserPool,
    data_dir: str | Path | None = None,
    extension_hub: Any = None,
) -> Callable[[], None]:
    prev_provider = core_provider_mod.create_browser_provider
    prev_session = core_session_mod.create_browser_provider

    def create_browser_provider(provider_name: str = "playwright", **kwargs: Any) -> BrowserProvider:
        if provider_name == "playwright":
            return create_provider_from_profile(
                get_active_profile(),
                pool=pool,
                data_dir=data_dir,
                extension_hub=extension_hub,
            )
        return _core_create_browser_provider(provider_name, **kwargs)

    core_provider_mod.create_browser_provider = create_browser_provider
    core_session_mod.create_browser_provider = create_browser_provider

    def _unbind() -> None:
        if core_provider_mod.create_browser_provider is create_browser_provider:
            core_provider_mod.create_browser_provider = prev_provider
        if core_session_mod.create_browser_provider is create_browser_provider:
            core_session_mod.create_browser_provider = prev_session

    return _unbind
