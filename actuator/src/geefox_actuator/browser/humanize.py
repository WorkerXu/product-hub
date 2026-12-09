"""MIT-style open-source humanization engine for mouse, keyboard, scroll, and silent waits.

Zero third-party dependencies — built purely on Python stdlib + Playwright async primitives.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import math
import random
import sys
import time
from typing import Any
from weakref import WeakKeyDictionary

VALID_HUMANIZE_PRESETS: tuple[str, ...] = ("off", "default", "careful")


@dataclass(frozen=True)
class HumanizeProfile:
    """Timing and kinematics parameters for an open-source humanize preset."""

    name: str
    fitts_a: float
    fitts_b: float
    min_move_ms: int
    max_move_ms: int
    min_steps: int
    max_steps: int
    jitter_px: float
    overshoot_prob: float
    overshoot_min_dist: float
    overshoot_max_px: float
    pre_click_pause_ms: tuple[int, int]
    click_hold_ms: tuple[int, int]
    key_mu: float
    key_sigma: float
    space_extra_ms: tuple[int, int]
    punct_extra_ms: tuple[int, int]
    burst_pause_prob: float
    burst_pause_ms: tuple[int, int]
    typo_prob: float
    scroll_pause_ms: tuple[int, int]
    scroll_read_pause_prob: float
    scroll_read_pause_ms: tuple[int, int]


HUMANIZE_PROFILES: dict[str, HumanizeProfile] = {
    "default": HumanizeProfile(
        name="default",
        fitts_a=0.11,
        fitts_b=0.085,
        min_move_ms=110,
        max_move_ms=720,
        min_steps=12,
        max_steps=42,
        jitter_px=1.6,
        overshoot_prob=0.18,
        overshoot_min_dist=220.0,
        overshoot_max_px=16.0,
        pre_click_pause_ms=(22, 68),
        click_hold_ms=(38, 92),
        key_mu=math.log(56.0),
        key_sigma=0.42,
        space_extra_ms=(18, 55),
        punct_extra_ms=(35, 95),
        burst_pause_prob=0.06,
        burst_pause_ms=(130, 320),
        typo_prob=0.025,
        scroll_pause_ms=(18, 52),
        scroll_read_pause_prob=0.14,
        scroll_read_pause_ms=(90, 260),
    ),
    "careful": HumanizeProfile(
        name="careful",
        fitts_a=0.20,
        fitts_b=0.145,
        min_move_ms=190,
        max_move_ms=1250,
        min_steps=18,
        max_steps=64,
        jitter_px=2.3,
        overshoot_prob=0.32,
        overshoot_min_dist=160.0,
        overshoot_max_px=24.0,
        pre_click_pause_ms=(55, 145),
        click_hold_ms=(60, 138),
        key_mu=math.log(92.0),
        key_sigma=0.50,
        space_extra_ms=(35, 105),
        punct_extra_ms=(65, 175),
        burst_pause_prob=0.12,
        burst_pause_ms=(220, 560),
        typo_prob=0.045,
        scroll_pause_ms=(32, 85),
        scroll_read_pause_prob=0.24,
        scroll_read_pause_ms=(160, 440),
    ),
}


_QWERTY_NEIGHBORS: dict[str, str] = {
    "a": "qwsz",
    "b": "vghn",
    "c": "xdfv",
    "d": "erfcxs",
    "e": "wsdr",
    "f": "rtgvcd",
    "g": "tyhbvf",
    "h": "yujnbg",
    "i": "ujko",
    "j": "uikmnh",
    "k": "iolmj",
    "l": "opk",
    "m": "njk",
    "n": "bhjm",
    "o": "iklp",
    "p": "ol",
    "q": "wa",
    "r": "edft",
    "s": "wedxza",
    "t": "rfgy",
    "u": "yhji",
    "v": "cfgb",
    "w": "qase",
    "x": "zsdc",
    "y": "tghu",
    "z": "asx",
}


_PAGE_CURSOR_WEAK: WeakKeyDictionary[Any, tuple[float, float]] = WeakKeyDictionary()
_PAGE_CURSOR_BY_ID: dict[int, tuple[float, float]] = {}
_MAX_ID_CURSORS = 256


def _rng_or_default(rng: random.Random | None) -> random.Random:
    return rng if rng is not None else random.Random()


def normalize_humanize_preset(
    value: Any,
    *,
    default: str = "off",
    allow_inherit: bool = False,
) -> str:
    clean = str(value or "").strip().lower()
    if allow_inherit and clean == "inherit":
        return "inherit"
    if clean in VALID_HUMANIZE_PRESETS:
        return clean
    return default


def resolve_session_humanize_preset(
    session: Any,
    node_override: Any = None,
    *,
    fallback_if_off: str | None = None,
) -> str:
    """Resolve effective humanize preset cleanly from node override -> session -> fingerprint -> extension default."""
    node_val = normalize_humanize_preset(node_override, default="inherit", allow_inherit=True)
    if node_val != "inherit":
        if node_val == "off" and fallback_if_off in ("default", "careful"):
            return str(fallback_if_off)
        return node_val

    if session is not None:
        sess_preset = normalize_humanize_preset(
            getattr(session, "humanize_preset", None), default="inherit", allow_inherit=True
        )
        if sess_preset in VALID_HUMANIZE_PRESETS:
            if sess_preset == "off" and fallback_if_off in ("default", "careful"):
                return str(fallback_if_off)
            return sess_preset

        for fp_source in (
            getattr(session, "active_fingerprint", None),
            getattr(session, "pending_fingerprint_config", None),
            getattr(getattr(session, "provider", None), "fingerprint_config", None),
        ):
            if isinstance(fp_source, dict):
                fp_preset = normalize_humanize_preset(
                    fp_source.get("humanizePreset"), default="inherit", allow_inherit=True
                )
                if fp_preset in ("default", "careful"):
                    return fp_preset

        ext_default = normalize_humanize_preset(
            getattr(session, "default_cloak_humanize_preset", None), default="inherit", allow_inherit=True
        )
        if ext_default in ("default", "careful"):
            return ext_default

    if fallback_if_off in ("default", "careful"):
        return str(fallback_if_off)
    return "off"


def resolve_effective_platform(session: Any = None) -> str:
    if session is not None:
        fp = getattr(session, "active_fingerprint", None)
        if isinstance(fp, dict):
            plat = str(fp.get("platform") or "").strip().lower()
            if plat in ("windows", "macos", "linux"):
                return plat
        pending = getattr(session, "pending_fingerprint_config", None)
        if isinstance(pending, dict):
            plat = str(pending.get("platform") or "").strip().lower()
            if plat in ("windows", "macos", "linux"):
                return plat
    if sys.platform == "darwin":
        return "macos"
    if sys.platform.startswith("linux"):
        return "linux"
    return "windows"


def get_cursor_pos(page: Any, viewport: dict[str, Any] | None = None) -> tuple[float, float]:
    if page is not None:
        try:
            if page in _PAGE_CURSOR_WEAK:
                return _PAGE_CURSOR_WEAK[page]
        except TypeError:
            pass
        pid = id(page)
        if pid in _PAGE_CURSOR_BY_ID:
            return _PAGE_CURSOR_BY_ID[pid]

        vp = viewport
        if vp is None:
            raw_vp = getattr(page, "viewport_size", None)
            if isinstance(raw_vp, dict):
                vp = raw_vp
        if isinstance(vp, dict) and vp.get("width") and vp.get("height"):
            return (float(vp["width"]) * 0.35, float(vp["height"]) * 0.35)
    return (320.0, 220.0)


def set_cursor_pos(page: Any, x: float, y: float) -> None:
    pos = (float(x), float(y))
    if page is None:
        return
    try:
        _PAGE_CURSOR_WEAK[page] = pos
        return
    except TypeError:
        pass
    pid = id(page)
    if pid not in _PAGE_CURSOR_BY_ID and len(_PAGE_CURSOR_BY_ID) >= _MAX_ID_CURSORS:
        oldest = next(iter(_PAGE_CURSOR_BY_ID))
        _PAGE_CURSOR_BY_ID.pop(oldest, None)
    _PAGE_CURSOR_BY_ID[pid] = pos


def _minimum_jerk(t: float) -> float:
    return t * t * t * (10.0 + t * (-15.0 + 6.0 * t))


def _cubic_bezier(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    t: float,
) -> tuple[float, float]:
    mt = 1.0 - t
    mt2 = mt * mt
    t2 = t * t
    a = mt2 * mt
    b = 3.0 * mt2 * t
    c = 3.0 * mt * t2
    d = t2 * t
    x = a * p0[0] + b * p1[0] + c * p2[0] + d * p3[0]
    y = a * p0[1] + b * p1[1] + c * p2[1] + d * p3[1]
    return (x, y)


def compute_fitts_duration(
    distance: float,
    target_width: float,
    profile: HumanizeProfile,
    rng: random.Random | None = None,
) -> float:
    """Compute human movement duration in seconds using Fitts's Law."""
    r = _rng_or_default(rng)
    eff_width = max(8.0, float(target_width or 40.0))
    eff_dist = max(0.0, float(distance))
    if eff_dist <= 1.0:
        return round(r.uniform(0.04, 0.08), 4)
    index_of_difficulty = math.log2(eff_dist / eff_width + 1.0)
    raw_sec = profile.fitts_a + profile.fitts_b * index_of_difficulty
    raw_sec *= r.uniform(0.88, 1.18)
    lo = profile.min_move_ms / 1000.0
    hi = profile.max_move_ms / 1000.0
    return round(max(lo, min(hi, raw_sec)), 4)


