"""M4 §11.2–11.4 capacity recording, tracing, segmented schedule, replay and billing tests.

Uses exclusively public repository files, local invented listings, and local synthetic images.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from product_intel.replay_bundle import ReplayBundle
from product_intel.v4_profile import V4_VISUAL_PROFILE_DIR, load_v4_bundle_from_dir
from scripts.m3_capacity import driver, source
from scripts.m3_capacity.__main__ import parser, record
from scripts.m3_capacity.bill import calculate, pair_calendar, report, summarize
from scripts.m3_capacity.evidence import visual_funnel_and_pv
from scripts.m3_capacity.offline import replay
from scripts.m3_capacity.schedule import (
    RateLimit,
    ScheduleSegment,
    backcheck_windows,
    build_schedule,
    counterexample_two_jobs,
    expand_workload_schedule,
    session_interruption_bounds,
    verify_schedule,
)
from scripts.m3_capacity.smoke import (
    build_synthetic_m4_bill_fixture,
    check_m4_schedule_and_budget,
    endpoint,
    fixture_m4,
)


# ---------------------------------------------------------------------------
# 1. §11.3 Worked Counterexamples & Schedule Verifier
# ---------------------------------------------------------------------------


def test_section_11_3_counterexample_exclusive_14_shared_18_legacy_12():
    excl = counterexample_two_jobs(shared_quota=False, phase_barrier=True)
    shared = counterexample_two_jobs(shared_quota=True, phase_barrier=True)
    shared_no_barrier = counterexample_two_jobs(shared_quota=True, phase_barrier=False)

    assert excl["scheduled_s"] == 14.0
    assert excl["serial_s"] == 18.0
    assert excl["audit"]["ok"] is True

    assert shared["scheduled_s"] == 18.0
    assert shared["serial_s"] == 18.0
    assert shared["legacy_flawed_s"] == 12.0
    assert shared["scheduled_s"] > shared["legacy_flawed_s"]
    assert shared["audit"]["ok"] is True

    # Even without phase barriers, serialized quota + initial prep + final commit >= 14s (never 12s).
    assert shared_no_barrier["scheduled_s"] == 14.0
    assert shared_no_barrier["scheduled_s"] > shared_no_barrier["legacy_flawed_s"]
    assert shared_no_barrier["audit"]["ok"] is True


def test_schedule_cross_segment_holds_rate_limits_and_gpu_calendars():
    # Two jobs compete for 1 block slot held across prep -> gpu -> commit, plus a rate limit.
    segs = [
        ScheduleSegment("a_prep", "prep", 1.0, lane="pair_0", resources={"cpu": 1}, hold_group="blk_a", hold_resources={"block": 1}),
        ScheduleSegment("a_gpu", "gpu", 3.0, lane="pair_0", deps=("a_prep",), resources={"pair_0": 1}, rate_limits=("api",), requires_gpu=True),
        ScheduleSegment("a_commit", "commit", 1.0, lane="pair_0", deps=("a_gpu",), resources={"cpu": 1}, release_group="blk_a"),
        ScheduleSegment("b_prep", "prep", 1.0, lane="pair_1", resources={"cpu": 1}, hold_group="blk_b", hold_resources={"block": 1}),
        ScheduleSegment("b_gpu", "gpu", 3.0, lane="pair_1", deps=("b_prep",), resources={"pair_1": 1}, rate_limits=("api",), requires_gpu=True),
        ScheduleSegment("b_commit", "commit", 1.0, lane="pair_1", deps=("b_gpu",), resources={"cpu": 1}, release_group="blk_b"),
    ]
    res = build_schedule(
        segs,
        capacities={"cpu": 1, "block": 1, "pair_0": 1, "pair_1": 1},
        rate_limits={"api": RateLimit(limit=1, period_s=6.0)},
        gpu_windows={"pair_0": [(0.0, 20.0)], "pair_1": [(0.0, 20.0)]},
    )
    assert res["feasible"] is True and res["audit"]["ok"] is True
    by_id = {p["id"]: p for p in res["placed"]}
    # Block hold prevents b_prep from starting before a_commit finishes at t=5.0.
    assert by_id["a_commit"]["end"] == 5.0
    assert by_id["b_prep"]["start"] == 5.0
    # Rate limit (1 per 6s) delays b_gpu from t=6.0 to t=7.0 (1.0 + 6.0).
    assert by_id["b_gpu"]["start"] == 7.0
    assert "rate_limit:api" in by_id["b_gpu"]["wait_reasons"]
    assert by_id["b_commit"]["end"] == 11.0


def test_schedule_verifier_catches_causality_capacity_and_calendar_violations():
    segs = [
        ScheduleSegment("s1", "prep", 2.0, resources={"r": 1}, requires_gpu=True, gpu_lane="p0"),
        ScheduleSegment("s2", "gpu", 2.0, deps=("s1",), resources={"r": 1}, requires_gpu=True, gpu_lane="p0"),
    ]
    # Deliberately overlap s1 and s2 and put s2 outside GPU ready window [0, 3].
    from scripts.m3_capacity.schedule import PlacedSegment

    bad = {
        "s1": PlacedSegment("s1", "prep", "shared", 0.0, 2.0, 2.0, 0.0, 0.0, (), {"r": 1}),
        "s2": PlacedSegment("s2", "gpu", "shared", 1.0, 3.5, 2.0, 2.0, 0.0, (), {"r": 1}),
    }
    audit = verify_schedule(segs, bad, capacities={"r": 1}, gpu_windows={"p0": [(0.0, 3.0)]})
    assert audit["ok"] is False
    assert any(e.startswith("causality_violation") for e in audit["errors"])
    assert any(e.startswith("capacity_violation") for e in audit["errors"])
    assert any(e.startswith("duration_violation") for e in audit["errors"])
    assert any(e.startswith("calendar_window_violation") for e in audit["errors"])


def test_session_interruption_bounds_and_infeasible_short_session():
    ok = session_interruption_bounds(100.0, budget=200.0, startup_l=10.0, usable_a=40.0, gap_g=5.0, redo_j=10.0)
    # A=40, J=10 => net 30/session; W-A=60 => n = ceil(60/30) = 2; wall = 10 + 100 + 2*(5+10) = 140
    assert ok["feasible"] is True
    assert ok["count"] == 2
    assert ok["wall"] == 140.0
    assert ok["delta_before_swaps"] == 90.0
    assert ok["tolerable_total_gap"] == 70.0
    assert ok["max_tolerable_swaps"] == 6

    infeasible = session_interruption_bounds(100.0, budget=200.0, startup_l=10.0, usable_a=10.0, gap_g=5.0, redo_j=10.0)
    assert infeasible["feasible"] is False and infeasible["wall"] is None and infeasible["reason"] == "usable_session_le_redo"


def test_expand_workload_fixed_lane_split_and_backcheck_underestimate():
    # Odd total items -> lane 0 gets +1 item, straggler difference explicitly reported.
    exp = expand_workload_schedule(
        name="odd",
        total_items=513,
        batch_size=256,
        u_shared_batch=10.0,
        u_model_batch=50.0,
        u_shared_tail=2.0,
        u_model_tail=5.0,
        tail_max_covered_n=16,
        dual_pair=True,
        pair_isolated=True,
    )
    assert exp["lanes"]["lane_0"]["items"] == 257
    assert exp["lanes"]["lane_1"]["items"] == 256
    assert exp["effective_parallel"] is True and not exp["degraded_to_serial"]
    # Paired full round: 2*10 + max(50,50) = 70; residual tail on lane 0: 2 + 5 = 7 (since tail_n=1 <= 16).
    assert abs(exp["wall_s"] - 77.0) < 1e-6

    # Backcheck detects underestimation immediately!
    bc = backcheck_windows(
        [dict(label="slow_win", n=256, wall=75.0), dict(label="ok_win", n=256, wall=55.0)],
        batch_size=256,
        u_shared_batch=10.0,
        u_model_batch=50.0,
    )
    assert bc["ok"] is False
    assert len(bc["underestimated"]) == 1 and bc["underestimated"][0]["label"] == "slow_win"


# ---------------------------------------------------------------------------
# 2. §11.2 Tracing Correlation (No 9B Collision), Per-Attempt Calls & Funnel
# ---------------------------------------------------------------------------


def test_summarize_correlates_9b_t_and_v_without_role_collision_and_checks_every_attempt(tmp_path):
    """T (ok) and V (HTTP 200 schema_error) in the same attempt must NOT overwrite each other."""
    rows = []

    def add(clock, event, **fields):
        rows.append(dict(t=clock, m=clock, part=1, event=event, **fields))

    add(1.0, "open", protocol="m4_v4.2", schema_version="v4.2", session="s1", primary="p", secondary="s", concurrency=4, free=100000)
    add(1.1, "begin", db=100)

    # Attempt 1 for rec-a: T succeeds, V returns HTTP 200 but schema_error (failed)!
    add(1.2, "start", id="rec-a", attempt=1)
    add(1.3, "register", id="rec-a", attempt=1, receipt=["t1", "kT"], receipt_ref="t1/kT", step="text_extract", ordinal=1, role="9B", digest="dT", elapsed=0.01)
    add(1.4, "response", id="rec-a", attempt=1, receipt=["t1", "kT"], receipt_ref="t1/kT", step="text_extract", ordinal=1, role="9B", kind="T", send=1.35, end=1.40, http=200, payload_has_image=False, pixels=0, input_tokens=100, output_tokens=50, finish_reason="stop", truncated=False)
    add(1.41, "receipt", id="rec-a", attempt=1, receipt=["t1", "kT"], receipt_ref="t1/kT", step="text_extract", ordinal=1, role="9B", tier="default", status="ok", elapsed=0.01)

    add(1.5, "register", id="rec-a", attempt=1, receipt=["t1", "kV"], receipt_ref="t1/kV", step="visual", ordinal=1, role="9B", digest="dV", elapsed=0.01)
    add(1.6, "response", id="rec-a", attempt=1, receipt=["t1", "kV"], receipt_ref="t1/kV", step="visual", ordinal=1, role="9B", kind="V", send=1.55, end=1.60, http=200, payload_has_image=True, pixels=100000, input_tokens=400, output_tokens=80, finish_reason="stop", truncated=False)
    add(1.61, "receipt", id="rec-a", attempt=1, receipt=["t1", "kV"], receipt_ref="t1/kV", step="visual", ordinal=1, role="9B", tier="default", status="failed", error_type="schema_error", elapsed=0.01)
    add(1.62, "complete", id="rec-a", attempt=1, status="failed", failed_step="visual", error="schema_error", category="FAILED", calls=dict(calls4bText=0, calls4bImage=0, calls9bText=1, calls9bVisual=1), slots=[], absent=[], missing=[], visual=dict(stage="visual", eligible_codes=["color"], slots={}, image=dict(status="attached", first_use="visual", reused=False)))
    add(1.7, "commit", kind="manifest", ids=["rec-a"], stats=dict(outcomes=["failed"], ledgerCommitWallMs=1.0, groupingCpuMs=2.0, earlyGroupingCpuMs=0.5))

    # Attempt 2 for rec-a (redo): succeeds with both T and V!
    add(2.0, "start", id="rec-a", attempt=2)
    add(2.1, "response", id="rec-a", attempt=2, receipt=["t2", "kT"], receipt_ref="t2/kT", step="text_extract", ordinal=1, role="9B", kind="T", send=2.05, end=2.10, http=200, payload_has_image=False, pixels=0, input_tokens=100, output_tokens=50, finish_reason="stop", truncated=False)
    add(2.11, "receipt", id="rec-a", attempt=2, receipt=["t2", "kT"], receipt_ref="t2/kT", step="text_extract", ordinal=1, role="9B", tier="default", status="ok", elapsed=0.01)
    add(2.2, "response", id="rec-a", attempt=2, receipt=["t2", "kV"], receipt_ref="t2/kV", step="visual", ordinal=1, role="9B", kind="V", send=2.15, end=2.20, http=200, payload_has_image=True, pixels=100000, input_tokens=400, output_tokens=80, finish_reason="stop", truncated=False)
    add(2.21, "receipt", id="rec-a", attempt=2, receipt=["t2", "kV"], receipt_ref="t2/kV", step="visual", ordinal=1, role="9B", tier="default", status="ok", redo="t1/kV", elapsed=0.01)
    add(2.22, "complete", id="rec-a", attempt=2, status="ok", category="箱包", calls=dict(calls4bText=0, calls4bImage=0, calls9bText=1, calls9bVisual=1), slots=["color"], absent=[], missing=["color"], visual=dict(stage="completed", eligible_codes=["color"], slots=dict(color=dict(part="bag_body", eligible=True, reason="absent", accepted=True, visual_reason="supported")), image=dict(status="attached", first_use="visual", reused=False)))
    add(2.3, "commit", kind="manifest", ids=["rec-a"], visual_applied={"rec-a": {"color": dict(applied=True, projection_reason="visual")}}, stats=dict(outcomes=["ok"], ledgerCommitWallMs=1.0, groupingCpuMs=2.5, earlyGroupingCpuMs=0.8))

    # Unknown archived in-flight receipt from a prior interrupted attempt
    add(2.4, "archive", job="j1", ref="t0/k0", call=dict(recordId="rec-a", status="unknown", step="visual", committed=False))
    add(2.5, "finish", total=1, failed=[], manual=[], debt=dict(n=0), db=120, bundle=50, free=99900)

    (tmp_path / "events.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    stage = summarize(
        tmp_path,
        dict(records=[dict(id="rec-a", layer="l1", image=True)]),
        allowed={"箱包": {"color"}},
        protocol="m4_v4.2",
    )
    assert stage["protocol"] == "m4_v4.2"
    assert stage["counts"]["over_calls"] == 0
    assert stage["counts"].get("payload_image_violations", 0) == 0
    # T had 2 ok responses (attempt 1 T was NOT overwritten by attempt 1 V failure!)
    assert stage["requests"]["types"]["T"]["n"] == 2 and stage["requests"]["types"]["T"]["ok"] == 2
    # V had 2 responses: 1 HTTP 200 parse fail (attempt 1) and 1 ok (attempt 2)
    assert stage["requests"]["types"]["V"]["n"] == 2 and stage["requests"]["types"]["V"]["ok"] == 1
    assert stage["requests"]["types"]["V"]["http200_parse_failed"] == 1
    assert stage["accounting"]["http200_parse_failed"] == 1
    assert stage["accounting"]["unknown_in_flight"] == 1
    assert stage["accounting"]["total_attempts"] == 2 and stage["accounting"]["first_attempts"] == 1
    assert abs(stage["timing"]["early_group_cpu"] - 0.0013) < 1e-6


def test_summarize_catches_earlier_attempt_over_calls_and_pure_text_image_leak(tmp_path):
    """Per-attempt check catches attempt 1 over-calls even if attempt 2 succeeds cleanly."""
    rows = [
        dict(t=1.0, m=1.0, part=1, event="open", protocol="m4_v4.2", schema_version="v4.2", session="s1", primary="p", secondary="s", concurrency=4, free=1000),
        dict(t=1.1, m=1.1, part=1, event="begin", db=10),
        # Pure T illegally carries payload_has_image=True!
        dict(t=1.2, m=1.2, part=1, event="response", id="x", attempt=1, receipt_ref="r/1", step="text_extract", ordinal=1, role="9B", kind="T", send=1.15, end=1.20, http=200, payload_has_image=True, pixels=50000, input_tokens=10, output_tokens=10),
        dict(t=1.21, m=1.21, part=1, event="receipt", id="x", attempt=1, receipt_ref="r/1", step="text_extract", ordinal=1, role="9B", tier="default", status="ok"),
        # Attempt 1 violates T+V <= 2 (calls9bText=2, calls9bVisual=1)
        dict(t=1.3, m=1.3, part=1, event="complete", id="x", attempt=1, status="failed", category="FAILED", calls=dict(calls4bText=0, calls4bImage=0, calls9bText=2, calls9bVisual=1), slots=[], absent=[], missing=[]),
        # Attempt 2 is clean
        dict(t=2.0, m=2.0, part=1, event="complete", id="x", attempt=2, status="ok", category="箱包", calls=dict(calls4bText=0, calls4bImage=0, calls9bText=1, calls9bVisual=0), slots=[], absent=[], missing=[]),
        dict(t=2.1, m=2.1, part=1, event="finish", total=1, failed=[], manual=[], debt=dict(n=0), db=12, bundle=5, free=999),
    ]
    (tmp_path / "events.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    stage = summarize(tmp_path, dict(records=[dict(id="x", layer="l1")]), protocol="m4_v4.2")
    assert stage["counts"]["over_calls"] == 1
    assert len(stage["call_violations"]) == 1 and stage["call_violations"][0]["attempt"] == 1
    assert stage["counts"]["payload_image_violations"] == 1


def test_first_attempt_pv_denominator_and_15_cell_funnel():
    planned = dict(
        records=[
            dict(id="r1", layer="l1", image=True),   # first attempt triggers V -> accepted & applied
            dict(id="r2", layer="l1", image=False),  # no image -> stays in pV denominator!
            dict(id="r3", layer="l1", image=True),   # failed at text_extract -> unknown_imaged!
            dict(id="r4", layer="l1", image=True),   # low_sharpness -> eligible, not quality_passed
        ]
    )
    first_attempts = {
        "r1": dict(id="r1", status="ok", category="箱包", calls=dict(calls9bText=1, calls9bVisual=1), missing=["color"], absent=[], visual=dict(stage="completed", slots=dict(color=dict(eligible=True, reason="absent", accepted=True, visual_reason="supported")), image=dict(status="attached", first_use="route", reused=True))),
        "r2": dict(id="r2", status="ok", category="箱包", calls=dict(calls9bText=1, calls9bVisual=0), missing=["color"], absent=[], visual=dict(stage="no_image", slots=dict(color=dict(eligible=True, reason="absent", accepted=False, visual_reason="no_image")), image=dict(status="not_attempted", reused=False))),
        "r3": dict(id="r3", status="failed", failed_step="text_extract", category="FAILED", calls=dict(calls9bText=1, calls9bVisual=0), missing=[], absent=[], visual=dict(stage="text_extract", slots={}, image=dict(status="not_attempted", reused=False))),
        "r4": dict(id="r4", status="ok", category="箱包", calls=dict(calls9bText=1, calls9bVisual=0), missing=["color"], absent=[], visual=dict(stage="low_sharpness", slots=dict(color=dict(eligible=True, reason="absent", accepted=False, visual_reason="low_sharpness")), image=dict(status="attached", first_use="visual", reused=False))),
    }
    # Add a redo attempt for r3 that DOES trigger V -> must count in redo_load, NOT first_attempt pV!
    all_attempts = [
        *first_attempts.values(),
        dict(id="r3", status="ok", category="箱包", calls=dict(calls9bText=1, calls9bVisual=1), missing=["color"], absent=[]),
    ]
    layers = {"l1": Counter()}
    funnel = visual_funnel_and_pv(
        planned,
        first_attempts,
        all_attempts,
        {"r1": {"color": dict(applied=True, projection_reason="visual")}},
        layers,
        {"箱包": {"color", "bag_style"}},
        None,
    )
    fa = funnel["first_attempt"]
    assert fa["n"] == 4 and fa["v_sent"] == 1 and fa["unknown_imaged"] == 1
    assert fa["pV"] == 0.25 and fa["pV_upper"] == 0.50
    assert funnel["redo_load"]["attempts"] == 1 and funnel["redo_load"]["V"] == 1
    assert funnel["image_stats"]["reused"] == 1
    cell = funnel["cells"]["箱包.color"]
    assert cell["category_ok"] == 3
    assert cell["eligible"] == 3
    assert cell["quality_passed"] == 1
    assert cell["sent"] == 1
    assert cell["answered"] == 1
    assert cell["applied"] == 1


# ---------------------------------------------------------------------------
# 3. M4 Billing & Dynamic Verdicts (Pass / Over / Unproven / Underestimate)
# ---------------------------------------------------------------------------


def test_m4_schedule_and_budget_gates():
    check_m4_schedule_and_budget()


def test_m4_physical_card_union_and_exclusive_vs_shared_hours():
    c_excl = dict(id="a100-1", type="A100", start=0.0, end=3600.0, exclusive=True, service="vllm")
    c_shared = dict(id="a100-1", type="A100", start=3600.0, end=5400.0, exclusive=False, service="proxy")
    sessions = [
        dict(id="s1", ready=10.0, **{"9B": c_excl, "4B": c_excl}),
        dict(id="s2", ready=3610.0, **{"9B": c_shared, "4B": c_shared}),
    ]
    spans = [dict(session="s1", start=20.0, end=100.0), dict(session="s2", start=3620.0, end=3700.0)]
    errors = []
    cal = pair_calendar(dict(topology="shared_a100", sessions=sessions), dict(stock=dict(spans=spans)), errors)
    # Co-resident 9B+4B on a100-1 counts once: 5400s = 1.5h total, 1.0h exclusive, 0.5h shared!
    assert cal["hours"] == {"a100-1": 1.5}
    assert cal["exclusive_hours"] == {"a100-1": 1.0}
    assert cal["shared_hours"] == {"a100-1": 0.5}
    assert any("独占凭据不足" in e for e in errors)


# ---------------------------------------------------------------------------
# 4. M4 CLI Guards, Small-Segment Pilot -> Incremental Resume, Crash Recovery
# ---------------------------------------------------------------------------


def test_m4_cli_forbids_legacy_probe_repair_and_m3_early_scan(tmp_path):
    candidate = Path("/tmp/m25perf/candidate.json")
    if not candidate.is_file():
        pytest.skip("Approved candidate snapshot unavailable")

    def run_cli(*argv):
        args = parser().parse_args(list(argv))
        args.work_dir.mkdir(parents=True, exist_ok=True)
        args.fixture = tmp_path / "fixture"
        args.fake_ids = ["m0"]
        record(args)

    # M4 v4.2 forbids legacy visual probe segment
    with pytest.raises(ValueError, match="visual probe"):
        run_cli("plan", "--visual", "--work-dir", str(tmp_path / "w1"), "--m2-release", str(candidate), "--segments", "visual")

    # M4 v4.2 forbids M3 early-scan deviation
    with pytest.raises(ValueError, match="forbidden in M4"):
        run_cli("run", "--visual", "--work-dir", str(tmp_path / "w2"), "--m2-release", str(candidate), "--segments", "scan", "--scan-start-now", "--deviation-ref", "m3-waiver")

    # M4 v4.2 forbids legacy 348f028 repair
    with pytest.raises(ValueError, match="not applicable to M4"):
        run_cli("run", "--visual", "--work-dir", str(tmp_path / "w3"), "--m2-release", str(candidate), "--segments", "cold", "--repair")

    # M4 v4.2 requires cycle >= 6
    with pytest.raises(ValueError, match="cycle needs at least 6"):
        run_cli("plan", "--visual", "--work-dir", str(tmp_path / "w4"), "--m2-release", str(candidate), "--segments", "cold", "--size", "cycle=4")


def test_m4_pilot_segment_crash_recovery_and_strict_offline_replay(tmp_path):
    """Run small segment first, simulate hard-exit crash with uncommitted prefix, recover, replay offline & bill."""
    candidate = Path("/tmp/m25perf/candidate.json")
    if not candidate.is_file():
        pytest.skip("Approved candidate snapshot unavailable")

    root = tmp_path / "m4_pilot"
    root.mkdir()
    fixture_dir = tmp_path / "fixture"

    with endpoint([]) as pictures, endpoint([]) as model:
        fake_ids = fixture_m4(fixture_dir, pictures)
        base_args = [
            "run", "--visual", "--work-dir", str(root), "--m2-release", str(candidate),
            "--primary-url", model + "/v1", "--secondary-url", model + "/v1",
            "--session", "pilot-1", "--concurrency", "4",
            "--size", "cold=6", "--size", "warm=6", "--size", "cycle=8", "--size", "interrupt=36",
            "--size", "stock=40", "--size", "daily=10", "--size", "stress=10", "--size", "burst=10", "--size", "insert=20",
            "--size", "c4=8", "--size", "c8=8", "--size", "c16=8",
        ]
        # Step 1: Freeze & run only small `cold` segment first
        a1 = parser().parse_args([*base_args, "--segments", "cold"])
        a1.fixture, a1.fake_ids = fixture_dir, fake_ids
        record(a1)
        plan_sha_1 = source.sha(root / "plan.json")
        assert (root / "cold" / "0001" / "done.json").is_file()
        assert not (root / "warm").exists()

        # Step 2: Simulate a hard crash in `warm/0001` leaving an unsealed `events.db` with an uncommitted prefix!
        warm_dir = root / "warm" / "0001"
        warm_dir.mkdir(parents=True)
        plan = source.read(root / "plan.json")
        first_warm_id = plan["segments"]["warm"]["records"][0]["id"]
        with closing(ReplayBundle.open_for_record(warm_dir / "events.db")) as crash_bundle:
            # Bind minimal visual_run via a quick uncommitted attempt using the real profile
            from product_intel.v4_engine import bind_visual_bundle
            from product_intel.v4_m2_release import load_m2_release
            from product_intel.v4_profile import compile_v4_bundle

            comp = compile_v4_bundle(source.read(root / "profile.json"))
            rel = load_m2_release(candidate, profile=comp)
            settings = dict(
                defaultModel=dict(model=driver.MODELS["9B"], enablePrefixCacheOrdering=True),
                advancedModel=dict(model=driver.MODELS["4B"], enabled=True, enableThinking=False, enablePrefixCacheOrdering=True),
            )
            bind_visual_bundle(crash_bundle, comp, rel, settings, images=True)
            with crash_bundle.record_scope(first_warm_id, input_record={"id": first_warm_id}, auto_commit=False) as ctx:
                ctx.stage_event(event_kind="llm", logical_call="v4.text_extract", payload={"simulated_crash_prefix": True})
            # Exit WITHOUT commit_record or seal_manifest (simulating SIGKILL!)

        # Step 3: Resume `warm` using the EXACT same frozen identity -> preserves crash backup & completes!
        a2 = parser().parse_args([*base_args, "--segments", "warm"])
        a2.fixture, a2.fake_ids = fixture_dir, fake_ids
        record(a2)
        assert source.sha(root / "plan.json") == plan_sha_1
        assert (warm_dir / "crash-part-0001.db").is_file()
        assert (warm_dir / "done.json").is_file()
        # Verify the uncommitted crash prefix is STILL preserved in visual_attempts (attempt 1 unfinished, attempt 2 committed)!
        with closing(ReplayBundle.open_readonly(warm_dir / "events.db", verify=True)) as ro:
            rows = ro._open_ro().execute(
                "SELECT attempt_id, finished_at FROM visual_attempts WHERE record_id=? ORDER BY attempt_id",
                (first_warm_id,),
            ).fetchall()
            assert len(rows) == 2
            assert rows[0]["finished_at"] is None  # uncommitted crash prefix preserved!
            assert rows[1]["finished_at"] is not None

    # Step 4: Strict offline network-disabled replay of both segments + single-segment billing
    replay_args = SimpleNamespace(work_dir=root, profile_json=None, m2_release=candidate, segments="cold,warm")
    asyncio.run(replay(replay_args))
    out = report(root, None, None, segments=["cold", "warm"])
    assert (root / "segment-cold.json").is_file() and (root / "segment-warm.json").is_file()
    assert out["stages"]["cold"]["counts"]["over_calls"] == 0
    assert out["stages"]["warm"]["counts"]["over_calls"] == 0
    assert out["stages"]["cold"]["requests"]["types"]["V"]["ok"] > 0


# ---------------------------------------------------------------------------
# 5. M4 3B Rework: Missing-Evidence Counterexamples, 14/18/12 via Real Bill,
#    Calendar Integrity, Transport Failures, New Input Versions & Funnel Split
# ---------------------------------------------------------------------------


def test_m4_missing_evidence_counterexamples_never_pass():
    """Every missing/forged evidence case MUST fail to reach '条件达标' and avoid double-counting."""
    plan, stages, calendar, _, _ = build_synthetic_m4_bill_fixture()
    base = calculate(plan, stages, calendar)
    assert base["S1"]["verdict"] == "达标" and base["S2"]["verdict"] == "达标"
    assert base["spec"]["S1"]["verdict"] == "条件达标" and base["spec"]["S2"]["verdict"] == "条件达标"
    # Calibration stages are reported separately from formal capacity bounds.
    assert set(base["inputs"]["calibration"]) == {"c4", "c8", "c16"}

    # (a) Deleting stock.batch_windows -> backcheck checked==0 -> "未证实"
    no_bw = dict(stages, stock=dict(stages["stock"], batch_windows=[]))
    c_no_bw = calculate(plan, no_bw, calendar)
    assert c_no_bw["inputs"]["stream_bounds"]["stock"]["backcheck"]["checked"] == 0
    assert c_no_bw["inputs"]["stream_bounds"]["stock"]["backcheck"]["ok"] is False
    assert c_no_bw["S1"]["verdict"] == "未证实" and c_no_bw["spec"]["S1"]["verdict"] == "未证实"

    # (b) Boolean independent_endpoints=True + arbitrary basis string without dual_pair_evidence -> serial & "未证实"
    bool_cal = dict(
        calendar,
        dual_pair_evidence=None,
        dual_pair_isolation=dict(independent_endpoints=True, shared_quota_limit=None, basis="unverified-claim"),
    )
    c_bool = calculate(plan, stages, bool_cal)
    assert c_bool["spec"]["S1"]["degraded_to_serial"] is True
    assert c_bool["spec"]["S1"]["verdict"] == "未证实" and c_bool["spec"]["S2"]["verdict"] == "未证实"
    assert c_bool["spec"]["S1"]["subtotal"] + 1e-6 >= c_bool["S1"]["subtotal"]

    # (c) sessions.ready later than recorded span start -> "未证实"
    late_sessions = [dict(s) for s in calendar["sessions"]]
    late_sessions[0] = dict(late_sessions[0], ready=100.0)  # span starts at 6.0 < 100.0!
    c_late = calculate(plan, stages, dict(calendar, sessions=late_sessions))
    assert c_late["S1"]["verdict"] == "未证实" and c_late["spec"]["S1"]["verdict"] == "未证实"
    assert any("就绪时刻晚于" in g for g in c_late["S1"]["evidence_gaps"])

    # (d) scan_interval=60 and measured scan start-to-start=60 -> "未证实" (M4 requires >= 43200s!)
    plan_60 = dict(plan, identity=dict(plan["identity"], scan_interval=60))
    stages_60 = dict(stages, scan=dict(stages["scan"], scans=[dict(s=1.0, F=20.0, n=600000), dict(s=61.0, F=30.0, n=600000)]))
    c_60 = calculate(plan_60, stages_60, calendar)
    assert c_60["S2"]["verdict"] == "未证实" and c_60["spec"]["S2"]["verdict"] == "未证实"
    assert any("43200" in g for g in c_60["S2"]["evidence_gaps"])

    # (e) Deleting ALL pixel evidence -> "未证实"
    no_px_stages = {}
    for k, st in stages.items():
        st_copy = dict(st)
        st_copy["visual"] = dict(st["visual"], max_pixels=0, v_with_pixels=0, v_missing_pixels=60)
        types_copy = {tk: dict(tv, max_pixels=0) for tk, tv in st["requests"]["types"].items()}
        st_copy["requests"] = dict(st["requests"], types=types_copy)
        no_px_stages[k] = st_copy
    c_no_px = calculate(plan, no_px_stages, calendar)
    assert c_no_px["S1"]["verdict"] == "未证实" and c_no_px["spec"]["S1"]["verdict"] == "未证实"
    assert any("大像素" in g for g in c_no_px["S1"]["evidence_gaps"])

    # (f) shared_quota_limit=1 -> spec degrades to serial & MUST be "未证实" (NEVER "条件达标")
    ev_q1 = dict(
        calendar["dual_pair_evidence"],
        shared_quota=dict(calendar["dual_pair_evidence"]["shared_quota"], concurrency_limit=1),
    )
    c_q1 = calculate(plan, stages, dict(calendar, dual_pair_evidence=ev_q1))
    assert c_q1["spec"]["S1"]["degraded_to_serial"] is True
    assert c_q1["spec"]["S1"]["verdict"] == "未证实" and c_q1["spec"]["S2"]["verdict"] == "未证实"

    # (g) blocking 10 -> 200 (+190s) and maintenance 1 -> 101 (+100s) MUST NOT double-count!
    cal_b200 = dict(calendar, extra_seconds=dict(calendar["extra_seconds"], blocking=200.0))
    c_b200 = calculate(plan, stages, cal_b200)
    assert abs((c_b200["S2"]["T_scheduled"] - base["S2"]["T_scheduled"]) - 190.0) < 1e-6
    assert abs((c_b200["spec"]["S2"]["T_scheduled"] - base["spec"]["S2"]["T_scheduled"]) - 190.0) < 1e-6
    assert abs((c_b200["S2"]["subtotal"] - base["S2"]["subtotal"]) - 190.0) < 1e-6
    assert abs((c_b200["S1"]["subtotal"] - base["S1"]["subtotal"]) - 190.0) < 1e-6
    assert abs((c_b200["spec"]["S1"]["subtotal"] - base["spec"]["S1"]["subtotal"]) - 190.0) < 1e-6

    cal_m101 = dict(calendar, extra_seconds=dict(calendar["extra_seconds"], maintenance=101.0))
    c_m101 = calculate(plan, stages, cal_m101)
    assert abs((c_m101["S2"]["T_scheduled"] - base["S2"]["T_scheduled"]) - 100.0) < 1e-6
    assert abs((c_m101["S1"]["subtotal"] - base["S1"]["subtotal"]) - 100.0) < 1e-6

    # (h) Formal stream using inflated calibration cap (9B capacity=16 > normal cap 8) -> "未证实"
    bad_cap_stock = dict(
        stages["stock"],
        resources=dict(stages["stock"]["resources"], **{"9B": dict(capacities=[16], max_capacity=16, peak_active=16)}),
    )
    c_cap = calculate(plan, dict(stages, stock=bad_cap_stock), calendar)
    assert c_cap["S1"]["verdict"] == "未证实" and c_cap["spec"]["S1"]["verdict"] == "未证实"
    assert any("超正常调度器可兑现上限" in g for g in c_cap["S1"]["evidence_gaps"])


def test_m4_requires_session_spans_and_evidence_for_used_resources():
    plan, stages, calendar, _, _ = build_synthetic_m4_bill_fixture()
    stock = stages["stock"]
    del stock["spans"]
    del stock["resources"]["4B"]
    del stock["resources"]["9B"]["max_capacity"]
    stock["resources"]["block"]["peak_active"] = 0
    # Downloaded but rejected by the image quality gate before sending any pixels.
    daily = stages["daily"]
    daily["requests"] = dict(types={"T": stock["requests"]["types"]["T"]}, downloads={"n": 1})
    del daily["resources"]["image"]
    del daily["resources"]["4B"]
    result = calculate(plan, stages, calendar)
    gaps = result["S1"]["evidence_gaps"]
    assert "stock 缺实测会话时序" in gaps
    for resource in ("4B", "9B", "block"):
        assert any(f"stock 资源 {resource} " in gap for gap in gaps)
    assert any("daily 资源 image " in gap for gap in gaps)
    assert not any("daily 资源 4B " in gap for gap in gaps)
    assert result["S1"]["verdict"] == result["spec"]["S1"]["verdict"] == "未证实"


def test_m4_rejects_unbound_isolated_batches_and_invalid_shared_digest():
    plan, stages, calendar, _, _ = build_synthetic_m4_bill_fixture()
    evidence = calendar["dual_pair_evidence"]
    del stages["stock"]["sha256"]
    evidence["shared_contention"]["evidence_sha256"] = "placeholder"
    del evidence["shared_contention"]["scan_contention_factor"]
    result = calculate(plan, stages, calendar)
    errors = result["inputs"]["dual_pair_evidence_audit"]["errors"]
    assert any("stock 原始 events.jsonl SHA-256 不符" in message for message in errors)
    assert any("evidence_sha256" in message for message in errors)
    assert any("核漏竞争系数" in message for message in errors)
    assert result["spec"]["S1"]["degraded_to_serial"]
    assert result["spec"]["S2"]["verdict"] == "未证实"


def test_m4_report_binds_claims_to_calendar_sibling_file(tmp_path, monkeypatch):
    plan, stages, calendar, _, _ = build_synthetic_m4_bill_fixture()
    plan["identity"].update(profile="synthetic", record_db="events.db")
    source.save(tmp_path / "plan.json", plan)
    (tmp_path / "plan.sha256").write_text(source.sha(tmp_path / "plan.json"))
    for name in stages:
        folder = tmp_path / name / "0001"
        folder.mkdir(parents=True)
        (folder / "done.json").touch()

    def summary(folder, *args, **kwargs):
        return stages[folder.parent.name]

    monkeypatch.setattr("scripts.m3_capacity.bill.summarize", summary)
    directory = tmp_path / "evidence"
    directory.mkdir()
    path = directory / "shared-contention.json"
    claim = calendar["dual_pair_evidence"]["shared_contention"]
    measured = dict(claim, command="synthetic")
    del measured["evidence_sha256"]

    def recalculate():
        source.save(directory / "calendar.json", calendar)
        return report(tmp_path, str(directory / "calendar.json"))["spec"]["S1"]

    assert recalculate()["verdict"] == "未证实"
    source.save(path, measured)
    claim["evidence_sha256"] = source.sha(path)
    assert recalculate()["verdict"] == "条件达标"
    path.write_bytes(path.read_bytes() + b" ")
    assert recalculate()["degraded_to_serial"]
    claim["evidence_sha256"] = source.sha(path)
    claim["dual_stream_shared_s"] /= 2
    assert recalculate()["verdict"] == "未证实"
    path.write_text("invalid JSON")
    claim["evidence_sha256"] = source.sha(path)
    assert recalculate()["degraded_to_serial"]


def test_real_bill_entry_satisfies_section_11_3_14_18_12_counterexample():
    """The REAL `calculate()` entry must produce 14s (exclusive), 18s (shared_quota=1 / serial), > 12s (flawed)."""
    plan, stages, calendar, make_stage, _ = build_synthetic_m4_bill_fixture(
        per_item_shared=3.0, per_item_model=6.0, population=2, blocking_s=0.0
    )
    # Build 2-item asymmetric §11.3 workload: A=(1,4,1,2,1)=9s, B=(1,2,1,4,1)=9s
    p0_phases = [
        dict(kind="prep", domain="shared", duration_s=1.0, barrier=True),
        dict(kind="T", domain="model", duration_s=4.0, barrier=True),
        dict(kind="vprep", domain="shared", duration_s=1.0, barrier=True),
        dict(kind="V", domain="model", duration_s=2.0, barrier=True),
        dict(kind="commit", domain="shared", duration_s=1.0, barrier=True),
    ]
    p1_phases = [
        dict(kind="prep", domain="shared", duration_s=1.0, barrier=True),
        dict(kind="T", domain="model", duration_s=2.0, barrier=True),
        dict(kind="vprep", domain="shared", duration_s=1.0, barrier=True),
        dict(kind="V", domain="model", duration_s=4.0, barrier=True),
        dict(kind="commit", domain="shared", duration_s=1.0, barrier=True),
    ]
    iso_batches = []
    for sname in ("stock", "daily", "stress", "insert", "burst"):
        iso_batches.append(
            dict(stream=sname, lane="pair_0", batch_n=1, wall_s=9.0, source_stage=sname, source_events_sha256=stages[sname]["sha256"], phases=p0_phases)
        )
        iso_batches.append(
            dict(stream=sname, lane="pair_1", batch_n=1, wall_s=9.0, source_stage=sname, source_events_sha256=stages[sname]["sha256"], phases=p1_phases)
        )
    ev = dict(
        calendar["dual_pair_evidence"],
        isolated_batches=iso_batches,
        shared_contention=dict(
            calendar["dual_pair_evidence"]["shared_contention"],
            sample_items=2,
            single_stream_shared_s=3.0,
            dual_stream_shared_s=6.0,
        ),
    )
    cal = dict(calendar, clock_error_s=0.0, extra_seconds={}, dual_pair_evidence=ev)

    # 1. Exclusive 2-pair -> 14.0s vs single-card serial 18.0s (legacy flawed = 12.0s)
    res_excl = calculate(plan, stages, cal)
    assert abs(res_excl["S1"]["parts"]["backfill"] - 18.0) < 1e-6
    assert abs(res_excl["spec"]["S1"]["parts"]["backfill"] - 14.0) < 1e-6
    assert res_excl["spec"]["S1"]["parts"]["backfill"] > 12.0

    # 2. Shared quota = 1 with phase barrier -> 18.0s AND degraded to serial & "未证实"
    ev_q1 = dict(ev, shared_quota=dict(ev["shared_quota"], concurrency_limit=1), phase_barrier=True)
    res_q1 = calculate(plan, stages, dict(cal, dual_pair_evidence=ev_q1))
    assert abs(res_q1["spec"]["S1"]["parts"]["backfill"] - 18.0) < 1e-6
    assert res_q1["spec"]["S1"]["degraded_to_serial"] is True
    assert res_q1["spec"]["S1"]["verdict"] == "未证实"


def test_isolated_batch_mismatch_contention_uplift_rate_limits_and_concurrent_s1_overflow():
    """Mismatched raw evidence degrades to serial; contention/downtime uplift P/F; arrival overflow caught."""
    plan, stages, calendar, _, _ = build_synthetic_m4_bill_fixture()

    # 1. Mismatched events SHA-256 -> degrades to serial & "未证实"
    bad_sha_batches = [
        dict(b, source_events_sha256="forged-sha") if b["stream"] == "stock" else b
        for b in calendar["dual_pair_evidence"]["isolated_batches"]
    ]
    c_bad_sha = calculate(plan, stages, dict(calendar, dual_pair_evidence=dict(calendar["dual_pair_evidence"], isolated_batches=bad_sha_batches)))
    assert c_bad_sha["spec"]["S1"]["degraded_to_serial"] is True
    assert c_bad_sha["spec"]["S1"]["verdict"] == "未证实"
    assert any("SHA-256 不符" in g for g in c_bad_sha["spec"]["S1"]["evidence_gaps"])

    # 2. Claiming model duration > raw GPU union ceiling -> degrades to serial & "未证实"
    over_model_batches = [
        dict(
            b,
            phases=[
                dict(kind="prep", domain="shared", duration_s=256 * 0.01, barrier=True),
                dict(kind="T", domain="model", duration_s=256 * 0.24, barrier=True),
            ],
        )
        if b["stream"] == "stock"
        else b
        for b in calendar["dual_pair_evidence"]["isolated_batches"]
    ]
    c_over_m = calculate(plan, stages, dict(calendar, dual_pair_evidence=dict(calendar["dual_pair_evidence"], isolated_batches=over_model_batches)))
    assert c_over_m["spec"]["S1"]["degraded_to_serial"] is True
    assert c_over_m["spec"]["S1"]["verdict"] == "未证实"
    assert any("模型段" in g for g in c_over_m["spec"]["S1"]["evidence_gaps"])

    # 3. Super-linear dual-stream shared contention (3x single vs 2x linear -> 1.5x uplift) + scan downtime
    sc_high = dict(
        calendar["dual_pair_evidence"]["shared_contention"],
        dual_stream_shared_s=calendar["dual_pair_evidence"]["shared_contention"]["single_stream_shared_s"] * 3.0,
        scan_handover_overhead_s=25.0,
    )
    cal_cont = dict(
        calendar,
        scan_downtime_s=40.0,
        scan_start_delay_s=15.0,
        dual_pair_evidence=dict(calendar["dual_pair_evidence"], shared_contention=sc_high),
    )
    base = calculate(plan, stages, calendar)
    c_cont = calculate(plan, stages, cal_cont)
    assert c_cont["inputs"]["dual_pair_evidence_audit"]["shared_uplift"] == pytest.approx(1.5)
    assert c_cont["spec"]["S1"]["parts"]["backfill"] > base["spec"]["S1"]["parts"]["backfill"]
    assert c_cont["S2"]["F"] == pytest.approx(base["S2"]["F"] + 40.0)
    assert c_cont["spec"]["S2"]["F"] == pytest.approx(30.0 * 1.5 + 25.0 + 40.0)

    # 4. S1 arrival-order check catches a daily arrival wave > 86400s even if backfill is tiny!
    from scripts.m3_capacity.schedule import schedule_s1_concurrent

    ovf = schedule_s1_concurrent(
        backfill_wall_s=1000.0,
        daily_arrival_wall_s=90000.0,  # exceeds 1 day (86400s)!
        carry_wall_s=0.0,
        scan_duration_f=30.0,
        scan_period_p=43200.0,
    )
    assert ovf["feasible"] is True
    assert ovf["worst_daily_wave_latency_s"] >= 90000.0
    assert ovf["concurrent_7d_makespan_s"] > 7 * 86400.0


def test_single_physical_session_same_card_readdress_and_calendar_integrity():
    """Single physical session reports gap + parametric sensitivity; same-card re-addressing is rejected."""
    plan, stages, calendar, _, _ = build_synthetic_m4_bill_fixture()

    # 1. Single physical session -> reports explicit gap & parametric swap sensitivity
    one_sess = [calendar["sessions"][0]]
    one_stages = dict(stages, interrupt=dict(stages["interrupt"], spans=[stages["interrupt"]["spans"][0]]))
    c_one = calculate(plan, one_stages, dict(calendar, sessions=one_sess))
    assert c_one["S1"]["verdict"] == "未证实" and c_one["spec"]["S1"]["verdict"] == "未证实"
    assert any("仅单次物理会话" in g for g in c_one["S1"]["evidence_gaps"])
    assert "parametric_swaps" in c_one["spec"]["S1"]["sensitivity"]
    assert "gap_1800s" in c_one["spec"]["S1"]["sensitivity"]["parametric_swaps"]

    # 2. Same physical card ID across 2 sessions with different URLs -> NOT a real swap!
    same_card_sessions = [dict(s) for s in calendar["sessions"]]
    c2_same = dict(same_card_sessions[1]["9B"], id=same_card_sessions[0]["9B"]["id"])
    same_card_sessions[1] = dict(same_card_sessions[1], **{"9B": c2_same, "4B": c2_same})
    c_same = calculate(plan, stages, dict(calendar, sessions=same_card_sessions))
    assert c_same["inputs"]["sessions"]["real_card_swaps"] == 0
    assert c_same["inputs"]["sessions"]["same_card_restarts"] == 1
    assert c_same["S1"]["verdict"] == "未证实" and c_same["spec"]["S1"]["verdict"] == "未证实"
    assert any("同卡换址" in g for g in c_same["S1"]["evidence_gaps"])

    # 3. Overlapping sessions on the same card + conflicting price -> union hours & error flagged
    errs: list[str] = []
    c_a = dict(id="a100-dup", type="A100", start=10.0, end=3610.0, exclusive=True, service="v1", price=2.0)
    c_b = dict(id="a100-dup", type="A100", start=1810.0, end=5410.0, exclusive=True, service="v2", price=3.0)
    ov_sessions = [
        dict(id="sa", ready=20.0, **{"9B": c_a, "4B": c_a}),
        dict(id="sb", ready=1820.0, **{"9B": c_b, "4B": c_b}),
    ]
    ov_spans = [dict(session="sa", start=30.0, end=100.0), dict(session="sb", start=1830.0, end=1900.0)]
    cal_ov = pair_calendar(dict(topology="shared_a100", sessions=ov_sessions), dict(stock=dict(spans=ov_spans)), errs, strict_m4=True)
    # Union is [10, 5410] = 5400s = 1.5h, NOT 2.0h!
    assert cal_ov["hours"]["a100-dup"] == pytest.approx(1.5)
    assert cal_ov["raw_hours"]["a100-dup"] == pytest.approx(2.0)
    assert cal_ov["overlap_hours"]["a100-dup"] == pytest.approx(0.5)
    assert any("重叠会话区间" in e for e in errs)
    assert any("费率不一致" in e for e in errs)


def test_summarize_transport_failure_no_response_503_unknown_and_uncommitted_prefix(tmp_path):
    """Transport failure (`send` + `failed receipt`, NO `response`), 503 retry, and uncommitted crash prefix."""
    rows = []

    def add(clock, event, **fields):
        rows.append(dict(t=clock, m=clock, part=1, event=event, **fields))

    add(1.0, "open", protocol="m4_v4.2", schema_version="v4.2", session="s1", primary="p", secondary="s", concurrency=4, free=100000)
    add(1.1, "begin", db=100)

    # rec-v attempt 1: T succeeds, V sends (`send`) and suffers a transport error (NO `response` event!), receipt=failed!
    add(1.2, "start", id="rec-v", attempt=1, input_digest="dig-1")
    add(1.25, "send", id="rec-v", attempt=1, input_digest="dig-1", receipt_ref="r1/T", step="text_extract", ordinal=1, role="9B", kind="T", send=1.25, payload_has_image=False, pixels=0)
    add(1.30, "response", id="rec-v", attempt=1, input_digest="dig-1", receipt_ref="r1/T", step="text_extract", ordinal=1, role="9B", kind="T", send=1.25, end=1.30, http=200, payload_has_image=False, pixels=0, input_tokens=100, output_tokens=40)
    add(1.31, "receipt", id="rec-v", attempt=1, input_digest="dig-1", receipt_ref="r1/T", step="text_extract", ordinal=1, role="9B", tier="default", status="ok", elapsed=0.01)
    add(1.35, "send", id="rec-v", attempt=1, input_digest="dig-1", receipt_ref="r1/V", step="visual", ordinal=1, role="9B", kind="V", send=1.35, payload_has_image=True, pixels=200704)
    # NOTE: NO `response` event for r1/V — direct failed receipt after transport timeout!
    add(1.85, "receipt", id="rec-v", attempt=1, input_digest="dig-1", receipt_ref="r1/V", step="visual", ordinal=1, role="9B", tier="default", status="failed", error_type="timeout", elapsed=0.01)
    add(1.86, "complete", id="rec-v", attempt=1, input_digest="dig-1", status="failed", failed_step="visual", error="timeout", category="FAILED", routed_category="箱包", calls=dict(calls4bText=0, calls4bImage=0, calls9bText=1, calls9bVisual=0), slots=[], absent=[], missing=[], visual=dict(stage="visual", eligible_codes=["color"], slots=dict(color=dict(eligible=True, reason="absent", accepted=False)), image=dict(status="attached", first_use="visual", reused=False)))
    add(1.90, "commit", kind="manifest", ids=["rec-v"], input_digests=["dig-1"], stats=dict(outcomes=["failed"], ledgerCommitWallMs=1.0, groupingCpuMs=1.0))

    # rec-v attempt 2: 503 on V
    add(2.0, "start", id="rec-v", attempt=2, input_digest="dig-1")
    add(2.05, "send", id="rec-v", attempt=2, input_digest="dig-1", receipt_ref="r2/V", step="visual", ordinal=1, role="9B", kind="V", send=2.05, payload_has_image=True, pixels=200704)
    add(2.15, "response", id="rec-v", attempt=2, input_digest="dig-1", receipt_ref="r2/V", step="visual", ordinal=1, role="9B", kind="V", send=2.05, end=2.15, http=503, payload_has_image=True, pixels=200704)
    add(2.16, "receipt", id="rec-v", attempt=2, input_digest="dig-1", receipt_ref="r2/V", step="visual", ordinal=1, role="9B", tier="default", status="failed", redo="r1/V", elapsed=0.01)
    add(2.17, "complete", id="rec-v", attempt=2, input_digest="dig-1", status="failed", failed_step="visual", error="http_503", category="FAILED", routed_category="箱包", calls=dict(calls4bText=0, calls4bImage=0, calls9bText=1, calls9bVisual=1), slots=[], absent=[], missing=[])

    # rec-v attempt 3: succeeds
    add(2.3, "start", id="rec-v", attempt=3, input_digest="dig-1")
    add(2.35, "send", id="rec-v", attempt=3, input_digest="dig-1", receipt_ref="r3/V", step="visual", ordinal=1, role="9B", kind="V", send=2.35, payload_has_image=True, pixels=200704)
    add(2.45, "response", id="rec-v", attempt=3, input_digest="dig-1", receipt_ref="r3/V", step="visual", ordinal=1, role="9B", kind="V", send=2.35, end=2.45, http=200, payload_has_image=True, pixels=200704, input_tokens=500, output_tokens=90)
    add(2.46, "receipt", id="rec-v", attempt=3, input_digest="dig-1", receipt_ref="r3/V", step="visual", ordinal=1, role="9B", tier="default", status="ok", redo="r2/V", elapsed=0.01)
    add(2.47, "complete", id="rec-v", attempt=3, input_digest="dig-1", status="ok", category="箱包", calls=dict(calls4bText=0, calls4bImage=0, calls9bText=1, calls9bVisual=1), slots=["color"], absent=[], missing=["color"], visual=dict(stage="completed", eligible_codes=["color"], slots=dict(color=dict(eligible=True, reason="absent", accepted=True, candidate="黑色", visual_reason="supported"))))
    add(2.50, "commit", kind="manifest", ids=["rec-v"], input_digests=["dig-1"], visual_applied={"rec-v": {"color": dict(applied=True, projection_reason="image")}}, stats=dict(outcomes=["ok"], ledgerCommitWallMs=1.0, groupingCpuMs=1.0))

    # rec-u attempt 1: sends T, then aborts before response & before complete (uncommitted prefix + unknown in-flight!)
    add(2.6, "start", id="rec-u", attempt=1, input_digest="dig-u1")
    add(2.65, "send", id="rec-u", attempt=1, input_digest="dig-u1", receipt_ref="ru/T", step="text_extract", ordinal=1, role="9B", kind="T", send=2.65, payload_has_image=False, pixels=0)
    add(2.85, "abort", id="rec-u", attempt=1, input_digest="dig-u1", error="CancelledError")
    add(2.86, "unfinished", id="rec-u", attempt=1, path="p1.json")
    add(2.90, "finish", total=2, failed=[dict(id="rec-u")], manual=[], debt=dict(n=1), db=120, bundle=50, free=99900)

    (tmp_path / "events.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    stage = summarize(
        tmp_path,
        dict(records=[dict(id="rec-v", layer="l1", image=True), dict(id="rec-u", layer="l1", image=True)]),
        allowed={"箱包": {"color"}},
        protocol="m4_v4.2",
    )
    v_stats = stage["requests"]["types"]["V"]
    assert v_stats["n"] == 3
    assert v_stats["ok"] == 1
    assert v_stats["no_response"] == 1
    assert v_stats["http_503"] == 1
    assert v_stats["busy"] >= 0.7 - 1e-6  # 0.50 (timeout) + 0.10 (503) + 0.10 (ok)
    assert stage["accounting"]["transport_failed_no_response"] == 1
    assert stage["accounting"]["http_503_responses"] == 1
    assert stage["accounting"]["uncommitted_prefixes"] >= 1
    assert stage["accounting"]["unknown_in_flight"] >= 1
    # First-attempt pV counts rec-v as v_sent=1 even though attempt 1 failed with calls9bVisual=0!
    fa = stage["visual_funnel"]["first_attempt"]
    assert fa["n"] == 2 and fa["v_sent"] == 1 and fa["unknown_imaged"] == 1
    assert fa["pV"] == 0.5 and fa["pV_upper"] == 1.0
    # Funnel MUST NOT treat rec-v attempt 1 V failure as not sent!
    cell = stage["visual_funnel"]["cells"]["箱包.color"]
    assert cell["sent"] == 1 and cell["visual_failed"] == 1 and cell["answered"] == 0 and cell["applied"] == 0


def test_summarize_new_input_version_and_funnel_answered_vs_applied_separation(tmp_path):
    """Same ID with a new input_digest is a new first attempt (not redo), and answered != applied is separated."""
    rows = []

    def add(clock, event, **fields):
        rows.append(dict(t=clock, m=clock, part=1, event=event, **fields))

    add(1.0, "open", protocol="m4_v4.2", schema_version="v4.2", session="s1", primary="p", secondary="s", concurrency=4, free=100000)
    add(1.1, "begin", db=100)

    # Version 1 of rec-x: V accepted AND applied
    add(1.2, "start", id="rec-x", attempt=1, input_digest="dig-v1")
    add(1.25, "send", id="rec-x", attempt=1, input_digest="dig-v1", receipt_ref="v1/V", step="visual", ordinal=1, role="9B", kind="V", send=1.25, payload_has_image=True, pixels=200704)
    add(1.35, "response", id="rec-x", attempt=1, input_digest="dig-v1", receipt_ref="v1/V", step="visual", ordinal=1, role="9B", kind="V", send=1.25, end=1.35, http=200, payload_has_image=True, pixels=200704, input_tokens=400, output_tokens=80)
    add(1.36, "receipt", id="rec-x", attempt=1, input_digest="dig-v1", receipt_ref="v1/V", step="visual", ordinal=1, role="9B", tier="default", status="ok")
    add(1.37, "complete", id="rec-x", attempt=1, input_digest="dig-v1", status="ok", category="箱包", calls=dict(calls4bText=0, calls4bImage=0, calls9bText=1, calls9bVisual=1), slots=["color"], absent=[], missing=["color"], visual=dict(stage="completed", eligible_codes=["color"], slots=dict(color=dict(eligible=True, reason="absent", accepted=True, candidate="黑色", visual_reason="supported"))))
    add(1.40, "commit", kind="manifest", ids=["rec-x"], input_digests=["dig-v1"], visual_applied={"rec-x": {"color": dict(applied=True, projection_reason="image")}}, visual_applied_versions=[dict(id="rec-x", input_digest="dig-v1", slots={"color": dict(applied=True, projection_reason="image")})], stats=dict(outcomes=["ok"], ledgerCommitWallMs=1.0, groupingCpuMs=1.0))

    # Version 2 of SAME ID rec-x (new input_digest!): V accepted visually, but shadowed at projection (applied=False)!
    add(2.0, "start", id="rec-x", attempt=2, input_digest="dig-v2")
    add(2.05, "send", id="rec-x", attempt=2, input_digest="dig-v2", receipt_ref="v2/V", step="visual", ordinal=1, role="9B", kind="V", send=2.05, payload_has_image=True, pixels=200704)
    add(2.15, "response", id="rec-x", attempt=2, input_digest="dig-v2", receipt_ref="v2/V", step="visual", ordinal=1, role="9B", kind="V", send=2.05, end=2.15, http=200, payload_has_image=True, pixels=200704, input_tokens=400, output_tokens=80)
    add(2.16, "receipt", id="rec-x", attempt=2, input_digest="dig-v2", receipt_ref="v2/V", step="visual", ordinal=1, role="9B", tier="default", status="ok")
    add(2.17, "complete", id="rec-x", attempt=2, input_digest="dig-v2", status="ok", category="箱包", calls=dict(calls4bText=0, calls4bImage=0, calls9bText=1, calls9bVisual=1), slots=["color"], absent=[], missing=["color"], visual=dict(stage="completed", eligible_codes=["color"], slots=dict(color=dict(eligible=True, reason="absent", accepted=True, candidate="棕色", visual_reason="supported"))))
    add(2.20, "commit", kind="manifest", ids=["rec-x"], input_digests=["dig-v2"], visual_applied={"rec-x": {"color": dict(applied=False, projection_reason="text_present")}}, visual_applied_versions=[dict(id="rec-x", input_digest="dig-v2", slots={"color": dict(applied=False, projection_reason="text_present")})], stats=dict(outcomes=["ok"], ledgerCommitWallMs=1.0, groupingCpuMs=1.0))

    add(2.30, "finish", total=1, failed=[], manual=[], debt=dict(n=0), db=120, bundle=50, free=99900)
    (tmp_path / "events.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))

    stage = summarize(
        tmp_path,
        dict(records=[dict(id="rec-x", layer="l1", image=True)]),
        allowed={"箱包": {"color"}},
        protocol="m4_v4.2",
    )
    assert stage["accounting"]["effective_versions_good"] == 2
    assert stage["good"] == 2
    # Per-1k uses deduplicated effective versions (2), so 800 tokens / 2 * 1000 = 400000
    assert stage["requests"]["types"]["V"]["input_per_1k"] == pytest.approx(400000.0)
    fa = stage["visual_funnel"]["first_attempt"]
    assert fa["n"] == 2 and fa["distinct_ids"] == 1 and fa["distinct_versions"] == 2 and fa["new_input_versions"] == 1
    assert stage["visual_funnel"]["redo_load"] == {}  # v2 is NOT misclassified as a redo!
    cell = stage["visual_funnel"]["cells"]["箱包.color"]
    assert cell["sent"] == 2 and cell["answered"] == 2 and cell["applied"] == 1 and cell["not_applied"] == 1
    assert cell["projection_reasons"] == {"text_present": 1}

    # Zero effective successes -> per_1k and gpu_seconds_per_1k must be None (never divide by 1!)
    from scripts.m3_capacity.bill import requests as bill_requests

    zero_req = bill_requests(
        [dict(role="9B", kind="V", send=1.0, end=2.0, ok=False, http=503, input_tokens=100, output_tokens=0, pixels=200704)],
        0,
    )
    assert zero_req["types"]["V"]["input_per_1k"] is None
    assert zero_req["types"]["V"]["output_per_1k"] is None
    assert zero_req["gpu_seconds_per_1k"]["9B"] is None


def test_summarize_block_wait_does_not_pollute_u_shared_during_active_gpu(tmp_path):
    """Queued block_wait overlapping active GPU inference must stay in u_model, NOT u_shared."""
    rows = []

    def add(clock, event, **fields):
        rows.append(dict(t=clock, m=clock, part=1, event=event, **fields))

    add(0.0, "open", protocol="m4_v4.2", schema_version="v4.2", session="s1", primary="p", secondary="s", concurrency=8, free=100000)
    add(1.0, "begin", db=100)

    # Active GPU inference runs continuously from elapsed 0.0 -> 10.0 (m=1.0 -> 11.0).
    # Meanwhile, a 5th queued coroutine waits 9.5s on the blocks_global=4 semaphore (elapsed 0.2 -> 9.7)!
    add(1.0, "start", id="r1", attempt=1, input_digest="d1")
    add(1.0, "send", id="r1", attempt=1, input_digest="d1", receipt_ref="k/1", step="text_extract", ordinal=1, role="9B", kind="T", send=1.0, payload_has_image=False, pixels=0)
    add(11.0, "response", id="r1", attempt=1, input_digest="d1", receipt_ref="k/1", step="text_extract", ordinal=1, role="9B", kind="T", send=1.0, end=11.0, http=200, payload_has_image=False, pixels=0, input_tokens=200, output_tokens=50)
    add(11.01, "receipt", id="r1", attempt=1, input_digest="d1", receipt_ref="k/1", step="text_extract", ordinal=1, role="9B", tier="default", status="ok", elapsed=0.01)

    # Queued block_wait event spanning almost the entire GPU inference window!
    add(10.7, "block_wait", capacity=4, active=4, peak=4, wait=9.5)
    add(11.05, "block_release", capacity=4, active=3, peak=4, hold=0.35)

    # Short genuine shared commit barrier (0.2s)
    add(11.05, "complete", id="r1", attempt=1, input_digest="d1", status="ok", category="箱包", calls=dict(calls4bText=0, calls4bImage=0, calls9bText=1, calls9bVisual=0), slots=[], absent=[], missing=[])
    add(11.25, "commit", kind="manifest", ids=["r1"], input_digests=["d1"], barrier_s=0.2, stats=dict(outcomes=["ok"], ledgerCommitWallMs=20.0, groupingCpuMs=10.0))
    add(11.30, "finish", total=1, failed=[], manual=[], debt=dict(n=0), db=120, bundle=50, free=99900)

    (tmp_path / "events.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    stage = summarize(tmp_path, dict(records=[dict(id="r1", layer="l1", image=False)]), protocol="m4_v4.2")

    # block_wait stats and resource caps/peaks MUST still be recorded
    assert stage["waits"]["block_wait"]["n"] == 1
    assert stage["waits"]["block_wait"]["max"] == pytest.approx(9.5)
    assert stage["resources"]["block"]["max_capacity"] == 4
    assert stage["resources"]["block"]["peak_active"] == 4

    # Window decomposition MUST attribute the ~10s active GPU window to u_model, NOT u_shared!
    whole = next(w for w in stage["batch_windows"] if w["kind"] == "whole")
    assert whole["wall"] == pytest.approx(10.30, abs=0.05)
    assert whole["gpu_union"] == pytest.approx(10.0, abs=0.05)
    assert whole["shared_ops"] < 1.0  # ONLY genuine shared work (~0.21s), NOT the 9.5s block_wait!
    assert whole["u_shared"] < 1.0
    assert whole["u_model"] >= 9.5
