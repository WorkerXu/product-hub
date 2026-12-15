"""Offline recalculation from frozen plan, JSONL clocks and optional card calendar."""

import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from itertools import pairwise
from math import ceil, isfinite
from statistics import median
from zoneinfo import ZoneInfo

from .evidence import exhausted_failures, visual_demand, visual_slots
from .source import SIZES, read, save, sha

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
    for r in rows:
        role = r["role"]
        if role in ("4B", "9B"):
            busy[role].append((r["send"], r["end"]))
            by_type[r["kind"]].append(r)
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
        detail[kind] = dict(
            n=len(group),
            ok=good,
            peak=peak,
            busy=seconds(durations),
            q=good / seconds(durations) if seconds(durations) else None,
            buckets=bins,
            service=distribution(b - a for a, b in durations),
            queue=distribution(r["wait"] for r in group),
            input_per_1k=sum(r["input_tokens"] or 0 for r in group) * 1000 / max(1, n),
            output_per_1k=sum(r["output_tokens"] or 0 for r in group) * 1000 / max(1, n),
            missing_usage=sum(r["ok"] and (r["input_tokens"] is None or r["output_tokens"] is None) for r in group),
        )
    union = seconds(busy["4B"] + busy["9B"])
    return dict(
        types=detail,
        overlap=seconds(busy["4B"]) + seconds(busy["9B"]) - union,
        gpu_seconds_per_1k={k: seconds(v) * 1000 / max(1, n) for k, v in busy.items()},
        gpu_busy_seconds={k: seconds(v) for k, v in busy.items()},
    )


