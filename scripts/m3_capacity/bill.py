"""Offline recalculation from frozen plan, JSONL clocks and optional card calendar."""

import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from itertools import pairwise
from math import ceil, isfinite
from statistics import median
from zoneinfo import ZoneInfo

from .bill_m4 import calculate_m4
from .evidence import exhausted_failures, visual_demand, visual_funnel_and_pv, visual_slots
from .source import M4_SIZES, SIZES, read, save, sha

DAY = 86400
WEEK = 7 * DAY
HISTORY = {"腕表": 271049, "箱包": 207334, "首饰/饰品": 73277, "服装": 34066, "鞋靴": 13578, "配饰": 350}


def seconds(intervals):
    end = total = 0
    for a, b in sorted(intervals):
        total += max(0, b - max(a, end))
        end = max(end, b)
    return total


def distribution(values):
    v = sorted(values)
    return dict(n=len(v), p50=median(v), p95=v[ceil(0.95 * len(v)) - 1], max=v[-1]) if v else dict(n=0)


def windows(commits, start):
    # Distinct successful terminal IDs only. Count the duration of failed/retried work.
    seen = set()
    spans = []
    pending = 0
    for t, successes in commits:
        pending += len(set(successes) - seen)
        seen.update(successes)
        if pending >= 256:
            spans.append(dict(start=start, end=t, n=pending, seconds_per_item=(t - start) / pending))
            start, pending = t, 0
    return spans


def interruptions(work, available, gap, redo):
    """Same pair, no acceleration. Each interruption consumes capacity in the NEXT session."""
    if available <= redo:
        return None
    count = max(0, ceil((work - available) / (available - redo)))
    return dict(count=count, gap=count * gap, redo=count * redo, wall=work + count * (gap + redo))


def session_wall(work, calendar, redo, *, short):
    # "usable" begins at readiness. Do not charge initial provisioning against it again.
    startup = calendar["startup"] or 0
    length = (min if short else median)(calendar["usable"])
    gap = (max if short else median)(calendar["gap"])
    result = interruptions(work - startup, length, gap, redo)
    if result:
        result.update(wall=result["wall"] + startup, usable=length, gap_per_restart=gap)
    return result


def test_arithmetic():
    assert seconds([(1, 7), (2, 4), (6, 10), (12, 13)]) == 10
    assert interruptions(10, 10, 3, 1)["wall"] == 10
    assert interruptions(20, 10, 3, 1) == dict(count=2, gap=6, redo=2, wall=28)
    assert interruptions(100, 10, 3, 10) is None
    assert windows([(2, list(range(200))), (4, list(range(256)))], 0)[0]["seconds_per_item"] == 4 / 256


def events(folder):
    with (folder / "events.jsonl").open() as f:
        for line in f:
            if line.endswith("\n"):
                yield json.loads(line)


def latest(root, name):
    folders = sorted((root / name).glob("[0-9]*"))
    return folders[-1] if folders else None


def calibrate(root, requested):
    path = root / "concurrency.json"
    if path.exists():
        selected = read(path)["selected"]
        if requested and requested != selected:
            raise ValueError("Frozen concurrency differs")
        return selected
    scores = {}
    for n in (4, 8, 16):
        folder = latest(root, f"c{n}")
        if not folder or not (folder / "done.json").exists():
            if requested:
                break
            raise ValueError("Run c4,c8,c16 together first or give --concurrency")
        rows = list(events(folder))
        finish = rows[-1]
        duration = finish["t"] - rows[0]["t"]
        good = finish["total"] - len(finish["failed"])
        errors = sum(e["event"] == "receipt" and e["status"] != "ok" for e in rows)
        scores[n] = dict(
            errors=errors,
            effective_rate=good / duration,
            queue=distribution(e["wait"] for e in rows if e["event"] == "acquire"),
        )
    selected = requested or min(scores, key=lambda n: (scores[n]["errors"], -scores[n]["effective_rate"]))
    save(path, dict(selected=selected, manual=requested is not None, calibration=scores))
    return selected


def requests(rows, n):
    by_type = defaultdict(list)
    busy = defaultdict(list)
    downloads = []
    for r in rows:
        role = r["role"]
        if role in ("4B", "9B"):
            busy[role].append((r["send"], r["end"]))
            by_type[r["kind"]].append(r)
        elif role == "download":
            downloads.append(r)
    detail = {}
    for kind, group in by_type.items():
        durations = [(r["send"], r["end"]) for r in group]
        endpoints = sorted((t, d) for a, b in durations for t, d in ((a, 1), (b, -1)))
        active = peak = 0
        for _, delta in endpoints:
            active += delta
            peak = max(active, peak)
        buckets = defaultdict(list)
        for r in group:
            key = tuple(
                ceil((r[k] or 0) / step) if r[k] is not None else None
                for k, step in [("input_tokens", 512), ("output_tokens", 128), ("pixels", 50000)]
            )
            buckets[str(key)].append(r)
        bins = {}
        for key, group_bin in buckets.items():
            span = seconds((r["send"], r["end"]) for r in group_bin)
            good = sum(r["ok"] for r in group_bin)
            bins[key] = dict(n=len(group_bin), ok=good, busy=span, q=good / span if span else None)
        good = sum(r["ok"] for r in group)
        vis_vals = [r["visual_tokens"] for r in group if r.get("visual_tokens") is not None]
        in_vals = [r["input_tokens"] for r in group if r.get("input_tokens") is not None]
        out_vals = [r["output_tokens"] for r in group if r.get("output_tokens") is not None]
        finish_reasons = Counter(r.get("finish_reason") for r in group if r.get("finish_reason") is not None)
        detail[kind] = dict(
            n=len(group),
            ok=good,
            peak=peak,
            busy=seconds(durations),
            q=good / seconds(durations) if seconds(durations) else None,
            buckets=bins,
            service=distribution(b - a for a, b in durations),
            queue=distribution(r["wait"] for r in group if "wait" in r),
            input_per_1k=sum(r["input_tokens"] or 0 for r in group) * 1000 / max(1, n),
            output_per_1k=sum(r["output_tokens"] or 0 for r in group) * 1000 / max(1, n),
            visual_tokens_per_1k=(sum(vis_vals) * 1000 / max(1, n)) if vis_vals else None,
            visual_tokens_reported=len(vis_vals),
            max_input=max(in_vals, default=0),
            max_output=max(out_vals, default=0),
            input_dist=distribution(in_vals),
            output_dist=distribution(out_vals),
            finish_reasons=dict(finish_reasons),
            truncated=sum(bool(r.get("truncated") or r.get("finish_reason") == "length") for r in group),
            http200_parse_failed=sum(r["http"] == 200 and not r["ok"] for r in group),
            payload_image_violations=sum(bool(r.get("payload_image_violation")) for r in group),
            missing_usage=sum(r["ok"] and (r["input_tokens"] is None or r["output_tokens"] is None) for r in group),
        )
    union = seconds(busy["4B"] + busy["9B"])
    dl_durations = [(r["send"], r["end"]) for r in downloads]
    return dict(
        types=detail,
        overlap=seconds(busy["4B"]) + seconds(busy["9B"]) - union,
        gpu_seconds_per_1k={k: seconds(v) * 1000 / max(1, n) for k, v in busy.items()},
        gpu_busy_seconds={k: seconds(v) for k, v in busy.items()},
        downloads=dict(
            n=len(downloads),
            ok=sum(r["http"] == 200 for r in downloads),
            bytes=sum(r.get("bytes", 0) for r in downloads),
            busy=seconds(dl_durations),
            service=distribution(b - a for a, b in dl_durations),
        ),
    )


