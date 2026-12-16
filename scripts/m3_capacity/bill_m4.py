"""M4 §11.3–11.4 offline cost ledger & verifiable segmented schedule calculator.

Uses raw recorded evidence (`events.jsonl`, `plan.json`, `calendar.json`) and the
executable segmented scheduler (`schedule.py`) to compute:
- Measured single-card schedule (`recorded`) vs 2-pair conditional extrapolation (`spec`)
- Verifiable recomputable dual-pair evidence (`dual_pair_evidence`): disjoint endpoints/cards,
  explicit shared quotas & rate limits, isolated multi-phase mixed-batch measurements cross-checked
  against raw stage digests & GPU/shared bounds, and dual-stream shared-host contention measurements.
  NEVER grants parallelism from subjective booleans or free-text `basis` strings!
- Normal v4.2 scheduler resource cap audit (`9B/4B <= 8`, `image <= 16`, `block <= 4`) with
  calibration runs (`c4`, `c8`, `c16`) reported separately.
- Physical card union hours, exclusive vs shared intervals, readiness coverage, single-session
  interruption sensitivity (user ruling: real swap deferred to pre-M5; same-card re-addressing rejected).
- Arrival-ordered concurrent S1 7-day schedule and S2 per-item `P + F + T` timeline with
  zero double-counting of out-of-window overhead (`blocking`, `maintenance`, `retry`, `catchup`, `close`).
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timedelta
from itertools import pairwise
from math import ceil, isfinite
from statistics import median
from typing import Any
from zoneinfo import ZoneInfo

from .schedule import (
    EPS,
    BatchPhase,
    RateLimit,
    backcheck_windows,
    expand_workload_schedule,
    schedule_s1_concurrent,
    schedule_s2_per_item,
    session_interruption_bounds,
)
from .source import M4_SIZES

DAY = 86400
WEEK = 7 * DAY
MIN_SCAN_INTERVAL = 43200
DEFAULT_MAX_MODEL_PIXELS = 200704
NORMAL_SCHEDULER_CAPS = {"9B": 8, "4B": 8, "image": 16, "block": 4}
HISTORY = {"腕表": 271049, "箱包": 207334, "首饰/饰品": 73277, "服装": 34066, "鞋靴": 13578, "配饰": 350}


def _is_nonneg_num(v: Any) -> bool:
    return type(v) in (int, float) and isfinite(v) and v >= 0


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


def _valid_batch_window(w: Any) -> bool:
    if not isinstance(w, dict):
        return False
    n = w.get("n")
    wall = w.get("wall")
    u_sh = w.get("u_shared")
    u_mo = w.get("u_model")
    if type(n) is not int or n <= 0:
        return False
    if not (_is_nonneg_num(wall) and wall > 0 and _is_nonneg_num(u_sh) and _is_nonneg_num(u_mo)):
        return False
    if u_sh + u_mo + 1e-6 < wall:
        return False
    return True


def _extract_stream_bounds(
    name: str,
    sample: dict[str, Any],
    weights: dict[str, int],
    short_batches: list[dict[str, Any]],
    clock_error_s: float,
) -> dict[str, Any] | None:
    """Derive conservative segmented batch bounds + coverage backcheck + lower bounds.

    NEVER fabricates parallelizable `u_model` when `batch_windows` is missing or empty!
    """
    good = sample.get("good") or 0
    active = sample.get("active") or 0.0
    if not good or not active:
        return None

    coverage, reweight_factor, probs = _reweight_factor(sample, weights)
    raw_windows = list(sample.get("batch_windows") or [])
    valid_windows = [w for w in raw_windows if _valid_batch_window(w)]
    steady_windows = [w for w in valid_windows if w.get("kind") == "steady"]
    whole_windows = [w for w in valid_windows if w.get("kind") == "whole"]
    missing_batch_windows = not valid_windows

    if steady_windows:
        batch_size = min(int(w["n"]) for w in steady_windows)
        u_shared_batch = max(w["u_shared"] * (batch_size / w["n"]) for w in steady_windows)
        u_model_batch = max(w["u_model"] * (batch_size / w["n"]) for w in steady_windows)
        for w in whole_windows:
            ratio = batch_size / w["n"]
            if w["u_shared"] * ratio + w["u_model"] * ratio > u_shared_batch + u_model_batch:
                u_shared_batch = max(u_shared_batch, w["u_shared"] * ratio)
                u_model_batch = max(u_model_batch, w["u_model"] * ratio)
    elif whole_windows:
        w = max(whole_windows, key=lambda x: x["wall"] / x["n"])
        batch_size = int(w["n"])
        u_shared_batch = float(w["u_shared"])
        u_model_batch = float(w["u_model"])
    else:
        # Missing raw batch_windows -> conservatively treat 100% as serial shared (ZERO unproven model parallelism)
        # and mark `missing_batch_windows=True` so billing reports "未证实".
        batch_size = min(256, max(1, int(good)))
        slow_per_item = sample.get("slow") or (active / good)
        u_shared_batch = max(0.0, slow_per_item * batch_size)
        u_model_batch = 0.0

    # Raw window ceilings/floors (before reweight) for cross-checking `dual_pair_evidence.isolated_batches`.
    raw_windows_info = [
        dict(
            kind=w.get("kind", "w"),
            n=int(w["n"]),
            wall=float(w["wall"]),
            u_shared=float(w["u_shared"]),
            u_model=float(w["u_model"]),
            gpu_union=float(w["gpu_union"]) if _is_nonneg_num(w.get("gpu_union")) else float(w["u_model"]),
            shared_ops=float(w["shared_ops"]) if _is_nonneg_num(w.get("shared_ops")) else float(w["u_shared"]),
        )
        for w in valid_windows
    ]

    # Apply conservative layer-reweight uplift when reweighted per-item cost exceeds raw slow window.
    u_shared_batch *= reweight_factor
    u_model_batch *= reweight_factor

    # Short/tail batch bounds from matched short/tail trials.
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
    for idx, w in enumerate(valid_windows):
        obs_to_check.append(dict(label=f"{name}:{w.get('kind', 'w')}_{idx}", n=w["n"], wall=w["wall"]))
    retry_s = (sample.get("timing") or {}).get("retry", 0.0)
    retry_u = (sample.get("retries") or {}).get("unique", 0)
    if not missing_batch_windows and retry_s > 0 and retry_u > 0:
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
        missing_batch_windows=missing_batch_windows,
        raw_windows=raw_windows_info,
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


def _verify_dual_pair_evidence(
    calendar: dict[str, Any],
    stages: dict[str, Any],
    stream_bounds: dict[str, dict[str, Any]],
    clock_error_s: float,
) -> dict[str, Any]:
    """Verify recomputable dual-pair isolation, quota, isolated mixed-batch & shared contention evidence.

    Subjective booleans (`independent_endpoints=True`) and free-text `basis` strings alone
    are NEVER accepted to unlock dual-pair parallelism.
    """
    errors: list[str] = []
    legacy_iso = calendar.get("dual_pair_isolation") or {}
    ev = calendar.get("dual_pair_evidence")

    # Honor shared_quota_limit from either `dual_pair_evidence.shared_quota` or legacy `dual_pair_isolation`.
    shared_quota_limit = legacy_iso.get("shared_quota_limit")
    if shared_quota_limit is not None:
        if type(shared_quota_limit) is not int or shared_quota_limit < 1:
            raise ValueError("Invalid shared_quota_limit")

    blocks_global = 4
    blocks_per_job = 2
    writer_slots = 1
    rate_limits: dict[str, RateLimit] = {}
    phase_barrier = True
    shared_uplift = 1.0
    dual_shared_per_item = 0.0
    scan_contention_factor = 1.0
    scan_handover_overhead_s = 0.0
    stream_phases: dict[str, dict[str, Any]] = {}

    if not isinstance(ev, dict) or not ev:
        errors.append("缺可复算的双组隔离批与双流共享竞争证据（不得仅凭布尔或文字声明并行）")
        if shared_quota_limit is not None and shared_quota_limit < 2:
            errors.append("双组共享配额上限不足 2（退回保守串行，无法证明双组并行）")
        return dict(
            verified=False,
            errors=errors,
            shared_quota_limit=shared_quota_limit,
            blocks_global=blocks_global,
            blocks_per_job=blocks_per_job,
            writer_slots=writer_slots,
            rate_limits=rate_limits,
            phase_barrier=phase_barrier,
            shared_uplift=shared_uplift,
            dual_shared_per_item=dual_shared_per_item,
            scan_contention_factor=scan_contention_factor,
            scan_handover_overhead_s=scan_handover_overhead_s,
            stream_phases=stream_phases,
        )

    phase_barrier = bool(ev.get("phase_barrier", True))

    # 1. Disjoint physical endpoints & cards for Pair 0 and Pair 1.
    endpoints = ev.get("endpoints")
    if not isinstance(endpoints, dict):
        errors.append("缺双组独立端点与物理卡拓扑声明")
    else:
        p0 = endpoints.get("pair_0")
        p1 = endpoints.get("pair_1")
        if not isinstance(p0, dict) or not isinstance(p1, dict):
            errors.append("双组端点声明缺少 pair_0 或 pair_1")
        else:
            req_keys = ("primary", "secondary", "card_9b", "card_4b")
            if any(not isinstance(p0.get(k), str) or not p0[k].strip() for k in req_keys) or any(
                not isinstance(p1.get(k), str) or not p1[k].strip() for k in req_keys
            ):
                errors.append("双组端点或物理卡标识缺失")
            else:
                ep0 = {p0["primary"].strip(), p0["secondary"].strip()}
                ep1 = {p1["primary"].strip(), p1["secondary"].strip()}
                c0 = {p0["card_9b"].strip(), p0["card_4b"].strip()}
                c1 = {p1["card_9b"].strip(), p1["card_4b"].strip()}
                if ep0 & ep1:
                    errors.append("双组存在共享模型端点，未证明独立部署")
                if c0 & c1:
                    errors.append("双组存在共享物理卡，未证明双组独立算力")

    # 2. Shared quotas, global block pool, SQLite single writer & rate limits.
    sq = ev.get("shared_quota")
    if not isinstance(sq, dict):
        errors.append("缺双组共享配额与全局资源槽声明")
    else:
        if "concurrency_limit" in sq and sq["concurrency_limit"] is not None:
            cl = sq["concurrency_limit"]
            if type(cl) is not int or cl < 1:
                raise ValueError("Invalid dual_pair_evidence.shared_quota.concurrency_limit")
            shared_quota_limit = cl if shared_quota_limit is None else min(shared_quota_limit, cl)
        if shared_quota_limit is not None and shared_quota_limit < 2:
            errors.append("双组共享配额上限不足 2（退回保守串行，无法证明双组并行）")

        bg = sq.get("blocks_global", 4)
        bpj = sq.get("blocks_per_job", 2)
        ws = sq.get("writer_slots", 1)
        if type(bg) is not int or bg < 1 or bg > 4:
            errors.append("全局块上限须在 1..4 之间，双组不得复制全局 4 块池")
            bg = max(1, min(4, int(bg))) if type(bg) is int else 4
        if bg < 2:
            errors.append("全局块上限不足 2（退回保守串行）")
        if type(bpj) is not int or bpj < 1 or bpj > 2 or bpj > bg:
            errors.append("每作业块上限须在 1..2 且不超过全局块上限")
            bpj = min(2, bg)
        if type(ws) is not int or ws != 1:
            errors.append("SQLite 单写锁不得复制（writer_slots 必须为 1）")
            ws = 1
        blocks_global, blocks_per_job, writer_slots = bg, bpj, ws

        raw_rls = sq.get("rate_limits") or {}
        if not isinstance(raw_rls, dict):
            errors.append("限流配置格式无效")
        else:
            for rname, rcfg in raw_rls.items():
                if (
                    not isinstance(rcfg, dict)
                    or type(rcfg.get("limit")) is not int
                    or rcfg["limit"] <= 0
                    or not _is_nonneg_num(rcfg.get("period_s"))
                    or rcfg["period_s"] <= 0
                ):
                    errors.append(f"限流规则 {rname} 参数无效")
                else:
                    rate_limits[str(rname)] = RateLimit(limit=int(rcfg["limit"]), period_s=float(rcfg["period_s"]))

    # 3. Dual-stream shared-host contention observation.
    if ev.get("contention_error"):
        errors.append(ev["contention_error"])
    sc = ev.get("shared_contention")
    if not isinstance(sc, dict):
        errors.append("缺双流共享竞争实测证据")
    else:
        s_items = sc.get("sample_items")
        single_s = sc.get("single_stream_shared_s")
        dual_s = sc.get("dual_stream_shared_s")
        peak_blk = sc.get("observed_peak_blocks")
        peak_w = sc.get("observed_peak_writer")
        ev_sha = sc.get("evidence_sha256")
        if type(s_items) is not int or s_items <= 0 or not _is_nonneg_num(single_s) or single_s <= 0 or not _is_nonneg_num(dual_s) or dual_s <= 0:
            errors.append("双流共享竞争实测样本量或单/双流共享耗时无效")
        else:
            shared_uplift = max(1.0, float(dual_s) / (2.0 * float(single_s)))
            dual_shared_per_item = float(dual_s) / float(s_items)
        if not (
            sc.get("covers_burst") is True
            and sc.get("covers_slow_image") is True
            and sc.get("covers_lock_wait") is True
            and sc.get("covers_scan_and_insert") is True
        ):
            errors.append("双流共享竞争未覆盖突发、慢图、锁等待及核漏/增量插队")
        if type(peak_blk) is not int or not 1 <= peak_blk <= blocks_global:
            errors.append("双流共享竞争块槽峰值越界或缺失（须 1..4）")
        if type(peak_w) is not int or peak_w != 1:
            errors.append("双流共享竞争未核验 SQLite 单写约束")
        if not isinstance(ev_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", ev_sha):
            errors.append("双流共享竞争缺少有效的 SHA-256 摘要 evidence_sha256")

        scf = sc.get("scan_contention_factor")
        sho = sc.get("scan_handover_overhead_s")
        if not _is_nonneg_num(scf) or scf < 1.0 or not _is_nonneg_num(sho):
            errors.append("双流核漏竞争系数或交接开销参数无效")
        else:
            scan_contention_factor = max(1.0, float(scf), shared_uplift)
            scan_handover_overhead_s = float(sho)

    # 4. Isolated mixed-batch observations cross-checked against raw stage digests & bounds.
    iso_batches = ev.get("isolated_batches")
    if not isinstance(iso_batches, list) or not iso_batches:
        errors.append("缺可复算的隔离混合批实测与分段时序证据")
    else:
        by_stream: dict[str, dict[str, dict[str, Any]]] = {}
        for idx, item in enumerate(iso_batches):
            if not isinstance(item, dict):
                errors.append(f"isolated_batches[{idx}] 格式无效")
                continue
            st_name = str(item.get("stream") or "")
            lane = str(item.get("lane") or "both")
            batch_n = item.get("batch_n")
            wall_s = item.get("wall_s")
            src_stage_name = str(item.get("source_stage") or st_name)
            src_sha = item.get("source_events_sha256")
            raw_phases = item.get("phases")
            if lane not in ("both", "pair_0", "pair_1"):
                errors.append(f"isolated_batches[{idx}] lane 无效: {lane}")
                continue
            if type(batch_n) is not int or batch_n <= 0 or not _is_nonneg_num(wall_s) or wall_s <= 0:
                errors.append(f"isolated_batches[{idx}] 批量或实测墙钟无效")
                continue
            if not isinstance(raw_phases, list) or not raw_phases:
                errors.append(f"isolated_batches[{idx}] 缺显式分段 phases")
                continue
            if not isinstance(src_sha, str) or not src_sha.strip():
                errors.append(f"isolated_batches[{idx}] 缺原始实录摘要 source_events_sha256")
                continue
            src_stage = stages.get(src_stage_name)
            if not isinstance(src_stage, dict):
                errors.append(f"isolated_batches[{idx}] 引用的原始段 {src_stage_name} 不存在")
                continue
            if not re.fullmatch(r"[0-9a-f]{64}", src_sha) or src_sha != src_stage.get("sha256"):
                errors.append(f"isolated_batches[{idx}] 摘要与 {src_stage_name} 原始 events.jsonl SHA-256 不符")
                continue

            parsed_phases: list[BatchPhase] = []
            phase_err = False
            for pidx, ph in enumerate(raw_phases):
                if (
                    not isinstance(ph, dict)
                    or ph.get("domain") not in ("shared", "model")
                    or not _is_nonneg_num(ph.get("duration_s"))
                ):
                    errors.append(f"isolated_batches[{idx}].phases[{pidx}] 无效")
                    phase_err = True
                    break
                rls = tuple(str(x) for x in (ph.get("rate_limits") or ()))
                for rl_name in rls:
                    if rl_name not in rate_limits:
                        errors.append(f"isolated_batches[{idx}].phases[{pidx}] 引用了未定义限流 {rl_name}")
                        phase_err = True
                parsed_phases.append(
                    BatchPhase(
                        kind=str(ph.get("kind") or f"p{pidx}"),
                        domain=str(ph["domain"]),
                        duration_u=float(ph["duration_s"]),
                        barrier=bool(ph.get("barrier", True)),
                        resources={str(k): int(v) for k, v in (ph.get("resources") or {}).items()},
                        rate_limits=rls,
                        basis=str(ph.get("basis") or f"{src_stage_name}:{src_sha[:8]}"),
                    )
                )
            if phase_err:
                continue

            decl_shared = sum(p.duration_u for p in parsed_phases if p.domain == "shared")
            decl_model = sum(p.duration_u for p in parsed_phases if p.domain == "model")
            if decl_model > float(wall_s) + 1e-6:
                errors.append(f"isolated_batches[{idx}] 模型段之和超过批墙钟")
                continue
            if decl_shared + decl_model + 1e-6 < float(wall_s):
                # Any unaccounted gap in wall_s is conservatively attributed to shared, NEVER to model!
                gap_s = float(wall_s) - (decl_shared + decl_model)
                parsed_phases.append(BatchPhase("unaccounted_shared", "shared", gap_s, barrier=True, basis="conservative_residual"))
                decl_shared += gap_s

            # Cross-check against raw stage window bounds (prevent overstating parallelizable model share!).
            sb_src = stream_bounds.get(src_stage_name)
            raw_wins = (sb_src or {}).get("raw_windows") or []
            if not raw_wins:
                errors.append(f"isolated_batches[{idx}] 引用段 {src_stage_name} 缺原始批窗口证据")
                continue
            raw_slow_wall = max((w["wall"] / w["n"]) * batch_n for w in raw_wins)
            raw_max_model = max((min(w["u_model"], w["gpu_union"]) / w["n"]) * batch_n for w in raw_wins)
            raw_min_shared = max((w["u_shared"] / w["n"]) * batch_n for w in raw_wins)
            if decl_shared + decl_model + 1e-6 < raw_slow_wall:
                errors.append(f"隔离批 {st_name}({lane}) 总时长 {decl_shared + decl_model:.3f}s 低估原始慢窗 {raw_slow_wall:.3f}s")
                continue
            if decl_model > raw_max_model + 1e-6:
                errors.append(f"隔离批 {st_name}({lane}) 模型段 {decl_model:.3f}s 超过原始实录非共享/GPU 上界 {raw_max_model:.3f}s")
                continue
            if decl_shared + 1e-6 < raw_min_shared:
                errors.append(f"隔离批 {st_name}({lane}) 共享段 {decl_shared:.3f}s 低于原始共享操作下界 {raw_min_shared:.3f}s")
                continue

            by_stream.setdefault(st_name, {})[lane] = dict(
                batch_n=batch_n,
                wall_s=float(wall_s),
                phases=parsed_phases,
                source_stage=src_stage_name,
                source_events_sha256=src_sha,
            )

        # Build adjusted per-stream lane phase templates & ensure every required stream is covered.
        for sname, sb in stream_bounds.items():
            entry_map = by_stream.get(sname) or by_stream.get("all")
            if not entry_map:
                errors.append(f"缺 {sname} 流的隔离混合批证据（退回保守串行）")
                continue
            if "both" in entry_map:
                e0 = e1 = entry_map["both"]
            elif "pair_0" in entry_map and "pair_1" in entry_map:
                e0, e1 = entry_map["pair_0"], entry_map["pair_1"]
                if e0["batch_n"] != e1["batch_n"]:
                    errors.append(f"{sname} 流 pair_0 与 pair_1 隔离批大小不一致")
                    continue
            else:
                errors.append(f"{sname} 流缺少成对 pair_0/pair_1 或单卡分次 both 隔离批证据")
                continue

            rw = sb["reweight_factor"]

            def _scale_phases(orig: list[BatchPhase], batch_n: int, *, apply_dual_uplift: bool) -> list[BatchPhase]:
                out_p = [
                    BatchPhase(
                        kind=p.kind,
                        domain=p.domain,
                        duration_u=p.duration_u * rw * (shared_uplift if (apply_dual_uplift and p.domain == "shared") else 1.0),
                        barrier=p.barrier,
                        resources=p.resources,
                        rate_limits=p.rate_limits,
                        basis=p.basis,
                    )
                    for p in orig
                ]
                if apply_dual_uplift and dual_shared_per_item > 0:
                    cur_shared = sum(p.duration_u for p in out_p if p.domain == "shared")
                    # Dual-stream shared time per batch for each lane is dual_shared_per_item * batch_n.
                    req_shared = dual_shared_per_item * batch_n
                    if cur_shared + 1e-6 < req_shared:
                        out_p.append(
                            BatchPhase(
                                kind="shared_contention_margin",
                                domain="shared",
                                duration_u=req_shared - cur_shared,
                                barrier=True,
                                basis="dual_stream_contention_floor",
                            )
                        )
                return out_p

            stream_phases[sname] = dict(
                batch_size=e0["batch_n"],
                single_lane_0=_scale_phases(e0["phases"], e0["batch_n"], apply_dual_uplift=False),
                single_lane_1=_scale_phases(e1["phases"], e1["batch_n"], apply_dual_uplift=False),
                dual_lane_0=_scale_phases(e0["phases"], e0["batch_n"], apply_dual_uplift=True),
                dual_lane_1=_scale_phases(e1["phases"], e1["batch_n"], apply_dual_uplift=True),
                asymmetric=e0 is not e1,
            )

    verified = (not errors) and (shared_quota_limit is None or shared_quota_limit >= 2) and blocks_global >= 2
    return dict(
        verified=verified,
        errors=errors,
        shared_quota_limit=shared_quota_limit,
        blocks_global=blocks_global,
        blocks_per_job=blocks_per_job,
        writer_slots=writer_slots,
        rate_limits=rate_limits,
        phase_barrier=phase_barrier,
        shared_uplift=shared_uplift,
        dual_shared_per_item=dual_shared_per_item,
        scan_contention_factor=scan_contention_factor,
        scan_handover_overhead_s=scan_handover_overhead_s,
        stream_phases=stream_phases,
    )


def _worst_bounds(bounds_list: list[dict[str, Any] | None]) -> dict[str, Any] | None:
    valid = [b for b in bounds_list if b is not None]
    if not valid:
        return None
    return max(valid, key=lambda b: (b["u_shared_batch"] + b["u_model_batch"]) / max(1, b["batch_size"]))


def _apply_session_calendar(
    work_w: float,
    *,
    budget: float,
    pair: dict[str, Any],
    redo: float,
    errors: list[str],
    latency: float | None = None,
    timeline_over: bool = False,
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
        # Single physical session (or missing swap gap): report margin AND parametric swap sensitivity per §7.
        sensitivity["margin_only"] = session_interruption_bounds(
            work_w,
            budget=budget,
            startup_l=startup,
            usable_a=None,
            gap_g=None,
            redo_j=redo,
        )
        if usable:
            usable_min = min(usable)
            sensitivity["parametric_swaps"] = {
                f"gap_{g}s": session_interruption_bounds(
                    work_w,
                    budget=budget,
                    startup_l=startup,
                    usable_a=usable_min,
                    gap_g=float(g),
                    redo_j=redo,
                )
                for g in (600, 1800, 3600)
            }
    short = sensitivity.get("short")
    wall = short["wall"] if (short and short.get("feasible")) else (startup + work_w)
    over = (latency is not None and latency > DAY) or (wall is not None and wall > budget) or timeline_over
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
    """Full M4 §11.3–11.4 offline recalculation with verifiable segmented schedule and strict evidence gates."""
    errors: list[str] = []
    numeric = [
        calendar.get("population", 600000),
        calendar.get("carry", 0),
        calendar.get("clock_error_s", 0.0),
        calendar.get("scan_downtime_s", 0.0),
        calendar.get("scan_start_delay_s", 0.0),
        *calendar.get("extra_seconds", {}).values(),
        *calendar.get("layers", {}).values(),
    ]
    if "visual_pixels" in calendar and calendar["visual_pixels"] is not None:
        numeric.append(calendar["visual_pixels"])
    if any(not _is_nonneg_num(n) for n in numeric) or not numeric[0]:
        raise ValueError("Invalid cost or population inputs")

    if plan["identity"].get("fixture"):
        errors.append("虚构夹具与回环服务")

    required_segs = list(M4_SIZES)
    missing = [k for k in required_segs if k not in stages or not stages[k].get("complete", True)]
    if missing:
        errors.append("缺录制段 " + ",".join(missing))

    # Separate calibration summary (`c4`, `c8`, `c16`) and verify normal scheduler caps on formal streams!
    calibration_report: dict[str, Any] = {}
    for cal_name in ("c4", "c8", "c16"):
        cs = stages.get(cal_name)
        if cs:
            cal_good = cs.get("good") or 0
            cal_act = cs.get("active") or 0.0
            calibration_report[cal_name] = dict(
                job_concurrency=int(cal_name[1:]),
                good=cal_good,
                active_s=cal_act,
                effective_rate=(cal_good / cal_act) if (cal_good and cal_act > 0) else None,
                resources=cs.get("resources") or {},
                waits=cs.get("waits") or {},
                failed=len(cs.get("failed") or ()),
            )

    formal_streams = ("stock", "daily", "stress", "insert", "burst", "interrupt", "cycle")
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
        # Enforce normal v4.2 scheduler caps on formal capacity streams (never allow calibration-inflated 16 slots!).
        if key in formal_streams:
            res_map = s.get("resources") or {}
            sent = {kind for kind, info in s["requests"]["types"].items() if info.get("n")}
            used = {"block"}
            if sent & {"T", "V"}:
                used.add("9B")
            if sent & {"R_text", "R_image"}:
                used.add("4B")
            if sent & {"R_image", "V"} or s["requests"].get("downloads", {}).get("n"):
                used.add("image")
            for rname, cap_limit in NORMAL_SCHEDULER_CAPS.items():
                rinfo = res_map.get(rname) or {}
                obs_cap = rinfo.get("max_capacity")
                obs_peak = rinfo.get("peak_active", 0)
                if rname in used and not (
                    type(obs_cap) is int and type(obs_peak) is int and 0 < obs_peak <= obs_cap
                ):
                    errors.append(f"{key} 资源 {rname} 缺有效槽位上限或使用记录")
                elif (obs_cap is not None and obs_cap > cap_limit) or (obs_peak and obs_peak > cap_limit):
                    errors.append(
                        f"{key} 资源 {rname} 实测上限/峰值({obs_cap}/{obs_peak})超正常调度器可兑现上限 {cap_limit}"
                    )

    for key, n in (("stock", 3072), ("daily", 1000), ("stress", 1000)):
        if key in stages and (stages[key]["unique"] < n or len(stages[key]["steady"]) < 2):
            errors.append(key + " 样本量或完整稳态窗不足")

    if "insert" in stages and (
        not stages["insert"]["counts"]["backlog_active"] or not stages["insert"]["timing"]["maintenance"]
    ):
        errors.append("缺存量中插增量或维护等待")

    pair = pair_calendar_fn(calendar, stages, errors, strict_m4=True)

    inter = stages.get("interrupt", {})
    spans = inter.get("spans") or []
    inter_sessions = {s["session"] for s in spans}
    inter_endpoints = {(s["primary"], s["secondary"]) for s in spans}
    if len(inter_sessions) < 2 or not inter.get("counts", {}).get("redo") or len(inter_endpoints) < 2:
        errors.append("缺跨会话换址与未提交重做")
    else:
        sess_cards = pair.get("session_cards") or {}
        inter_cards = {tuple(sess_cards[sid]) for sid in inter_sessions if sid in sess_cards}
        if inter_cards and len(inter_cards) < 2:
            errors.append("interrupt 同卡换址/重启不得计作真实换卡（真实换卡须在 M5 正式回填前补测）")

    scan = stages.get("scan", {})
    rounds = scan.get("scans", [])
    if len(rounds) < plan["identity"].get("rounds", 2) or any(r["n"] < plan["eligible"] for r in rounds):
        errors.append("缺开发域完整核漏")
    if not scan.get("counts", {}).get("examined") or scan["counts"].get("missing_plan_rows"):
        errors.append("缺 PK 实查行数")
    # M3 early-scan deviation is strictly FORBIDDEN in M4!
    if any("deviation" in r for r in rounds):
        errors.append("M4 禁止沿用 M3 提前开扫特批")
    interval = plan["identity"].get("scan_interval", 0)
    if not _is_nonneg_num(interval) or interval < MIN_SCAN_INTERVAL:
        errors.append(f"M4 计划核漏间隔 {interval}s 不足 {MIN_SCAN_INTERVAL}s（禁止提前核漏）")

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

    # Verify real formal V execution, token length coverage AND pixel coverage (NO M3 probe!).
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
        (
            max(
                (s.get("visual") or {}).get("max_pixels", 0) or 0,
                ((s.get("requests") or {}).get("types") or {}).get("V", {}).get("max_pixels", 0) or 0,
            )
            for name, s in stages.items()
            if name != "scan"
        ),
        default=0,
    )
    v_missing_px = sum(
        (s.get("visual") or {}).get("v_missing_pixels", 0)
        for name, s in stages.items()
        if name != "scan"
    )
    required_pixels = int(
        calendar.get("visual_pixels")
        or (plan.get("identity", {}).get("pixel_params") or {}).get("maxModelPixels")
        or DEFAULT_MAX_MODEL_PIXELS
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
    if v_max_px <= 0 or v_max_px < required_pixels or v_missing_px > 0:
        errors.append(f"正式 V 大像素覆盖未证实（实测最大 {v_max_px} px < 要求 {required_pixels} px 或缺像素证据）")

    # Collect short/tail batch evidence from cold/warm/c4/c8/c16.
    short_batches: list[dict[str, Any]] = []
    for short_name in ("cold", "warm", "c4", "c8", "c16"):
        st = stages.get(short_name)
        if not st:
            continue
        for w in st.get("batch_windows") or []:
            if _valid_batch_window(w) and w.get("kind") == "whole":
                short_batches.append(dict(source=short_name, **w))
    if not short_batches:
        errors.append("缺短批/尾批实测覆盖")

    iso = calendar.get("dual_pair_isolation") or {}
    clock_error_s = float(calendar.get("clock_error_s") or iso.get("clock_error_s") or 0.0)

    stream_bounds: dict[str, dict[str, Any]] = {}
    for name in ("stock", "daily", "stress", "insert", "burst"):
        if name not in stages:
            continue
        mass = weights if name == "stock" else plan["segments"][name]["layers"]
        sb = _extract_stream_bounds(name, stages[name], mass, short_batches, clock_error_s)
        if not sb:
            errors.append(name + " 缺有效完成")
            continue
        if sb["missing_batch_windows"]:
            errors.append(name + " 缺有效批窗口原始证据")
        if sb["coverage"] < 1.0:
            errors.append(name + " 分层缺口")
        if not sb["backcheck"]["ok"] or sb["backcheck"]["checked"] == 0:
            errors.append(name + " 分段排程上界低估实测窗或未核验")
        funnel = stages[name].get("visual_funnel")
        if not funnel or funnel.get("missing_profile"):
            errors.append(name + " 缺正式视觉漏斗与首试 pV 证据")
        elif funnel.get("first_attempt", {}).get("image_from_plan"):
            errors.append(name + " 缺冻结输入图片快照（回退到了计划元数据）")
        stream_bounds[name] = sb

    # Verify recomputable dual-pair evidence (NEVER accepts boolean+text alone!).
    dual_ev = _verify_dual_pair_evidence(calendar, stages, stream_bounds, clock_error_s)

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

    rounds_per_day = max(2, ceil(DAY / interval)) if (interval and interval >= MIN_SCAN_INTERVAL) else 2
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
        normal_scheduler_caps=NORMAL_SCHEDULER_CAPS,
        calibration=calibration_report,
        stream_bounds=stream_bounds,
        worst_class_seconds=worst_class,
        slowest_bucket_seconds=slowest_bucket_class,
        visual_coverage=dict(
            v_ok_total=v_ok_total,
            max_input=v_max_in,
            max_output=v_max_out,
            max_pixels=v_max_px,
            required_pixels=required_pixels,
            v_missing_pixels=v_missing_px,
            basis=calendar.get("visual_basis"),
        ),
        dual_pair_evidence_audit=dict(
            verified=dual_ev["verified"],
            errors=dual_ev["errors"],
            shared_quota_limit=dual_ev["shared_quota_limit"],
            blocks_global=dual_ev["blocks_global"],
            blocks_per_job=dual_ev["blocks_per_job"],
            writer_slots=dual_ev["writer_slots"],
            shared_uplift=dual_ev["shared_uplift"],
            scan_contention_factor=dual_ev["scan_contention_factor"],
            scan_handover_overhead_s=dual_ev["scan_handover_overhead_s"],
            clock_error_s=clock_error_s,
            covered_streams=sorted(dual_ev["stream_phases"]),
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
        pair_verified = bool(extrapolate and dual_ev["verified"])
        if extrapolate and not dual_ev["verified"]:
            sc_errors.extend(dual_ev["errors"])

        carry = int(calendar.get("carry", 0))
        extras = calendar.get("extra_seconds", {})
        blocking_once = float(extras.get("blocking", 0.0))
        extra_non_blocking = [
            (k, float(extras.get(k, 0.0)))
            for k in ("maintenance", "retry", "catchup", "close")
            if float(extras.get(k, 0.0)) > 0
        ]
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

        # F and P with concurrent contention & downtime (M4 strictly requires interval & P_measured >= 43200).
        F_measured = max((r["F"] for r in rounds), default=None)
        F_base_projected = max((r["F"] * max(1.0, population / r["n"]) for r in rounds if r.get("n")), default=None)
        scan_downtime_s = float(calendar.get("scan_downtime_s", 0.0))
        scan_start_delay_s = float(calendar.get("scan_start_delay_s", 0.0))
        scan_gaps_max = max((b - a for a, b in scan.get("gaps", [])), default=0.0)
        if F_base_projected is not None:
            if extrapolate:
                F_effective = (
                    F_base_projected * dual_ev["scan_contention_factor"]
                    + dual_ev["scan_handover_overhead_s"]
                    + scan_downtime_s
                )
            else:
                F_effective = F_base_projected + scan_downtime_s
        else:
            F_effective = None

        P_measured = max((r2["s"] - r1["s"] for r1, r2 in pairwise(rounds)), default=None)
        s2_errors = list(sc_errors)
        if P_measured is None or P_measured < max(MIN_SCAN_INTERVAL, interval or MIN_SCAN_INTERVAL):
            s2_errors.append(
                f"M4 实测相邻全扫开扫间隔 {round(P_measured, 2) if P_measured is not None else None}s 不足 {max(MIN_SCAN_INTERVAL, interval or MIN_SCAN_INTERVAL)}s（禁止提前核漏）"
            )
        P_scheduled_upper = (
            max(
                float(MIN_SCAN_INTERVAL),
                float(interval or 0),
                float(P_measured or 0.0),
                (F_effective or 0.0) + scan_start_delay_s + scan_downtime_s + scan_gaps_max,
            )
            if (P_measured is not None and interval)
            else None
        )
        P = P_scheduled_upper
        if not P or not F_effective or not interval or interval < MIN_SCAN_INTERVAL or F_effective > P:
            s2_errors.append("缺可执行的相邻全扫周期（须计划与实测均 >= 43200s 且 F <= P）")

        observed = cycle_stage.get("controlled", {})
        manual_cycle_ids = {r["id"] for r in manual.get("cycle", [])}
        if len(observed) < expected_cycle_changes or any(
            not value and rid not in manual_cycle_ids for rid, value in observed.items()
        ):
            s2_errors.append("M4 受控漏回调插改/缓存引用/图片变更未全部结清")
        observed_bound = max((v["latency"] for v in observed.values() if v), default=0.0)
        T_obs = max((s["waits"].get("detected_to_commit", {}).get("max", 0.0) for s in stages.values()), default=0.0)
        T_retry = max((s["timing"].get("retry", 0.0) for s in stages.values()), default=0.0)
        insert_maint_obs = float((stages.get("insert") or {}).get("timing", {}).get("maintenance", 0.0))

        def _sched_items(label: str, n_items: int, sb: dict[str, Any] | None, extra: list[tuple[str, float]]):
            if not sb:
                return None
            sp = dual_ev["stream_phases"].get(sb["name"])
            if sp:
                b_size = sp["batch_size"]
                p0 = sp["dual_lane_0"] if extrapolate else sp["single_lane_0"]
                p1 = sp["dual_lane_1"] if extrapolate else sp["single_lane_1"]
            else:
                b_size = sb["batch_size"]
                p0 = p1 = None
            # When NOT verified for dual-pair parallelism, force conservative serial execution!
            use_parallel = pair_verified and (sp is not None)
            u_sh = sb["u_shared_batch"]
            u_mo = sb["u_model_batch"]
            if extrapolate and not use_parallel:
                # Without verifiable isolation evidence, never split wall into parallel model time.
                u_sh = sb["u_shared_batch"] + sb["u_model_batch"]
                u_mo = 0.0
                if p0 is not None:
                    p0 = [BatchPhase(p.kind, "shared", p.duration_u, p.barrier, p.resources, p.rate_limits, p.basis) for p in p0]
                if p1 is not None:
                    p1 = [BatchPhase(p.kind, "shared", p.duration_u, p.barrier, p.resources, p.rate_limits, p.basis) for p in p1]
            return expand_workload_schedule(
                name=label,
                total_items=n_items,
                batch_size=b_size,
                u_shared_batch=u_sh,
                u_model_batch=u_mo,
                u_shared_tail=sb["u_shared_tail"] if (not extrapolate or use_parallel) else (sb["u_shared_tail"] + sb["u_model_tail"]),
                u_model_tail=sb["u_model_tail"] if (not extrapolate or use_parallel) else 0.0,
                tail_max_covered_n=sb.get("tail_max_covered_n"),
                clock_error_s=clock_error_s,
                dual_pair=extrapolate,
                pair_isolated=use_parallel,
                shared_quota_limit=dual_ev["shared_quota_limit"] if extrapolate else None,
                extra_serial_phases=extra,
                phases_lane_0=p0,
                phases_lane_1=p1,
                blocks_global=dual_ev["blocks_global"],
                blocks_per_job=dual_ev["blocks_per_job"],
                writer_slots=dual_ev["writer_slots"],
                rate_limits=dual_ev["rate_limits"] if extrapolate else None,
                phase_barrier=dual_ev["phase_barrier"],
            )

        # ---- S1: Pure backfill & arrival-ordered 7-day concurrent schedule (ZERO double-counting!) ----
        s1_pure_work = _sched_items("s1_pure_work", population, stock_b, [])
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
        s1_daily_1000 = _sched_items("s1_daily_1000", 1000, daily_b, [])
        s1_carry_sched = _sched_items("s1_carry", carry, daily_b, []) if carry > 0 else None
        s1_scans = 7 * rounds_per_day * F_effective if F_effective is not None else None
        s1_missing = []
        if s1_pure_work is None:
            s1_missing.append("backfill")
        if s1_daily_1000 is None:
            s1_missing.append("arrivals")
        if s1_scans is None:
            s1_missing.append("full_scans")
        if s1_missing:
            s1_errors.append("未计入工时 " + ",".join(s1_missing))

        s1_concurrent = None
        if not s1_missing:
            carry_wall = s1_carry_sched["wall_s"] if s1_carry_sched else 0.0
            s1_concurrent = schedule_s1_concurrent(
                backfill_wall_s=s1_pure_work["wall_s"],
                daily_arrival_wall_s=s1_daily_1000["wall_s"],
                carry_wall_s=carry_wall,
                scan_duration_f=F_effective,
                scan_period_p=P or float(MIN_SCAN_INTERVAL),
                rounds_per_day=rounds_per_day,
                days=7,
                extra_serial_phases=extra_phases,
                blocks_global=dual_ev["blocks_global"],
                blocks_per_job=dual_ev["blocks_per_job"],
            )
            if not s1_concurrent["feasible"]:
                s1_errors.append("S1 七日同跑时序排程不可行")

        arrivals_7d_work = (
            (7.0 * s1_daily_1000["wall_s"] + (s1_carry_sched["wall_s"] if s1_carry_sched else 0.0))
            if s1_daily_1000 is not None
            else None
        )
        # Note: `backfill` uses `s1_pure_work` (WITHOUT `extra_phases`), so `extra_overhead` is counted ONCE!
        s1_work_parts = dict(
            backfill=s1_pure_work["wall_s"] if s1_pure_work else None,
            arrivals=arrivals_7d_work,
            full_scans=s1_scans,
            extra_overhead=extra_total,
        )
        s1_subtotal = sum(v for v in s1_work_parts.values() if v is not None)
        s1_timeline_over = bool(
            s1_concurrent
            and s1_concurrent.get("feasible")
            and (
                (s1_concurrent["concurrent_7d_makespan_s"] or 0.0) > WEEK
                or (s1_concurrent["backfill_completion_s"] or 0.0) > WEEK
                or (s1_concurrent["worst_daily_wave_latency_s"] or 0.0) > DAY
            )
        )
        s1_res = _apply_session_calendar(
            s1_subtotal,
            budget=WEEK,
            pair=pair,
            redo=redo_per_interruption,
            errors=s1_errors,
            timeline_over=s1_timeline_over,
            extrapolated=extrapolate,
        )
        if s1_missing:
            s1_res["wall"] = None
            s1_res["wall_hours"] = None
            s1_res["margin"] = None

        # ---- S2 Capacity & Per-Item Arrival-Ordered P+F+T (ZERO double-counting!) ----
        def _daily_report(volume: int, sb: dict[str, Any] | None, label: str) -> dict[str, Any]:
            d_errors = list(s2_errors)
            # Schedule pure arrival batch work WITHOUT `extra_phases`, then add each overhead phase ONCE!
            arr_work = _sched_items(f"s2_{label}_arrivals", volume + carry, sb, [])
            scans_day = rounds_per_day * F_effective if F_effective is not None else None
            d_missing = []
            if arr_work is None:
                d_missing.append("arrivals")
            if scans_day is None:
                d_missing.append("full_scans")
            if d_missing:
                d_errors.append("未计入工时 " + ",".join(d_missing))
            parts = dict(
                full_scans=scans_day,
                arrivals=arr_work["wall_s"] if arr_work else None,
                extra_overhead=extra_total,
            )
            subtotal = sum(v for v in parts.values() if v is not None)

            # Explicit S2 per-item worst-case discovery-to-commit timeline:
            # P -> F -> blocking (once!) -> other out-of-window overhead (once!) -> arrival batch drain.
            T = None
            T_sched = None
            s2_item_timeline = None
            if arr_work is not None:
                s2_item_timeline = schedule_s2_per_item(
                    P=P or float(MIN_SCAN_INTERVAL),
                    F=F_effective or 0.0,
                    arrivals_wall_s=arr_work["wall_s"],
                    blocking_s=blocking_once,
                    extra_serial_phases=extra_non_blocking,
                    blocks_global=dual_ev["blocks_global"],
                    blocks_per_job=dual_ev["blocks_per_job"],
                )
                if not s2_item_timeline["feasible"]:
                    d_errors.append("S2 逐条时序排程不可行")
                T_sched = s2_item_timeline["T_scheduled"]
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
            latency = P + F_effective + T if (P is not None and F_effective is not None and T is not None) else None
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
                schedule=arr_work,
                per_item_timeline=s2_item_timeline,
                P=P,
                P_measured=P_measured,
                P_planned=interval,
                F=F_effective,
                F_base_projected=F_base_projected,
                F_measured=F_measured,
                T_observed=T_obs,
                T_retry=T_retry,
                T_blocking=blocking_once,
                insert_maintenance_observed=insert_maint_obs,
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

        if F_effective and s2["T"] and rounds:
            zone = ZoneInfo(calendar.get("timezone", "Asia/Shanghai"))
            D = datetime.fromtimestamp(rounds[-1]["s"], zone).replace(
                hour=0, minute=0, second=0, microsecond=0
            ) + timedelta(days=1)
            L_dt = D - timedelta(seconds=F_effective + s2["T"])
            s2["day_end"] = dict(
                D=D.isoformat(),
                L=L_dt.isoformat(),
                earlier=(L_dt - timedelta(hours=12)).isoformat(),
                fits=F_effective + s2["T"] <= DAY / 2,
                unknown_interval=[rounds[-1]["s"], D.timestamp()],
            )

        # ---- Sensitivity Suite (§11.4) ----
        s1_high_sched = _sched_items("s1_high_stress", population, stress_b, extra_phases)
        s1_high_inc = _sched_items("s1_high_arrivals", 7000 + carry, stress_b, [])
        s1_high_wall = (
            (s1_high_sched["wall_s"] + s1_high_inc["wall_s"] + (s1_scans or 0.0) + (pair.get("startup") or 0.0))
            if (s1_high_sched and s1_high_inc and s1_scans is not None)
            else None
        )
        all_rtv_111 = None
        if stock_b and all(worst_class.get(k) for k in ("R_image", "T", "V")):
            rtv_model_per_item = max(worst_class["R_image"], worst_class.get("R_text", 0.0)) + worst_class["T"] + worst_class["V"]
            rtv_b = dict(
                stock_b,
                name="__sens_rtv__",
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
        slowest_legal = None
        if stock_b and slowest_bucket_class.get("T") and slowest_bucket_class.get("V"):
            sl_per_item = max(slowest_bucket_class.get("R_image", 0.0), slowest_bucket_class.get("R_text", 0.0)) + slowest_bucket_class["T"] + slowest_bucket_class["V"]
            sl_b = dict(
                stock_b,
                name="__sens_slowest__",
                u_model_batch=max(stock_b["u_model_batch"], sl_per_item * stock_b["batch_size"]),
                u_model_tail=max(stock_b["u_model_tail"], sl_per_item * min(stock_b["batch_size"], 32)),
            )
            sl_s1 = _sched_items("sens_slowest_legal_s1", population, sl_b, extra_phases)
            slowest_legal = dict(
                slowest_bucket_model_s=sl_per_item,
                s1_work_s=sl_s1["wall_s"] if sl_s1 else None,
            )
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
            concurrent_timeline=s1_concurrent,
            schedules=dict(backfill=s1_pure_work, daily_1000=s1_daily_1000, carry=s1_carry_sched),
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
            res_obj["degraded_to_serial"] = bool(extrapolate and not pair_verified)
            res_obj["basis"] = (
                "、".join(res_obj["evidence_gaps"])
                if res_obj["evidence_gaps"]
                else (
                    "按可复算隔离批、双流共享竞争实测、到达时序排程与短会话上界条件核验（仅限已覆盖负载范围，非无条件保证）；S2 同步核 P + F + T"
                    if extrapolate
                    else "按分段可执行排程与短会话上界核验；S2 同步核 P + F + T"
                )
            )
        return dict(S1=s1, S2=s2)

    recorded = _run_scenario(extrapolate=False)
    spec = _run_scenario(extrapolate=True)
    spec["cards"] = dict(A100=2, L4=2)
    spec["assumptions"] = [
        "两组 A100 + L4 端点与物理卡完全隔离，每组至少维持单卡实测混合流吞吐，按商品固定分路（奇数差一件），同键重做随原路，L4 不另计加速。",
        "严格采用 §11.3 分段可执行排程：共享段、全局 4 块池、SQLite 单写锁与限流全部按可复算证据排程，绝不凭布尔或文字声明并行，绝不对在途折半。",
        "仅当 dual_pair_evidence（独立端点拓扑、共享配额 >= 2、与原始摘要对齐的隔离混合批相位、双流共享竞争实测）全部核验通过且未超预算时，方给条件达标；该界仅覆盖已测负载范围，非无条件保证。",
        "缺证、摘要/边界不符、共享配额 < 2 或实测低估时退回保守串行并标未证实；M4 禁止提前核漏（须 >= 43200s）。",
    ]
    return dict(inputs=shared_inputs, **recorded, spec=spec)