def _sample_bezier_segment(
    start: tuple[float, float],
    end: tuple[float, float],
    *,
    steps: int,
    jitter_px: float,
    r: random.Random,
) -> list[tuple[float, float]]:
    sx, sy = float(start[0]), float(start[1])
    ex, ey = float(end[0]), float(end[1])
    dx = ex - sx
    dy = ey - sy
    dist = math.hypot(dx, dy)
    if dist < 1.0 or steps <= 1:
        return [(ex, ey)]

    ux, uy = dx / dist, dy / dist
    px, py = -uy, ux

    bow_sign = 1.0 if r.random() < 0.5 else -1.0
    bow_mag = min(max(dist * r.uniform(0.08, 0.24), 4.0), 110.0)
    t1 = r.uniform(0.22, 0.42)
    t2 = r.uniform(0.58, 0.84)
    c1 = (
        sx + dx * t1 + px * bow_sign * bow_mag * r.uniform(0.6, 1.15),
        sy + dy * t1 + py * bow_sign * bow_mag * r.uniform(0.6, 1.15),
    )
    second_sign = bow_sign if r.random() < 0.72 else -bow_sign
    c2 = (
        sx + dx * t2 + px * second_sign * bow_mag * r.uniform(0.25, 0.75),
        sy + dy * t2 + py * second_sign * bow_mag * r.uniform(0.25, 0.75),
    )

    points: list[tuple[float, float]] = []
    for i in range(1, steps + 1):
        if i == steps:
            points.append((ex, ey))
            break
        u = i / steps
        s = _minimum_jerk(u)
        bx, by = _cubic_bezier((sx, sy), c1, c2, (ex, ey), s)
        if jitter_px > 0:
            envelope = math.sin(math.pi * s)
            bx += r.gauss(0.0, jitter_px * 0.45 * envelope)
            by += r.gauss(0.0, jitter_px * 0.45 * envelope)
        points.append((max(0.0, round(bx, 2)), max(0.0, round(by, 2))))
    return points