def _decompose_window(w_start, w_end, n_items, kind_label, gpu_intervals, shared_intervals):
    wall = max(0.0, w_end - w_start)
    gpu_u = seconds([(max(w_start, a), min(w_end, b)) for a, b in gpu_intervals if b > w_start and a < w_end])
    shared_ops = seconds([(max(w_start, a), min(w_end, b)) for a, b in shared_intervals if b > w_start and a < w_end])
    non_gpu = max(0.0, wall - gpu_u)
    u_shared = min(wall, max(non_gpu, shared_ops))
    u_model = max(0.0, wall - u_shared)
    return dict(
        kind=kind_label,
        start=w_start,
        end=w_end,
        n=n_items,
        wall=wall,
        gpu_union=gpu_u,
        shared_ops=shared_ops,
        u_shared=u_shared,
        u_model=u_model,
        seconds_per_item=wall / n_items if n_items else None,
    )


def summarize(folder, planned, *, allowed=None, record_db=None, protocol=None):
    counts = Counter()
    waits = defaultdict(list)
    holds = defaultdict(list)
    begin = previous = finish = inject = None
    spans, gaps, responses, commits, scans, probes = [], [], [], [], [], []
    starts, detected, attempts = {}, {}, Counter()
    layers, joint, missing, slots = defaultdict(Counter), Counter(), Counter(), Counter()
    strata = {r["id"]: r["layer"] for r in planned["records"]}
    service = {}
    first_attempts = {}
    all_attempts = []
    applied_by_rid = {}
    target_ids = {}
    target_roles = {}
    dup_notification = None
    peak_wal = peak_rss = total = 0
    ledger_start = 0
    offset = 0
    timing = Counter()
    retry_start = None
    retried = defaultdict(set)
    failures = defaultdict(list)
    rounds = Counter()
    outcomes_legacy = {}
    outcomes_by_ref = {}
    outcomes_by_step = {}
    receipt_steps_per_attempt = Counter()
    unknown_archived = 0
    unsent_receipts = 0
    wal_checkpoints = 0
    wal_checkpoint_ms = 0.0
    gpu_elapsed_intervals = []
    shared_elapsed_intervals = []
    is_m4 = protocol == "m4_v4.2"
    active_start = None
    setup = None
    maintenance_m = None
    for e in events(folder):
        kind = e["event"]
        t = e["t"]
        counts[kind] += 1
        if kind == "setup":
            setup = e
            continue
        if kind == "open":
            if e.get("protocol") == "m4_v4.2" or e.get("schema_version") == "v4.2":
                is_m4 = True
            opening = (setup or e)["t"]
            if previous:
                gaps.append([previous["t"], opening])
                if "end" not in spans[-1]:
                    spans[-1].update(end=previous["t"], elapsed=previous["m"] - begin, crash=True)
                    offset += spans[-1]["elapsed"]
            spans.append(
                dict(
                    start=opening,
                    session=e["session"],
                    revision=e.get("revision"),
                    protocol=e.get("protocol"),
                    primary=e["primary"],
                    secondary=e["secondary"],
                    concurrency=e["concurrency"],
                    free=e["free"],
                )
            )
            begin = (setup or e)["m"]
            setup = None
        elapsed = offset + e["m"] - begin
        if kind == "begin" and not ledger_start:
            ledger_start = e["db"]
        if kind == "begin" and active_start is None:
            active_start = elapsed
        if kind == "start":
            attempts[e["id"]] += 1
        if kind == "retry":
            number = e.get("round", 1)
            for rid in e["ids"]:
                retried[rid].add(number)
            rounds[number] += len(e["ids"])
            if retry_start is None:
                retry_start = elapsed
        if kind == "archive":
            call = e["call"]
            if call["status"] == "failed" and call.get("committed"):
                failures[call["recordId"]].append(call)
            if call["status"] == "unknown":
                unknown_archived += 1
            if call["status"] == "unsent":
                unsent_receipts += 1
        if kind in ("retry_end", "end") and retry_start is not None:
            # Old trials had no retry_end. The active clock excludes inter-session gaps.
            timing["retry"] += elapsed - retry_start
            retry_start = None
        if kind == "response":
            # Record active-elapsed intervals for conservative shared/model window decomposition.
            send_el = offset + e["send"] - begin
            end_el = offset + e["end"] - begin
            if e["role"] in ("4B", "9B"):
                gpu_elapsed_intervals.append((send_el, end_el))
            elif e["role"] == "download":
                shared_elapsed_intervals.append((send_el, end_el))
            # Preserve monotonic duration, align epochs across process restarts.
            for field in ("send", "end"):
                e[field] += e["t"] - e["m"]
            responses.append(e)
        if kind == "receipt":
            status_val = e["status"]
            ok_flag = status_val == "ok"
            if status_val == "unsent":
                unsent_receipts += 1
            ref = e.get("receipt_ref") or ("/".join(e["receipt"]) if isinstance(e.get("receipt"), list) else None)
            if ref:
                outcomes_by_ref[ref] = ok_flag
            step = e.get("step")
            ordinal = e.get("ordinal") or 1
            if step and e.get("id") is not None and e.get("attempt") is not None:
                outcomes_by_step[(e["id"], e["attempt"], step, ordinal)] = ok_flag
                if status_val != "unsent":
                    receipt_steps_per_attempt[(e["id"], e["attempt"], step)] += 1
            if e.get("tier") in ("advanced", "default"):
                role = "4B" if e["tier"] == "advanced" else "9B"
                outcomes_legacy[e["id"], e["attempt"], role] = ok_flag
            counts[status_val + "_receipt"] += 1
            if e.get("redo"):
                counts["redo"] += 1
            if "elapsed" in e and e["elapsed"] > 0:
                shared_elapsed_intervals.append((max(0.0, elapsed - e["elapsed"]), elapsed))
        if kind in ("register", "read", "prepared"):
            if "elapsed" in e and e["elapsed"] > 0:
                shared_elapsed_intervals.append((max(0.0, elapsed - e["elapsed"]), elapsed))
        if kind == "complete":
            if "visual" in e:
                is_m4 = True
            rid = e["id"]
            if rid not in first_attempts:
                first_attempts[rid] = e
            all_attempts.append(e)
            service[rid] = e
            timing["early_group_cpu_reported"] += e.get("early_group_cpu_ms", 0) / 1000
        if kind == "image":
            counts[e["status"]] += 1
            timing["downloaded_bytes"] += e.get("raw_len", 0)
        if kind == "probe":
            outcomes_legacy[e["id"], e["attempt"], "9B"] = e["status"] == "ok"
            probes.append(e)
        if kind == "read":
            counts["rows_read"] += len(e["ids"])
        if kind == "sql" and e["plan"]:
            counts["examined"] += e["examined"] or 0
            counts["missing_plan_rows"] += e["examined"] is None
            counts["returned"] += e["n"]
            timing["mysql_bytes"] += e["bytes"]
            timing["mysql_select"] += e["select_s"]
            timing["explain"] += e["explain_s"]
        if "elapsed" in e:
            timing[kind] += e["elapsed"]
        if kind in ("writer", "acquire", "block_wait"):
            waits[e.get("role", kind)].append(e["wait"])
        if kind in ("release", "block_release", "writer_release"):
            hold_key = e.get("role") or ("block" if kind == "block_release" else "writer")
            if "hold" in e:
                holds[hold_key].append(e["hold"])
        if kind == "inbox":
            for rid in e["ids"]:
                detected.setdefault(rid, t)
        if kind == "injection":
            inject = e.get("source_commit_t", t)
            if e.get("targets"):
                target_ids = {rid: None for rid in e["targets"]}
                target_roles = {
                    e.get("inserted"): "inserted",
                    e.get("rewritten"): "rewritten",
                    e.get("cache_refs_changed"): "cache_refs_changed",
                    e.get("image_changed"): e.get("image_mutation_kind") or "image_changed",
                }
            else:
                target_ids = {e["inserted"]: None, e["rewritten"]: None}
                target_roles = {e["inserted"]: "inserted", e["rewritten"]: "rewritten"}
        if kind == "duplicate_notification":
            dup_notification = {k: v for k, v in e.items() if k not in ("event", "part", "t", "m")}
        if kind == "maintenance_begin":
            maintenance = t
            maintenance_m = elapsed
        if kind == "maintenance_end":
            timing["maintenance"] += t - maintenance
            if maintenance_m is not None:
                shared_elapsed_intervals.append((maintenance_m, elapsed))
                maintenance_m = None
        if kind == "insertion":
            counts["backlog_active"] += int(e["backlog_active"])
        if kind == "scan_start":
            starts[e["number"]] = (t, elapsed)
        if kind == "scan_end":
            start, clock = starts[e["number"]]
            scans.append(
                dict(
                    s=start,
                    e=t,
                    F=max(t - start, elapsed - clock),
                    n=sum(s["scanned"] for s in e["scopes"]),
                    changes=sum(s["differences"] for s in e["scopes"]),
                    scopes=e["scopes"],
                )
            )
            if "deviation" in e:
                scans[-1]["deviation"] = dict(number=e["number"], **e["deviation"])
        if kind == "commit":
            stats = e["stats"]
            timing["ledger"] += stats["ledgerCommitWallMs"] / 1000
            timing["group_cpu"] += stats["groupingCpuMs"] / 1000
            timing["early_group_cpu"] += stats.get("earlyGroupingCpuMs", 0) / 1000
            for cp_ev in stats.get("walCheckpoints") or ():
                wal_checkpoints += 1
                if isinstance(cp_ev, dict):
                    wal_checkpoint_ms += float(cp_ev.get("wallMs") or cp_ev.get("elapsedMs") or 0.0)
            barrier_s = e.get("barrier_s") or (stats.get("groupingAndLedgerWallMs", 0) / 1000)
            if barrier_s > 0:
                shared_elapsed_intervals.append((max(0.0, elapsed - barrier_s), elapsed))
            if e.get("visual_applied"):
                applied_by_rid.update(e["visual_applied"])
            ok = []
            for rid, outcome in zip(e["ids"], stats["outcomes"], strict=True):
                counts[outcome] += 1
                if outcome in ("difference", "failed"):
                    detected.setdefault(rid, t)
                if outcome in ("cached", "ok"):
                    if rid in detected:
                        waits["detected_to_commit"].append(t - detected.pop(rid))
                    if rid in target_ids:
                        target_ids[rid] = dict(
                            role=target_roles.get(rid),
                            source=inject,
                            committed=t,
                            latency=t - inject,
                        )
                    ok.append(rid)
            if e["kind"] != "scan":
                commits.append((elapsed, ok))
                timing["begin_to_commit"] = elapsed - (active_start or 0)
        if kind == "finish":
            finish = e
            total = e["total"]
        if kind in ("pause", "finish"):
            spans[-1]["end"] = t
            spans[-1]["elapsed"] = e["m"] - begin
            offset = elapsed
        peak_wal = max(peak_wal, e.get("wal", 0))
        peak_rss = max(peak_rss, e.get("rss_kb", 0))
        previous = e
    if not finish:
        return dict(complete=False, spans=spans, gaps=gaps, counts=counts)

    # Strict per-attempt call budget verification (never check only the last attempt!).
    call_violations = []
    for e in all_attempts:
        c = e.get("calls") or {}
        key = tuple(c.get(k, 0) for k in ("calls4bText", "calls4bImage", "calls9bText", "calls9bVisual"))
        r_total = key[0] + key[1]
        t_calls, v_calls = key[2], key[3]
        img_fetches = receipt_steps_per_attempt.get((e.get("id"), e.get("attempt"), "image_fetch"), 0)
        if is_m4:
            over = r_total > 1 or t_calls > 1 or v_calls > 1 or (t_calls + v_calls) > 2 or img_fetches > 1
        else:
            over = r_total > 1 or t_calls > 1 or v_calls != 0 or img_fetches > 1
        if over:
            counts["over_calls"] += 1
            call_violations.append(
                dict(id=e.get("id"), attempt=e.get("attempt"), calls=c, image_fetches=img_fetches)
            )

    for rid, e in service.items():
        c = e["calls"]
        key = tuple(c.get(k, 0) for k in ("calls4bText", "calls4bImage", "calls9bText", "calls9bVisual"))
        joint[str(key)] += 1
        layer = layers[strata[rid]]
        layer["n"] += 1
        layer["route/" + e["category"]] += 1
        layer.update(dict(zip(["R_text", "R_image", "T", "V"], key, strict=True)))
        slots.update(e["slots"])
        missing.update(e["absent"] + e["missing"])

    # Exact receipt correlation (step/receipt_ref first; legacy role fallback only for pre-M4 logs).
    http200_parse_failed = 0
    for r in responses:
        ref = r.get("receipt_ref")
        step = r.get("step")
        ordinal = r.get("ordinal") or 1
        if ref and ref in outcomes_by_ref:
            matched_ok = outcomes_by_ref[ref]
        elif step and (r.get("id"), r.get("attempt"), step, ordinal) in outcomes_by_step:
            matched_ok = outcomes_by_step[(r.get("id"), r.get("attempt"), step, ordinal)]
        else:
            matched_ok = outcomes_legacy.get((r.get("id"), r.get("attempt"), r["role"]), False)
        r["ok"] = r["http"] == 200 and matched_ok
        if r["role"] in ("4B", "9B") and r["http"] == 200 and not r["ok"]:
            http200_parse_failed += 1
        # Verify real image payload matches classified request kind (prevent leaking pixels to pure T).
        if r["role"] in ("4B", "9B") and r.get("payload_has_image") is not None:
            has_img = bool(r["payload_has_image"])
            bad_img = (
                (r["kind"] in ("T", "R_text") and has_img)
                or (r["kind"] in ("V", "R_image") and not has_img)
                or (r["kind"] in ("T", "R_text") and (r.get("pixels") or 0) > 0)
            )
            r["payload_image_violation"] = bad_img
            if bad_img:
                counts["payload_image_violations"] += 1

    last = active_start or 0
    seen = set()
    for timestamp, ids in commits:
        newly = set(ids) - seen
        if newly:
            for rid in newly:
                layers[strata[rid]]["allocated_s"] += (timestamp - last) / len(newly)
            seen.update(newly)
            last = timestamp
    good = total - len(finish["failed"])
    remaining = retried.keys() & {r["id"] for r in finish["failed"]}
    if retry_start is not None:
        timing["retry"] += elapsed - retry_start
    if probes:
        final_probes = {r["id"]: r for r in probes}
        total = len(final_probes)
        good = sum(e["status"] == "ok" for e in final_probes.values())
    steady = windows(commits, active_start or 0)
    batch_windows = []
    for s_win in steady:
        batch_windows.append(
            _decompose_window(
                s_win["start"], s_win["end"], s_win["n"], "steady", gpu_elapsed_intervals, shared_elapsed_intervals
            )
        )
    if good > 0 and elapsed > (active_start or 0):
        batch_windows.append(
            _decompose_window(
                active_start or 0, elapsed, good, "whole", gpu_elapsed_intervals, shared_elapsed_intervals
            )
        )

    raw = sha(folder / "events.jsonl")
    if (folder / "done.json").exists() and read(folder / "done.json")["events_sha256"] != raw:
        raise ValueError(f"Timing digest mismatch in {folder}")

    triggers = None
    funnel = None
    bundle_file = folder / record_db if record_db else None
    if service and planned["records"]:
        if is_m4:
            funnel = visual_funnel_and_pv(
                planned, first_attempts, all_attempts, applied_by_rid, layers, allowed or {}, bundle_file
            )
        else:
            triggers = visual_demand(planned, service, layers, allowed or {}, bundle_file)

    resolution = exhausted_failures(folder, finish, retried, failures)
    req_summary = requests(responses, good)
    v_resps = [r for r in responses if r["kind"] == "V"]
    visual_summary = (
        dict(
            ok=sum(r["ok"] for r in v_resps),
            total=len(v_resps),
            max_pixels=max((r.get("pixels") or 0 for r in v_resps if r["ok"]), default=0),
            max_output=max((r["output_tokens"] or 0 for r in v_resps if r["ok"]), default=0),
            max_input=max((r["input_tokens"] or 0 for r in v_resps if r["ok"]), default=0),
            truncated=sum(bool(r.get("truncated") or r.get("finish_reason") == "length") for r in v_resps),
        )
        if is_m4
        else dict(
            ok=good,
            upper=max((r["pixels"] for r in probes if r["upper"] and r["status"] == "ok"), default=0),
            typical=sum(not r["upper"] and r["status"] == "ok" for r in probes),
            max_output=max((r["output_tokens"] or 0 for r in v_resps if r["ok"]), default=0),
            max_input=max((r["input_tokens"] or 0 for r in v_resps if r["ok"]), default=0),
        )
    )

    return dict(
        complete=True,
        protocol="m4_v4.2" if is_m4 else "m3_v4.1",
        path=str(folder / "events.jsonl"),
        sha256=raw,
        counts=counts,
        call_violations=call_violations,
        accounting=dict(
            succeeded_items=good,
            technical_failed_items=len(finish["failed"]),
            http200_parse_failed=http200_parse_failed,
            unknown_in_flight=unknown_archived,
            cached_commits=counts["cached"],
            unsent_receipts=unsent_receipts,
            redo_receipts=counts["redo"],
            exhausted_manual=len(resolution["manual"]),
            total_attempts=len(all_attempts),
            first_attempts=len(first_attempts),
        ),
        timing=timing,
        wal=dict(checkpoints=wal_checkpoints, checkpoint_ms=round(wal_checkpoint_ms, 3)),
        spans=spans,
        gaps=gaps,
        active=elapsed,
        wall=t - spans[0]["start"],
        good=good,
        unique=total,
        failed=finish["failed"],
        debt=finish["debt"],
        resolution=resolution,
        visual_triggers=triggers,
        visual_funnel=funnel,
        retries=dict(
            rounds=rounds,
            unique=len(retried),
            recovered=len(retried.keys() - remaining),
            failed=len(remaining),
            active=timing["retry"],
        ),
        repeated=sum(v - 1 for v in attempts.values()),
        per_item=elapsed / good if good else None,
        steady=steady,
        batch_windows=batch_windows,
        slow=max([elapsed / good] + [s["seconds_per_item"] for s in steady]) if good else None,
        waits={k: distribution(v) for k, v in waits.items()},
        holds={k: distribution(v) for k, v in holds.items()},
        joint=joint,
        layers=layers,
        abstentions={k: dict(n=v, missing=missing[k], rate=missing[k] / v) for k, v in slots.items()},
        requests=req_summary,
        scans=scans,
        controlled=target_ids,
        duplicate_notification=dup_notification,
        visual=visual_summary,
        disk=dict(
            growth=max(0, finish["db"] - ledger_start),
            wal_peak=peak_wal,
            bundle=finish["bundle"],
            rss_kb=peak_rss,
            free=finish.get("free", spans[-1]["free"]),
        ),
    )


