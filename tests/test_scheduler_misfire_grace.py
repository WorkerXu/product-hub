"""Once-schedule misfire handling honours the per-schedule misfireGraceSec."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from backend.scheduler import DesktopScheduler


class _StubStore:
    def __init__(self) -> None:
        self.updates: list[dict[str, Any]] = []
        self.alerts: list[dict[str, Any]] = []

    def update_schedule_next_run(self, schedule_id: str, **kwargs: Any) -> None:
        self.updates.append({"id": schedule_id, **kwargs})

    def upsert_missed_alert(self, **kwargs: Any) -> None:
        self.alerts.append(kwargs)


NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
GLOBAL_SETTINGS = {"misfireGraceMinutes": 30, "startupCatchupDelaySec": 0, "recurringMisfirePolicy": "skip"}


def _once(late_by: timedelta, grace_sec: int | None) -> dict[str, Any]:
    sch: dict[str, Any] = {
        "id": "sch_test",
        "name": "once",
        "ruleId": "wf_x",
        "ruleName": "x",
        "mode": "once",
        "timezone": "UTC",
        "config": {"runAt": (NOW - late_by).strftime("%Y-%m-%dT%H:%M:%SZ")},
        "misfirePolicy": "run_once_if_within",
        "createdAt": "2026-12-01T00:00:00Z",
    }
    if grace_sec is not None:
        sch["misfireGraceSec"] = grace_sec
    return sch


def _handle(sch: dict[str, Any]) -> tuple[bool, _StubStore, DesktopScheduler]:
    store = _StubStore()
    scheduler = DesktopScheduler(store, queue=None, browsers=None)  # type: ignore[arg-type]
    ran = scheduler._handle_misfire(sch, ref=NOW, reason="startup", settings=GLOBAL_SETTINGS, catchup_slot_index=0)
    return ran, store, scheduler


@pytest.mark.parametrize(
    ("late_by", "grace_sec", "expect_run"),
    [
        # Per-schedule grace longer than the 30-min global default: 2h late still catches up.
        (timedelta(hours=2), 4 * 3600, True),
        # Per-schedule grace shorter than the global default: 20 min late is already too late.
        (timedelta(minutes=20), 600, False),
        # 0 means "no time limit".
        (timedelta(days=3), 0, True),
        # Legacy row without the field falls back to the global 30-min window.
        (timedelta(minutes=20), None, True),
        (timedelta(hours=2), None, False),
    ],
)
def test_once_misfire_uses_schedule_grace(late_by: timedelta, grace_sec: int | None, expect_run: bool) -> None:
    ran, store, scheduler = _handle(_once(late_by, grace_sec))
    assert ran is expect_run
    if expect_run:
        assert [c[1] for c in scheduler._pending_catchups] == ["sch_test"]
        assert store.updates[-1]["status"] == "active"
    else:
        assert scheduler._pending_catchups == []
        assert store.updates[-1]["status"] == "missed"
        assert store.updates[-1]["enabled"] is False
