"""M4 §11.2–11.4 executable dual-stream shared contention measurement & offline recompute tests.

Uses exclusively public repository materials, local invented items, and local synthetic images.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
from types import SimpleNamespace

import pytest

from product_intel.replay_errors import ReplayIntegrityError
from product_intel.v4_profile import V4_VISUAL_PROFILE_DIR, load_v4_bundle_from_dir
from scripts.m3_capacity import contention, source
from scripts.m3_capacity.__main__ import parser as cap_parser, record as cap_record
from scripts.m3_capacity.bill import _contention_report_error, calculate, report as bill_report
from scripts.m3_capacity.smoke import build_synthetic_m4_bill_fixture, endpoint, fixture_m4


CANDIDATE_RELEASE = Path("/tmp/m25perf/candidate.json")


def _build_mini_v42_recording(tmp_path: Path) -> Path:
    """Create a small, fast, self-contained synthetic M4 v4.2 recording (cold, warm, c4, c8, c16, stock)."""
    assert CANDIDATE_RELEASE.is_file(), f"Missing public candidate release snapshot: {CANDIDATE_RELEASE}"
    root = tmp_path / "rec"
    root.mkdir()
    args = cap_parser().parse_args(
        [
            "run",
            "--visual",
            "--work-dir",
            str(root),
            "--m2-release",
            str(CANDIDATE_RELEASE),
            "--segments",
            "cold,warm,c4,c8,c16,stock",
            "--size",
            "cold=4",
            "--size",
            "warm=4",
            "--size",
            "c4=8",
            "--size",
            "c8=8",
            "--size",
            "c16=16",
            "--size",
            "stock=48",
            "--size",
            "daily=12",
            "--size",
            "stress=12",
            "--size",
            "burst=12",
            "--size",
            "insert=12",
            "--size",
            "cycle=6",
            "--size",
            "interrupt=33",
        ]
    )
    args.fixture = root / "fixture"
    args.arrival_seconds = 0.2
    args.maintenance = 0.05
    with endpoint([]) as pictures, endpoint([]) as model:
        args.fake_ids = fixture_m4(args.fixture, pictures)
        args.primary_url = args.secondary_url = model + "/v1"
        args.session = "mini-syn-0"
        cap_record(args)
    return root


@pytest.fixture(scope="module")
def mini_recording(tmp_path_factory) -> Path:
    return _build_mini_v42_recording(tmp_path_factory.mktemp("m4_contention_rec"))


# ---------------------------------------------------------------------------
# 1. End-to-End Real-Scheduler Contention Run, Denominator Alignment & Bill Binding
# ---------------------------------------------------------------------------


def test_contention_e2e_stock_timed_and_c16_offline_with_recompute_and_bill_binding(mini_recording, tmp_path):
    out_stock = tmp_path / "stock_out" / "shared-contention.json"
    rc = contention.main(
        [
            "--synthetic",
            "--work-dir",
            str(mini_recording),
            "--segment",
            "stock",
            "--driver",
            "timed_replay",
            "--output",
            str(out_stock),
        ]
    )
    assert rc == 0
    assert out_stock.is_file()
    sha_file = out_stock.with_suffix(".sha256")
    assert sha_file.is_file()
    actual_sha = source.sha(out_stock)
    assert sha_file.read_text(encoding="utf-8").strip() == actual_sha

    doc = source.read(out_stock)
    # Strict synthetic separation & truthful external gaps
    assert doc["synthetic"] is True
    assert doc["execution_mode"] == "synthetic"
    assert doc["formal_eligible"] is False
    assert doc["mode"] == "synthetic_dual_stream_timed_replay"
    assert doc["covers_slow_image"] is False
    assert doc["covers_scan_and_insert"] is False
    assert any("外部图床" in g for g in doc["evidence_gaps"])
    assert any("外部 MySQL" in g for g in doc["evidence_gaps"])

    # Exact denominator alignment with bill_m4.py
    denom = doc["denominator_alignment"]
    assert denom["single_sum_equals_dual"] is True
    assert doc["sample_items"] == denom["dual_good"] == denom["single_lane_0_good"] + denom["single_lane_1_good"]
    assert doc["sample_items"] >= 40
    assert abs(2.0 * doc["single_stream_shared_s"] - denom["single_sum_shared_s"]) < 1e-5
    expected_uplift = max(1.0, doc["dual_stream_shared_s"] / (2.0 * doc["single_stream_shared_s"]))
    assert abs(denom["shared_uplift"] - expected_uplift) < 1e-5

    # Normal global caps enforced & never duplicated
    assert 1 <= doc["observed_peak_blocks"] <= 4
    assert doc["observed_peak_writer"] == 1
    assert doc["concurrency"]["caps_ok"] is True
    dual_res = doc["concurrency"]["dual_resources"]
    assert dual_res["9B"]["max_capacity"] == 8 and dual_res["9B"]["peak_active"] <= 8
    assert dual_res["block"]["max_capacity"] == 4 and dual_res["block"]["peak_active"] <= 4
    assert dual_res["page"]["max_capacity"] == 4 and dual_res["page"]["peak_active"] <= 4
    assert dual_res["writer"]["max_capacity"] == 1 and dual_res["writer"]["peak_active"] == 1

    # Provenance clearly splits recording vs local measured vs pending external
    prov = doc["cost_provenance"]
    assert prov["from_recording"] and prov["measured_locally"] and prov["pending_external_measurement"]

    # Independent raw logs all exist with matching SHA-256
    for key in ("single_lane_0", "single_lane_1", "dual", "scan_solo"):
        entry = doc["raw_logs"][key]
        log_path = out_stock.parent / entry["path"]
        assert log_path.is_file()
        assert source.sha(log_path) == entry["sha256"]

    # Pure offline recompute succeeds with zero errors
    recomp = contention.recompute_contention_report(out_stock)
    assert recomp["ok"] is True and recomp["errors"] == []
    assert contention.main(["--recompute", str(out_stock)]) == 0

    # Alignment with bill.py _contention_report_error AND bill_m4.py
    claim = dict(doc["calendar_claim_template"], evidence_sha256=actual_sha)
    assert _contention_report_error(claim, out_stock.parent) is None
    # Tampering a claim boolean in calendar.json MUST fail _contention_report_error
    bad_claim = dict(claim, covers_slow_image=True)
    assert _contention_report_error(bad_claim, out_stock.parent) is not None
    # Passing this honest (incomplete external coverage) claim into bill_m4 MUST degrade to serial / 未证实
    plan, stages, calendar, _, _ = build_synthetic_m4_bill_fixture()
    calendar["dual_pair_evidence"]["shared_contention"] = claim
    billed = calculate(plan, stages, calendar)
    assert billed["spec"]["S1"]["degraded_to_serial"] is True
    assert billed["spec"]["S1"]["verdict"] == "未证实"

    # Also verify completed calibration segment `c16` in `offline_replay` mode
    out_c16 = tmp_path / "c16_out" / "shared-contention.json"
    rc_c16 = contention.main(
        [
            "--synthetic",
            "--work-dir",
            str(mini_recording),
            "--segment",
            "c16",
            "--driver",
            "offline_replay",
            "--output",
            str(out_c16),
        ]
    )
    assert rc_c16 == 0
    doc_c16 = source.read(out_c16)
    assert doc_c16["mode"] == "synthetic_dual_stream_offline_replay"
    assert doc_c16["sample_items"] > 0
    assert doc_c16["observed_peak_writer"] == 1
    assert doc_c16["covers_slow_image"] is False
    assert doc_c16["covers_scan_and_insert"] is False
    assert any("offline_replay" in g for g in doc_c16["evidence_gaps"])
    assert contention.recompute_contention_report(out_c16)["ok"] is True


# ---------------------------------------------------------------------------
# 2. Strict Formal vs Synthetic Separation & Verify-Before-Read Integrity Gates
# ---------------------------------------------------------------------------


def test_formal_mode_rejects_synthetic_fixture_and_tampered_inputs(mini_recording, tmp_path):
    # Formal mode (without --synthetic) MUST reject fixture recording BEFORE reading records!
    with pytest.raises(ValueError, match="Formal mode rejects fixture"):
        contention.verify_recording_inputs(work_dir=mini_recording, segment="stock", synthetic=False)

    # Synthetic mode cannot use live MySQL source
    with pytest.raises(ValueError, match="cannot connect to live MySQL"):
        contention.verify_recording_inputs(
            work_dir=mini_recording, segment="stock", synthetic=True, source_mode="mysql"
        )

    # Copy recording and tamper plan.sha256 -> rejected
    copy_dir = tmp_path / "tampered_plan"
    shutil.copytree(mini_recording, copy_dir)
    (copy_dir / "plan.sha256").write_text("0" * 64 + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="plan digest mismatch"):
        contention.verify_recording_inputs(work_dir=copy_dir, segment="stock", synthetic=True)

    # Tamper done.json events_sha256 -> rejected
    copy_done = tmp_path / "tampered_done"
    shutil.copytree(mini_recording, copy_done)
    done_path = copy_done / "stock" / "0001" / "done.json"
    done_doc = source.read(done_path)
    done_doc["events_sha256"] = "f" * 64
    source.save(done_path, done_doc)
    with pytest.raises(ValueError, match="events.jsonl SHA-256 mismatch"):
        contention.verify_recording_inputs(work_dir=copy_done, segment="stock", synthetic=True)

    # Mark events.db as partial -> rejected by v2 manifest check
    copy_partial = tmp_path / "tampered_bundle"
    shutil.copytree(mini_recording, copy_partial)
    db_path = copy_partial / "stock" / "0001" / "events.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("UPDATE bundle_manifest SET manifest_sha256=? WHERE id=1", ("a" * 64,))
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(ReplayIntegrityError):
        contention.verify_recording_inputs(work_dir=copy_partial, segment="stock", synthetic=True)

    # Non-v4.2 plan rejected
    copy_v41 = tmp_path / "v41_plan"
    shutil.copytree(mini_recording, copy_v41)
    p = source.read(copy_v41 / "plan.json")
    p["identity"]["schema_version"] = "v4.1"
    source.save(copy_v41 / "plan.json", p)
    (copy_v41 / "plan.sha256").write_text(source.sha(copy_v41 / "plan.json") + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="formal M4 v4.2"):
        contention.verify_recording_inputs(work_dir=copy_v41, segment="stock", synthetic=True)

    # Formal mode allowlist check enforces ALLOWED_PATH / ALLOWED_SHA before reading records
    copy_formal = tmp_path / "fake_formal"
    shutil.copytree(mini_recording, copy_formal)
    p = source.read(copy_formal / "plan.json")
    p["identity"]["fixture"] = False
    source.save(copy_formal / "plan.json", p)
    (copy_formal / "plan.sha256").write_text(source.sha(copy_formal / "plan.json") + "\n", encoding="utf-8")
    fake_allowed = tmp_path / "fake_allowed.json"
    fake_allowed.write_text(json.dumps({"record_ids": ["mock-001"]}), encoding="utf-8")
    with pytest.raises(ValueError, match="Recording requires"):
        contention.verify_recording_inputs(
            work_dir=copy_formal, segment="stock", allowed_ids_path=fake_allowed, synthetic=False
        )


# ---------------------------------------------------------------------------
# 3. Rate Limits & Scaled Timing Gap Detection
# ---------------------------------------------------------------------------


def test_rate_limit_enforcement_and_time_scale_flagged_as_gap(mini_recording, tmp_path):
    out_path = tmp_path / "rl_out" / "shared-contention.json"
    rc = contention.main(
        [
            "--synthetic",
            "--work-dir",
            str(mini_recording),
            "--segment",
            "stock",
            "--sample-items",
            "16",
            "--driver",
            "timed_replay",
            "--time-scale",
            "0.1",
            "--rate-limit",
            "9B=4/0.15",
            "--output",
            str(out_path),
        ]
    )
    assert rc == 0
    doc = source.read(out_path)
    assert doc["sample_items"] == 16
    # Non-1.0 time_scale MUST be flagged as a gap and disallow covers_burst / formal_eligible
    assert any("time_scale=0.1 != 1.0" in g for g in doc["evidence_gaps"])
    assert doc["covers_burst"] is False
    assert doc["covers_slow_image"] is False
    assert doc["formal_eligible"] is False
    # Sliding rate limiter actually recorded wait events on 9B
    rl_waits = doc["timings"]["dual_waits"]["rate_limits"]
    assert "9B" in rl_waits and rl_waits["9B"]["n"] > 0 and rl_waits["9B"]["max"] > 0
    assert contention.recompute_contention_report(out_path)["ok"] is True


# ---------------------------------------------------------------------------
# 4. Offline Recompute Catches Tampering, Missing Events, Cap Violations & Lies
# ---------------------------------------------------------------------------


def _clone_report_dir(src_report: Path, dst_dir: Path) -> Path:
    shutil.copytree(src_report.parent, dst_dir)
    cloned = dst_dir / src_report.name
    # Rewrite abs_path inside raw_logs to point inside dst_dir so tests isolate completely.
    doc = source.read(cloned)
    for meta in doc["raw_logs"].values():
        meta["abs_path"] = str((dst_dir / meta["path"]).resolve())
    source.save(cloned, doc)
    cloned.with_suffix(".sha256").write_text(source.sha(cloned) + "\n", encoding="utf-8")
    return cloned


def test_recompute_catches_tampering_missing_events_caps_and_fabricated_booleans(mini_recording, tmp_path):
    base_dir = tmp_path / "base"
    base_report = base_dir / "shared-contention.json"
    assert (
        contention.main(
            [
                "--synthetic",
                "--work-dir",
                str(mini_recording),
                "--segment",
                "c16",
                "--driver",
                "offline_replay",
                "--output",
                str(base_report),
            ]
        )
        == 0
    )
    assert contention.recompute_contention_report(base_report)["ok"] is True

    # A. Tampered raw log detected by SHA-256 mismatch
    case_a = _clone_report_dir(base_report, tmp_path / "case_a")
    doc_a = source.read(case_a)
    dual_log = case_a.parent / doc_a["raw_logs"]["dual"]["path"]
    dual_log.write_bytes(dual_log.read_bytes() + b'{"event":"tamper","m":9999,"t":9999,"part":999}\n')
    res_a = contention.recompute_contention_report(case_a)
    assert res_a["ok"] is False
    assert any("SHA-256 不符" in e for e in res_a["errors"])

    # B. Fabricated coverage boolean (`covers_slow_image: true`, `formal_eligible: true`) caught!
    case_b = _clone_report_dir(base_report, tmp_path / "case_b")
    doc_b = source.read(case_b)
    doc_b["covers_slow_image"] = True
    doc_b["formal_eligible"] = True
    source.save(case_b, doc_b)
    case_b.with_suffix(".sha256").write_text(source.sha(case_b) + "\n", encoding="utf-8")
    res_b = contention.recompute_contention_report(case_b)
    assert res_b["ok"] is False
    assert any("covers_slow_image" in e for e in res_b["errors"])
    assert any("formal_eligible" in e for e in res_b["errors"])

    # C. Cap violation injected into raw log (even with updated raw SHA-256!) caught!
    case_c = _clone_report_dir(base_report, tmp_path / "case_c")
    doc_c = source.read(case_c)
    dual_log_c = case_c.parent / doc_c["raw_logs"]["dual"]["path"]
    raw_lines = dual_log_c.read_text(encoding="utf-8").splitlines()
    # Inject a cap-violating block_wait event (active=5, capacity=5) before finish
    viol_ev = json.dumps({"event": "block_wait", "part": 9999, "t": 1.0, "m": 1.0, "active": 5, "peak": 5, "capacity": 5, "wait": 0.01, "incremental": False})
    raw_lines.insert(-1, viol_ev)
    dual_log_c.write_text("\n".join(raw_lines) + "\n", encoding="utf-8")
    doc_c["raw_logs"]["dual"]["sha256"] = source.sha(dual_log_c)
    doc_c["raw_logs"]["dual"]["lines"] = len(raw_lines)
    doc_c["raw_logs_manifest_sha256"] = contention._manifest_digest(
        {k: dict(sha256=v["sha256"], lines=v["lines"]) for k, v in sorted(doc_c["raw_logs"].items())}
    )
    source.save(case_c, doc_c)
    case_c.with_suffix(".sha256").write_text(source.sha(case_c) + "\n", encoding="utf-8")
    res_c = contention.recompute_contention_report(case_c)
    assert res_c["ok"] is False
    assert any("超过正常调度器上限" in e for e in res_c["errors"])

    # D. Missing `finish` event (incomplete raw log) caught!
    case_d = _clone_report_dir(base_report, tmp_path / "case_d")
    doc_d = source.read(case_d)
    dual_log_d = case_d.parent / doc_d["raw_logs"]["dual"]["path"]
    lines_no_finish = [ln for ln in dual_log_d.read_text(encoding="utf-8").splitlines() if json.loads(ln).get("event") != "finish"]
    dual_log_d.write_text("\n".join(lines_no_finish) + "\n", encoding="utf-8")
    doc_d["raw_logs"]["dual"]["sha256"] = source.sha(dual_log_d)
    doc_d["raw_logs"]["dual"]["lines"] = len(lines_no_finish)
    doc_d["raw_logs_manifest_sha256"] = contention._manifest_digest(
        {k: dict(sha256=v["sha256"], lines=v["lines"]) for k, v in sorted(doc_d["raw_logs"].items())}
    )
    source.save(case_d, doc_d)
    case_d.with_suffix(".sha256").write_text(source.sha(case_d) + "\n", encoding="utf-8")
    res_d = contention.recompute_contention_report(case_d)
    assert res_d["ok"] is False
    assert any("原始事件流不完整" in e for e in res_d["errors"])

    # E. Deleted raw log file caught!
    case_e = _clone_report_dir(base_report, tmp_path / "case_e")
    doc_e = source.read(case_e)
    (case_e.parent / doc_e["raw_logs"]["scan_solo"]["path"]).unlink()
    res_e = contention.recompute_contention_report(case_e)
    assert res_e["ok"] is False
    assert any("原始日志文件缺失" in e for e in res_e["errors"])


# ---------------------------------------------------------------------------
# 5. External Supply Evidence Auditor (Rejects Localhost/File/Tampered; Accepts Real Logs)
# ---------------------------------------------------------------------------


def test_external_evidence_auditor_rejects_local_or_tampered_and_accepts_verified_logs(tmp_path):
    # 1. Loopback/localhost host pretending to be external CDN MUST be rejected
    bad_img_log = tmp_path / "bad_cdn.jsonl"
    bad_img_log.write_text(
        "\n".join(
            [
                json.dumps({"host": "127.0.0.1", "lane": "lane_0", "start_m": 1.0, "elapsed_s": 0.8, "http_status": 200}),
                json.dumps({"host": "127.0.0.1", "lane": "lane_1", "start_m": 1.1, "elapsed_s": 0.9, "http_status": 200}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    ev_bad = tmp_path / "ext_bad.json"
    source.save(
        ev_bad,
        dict(
            image_cdn=dict(
                log_path="bad_cdn.jsonl",
                log_sha256=source.sha(bad_img_log),
                total_fetches=2,
                slow_image_threshold_s=0.5,
                slow_image_count=2,
            )
        ),
    )
    audit_bad = contention.verify_external_evidence(ev_bad, slow_image_threshold_s=0.5)
    assert audit_bad["image_cdn"]["verified"] is False
    assert any("本机/回环地址" in e for e in audit_bad["image_cdn"]["errors"])

    # 2. Valid non-local external CDN log + valid MySQL EXPLAIN ANALYZE log + rate limits -> verified
    good_img_log = tmp_path / "good_cdn.jsonl"
    good_img_log.write_text(
        "\n".join(
            [
                json.dumps({"host": "cdn.example-images.invalid", "lane": "lane_0", "start_m": 10.0, "elapsed_s": 0.85, "http_status": 200}),
                json.dumps({"host": "cdn.example-images.invalid", "lane": "lane_1", "start_m": 10.2, "elapsed_s": 0.90, "http_status": 200}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    good_mysql_log = tmp_path / "good_mysql.jsonl"
    good_mysql_log.write_text(
        json.dumps(
            {
                "event": "sql",
                "plan": "-> Index range scan on emitted_records using PRIMARY (actual time=0.1..5.0 rows=1000 loops=1)",
                "examined": 1000,
                "select_s": 0.12,
                "explain_s": 0.02,
                "n": 1000,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    ev_good = tmp_path / "ext_good.json"
    source.save(
        ev_good,
        dict(
            image_cdn=dict(
                log_path="good_cdn.jsonl",
                log_sha256=source.sha(good_img_log),
                total_fetches=2,
                slow_image_threshold_s=0.5,
                slow_image_count=2,
            ),
            mysql_source=dict(
                log_path="good_mysql.jsonl",
                log_sha256=source.sha(good_mysql_log),
                read_only_verified=True,
                solo_scan_s=300.0,
                concurrent_scan_s=330.0,
                handover_overhead_s=1.5,
            ),
            rate_limits=dict(basis="verified CDN/MySQL quota window", limits={"image_cdn": {"limit": 64, "period_s": 1.0}}),
        ),
    )
    audit_good = contention.verify_external_evidence(ev_good, slow_image_threshold_s=0.5)
    assert audit_good["image_cdn"]["verified"] is True
    assert audit_good["mysql_source"]["verified"] is True
    assert audit_good["rate_limits"]["verified"] is True

    # Tampering external log SHA-256 immediately fails verification
    good_img_log.write_bytes(good_img_log.read_bytes() + b" ")
    audit_tampered = contention.verify_external_evidence(ev_good, slow_image_threshold_s=0.5)
    assert audit_tampered["image_cdn"]["verified"] is False
    assert any("SHA-256" in e for e in audit_tampered["image_cdn"]["errors"])


def test_bill_report_end_to_end_binding_with_generated_shared_contention(mini_recording, tmp_path, monkeypatch):
    """Verify real bill.report() binds calendar.json to our generated shared-contention.json."""
    out_dir = tmp_path / "bill_bind"
    out_path = out_dir / "shared-contention.json"
    assert (
        contention.main(
            [
                "--synthetic",
                "--work-dir",
                str(mini_recording),
                "--segment",
                "stock",
                "--driver",
                "timed_replay",
                "--output",
                str(out_path),
            ]
        )
        == 0
    )
    doc = source.read(out_path)
    actual_sha = source.sha(out_path)

    # Wire into build_synthetic_m4_bill_fixture + bill.report()
    plan, stages, calendar, _, _ = build_synthetic_m4_bill_fixture()
    plan["identity"].update(profile="synthetic", record_db="events.db")
    bill_root = tmp_path / "bill_root"
    bill_root.mkdir()
    source.save(bill_root / "plan.json", plan)
    (bill_root / "plan.sha256").write_text(source.sha(bill_root / "plan.json"), encoding="utf-8")
    for name in stages:
        folder = bill_root / name / "0001"
        folder.mkdir(parents=True)
        (folder / "done.json").touch()

    monkeypatch.setattr("scripts.m3_capacity.bill.summarize", lambda folder, *a, **kw: stages[folder.parent.name])
    monkeypatch.setattr("scripts.m3_capacity.bill.visual_slots", lambda *a, **kw: {})

    # Claim matches generated report -> NO contention_error, but truthful gaps keep verdict "未证实"
    calendar["dual_pair_evidence"]["shared_contention"] = dict(
        doc["calendar_claim_template"], evidence_sha256=actual_sha
    )
    cal_path = out_dir / "calendar.json"
    source.save(cal_path, calendar)
    res = bill_report(bill_root, str(cal_path))
    audit_errs = res["inputs"]["dual_pair_evidence_audit"]["errors"]
    assert not any("摘要不符" in e or "与实测报告不一致" in e or "缺失或不可读" in e for e in audit_errs)
    assert any("双流共享竞争未覆盖" in e for e in audit_errs)
    assert res["spec"]["S1"]["degraded_to_serial"] is True
    assert res["spec"]["S1"]["verdict"] == "未证实"


def test_sample_validation_and_recompute_writer_cap_and_sample_mismatch(mini_recording, tmp_path):
    # Invalid sample_items (odd, zero, or exceeding balanced capacity)
    verified = contention.verify_recording_inputs(work_dir=mini_recording, segment="c16", synthetic=True)
    for bad_n in (0, -2, 3, 1000):
        with pytest.raises(ValueError):
            contention.split_equal_lanes(verified, requested_sample_items=bad_n)

    # Writer peak=2 & sample count mismatch in raw logs caught by recompute
    base_report = tmp_path / "wbase" / "shared-contention.json"
    assert (
        contention.main(
            [
                "--synthetic",
                "--work-dir",
                str(mini_recording),
                "--segment",
                "c16",
                "--driver",
                "offline_replay",
                "--output",
                str(base_report),
            ]
        )
        == 0
    )

    case_w = _clone_report_dir(base_report, tmp_path / "case_writer_peak2")
    doc_w = source.read(case_w)
    dual_log_w = case_w.parent / doc_w["raw_logs"]["dual"]["path"]
    lines = dual_log_w.read_text(encoding="utf-8").splitlines()
    lines.insert(
        -1,
        json.dumps(
            {
                "event": "writer",
                "part": 9998,
                "t": 1.0,
                "m": 1.0,
                "wait": 0.002,
                "acquired": 1.0,
                "active": 2,
                "peak": 2,
                "capacity": 1,
                "reentrant": False,
                "contended": True,
            }
        ),
    )
    dual_log_w.write_text("\n".join(lines) + "\n", encoding="utf-8")
    doc_w["raw_logs"]["dual"]["sha256"] = source.sha(dual_log_w)
    doc_w["raw_logs"]["dual"]["lines"] = len(lines)
    doc_w["raw_logs_manifest_sha256"] = contention._manifest_digest(
        {k: dict(sha256=v["sha256"], lines=v["lines"]) for k, v in sorted(doc_w["raw_logs"].items())}
    )
    source.save(case_w, doc_w)
    case_w.with_suffix(".sha256").write_text(source.sha(case_w) + "\n", encoding="utf-8")
    res_w = contention.recompute_contention_report(case_w)
    assert res_w["ok"] is False
    assert any("资源 writer" in e for e in res_w["errors"])

    # Drop one non-scan commit line from dual to simulate missing samples
    case_m = _clone_report_dir(base_report, tmp_path / "case_missing_sample")
    doc_m = source.read(case_m)
    dual_log_m = case_m.parent / doc_m["raw_logs"]["dual"]["path"]
    raw_m = dual_log_m.read_text(encoding="utf-8").splitlines()
    dropped = False
    filtered = []
    for ln in raw_m:
        ev = json.loads(ln)
        if not dropped and ev.get("event") == "commit" and ev.get("kind") != "scan":
            dropped = True
            continue
        filtered.append(ln)
    assert dropped
    dual_log_m.write_text("\n".join(filtered) + "\n", encoding="utf-8")
    doc_m["raw_logs"]["dual"]["sha256"] = source.sha(dual_log_m)
    doc_m["raw_logs"]["dual"]["lines"] = len(filtered)
    doc_m["raw_logs_manifest_sha256"] = contention._manifest_digest(
        {k: dict(sha256=v["sha256"], lines=v["lines"]) for k, v in sorted(doc_m["raw_logs"].items())}
    )
    source.save(case_m, doc_m)
    case_m.with_suffix(".sha256").write_text(source.sha(case_m) + "\n", encoding="utf-8")
    res_m = contention.recompute_contention_report(case_m)
    assert res_m["ok"] is False
    assert any("样本分母不一致" in e for e in res_m["errors"])


def test_synthetic_never_becomes_formal_even_with_external_evidence_while_formal_can(tmp_path):
    """Strict formal vs synthetic separation in assemble_contention_report."""
    def _fake_run(name: str, good_n: int, u_shared: float, *, is_dual: bool = False) -> dict:
        p = tmp_path / "raw" / name / "events.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('{"event":"open","m":0,"t":0,"part":1}\n{"event":"finish","m":1,"t":1,"part":2}\n', encoding="utf-8")
        return dict(
            path=str(p),
            sha256=source.sha(p),
            lines=2,
            complete=True,
            expected_items=good_n,
            finish_total=good_n,
            finish_failed=0,
            good=good_n,
            failed_items=0,
            over_calls=0,
            counts={"inbox": 4 if is_dual else 1},
            window=dict(wall=u_shared * 2, u_shared=u_shared, u_model=u_shared),
            window_local_only=dict(wall=u_shared * 2, u_shared=u_shared * 0.8, u_model=u_shared * 1.2),
            window_excl_scan=dict(wall=u_shared * 2, u_shared=u_shared, u_model=u_shared),
            lane_spans={"lane_0": [0.0, 5.0], "lane_1": [0.5, 5.5]} if is_dual else {},
            lane_overlap_s=4.5 if is_dual else 0.0,
            backlog_active_count=1 if is_dual else 0,
            scans=[dict(number=1, start_el=1.0, end_el=2.0, elapsed_s=1.0 if not is_dual else 1.1, scanned=128, differences=0, handoffs=0)],
            scan_overlap_s=1.0 if is_dual else 0.0,
            scan_page_wait_s=0.05 if is_dual else 0.0,
            scan_commit_s=0.05 if not is_dual else 0.08,
            non_scan_commit_s=0.5,
            resources={"block": dict(capacities=[4], max_capacity=4, peak_active=4), "writer": dict(capacities=[1], max_capacity=1, peak_active=1)},
            observed_peak_blocks=4 if is_dual else 2,
            observed_peak_writer=1,
            cap_violations=[],
            waits=dict(
                writer_non_reentrant=dict(n=20, max=0.01),
                writer_contended=dict(n=5 if is_dual else 0, max=0.008 if is_dual else 0.0),
                writer_contended_count=5 if is_dual else 0,
                writer_contended_total_s=0.02 if is_dual else 0.0,
                writer_wait_gt0=20,
                writer_wait_ge_50us=5 if is_dual else 0,
                writer_wait_total_s=0.02,
                writer_hold_non_reentrant=dict(n=20, max=0.02),
                block_all=dict(n=8, max=0.05),
                block_contended=dict(n=2 if is_dual else 0, max=0.05 if is_dual else 0.0),
                block_contended_count=2 if is_dual else 0,
                block_bulk=dict(n=4, max=0.05),
                block_fast=dict(n=4, max=0.02),
                block_hold=dict(n=8, max=1.0),
                slots={},
                slots_contended={"page": dict(n=3, max=0.1)} if is_dual else {},
                rate_limits={},
            ),
            rates=dict(peak_per_1s={}, peak_per_10s={}),
            breakdown=dict(
                grouping_cpu_s=0.1,
                early_grouping_cpu_s=0.05,
                ledger_commit_s=0.1,
                wal_checkpoints=1,
                wal_checkpoint_ms=5.0,
                register_s=0.1,
                receipt_s=0.1,
                prepared_s=0.1,
                read_s=0.05,
                sql_queries=0,
                sql_select_s=0.0,
                sql_explain_s=0.0,
                sql_examined=0,
                sql_missing_plan_rows=0,
                simulated_llm_s=5.0,
                simulated_download_s=1.0,
                images_prepared=20,
                slow_images_replayed=5,
                peak_rss_kb=100000,
                peak_wal_bytes=1024,
            ),
        )

    s0 = _fake_run("single-lane-0", 64, 2.0)
    s1 = _fake_run("single-lane-1", 64, 2.0)
    dual = _fake_run("dual", 128, 4.4, is_dual=True)
    scan_solo = _fake_run("scan-solo", 128, 0.2)
    ext_verified = dict(
        provided=True,
        path=str(tmp_path / "ext.json"),
        sha256="a" * 64,
        image_cdn=dict(verified=True, errors=[], metrics=dict(union_fetch_s=0.5)),
        mysql_source=dict(verified=True, errors=[], metrics=dict(solo_scan_s=300.0, concurrent_scan_s=330.0, handover_overhead_s=0.5)),
        rate_limits=dict(verified=True, errors=[], declared={"basis": "real"}),
    )
    common = dict(
        command=["python", "-m", "scripts.m3_capacity.contention"],
        parameters=dict(source_mode="replay_db", driver_mode="timed_replay", time_scale=1.0, slow_image_threshold_s=0.5),
        source_recording={},
        lanes=dict(planned_total_items=128, planned_per_lane=64),
        run_s0=s0,
        run_s1=s1,
        run_dual=dual,
        run_scan_solo=scan_solo,
        external_audit=ext_verified,
        raw_dir=tmp_path / "raw",
    )

    rep_syn = contention.assemble_contention_report(**common, synthetic=True)
    assert rep_syn["synthetic"] is True
    assert rep_syn["formal_eligible"] is False
    assert rep_syn["covers_slow_image"] is False
    assert rep_syn["covers_scan_and_insert"] is False

    rep_formal = contention.assemble_contention_report(**common, synthetic=False)
    assert rep_formal["synthetic"] is False
    assert rep_formal["formal_eligible"] is True
    assert rep_formal["covers_burst"] is True
    assert rep_formal["covers_lock_wait"] is True
    assert rep_formal["covers_slow_image"] is True
    assert rep_formal["covers_scan_and_insert"] is True
    assert abs(rep_formal["denominator_alignment"]["shared_uplift"] - 1.1) < 1e-6
    assert abs(rep_formal["scan_contention_factor"] - 1.1) < 1e-6
    assert abs(rep_formal["scan_handover_overhead_s"] - 0.5) < 1e-6