def pair_calendar(data, stages, errors):
    """Co-resident models share one physical clock and one card-hour bill."""
    cards = defaultdict(list)
    exclusive_cards = defaultdict(list)
    shared_cards = defaultdict(list)
    periods = {}
    pricing = {}
    topology = data.get("topology")
    if topology not in (None, "shared_a100", "a100_l4"):
        raise ValueError("Unknown recorded topology")
    for row in data.get("sessions", []):
        if not valid_session(row):
            errors.append("会话卡型、时间或身份字段缺失")
            continue
        session = row["id"]
        shared = row["9B"]["id"] == row["4B"]["id"]
        actual = "shared_a100" if shared else "a100_l4"
        if topology and topology != actual:
            errors.append(f"{session} 录制卡型与其他会话或声明不一致")
        topology = topology or actual
        bounds = []
        for role, target in [("9B", "A100"), ("4B", "A100" if shared else "L4")]:
            c = row[role]
            a, b = c["start"], c["end"]
            if not c["id"] or c["type"] != target or not 0 < a < b or not isfinite(b):
                errors.append(f"{session} {role} 缺目标卡或有效占用区间")
            if not c.get("service") or not c.get("exclusive"):
                errors.append(f"{session} 服务配置或独占凭据不足")
            cards[c["id"]].append((a, b))
            if c.get("exclusive"):
                exclusive_cards[c["id"]].append((a, b))
            else:
                shared_cards[c["id"]].append((a, b))
            if "price" in c:
                pricing[c["id"]] = c["price"]
            bounds.append((a, b))
        a, b = max(v[0] for v in bounds), min(v[1] for v in bounds)
        if session in periods or not a <= row["ready"] < b or session == "unknown":
            errors.append(f"{session} 会话身份或就绪时刻无效")
            continue
        periods[session] = (a, row["ready"], b)
    used = set()
    for name, stage in stages.items():
        if name == "scan":
            continue
        for s in stage["spans"]:
            key = s["session"]
            if key not in periods:
                errors.append("卡型或会话日历缺失 " + key)
                continue
            a, _, b = periods[key]
            if not a <= s["start"] <= s["end"] <= b:
                errors.append(f"{key} 未覆盖 {name} 录制")
            used.add(key)
    ordered = sorted(periods[k] for k in used)
    gap = [nxt[1] - prev[2] for prev, nxt in pairwise(ordered)]
    if len(ordered) < 2 or any(g < 0 for g in gap):
        errors.append("缺连续跨会话样本")
        gap = []
    lengths = [b - ready for a, ready, b in ordered]
    hours = {key: seconds(v) / 3600 for key, v in cards.items()}
    excl_hours = {key: seconds(exclusive_cards[key]) / 3600 for key in cards}
    shared_hours = {key: seconds(shared_cards[key]) / 3600 for key in cards}
    charges = {k: pricing[k] * v for k, v in hours.items() if k in pricing}
    return dict(
        topology=topology or "unknown",
        hours=hours,
        exclusive_hours=excl_hours,
        shared_hours=shared_hours,
        charges=charges,
        total_charge=sum(charges.values()) if charges and charges.keys() == hours.keys() else None,
        usable=lengths,
        gap=gap,
        longest=max(gap, default=None),
        startup=max((ready - a for a, ready, b in ordered), default=None),
    )


