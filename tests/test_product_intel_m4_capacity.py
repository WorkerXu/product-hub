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
from scripts.m3_capacity.smoke import check_m4_schedule_and_budget, endpoint, fixture_m4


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
