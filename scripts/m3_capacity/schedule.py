"""Executable segmented schedule engine and verifier for M4 §11.3–11.4 capacity proofs.

Every segment carries an explicit upper-bound duration `u`, predecessor dependencies,
resource slot demands (including optional cross-segment holds and shared quotas),
rate-limit windows, and optional session calendar readiness windows.

Nothing halves in-flight durations or mistakes max(lower_bounds) for an upper bound.
Parallel execution across two pairs is permitted ONLY when independent pair resources
and shared quota/contention constraints are explicitly proven; otherwise segments
conservatively serialize or mark the scenario unproven.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from math import ceil, floor, isfinite
from typing import Any


EPS = 1e-9


@dataclass(frozen=True)
class RateLimit:
    """Fixed or sliding window quota: at most `limit` acquisitions per `period_s`."""

    limit: int
    period_s: float


@dataclass(frozen=True)
class ScheduleSegment:
    """One atomic operation or batch phase from release to full drain."""

    id: str
    kind: str
    duration_u: float
    lane: str = "shared"
    arrival: float = 0.0
    deps: tuple[str, ...] = ()
    resources: dict[str, int] = field(default_factory=dict)
    rate_limits: tuple[str, ...] = ()
    requires_gpu: bool = False
    gpu_lane: str | None = None
    hold_group: str | None = None
    hold_resources: dict[str, int] = field(default_factory=dict)
    release_group: str | None = None
    basis: str = ""


@dataclass(frozen=True)
class PlacedSegment:
    id: str
    kind: str
    lane: str
    start: float
    end: float
    duration_u: float
    earliest: float
    wait: float
    wait_reasons: tuple[str, ...]
    resources: dict[str, int]
    basis: str = ""

    def to_dict(self) -> dict[str, Any]:
        return dict(
            id=self.id,
            kind=self.kind,
            lane=self.lane,
            start=round(self.start, 6),
            end=round(self.end, 6),
            duration_u=round(self.duration_u, 6),
            earliest=round(self.earliest, 6),
            wait=round(self.wait, 6),
            wait_reasons=list(self.wait_reasons),
            resources=dict(self.resources),
            basis=self.basis,
        )


def _interval_overlap_usage(intervals: list[tuple[float, float, int]], start: float, end: float) -> int:
    """Peak simultaneous usage within [start, end) across recorded (a, b, amount) intervals."""
    if end <= start + EPS:
        return sum(amt for a, b, amt in intervals if a <= start + EPS and b > start + EPS)
    events: list[tuple[float, int]] = []
    for a, b, amt in intervals:
        lo = max(a, start)
        hi = min(b, end)
        if hi > lo + EPS:
            events.append((lo, amt))
            events.append((hi, -amt))
    if not events:
        return 0
    # Process releases (-amt) before acquisitions (+amt) at identical timestamps.
    events.sort(key=lambda pair: (pair[0], pair[1]))
    cur = peak = 0
    for _, delta in events:
        cur += delta
        if cur > peak:
            peak = cur
    return peak


def _next_resource_free_time(
    intervals: list[tuple[float, float, int]],
    capacity: int,
    demand: int,
    t0: float,
    duration: float,
) -> float:
    """Earliest t >= t0 such that `demand` fits inside `capacity` over [t, t + duration)."""
    if demand <= 0:
        return t0
    if demand > capacity:
        raise ValueError(f"Resource demand {demand} exceeds capacity {capacity}")
    t = t0
    # Candidate timestamps: t0 plus all existing interval end times > t0.
    candidates = sorted({t0, *(b for _, b, _ in intervals if b > t0 + EPS)})
    idx = 0
    while True:
        if _interval_overlap_usage(intervals, t, t + duration) + demand <= capacity:
            return t
        # Advance t to the next release timestamp strictly after t.
        while idx < len(candidates) and candidates[idx] <= t + EPS:
            idx += 1
        if idx >= len(candidates):
            # All intervals end before next jump; pick max end.
            return max((b for _, b, _ in intervals), default=t)
        t = candidates[idx]


def _next_rate_limit_time(
    stamps: list[float],
    rule: RateLimit,
    t0: float,
) -> float:
    """Earliest t >= t0 where fewer than `rule.limit` events occurred in (t - period_s, t]."""
    if rule.limit <= 0 or rule.period_s <= 0:
        raise ValueError("RateLimit requires positive limit and period_s")
    t = t0
    ordered = sorted(stamps)
    while True:
        recent = [s for s in ordered if s > t - rule.period_s + EPS and s <= t + EPS]
        if len(recent) < rule.limit:
            return t
        # Wait until the oldest event in the active window expires.
        expire_idx = len(recent) - rule.limit
        t = max(t, recent[expire_idx] + rule.period_s)


def _next_calendar_window(
    windows: list[tuple[float, float]],
    t0: float,
    duration: float,
) -> tuple[float | None, bool]:
    """Return earliest t >= t0 such that [t, t + duration] fits in a ready window."""
    for ready, end in windows:
        if end < t0 - EPS:
            continue
        start = max(t0, ready)
        if start + duration <= end + EPS:
            return start, start > t0 + EPS
    return None, False


def build_schedule(
    segments: list[ScheduleSegment],
    *,
    capacities: dict[str, int],
    rate_limits: dict[str, RateLimit] | None = None,
    gpu_windows: dict[str, list[tuple[float, float]]] | None = None,
) -> dict[str, Any]:
    """Greedily place segments in frozen order respecting causality, slots, holds, quotas & calendars.

    Segments must already be provided in topological (dependency-valid) order; any
    unresolved dependency raises `ValueError` (never silently reorders causality).
    """
    rate_limits = rate_limits or {}
    gpu_windows = gpu_windows or {}
    by_id: dict[str, ScheduleSegment] = {}
    for seg in segments:
        if seg.id in by_id:
            raise ValueError(f"Duplicate segment id: {seg.id}")
        if not isfinite(seg.duration_u) or seg.duration_u < 0:
            raise ValueError(f"Invalid duration_u for {seg.id}: {seg.duration_u}")
        if not isfinite(seg.arrival) or seg.arrival < 0:
            raise ValueError(f"Invalid arrival for {seg.id}: {seg.arrival}")
        by_id[seg.id] = seg

    placed: dict[str, PlacedSegment] = {}
    ordered_placed: list[PlacedSegment] = []
    usage: dict[str, list[tuple[float, float, int]]] = defaultdict(list)
    rate_stamps: dict[str, list[float]] = defaultdict(list)
    active_holds: dict[str, tuple[float, dict[str, int]]] = {}

    for seg in segments:
        t_dep = 0.0
        for dep in seg.deps:
            if dep not in placed:
                raise ValueError(f"Segment {seg.id} depends on unplaced/unknown segment {dep}")
            if placed[dep].end > t_dep:
                t_dep = placed[dep].end
        earliest = max(seg.arrival, t_dep)
        reasons: list[str] = []
        if seg.arrival > t_dep + EPS and seg.arrival > 0:
            reasons.append("arrival")
        elif t_dep > EPS:
            reasons.append("dependency")

        combined_res = dict(seg.resources)
        if seg.hold_group and seg.hold_resources:
            for rname, amt in seg.hold_resources.items():
                combined_res[rname] = combined_res.get(rname, 0) + amt

        for rname, amt in combined_res.items():
            if rname not in capacities:
                raise ValueError(f"Missing capacity for resource {rname!r} in segment {seg.id}")
            if amt > capacities[rname]:
                return dict(
                    feasible=False,
                    reason=f"resource_capacity_exceeded:{rname}",
                    failed_segment=seg.id,
                    makespan=None,
                    placed=[p.to_dict() for p in ordered_placed],
                )

        # Fixed-point search for earliest feasible start satisfying all constraints simultaneously.
        t = earliest
        for _ in range(10000):
            t_next = t
            for rname, amt in combined_res.items():
                cand = _next_resource_free_time(usage[rname], capacities[rname], amt, t_next, seg.duration_u)
                if cand > t_next + EPS:
                    reasons.append(f"resource:{rname}")
                    t_next = cand
            for rl_name in seg.rate_limits:
                if rl_name not in rate_limits:
                    raise ValueError(f"Missing rate_limit definition {rl_name!r} in segment {seg.id}")
                cand = _next_rate_limit_time(rate_stamps[rl_name], rate_limits[rl_name], t_next)
                if cand > t_next + EPS:
                    reasons.append(f"rate_limit:{rl_name}")
                    t_next = cand
            if seg.requires_gpu and gpu_windows:
                lane_key = seg.gpu_lane or seg.lane
                win = gpu_windows.get(lane_key) or gpu_windows.get("default")
                if win is not None:
                    cand, waited = _next_calendar_window(win, t_next, seg.duration_u)
                    if cand is None:
                        return dict(
                            feasible=False,
                            reason=f"session_window_exhausted:{lane_key}",
                            failed_segment=seg.id,
                            makespan=None,
                            placed=[p.to_dict() for p in ordered_placed],
                        )
                    if waited:
                        reasons.append("session_gap")
                    t_next = cand
            if abs(t_next - t) <= EPS:
                break
            t = t_next
        else:
            return dict(
                feasible=False,
                reason=f"schedule_non_convergent:{seg.id}",
                failed_segment=seg.id,
                makespan=None,
                placed=[p.to_dict() for p in ordered_placed],
            )

        end = t + seg.duration_u
        ps = PlacedSegment(
            id=seg.id,
            kind=seg.kind,
            lane=seg.lane,
            start=t,
            end=end,
            duration_u=seg.duration_u,
            earliest=earliest,
            wait=max(0.0, t - earliest),
            wait_reasons=tuple(dict.fromkeys(reasons)),
            resources=dict(seg.resources),
            basis=seg.basis,
        )
        placed[seg.id] = ps
        ordered_placed.append(ps)

        for rname, amt in seg.resources.items():
            if amt > 0:
                usage[rname].append((t, end, amt))
        for rl_name in seg.rate_limits:
            rate_stamps[rl_name].append(t)
        if seg.hold_group and seg.hold_resources:
            if seg.hold_group in active_holds:
                raise ValueError(f"Duplicate hold_group acquisition: {seg.hold_group}")
            active_holds[seg.hold_group] = (t, dict(seg.hold_resources))
        if seg.release_group:
            if seg.release_group not in active_holds:
                raise ValueError(f"Release of unknown hold_group: {seg.release_group}")
            h_start, h_res = active_holds.pop(seg.release_group)
            for rname, amt in h_res.items():
                if amt > 0:
                    usage[rname].append((h_start, end, amt))

    if active_holds:
        raise ValueError(f"Unreleased cross-segment holds: {sorted(active_holds)}")

    makespan = max((p.end for p in ordered_placed), default=0.0)
    audit = verify_schedule(
        segments,
        placed,
        capacities=capacities,
        rate_limits=rate_limits,
        gpu_windows=gpu_windows,
    )
    return dict(
        feasible=audit["ok"],
        makespan=makespan,
        placed=[p.to_dict() for p in ordered_placed],
        audit=audit,
    )


def verify_schedule(
    segments: list[ScheduleSegment],
    placed: dict[str, PlacedSegment],
    *,
    capacities: dict[str, int],
    rate_limits: dict[str, RateLimit] | None = None,
    gpu_windows: dict[str, list[tuple[float, float]]] | None = None,
) -> dict[str, Any]:
    """Independently audit a placed schedule for causality, resource caps, holds, quotas & calendars."""
    errors: list[str] = []
    rate_limits = rate_limits or {}
    gpu_windows = gpu_windows or {}

    if set(placed) != {s.id for s in segments}:
        errors.append("placed_segment_set_mismatch")

    usage: dict[str, list[tuple[float, float, int]]] = defaultdict(list)
    rate_stamps: dict[str, list[float]] = defaultdict(list)
    hold_starts: dict[str, tuple[float, dict[str, int]]] = {}

    for seg in segments:
        ps = placed.get(seg.id)
        if ps is None:
            continue
        if ps.start + EPS < seg.arrival:
            errors.append(f"arrival_violation:{seg.id}")
        if abs((ps.end - ps.start) - seg.duration_u) > 1e-6:
            errors.append(f"duration_violation:{seg.id}")
        for dep in seg.deps:
            dp = placed.get(dep)
            if dp is None or ps.start + EPS < dp.end:
                errors.append(f"causality_violation:{dep}->{seg.id}")
        for rname, amt in seg.resources.items():
            if amt > 0:
                usage[rname].append((ps.start, ps.end, amt))
        for rl_name in seg.rate_limits:
            rate_stamps[rl_name].append(ps.start)
        if seg.hold_group and seg.hold_resources:
            hold_starts[seg.hold_group] = (ps.start, dict(seg.hold_resources))
        if seg.release_group:
            if seg.release_group not in hold_starts:
                errors.append(f"missing_hold_start:{seg.release_group}")
            else:
                h_start, h_res = hold_starts.pop(seg.release_group)
                if ps.end + EPS < h_start:
                    errors.append(f"hold_order_violation:{seg.release_group}")
                for rname, amt in h_res.items():
                    if amt > 0:
                        usage[rname].append((h_start, ps.end, amt))
        if seg.requires_gpu and gpu_windows:
            lane_key = seg.gpu_lane or seg.lane
            win = gpu_windows.get(lane_key) or gpu_windows.get("default")
            if win is not None:
                if not any(a - EPS <= ps.start and ps.end <= b + EPS for a, b in win):
                    errors.append(f"calendar_window_violation:{seg.id}")

    if hold_starts:
        errors.append(f"unreleased_holds:{sorted(hold_starts)}")

    peak_usage: dict[str, int] = {}
    for rname, intervals in usage.items():
        cap = capacities.get(rname, 0)
        events: list[tuple[float, int]] = []
        for a, b, amt in intervals:
            if b > a + EPS:
                events.append((a, amt))
                events.append((b, -amt))
        events.sort(key=lambda pair: (pair[0], pair[1]))
        cur = peak = 0
        for _, delta in events:
            cur += delta
            if cur > peak:
                peak = cur
        peak_usage[rname] = peak
        if peak > cap:
            errors.append(f"capacity_violation:{rname}:{peak}>{cap}")

    for rl_name, stamps in rate_stamps.items():
        rule = rate_limits[rl_name]
        ordered = sorted(stamps)
        for i, t in enumerate(ordered):
            window_count = sum(1 for s in ordered[: i + 1] if s > t - rule.period_s + EPS)
            if window_count > rule.limit:
                errors.append(f"rate_limit_violation:{rl_name}:{window_count}>{rule.limit}")
                break

    return dict(ok=not errors, errors=errors, peak_usage=peak_usage)


def counterexample_two_jobs(*, shared_quota: bool, phase_barrier: bool = True) -> dict[str, Any]:
    """Exact §11.3 worked counterexample (exclusive=14s, shared_quota=18s, no_barrier_shared=14s, old_formula=12s).

    Two independent jobs A and B, each 1 item, skipping R:
    prep (shared 1s) -> T (A=4s, B=2s) -> img_vprep (shared 1s) -> V (A=2s, B=4s) -> commit (shared 1s).
    """
    capacities = dict(shared_host=1, pair_0=1, pair_1=1)
    if shared_quota:
        capacities["shared_quota"] = 1

    def gpu_res(lane: str) -> dict[str, int]:
        res = {lane: 1}
        if shared_quota:
            res["shared_quota"] = 1
        return res

    segs: list[ScheduleSegment] = []
    segs.append(ScheduleSegment("prep_A", "prep", 1.0, lane="shared", resources=dict(shared_host=1)))
    segs.append(ScheduleSegment("prep_B", "prep", 1.0, lane="shared", resources=dict(shared_host=1)))
    prep_deps = ("prep_A", "prep_B") if phase_barrier else None

    segs.append(ScheduleSegment("T_A", "T", 4.0, lane="pair_0", deps=prep_deps or ("prep_A",), resources=gpu_res("pair_0"), requires_gpu=True))
    segs.append(ScheduleSegment("T_B", "T", 2.0, lane="pair_1", deps=prep_deps or ("prep_B",), resources=gpu_res("pair_1"), requires_gpu=True))
    t_deps = ("T_A", "T_B") if phase_barrier else None

    segs.append(ScheduleSegment("vprep_A", "vprep", 1.0, lane="shared", deps=t_deps or ("T_A",), resources=dict(shared_host=1)))
    segs.append(ScheduleSegment("vprep_B", "vprep", 1.0, lane="shared", deps=t_deps or ("T_B",), resources=dict(shared_host=1)))
    vp_deps = ("vprep_A", "vprep_B") if phase_barrier else None

    segs.append(ScheduleSegment("V_A", "V", 2.0, lane="pair_0", deps=vp_deps or ("vprep_A",), resources=gpu_res("pair_0"), requires_gpu=True))
    segs.append(ScheduleSegment("V_B", "V", 4.0, lane="pair_1", deps=vp_deps or ("vprep_B",), resources=gpu_res("pair_1"), requires_gpu=True))
    v_deps = ("V_A", "V_B") if phase_barrier else None

    segs.append(ScheduleSegment("commit_A", "commit", 1.0, lane="shared", deps=v_deps or ("V_A",), resources=dict(shared_host=1)))
    segs.append(ScheduleSegment("commit_B", "commit", 1.0, lane="shared", deps=v_deps or ("V_B",), resources=dict(shared_host=1)))

    scheduled = build_schedule(segs, capacities=capacities)
    # Also compute single-lane serial and the flawed legacy M3 lower-bound-max formula for explicit contrast.
    serial_caps = dict(shared_host=1, pair_0=1)
    serial_segs = [
        ScheduleSegment(
            s.id, s.kind, s.duration_u, lane=s.lane, deps=s.deps,
            resources=dict(shared_host=1) if "shared_host" in s.resources else dict(pair_0=1),
            requires_gpu=s.requires_gpu,
        )
        for s in segs
    ]
    serial = build_schedule(serial_segs, capacities=serial_caps)
    # Legacy formula: 1 item = 9s, in-flight & quota = 6s => 2 * max(9 - 6/2, 6/2, 6) = 12s.
    legacy_flawed = 2 * max(9.0 - 6.0 / 2.0, 6.0 / 2.0, 6.0)
    return dict(
        shared_quota=shared_quota,
        phase_barrier=phase_barrier,
        scheduled_s=scheduled["makespan"],
        serial_s=serial["makespan"],
        legacy_flawed_s=legacy_flawed,
        audit=scheduled["audit"],
        placed=scheduled["placed"],
    )


def session_interruption_bounds(
    work_w: float,
    *,
    budget: float,
    startup_l: float,
    usable_a: float | None,
    gap_g: float | None,
    redo_j: float,
) -> dict[str, Any]:
    """Exact §11.4 synchronous-stop session interruption and swap-tolerance formulas.

    When A > J:
      n = max(0, ceil((W - A) / (A - J)))
      wall = L + W + n * (G + J)
      margin_before_swaps = budget - L - W
      tolerable_total_gap = margin_before_swaps - n * J
      max_tolerable_swaps = floor(margin_before_swaps / (G + J))  if G + J > 0 and margin >= 0
    When A <= J and W > A:
      cannot guarantee progress across sessions (feasible=False).
    """
    delta = budget - startup_l - work_w
    base = dict(
        work_w=work_w,
        startup_l=startup_l,
        usable_a=usable_a,
        gap_g=gap_g,
        redo_j=redo_j,
        delta_before_swaps=delta,
    )
    if usable_a is None or gap_g is None or usable_a <= 0 or gap_g < 0:
        return dict(base, feasible=None, count=None, wall=None, reason="missing_session_calendar")
    if work_w <= usable_a + EPS:
        max_swaps = floor(delta / (gap_g + redo_j)) if (gap_g + redo_j) > 0 and delta >= 0 else (0 if delta >= 0 else -1)
        return dict(
            base,
            feasible=True,
            count=0,
            gap_total=0.0,
            redo_total=0.0,
            wall=startup_l + work_w,
            tolerable_total_gap=delta,
            max_tolerable_swaps=max_swaps,
        )
    if usable_a <= redo_j + EPS:
        return dict(
            base,
            feasible=False,
            count=None,
            wall=None,
            reason="usable_session_le_redo",
        )
    n = max(0, ceil((work_w - usable_a) / (usable_a - redo_j)))
    wall = startup_l + work_w + n * (gap_g + redo_j)
    tolerable_gap = delta - n * redo_j
    max_swaps = floor(delta / (gap_g + redo_j)) if (gap_g + redo_j) > 0 and delta >= 0 else -1
    return dict(
        base,
        feasible=True,
        count=n,
        gap_total=n * gap_g,
        redo_total=n * redo_j,
        wall=wall,
        tolerable_total_gap=tolerable_gap,
        max_tolerable_swaps=max_swaps,
    )


@dataclass(frozen=True)
class BatchPhase:
    """One ordered shared or model phase inside a single batch release-to-drain cycle."""

    kind: str
    domain: str  # "shared" or "model"
    duration_u: float
    barrier: bool = True
    resources: dict[str, int] = field(default_factory=dict)
    rate_limits: tuple[str, ...] = ()
    basis: str = ""


def _build_batch_round_segments(
    prefix: str,
    lane_phases: list[tuple[str, list[BatchPhase]]],
    *,
    prev_barrier: tuple[str, ...],
    effective_parallel: bool,
    shared_quota_limit: int | None,
    block_demand: int,
    phase_barrier: bool,
) -> tuple[list[ScheduleSegment], tuple[str, ...]]:
    """Build explicit ScheduleSegments for 1 or 2 concurrent lanes with block holds, barriers & quotas."""
    segs: list[ScheduleSegment] = []
    if not lane_phases:
        return segs, prev_barrier

    max_k = max(len(ps) for _, ps in lane_phases)
    last_by_lane: dict[str, tuple[str, ...]] = {lane: prev_barrier for lane, _ in lane_phases}
    prev_step_ids: tuple[str, ...] = prev_barrier
    final_ids: list[str] = []

    for k in range(max_k):
        step_ids: list[str] = []
        for lane, phases in lane_phases:
            if k >= len(phases):
                continue
            ph = phases[k]
            sid = f"{prefix}_{lane}_p{k}_{ph.kind}"
            is_first = k == 0
            is_last = k == len(phases) - 1

            res = dict(ph.resources)
            if ph.domain == "shared":
                res["shared_host"] = max(1, res.get("shared_host", 1))
                if ph.kind in ("commit", "shared_commit", "writer") or "writer" in res:
                    res["writer"] = max(1, res.get("writer", 1))
                requires_gpu = False
                gpu_lane = None
            elif ph.domain == "model":
                model_lane = lane if effective_parallel else "pair_0"
                res[model_lane] = max(1, res.get(model_lane, 1))
                if shared_quota_limit is not None:
                    res["shared_quota"] = max(1, res.get("shared_quota", 1))
                requires_gpu = True
                gpu_lane = model_lane
            else:
                raise ValueError(f"Unknown BatchPhase domain: {ph.domain!r}")

            hold_group = None
            hold_res: dict[str, int] = {}
            release_group = None
            if block_demand > 0:
                if is_first and is_last:
                    res["block"] = max(block_demand, res.get("block", 0))
                elif is_first:
                    hold_group = f"{prefix}_blk_{lane}"
                    hold_res = {"block": block_demand}
                elif is_last:
                    release_group = f"{prefix}_blk_{lane}"

            deps = prev_step_ids if (phase_barrier and ph.barrier) else last_by_lane[lane]
            segs.append(
                ScheduleSegment(
                    id=sid,
                    kind=ph.kind,
                    duration_u=ph.duration_u,
                    lane="shared" if ph.domain == "shared" else lane,
                    deps=deps,
                    resources=res,
                    rate_limits=ph.rate_limits,
                    requires_gpu=requires_gpu,
                    gpu_lane=gpu_lane,
                    hold_group=hold_group,
                    hold_resources=hold_res,
                    release_group=release_group,
                    basis=ph.basis,
                )
            )
            step_ids.append(sid)
            last_by_lane[lane] = (sid,)
            if is_last:
                final_ids.append(sid)
        if step_ids:
            prev_step_ids = tuple(step_ids)

    return segs, tuple(final_ids) if final_ids else prev_step_ids


def _default_phases(u_shared: float, u_model: float, clock_error_s: float, *, tail: bool = False) -> list[BatchPhase]:
    s_dur = u_shared + clock_error_s
    m_dur = u_model if u_model > 0 else 0.0
    phases = [BatchPhase("shared_tail" if tail else "shared_batch", "shared", s_dur)]
    if m_dur > 0:
        phases.append(BatchPhase("model_tail" if tail else "model_batch", "model", m_dur))
    return phases


def _with_clock_margin(phases: list[BatchPhase], clock_error_s: float) -> list[BatchPhase]:
    if clock_error_s <= 0:
        return list(phases)
    return [*phases, BatchPhase("clock_error", "shared", clock_error_s, barrier=True, basis="clock_error")]


def expand_workload_schedule(
    *,
    name: str,
    total_items: int,
    batch_size: int,
    u_shared_batch: float,
    u_model_batch: float,
    u_shared_tail: float | None = None,
    u_model_tail: float | None = None,
    tail_max_covered_n: int | None = None,
    clock_error_s: float = 0.0,
    dual_pair: bool = False,
    pair_isolated: bool = False,
    shared_quota_limit: int | None = None,
    extra_serial_phases: list[tuple[str, float]] | None = None,
    phases_lane_0: list[BatchPhase] | None = None,
    phases_lane_1: list[BatchPhase] | None = None,
    tail_phases_lane_0: list[BatchPhase] | None = None,
    tail_phases_lane_1: list[BatchPhase] | None = None,
    blocks_global: int = 4,
    blocks_per_job: int = 2,
    writer_slots: int = 1,
    rate_limits: dict[str, RateLimit] | None = None,
    phase_barrier: bool = True,
) -> dict[str, Any]:
    """Expand `total_items` into explicit full + tail batches, fixed-item lane split, and run segmented schedule.

    - Preserves fixed per-item lane assignment (odd items differ by 1; same-key redos stay on same lane).
    - `u_shared` and `shared` phases are ALWAYS serialized across both pairs (`shared_host=1`, `writer=1`).
    - Global block pool (`blocks_global <= 4`) and per-job block cap (`blocks_per_job <= 2`) are explicitly
      enforced via cross-segment holds and NEVER duplicated across two pairs.
    - `model` phases overlap across Pair 0 and Pair 1 ONLY when `dual_pair and pair_isolated` AND
      `shared_quota_limit` allows >= 2 concurrent pairs AND `blocks_global >= 2`. Otherwise model phases
      conservatively serialize on `pair_0`.
    - Supports multi-phase asymmetric batch templates (`phases_lane_0`, `phases_lane_1`) so the §11.3
      14s / 18s / 12s counterexample is executed directly by the real billing engine.
    """
    if total_items < 0 or batch_size < 1:
        raise ValueError("Invalid total_items or batch_size")
    if blocks_global < 1 or blocks_per_job < 1 or writer_slots < 1:
        raise ValueError("Invalid block or writer capacities")
    if shared_quota_limit is not None and shared_quota_limit < 1:
        raise ValueError("shared_quota_limit must be >= 1")
    extra_serial_phases = extra_serial_phases or []
    rate_limits = rate_limits or {}
    effective_parallel = bool(
        dual_pair
        and pair_isolated
        and (shared_quota_limit is None or shared_quota_limit >= 2)
        and blocks_global >= 2
    )
    degraded_to_serial = bool(dual_pair and not effective_parallel)

    # Fixed per-item split across 2 lanes (odd count differs by 1).
    if dual_pair:
        lane_0_items = (total_items + 1) // 2
        lane_1_items = total_items // 2
    else:
        lane_0_items = total_items
        lane_1_items = 0

    def split_batches(n: int) -> tuple[int, int]:
        return n // batch_size, n % batch_size

    q0, r0 = split_batches(lane_0_items)
    q1, r1 = split_batches(lane_1_items)

    # Build explicit full-batch phase templates for lane 0 and lane 1.
    if phases_lane_0 is not None:
        full_p0 = _with_clock_margin(list(phases_lane_0), clock_error_s)
        full_p1 = _with_clock_margin(list(phases_lane_1 if phases_lane_1 is not None else phases_lane_0), clock_error_s)
    else:
        full_p0 = _default_phases(u_shared_batch, u_model_batch, clock_error_s, tail=False)
        full_p1 = list(full_p0)

    s_full = sum(p.duration_u for p in full_p0 if p.domain == "shared")
    m_full = sum(p.duration_u for p in full_p0 if p.domain == "model")
    s_full_1 = sum(p.duration_u for p in full_p1 if p.domain == "shared")
    m_full_1 = sum(p.duration_u for p in full_p1 if p.domain == "model")

    def tail_phases_for(rem: int, custom: list[BatchPhase] | None, fallback_full: list[BatchPhase]) -> list[BatchPhase]:
        if rem == 0:
            return []
        if custom is not None and (tail_max_covered_n is None or rem <= tail_max_covered_n):
            return _with_clock_margin(list(custom), clock_error_s)
        if (
            u_shared_tail is not None
            and u_model_tail is not None
            and (tail_max_covered_n is None or rem <= tail_max_covered_n)
        ):
            ratio = rem / batch_size
            s_base = sum(p.duration_u for p in fallback_full if p.domain == "shared")
            m_base = sum(p.duration_u for p in fallback_full if p.domain == "model")
            s_t = max(u_shared_tail, s_base * ratio)
            m_t = max(u_model_tail, m_base * ratio)
            return _default_phases(s_t, m_t, clock_error_s, tail=True)
        return list(fallback_full)

    tail_p0 = tail_phases_for(r0, tail_phases_lane_0, full_p0)
    tail_p1 = tail_phases_for(r1, tail_phases_lane_1, full_p1)

    paired_full = min(q0, q1) if dual_pair else 0
    single_full = 0 if dual_pair else q0
    unpaired_full_0 = (q0 - paired_full) if dual_pair else 0
    unpaired_full_1 = (q1 - paired_full) if dual_pair else 0

    caps = dict(shared_host=1, writer=writer_slots, block=blocks_global, pair_0=1)
    if dual_pair:
        caps["pair_1"] = 1
    if shared_quota_limit is not None:
        caps["shared_quota"] = int(shared_quota_limit)

    block_demand = min(blocks_per_job, max(1, blocks_global // 2)) if (dual_pair and blocks_global >= 2) else min(blocks_per_job, blocks_global)

    # Verify representative full round (and 2 back-to-back rounds when rate_limits exist to capture cross-round waits).
    paired_round_wall = 0.0
    steady_round_wall = 0.0
    paired_audit = None
    has_asymmetric_single = (not dual_pair) and (phases_lane_1 is not None) and (phases_lane_1 != phases_lane_0) and single_full >= 2
    if paired_full > 0:
        r1_segs, b1 = _build_batch_round_segments(
            "r1",
            [("pair_0", full_p0), ("pair_1", full_p1)],
            prev_barrier=(),
            effective_parallel=effective_parallel,
            shared_quota_limit=shared_quota_limit,
            block_demand=block_demand,
            phase_barrier=phase_barrier,
        )
        r_sched = build_schedule(r1_segs, capacities=caps, rate_limits=rate_limits)
        if not r_sched["feasible"]:
            raise RuntimeError(f"Infeasible paired round schedule for {name}: {r_sched}")
        paired_round_wall = r_sched["makespan"]
        steady_round_wall = paired_round_wall
        paired_audit = r_sched["audit"]
        if rate_limits and paired_full >= 2:
            r2_segs, _ = _build_batch_round_segments(
                "r2",
                [("pair_0", full_p0), ("pair_1", full_p1)],
                prev_barrier=b1,
                effective_parallel=effective_parallel,
                shared_quota_limit=shared_quota_limit,
                block_demand=block_demand,
                phase_barrier=phase_barrier,
            )
            r2_sched = build_schedule(r1_segs + r2_segs, capacities=caps, rate_limits=rate_limits)
            if not r2_sched["feasible"]:
                raise RuntimeError(f"Infeasible 2-round rate-limited schedule for {name}: {r2_sched}")
            steady_round_wall = max(paired_round_wall, r2_sched["makespan"] - paired_round_wall)
            paired_audit = r2_sched["audit"]
    elif has_asymmetric_single:
        # Single-card serial execution of paired asymmetric lane_0 + lane_1 workload (e.g., §11.3 18s serial).
        a_segs, ba = _build_batch_round_segments(
            "sa",
            [("pair_0", full_p0)],
            prev_barrier=(),
            effective_parallel=False,
            shared_quota_limit=shared_quota_limit,
            block_demand=block_demand,
            phase_barrier=phase_barrier,
        )
        b_segs, _ = _build_batch_round_segments(
            "sb",
            [("pair_0", full_p1)],
            prev_barrier=ba,
            effective_parallel=False,
            shared_quota_limit=shared_quota_limit,
            block_demand=block_demand,
            phase_barrier=phase_barrier,
        )
        r_sched = build_schedule(a_segs + b_segs, capacities=caps, rate_limits=rate_limits)
        if not r_sched["feasible"]:
            raise RuntimeError(f"Infeasible asymmetric single-lane schedule for {name}: {r_sched}")
        paired_round_wall = r_sched["makespan"]
        steady_round_wall = paired_round_wall
        paired_audit = r_sched["audit"]
    elif single_full > 0:
        r1_segs, b1 = _build_batch_round_segments(
            "s1",
            [("pair_0", full_p0)],
            prev_barrier=(),
            effective_parallel=False,
            shared_quota_limit=shared_quota_limit,
            block_demand=block_demand,
            phase_barrier=phase_barrier,
        )
        r_sched = build_schedule(r1_segs, capacities=caps, rate_limits=rate_limits)
        if not r_sched["feasible"]:
            raise RuntimeError(f"Infeasible single-lane round schedule for {name}: {r_sched}")
        paired_round_wall = r_sched["makespan"]
        steady_round_wall = paired_round_wall
        paired_audit = r_sched["audit"]
        if rate_limits and single_full >= 2:
            r2_segs, _ = _build_batch_round_segments(
                "s2",
                [("pair_0", full_p0)],
                prev_barrier=b1,
                effective_parallel=False,
                shared_quota_limit=shared_quota_limit,
                block_demand=block_demand,
                phase_barrier=phase_barrier,
            )
            r2_sched = build_schedule(r1_segs + r2_segs, capacities=caps, rate_limits=rate_limits)
            if not r2_sched["feasible"]:
                raise RuntimeError(f"Infeasible 2-round single-lane rate-limited schedule for {name}: {r2_sched}")
            steady_round_wall = max(paired_round_wall, r2_sched["makespan"] - paired_round_wall)
            paired_audit = r2_sched["audit"]

    # Build explicit residual schedule (unpaired full batches + tails + extra serial phases).
    rem_segs: list[ScheduleSegment] = []
    prev_barrier: tuple[str, ...] = ()
    idx = 0
    if has_asymmetric_single and (single_full % 2 == 1):
        u_segs, prev_barrier = _build_batch_round_segments(
            f"u0_{idx}",
            [("pair_0", full_p0)],
            prev_barrier=prev_barrier,
            effective_parallel=False,
            shared_quota_limit=shared_quota_limit,
            block_demand=block_demand,
            phase_barrier=phase_barrier,
        )
        rem_segs.extend(u_segs)
        idx += 1
    for _ in range(unpaired_full_0):
        u_segs, prev_barrier = _build_batch_round_segments(
            f"u0_{idx}",
            [("pair_0", full_p0)],
            prev_barrier=prev_barrier,
            effective_parallel=effective_parallel,
            shared_quota_limit=shared_quota_limit,
            block_demand=block_demand,
            phase_barrier=phase_barrier,
        )
        rem_segs.extend(u_segs)
        idx += 1
    for _ in range(unpaired_full_1):
        u_segs, prev_barrier = _build_batch_round_segments(
            f"u1_{idx}",
            [("pair_1", full_p1)],
            prev_barrier=prev_barrier,
            effective_parallel=effective_parallel,
            shared_quota_limit=shared_quota_limit,
            block_demand=block_demand,
            phase_barrier=phase_barrier,
        )
        rem_segs.extend(u_segs)
        idx += 1

    tail_lanes: list[tuple[str, list[BatchPhase]]] = []
    if r0 > 0 and tail_p0:
        tail_lanes.append(("pair_0", tail_p0))
    if r1 > 0 and tail_p1:
        tail_lanes.append(("pair_1", tail_p1))
    if tail_lanes:
        t_segs, prev_barrier = _build_batch_round_segments(
            "tail",
            tail_lanes,
            prev_barrier=prev_barrier,
            effective_parallel=effective_parallel,
            shared_quota_limit=shared_quota_limit,
            block_demand=block_demand,
            phase_barrier=phase_barrier,
        )
        rem_segs.extend(t_segs)

    for p_idx, (phase_name, dur) in enumerate(extra_serial_phases):
        if dur <= 0:
            continue
        pid = f"extra_{p_idx}_{phase_name}"
        rem_segs.append(ScheduleSegment(pid, phase_name, dur, lane="shared", deps=prev_barrier, resources=dict(shared_host=1)))
        prev_barrier = (pid,)

    rem_sched = (
        build_schedule(rem_segs, capacities=caps, rate_limits=rate_limits)
        if rem_segs
        else dict(feasible=True, makespan=0.0, audit=dict(ok=True, errors=[]), placed=[])
    )
    if not rem_sched["feasible"]:
        raise RuntimeError(f"Infeasible residual schedule for {name}: {rem_sched}")

    if dual_pair:
        full_rounds = paired_full
    elif has_asymmetric_single:
        full_rounds = single_full // 2
    else:
        full_rounds = single_full

    full_wall = (paired_round_wall + max(0, full_rounds - 1) * steady_round_wall) if full_rounds > 0 else 0.0
    total_wall = full_wall + rem_sched["makespan"]

    s_t0 = sum(p.duration_u for p in tail_p0 if p.domain == "shared")
    m_t0 = sum(p.duration_u for p in tail_p0 if p.domain == "model")
    s_t1 = sum(p.duration_u for p in tail_p1 if p.domain == "shared")
    m_t1 = sum(p.duration_u for p in tail_p1 if p.domain == "model")
    lane_0_work = q0 * (s_full + m_full) + (s_t0 + m_t0 if r0 else 0.0)
    lane_1_work = q1 * (s_full_1 + m_full_1) + (s_t1 + m_t1 if r1 else 0.0)

    return dict(
        name=name,
        total_items=total_items,
        batch_size=batch_size,
        dual_pair=dual_pair,
        pair_isolated=pair_isolated,
        effective_parallel=effective_parallel,
        degraded_to_serial=degraded_to_serial,
        shared_quota_limit=shared_quota_limit,
        blocks_global=blocks_global,
        blocks_per_job=blocks_per_job,
        writer_slots=writer_slots,
        phase_barrier=phase_barrier,
        lanes=dict(
            lane_0=dict(items=lane_0_items, full_batches=q0, tail_items=r0, solo_work_s=lane_0_work),
            lane_1=dict(items=lane_1_items, full_batches=q1, tail_items=r1, solo_work_s=lane_1_work),
            straggler_diff_s=abs(lane_0_work - lane_1_work),
        ),
        paired_full_rounds=paired_full,
        paired_round_wall_s=paired_round_wall,
        steady_round_wall_s=steady_round_wall,
        residual_wall_s=rem_sched["makespan"],
        wall_s=total_wall,
        bounds=dict(
            u_shared_batch=s_full,
            u_model_batch=m_full,
            u_shared_tail=s_t0 if r0 else 0.0,
            u_model_tail=m_t0 if r0 else 0.0,
            clock_error_s=clock_error_s,
        ),
        audits=dict(
            paired=paired_audit,
            residual=rem_sched["audit"],
        ),
    )


def schedule_s1_concurrent(
    *,
    backfill_wall_s: float,
    daily_arrival_wall_s: float,
    carry_wall_s: float,
    scan_duration_f: float,
    scan_period_p: float,
    rounds_per_day: int = 2,
    days: int = 7,
    extra_serial_phases: list[tuple[str, float]] | None = None,
    blocks_global: int = 4,
    blocks_per_job: int = 2,
    gpu_windows: dict[str, list[tuple[float, float]]] | None = None,
) -> dict[str, Any]:
    """Explicit 7-day concurrent S1 timeline respecting arrival timestamps, scan periods, and block caps.

    Prevents mistaking a pure weekly work sum for an arrival-respecting timeline upper bound:
    every full scan arrives at `r * scan_period_p`, every daily incremental wave arrives at
    `d * 86400`, and backfill drains across epoch spare capacity (yielding at block boundaries)
    while competing on the same shared resources.
    """
    extra_serial_phases = extra_serial_phases or []
    num_scans = days * rounds_per_day
    caps = dict(shared_host=1, exec_slot=1, block=max(1, blocks_global))
    blk = min(max(1, blocks_per_job), max(1, blocks_global))

    segs: list[ScheduleSegment] = []
    init_deps: list[str] = []
    init_used = 0.0
    if carry_wall_s > 0:
        segs.append(
            ScheduleSegment("s1_carry", "carry", carry_wall_s, lane="shared", arrival=0.0, resources=dict(shared_host=1, exec_slot=1, block=blk))
        )
        init_deps.append("s1_carry")
        init_used += carry_wall_s
    prev_extra: tuple[str, ...] = tuple(init_deps)
    for idx, (pname, dur) in enumerate(extra_serial_phases):
        if dur <= 0:
            continue
        pid = f"s1_extra_{idx}_{pname}"
        segs.append(ScheduleSegment(pid, pname, dur, lane="shared", arrival=0.0, deps=prev_extra, resources=dict(shared_host=1, exec_slot=1)))
        prev_extra = (pid,)
        init_used += dur

    bf_remaining = max(0.0, float(backfill_wall_s))
    prev_bf: tuple[str, ...] = prev_extra
    wave_ids: list[tuple[str, float]] = []
    bf_ids: list[str] = []

    for r in range(num_scans):
        scan_arrival = float(r) * scan_period_p
        next_epoch = float(r + 1) * scan_period_p
        epoch_used = init_used if r == 0 else 0.0

        scan_id = f"s1_scan_{r}"
        segs.append(
            ScheduleSegment(
                scan_id,
                "full_scan",
                scan_duration_f,
                lane="shared",
                arrival=scan_arrival,
                resources=dict(shared_host=1, exec_slot=1),
            )
        )
        epoch_used += scan_duration_f

        if r % rounds_per_day == 0:
            day_idx = r // rounds_per_day
            if day_idx < days and daily_arrival_wall_s > 0:
                wave_arr = float(day_idx) * 86400.0
                wid = f"s1_inc_day_{day_idx}"
                segs.append(
                    ScheduleSegment(
                        wid,
                        "daily_arrival",
                        daily_arrival_wall_s,
                        lane="shared",
                        arrival=wave_arr,
                        resources=dict(shared_host=1, exec_slot=1, block=blk),
                    )
                )
                wave_ids.append((wid, wave_arr))
                epoch_used += daily_arrival_wall_s

        # Drain as much backfill as fits in this epoch's spare capacity (yielding at epoch boundary);
        # on the final epoch, place all remaining backfill so any overflow past 7 days is exposed.
        if bf_remaining > EPS:
            spare = max(0.0, (next_epoch - scan_arrival) - epoch_used)
            slice_dur = bf_remaining if r == num_scans - 1 else min(bf_remaining, spare)
            if slice_dur > EPS:
                bf_id = f"s1_bf_{r}"
                segs.append(
                    ScheduleSegment(
                        bf_id,
                        "backfill_slice",
                        slice_dur,
                        lane="shared",
                        arrival=scan_arrival,
                        deps=prev_bf,
                        resources=dict(shared_host=1, exec_slot=1, block=blk),
                    )
                )
                prev_bf = (bf_id,)
                bf_ids.append(bf_id)
                bf_remaining = max(0.0, bf_remaining - slice_dur)

    sched = build_schedule(segs, capacities=caps, gpu_windows=gpu_windows)
    by_id = {p["id"]: p for p in sched.get("placed") or []}
    total_active = sum(s.duration_u for s in segs)
    bf_done = by_id[bf_ids[-1]]["end"] if (bf_ids and bf_ids[-1] in by_id) else 0.0
    wave_latencies = [
        dict(id=wid, arrival=arr, start=by_id[wid]["start"], end=by_id[wid]["end"], latency_s=by_id[wid]["end"] - arr)
        for wid, arr in wave_ids
        if wid in by_id
    ]
    return dict(
        feasible=sched["feasible"],
        audit=sched.get("audit"),
        total_active_work_s=total_active,
        backfill_completion_s=bf_done,
        concurrent_7d_makespan_s=sched["makespan"],
        worst_daily_wave_latency_s=max((w["latency_s"] for w in wave_latencies), default=0.0),
        daily_waves=wave_latencies,
        placed_count=len(by_id),
    )


def schedule_s2_per_item(
    *,
    P: float,
    F: float,
    arrivals_wall_s: float,
    blocking_s: float = 0.0,
    extra_serial_phases: list[tuple[str, float]] | None = None,
    blocks_global: int = 4,
    blocks_per_job: int = 2,
) -> dict[str, Any]:
    """Explicit S2 per-item worst-case discovery-to-commit timeline: P -> F -> blocking -> overhead -> drain."""
    extra_serial_phases = extra_serial_phases or []
    caps = dict(shared_host=1, block=max(1, blocks_global))
    blk = min(max(1, blocks_per_job), max(1, blocks_global))
    segs: list[ScheduleSegment] = [
        ScheduleSegment("s2_wait_P", "scan_period_wait", P, lane="shared", arrival=0.0),
        ScheduleSegment("s2_scan_F", "full_scan_handover", F, lane="shared", deps=("s2_wait_P",), resources=dict(shared_host=1)),
    ]
    prev = ("s2_scan_F",)
    if blocking_s > 0:
        segs.append(ScheduleSegment("s2_blocking", "in_flight_blocking", blocking_s, lane="shared", deps=prev, resources=dict(shared_host=1)))
        prev = ("s2_blocking",)
    for idx, (pname, dur) in enumerate(extra_serial_phases):
        if dur <= 0:
            continue
        pid = f"s2_extra_{idx}_{pname}"
        segs.append(ScheduleSegment(pid, pname, dur, lane="shared", deps=prev, resources=dict(shared_host=1)))
        prev = (pid,)
    if arrivals_wall_s > 0:
        segs.append(
            ScheduleSegment(
                "s2_drain",
                "arrival_batch_drain",
                arrivals_wall_s,
                lane="shared",
                deps=prev,
                resources=dict(shared_host=1, block=blk),
            )
        )
        prev = ("s2_drain",)
    sched = build_schedule(segs, capacities=caps)
    by_id = {p["id"]: p for p in sched.get("placed") or []}
    scan_end = by_id["s2_scan_F"]["end"] if "s2_scan_F" in by_id else P + F
    t_sched = max(0.0, (sched["makespan"] or 0.0) - scan_end)
    return dict(
        feasible=sched["feasible"],
        audit=sched.get("audit"),
        P=P,
        F=F,
        T_scheduled=t_sched,
        P_plus_F_plus_T_scheduled=sched["makespan"],
        placed=sched.get("placed") or [],
    )


def backcheck_windows(
    observed_windows: list[dict[str, Any]],
    *,
    batch_size: int,
    u_shared_batch: float,
    u_model_batch: float,
    u_shared_tail: float | None = None,
    u_model_tail: float | None = None,
    tail_max_covered_n: int | None = None,
    clock_error_s: float = 0.0,
    phases_lane_0: list[BatchPhase] | None = None,
    tail_phases_lane_0: list[BatchPhase] | None = None,
) -> dict[str, Any]:
    """Recompute every held-out observed window with the single-card segmented schedule and detect underestimates.

    Returns `ok=False` whenever ZERO valid windows were checked (never pass on missing window evidence!).
    """
    checks: list[dict[str, Any]] = []
    underestimated: list[dict[str, Any]] = []
    for idx, win in enumerate(observed_windows):
        n = int(win.get("n") or 0)
        obs = float(win.get("wall") or win.get("elapsed") or 0.0)
        label = str(win.get("label") or f"win_{idx}")
        if n <= 0 or obs <= 0:
            continue
        sched = expand_workload_schedule(
            name=label,
            total_items=n,
            batch_size=batch_size,
            u_shared_batch=u_shared_batch,
            u_model_batch=u_model_batch,
            u_shared_tail=u_shared_tail,
            u_model_tail=u_model_tail,
            tail_max_covered_n=tail_max_covered_n,
            clock_error_s=clock_error_s,
            dual_pair=False,
            phases_lane_0=phases_lane_0,
            tail_phases_lane_0=tail_phases_lane_0,
        )
        pred = sched["wall_s"]
        ok = pred + EPS >= obs
        entry = dict(label=label, n=n, observed_s=obs, scheduled_u_s=pred, margin_s=pred - obs, ok=ok)
        checks.append(entry)
        if not ok:
            underestimated.append(entry)
    if not checks:
        return dict(
            checked=0,
            passed=0,
            ok=False,
            reason="no_windows_checked",
            underestimated=[],
            checks=[],
        )
    return dict(
        checked=len(checks),
        passed=len(checks) - len(underestimated),
        ok=not underestimated,
        underestimated=underestimated,
        checks=checks,
    )