def valid_session(row):
    if not row.get("id") or not isinstance(row.get("ready"), (float, int)):
        return False
    for role in ("9B", "4B"):
        c = row.get(role) or {}
        if not c.get("type") or not c.get("id"):
            return False
        if any(not isinstance(c.get(k), (float, int)) for k in ("start", "end")):
            return False
    return True


def demand(sample, weights, visual, rate, stress=False):
    """Compare reweighted endpoint demand with the slow direct contiguous window."""
    types = sample["requests"]["types"]
    costs = {k: 1 / v["q"] for k, v in types.items() if v["q"]}
    costs["V"] = 1 / rate if rate else None
    probs = Counter()
    support = 0
    allocated = 0
    for layer, n in weights.items():
        r = sample["layers"].get(layer)
        if r and r["n"]:
            support += n
            allocated += n * r["allocated_s"] / r["n"]
            for key in ("R_text", "R_image", "T"):
                probs[key] += n * r[key] / r["n"]
            probs["V"] += n * r.get("V_reserved", r["n"]) / r.get("V_population", r["n"])
    if not support:
        return None
    probs = {k: v / support for k, v in probs.items()}
    population = sum(weights.values())
    # Unrepresented strata cannot be assumed to need zero visual work.
    probs["V"] = (probs["V"] * support + (population - support)) / population
    d4 = sum(probs[k] * costs.get(k, 0) for k in ("R_text", "R_image"))
    d9 = probs["T"] * costs.get("T", 0)
    if stress:
        d4 = max(costs.get("R_text", 0), costs.get("R_image", 0))
        d9 = costs.get("T", 0)
        probs["V"] = 1
    if not sample["slow"]:
        return None
    weighted = allocated / support
    direct = max(sample["slow"], weighted)
    extra_v = probs["V"] * visual if visual is not None else None
    endpoint_v = probs["V"] / rate if rate else None
    # At most the measured union of in-flight requests is parallelizable.
    # Keep the slow-window premium and all time outside this union serial.
    requests = sample["requests"]
    union = sum(requests["gpu_busy_seconds"].values()) - requests["overlap"]
    parallel = min(direct, union / sample["good"])
    b = spec_b = None
    if extra_v is not None and endpoint_v is not None:
        parallel += min(extra_v, endpoint_v)
        b = max(direct + extra_v, d4, d9 + endpoint_v)
        spec_b = max(direct + extra_v - parallel / 2, d4 / 2, (d9 + endpoint_v) / 2)
    return dict(
        d4=d4,
        d9_text=d9,
        d9=d9 + endpoint_v if rate else None,
        p=probs,
        coverage=support / population,
        cost=costs,
        slow=sample["slow"],
        extra_v=extra_v,
        reweighted=weighted,
        overlap_loss=sample["slow"] - max(d4, d9),
        parallel_seconds=parallel,
        b=b,
        spec_b=spec_b,
    )