def generate_bezier_path(
    start: tuple[float, float],
    end: tuple[float, float],
    *,
    steps: int,
    jitter_px: float = 1.5,
    overshoot: bool = False,
    overshoot_px: float = 0.0,
    rng: random.Random | None = None,
) -> list[tuple[float, float]]:
    """Generate a minimum-jerk cubic Bézier cursor path ending strictly on `end`."""
    r = _rng_or_default(rng)
    ex, ey = float(end[0]), float(end[1])
    sx, sy = float(start[0]), float(start[1])
    steps_n = max(1, int(steps))
    dist = math.hypot(ex - sx, ey - sy)

    if dist < 1.0 or steps_n == 1:
        return [(ex, ey)]

    if overshoot and overshoot_px > 1.0 and dist >= 24.0 and steps_n >= 8:
        ux = (ex - sx) / dist
        uy = (ey - sy) / dist
        px, py = -uy, ux
        lat = r.uniform(-overshoot_px * 0.35, overshoot_px * 0.35)
        over_pt = (
            max(0.0, round(ex + ux * overshoot_px + px * lat, 2)),
            max(0.0, round(ey + uy * overshoot_px + py * lat, 2)),
        )
        primary_steps = max(5, int(round(steps_n * 0.78)))
        settle_steps = max(3, steps_n - primary_steps)
        primary = _sample_bezier_segment((sx, sy), over_pt, steps=primary_steps, jitter_px=jitter_px, r=r)
        settle = _sample_bezier_segment(over_pt, (ex, ey), steps=settle_steps, jitter_px=jitter_px * 0.45, r=r)
        return primary + settle

    return _sample_bezier_segment((sx, sy), (ex, ey), steps=steps_n, jitter_px=jitter_px, r=r)


