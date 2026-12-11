"""CloakBrowser open-source fingerprint configuration, seed persistence, and CLI compiler."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import logging
from pathlib import Path
import random
import sys
from typing import Any

from geefox_actuator.browser.geoip import GeoIpResult

logger = logging.getLogger(__name__)

SEED_MIN = 10000
SEED_MAX = 99999
PROFILE_SEED_FILE = ".cloakbrowser-seed"

# Playwright injects --enable-automation (navigator.webdriver=true) and
# --enable-unsafe-swiftshader (SwiftShader WebGL tell) unless explicitly stripped.
CLOAK_IGNORE_DEFAULT_ARGS: tuple[str, ...] = (
    "--enable-automation",
    "--enable-unsafe-swiftshader",
)

VALID_SEED_MODES = ("random_per_run", "profile_persistent", "fixed")
VALID_PLATFORMS = ("auto", "windows", "macos", "linux")
VALID_GPU_VENDORS = ("auto", "NVIDIA", "Intel", "AMD", "Apple")
VALID_GEOIP_MODES = ("proxy_only", "auto", "off")
VALID_WEBRTC_MODES = ("auto", "custom", "off")
VALID_VIEWPORT_MODES = ("native", "custom")
VALID_HUMANIZE_PRESETS = ("off", "default", "careful")

DEFAULT_RUNTIME_FINGERPRINT_CONFIG: dict[str, Any] = {
    "seedMode": "random_per_run",
    "seed": None,
    "platform": "auto",
    "gpuVendor": "auto",
    "gpuRenderer": "",
    "hardwareConcurrency": None,
    "deviceMemory": None,
    "screenWidth": None,
    "screenHeight": None,
    "noise": True,
    "geoipMode": "proxy_only",
    "webrtcMode": "auto",
    "webrtcIp": "",
    "viewportMode": "native",
    "humanizePreset": "off",
}


def _optional_clamped_int(value: Any, lo: int, hi: int) -> int | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    if parsed <= 0:
        return None
    return max(lo, min(hi, parsed))


def _pick_enum(value: Any, allowed: tuple[str, ...], default: str, *, allow_inherit: bool = False) -> str:
    if allow_inherit and value == "inherit":
        return "inherit"
    text = str(value or "").strip()
    if text in allowed:
        return text
    return default


def normalize_fingerprint_config(
    raw: dict[str, Any] | None, *, allow_inherit: bool = False
) -> dict[str, Any]:
    """Normalize and clamp a fingerprint config dict into canonical shape."""
    src = raw if isinstance(raw, dict) else {}
    default_mode = "inherit" if allow_inherit else DEFAULT_RUNTIME_FINGERPRINT_CONFIG["seedMode"]
    default_platform = "inherit" if allow_inherit else DEFAULT_RUNTIME_FINGERPRINT_CONFIG["platform"]
    default_gpu = "inherit" if allow_inherit else DEFAULT_RUNTIME_FINGERPRINT_CONFIG["gpuVendor"]
    default_geoip = "inherit" if allow_inherit else DEFAULT_RUNTIME_FINGERPRINT_CONFIG["geoipMode"]
    default_webrtc = "inherit" if allow_inherit else DEFAULT_RUNTIME_FINGERPRINT_CONFIG["webrtcMode"]
    default_viewport = "inherit" if allow_inherit else DEFAULT_RUNTIME_FINGERPRINT_CONFIG["viewportMode"]
    default_humanize = "inherit" if allow_inherit else DEFAULT_RUNTIME_FINGERPRINT_CONFIG["humanizePreset"]

    noise_raw = src.get("noise")
    noise: Any
    if allow_inherit and (noise_raw is None or noise_raw == "inherit"):
        noise = "inherit"
    else:
        noise = True if noise_raw is None else bool(noise_raw)

    return {
        "seedMode": _pick_enum(src.get("seedMode"), VALID_SEED_MODES, default_mode, allow_inherit=allow_inherit),
        "seed": _optional_clamped_int(src.get("seed"), SEED_MIN, SEED_MAX),
        "platform": _pick_enum(src.get("platform"), VALID_PLATFORMS, default_platform, allow_inherit=allow_inherit),
        "gpuVendor": _pick_enum(src.get("gpuVendor"), VALID_GPU_VENDORS, default_gpu, allow_inherit=allow_inherit),
        "gpuRenderer": str(src.get("gpuRenderer") or "").strip(),
        "hardwareConcurrency": _optional_clamped_int(src.get("hardwareConcurrency"), 1, 128),
        "deviceMemory": _optional_clamped_int(src.get("deviceMemory"), 1, 128),
        "screenWidth": _optional_clamped_int(src.get("screenWidth"), 320, 7680),
        "screenHeight": _optional_clamped_int(src.get("screenHeight"), 240, 4320),
        "noise": noise,
        "geoipMode": _pick_enum(src.get("geoipMode"), VALID_GEOIP_MODES, default_geoip, allow_inherit=allow_inherit),
        "webrtcMode": _pick_enum(src.get("webrtcMode"), VALID_WEBRTC_MODES, default_webrtc, allow_inherit=allow_inherit),
        "webrtcIp": str(src.get("webrtcIp") or "").strip(),
        "viewportMode": _pick_enum(
            src.get("viewportMode"), VALID_VIEWPORT_MODES, default_viewport, allow_inherit=allow_inherit
        ),
        "humanizePreset": _pick_enum(
            src.get("humanizePreset"), VALID_HUMANIZE_PRESETS, default_humanize, allow_inherit=allow_inherit
        ),
    }


def merge_fingerprint_configs(
    base: dict[str, Any] | None, override: dict[str, Any] | None
) -> dict[str, Any]:
    """Merge runtime baseline fingerprint config with node/task overrides."""
    merged = normalize_fingerprint_config(base, allow_inherit=False)
    if not isinstance(override, dict) or not override:
        return merged

    norm_ov = normalize_fingerprint_config(override, allow_inherit=True)
    for key in (
        "seedMode",
        "platform",
        "gpuVendor",
        "geoipMode",
        "webrtcMode",
        "viewportMode",
        "humanizePreset",
        "noise",
    ):
        val = norm_ov.get(key)
        if val != "inherit" and val is not None:
            merged[key] = val

    for key in ("seed", "hardwareConcurrency", "deviceMemory", "screenWidth", "screenHeight"):
        if norm_ov.get(key) is not None:
            merged[key] = norm_ov[key]
    if norm_ov.get("gpuRenderer"):
        merged["gpuRenderer"] = norm_ov["gpuRenderer"]
    if norm_ov.get("webrtcIp"):
        merged["webrtcIp"] = norm_ov["webrtcIp"]
    return merged


def resolve_platform_value(platform_setting: str) -> str:
    clean = str(platform_setting or "auto").strip().lower()
    if clean in ("windows", "macos", "linux"):
        return clean
    return "macos" if sys.platform == "darwin" else "windows"


def generate_random_seed(exclude: set[int] | None = None) -> int:
    for _ in range(32):
        candidate = random.randint(SEED_MIN, SEED_MAX)
        if not exclude or candidate not in exclude:
            return candidate
    return random.randint(SEED_MIN, SEED_MAX)


def read_profile_seed(directory: Path) -> int | None:
    seed_file = directory / PROFILE_SEED_FILE
    try:
        raw = seed_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw.isdigit():
        return None
    val = int(raw)
    return val if SEED_MIN <= val <= SEED_MAX else None


def _write_profile_seed(directory: Path, seed: int) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    seed_file = directory / PROFILE_SEED_FILE
    tmp = directory / f"{PROFILE_SEED_FILE}.tmp"
    tmp.write_text(f"{seed}\n", encoding="utf-8")
    tmp.replace(seed_file)


def write_profile_seed(directory: Path, seed: int) -> int:
    """Validate and atomically write `.cloakbrowser-seed` inside a profile directory."""
    if isinstance(seed, bool) or not isinstance(seed, int) or not (SEED_MIN <= seed <= SEED_MAX):
        raise ValueError(f"指纹种子必须是 {SEED_MIN} 到 {SEED_MAX} 之间的整数。")
    _write_profile_seed(directory, seed)
    return seed


def read_or_create_profile_seed(directory: Path) -> int:
    existing = read_profile_seed(directory)
    if existing is not None:
        return existing
    seed = generate_random_seed()
    _write_profile_seed(directory, seed)
    return seed


def reset_profile_seed(directory: Path, *, seed: int | None = None) -> int:
    if seed is not None:
        return write_profile_seed(directory, seed)
    previous = read_profile_seed(directory)
    exclude = {previous} if previous is not None else None
    new_seed = generate_random_seed(exclude=exclude)
    _write_profile_seed(directory, new_seed)
    return new_seed


@dataclass
class ResolvedFingerprint:
    seed: int
    seed_mode: str
    platform: str
    gpu_vendor: str | None
    hardware_concurrency: int | None
    device_memory: int | None
    screen_width: int | None
    screen_height: int | None
    noise: bool
    timezone: str | None
    locale: str | None
    webrtc_ip: str | None
    exit_ip: str | None
    country_code: str | None
    geoip_mode: str
    geoip_source: str
    viewport_mode: str
    humanize_preset: str
    ephemeral: bool
    profile_name: str | None = None
    gpu_renderer: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "seed": self.seed,
            "seedMode": self.seed_mode,
            "platform": self.platform,
            "gpuVendor": self.gpu_vendor or "auto",
            "gpuRenderer": self.gpu_renderer or "",
            "hardwareConcurrency": self.hardware_concurrency,
            "deviceMemory": self.device_memory,
            "screenWidth": self.screen_width,
            "screenHeight": self.screen_height,
            "noise": self.noise,
            "timezone": self.timezone,
            "locale": self.locale,
            "webrtcIp": self.webrtc_ip,
            "exitIp": self.exit_ip,
            "countryCode": self.country_code,
            "geoipMode": self.geoip_mode,
            "geoipSource": self.geoip_source,
            "viewportMode": self.viewport_mode,
            "humanizePreset": self.humanize_preset,
            "ephemeral": self.ephemeral,
            "profileName": self.profile_name,
        }


def build_cloakbrowser_launch_plan(
    *,
    config: dict[str, Any] | None,
    headless: bool,
    base_context_kwargs: dict[str, Any] | None = None,
    geoip: GeoIpResult | None = None,
    persistent_dir: Path | None = None,
    ephemeral: bool = True,
    profile_name: str | None = None,
    extra_args: list[str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], ResolvedFingerprint]:
    """Compile CloakBrowser C++ CLI launch args and sanitize Playwright context options."""
    cfg = normalize_fingerprint_config(config, allow_inherit=False)
    seed_mode = cfg["seedMode"]

    if seed_mode == "fixed" and cfg["seed"] is not None:
        seed = int(cfg["seed"])
    elif seed_mode == "profile_persistent" and persistent_dir is not None:
        seed = read_or_create_profile_seed(persistent_dir)
    else:
        seed = generate_random_seed()

    platform_val = resolve_platform_value(cfg["platform"])
    gpu_vendor = cfg["gpuVendor"] if cfg["gpuVendor"] in VALID_GPU_VENDORS and cfg["gpuVendor"] != "auto" else None
    gpu_renderer = str(cfg.get("gpuRenderer") or "").strip() or None
    hw_conc = cfg["hardwareConcurrency"]
    dev_mem = cfg["deviceMemory"]
    scr_w = cfg["screenWidth"]
    scr_h = cfg["screenHeight"]
    noise_enabled = bool(cfg["noise"])
    geoip_mode = cfg["geoipMode"]
    webrtc_mode = cfg["webrtcMode"]
    viewport_mode = cfg["viewportMode"]
    humanize_preset = cfg["humanizePreset"]

    ctx = dict(base_context_kwargs or {})
    explicit_tz = str(ctx.pop("timezone_id", "") or "").strip() or None
    explicit_locale = str(ctx.pop("locale", "") or "").strip() or None

    geo_tz = geoip.timezone if (geoip is not None and geoip.timezone) else None
    geo_locale = geoip.locale if (geoip is not None and geoip.locale) else None
    geo_exit_ip = geoip.exit_ip if (geoip is not None and geoip.exit_ip) else None
    geo_cc = geoip.country_code if (geoip is not None and geoip.country_code) else None
    geo_source = geoip.source if geoip is not None else "none"

    final_tz = explicit_tz or (geo_tz if geoip_mode != "off" else None)
    final_locale = explicit_locale or (geo_locale if geoip_mode != "off" else None)

    if webrtc_mode == "custom":
        final_webrtc_ip = cfg["webrtcIp"] or None
    elif webrtc_mode == "auto":
        final_webrtc_ip = geo_exit_ip
    else:
        final_webrtc_ip = None

    args: list[str] = ["--no-sandbox"]
    if not headless or sys.platform == "win32":
        args.append("--ignore-gpu-blocklist")

    args.append(f"--fingerprint={seed}")
    args.append(f"--fingerprint-platform={platform_val}")

    if gpu_vendor:
        args.append(f"--fingerprint-gpu-vendor={gpu_vendor}")
    if gpu_renderer:
        args.append(f"--fingerprint-gpu-renderer={gpu_renderer}")
    if hw_conc is not None:
        args.append(f"--fingerprint-hardware-concurrency={hw_conc}")
    if dev_mem is not None:
        args.append(f"--fingerprint-device-memory={dev_mem}")
    if scr_w is not None:
        args.append(f"--fingerprint-screen-width={scr_w}")
    if scr_h is not None:
        args.append(f"--fingerprint-screen-height={scr_h}")
    if not noise_enabled:
        args.append("--fingerprint-noise=false")

    if final_tz:
        args.append(f"--fingerprint-timezone={final_tz}")
    if final_locale:
        args.append(f"--lang={final_locale}")
        args.append(f"--fingerprint-locale={final_locale}")
    if final_webrtc_ip:
        args.append(f"--fingerprint-webrtc-ip={final_webrtc_ip}")

    if viewport_mode == "native":
        ctx.pop("viewport", None)
        ctx["no_viewport"] = True
        if not headless:
            args.append("--start-maximized")
    else:
        ctx.pop("no_viewport", None)

    if extra_args:
        for arg in extra_args:
            s = str(arg or "").strip()
            if s and s not in args:
                args.append(s)

    launch_options: dict[str, Any] = {
        "args": args,
        "ignore_default_args": list(CLOAK_IGNORE_DEFAULT_ARGS),
    }

    resolved = ResolvedFingerprint(
        seed=seed,
        seed_mode=seed_mode,
        platform=platform_val,
        gpu_vendor=gpu_vendor,
        gpu_renderer=gpu_renderer,
        hardware_concurrency=hw_conc,
        device_memory=dev_mem,
        screen_width=scr_w,
        screen_height=scr_h,
        noise=noise_enabled,
        timezone=final_tz,
        locale=final_locale,
        webrtc_ip=final_webrtc_ip,
        exit_ip=geo_exit_ip,
        country_code=geo_cc,
        geoip_mode=geoip_mode,
        geoip_source=geo_source,
        viewport_mode=viewport_mode,
        humanize_preset=humanize_preset,
        ephemeral=ephemeral,
        profile_name=profile_name,
    )
    return launch_options, ctx, resolved
