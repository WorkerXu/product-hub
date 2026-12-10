"""Pure-Python schedule engine and background dispatcher for GeeFox Desktop."""

from __future__ import annotations

import asyncio
import calendar
from datetime import date, datetime, time, timedelta, timezone, tzinfo
import logging
import random
import re
import threading
import time as _py_time
from typing import Any
import uuid
from zoneinfo import ZoneInfo

from backend.code_flow_schema import (
    is_code_flow_workflow,
    is_managed_browser_code_flow,
    validate_code_flow_inputs,
)
from backend.runtime_providers import DesktopBrowserPool, create_provider_from_profile
from backend.store import DesktopStore
from backend.task_queue import DesktopTaskQueue
from geefox_actuator.engine.compiler import workflow_requires_browser
from geefox_actuator.models.events import utc_now_iso
from geefox_actuator.models.ir import GFlowWorkflow
from geefox_actuator.node_packages import validate_output

log = logging.getLogger(__name__)

VALID_MODES = ("once", "interval", "window_interval", "cron")
VALID_OVERLAP_POLICIES = ("skip", "queue")
VALID_MISFIRE_POLICIES = ("skip", "run_once_if_within", "ask")
SLEEP_WAKE_LATENESS_THRESHOLD_SEC = 60.0
CATCHUP_STAGGER_SEC = 5.0

_MONTH_ALIASES = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_DOW_ALIASES = {
    "sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6,
}
_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_WEEKDAY_CN = {1: "周一", 2: "周二", 3: "周三", 4: "周四", 5: "周五", 6: "周六", 7: "周日"}


def _resolve_tz(tz_name: str | None = None) -> tzinfo:
    if tz_name and tz_name.strip() and tz_name.strip().lower() != "local":
        try:
            return ZoneInfo(tz_name.strip())
        except Exception:
            pass
    return datetime.now().astimezone().tzinfo or timezone.utc


def _to_utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_dt(value: Any, tz: tzinfo) -> datetime:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise ValueError("时间不能为空。")
        normalized = raw.replace("Z", "+00:00")
        dt = None
        try:
            dt = datetime.fromisoformat(normalized)
        except ValueError:
            for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M", "%Y-%m-%d"):
                try:
                    dt = datetime.strptime(raw, fmt)
                    break
                except ValueError:
                    continue
        if dt is None:
            raise ValueError(f"无法解析时间格式：{raw}")
    else:
        raise ValueError("时间格式无效。")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(timezone.utc)


def _parse_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        raise ValueError("日期格式无效。")
    raw = value.strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError as exc:
        raise ValueError(f"日期格式无效：{raw}（应为 YYYY-MM-DD）") from exc


def _parse_hhmm(value: Any, label: str = "时间") -> tuple[int, int]:
    if not isinstance(value, str):
        raise ValueError(f"{label}格式无效（应为 HH:MM）。")
    raw = value.strip()
    if len(raw) == 8 and raw.endswith(":00") and _HHMM_RE.match(raw[:5]):
        raw = raw[:5]
    if not _HHMM_RE.match(raw):
        raise ValueError(f"{label}格式无效：{raw}（应为 HH:MM，例如 09:00）。")
    h, m = raw.split(":")
    return int(h), int(m)


def _parse_cron_field(
    token: str,
    minimum: int,
    maximum: int,
    *,
    aliases: dict[str, int] | None = None,
    wrap_seven: bool = False,
    field_label: str = "字段",
) -> tuple[frozenset[int], bool]:
    raw = token.strip().lower()
    if not raw:
        raise ValueError(f"Cron {field_label}不能为空。")
    if raw == "*":
        base = set(range(minimum, maximum + 1))
        if wrap_seven:
            base.discard(7)
            base.add(0)
        return frozenset(base), True

    def parse_atom(part: str) -> int:
        if aliases and part in aliases:
            return aliases[part]
        if not re.fullmatch(r"\d+", part):
            raise ValueError(f"Cron {field_label}包含无效标记：{part}")
        val = int(part)
        if val < minimum or val > maximum:
            raise ValueError(f"Cron {field_label}数值超出范围（{minimum}–{maximum}）：{val}")
        return val

    result: set[int] = set()
    for segment in raw.split(","):
        seg = segment.strip()
        if not seg:
            raise ValueError(f"Cron {field_label}语法无效：{token}")
        if "/" in seg:
            pieces = seg.split("/")
            if len(pieces) != 2 or not re.fullmatch(r"\d+", pieces[1]):
                raise ValueError(f"Cron {field_label}步长无效：{seg}")
            range_part, step_str = pieces
            step = int(step_str)
            if step <= 0:
                raise ValueError(f"Cron {field_label}步长必须大于 0。")
        else:
            range_part = seg
            step = 1

        if range_part == "*":
            start, end = minimum, maximum
        elif "-" in range_part:
            bounds = range_part.split("-")
            if len(bounds) != 2:
                raise ValueError(f"Cron {field_label}区间无效：{seg}")
            start = parse_atom(bounds[0])
            end = parse_atom(bounds[1])
            if end < start:
                raise ValueError(f"Cron {field_label}区间起止倒置：{seg}")
        else:
            val = parse_atom(range_part)
            start = val
            end = maximum if "/" in seg else val

        for v in range(start, end + 1, step):
            result.add(0 if (wrap_seven and v == 7) else v)

    if not result:
        raise ValueError(f"Cron {field_label}未匹配任何有效值。")
    return frozenset(result), False