def schedule(parts, limit, calendar, redo, errors, latency=None):
    missing = [k for k, v in parts.items() if v is None]
    subtotal = sum(v for v in parts.values() if v is not None)
    raw = None if missing else subtotal
    sensitivity = {}
    if calendar["usable"] and calendar["gap"] and raw is not None:
        for key in ("normal", "short"):
            sensitivity[key] = session_wall(raw, calendar, redo, short=key == "short")
        if not sensitivity["short"]:
            errors.append("短会话不足以重做未交块")
    short = sensitivity.get("short")
    wall = short["wall"] if short else raw
    if missing:
        errors.append("未计入工时 " + ",".join(missing))
    over = (latency is not None and latency > DAY) or (wall is not None and wall > limit)
    return dict(
        parts=parts,
        subtotal=subtotal,
        subtotal_over_budget=subtotal > limit,
        remaining_before_missing=limit - subtotal,
        missing_parts=missing,
        base=raw,
        sensitivity=sensitivity,
        wall=wall,
        budget=limit,
        stoppage_budget=limit - raw if raw is not None else None,
        margin=limit - wall if wall is not None else None,
        evidence_gaps=sorted(set(errors)),
        verdict="未证实" if errors else ("超线" if over else "达标"),
    )


def calculate(plan, stages, calendar):
    if plan.get("identity", {}).get("schema_version") == "v4.2":
        return calculate_m4(plan, stages, calendar, pair_calendar)
    errors = []
    numeric = [
        calendar.get("population", 600000),
        calendar.get("carry", 0),
        *calendar.get("extra_seconds", {}).values(),
        *calendar.get("layers", {}).values(),
    ]
    if any(type(n) not in (int, float) or n < 0 or not isfinite(n) for n in numeric) or not numeric[0]:
        raise ValueError("Invalid cost or population inputs")
    if plan["identity"]["fixture"]:
        errors.append("虚构夹具与回环服务")
    missing = [k for k in SIZES if k not in stages]
    if missing:
        errors.append("缺录制段 " + ",".join(missing))
    manual = {}
    for key, s in stages.items():
        resolution = s.get("resolution", {})
        if resolution.get("manual"):
            manual[key] = resolution["manual"]
        if key != "scan" and resolution.get("pending", s["failed"] or s["debt"]["n"]):
            errors.append(key + " 有未结失败或欠账")
        if s["counts"]["over_calls"]:
            errors.append(key + " 逐件请求次数超限")
        if any(r["missing_usage"] for r in s["requests"]["types"].values()):
            errors.append(key + " 请求缺 usage")
    for key, n in (("stock", 3072), ("daily", 1000), ("stress", 1000)):
        if key in stages and (stages[key]["unique"] < n or len(stages[key]["steady"]) < 2):
            errors.append(key + " 样本量或完整稳态窗不足")
    if "insert" in stages and (
        not stages["insert"]["counts"]["backlog_active"] or not stages["insert"]["timing"]["maintenance"]
    ):
        errors.append("缺存量中插增量或维护等待")
    pair = pair_calendar(calendar, stages, errors)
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
    if not scan.get("counts", {}).get("examined") or scan["counts"]["missing_plan_rows"]:
        errors.append("缺 PK 实查行数")
    population = calendar.get("population", 600000)
    weights = calendar.get("layers") or plan["layers"]
    if not calendar.get("layers") or sum(weights.values()) != population or not calendar.get("census_source"):
        errors.append("缺当期同范围分层，使用允许集权重和约 60 万基数")
    if not calendar.get("scan_basis"):
        errors.append("缺全规模扫描与差异交接外推依据")
    versioned = plan["identity"].get("source_image_versions", False)
    cycle = stages.get("cycle", {}).get("scans", [])
    size = plan["segments"]["cycle"]["count"]
    verified = versioned and [(r["n"], r["changes"]) for r in cycle] == [(size - 1, 0), (size, 2)]
    if not verified:
        errors.append("缺有基线核漏证据，受控两轮应仅发现插入与改写")
    v = stages.get("visual", {})
    bounds = v.get("visual", {})
    rate = v.get("requests", {}).get("types", {}).get("V", {}).get("q")
    visual = v.get("per_item")
    if not rate or not bounds.get("typical") or bounds.get("upper", 0) < 200704:
        errors.append("缺同卡 V 普通或像素上限探测")
    if (
        not calendar.get("visual_basis")
        or not calendar.get("visual_output")
        or not calendar.get("visual_input")
        or bounds.get("max_output", 0) < calendar.get("visual_output", 0)
        or bounds.get("max_input", 0) < calendar.get("visual_input", 0)
    ):
        errors.append("V 真实生成长度或输入覆盖未证实")
    if v and v["good"] < plan["segments"]["visual"]["count"]:
        errors.append("V 探测含未成功项")
    if v and v["counts"].get("visual_request", 0) < v["good"]:
        errors.append("V 缺严格合并看图请求证据")
    loads = {}
    for name in ("stock", "daily", "stress", "insert", "burst"):
        if name not in stages:
            continue
        mass = weights if name == "stock" else plan["segments"][name]["layers"]
        load = demand(stages[name], mass, visual, rate)
        if not load:
            errors.append(name + " 缺有效完成")
            continue
        if load["coverage"] < 1:
            errors.append(name + " 分层缺口")
        triggers = stages[name].get("visual_triggers")
        if not triggers or triggers.get("missing_profile") or triggers.get("image_from_plan"):
            errors.append(name + " 缺视觉触发证据")
        loads[name] = load
        if name == "stress":
            loads["high"] = demand(stages[name], mass, visual, rate, stress=True)
    shared = dict(
        sessions=pair,
        loads=loads,
        population=population,
        weights=weights,
        history=HISTORY,
        visual_seconds_per_request=visual,
        visual_basis="有主图且白名单槽在结构化与文本抽取后仍缺失，每件合并一次。按通过图像质量筛选前的上界预留。",
        manual_review=manual,
        retry_policy="同键同摘要两轮重做耗尽后转人工，停止自动重排。原 failed 和水位欠账保留。",
        image_policy=dict(
            recorded_source_versions=versioned,
            baseline_verified=verified,
            policy="有成功基线时按有序 URL 和源 cacheRefs 判版，新增或变更的输入在增量中只计一次",
            limitation="源引用未变的外部换图不可发现。冷库差异另报，不能视作已建立基线。",
        ),
        revalidation_per_round=0,
        observed_gap_s=seconds(gap for s in stages.values() for gap in s["gaps"]),
        second_pair_contribution=0,
        calendar=calendar,
    )

    worst = {}
    for name in ("stock", "daily", "stress", "insert", "burst"):
        for kind, stats in stages.get(name, {}).get("requests", {}).get("types", {}).items():
            if stats["q"]:
                worst[kind] = max(worst.get(kind, 0), 1 / stats["q"])
    if not all(worst.get(k) for k in ("R_image", "R_text", "T")):
        errors.append("缺 R 纯文、带图或 T 的持续速率")
    shared["worst"] = worst
    interval = plan["identity"].get("scan_interval", 0)
    shared["rounds_per_day"] = max(2, ceil(DAY / interval)) if interval else 2
    shared["redo_seconds_per_interruption"] = inter.get("repeated", 0) * (inter.get("slow") or 0)
    if not calendar.get("backlog_source") or "carry" not in calendar or "extra_seconds" not in calendar:
        errors.append("缺期初欠账与窗口外开销凭据")
    if "stock" in stages:
        disk = stages["stock"]["disk"]
        n = max(1, stages["stock"]["unique"])
        db = ceil(disk["growth"] * population / n)
        images = ceil(disk["bundle"] * population / n)
        backlog = ceil(scan.get("disk", {}).get("growth", 0) * population / plan["eligible"])
        required = 2 * db + images + disk["wal_peak"] + backlog
        shared["disk"] = dict(
            db=db, rebuild=db, images=images, wal=disk["wal_peak"], backlog=backlog,
            total=required, margin=disk["free"] - required,
        )
    measured = scenario(plan, stages, shared, errors, extrapolate=False)
    shared.update(measured.pop("unit_costs"))
    # Keep the previous policy visible as a counterfactual, with the corrected
    # stock unit price. The 2nd cold scan is not a steady-state delta count.
    mutable = ceil(population * plan["image_count"] / plan["eligible"])
    daily = mutable * shared["rounds_per_day"] * shared["b_stock"] if shared["b_stock"] else None
    shared["image_policy"]["legacy"] = dict(
        items_per_round=mutable, S1_seconds=7 * daily if daily is not None else None, S2_seconds=daily,
    )
    spec = scenario(plan, stages, shared, errors, extrapolate=True)
    spec["cards"] = dict(A100=2, L4=2)
    spec["assumptions"] = [
        "两组 9B/A100 + 4B/L4 同时可用，每组至少维持录制组吞吐，按商品均分，无额外 L4 加速。",
        "仅将两端请求在途区间并集与 V 服务秒数折半，图床、单写等共享资源须能承载双流。",
        "慢窗溢价、非请求耗时、扫描、重启、窗口外开销和已观测时延下限不折半。沿用同一会话交集假设。",
    ]
    return dict(inputs=shared, **measured, spec=spec)