def sample_key_delays(
    text: str,
    profile: HumanizeProfile,
    *,
    base_delay_ms: int | None = None,
    allow_typos: bool = True,
    rng: random.Random | None = None,
) -> list[dict[str, Any]]:
    """Generate log-normal per-keystroke cadence with optional typo self-correction."""
    r = _rng_or_default(rng)
    if not text:
        return []

    mu = (
        math.log(max(12.0, float(base_delay_ms)))
        if base_delay_ms is not None and base_delay_ms > 0
        else profile.key_mu
    )
    events: list[dict[str, Any]] = []
    n = len(text)

    for idx, ch in enumerate(text):
        delay_ms = math.exp(r.gauss(mu, profile.key_sigma))
        delay_ms = max(14.0, min(680.0, delay_ms))
        if ch == " ":
            delay_ms += r.uniform(*profile.space_extra_ms)
        elif ch in ",.;:!?-_/\\@":
            delay_ms += r.uniform(*profile.punct_extra_ms)
        if idx > 0 and r.random() < profile.burst_pause_prob:
            delay_ms += r.uniform(*profile.burst_pause_ms)

        lower = ch.lower()
        can_typo = (
            allow_typos
            and n >= 4
            and 0 < idx < n - 1
            and lower in _QWERTY_NEIGHBORS
            and r.random() < profile.typo_prob
        )
        if can_typo:
            neighbors = _QWERTY_NEIGHBORS[lower]
            wrong = r.choice(neighbors)
            if ch.isupper():
                wrong = wrong.upper()
            events.append({"op": "char", "char": wrong, "delayMs": round(delay_ms, 1), "isTypo": True})
            fix_pause = round(r.uniform(85.0, 210.0), 1)
            events.append({"op": "backspace", "char": "", "delayMs": fix_pause, "isTypoFix": True})
            retype_delay = round(max(25.0, min(260.0, math.exp(r.gauss(mu, profile.key_sigma * 0.75)))), 1)
            events.append({"op": "char", "char": ch, "delayMs": retype_delay})
        else:
            events.append({"op": "char", "char": ch, "delayMs": round(delay_ms, 1)})

    return events


def plan_scroll_steps(
    delta_x: float,
    delta_y: float,
    platform: str,
    profile: HumanizeProfile,
    rng: random.Random | None = None,
) -> list[dict[str, float]]:
    """Split a target wheel delta into platform-characteristic micro-steps preserving exact total."""
    r = _rng_or_default(rng)
    dx_total = float(delta_x)
    dy_total = float(delta_y)
    mag = math.hypot(dx_total, dy_total)
    if mag < 1e-3:
        return []

    plat = str(platform or "windows").strip().lower()
    if plat == "macos":
        step_range = (32.0, 62.0)
    elif plat == "linux":
        step_range = (80.0, 120.0)
    else:
        step_range = (95.0, 130.0)

    avg_step = (step_range[0] + step_range[1]) * 0.5
    count = max(1, min(36, int(math.ceil(mag / avg_step))))
    if count == 1:
        return [{"dx": dx_total, "dy": dy_total, "pauseMs": round(r.uniform(*profile.scroll_pause_ms), 1)}]

    # Trapezoidal weights ramp acceleration up then coast down naturally
    weights: list[float] = []
    for i in range(count):
        pos = (i + 0.5) / count
        ramp = min(pos * 3.0, (1.0 - pos) * 3.0, 1.0)
        weights.append(max(0.25, ramp) * r.uniform(0.82, 1.18))
    total_w = sum(weights) or 1.0

    steps: list[dict[str, float]] = []
    acc_x = 0.0
    acc_y = 0.0
    for i, w in enumerate(weights):
        if i == count - 1:
            sx = round(dx_total - acc_x, 4)
            sy = round(dy_total - acc_y, 4)
        else:
            frac = w / total_w
            sx = round(dx_total * frac, 2)
            sy = round(dy_total * frac, 2)
            acc_x += sx
            acc_y += sy
        pause = r.uniform(*profile.scroll_pause_ms)
        if i < count - 1 and r.random() < profile.scroll_read_pause_prob:
            pause += r.uniform(*profile.scroll_read_pause_ms)
        steps.append({"dx": sx, "dy": sy, "pauseMs": round(pause, 1)})
    return steps


