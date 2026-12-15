"""M4 §11.3–11.4 offline cost ledger & segmented schedule calculator.

Uses raw recorded evidence (`events.jsonl`, `plan.json`, `calendar.json`) and the
executable segmented scheduler (`schedule.py`) to compute:
- Measured single-card schedule (`recorded`) vs 2-pair conditional extrapolation (`spec`)
- Physical card union hours, exclusive vs shared intervals, and session interruption bounds
- S1 (pure backfill + 7-day concurrent backfill + 7000 arrivals + 14 scans + redos + maintenance)
- S2 capacity (planned 1000/day + actual arrival volume)
- S2 per-item latency `P + F + T` (M3 early-scan deviation forbidden in M4)
- Per-cell 15-grid visual funnel, first-attempt pV, sensitivity suite, and coverage backcheck
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from itertools import pairwise
from math import ceil, isfinite
from statistics import median
from typing import Any
from zoneinfo import ZoneInfo

from .schedule import (
    backcheck_windows,
    expand_workload_schedule,
    session_interruption_bounds,
)
from .source import M4_SIZES

DAY = 86400
WEEK = 7 * DAY
HISTORY = {"腕表": 271049, "箱包": 207334, "首饰/饰品": 73277, "服装": 34066, "鞋靴": 13578, "配饰": 350}


def _reweight_factor(sample: dict[str, Any], weights: dict[str, int]) -> tuple[float, float, dict[str, float]]:
    """Compute layer coverage, conservative layer-reweighted multiplier, and weighted first-attempt call rates."""
    layers = sample.get("layers") or {}
    support = 0
    allocated = 0.0
    probs = Counter()
    v_unknown = 0.0
    for layer, n in weights.items():
        r = layers.get(layer)
        if not r:
            continue
        denom = r.get("first_n") or r.get("n") or 0
        if not denom:
            continue
        support += n
        if r.get("n"):
            allocated += n * (r.get("allocated_s", 0.0) / r["n"])
        probs["R_text"] += n * r.get("first_R_text", r.get("R_text", 0)) / denom
        probs["R_image"] += n * r.get("first_R_image", r.get("R_image", 0)) / denom
        probs["T"] += n * r.get("first_T", r.get("T", 0)) / denom
        probs["V"] += n * r.get("first_V", r.get("V", 0)) / denom
        v_unknown += n * r.get("first_V_unknown_imaged", 0) / denom

    population = sum(weights.values())
    if not support or not population:
        return 0.0, 1.0, {}

    coverage = support / population
    weighted_per_item = allocated / support
    base_slow = sample.get("slow") or sample.get("per_item") or 0.0
    factor = max(1.0, weighted_per_item / base_slow) if base_slow > 0 else 1.0

    p = {k: v / support for k, v in probs.items()}
    # Unrepresented strata conservatively assume up to 1 V for upper-bound sensitivity.
    p["V_upper"] = (probs["V"] + v_unknown + (population - support)) / population
    return coverage, factor, p


def _extract_stream_bounds(
    name: str,
    sample: dict[str, Any],
    weights: dict[str, int],
    short_batches: list[dict[str, Any]],
    clock_error_s: float,
) -> dict[str, Any] | None:
    """Derive conservative segmented batch bounds (u_shared, u_model) + coverage backcheck + lower bounds."""
    good = sample.get("good") or 0
    active = sample.get("active") or 0.0
    if not good or not active:
        return None

    coverage, reweight_factor, probs = _reweight_factor(sample, weights)
    batch_windows = list(sample.get("batch_windows") or [])
    steady_windows = [w for w in batch_windows if w.get("kind") == "steady" and w.get("n", 0) > 0]
    whole_windows = [w for w in batch_windows if w.get("kind") == "whole" and w.get("n", 0) > 0]

    if steady_windows:
        batch_size = min(int(w["n"]) for w in steady_windows)
        # Scale each observed window conservatively to `batch_size` (preserving slow window maxima).
        u_shared_batch = max(w["u_shared"] * (batch_size / w["n"]) for w in steady_windows)
        u_model_batch = max(w["u_model"] * (batch_size / w["n"]) for w in steady_windows)
        # Also ensure whole-window average (which includes retries/tail drain) is never underestimated.
        for w in whole_windows:
            ratio = batch_size / w["n"]
            if w["u_shared"] * ratio + w["u_model"] * ratio > u_shared_batch + u_model_batch:
                u_shared_batch = max(u_shared_batch, w["u_shared"] * ratio)
                u_model_batch = max(u_model_batch, w["u_model"] * ratio)
    elif whole_windows:
        w = whole_windows[0]
        batch_size = int(w["n"])
        u_shared_batch = float(w["u_shared"])
        u_model_batch = float(w["u_model"])
    else:
        # Fallback if synthetic test supplies stage dict without `batch_windows`:
        # conservatively treat non-GPU time as shared and GPU union as model.
        batch_size = min(256, max(1, int(good)))
        req = sample.get("requests") or {}
        gpu_busy = req.get("gpu_busy_seconds") or {}
        overlap = req.get("overlap") or 0.0
        gpu_union = max(0.0, sum(gpu_busy.values()) - overlap)
        slow_per_item = sample.get("slow") or (active / good)
        whole_wall = slow_per_item * batch_size
        gpu_share = min(whole_wall, (gpu_union / good) * batch_size) if good else 0.0
        u_shared_batch = max(0.0, whole_wall - gpu_share)
        u_model_batch = max(0.0, gpu_share)

    # Apply conservative layer-reweight uplift when reweighted per-item cost exceeds raw slow window.
    u_shared_batch *= reweight_factor
    u_model_batch *= reweight_factor

    # Short/tail batch bounds from matched short/tail trials (never under-cover tails larger than observed trials).
    has_short_evidence = bool(short_batches)
    if short_batches:
        u_shared_tail = max(float(b["u_shared"]) for b in short_batches)
        u_model_tail = max(float(b["u_model"]) for b in short_batches)
        tail_max_covered_n = max(int(b["n"]) for b in short_batches)
    else:
        u_shared_tail = u_shared_batch
        u_model_tail = u_model_batch
        tail_max_covered_n = batch_size

    # Diagnostic lower bounds ONLY (explicitly never used as upper bounds).
    types = (sample.get("requests") or {}).get("types") or {}
    costs = {k: 1.0 / v["q"] for k, v in types.items() if v.get("q")}
    d4_lb = sum(probs.get(k, 0.0) * costs.get(k, 0.0) for k in ("R_text", "R_image"))
    d9_lb = sum(probs.get(k, 0.0) * costs.get(k, 0.0) for k in ("T", "V"))
    gpu_busy_map = (sample.get("requests") or {}).get("gpu_busy_seconds") or {}
    gpu_union_s = max(0.0, sum(gpu_busy_map.values()) - ((sample.get("requests") or {}).get("overlap") or 0.0))

    # Backcheck against EVERY recorded window in this stream (whole, steady, slowest, retry).
    obs_to_check = []
    for idx, w in enumerate(batch_windows):
        obs_to_check.append(dict(label=f"{name}:{w.get('kind','w')}_{idx}", n=w["n"], wall=w["wall"]))
    retry_s = (sample.get("timing") or {}).get("retry", 0.0)
    retry_u = (sample.get("retries") or {}).get("unique", 0)
    if retry_s > 0 and retry_u > 0:
        obs_to_check.append(dict(label=f"{name}:retry_window", n=retry_u, wall=retry_s))
    backcheck = backcheck_windows(
        obs_to_check,
        batch_size=batch_size,
        u_shared_batch=u_shared_batch,
        u_model_batch=u_model_batch,
        u_shared_tail=u_shared_tail,
        u_model_tail=u_model_tail,
        tail_max_covered_n=tail_max_covered_n,
        clock_error_s=clock_error_s,
    )

    return dict(
        name=name,
        batch_size=batch_size,
        u_shared_batch=u_shared_batch,
        u_model_batch=u_model_batch,
        u_shared_tail=u_shared_tail,
        u_model_tail=u_model_tail,
        tail_max_covered_n=tail_max_covered_n,
        has_short_evidence=has_short_evidence,
        reweight_factor=reweight_factor,
        coverage=coverage,
        probs=probs,
        costs=costs,
        lower_bounds_diagnostic=dict(
            d4_per_item=d4_lb,
            d9_per_item=d9_lb,
            gpu_union_per_item=gpu_union_s / good if good else None,
            note="仅作资源下界自检与瓶颈定位，绝不作为墙钟上界",
        ),
        backcheck=backcheck,
    )


def _worst_bounds(bounds_list: list[dict[str, Any]]) -> dict[str, Any] | None:
    valid = [b for b in bounds_list if b is not None]
    if not valid:
        return None
    # Pick the slowest per-item total bound conservatively, keeping its batch decomposition.
    return max(valid, key=lambda b: (b["u_shared_batch"] + b["u_model_batch"]) / max(1, b["batch_size"]))


def _apply_session_calendar(
    work_w: float,
    *,
    budget: float,
    pair: dict[str, Any],
    redo: float,
    errors: list[str],
    latency: float | None = None,
    extrapolated: bool = False,
) -> dict[str, Any]:
    startup = pair.get("startup") or 0.0
    usable = pair.get("usable") or []
    gaps = pair.get("gap") or []
    sensitivity: dict[str, Any] = {}
    if usable and gaps:
        sensitivity["normal"] = session_interruption_bounds(
            work_w,
            budget=budget,
            startup_l=startup,
            usable_a=median(usable),
            gap_g=median(gaps),
            redo_j=redo,
        )
        sensitivity["short"] = session_interruption_bounds(
            work_w,
            budget=budget,
            startup_l=startup,
            usable_a=min(usable),
            gap_g=max(gaps),
            redo_j=redo,
        )
        if not sensitivity["short"]["feasible"]:
            errors.append("短会话可用时长不足以消化单次换卡重做")
    else:
        # Even without real swap gaps, still compute swap tolerance against budget margin.
        sensitivity["margin_only"] = session_interruption_bounds(
            work_w,
            budget=budget,
            startup_l=startup,
            usable_a=None,
            gap_g=None,
            redo_j=redo,
        )
    short = sensitivity.get("short")
    wall = short["wall"] if (short and short.get("feasible")) else (startup + work_w)
    over = (latency is not None and latency > DAY) or (wall is not None and wall > budget)
    if errors:
        verdict = "未证实"
    elif over:
        verdict = "超线"
    else:
        verdict = "条件达标" if extrapolated else "达标"
    return dict(
        startup=startup,
        work_w=work_w,
        sensitivity=sensitivity,
        wall=wall,
        wall_hours=wall / 3600.0 if wall is not None else None,
        budget=budget,
        margin=budget - wall if wall is not None else None,
        subtotal_over_budget=(startup + work_w) > budget,
        verdict=verdict,
    )


def calculate_m4(plan: dict[str, Any], stages: dict[str, Any], calendar: dict[str, Any], pair_calendar_fn) -> dict[str, Any]:
    """Full M4 §11.3–11.4 offline recalculation with segmented schedule and strict evidence gates."""
    errors: list[str] = []
    numeric = [
        calendar.get("population", 600000),
        calendar.get("carry", 0),
        calendar.get("clock_error_s", 0.0),
        *calendar.get("extra_seconds", {}).values(),
        *calendar.get("layers", {}).values(),
    ]
    if any(type(n) not in (int, float) or n < 0 or not isfinite(n) for n in numeric) or not numeric[0]:
        raise ValueError("Invalid cost or population inputs")

    if plan["identity"].get("fixture"):
        errors.append("虚构夹具与回环服务")

    required_segs = list(M4_SIZES)
    missing = [k for k in required_segs if k not in stages]
    if missing:
        errors.append("缺录制段 " + ",".join(missing))

    manual: dict[str, Any] = {}
    for key, s in stages.items():
        resolution = s.get("resolution", {})
        if resolution.get("manual"):
            manual[key] = resolution["manual"]
        if key != "scan" and resolution.get("pending", s["failed"] or s["debt"]["n"]):
            errors.append(key + " 有未结失败或欠账")
        if s["counts"]["over_calls"]:
            errors.append(key + " 逐尝试请求次数超限")
        if s["counts"].get("payload_image_violations"):
            errors.append(key + " 真实送图与请求类不符")
        if any(r.get("missing_usage") for r in s["requests"]["types"].values()):
            if not calendar.get("usage_source"):
                errors.append(key + " 请求缺 usage")

    for key, n in (("stock", 3072), ("daily", 1000), ("stress", 1000)):
        if key in stages and (stages[key]["unique"] < n or len(stages[key]["steady"]) < 2):
            errors.append(key + " 样本量或完整稳态窗不足")

    if "insert" in stages and (
        not stages["insert"]["counts"]["backlog_active"] or not stages["insert"]["timing"]["maintenance"]
    ):
        errors.append("缺存量中插增量或维护等待")

    pair = pair_calendar_fn(calendar, stages, errors)

    inter = stages.get("interrupt", {})
    spans = inter.get("spans", [])
    if (
        len({s["session"] for s in spans}) < 2
        or not inter.get("counts", {}).get("redo")
        or len({(s["primary"], s["secondary"]) for s in spans}) < 2
    ):
        errors.append("缺跨会话换址与未提交重做")

    scan = stages.get("scan", {})
    rounds = scan.get("scans", [])
    if len(rounds) < plan["identity"].get("rounds", 2) or any(r["n"] < plan["eligible"] for r in rounds):
        errors.append("缺开发域完整核漏")
    if not scan.get("counts", {}).get("examined") or scan["counts"].get("missing_plan_rows"):
        errors.append("缺 PK 实查行数")
    # M3 early-scan deviation is strictly FORBIDDEN in M4!
    if any("deviation" in r for r in rounds):
        errors.append("M4 禁止沿用 M3 提前开扫特批")

    population = int(calendar.get("population", 600000))
    weights = calendar.get("layers") or plan["layers"]
    if not calendar.get("layers") or sum(weights.values()) != population or not calendar.get("census_source"):
        errors.append("缺当期同范围分层，使用允许集权重和约 60 万基数")
    if not calendar.get("scan_basis"):
        errors.append("缺全规模扫描与差异交接外推依据")

    versioned = plan["identity"].get("source_image_versions", False)
    cycle_stage = stages.get("cycle", {})
    cycle_scans = cycle_stage.get("scans", [])
    cycle_size = plan["segments"]["cycle"]["count"]
    dup_info = cycle_stage.get("duplicate_notification") or {}
    expected_cycle_changes = 4 if cycle_size >= 6 else 2
    cycle_verified = (
        versioned
        and [(r["n"], r["changes"]) for r in cycle_scans] == [(cycle_size - 1, 0), (cycle_size, expected_cycle_changes)]
        and bool(dup_info.get("passed"))
    )
    if not cycle_verified:
        errors.append("缺 M4 有基线受控核漏证据（零差异→漏回调4类变更→重复通知零重调）")

    # Verify real formal V execution & token/pixel coverage across mixed streams (NO M3 probe!).
    v_ok_total = sum(
        (s.get("requests", {}).get("types", {}).get("V") or {}).get("ok", 0)
        for name, s in stages.items()
        if name != "scan"
    )
    v_max_out = max(
        ((s.get("requests", {}).get("types", {}).get("V") or {}).get("max_output", 0) for s in stages.values()),
        default=0,
    )
    v_max_in = max(
        ((s.get("requests", {}).get("types", {}).get("V") or {}).get("max_input", 0) for s in stages.values()),
        default=0,
    )
    v_max_px = max(
        ((s.get("visual") or {}).get("max_pixels", 0) for s in stages.values()),
        default=0,
    )
    if v_ok_total <= 0:
        errors.append("缺混合流正式 V 请求实测")
    if (
        not calendar.get("visual_basis")
        or not calendar.get("visual_output")
        or not calendar.get("visual_input")
        or v_max_out < calendar.get("visual_output", 0)
        or v_max_in < calendar.get("visual_input", 0)
    ):
        errors.append("正式 V 输入/生成长度覆盖未证实")

    # Collect short/tail batch evidence from cold/warm/c4/c8/c16 and small block windows.
    short_batches: list[dict[str, Any]] = []
    for short_name in ("cold", "warm", "c4", "c8", "c16"):
        st = stages.get(short_name)
        if not st:
            continue
        for w in st.get("batch_windows") or []:
            if w.get("kind") == "whole" and w.get("n", 0) > 0:
                short_batches.append(dict(source=short_name, **w))
    if not short_batches:
        errors.append("缺短批/尾批实测覆盖")

    iso = calendar.get("dual_pair_isolation") or {}
    clock_error_s = float(calendar.get("clock_error_s") or iso.get("clock_error_s") or 0.0)
    pair_isolated = bool(iso.get("independent_endpoints") and iso.get("basis"))
    shared_quota_limit = iso.get("shared_quota_limit")
    if shared_quota_limit is not None:
        shared_quota_limit = int(shared_quota_limit)

    stream_bounds: dict[str, dict[str, Any]] = {}
    for name in ("stock", "daily", "stress", "insert", "burst"):
        if name not in stages:
            continue
        mass = weights if name == "stock" else plan["segments"][name]["layers"]
        sb = _extract_stream_bounds(name, stages[name], mass, short_batches, clock_error_s)
        if not sb:
            errors.append(name + " 缺有效完成")
            continue
        if sb["coverage"] < 1.0:
            errors.append(name + " 分层缺口")
        if not sb["backcheck"]["ok"]:
            errors.append(name + " 分段排程上界低估实测窗")
        funnel = stages[name].get("visual_funnel")
        if not funnel or funnel.get("missing_profile"):
            errors.append(name + " 缺正式视觉漏斗与首试 pV 证据")
        elif funnel.get("first_attempt", {}).get("image_from_plan"):
            errors.append(name + " 缺冻结输入图片快照（回退到了计划元数据）")
        stream_bounds[name] = sb

    # Verify all 4 request classes have measured rates.
    worst_class: dict[str, float] = {}
    slowest_bucket_class: dict[str, float] = {}
    for name in ("stock", "daily", "stress", "insert", "burst"):
        for kind, stats in (stages.get(name, {}).get("requests", {}).get("types") or {}).items():
            if stats.get("q"):
                worst_class[kind] = max(worst_class.get(kind, 0.0), 1.0 / stats["q"])
            for binfo in (stats.get("buckets") or {}).values():
                if binfo.get("q"):
                    slowest_bucket_class[kind] = max(slowest_bucket_class.get(kind, 0.0), 1.0 / binfo["q"])
    if not all(worst_class.get(k) for k in ("R_image", "R_text", "T", "V")):
        errors.append("缺 R 纯文、R 带图、T 或正式 V 的持续速率")

    if not calendar.get("backlog_source") or "carry" not in calendar or "extra_seconds" not in calendar:
        errors.append("缺期初欠账与窗口外开销凭据")

    interval = plan["identity"].get("scan_interval", 0)
    rounds_per_day = max(2, ceil(DAY / interval)) if interval else 2
    redo_per_interruption = inter.get("repeated", 0) * (inter.get("slow") or 0.0)

    disk_info = None
    if "stock" in stages:
        disk = stages["stock"]["disk"]
        n_stock = max(1, stages["stock"]["unique"])
        db_est = ceil(disk["growth"] * population / n_stock)
        img_est = ceil(disk["bundle"] * population / n_stock)
        backlog_est = ceil(scan.get("disk", {}).get("growth", 0) * population / max(1, plan["eligible"]))
        req_disk = 2 * db_est + img_est + disk["wal_peak"] + backlog_est
        disk_info = dict(
            db=db_est,
            rebuild=db_est,
            images=img_est,
            wal=disk["wal_peak"],
            backlog=backlog_est,
            total=req_disk,
            margin=disk["free"] - req_disk,
        )

    shared_inputs = dict(
        protocol="m4_v4.2",
        sessions=pair,
        population=population,
        weights=weights,
        history=HISTORY,
        stream_bounds=stream_bounds,
        worst_class_seconds=worst_class,
        slowest_bucket_seconds=slowest_bucket_class,
        visual_coverage=dict(
            v_ok_total=v_ok_total,
            max_input=v_max_in,
            max_output=v_max_out,
            max_pixels=v_max_px,
            basis=calendar.get("visual_basis"),
        ),
        dual_pair_isolation=dict(
            pair_isolated=pair_isolated,
            shared_quota_limit=shared_quota_limit,
            clock_error_s=clock_error_s,
            basis=iso.get("basis"),
        ),
        manual_review=manual,
        retry_policy="同键同摘要两轮重做耗尽后转人工，停止自动重排；V 保持同严格请求重做，不继承 T 频率惩罚。",
        image_policy=dict(
            recorded_source_versions=versioned,
            baseline_verified=cycle_verified,
            duplicate_notification=dup_info,
            policy="有成功基线时按有序 URL 和源 cacheRefs 判版，新增/改写/换序/换引用在增量中只计一次；重复通知零重调。",
        ),
        rounds_per_day=rounds_per_day,
        redo_seconds_per_interruption=redo_per_interruption,
        observed_gap_s=sum(max(0.0, b - a) for s in stages.values() for a, b in s.get("gaps", [])),
        disk=disk_info,
        calendar=calendar,
    )

    def _run_scenario(*, extrapolate: bool) -> dict[str, Any]:
        sc_errors = list(errors)
        if extrapolate and not pair_isolated:
            sc_errors.append("缺双组端点独立隔离与共享配额证据（保守按串行排程）")

        carry = int(calendar.get("carry", 0))
        extras = calendar.get("extra_seconds", {})
        extra_phases = [
            (k, float(extras.get(k, 0.0)))
            for k in ("maintenance", "retry", "blocking", "catchup", "close")
            if float(extras.get(k, 0.0)) > 0
        ]
        extra_total = sum(v for _, v in extra_phases)

        stock_b = stream_bounds.get("stock")
        daily_b = _worst_bounds([stream_bounds.get("daily"), stream_bounds.get("insert"), stream_bounds.get("burst")])
        actual_daily_b = stream_bounds.get("daily")
        stress_b = stream_bounds.get("stress")

        F_measured = max((r["F"] for r in rounds), default=None)
        F_projected = max((r["F"] * max(1.0, population / r["n"]) for r in rounds if r.get("n")), default=None)
        P_measured = max((r2["s"] - r1["s"] for r1, r2 in pairwise(rounds)), default=None)
        # M4 §11.4: P = max(planned 43200, measured max, concurrent schedule upper).
        # No M3 early-scan deviation waiver!
        if P_measured is not None and interval and P_measured < interval:
            sc_errors.append(f"M4 实测相邻全扫开扫间隔 {round(P_measured, 2)}s 不足计划值 {interval}s")
        P_scheduled_upper = max(interval or 43200, (F_projected or 0.0)) if (interval or P_measured) else None
        P = max([v for v in (43200 if interval else 0, interval, P_measured, P_scheduled_upper) if v]) if (P_measured is not None and interval) else None

        s2_errors = list(sc_errors)
        if not P or not F_projected or not interval or F_projected > P:
            s2_errors.append("缺可执行的相邻全扫周期（须实测满足 43200s 间隔且 F <= P）")

        observed = cycle_stage.get("controlled", {})
        manual_cycle_ids = {r["id"] for r in manual.get("cycle", [])}
        if len(observed) < expected_cycle_changes or any(
            not value and rid not in manual_cycle_ids for rid, value in observed.items()
        ):
            s2_errors.append("M4 受控漏回调插改/缓存引用/图片变更未全部结清")
        observed_bound = max((v["latency"] for v in observed.values() if v), default=0.0)
        T_obs = max((s["waits"].get("detected_to_commit", {}).get("max", 0.0) for s in stages.values()), default=0.0)
        T_retry = max((s["timing"].get("retry", 0.0) for s in stages.values()), default=0.0)
        # In-flight stock blocking measured in insert segment (at most 1 full block + maintenance).
        insert_stage = stages.get("insert") or {}
        T_blocking = float(extras.get("blocking", 0.0)) + float(insert_stage.get("timing", {}).get("maintenance", 0.0))

        def _sched_items(label: str, n_items: int, sb: dict[str, Any] | None, extra: list[tuple[str, float]]):
            if not sb:
                return None
            return expand_workload_schedule(
                name=label,
                total_items=n_items,
                batch_size=sb["batch_size"],
                u_shared_batch=sb["u_shared_batch"],
                u_model_batch=sb["u_model_batch"],
                u_shared_tail=sb["u_shared_tail"],
                u_model_tail=sb["u_model_tail"],
                tail_max_covered_n=sb.get("tail_max_covered_n"),
                clock_error_s=clock_error_s,
                dual_pair=extrapolate,
                pair_isolated=pair_isolated if extrapolate else False,
                shared_quota_limit=shared_quota_limit if extrapolate else None,
                extra_serial_phases=extra,
            )

        # ---- S1: Pure backfill & 7-day concurrent schedule ----
        s1_pure_sched = _sched_items("s1_pure", population, stock_b, extra_phases)
        s1_pure_errors = list(sc_errors)
        if s1_pure_sched is None:
            s1_pure_errors.append("缺 stock 分段排程")
            s1_pure = dict(verdict="未证实", wall=None, margin=None, evidence_gaps=sorted(set(s1_pure_errors)))
        else:
            s1_pure_res = _apply_session_calendar(
                s1_pure_sched["wall_s"],
                budget=WEEK,
                pair=pair,
                redo=redo_per_interruption,
                errors=s1_pure_errors,
                extrapolated=extrapolate,
            )
            s1_pure = dict(s1_pure_res, schedule=s1_pure_sched, evidence_gaps=sorted(set(s1_pure_errors)))

        s1_errors = list(sc_errors)
        s1_inc_sched = _sched_items("s1_7d_arrivals", 7000 + carry, daily_b, [])
        s1_scans = 7 * rounds_per_day * F_projected if F_projected is not None else None
        s1_missing = []
        if s1_pure_sched is None:
            s1_missing.append("backfill")
        if s1_inc_sched is None:
            s1_missing.append("arrivals")
        if s1_scans is None:
            s1_missing.append("full_scans")
        if s1_missing:
            s1_errors.append("未计入工时 " + ",".join(s1_missing))
        s1_work_parts = dict(
            backfill=s1_pure_sched["wall_s"] if s1_pure_sched else None,
            arrivals=s1_inc_sched["wall_s"] if s1_inc_sched else None,
            full_scans=s1_scans,
            extra_overhead=extra_total,
        )
        s1_subtotal = sum(v for v in s1_work_parts.values() if v is not None)
        s1_res = _apply_session_calendar(
            s1_subtotal,
            budget=WEEK,
            pair=pair,
            redo=redo_per_interruption,
            errors=s1_errors,
            extrapolated=extrapolate,
        )
        if s1_missing:
            s1_res["wall"] = None
            s1_res["wall_hours"] = None
            s1_res["margin"] = None

        # ---- S2 Capacity & Per-Item P+F+T ----
        def _daily_report(volume: int, sb: dict[str, Any] | None, label: str) -> dict[str, Any]:
            d_errors = list(s2_errors)
            arr_sched = _sched_items(f"s2_{label}_arrivals", volume + carry, sb, extra_phases)
            scans_day = rounds_per_day * F_projected if F_projected is not None else None
            d_missing = []
            if arr_sched is None:
                d_missing.append("arrivals")
            if scans_day is None:
                d_missing.append("full_scans")
            if d_missing:
                d_errors.append("未计入工时 " + ",".join(d_missing))
            parts = dict(
                full_scans=scans_day,
                arrivals=arr_sched["wall_s"] if arr_sched else None,
            )
            subtotal = sum(v for v in parts.values() if v is not None)
            # Per-item discovery-to-commit upper bound T:
            T = None
            T_sched = None
            if arr_sched is not None:
                T_sched = arr_sched["wall_s"] + T_blocking
                T_raw = max(T_obs, T_retry, observed_bound, T_sched)
                T_cal = _apply_session_calendar(
                    T_raw,
                    budget=DAY,
                    pair=pair,
                    redo=redo_per_interruption,
                    errors=d_errors,
                    extrapolated=extrapolate,
                )
                T = T_cal["wall"]
            latency = P + F_projected + T if (P is not None and F_projected is not None and T is not None) else None
            res = _apply_session_calendar(
                subtotal,
                budget=DAY,
                pair=pair,
                redo=redo_per_interruption,
                errors=d_errors,
                latency=max(latency or 0.0, observed_bound) if latency is not None else None,
                extrapolated=extrapolate,
            )
            if d_missing:
                res["wall"] = None
                res["wall_hours"] = None
                res["margin"] = None
            res.update(
                parts=parts,
                subtotal=subtotal,
                missing_parts=d_missing,
                schedule=arr_sched,
                P=P,
                P_measured=P_measured,
                P_planned=interval,
                F=F_projected,
                F_measured=F_measured,
                T_observed=T_obs,
                T_retry=T_retry,
                T_blocking=T_blocking,
                T_scheduled=T_sched,
                T=T,
                latency=latency,
                latency_margin=DAY - latency if latency is not None else None,
                evidence_gaps=sorted(set(d_errors)),
            )
            return res

        s2 = _daily_report(1000, daily_b, "planned_1000")
        s2["actual"] = _daily_report(plan["segments"]["daily"]["count"], actual_daily_b, "actual")
        s2["high"] = _daily_report(1000, stress_b, "high_stress")
        s2["controlled"] = observed
        s2["controlled_max_latency"] = observed_bound
        s2["duplicate_notification"] = dup_info
        s2["cold_unsettled"] = scan.get("debt", {}).get("n")
        s2["unknown_since"] = rounds[-1]["s"] if rounds else None

        if F_projected and s2["T"] and rounds:
            zone = ZoneInfo(calendar.get("timezone", "Asia/Shanghai"))
            D = datetime.fromtimestamp(rounds[-1]["s"], zone).replace(
                hour=0, minute=0, second=0, microsecond=0
            ) + timedelta(days=1)
            L_dt = D - timedelta(seconds=F_projected + s2["T"])
            s2["day_end"] = dict(
                D=D.isoformat(),
                L=L_dt.isoformat(),
                earlier=(L_dt - timedelta(hours=12)).isoformat(),
                fits=F_projected + s2["T"] <= DAY / 2,
                unknown_interval=[rounds[-1]["s"], D.timestamp()],
            )

        # ---- Sensitivity Suite (§11.4) ----
        # 1) High trigger (stress stream)
        s1_high_sched = _sched_items("s1_high_stress", population, stress_b, extra_phases)
        s1_high_inc = _sched_items("s1_high_arrivals", 7000 + carry, stress_b, [])
        s1_high_wall = (
            (s1_high_sched["wall_s"] + s1_high_inc["wall_s"] + (s1_scans or 0.0) + (pair.get("startup") or 0.0))
            if (s1_high_sched and s1_high_inc and s1_scans is not None)
            else None
        )
        # 2) Worst-case R=1, T=1, V=1 per item using formal class service times + shared batch overhead
        all_rtv_111 = None
        if stock_b and all(worst_class.get(k) for k in ("R_image", "T", "V")):
            rtv_model_per_item = max(worst_class["R_image"], worst_class.get("R_text", 0.0)) + worst_class["T"] + worst_class["V"]
            rtv_b = dict(
                stock_b,
                u_model_batch=max(stock_b["u_model_batch"], rtv_model_per_item * stock_b["batch_size"]),
                u_model_tail=max(stock_b["u_model_tail"], rtv_model_per_item * min(stock_b["batch_size"], 32)),
            )
            rtv_s1 = _sched_items("sens_all_rtv_111_s1", population, rtv_b, extra_phases)
            rtv_s2 = _sched_items("sens_all_rtv_111_s2", 1000 + carry, rtv_b, extra_phases)
            all_rtv_111 = dict(
                model_seconds_per_item=rtv_model_per_item,
                s1_work_s=rtv_s1["wall_s"] if rtv_s1 else None,
                s2_work_s=rtv_s2["wall_s"] if rtv_s2 else None,
            )
        # 3) Slowest legal length bucket
        slowest_legal = None
        if stock_b and slowest_bucket_class.get("T") and slowest_bucket_class.get("V"):
            sl_per_item = max(slowest_bucket_class.get("R_image", 0.0), slowest_bucket_class.get("R_text", 0.0)) + slowest_bucket_class["T"] + slowest_bucket_class["V"]
            sl_b = dict(
                stock_b,
                u_model_batch=max(stock_b["u_model_batch"], sl_per_item * stock_b["batch_size"]),
                u_model_tail=max(stock_b["u_model_tail"], sl_per_item * min(stock_b["batch_size"], 32)),
            )
            sl_s1 = _sched_items("sens_slowest_legal_s1", population, sl_b, extra_phases)
            slowest_legal = dict(
                slowest_bucket_model_s=sl_per_item,
                s1_work_s=sl_s1["wall_s"] if sl_s1 else None,
            )
        # 4) Unknown imaged items triggering 1 V each
        unknown_v_extra = None
        if stock_b and worst_class.get("V") and "stock" in stages:
            fa = (stages["stock"].get("visual_funnel") or {}).get("first_attempt") or {}
            unk_rate = (fa.get("unknown_imaged", 0) / fa["n"]) if fa.get("n") else 0.0
            extra_v_per_item = unk_rate * worst_class["V"]
            unknown_v_extra = dict(
                unknown_imaged_rate=unk_rate,
                extra_s1_model_s=population * extra_v_per_item,
            )

        s1 = dict(
            s1_res,
            parts=s1_work_parts,
            subtotal=s1_subtotal,
            missing_parts=s1_missing,
            pure=s1_pure,
            schedules=dict(backfill=s1_pure_sched, arrivals=s1_inc_sched),
            evidence_gaps=sorted(set(s1_errors)),
            sensitivity_suite=dict(
                high_stress_s1_wall=s1_high_wall,
                all_rtv_111=all_rtv_111,
                slowest_legal_length=slowest_legal,
                unknown_imaged_v=unknown_v_extra,
                redo_2x_per_swap_s=2.0 * redo_per_interruption,
            ),
        )

        for res_obj, seg_names in ((s1, ("stock",)), (s2, ("daily", "burst", "insert", "cycle"))):
            res_obj["per_item_blockers"] = [
                key + " 终态失败待人工处理，逐条成功入账未证实" for key in seg_names if key in manual
            ]
            res_obj["extrapolated"] = extrapolate
            res_obj["degraded_to_serial"] = bool(extrapolate and not (pair_isolated and (shared_quota_limit is None or shared_quota_limit >= 2)))
            res_obj["basis"] = (
                "、".join(res_obj["evidence_gaps"])
                if res_obj["evidence_gaps"]
                else "按分段可执行排程与短会话上界核验，共享段全额串加，仅已证独立批并行；S2 同步核 P + F + T"
            )
        return dict(S1=s1, S2=s2)

    recorded = _run_scenario(extrapolate=False)
    spec = _run_scenario(extrapolate=True)
    spec["cards"] = dict(A100=2, L4=2)
    spec["assumptions"] = [
        "两组 A100 + L4 同时可用，每组至少维持单卡实测混合流吞吐，按商品固定分路（奇数差一件），同键重做随原路，L4 不另计加速。",
        "严格采用 §11.3 分段可执行排程：共享段（读源、取图、CPU 归组、票据、SQLite 单写、WAL、全扫、维护）全额串加，绝不对在途时长折半，绝不以多下界最大值冒充上界。",
        "仅当 dual_pair_isolation 证据齐全且共享配额允许双发时，两组独立模型批才可重叠；缺证或共享名额=1 时退回保守串行排程并标未证实。",
        "覆盖检查对全部实测窗、慢窗与重做窗回算，低估即阻断；M4 禁用 M3 提前开扫特批。",
    ]
    return dict(inputs=shared_inputs, **recorded, spec=spec)