def scenario(plan, stages, inputs, errors, *, extrapolate):
    calendar = inputs["calendar"]
    population = inputs["population"]
    pair = inputs["sessions"]
    scan = stages.get("scan", {})
    rounds = scan.get("scans", [])
    redo = inputs["redo_seconds_per_interruption"]
    rounds_per_day = inputs["rounds_per_day"]
    worst = inputs["worst"]
    unit = "spec_b" if extrapolate else "b"

    def b(name):
        return inputs["loads"].get(name, {}).get(unit)

    bs, bd, stress = b("stock"), b("daily"), b("high")
    if stress:
        service_v = inputs["loads"]["high"]["cost"]["V"]
        peak = max(worst.get("R_text", 0), worst.get("R_image", 0), worst.get("T", 0) + service_v)
        stress = max(stress, peak / 2 if extrapolate else peak)
    if all(x is not None for x in (bd, b("insert"), b("burst"))):
        bd = max(bd, b("insert"), b("burst"))
    F = max((r["F"] for r in rounds), default=None)
    projected = max((r["F"] * max(1, population / r["n"]) for r in rounds if r["n"]), default=None)
    measured = max((r2["s"] - r1["s"] for r1, r2 in pairwise(rounds)), default=None)
    deviations = [r["deviation"] for r in rounds if "deviation" in r]
    interval = plan["identity"].get("scan_interval", 0)
    P = max(measured, interval) if deviations and measured is not None else measured
    carry = calendar.get("carry", 0)
    extras = calendar.get("extra_seconds", {})
    # Calibration trials already include their own inbox, retries, maintenance and WAL.
    # Only out-of-window overhead can appear here.
    cost = dict(
        startup=pair["startup"] or 0,
        **{key: extras.get(key, 0) for key in ("maintenance", "retry", "blocking", "catchup", "close")},
    )

    def daily_parts(volume, per_item):
        return dict(
            **cost,
            full_scans=rounds_per_day * projected if projected else None,
            arrivals=(volume + carry) * per_item if per_item else None,
            image_rechecks=0,
        )

    s2_errors = errors.copy()
    if not P or not projected or not interval or projected > P:
        s2_errors.append("缺可执行的相邻全扫周期，短间隔连扫不能证明时延上界")
    cycle = stages.get("cycle", {})
    observed = cycle.get("controlled", {})
    manual_ids = {r["id"] for r in inputs["manual_review"].get("cycle", [])}
    if len(observed) != 2 or any(not value and rid not in manual_ids for rid, value in observed.items()):
        s2_errors.append("受控插入、改写、漏回调未结清")
    observed_bound = max((v["latency"] for v in observed.values() if v), default=0)
    T0 = max((s["waits"].get("detected_to_commit", {}).get("max", 0) for s in stages.values()), default=0)
    # Whole-window per-item rates already charge the retries. Also bound T by
    # the slowest measured retry phase, including a terminal unsuccessful round.
    retry_bound = max((s["timing"].get("retry", 0) for s in stages.values()), default=0)

    def daily_schedule(volume, per_item):
        gaps = s2_errors.copy()
        T = None
        if per_item:
            T = max(T0, retry_bound, (volume + carry) * per_item) + sum(cost.values())
            if pair["usable"] and pair["gap"]:
                adjusted = session_wall(T, pair, redo, short=True)
                if adjusted:
                    T = adjusted["wall"]
                else:
                    gaps.append("无法在会话内消化积压")
        latency = P + projected + T if P and projected and T else None
        result = schedule(daily_parts(volume, per_item), DAY, pair, redo, gaps, max(latency or 0, observed_bound))
        result.update(
            P=P,
            F=projected,
            F_measured=F,
            T_observed=T0,
            T_retry=retry_bound,
            T=T,
            latency=latency,
            latency_margin=DAY - latency if latency else None,
        )
        return result

    s2 = daily_schedule(1000, bd)
    if deviations:
        s2.update(
            deviations=deviations, P_measured=measured, P_planned=interval,
            P_basis="已批偏差，P 按计划值保守核算，取实测最大间隔与计划间隔的较大值",
        )
    T = s2["T"]
    s2.update(
        controlled=observed,
        controlled_max_latency=observed_bound,
        cold_unsettled=scan.get("debt", {}).get("n"),
        cold_replay_s=scan["debt"]["n"] * bs if scan and bs else None,
        unknown_since=rounds[-1]["s"] if rounds else None,
        actual=daily_schedule(plan["segments"]["daily"]["count"], b("daily")),
        high=daily_schedule(1000, stress),
    )
    if projected and T and rounds:
        zone = ZoneInfo(calendar.get("timezone", "Asia/Shanghai"))
        D = datetime.fromtimestamp(rounds[-1]["s"], zone).replace(
            hour=0, minute=0, second=0, microsecond=0
        ) + timedelta(days=1)
        L = D - timedelta(seconds=projected + T)
        s2["day_end"] = dict(
            D=D.isoformat(),
            L=L.isoformat(),
            earlier=(L - timedelta(hours=12)).isoformat(),
            fits=projected + T <= DAY / 2,
            unknown_interval=[rounds[-1]["s"], D.timestamp()],
        )
    backfill = population * bs if bs else None
    pure = schedule(dict(**cost, backfill=backfill), WEEK, pair, redo, errors.copy())
    parallel = dict(
        **cost,
        backfill=backfill,
        arrivals=(7000 + carry) * bd if bd else None,
        full_scans=7 * rounds_per_day * projected if projected else None,
        image_rechecks=0,
    )
    s1 = schedule(parallel, WEEK, pair, redo, errors.copy())
    s1.update(
        pure=pure,
        high=schedule(
            dict(
                parallel,
                backfill=population * stress if stress else None,
                arrivals=(7000 + carry) * stress if stress else None,
            ),
            WEEK,
            pair,
            redo,
            errors.copy(),
        ),
    )
    for result, names in ((s1, ("stock",)), (s2, ("daily", "burst", "insert", "cycle"))):
        result["per_item_blockers"] = [
            key + " 终态失败待人工处理，逐条成功入账未证实" for key in names if key in inputs["manual_review"]
        ]
        result["extrapolated"] = extrapolate
        result["wall_hours"] = result["wall"] / 3600 if result["wall"] is not None else None
        result["basis"] = (
            "、".join(result["evidence_gaps"])
            if result["evidence_gaps"]
            else "按短会话保守墙钟与预算比对，S2 同时核 P + F + T"
        )
    estimate = calendar.get("scan_estimate")
    if not rounds and estimate:
        # An operator-supplied cold round can illustrate the scale, never fill
        # measured P/F, calendar gaps or the acceptance wall clock.
        for field in ("rows", "seconds"):
            value = estimate.get(field)
            if type(value) not in (int, float) or not isfinite(value) or value <= 0:
                raise ValueError("Invalid cold scan estimate")
        cold_f = estimate["seconds"] * max(1, population / estimate["rows"])
        for result, days in ((s1, 7), (s2, 1)):
            if result["missing_parts"] == ["full_scans"]:
                scans = days * rounds_per_day * cold_f
                work = result["subtotal"] + scans
                result["illustration"] = dict(
                    F=cold_f, full_scans=scans, work=work, remaining=result["budget"] - work,
                )
        if "illustration" in s2 and interval and T:
            latency = interval + cold_f + T
            s2["illustration"].update(planned_P=interval, latency=latency, latency_margin=DAY - latency)
    return dict(unit_costs=dict(b_stock=bs, b_daily=bd, b_stress=stress), S1=s1, S2=s2)