async def silent_sleep(min_ms: int, max_ms: int, *, rng: random.Random | None = None) -> float:
    """Pure asyncio sleep without invoking any CDP `wait_for_timeout` calls."""
    r = _rng_or_default(rng)
    lo = max(0, int(min_ms))
    hi = max(lo, int(max_ms))
    target_ms = float(lo) if lo == hi else r.uniform(lo, hi)
    t0 = time.perf_counter()
    if target_ms > 0:
        await asyncio.sleep(target_ms / 1000.0)
    return round((time.perf_counter() - t0) * 1000.0, 1)


async def human_move_to(
    page: Any,
    x: float,
    y: float,
    *,
    preset: str = "default",
    target_width: float = 40.0,
    rng: random.Random | None = None,
) -> dict[str, Any]:
    r = _rng_or_default(rng)
    profile = HUMANIZE_PROFILES.get(normalize_humanize_preset(preset, default="default"), HUMANIZE_PROFILES["default"])
    sx, sy = get_cursor_pos(page)
    ex, ey = max(0.0, float(x)), max(0.0, float(y))
    dist = math.hypot(ex - sx, ey - sy)

    duration_s = compute_fitts_duration(dist, target_width, profile, rng=r)
    raw_steps = int(round(duration_s * 55.0))
    steps = max(profile.min_steps, min(profile.max_steps, raw_steps)) if dist >= 4.0 else 1
    do_overshoot = dist >= profile.overshoot_min_dist and r.random() < profile.overshoot_prob
    overshoot_px = r.uniform(6.0, profile.overshoot_max_px) if do_overshoot else 0.0

    path = generate_bezier_path(
        (sx, sy),
        (ex, ey),
        steps=steps,
        jitter_px=profile.jitter_px,
        overshoot=do_overshoot,
        overshoot_px=overshoot_px,
        rng=r,
    )
    step_sleep = duration_s / max(1, len(path))
    for pt_x, pt_y in path:
        await page.mouse.move(pt_x, pt_y)
        if step_sleep > 0.003:
            await asyncio.sleep(step_sleep * r.uniform(0.7, 1.3))
    set_cursor_pos(page, ex, ey)
    return {"x": ex, "y": ey, "distance": round(dist, 1), "steps": len(path), "durationMs": round(duration_s * 1000.0, 1)}


async def human_click_point(
    page: Any,
    x: float,
    y: float,
    *,
    button: str = "left",
    click_count: int = 1,
    modifiers: list[str] | None = None,
    preset: str = "default",
    target_width: float = 40.0,
    rng: random.Random | None = None,
) -> dict[str, Any]:
    r = _rng_or_default(rng)
    profile = HUMANIZE_PROFILES.get(normalize_humanize_preset(preset, default="default"), HUMANIZE_PROFILES["default"])
    move_meta = await human_move_to(page, x, y, preset=profile.name, target_width=target_width, rng=r)

    pre_ms = r.uniform(*profile.pre_click_pause_ms)
    await asyncio.sleep(pre_ms / 1000.0)

    held_mods: list[str] = []
    try:
        for mod in modifiers or []:
            await page.keyboard.down(mod)
            held_mods.append(mod)

        cnt = max(1, int(click_count or 1))
        if cnt > 1:
            await page.mouse.click(float(x), float(y), button=button, click_count=cnt)
        else:
            await page.mouse.down(button=button)
            hold_ms = r.uniform(*profile.click_hold_ms)
            await asyncio.sleep(hold_ms / 1000.0)
            await page.mouse.up(button=button)
    finally:
        for mod in reversed(held_mods):
            try:
                await page.keyboard.up(mod)
            except Exception:
                pass

    return {**move_meta, "button": button, "clickCount": max(1, int(click_count or 1))}