def summarize(folder, planned, *, allowed=None, record_db=None):
    counts = Counter()
    waits = defaultdict(list)
    begin = previous = finish = inject = None
    spans, gaps, responses, commits, scans, probes = [], [], [], [], [], []
    starts, detected, attempts = {}, {}, Counter()
    layers, joint, missing, slots = defaultdict(Counter), Counter(), Counter(), Counter()
    strata = {r["id"]: r["layer"] for r in planned["records"]}
    service = {}
    target_ids = {}
    peak_wal = peak_rss = total = 0
    ledger_start = 0
    offset = 0
    timing = Counter()
    retry_start = None
    retried = defaultdict(set)
    failures = defaultdict(list)
    rounds = Counter()
    outcomes = {}
    active_start = None
    setup = None
    for e in events(folder):
        kind = e["event"]
        t = e["t"]
        counts[kind] += 1
        if kind == "setup":
            setup = e
            continue
        if kind == "open":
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
        if kind in ("retry_end", "end") and retry_start is not None:
            # Old trials had no retry_end. The active clock excludes inter-session gaps.
            timing["retry"] += elapsed - retry_start
            retry_start = None
        if kind == "response":
            # Preserve monotonic duration, align epochs across process restarts.
            for field in ("send", "end"):
                e[field] += e["t"] - e["m"]
            responses.append(e)
        if kind == "receipt":
            if e["tier"] in ("advanced", "default"):
                role = "4B" if e["tier"] == "advanced" else "9B"
                outcomes[e["id"], e["attempt"], role] = e["status"] == "ok"
            counts[e["status"] + "_receipt"] += 1
            if e.get("redo"):
                counts["redo"] += 1
        if kind == "complete":
            service[e["id"]] = e
        if kind == "image":
            counts[e["status"]] += 1
            timing["downloaded_bytes"] += e.get("raw_len", 0)
        if kind == "probe":
            outcomes[e["id"], e["attempt"], "9B"] = e["status"] == "ok"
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
        if kind == "inbox":
            for rid in e["ids"]:
                detected.setdefault(rid, t)
        if kind == "injection":
            inject = t
            target_ids = {e["inserted"]: None, e["rewritten"]: None}
        if kind == "maintenance_begin":
            maintenance = t
        if kind == "maintenance_end":
            timing["maintenance"] += t - maintenance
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
            ok = []
            for rid, outcome in zip(e["ids"], stats["outcomes"], strict=True):
                counts[outcome] += 1
                if outcome in ("difference", "failed"):
                    detected.setdefault(rid, t)
                if outcome in ("cached", "ok"):
                    if rid in detected:
                        waits["detected_to_commit"].append(t - detected.pop(rid))
                    if rid in target_ids:
                        target_ids[rid] = dict(source=inject, committed=t, latency=t - inject)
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
    for rid, e in service.items():
        c = e["calls"]
        key = tuple(c.get(k, 0) for k in ("calls4bText", "calls4bImage", "calls9bText", "calls9bVisual"))
        joint[str(key)] += 1
        counts["over_calls"] += int(sum(key[:2]) > 1 or key[2] > 1 or key[3] != 0)
        layer = layers[strata[rid]]
        layer["n"] += 1
        layer["route/" + e["category"]] += 1
        layer.update(dict(zip(["R_text", "R_image", "T", "V"], key, strict=True)))
        slots.update(e["slots"])
        missing.update(e["absent"] + e["missing"])
    for r in responses:
        r["ok"] = r["http"] == 200 and outcomes.get((r.get("id"), r.get("attempt"), r["role"]), False)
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
    raw = sha(folder / "events.jsonl")
    if (folder / "done.json").exists() and read(folder / "done.json")["events_sha256"] != raw:
        raise ValueError(f"Timing digest mismatch in {folder}")
    triggers = None
    if service and planned["records"]:
        triggers = visual_demand(planned, service, layers, allowed or {}, folder / record_db if record_db else None)
    return dict(
        complete=True,
        path=str(folder / "events.jsonl"),
        sha256=raw,
        counts=counts,
        timing=timing,
        spans=spans,
        gaps=gaps,
        active=elapsed,
        wall=t - spans[0]["start"],
        good=good,
        unique=total,
        failed=finish["failed"],
        debt=finish["debt"],
        resolution=exhausted_failures(folder, finish, retried, failures),
        visual_triggers=triggers,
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
        slow=max([elapsed / good] + [s["seconds_per_item"] for s in steady]) if good else None,
        waits={k: distribution(v) for k, v in waits.items()},
        joint=joint,
        layers=layers,
        abstentions={k: dict(n=v, missing=missing[k], rate=missing[k] / v) for k, v in slots.items()},
        requests=requests(responses, good),
        scans=scans,
        controlled=target_ids,
        visual=dict(
            ok=good,
            upper=max((r["pixels"] for r in probes if r["upper"] and r["status"] == "ok"), default=0),
            typical=sum(not r["upper"] and r["status"] == "ok" for r in probes),
            max_output=max((r["output_tokens"] or 0 for r in responses if r["kind"] == "V" and r["ok"]), default=0),
            max_input=max((r["input_tokens"] or 0 for r in responses if r["kind"] == "V" and r["ok"]), default=0),
        ),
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
    charges = {k: pricing[k] * v for k, v in hours.items() if k in pricing}
    return dict(
        topology=topology or "unknown",
        hours=hours,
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


def report(root, calendar_path, profile_path=None):
    if sha(root / "plan.json") != (root / "plan.sha256").read_text().strip():
        raise ValueError("Timing plan digest mismatch")
    plan = read(root / "plan.json")
    allowed = visual_slots(profile_path or root / "profile.json", plan["identity"]["profile"])
    calendar = read(calendar_path) if calendar_path else {}
    stages = {}
    for name in SIZES:
        folder = latest(root, name)
        if folder and (folder / "done.json").exists():
            stages[name] = summarize(
                folder, plan["segments"][name], allowed=allowed, record_db=plan["identity"]["record_db"]
            )
    output = calculate(plan, stages, calendar)
    output.update(
        stages=stages,
        plan_sha256=sha(root / "plan.json"),
        formulas=dict(
            q="successful parsed requests / union(send, end) per class, input/output/pixel bins 512/128/50000",
            d="sum(layer weight * calls/item / q), d4=R_text+R_image, d9=T+V",
            pV="layer-weighted (imaged items with any eligible missing slot + imaged unknowns) / all; high reserves 1",
            b="max(direct + pV * V batch seconds/good, d4, d9); direct=max(slowest 256+, active/good, reweighted)",
            spec_b="max(direct + extra_v - parallel_seconds/2, d4/2, d9/2); extrapolation only",
            W1="N*b_stock + (7*1000+carry)*b_daily + 7*rounds_per_day*F + outside + gaps + redo",
            W2="rounds_per_day*F + (1000 + carry)*b_daily + outside + gaps + redo",
            bound="P + F + T, L=D-F-T, short uses min usable and max simultaneous gap",
            restart="ceil(max(0,work-usable)/(usable-redo)), each adds gap + redo",
        ),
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