def report(root, calendar_path, profile_path=None, *, segments=None):
    if sha(root / "plan.json") != (root / "plan.sha256").read_text().strip():
        raise ValueError("Timing plan digest mismatch")
    plan = read(root / "plan.json")
    is_m4 = plan.get("identity", {}).get("schema_version") == "v4.2"
    allowed = visual_slots(profile_path or root / "profile.json", plan["identity"]["profile"])
    calendar = read(calendar_path) if calendar_path else {}
    valid_sizes = M4_SIZES if is_m4 else SIZES
    protocol = "m4_v4.2" if is_m4 else "m3_v4.1"
    stages = {}
    for name in valid_sizes:
        folder = latest(root, name)
        if folder and (folder / "done.json").exists():
            stages[name] = summarize(
                folder,
                plan["segments"][name],
                allowed=allowed,
                record_db=plan["identity"]["record_db"],
                protocol=protocol,
            )
    if segments:
        unknown = [s for s in segments if s not in valid_sizes]
        if unknown:
            raise ValueError(f"Unknown segment(s): {unknown}")
        for name in segments:
            if name in stages:
                save(root / f"segment-{name}.json", stages[name])
                st = stages[name]
                pv = ((st.get("visual_funnel") or {}).get("first_attempt") or {}).get("pV")
                print(
                    "segment",
                    name,
                    "good",
                    st["good"],
                    "failed",
                    len(st["failed"]),
                    "active_s",
                    round(st["active"], 3),
                    "pV",
                    round(pv, 4) if pv is not None else None,
                    "over_calls",
                    st["counts"]["over_calls"],
                    flush=True,
                )
    output = calculate(plan, stages, calendar)
    formulas = (
        dict(
            protocol="m4_v4.2",
            schedule="分段可执行排程：共享段全额串加，仅已证双组独立模型批并行；禁止在途折半与多下界最大值冒充上界",
            u_decomp="u_shared=min(wall,max(wall-gpu_union,shared_ops)); u_model=max(0,wall-u_shared)",
            pV="层内首试发 V 件数 / 层内全部首试件数（含无图与 V 前失败），重做负载单列",
            S1="N 件全量回填 + 7天7000件增量 + carry + 14轮全扫 + 维护/重做/会话中断 <= 604800s",
            S2_cap="rounds_per_day*F + (1000+carry)增量排程 + 额外开销 + 会话中断 <= 86400s",
            S2_item="P=max(43200,实测最大开扫间隔,同跑排程上界)（禁M3特批）+ F_projected + T <= 86400s",
            restart="A>J: n=max(0,ceil((W-A)/(A-J))), wall=L+W+n*(G+J), max_swaps=floor((budget-L-W)/(G+J))",
        )
        if is_m4
        else dict(
            q="successful parsed requests / union(send, end) per class, input/output/pixel bins 512/128/50000",
            d="sum(layer weight * calls/item / q), d4=R_text+R_image, d9=T+V",
            pV="layer-weighted (imaged items with any eligible missing slot + imaged unknowns) / all; high reserves 1",
            b="max(direct + pV * V batch seconds/good, d4, d9); direct=max(slowest 256+, active/good, reweighted)",
            spec_b="max(direct + extra_v - parallel_seconds/2, d4/2, d9/2); extrapolation only",
            W1="N*b_stock + (7*1000+carry)*b_daily + 7*rounds_per_day*F + outside + gaps + redo",
            W2="rounds_per_day*F + (1000 + carry)*b_daily + outside + gaps + redo",
            bound="P + F + T, L=D-F-T, short uses min usable and max simultaneous gap",
            restart="ceil(max(0,work-usable)/(usable-redo)), each adds gap + redo",
        )
    )
    output.update(
        stages=stages,
        plan_sha256=sha(root / "plan.json"),
        formulas=formulas,
    )
    save(root / "cost.json", output)
    s2 = output["S2"]
    if s2.get("deviations"):
        print("S2", s2["P_basis"], "P_measured", s2["P_measured"], "P_planned", s2["P_planned"], "P", s2["P"])
        for deviation in s2["deviations"]:
            print("scan deviation", json.dumps(deviation, ensure_ascii=False))
    for label, result in (("recorded", output), ("2A100+2L4", output["spec"])):
        for name in ("S1", "S2"):
            r = result[name]
            print(label, name, "条件外推" if r["extrapolated"] else "实测排程", r["verdict"],
                  "subtotal", r["subtotal"], "wall", r["wall"], "margin", r["margin"])
            if r["per_item_blockers"]:
                print("逐条入账", r["per_item_blockers"])
    print("gaps", output["spec"]["S2"]["evidence_gaps"])
    return output