class _SingleCronSchedule:
    """Single standard 5-field Unix Cron expression."""

    def __init__(self, expression: str) -> None:
        raw = " ".join(str(expression or "").strip().split())
        parts = raw.split(" ") if raw else []
        if len(parts) != 5:
            raise ValueError(
                "Cron 表达式必须包含 5 个空格分隔字段（分 时 日 月 周）；如需多分支时间点，可用分号分隔多条标准 5 段 Cron（如 '30 9 * * 1-5; 0 15 * * 1-5'）。"
            )
        self.expression = raw
        self.minutes, self.min_wild = _parse_cron_field(parts[0], 0, 59, field_label="分钟")
        self.hours, self.hour_wild = _parse_cron_field(parts[1], 0, 23, field_label="小时")
        self.doms, self.dom_wild = _parse_cron_field(parts[2], 1, 31, field_label="日期")
        self.months, self.month_wild = _parse_cron_field(parts[3], 1, 12, aliases=_MONTH_ALIASES, field_label="月份")
        self.dows, self.dow_wild = _parse_cron_field(parts[4], 0, 7, aliases=_DOW_ALIASES, wrap_seven=True, field_label="星期")
        self.sorted_minutes = sorted(self.minutes)
        self.sorted_hours = sorted(self.hours)
        # Ensure at least one calendar day is reachable in some year.
        has_valid_month_day = False
        for m in self.months:
            max_day = 29 if m == 2 else (30 if m in (4, 6, 9, 11) else 31)
            if not self.dow_wild or any(d <= max_day for d in self.doms):
                has_valid_month_day = True
                break
        if not has_valid_month_day:
            raise ValueError("Cron 表达式中的月份与日期组合永远无法匹配（例如 2 月 31 日）。")

    def matches_day(self, d: date) -> bool:
        cron_dow = (d.weekday() + 1) % 7  # Sun=0, Mon=1, ..., Sat=6
        dom_match = d.day in self.doms
        dow_match = cron_dow in self.dows
        if not self.dom_wild and not self.dow_wild:
            return dom_match or dow_match
        return dom_match and dow_match

    def next_after(
        self,
        after_local: datetime,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> datetime | None:
        tz = after_local.tzinfo or timezone.utc
        cur = after_local.replace(second=0, microsecond=0) + timedelta(minutes=1)
        if start_date is not None and cur.date() < start_date:
            cur = datetime.combine(start_date, time(0, 0), tzinfo=tz)

        max_date = after_local.date() + timedelta(days=366 * 5)
        if end_date is not None and end_date < max_date:
            max_date = end_date

        while cur.date() <= max_date:
            if cur.month not in self.months:
                next_months = [m for m in sorted(self.months) if m > cur.month]
                if next_months:
                    cur = datetime(cur.year, next_months[0], 1, 0, 0, tzinfo=tz)
                else:
                    cur = datetime(cur.year + 1, min(self.months), 1, 0, 0, tzinfo=tz)
                continue

            if not self.matches_day(cur.date()):
                next_day = cur.date() + timedelta(days=1)
                cur = datetime.combine(next_day, time(0, 0), tzinfo=tz)
                continue

            if cur.hour not in self.hours:
                next_hours = [h for h in self.sorted_hours if h > cur.hour]
                if next_hours:
                    cur = cur.replace(hour=next_hours[0], minute=self.sorted_minutes[0])
                else:
                    cur = datetime.combine(cur.date() + timedelta(days=1), time(0, 0), tzinfo=tz)
                continue

            if cur.minute not in self.minutes:
                next_mins = [m for m in self.sorted_minutes if m > cur.minute]
                if next_mins:
                    cur = cur.replace(minute=next_mins[0])
                else:
                    next_hours = [h for h in self.sorted_hours if h > cur.hour]
                    if next_hours:
                        cur = cur.replace(hour=next_hours[0], minute=self.sorted_minutes[0])
                    else:
                        cur = datetime.combine(cur.date() + timedelta(days=1), time(0, 0), tzinfo=tz)
                continue

            return cur.astimezone(timezone.utc)

        return None

    def prev_at_or_before(
        self,
        at_local: datetime,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> datetime | None:
        tz = at_local.tzinfo or timezone.utc
        cur = at_local.replace(second=0, microsecond=0)
        if end_date is not None and cur.date() > end_date:
            cur = datetime.combine(end_date, time(23, 59), tzinfo=tz)

        min_date = at_local.date() - timedelta(days=366 * 5)
        if start_date is not None and start_date > min_date:
            min_date = start_date

        while cur.date() >= min_date:
            if cur.month not in self.months:
                prev_months = [m for m in sorted(self.months) if m < cur.month]
                if prev_months:
                    m = prev_months[-1]
                    last_day = calendar.monthrange(cur.year, m)[1]
                    cur = datetime(cur.year, m, last_day, 23, 59, tzinfo=tz)
                else:
                    m = max(self.months)
                    y = cur.year - 1
                    last_day = calendar.monthrange(y, m)[1]
                    cur = datetime(y, m, last_day, 23, 59, tzinfo=tz)
                continue

            if not self.matches_day(cur.date()):
                prev_day = cur.date() - timedelta(days=1)
                cur = datetime.combine(prev_day, time(23, 59), tzinfo=tz)
                continue

            if cur.hour not in self.hours:
                prev_hours = [h for h in self.sorted_hours if h < cur.hour]
                if prev_hours:
                    cur = cur.replace(hour=prev_hours[-1], minute=self.sorted_minutes[-1])
                else:
                    prev_day = cur.date() - timedelta(days=1)
                    cur = datetime.combine(prev_day, time(23, 59), tzinfo=tz)
                continue

            if cur.minute not in self.minutes:
                prev_mins = [m for m in self.sorted_minutes if m < cur.minute]
                if prev_mins:
                    cur = cur.replace(minute=prev_mins[-1])
                else:
                    prev_hours = [h for h in self.sorted_hours if h < cur.hour]
                    if prev_hours:
                        cur = cur.replace(hour=prev_hours[-1], minute=self.sorted_minutes[-1])
                    else:
                        prev_day = cur.date() - timedelta(days=1)
                        cur = datetime.combine(prev_day, time(23, 59), tzinfo=tz)
                continue

            return cur.astimezone(timezone.utc)

        return None


class CronSchedule:
    """Standard 5-field Unix Cron parser supporting single or ';'-separated multi-branch expressions."""

    def __init__(self, expression: str) -> None:
        raw_text = str(expression or "").strip()
        raw_branches = [seg.strip() for seg in re.split(r"[;\n]+", raw_text) if seg.strip()]
        if not raw_branches:
            raise ValueError("Cron 表达式不能为空，须包含 5 个空格分隔字段（分 时 日 月 周）。")
        if len(raw_branches) > 12:
            raise ValueError("多分支 Cron 表达式最多支持 12 条分支。")
        self.branches = [_SingleCronSchedule(seg) for seg in raw_branches]
        self.expression = "; ".join(b.expression for b in self.branches)
        # Preserve single-branch attributes for callers inspecting CronSchedule directly.
        first = self.branches[0]
        self.minutes = first.minutes
        self.min_wild = first.min_wild
        self.hours = first.hours
        self.hour_wild = first.hour_wild
        self.doms = first.doms
        self.dom_wild = first.dom_wild
        self.months = first.months
        self.month_wild = first.month_wild
        self.dows = first.dows
        self.dow_wild = first.dow_wild
        self.sorted_minutes = first.sorted_minutes
        self.sorted_hours = first.sorted_hours

    def matches_day(self, d: date) -> bool:
        return any(b.matches_day(d) for b in self.branches)

    def next_after(
        self,
        after_local: datetime,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> datetime | None:
        candidates = [
            dt
            for b in self.branches
            if (dt := b.next_after(after_local, start_date=start_date, end_date=end_date)) is not None
        ]
        return min(candidates) if candidates else None

    def prev_at_or_before(
        self,
        at_local: datetime,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> datetime | None:
        candidates = [
            dt
            for b in self.branches
            if (dt := b.prev_at_or_before(at_local, start_date=start_date, end_date=end_date)) is not None
        ]
        return max(candidates) if candidates else None


def _clean_jitter(value: Any) -> int:
    if value is None or value == "":
        return 0
    try:
        jitter = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("随机偏移（防风控 Jitter）必须为 0–3600 的整数秒。") from exc
    if jitter < 0 or jitter > 3600:
        raise ValueError("随机偏移（防风控 Jitter）范围应为 0–3600 秒。")
    return jitter


def normalize_schedule_config(mode: str, config: dict[str, Any] | None, timezone_name: str = "local") -> dict[str, Any]:
    """Validate and normalize mode-specific schedule config."""
    if mode not in VALID_MODES:
        raise ValueError(f"不支持的定时模式：{mode}")
    raw = dict(config or {})
    tz = _resolve_tz(timezone_name)

    if mode == "once":
        run_at_raw = raw.get("runAt")
        if not run_at_raw:
            raise ValueError("单次定时模式必须设置触发时间。")
        run_at_dt = _parse_dt(run_at_raw, tz)
        return {"runAt": _to_utc_iso(run_at_dt)}

    if mode == "interval":
        try:
            every = int(raw.get("every"))
        except (TypeError, ValueError) as exc:
            raise ValueError("固定间隔数值必须为大于 0 的整数。") from exc
        if every < 1:
            raise ValueError("固定间隔数值必须大于等于 1。")
        unit = str(raw.get("unit") or "minutes")
        if unit not in ("minutes", "hours", "days"):
            raise ValueError("固定间隔单位仅支持 minutes、hours 或 days。")
        start_at = _to_utc_iso(_parse_dt(raw["startAt"], tz)) if raw.get("startAt") else None
        end_at = _to_utc_iso(_parse_dt(raw["endAt"], tz)) if raw.get("endAt") else None
        if start_at and end_at and end_at <= start_at:
            raise ValueError("固定间隔的结束时间必须晚于开始时间。")
        jitter = _clean_jitter(raw.get("jitterSec"))
        out: dict[str, Any] = {"every": every, "unit": unit, "jitterSec": jitter}
        if start_at:
            out["startAt"] = start_at
        if end_at:
            out["endAt"] = end_at
        return out

    if mode == "window_interval":
        try:
            every = int(raw.get("every"))
        except (TypeError, ValueError) as exc:
            raise ValueError("窗口内执行间隔必须为大于 0 的整数。") from exc
        if every < 1:
            raise ValueError("窗口内执行间隔必须大于等于 1。")
        unit = str(raw.get("unit") or "minutes")
        if unit not in ("minutes", "hours"):
            raise ValueError("时段窗口循环的间隔单位仅支持 minutes 或 hours。")
        raw_windows = raw.get("timeWindows")
        if not isinstance(raw_windows, list) or not raw_windows:
            raise ValueError("请至少配置一个每日执行时间段。")
        windows: list[dict[str, str]] = []
        for idx, item in enumerate(raw_windows, 1):
            if not isinstance(item, dict):
                raise ValueError(f"第 {idx} 个执行时间段格式无效。")
            sh, sm = _parse_hhmm(item.get("start"), f"第 {idx} 个时间段的开始时间")
            eh, em = _parse_hhmm(item.get("end"), f"第 {idx} 个时间段的结束时间")
            if (eh, em) < (sh, sm):
                raise ValueError(f"第 {idx} 个时间段的结束时间不能早于开始时间。")
            windows.append({"start": f"{sh:02d}:{sm:02d}", "end": f"{eh:02d}:{em:02d}"})
        windows.sort(key=lambda w: (w["start"], w["end"]))

        raw_weekdays = raw.get("weekdays")
        if raw_weekdays is None or raw_weekdays == []:
            weekdays = [1, 2, 3, 4, 5, 6, 7]
        else:
            if not isinstance(raw_weekdays, list):
                raise ValueError("星期配置格式无效。")
            cleaned: set[int] = set()
            for day in raw_weekdays:
                if isinstance(day, str) and day.strip().lower() in _DOW_ALIASES:
                    d_int = _DOW_ALIASES[day.strip().lower()]
                else:
                    try:
                        d_int = int(day)
                    except (TypeError, ValueError) as exc:
                        raise ValueError("星期数值必须为 1–7。") from exc
                if d_int == 0:
                    d_int = 7
                if d_int < 1 or d_int > 7:
                    raise ValueError("星期数值必须为 1–7（1 代表周一，7 代表周日）。")
                cleaned.add(d_int)
            weekdays = sorted(cleaned)

        start_d = _parse_date(raw.get("startDate"))
        end_d = _parse_date(raw.get("endDate"))
        if start_d and end_d and end_d < start_d:
            raise ValueError("生效结束日期不能早于开始日期。")
        jitter = _clean_jitter(raw.get("jitterSec"))
        out = {
            "every": every,
            "unit": unit,
            "timeWindows": windows,
            "weekdays": weekdays,
            "jitterSec": jitter,
        }
        if start_d:
            out["startDate"] = start_d.isoformat()
        if end_d:
            out["endDate"] = end_d.isoformat()
        return out

    # cron
    expr = str(raw.get("expression") or "").strip()
    cron = CronSchedule(expr)
    start_d = _parse_date(raw.get("startDate"))
    end_d = _parse_date(raw.get("endDate"))
    if start_d and end_d and end_d < start_d:
        raise ValueError("生效结束日期不能早于开始日期。")
    jitter = _clean_jitter(raw.get("jitterSec"))
    out = {"expression": cron.expression, "jitterSec": jitter}
    if start_d:
        out["startDate"] = start_d.isoformat()
    if end_d:
        out["endDate"] = end_d.isoformat()
    return out


def _describe_cron(expr: str) -> str:
    branches = [seg.strip() for seg in re.split(r"[;\n]+", str(expr or "").strip()) if seg.strip()]
    if len(branches) > 1:
        head = _describe_cron(branches[0])
        return f"{head} 等 {len(branches)} 段定时"
    parts = expr.split()
    if len(parts) != 5:
        return f"Cron {expr}"
    m, h, dom, mon, dow = parts
    if m.startswith("*/") and h == "*" and dom == "*" and mon == "*" and dow == "*":
        step = m[2:]
        if step.isdigit():
            return f"每 {step} 分钟"
    if h.startswith("*/") and m.isdigit() and dom == "*" and mon == "*" and dow == "*":
        step = h[2:]
        if step.isdigit():
            return f"每 {step} 小时（:{int(m):02d}）"
    if m.isdigit() and h.isdigit() and mon == "*":
        hhmm = f"{int(h):02d}:{int(m):02d}"
        if dom == "*" and dow == "*":
            return f"每天 {hhmm}"
        if dom == "*" and dow == "1-5":
            return f"工作日 {hhmm}"
        if dom == "*" and dow in ("0,6", "6,0", "6,7", "6-7"):
            return f"周末 {hhmm}"
        if dom == "*" and dow.isdigit():
            day_num = 7 if int(dow) == 0 else int(dow)
            if day_num in _WEEKDAY_CN:
                return f"每{_WEEKDAY_CN[day_num]} {hhmm}"
        if dom.isdigit() and dow == "*":
            return f"每月 {int(dom)} 日 {hhmm}"
    if m.isdigit() and h == "*" and dom == "*" and mon == "*" and dow == "*":
        return f"每小时第 {int(m):02d} 分"
    return f"Cron ({expr})"


def _format_weekdays(weekdays: list[int]) -> str:
    if weekdays == [1, 2, 3, 4, 5, 6, 7]:
        return "每天"
    if weekdays == [1, 2, 3, 4, 5]:
        return "工作日"
    if weekdays == [6, 7]:
        return "周末"
    return "、".join(_WEEKDAY_CN[d] for d in weekdays if d in _WEEKDAY_CN)


def describe_schedule(mode: str, config: dict[str, Any], *, timezone_name: str = "local") -> str:
    """Return a concise human-readable Chinese description of the schedule."""
    tz = _resolve_tz(timezone_name)
    if mode == "once":
        try:
            dt = _parse_dt(config["runAt"], tz).astimezone(tz)
            return f"单次 · {dt.strftime('%Y-%m-%d %H:%M')}"
        except Exception:
            return "单次定时"

    if mode == "interval":
        every = int(config.get("every") or 1)
        unit = str(config.get("unit") or "minutes")
        unit_cn = {"minutes": "分钟", "hours": "小时", "days": "天"}.get(unit, unit)
        base = f"每 {every} {unit_cn}"
        if config.get("startDate") or config.get("endDate"):
            return base
        return base

    if mode == "window_interval":
        every = int(config.get("every") or 1)
        unit = str(config.get("unit") or "minutes")
        unit_cn = "分钟" if unit == "minutes" else "小时"
        weekdays = list(config.get("weekdays") or [1, 2, 3, 4, 5, 6, 7])
        day_label = _format_weekdays(weekdays)
        wins = config.get("timeWindows") or []
        win_label = " / ".join(f"{w['start']}–{w['end']}" for w in wins[:2])
        if len(wins) > 2:
            win_label += f" 等{len(wins)}段"
        return f"{day_label} {win_label} · 每 {every} {unit_cn}".strip()

    if mode == "cron":
        desc = _describe_cron(str(config.get("expression") or ""))
        if config.get("startDate") or config.get("endDate"):
            s = config.get("startDate") or "今"
            e = config.get("endDate") or "长期"
            return f"{desc}（{s} ~ {e}）"
        return desc

    return mode


def _interval_step(every: int, unit: str) -> timedelta:
    if unit == "minutes":
        return timedelta(minutes=every)
    if unit == "hours":
        return timedelta(hours=every)
    return timedelta(days=every)


def compute_next_run(
    mode: str,
    config: dict[str, Any],
    *,
    after: datetime | None = None,
    timezone_name: str = "local",
    anchor: datetime | None = None,
    apply_jitter: bool = False,
) -> datetime | None:
    """Compute the next UTC trigger datetime strictly after `after`."""
    tz = _resolve_tz(timezone_name)
    ref_utc = (after or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    cfg = normalize_schedule_config(mode, config, timezone_name=timezone_name)

    if mode == "once":
        run_at = _parse_dt(cfg["runAt"], tz).replace(microsecond=0)
        return run_at if run_at > ref_utc else None

    jitter_sec = int(cfg.get("jitterSec") or 0) if apply_jitter else 0

    if mode == "interval":
        step = _interval_step(int(cfg["every"]), str(cfg["unit"]))
        start_dt = _parse_dt(cfg["startAt"], tz).replace(microsecond=0) if cfg.get("startAt") else None
        end_dt = _parse_dt(cfg["endAt"], tz).replace(microsecond=0) if cfg.get("endAt") else None
        anchor_utc = anchor.astimezone(timezone.utc).replace(microsecond=0) if anchor else ref_utc
        base_dt = start_dt or anchor_utc

        if start_dt and start_dt > ref_utc:
            candidate = start_dt
        else:
            step_seconds = step.total_seconds()
            elapsed = (ref_utc - base_dt).total_seconds()
            k = int(elapsed // step_seconds) + 1 if elapsed >= 0 else 0
            candidate = base_dt + k * step
            while candidate <= ref_utc:
                candidate += step

        if end_dt and candidate > end_dt:
            return None
        if jitter_sec > 0:
            max_j = jitter_sec
            if end_dt is not None:
                max_j = min(max_j, max(0, int((end_dt - candidate).total_seconds())))
            if max_j > 0:
                candidate += timedelta(seconds=random.randint(0, max_j))
        return candidate

    if mode == "window_interval":
        ref_local = ref_utc.astimezone(tz)
        step = _interval_step(int(cfg["every"]), str(cfg["unit"]))
        start_d = _parse_date(cfg.get("startDate"))
        end_d = _parse_date(cfg.get("endDate"))
        weekdays = set(int(d) for d in cfg["weekdays"])
        windows = cfg["timeWindows"]

        scan_day = ref_local.date()
        if start_d and start_d > scan_day:
            scan_day = start_d
        max_day = ref_local.date() + timedelta(days=366 * 4)
        if end_d and end_d < max_day:
            max_day = end_d

        while scan_day <= max_day:
            if scan_day.isoweekday() in weekdays:
                day_points: list[datetime] = []
                for w in windows:
                    sh, sm = _parse_hhmm(w["start"])
                    eh, em = _parse_hhmm(w["end"])
                    cur_pt = datetime.combine(scan_day, time(sh, sm), tzinfo=tz)
                    end_pt = datetime.combine(scan_day, time(eh, em), tzinfo=tz)
                    while cur_pt <= end_pt:
                        if cur_pt > ref_local:
                            day_points.append(cur_pt)
                        cur_pt += step
                if day_points:
                    day_points.sort()
                    candidate_utc = day_points[0].astimezone(timezone.utc)
                    if jitter_sec > 0:
                        candidate_utc += timedelta(seconds=random.randint(0, jitter_sec))
                    return candidate_utc
            scan_day += timedelta(days=1)
        return None

    # cron
    cron = CronSchedule(cfg["expression"])
    start_d = _parse_date(cfg.get("startDate"))
    end_d = _parse_date(cfg.get("endDate"))
    candidate_utc = cron.next_after(ref_utc.astimezone(tz), start_date=start_d, end_date=end_d)
    if candidate_utc is None:
        return None
    if jitter_sec > 0:
        candidate_utc += timedelta(seconds=random.randint(0, jitter_sec))
    return candidate_utc


def compute_preview_runs(
    mode: str,
    config: dict[str, Any] | None,
    *,
    timezone_name: str = "local",
    count: int = 5,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Validate config and compute the next N deterministic trigger times (without random jitter)."""
    normalized = normalize_schedule_config(mode, config, timezone_name=timezone_name)
    limit = min(100, max(1, int(count)))
    cursor = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    anchor = cursor
    runs: list[str] = []

    for _ in range(limit):
        nxt = compute_next_run(
            mode,
            normalized,
            after=cursor,
            timezone_name=timezone_name,
            anchor=anchor,
            apply_jitter=False,
        )
        if nxt is None:
            break
        runs.append(_to_utc_iso(nxt))
        cursor = nxt
        if mode == "once":
            break

    return {
        "ok": True,
        "mode": mode,
        "config": normalized,
        "summary": describe_schedule(mode, normalized, timezone_name=timezone_name),
        "nextRuns": runs,
        "jitterSec": int(normalized.get("jitterSec") or 0),
    }


def compute_missed_window(
    mode: str,
    config: dict[str, Any] | None,
    *,
    first_due: datetime,
    now: datetime,
    timezone_name: str = "local",
    anchor: datetime | None = None,
) -> tuple[datetime, int]:
    """Return `(latest_due_utc, missed_count)` for offline/sleep reconciliation (`first_due <= now`)."""
    tz = _resolve_tz(timezone_name)
    first_utc = first_due.astimezone(timezone.utc).replace(microsecond=0)
    now_utc = now.astimezone(timezone.utc).replace(microsecond=0)
    if now_utc < first_utc:
        return first_utc, 1

    cfg = normalize_schedule_config(mode, config, timezone_name=timezone_name)
    if mode == "once":
        return first_utc, 1

    if mode == "interval":
        step = _interval_step(int(cfg["every"]), str(cfg["unit"]))
        end_dt = _parse_dt(cfg["endAt"], tz).replace(microsecond=0) if cfg.get("endAt") else None
        effective_now = min(now_utc, end_dt) if end_dt is not None else now_utc
        if effective_now < first_utc:
            return first_utc, 1
        step_sec = step.total_seconds()
        extra = max(0, int((effective_now - first_utc).total_seconds() // step_sec))
        latest_due = first_utc + extra * step
        return latest_due, min(999, extra + 1)

    if mode == "window_interval":
        first_local = first_utc.astimezone(tz)
        now_local = now_utc.astimezone(tz)
        step = _interval_step(int(cfg["every"]), str(cfg["unit"]))
        start_d = _parse_date(cfg.get("startDate"))
        end_d = _parse_date(cfg.get("endDate"))
        weekdays = {int(d) for d in cfg["weekdays"]}
        windows = cfg["timeWindows"]

        scan_start = max(first_local.date(), start_d) if start_d else first_local.date()
        scan_end = min(now_local.date(), end_d) if end_d else now_local.date()
        if scan_end < scan_start:
            return first_utc, 1

        first_floor = first_local.replace(second=0, microsecond=0)
        latest_local: datetime | None = None
        rev_day = scan_end
        while rev_day >= scan_start:
            if rev_day.isoweekday() in weekdays:
                day_points: list[datetime] = []
                for w in windows:
                    sh, sm = _parse_hhmm(w["start"])
                    eh, em = _parse_hhmm(w["end"])
                    cur_pt = datetime.combine(rev_day, time(sh, sm), tzinfo=tz)
                    end_pt = datetime.combine(rev_day, time(eh, em), tzinfo=tz)
                    while cur_pt <= end_pt:
                        if cur_pt <= now_local and cur_pt >= first_floor:
                            day_points.append(cur_pt)
                        cur_pt += step
                if day_points:
                    day_points.sort()
                    latest_local = day_points[-1]
                    break
            rev_day -= timedelta(days=1)

        count = 0
        fwd_day = scan_start
        while fwd_day <= scan_end and count < 999:
            if fwd_day.isoweekday() in weekdays:
                for w in windows:
                    sh, sm = _parse_hhmm(w["start"])
                    eh, em = _parse_hhmm(w["end"])
                    cur_pt = datetime.combine(fwd_day, time(sh, sm), tzinfo=tz)
                    end_pt = datetime.combine(fwd_day, time(eh, em), tzinfo=tz)
                    while cur_pt <= end_pt:
                        if cur_pt >= first_floor and cur_pt <= now_local:
                            count += 1
                            if count >= 999:
                                break
                        cur_pt += step
                    if count >= 999:
                        break
            fwd_day += timedelta(days=1)

        latest_utc = max(latest_local.astimezone(timezone.utc), first_utc) if latest_local else first_utc
        return latest_utc, max(1, min(999, count))

    # cron
    cron = CronSchedule(cfg["expression"])
    start_d = _parse_date(cfg.get("startDate"))
    end_d = _parse_date(cfg.get("endDate"))
    latest = cron.prev_at_or_before(now_utc.astimezone(tz), start_date=start_d, end_date=end_d)
    first_minute = first_utc.replace(second=0, microsecond=0)
    if latest is None or latest < first_minute:
        latest_utc = first_utc
    else:
        latest_utc = max(latest, first_utc)

    count = 0
    cursor_local = (first_minute - timedelta(seconds=1)).astimezone(tz)
    while count < 100:
        nxt = cron.next_after(cursor_local, start_date=start_d, end_date=end_d)
        if nxt is None or nxt > now_utc:
            break
        count += 1
        cursor_local = nxt.astimezone(tz)
    return latest_utc, max(1, count)


class DesktopScheduler:
    """In-process async scheduler feeding DesktopStore + DesktopTaskQueue."""

    def __init__(
        self,
        store: DesktopStore,
        queue: DesktopTaskQueue,
        browsers: DesktopBrowserPool,
        *,
        max_sleep_sec: float = 15.0,
    ) -> None:
        self.store = store
        self.queue = queue
        self.browsers = browsers
        self.max_sleep_sec = max(1.0, float(max_sleep_sec))
        self._task: asyncio.Task[None] | None = None
        self._loop_ref: asyncio.AbstractEventLoop | None = None
        self._wakeup = asyncio.Event()
        self._stopping = False
        self._dispatch_lock = asyncio.Lock()
        self._sync_lock = threading.Lock()
        self._pending_catchups: list[tuple[float, str, bool]] = []

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stopping = False
        self._loop_ref = asyncio.get_running_loop()
        self.reconcile_on_startup()
        self._task = asyncio.create_task(self._loop(), name="desktop-scheduler")

    def notify(self) -> None:
        if self._loop_ref is not None and not self._loop_ref.is_closed():
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is not self._loop_ref:
                self._loop_ref.call_soon_threadsafe(self._wakeup.set)
                return
        self._wakeup.set()

    def _kick_queue(self) -> None:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not None and (self._loop_ref is None or running is self._loop_ref):
            self.queue.kick()
        elif self._loop_ref is not None and not self._loop_ref.is_closed():
            self._loop_ref.call_soon_threadsafe(self.queue.kick)

    async def close(self) -> None:
        self._stopping = True
        self._wakeup.set()
        if self._task is not None:
            if not self._task.done():
                self._task.cancel()
                try:
                    await self._task
                except asyncio.CancelledError:
                    pass
            self._task = None

    def _schedule_catchup(self, schedule_id: str, *, is_once: bool, delay_sec: float) -> None:
        ready_at = _py_time.monotonic() + max(0.0, delay_sec)
        self._pending_catchups = [item for item in self._pending_catchups if item[1] != schedule_id]
        self._pending_catchups.append((ready_at, schedule_id, is_once))

    def _handle_misfire(
        self,
        sch: dict[str, Any],
        *,
        ref: datetime,
        reason: str,
        settings: dict[str, Any],
        catchup_slot_index: int,
    ) -> bool:
        mode = sch["mode"]
        grace_min = int(settings.get("misfireGraceMinutes", 30))
        grace_sec: float | None = None if grace_min <= 0 else float(grace_min * 60)
        startup_delay = max(0, int(settings.get("startupCatchupDelaySec") or 0))
        delay_sec = 0.0 if startup_delay <= 0 else float(startup_delay) + catchup_slot_index * CATCHUP_STAGGER_SEC
        tz_name = sch.get("timezone") or "local"

        if mode == "once":
            # One-shot schedules carry their own misfire policy and grace window (set per schedule by the
            # Web editor and MCP create/update_schedule); 0 means "no time limit". Recurring schedules
            # keep using the global recurringMisfirePolicy / misfireGraceMinutes settings below.
            policy = sch.get("misfirePolicy") or "skip"
            raw_grace = sch.get("misfireGraceSec")
            if raw_grace is not None:
                try:
                    own_grace = int(raw_grace)
                except (TypeError, ValueError):
                    own_grace = None
                if own_grace is not None:
                    grace_sec = None if own_grace <= 0 else float(own_grace)
            try:
                scheduled_dt = _parse_dt(sch["config"]["runAt"], _resolve_tz(tz_name))
                lateness = max(0.0, (ref - scheduled_dt).total_seconds())
            except Exception:
                scheduled_dt = ref
                lateness = float("inf")

            if policy == "run_once_if_within" and (grace_sec is None or lateness <= grace_sec):
                # Clear next_run_at so it runs once via catchup queue and is not re-flagged as overdue.
                self.store.update_schedule_next_run(
                    sch["id"],
                    next_run_at=None,
                    status="active",
                    enabled=True,
                )
                self._schedule_catchup(sch["id"], is_once=True, delay_sec=delay_sec)
                return True

            if policy == "ask":
                self.store.update_schedule_next_run(
                    sch["id"],
                    next_run_at=None,
                    status="missed",
                    enabled=False,
                    last_trigger_status="missed",
                    last_error="错过单次触发时间，等待确认是否补跑。",
                )
                self.store.upsert_missed_alert(
                    schedule_id=sch["id"],
                    schedule_name=sch["name"],
                    rule_id=sch["ruleId"],
                    rule_name=sch["ruleName"],
                    mode=mode,
                    scheduled_at=_to_utc_iso(scheduled_dt),
                    missed_count=1,
                    reason=reason,
                )
                return False

            self.store.update_schedule_next_run(
                sch["id"],
                next_run_at=None,
                status="missed",
                enabled=False,
                last_trigger_status="missed",
                last_error="应用未在计划时间处于运行状态，已错过单次触发时间。",
            )
            return False

        # Periodic schedules: advance to the next future slot cleanly, then apply recurring misfire policy.
        try:
            anchor = _parse_dt(sch["createdAt"], timezone.utc)
        except Exception:
            anchor = ref
        try:
            first_due = _parse_dt(sch["nextRunAt"], timezone.utc) if sch.get("nextRunAt") else ref
        except Exception:
            first_due = ref

        try:
            latest_due, missed_count = compute_missed_window(
                mode,
                sch["config"],
                first_due=first_due,
                now=ref,
                timezone_name=tz_name,
                anchor=anchor,
            )
            nxt = compute_next_run(
                mode,
                sch["config"],
                after=ref,
                timezone_name=tz_name,
                anchor=anchor,
                apply_jitter=True,
            )
        except Exception as exc:
            self.store.update_schedule_next_run(
                sch["id"],
                next_run_at=None,
                status="paused",
                enabled=False,
                last_trigger_status="error",
                last_error=f"计划配置计算失败：{exc}",
            )
            return False

        next_iso = _to_utc_iso(nxt) if nxt is not None else None
        next_status = "completed" if nxt is None else "active"
        next_enabled = nxt is not None
        policy = settings.get("recurringMisfirePolicy") or "skip"

        if policy == "run_once_if_within":
            lateness = max(0.0, (ref - latest_due).total_seconds())
            if grace_sec is None or lateness <= grace_sec:
                self.store.update_schedule_next_run(
                    sch["id"],
                    next_run_at=next_iso,
                    status=next_status,
                    enabled=next_enabled,
                )
                self._schedule_catchup(sch["id"], is_once=False, delay_sec=delay_sec)
                return True
            self.store.update_schedule_next_run(
                sch["id"],
                next_run_at=next_iso,
                status=next_status,
                enabled=next_enabled,
                last_trigger_status="missed",
                last_error="离线或休眠期间错过触发（已超出补跑宽限时长），已跳过并等待下次。",
            )
            return False

        if policy == "ask":
            self.store.update_schedule_next_run(
                sch["id"],
                next_run_at=next_iso,
                status=next_status,
                enabled=next_enabled,
                last_trigger_status="missed",
                last_error="离线或休眠期间错过触发，等待确认是否补跑。",
            )
            self.store.upsert_missed_alert(
                schedule_id=sch["id"],
                schedule_name=sch["name"],
                rule_id=sch["ruleId"],
                rule_name=sch["ruleName"],
                mode=mode,
                scheduled_at=_to_utc_iso(latest_due),
                missed_count=missed_count,
                reason=reason,
            )
            return False

        self.store.update_schedule_next_run(
            sch["id"],
            next_run_at=next_iso,
            status=next_status,
            enabled=next_enabled,
        )
        return False

    def reconcile_on_startup(self, *, now: datetime | None = None) -> None:
        """Handle schedules whose next_run_at passed while the Desktop app was offline."""
        with self._sync_lock:
            ref = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
            now_iso = _to_utc_iso(ref)
            settings = self.store.scheduler_settings()
            due_rows = self.store.list_due_schedules(now_iso)
            catchup_idx = 0
            for sch in due_rows:
                if self._handle_misfire(
                    sch,
                    ref=ref,
                    reason="startup",
                    settings=settings,
                    catchup_slot_index=catchup_idx,
                ):
                    catchup_idx += 1

    async def _loop(self) -> None:
        consecutive_errors = 0
        while not self._stopping:
            self._wakeup.clear()
            try:
                async with self._dispatch_lock:
                    dispatched = await asyncio.to_thread(self._dispatch_due_once, kick=False)
                    if dispatched > 0:
                        self.queue.kick()
                wait_sec = await asyncio.to_thread(self._compute_wait_seconds)
                consecutive_errors = 0
            except asyncio.CancelledError:
                raise
            except Exception:
                consecutive_errors += 1
                wait_sec = min(30.0, float(2 ** min(consecutive_errors, 5)))
                log.exception(
                    "DesktopScheduler loop tick failed (consecutive=%d); retrying in %.1fs",
                    consecutive_errors,
                    wait_sec,
                )
            if self._stopping:
                break
            try:
                await asyncio.wait_for(self._wakeup.wait(), timeout=wait_sec)
            except asyncio.CancelledError:
                raise
            except asyncio.TimeoutError:
                continue

    def _compute_wait_seconds(self) -> float:
        wait_sec = self.max_sleep_sec
        earliest_iso = self.store.get_earliest_next_run_at()
        if earliest_iso:
            try:
                earliest_dt = _parse_dt(earliest_iso, timezone.utc)
                delta = (earliest_dt - datetime.now(timezone.utc)).total_seconds()
                wait_sec = max(0.2, min(wait_sec, delta))
            except Exception:
                pass
        with self._sync_lock:
            if self._pending_catchups:
                earliest_mono = min(item[0] for item in self._pending_catchups)
                catchup_delta = max(0.1, earliest_mono - _py_time.monotonic())
                wait_sec = min(wait_sec, catchup_delta)
        return wait_sec

    def _drain_ready_catchups(self, *, ref: datetime, now_mono: float) -> int:
        if not self._pending_catchups:
            return 0
        ready: list[tuple[float, str, bool]] = []
        waiting: list[tuple[float, str, bool]] = []
        for item in self._pending_catchups:
            if item[0] <= now_mono:
                ready.append(item)
            else:
                waiting.append(item)
        if not ready:
            return 0
        ready.sort(key=lambda item: item[0])
        self._pending_catchups = waiting

        now_iso = _to_utc_iso(ref)
        dispatched = 0
        for idx, (_ready_at, schedule_id, is_once) in enumerate(ready):
            if not self.queue.accepting:
                self._pending_catchups.extend(ready[idx:])
                break
            try:
                sch = self.store.get_schedule(schedule_id, include_secrets=True)
            except KeyError:
                continue
            if not sch["enabled"] or sch["status"] != "active":
                continue

            overlap_policy = sch.get("overlapPolicy") or "skip"
            if overlap_policy == "skip" and self.store.has_active_run_for_schedule(sch["id"]):
                if is_once:
                    self.store.record_schedule_skip(
                        sch["id"],
                        trigger_status="skipped_overlap",
                        triggered_at=now_iso,
                        next_run_at=None,
                        status="completed",
                        enabled=False,
                        error="上一次触发的任务尚未完成，已按策略跳过本次补跑。",
                    )
                else:
                    self.store.record_schedule_skip(
                        sch["id"],
                        trigger_status="skipped_overlap",
                        triggered_at=now_iso,
                        next_run_at=sch.get("nextRunAt"),
                        status=sch.get("status") or "active",
                        enabled=bool(sch.get("enabled")),
                        error="上一次触发的任务尚未完成，已按策略跳过本次补跑。",
                    )
                continue

            try:
                self._enqueue_schedule_run(sch, advance_schedule=is_once, now=ref, kick=False)
                dispatched += 1
            except ValueError as exc:
                log.warning("Scheduled catchup dispatch failed for %s: %s", sch["id"], exc)
            except Exception:
                log.exception("Unexpected error during scheduled catchup dispatch for %s", sch["id"])
        return dispatched

    def _dispatch_due_once(self, *, now: datetime | None = None, kick: bool = True) -> int:
        if not self.queue.accepting:
            return 0
        with self._sync_lock:
            ref = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
            now_iso = _to_utc_iso(ref)
            now_mono = _py_time.monotonic()
            dispatched = self._drain_ready_catchups(ref=ref, now_mono=now_mono)

            due = self.store.list_due_schedules(now_iso, include_secrets=True)
            settings = self.store.scheduler_settings()
            detect_sleep = bool(settings.get("detectSleepWakeMisfire"))
            sleep_catchup_idx = 0
            added_immediate_catchup = False

            for sch in due:
                if not self.queue.accepting:
                    break
                if detect_sleep and sch.get("nextRunAt"):
                    try:
                        due_dt = _parse_dt(sch["nextRunAt"], timezone.utc)
                        lateness_sec = (ref - due_dt).total_seconds()
                    except Exception:
                        lateness_sec = 0.0
                    if lateness_sec > SLEEP_WAKE_LATENESS_THRESHOLD_SEC:
                        if self._handle_misfire(
                            sch,
                            ref=ref,
                            reason="sleep_wake",
                            settings=settings,
                            catchup_slot_index=sleep_catchup_idx,
                        ):
                            sleep_catchup_idx += 1
                            if int(settings.get("startupCatchupDelaySec") or 0) <= 0:
                                added_immediate_catchup = True
                        continue

                overlap_policy = sch.get("overlapPolicy") or "skip"
                if overlap_policy == "skip" and self.store.has_active_run_for_schedule(sch["id"]):
                    next_iso, next_status, next_enabled = self._next_state_after_tick(sch, ref)
                    self.store.record_schedule_skip(
                        sch["id"],
                        trigger_status="skipped_overlap",
                        triggered_at=now_iso,
                        next_run_at=next_iso,
                        status=next_status,
                        enabled=next_enabled,
                        error="上一次触发的任务尚未完成，已按策略跳过本次执行。",
                    )
                    continue

                try:
                    self._enqueue_schedule_run(sch, advance_schedule=True, now=ref, kick=False)
                    dispatched += 1
                except ValueError as exc:
                    log.warning("Scheduled dispatch failed for %s: %s", sch["id"], exc)
                except Exception:
                    log.exception("Unexpected error during scheduled dispatch for %s", sch["id"])

            if added_immediate_catchup:
                dispatched += self._drain_ready_catchups(ref=ref, now_mono=_py_time.monotonic())

            if dispatched > 0 and kick:
                self._kick_queue()
            return dispatched

    async def trigger_now(self, schedule_id: str) -> dict[str, Any]:
        if not self.queue.accepting:
            raise RuntimeError("任务队列暂时不可用，请稍后重试。")
        async with self._dispatch_lock:
            def _run() -> dict[str, Any]:
                with self._sync_lock:
                    self._pending_catchups = [item for item in self._pending_catchups if item[1] != schedule_id]
                    sch = self.store.get_schedule(schedule_id, include_secrets=True)
                    advance = sch.get("mode") == "once" and sch.get("status") == "missed"
                    task = self._enqueue_schedule_run(sch, advance_schedule=advance, kick=False)
                    return {"task": task, "schedule": self.store.get_schedule(schedule_id, include_secrets=False)}

            result = await asyncio.to_thread(_run)
            self.queue.kick()
            return result

    def _next_state_after_tick(self, sch: dict[str, Any], ref: datetime) -> tuple[str | None, str, bool]:
        if sch["mode"] == "once":
            return None, "completed", False
        anchor = None
        try:
            anchor = _parse_dt(sch["createdAt"], timezone.utc)
        except Exception:
            anchor = ref
        nxt = compute_next_run(
            sch["mode"],
            sch["config"],
            after=ref,
            timezone_name=sch.get("timezone") or "local",
            anchor=anchor,
            apply_jitter=True,
        )
        if nxt is None:
            return None, "completed", False
        return _to_utc_iso(nxt), "active", True

    def _enqueue_schedule_run(
        self,
        sch: dict[str, Any],
        *,
        advance_schedule: bool,
        now: datetime | None = None,
        kick: bool = True,
    ) -> dict[str, Any]:
        ref = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        now_iso = _to_utc_iso(ref)

        if advance_schedule:
            next_iso, next_status, next_enabled = self._next_state_after_tick(sch, ref)
        else:
            next_iso = sch.get("nextRunAt")
            next_status = sch.get("status") or ("active" if sch.get("enabled") else "paused")
            next_enabled = bool(sch.get("enabled"))

        try:
            rule = self.store.get_rule(sch["ruleId"])
        except KeyError as exc:
            err_msg = "关联流程已被删除，无法继续触发。"
            if advance_schedule:
                self.store.update_schedule_next_run(
                    sch["id"],
                    next_run_at=None,
                    status="paused",
                    enabled=False,
                    last_trigger_status="error",
                    last_error=err_msg,
                )
            raise ValueError(err_msg) from exc

        workflow_snapshot = rule["workflow"]
        inputs = dict(sch.get("inputs") or {})
        sch_proxy_mode = str(sch.get("proxyMode") or "inherit").strip().lower()
        sch_proxy_id = sch.get("proxyId") or None
        sch_proxy_name: str | None = None
        try:
            if is_code_flow_workflow(workflow_snapshot):
                validate_code_flow_inputs(workflow_snapshot, inputs)
                needs_browser = is_managed_browser_code_flow(workflow_snapshot)
                if needs_browser:
                    cand_rt = sch.get("runtimeId")
                    if not cand_rt or cand_rt == "rt_none":
                        rule_rt = rule.get("runtimeId")
                        cand_rt = rule_rt if (rule_rt and rule_rt != "rt_none") else None
                    try:
                        runtime = self.store.get_runtime(cand_rt)
                    except KeyError:
                        runtime = self.store.get_runtime(None)
                    if not runtime or runtime.get("id") == "rt_none":
                        raise ValueError("托管浏览器模式需要有效的浏览器运行环境。")
                    if sch.get("headless") is not None:
                        runtime = {**runtime, "headless": bool(sch["headless"])}
                    provider = create_provider_from_profile(
                        runtime,
                        pool=self.browsers,
                        data_dir=self.store.data_dir,
                        expose_cdp=bool(workflow_snapshot.get("browserCdpEnabled")),
                    )
                    provider.validate()
                else:
                    runtime = self.store.get_runtime("rt_none")
            else:
                workflow = GFlowWorkflow.model_validate(workflow_snapshot)
                for field in workflow.inputs:
                    value = inputs.get(field.name, field.default)
                    if field.required and isinstance(value, str) and not value.strip():
                        value = None
                    validate_output(value, field, field.name)
                needs_browser = workflow_requires_browser(workflow)
                if needs_browser:
                    try:
                        runtime = self.store.get_runtime(sch.get("runtimeId"))
                    except KeyError:
                        runtime = self.store.get_runtime(None)
                    if sch.get("headless") is not None:
                        runtime = {**runtime, "headless": bool(sch["headless"])}
                    provider = create_provider_from_profile(runtime, pool=self.browsers)
                    provider.validate()
                else:
                    runtime = self.store.get_runtime("rt_none")
            if sch_proxy_mode == "direct":
                sch_proxy_name = "强制直连"
            elif sch_proxy_mode == "default":
                prof = self.store.resolve_proxy("__default__")
                if not prof:
                    raise ValueError("未设置默认代理或默认代理已被停用。")
                sch_proxy_name = f"默认 · {prof['name']}"
            elif sch_proxy_mode == "profile":
                prof = self.store.resolve_proxy(sch_proxy_id)
                if not prof:
                    raise ValueError("所选代理网络不存在或已被停用。")
                sch_proxy_name = prof["name"]
            else:
                sch_proxy_mode = "inherit"
                sch_proxy_id = None
        except Exception as exc:
            err_msg = f"计划任务校验失败：{exc}"
            if advance_schedule:
                self.store.record_schedule_skip(
                    sch["id"],
                    trigger_status="error",
                    triggered_at=now_iso,
                    next_run_at=next_iso,
                    status=next_status,
                    enabled=next_enabled,
                    error=err_msg,
                )
            raise ValueError(err_msg) from exc

        run_id = f"run_{uuid.uuid4().hex[:16]}"
        live_request = {
            "inputs": inputs,
            "headless": sch.get("headless"),
            "proxyMode": sch_proxy_mode,
            "proxyId": sch_proxy_id,
        }
        self.queue.register_runtime_request(run_id, live_request)
        task_record = self.store.create_task_run(
            run_id=run_id,
            rule_id=rule["id"],
            rule_name=rule["name"],
            runtime_id=runtime["id"],
            runtime_name=runtime["name"],
            workflow_snapshot=workflow_snapshot,
            queued_request=live_request,
            trigger_source="schedule",
            schedule_id=sch["id"],
            schedule_name=sch["name"],
            proxy_mode=sch_proxy_mode,
            proxy_id=sch_proxy_id,
            proxy_name=sch_proxy_name,
        )
        self.store.record_schedule_dispatch(
            sch["id"],
            run_id=run_id,
            triggered_at=now_iso,
            next_run_at=next_iso,
            status=next_status,
            enabled=next_enabled,
            update_next=advance_schedule,
        )
        if kick:
            self._kick_queue()
        return task_record