async def human_scroll(
    page: Any,
    delta_x: float,
    delta_y: float,
    *,
    preset: str = "default",
    platform: str = "windows",
    rng: random.Random | None = None,
) -> dict[str, Any]:
    r = _rng_or_default(rng)
    profile = HUMANIZE_PROFILES.get(normalize_humanize_preset(preset, default="default"), HUMANIZE_PROFILES["default"])
    steps = plan_scroll_steps(delta_x, delta_y, platform, profile, rng=r)
    t0 = time.perf_counter()
    for idx, step in enumerate(steps):
        await page.mouse.wheel(step["dx"], step["dy"])
        if idx < len(steps) - 1 and step["pauseMs"] > 0:
            await asyncio.sleep(step["pauseMs"] / 1000.0)
    return {
        "steps": len(steps),
        "deltaX": float(delta_x),
        "deltaY": float(delta_y),
        "platform": platform,
        "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 1),
    }


async def _viewport_size(page: Any) -> tuple[float, float]:
    vp = getattr(page, "viewport_size", None)
    if isinstance(vp, dict) and vp.get("width") and vp.get("height"):
        return float(vp["width"]), float(vp["height"])
    try:
        dims = await page.evaluate("() => ({ w: window.innerWidth || 1280, h: window.innerHeight || 720 })")
        if isinstance(dims, dict) and dims.get("w") and dims.get("h"):
            return float(dims["w"]), float(dims["h"])
    except Exception:
        pass
    return 1280.0, 720.0


async def human_scroll_to_locator(
    page: Any,
    locator: Any,
    *,
    timeout: int = 15000,
    preset: str = "default",
    platform: str = "windows",
    rng: random.Random | None = None,
) -> dict[str, Any]:
    r = _rng_or_default(rng)
    vp_w, vp_h = await _viewport_size(page)
    box: dict[str, Any] | None = None
    try:
        box = await locator.bounding_box(timeout=min(timeout, 5000))
    except Exception:
        box = None

    if isinstance(box, dict) and "y" in box and "height" in box:
        center_y = float(box["y"]) + float(box["height"]) * 0.5
        center_x = float(box["x"]) + float(box.get("width", 0.0)) * 0.5
        dy = center_y - vp_h * 0.42 if (center_y < 40.0 or center_y > vp_h - 40.0) else 0.0
        dx = center_x - vp_w * 0.5 if (center_x < 20.0 or center_x > vp_w - 20.0) else 0.0
        if abs(dx) >= 4.0 or abs(dy) >= 4.0:
            res = await human_scroll(page, dx, dy, preset=preset, platform=platform, rng=r)
            await asyncio.sleep(r.uniform(0.06, 0.16))
            return res
        return {"steps": 0, "deltaX": 0.0, "deltaY": 0.0, "platform": platform, "elapsedMs": 0.0}

    try:
        await locator.scroll_into_view_if_needed(timeout=min(timeout, 5000))
    except Exception:
        pass
    return {"steps": 0, "deltaX": 0.0, "deltaY": 0.0, "platform": platform, "elapsedMs": 0.0}


def _sample_point_in_box(box: dict[str, Any], rng: random.Random) -> tuple[float, float, float]:
    bx = float(box.get("x", 0.0))
    by = float(box.get("y", 0.0))
    bw = max(4.0, float(box.get("width", 40.0)))
    bh = max(4.0, float(box.get("height", 24.0)))
    tx = max(bx + bw * 0.2, min(bx + bw * 0.8, bx + bw * 0.5 + rng.gauss(0.0, bw * 0.12)))
    ty = max(by + bh * 0.2, min(by + bh * 0.8, by + bh * 0.5 + rng.gauss(0.0, bh * 0.12)))
    return (round(tx, 2), round(ty, 2), min(bw, bh))


async def human_click_locator(
    page: Any,
    locator: Any,
    *,
    button: str = "left",
    click_count: int = 1,
    modifiers: list[str] | None = None,
    scroll_into_view: bool = True,
    force: bool = False,
    timeout: int = 15000,
    preset: str = "default",
    platform: str = "windows",
    rng: random.Random | None = None,
) -> dict[str, Any]:
    r = _rng_or_default(rng)
    if scroll_into_view:
        await human_scroll_to_locator(page, locator, timeout=timeout, preset=preset, platform=platform, rng=r)

    box: dict[str, Any] | None = None
    try:
        box = await locator.bounding_box(timeout=min(timeout, 5000))
    except Exception:
        box = None

    if isinstance(box, dict) and box.get("width", 0) > 1 and box.get("height", 0) > 1:
        tx, ty, width = _sample_point_in_box(box, r)
        if not force:
            return await human_click_point(
                page,
                tx,
                ty,
                button=button,
                click_count=click_count,
                modifiers=modifiers,
                preset=preset,
                target_width=width,
                rng=r,
            )
        move_meta = await human_move_to(page, tx, ty, preset=preset, target_width=width, rng=r)
        await locator.click(
            button=button,
            click_count=click_count,
            force=True,
            modifiers=modifiers or None,
            timeout=timeout,
        )
        return {**move_meta, "button": button, "clickCount": max(1, int(click_count or 1)), "forced": True}

    await locator.click(
        button=button,
        click_count=click_count,
        force=force,
        modifiers=modifiers or None,
        timeout=timeout,
    )
    return {"fallback": "locator_click", "button": button, "clickCount": max(1, int(click_count or 1))}


async def human_hover_locator(
    page: Any,
    locator: Any,
    *,
    timeout: int = 15000,
    preset: str = "default",
    platform: str = "windows",
    rng: random.Random | None = None,
) -> dict[str, Any]:
    r = _rng_or_default(rng)
    await human_scroll_to_locator(page, locator, timeout=timeout, preset=preset, platform=platform, rng=r)
    box: dict[str, Any] | None = None
    try:
        box = await locator.bounding_box(timeout=min(timeout, 5000))
    except Exception:
        box = None

    if isinstance(box, dict) and box.get("width", 0) > 1 and box.get("height", 0) > 1:
        tx, ty, width = _sample_point_in_box(box, r)
        move_meta = await human_move_to(page, tx, ty, preset=preset, target_width=width, rng=r)
        await silent_sleep(80, 220, rng=r)
        return move_meta

    await locator.hover(timeout=timeout)
    return {"fallback": "locator_hover"}


async def human_drag_locator(
    page: Any,
    src: Any,
    tgt: Any,
    *,
    timeout: int = 15000,
    preset: str = "default",
    rng: random.Random | None = None,
) -> dict[str, Any]:
    r = _rng_or_default(rng)
    sbox: dict[str, Any] | None = None
    tbox: dict[str, Any] | None = None
    try:
        sbox = await src.bounding_box(timeout=min(timeout, 5000))
        tbox = await tgt.bounding_box(timeout=min(timeout, 5000))
    except Exception:
        sbox = None
        tbox = None

    if (
        isinstance(sbox, dict)
        and isinstance(tbox, dict)
        and sbox.get("width", 0) > 1
        and tbox.get("width", 0) > 1
    ):
        sx, sy, sw = _sample_point_in_box(sbox, r)
        tx, ty, tw = _sample_point_in_box(tbox, r)
        await human_move_to(page, sx, sy, preset=preset, target_width=sw, rng=r)
        await silent_sleep(45, 110, rng=r)
        await page.mouse.down(button="left")
        await silent_sleep(60, 140, rng=r)
        drag_meta = await human_move_to(page, tx, ty, preset=preset, target_width=tw, rng=r)
        await silent_sleep(45, 120, rng=r)
        await page.mouse.up(button="left")
        return {"dragged": True, **drag_meta}

    await src.drag_to(tgt, timeout=timeout)
    return {"dragged": True, "fallback": "locator_drag_to"}


async def human_type_locator(
    page: Any,
    locator: Any,
    text: str,
    *,
    clear_first: bool = True,
    char_delay_ms: int | None = None,
    allow_typos: bool = True,
    press_enter: bool = False,
    timeout: int = 15000,
    preset: str = "default",
    platform: str = "windows",
    rng: random.Random | None = None,
) -> dict[str, Any]:
    r = _rng_or_default(rng)
    profile = HUMANIZE_PROFILES.get(normalize_humanize_preset(preset, default="default"), HUMANIZE_PROFILES["default"])
    t0 = time.perf_counter()

    await human_click_locator(
        page,
        locator,
        scroll_into_view=True,
        timeout=timeout,
        preset=profile.name,
        platform=platform,
        rng=r,
    )
    if clear_first:
        try:
            await locator.clear(timeout=timeout)
        except Exception:
            try:
                await locator.fill("", timeout=timeout)
            except Exception:
                pass

    events = sample_key_delays(
        text,
        profile,
        base_delay_ms=char_delay_ms,
        allow_typos=allow_typos,
        rng=r,
    )
    typo_count = 0
    for ev in events:
        if ev["delayMs"] > 0:
            await asyncio.sleep(ev["delayMs"] / 1000.0)
        op = ev["op"]
        if op == "backspace":
            await page.keyboard.press("Backspace")
        else:
            if ev.get("isTypo"):
                typo_count += 1
            ch = ev["char"]
            if ch == "\n" or ch == "\r":
                await page.keyboard.press("Enter")
            elif ch == "\t":
                await page.keyboard.press("Tab")
            elif ord(ch) < 128:
                await page.keyboard.type(ch)
            else:
                await page.keyboard.insert_text(ch)

    if press_enter:
        await silent_sleep(70, 180, rng=r)
        await page.keyboard.press("Enter")

    return {
        "typedLength": len(text),
        "events": len(events),
        "typos": typo_count,
        "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 1),
    }


async def human_browse_warmup(
    page: Any,
    *,
    duration_ms: int = 2500,
    scroll_rounds: int = 2,
    mouse_wander: bool = True,
    preset: str = "default",
    platform: str = "windows",
    rng: random.Random | None = None,
) -> dict[str, Any]:
    """Perform natural landing pause, Fitts Bézier mouse wanders, and reading scrolls."""
    r = _rng_or_default(rng)
    target_ms = max(250, min(60000, int(duration_ms or 2500)))
    deadline = time.perf_counter() + target_ms / 1000.0
    t0 = time.perf_counter()
    vp_w, vp_h = await _viewport_size(page)

    await silent_sleep(min(280, target_ms // 4), min(680, max(280, target_ms // 2)), rng=r)

    wanders = 0
    scroll_count = 0
    if mouse_wander and time.perf_counter() < deadline:
        moves = 3 if preset == "careful" else 2
        for _ in range(moves):
            if time.perf_counter() >= deadline:
                break
            nx = r.uniform(vp_w * 0.16, vp_w * 0.84)
            ny = r.uniform(vp_h * 0.16, vp_h * 0.78)
            await human_move_to(page, nx, ny, preset=preset, target_width=r.uniform(45.0, 120.0), rng=r)
            wanders += 1
            await silent_sleep(80, 240, rng=r)

    rounds = max(0, min(10, int(scroll_rounds or 0)))
    for i in range(rounds):
        if time.perf_counter() >= deadline:
            break
        dy = r.uniform(180.0, 420.0)
        if i == rounds - 1 and rounds > 1 and r.random() < 0.35:
            dy = -r.uniform(90.0, 190.0)
        await human_scroll(page, 0.0, dy, preset=preset, platform=platform, rng=r)
        scroll_count += 1
        rem_ms = int(max(0.0, (deadline - time.perf_counter()) * 1000.0))
        if rem_ms > 80:
            await silent_sleep(min(180, rem_ms), min(520, rem_ms), rng=r)

    rem_ms = (deadline - time.perf_counter()) * 1000.0
    if rem_ms > 20.0:
        await asyncio.sleep(rem_ms / 1000.0)

    return {
        "wanders": wanders,
        "scrollRounds": scroll_count,
        "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 1),
    }
