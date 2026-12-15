"""M4 §11.2–11.4 executable dual-stream shared-host contention measurement & offline recompute.

Runs the unmodified formal v4.2 `ProductIntelService`, `Scheduler`, `Resources` pool and SQLite
`ProductIntelStore` against verified recorded v4.2 materials (`plan.json`, `profile.json`,
`release.json`, `done.json`, `events.jsonl`, v2 `events.db`) to measure:
  - Single-stream controls (`single-lane-0` backfill + `single-lane-1` incremental burst)
  - Equal-workload dual-stream contention (`dual`: concurrent backfill + incremental insert + scan)
    on ONE shared service/pool/SQLite working store, preserving normal global caps
    (`9B <= 8`, `4B <= 8`, `image <= 16`, `blocks <= 4`, `writer == 1`) without duplicating
    shared resources
  - Baseline solo scan (`scan-solo`) vs concurrent scan (`scan_contention_factor`,
    `scan_handover_overhead_s`)

Truthfulness & isolation contract:
  - Formal mode (default) strictly verifies `/root/attr-dev/allowed_ids_v2.json` via
    `source.allowed()`, rejects fixture/synthetic plans, requires sealed v2 `ReplayBundle`,
    and verifies all manifests/digests BEFORE reading any record rows.
  - Synthetic mode (`--synthetic`) is strictly separated from formal mode and is always marked
    `synthetic=True, formal_eligible=False`.
  - Never fabricates `True` for unmeasured external supply: reading local `events.db` blobs or
    local SQLite tables NEVER counts as external image-CDN or external MySQL measurement.
    External supply is verified only via real read-only MySQL (`--source mysql`) or independently
    audited external measurement logs (`--external-evidence`).
  - Produces `shared-contention.json` aligned with `bill_m4.py` (`shared_contention`) and
    `bill.py` (`_contention_report_error`), `shared-contention.sha256`, and independent raw
    `events.jsonl` logs + SHA-256 digests that can be fully recomputed offline (`--recompute`).
"""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter, defaultdict, deque
from contextlib import ExitStack, asynccontextmanager, closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import resource
import shutil
import sqlite3
from statistics import median
import sys
from tempfile import TemporaryDirectory
import threading
import time
from types import MappingProxyType
from typing import Any
from unittest.mock import patch

from geefox_actuator.models.events import utc_now_iso
import httpx

from backend.store import DesktopStore
from product_intel import v4_attempts, v4_dispatch, v4_jobs as jobs, v4_scheduler, v4_windows as windows
from product_intel.model_client import ModelClient
from product_intel.replay_bundle import (
    REPLAY_BUNDLE_FORMAT_VERSION,
    ReplayBundle,
    current_logical_call,
    preserve_order_json_dumps,
)
from product_intel.replay_errors import ReplayIntegrityError
from product_intel.schemas import DEFAULT_MODEL_SETTINGS
from product_intel.service import ProductIntelService
from product_intel.store import ProductIntelStore
from product_intel.v4_dispatch import Resources, auto_scope
from product_intel.v4_engine import bind_visual_bundle, v4_input, visual_binding
from product_intel.v4_ledger import commit_v4_chunk
from product_intel.v4_m2_release import load_m2_release
from product_intel.v4_profile import import_v4_bundle_to_store, load_v4_profile_from_store
from product_intel.v4_router import extract_record_fields
from product_intel.v4_visual_config import validate_visual_release

from .bill import _decompose_window, distribution, events as read_events, latest, seconds as union_seconds
from .driver import MODELS
from .source import (
    ALLOWED_PATH,
    ALLOWED_SHA,
    DATASETS,
    M4_SIZES,
    LimitedSource,
    TimedSource,
    allowed as verify_allowed_ids,
    ids_hash,
    read as read_json,
    save as save_json,
    sha as file_sha256,
)
from .trace import Slot, Trace, _compact_visual_trace, active_call, item as trace_item, quota as trace_quota

SCHEMA_VERSION = "m4_shared_contention_v1"
NORMAL_SCHEDULER_CAPS = {"9B": 8, "4B": 8, "image": 16, "block": 4, "page": 4, "writer": 1}
DEFAULT_SLOW_IMAGE_THRESHOLD_S = 0.5
DEFAULT_BURST_CHUNK_SIZE = 32
BILL_CLAIM_KEYS = (
    "mode",
    "sample_items",
    "single_stream_shared_s",
    "dual_stream_shared_s",
    "scan_contention_factor",
    "scan_handover_overhead_s",
    "observed_peak_blocks",
    "observed_peak_writer",
    "covers_burst",
    "covers_slow_image",
    "covers_lock_wait",
    "covers_scan_and_insert",
)
_LOOPBACK_HOSTS = {"", "localhost", "127.0.0.1", "::1", "0.0.0.0", "file", "local"}
_active_lane: ContextVar[str] = ContextVar("m4_contention_lane", default="shared")


def _round6(value: float) -> float:
    return round(float(value), 6)


def _is_nonneg_num(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{64}", value))


def _count_lines(path: Path) -> int:
    count = 0
    with path.open("rb") as f:
        for line in f:
            if line.endswith(b"\n"):
                count += 1
    return count


def _manifest_digest(obj: Any) -> str:
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


# ---------------------------------------------------------------------------
# 1. Recorded Timing Extraction & Strict Input Verification (Verify First!)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RecordedTimings:
    llm_by_id_step: dict[tuple[str, str], float]
    llm_by_kind: dict[str, list[float]]
    download_by_id: dict[str, float]
    download_all: list[float]
    slow_image_ids: frozenset[str]
    slow_image_threshold_s: float
    summary: dict[str, Any]

    def llm_delay(self, rid: str | None, step: str, kind: str) -> float:
        if rid is not None and (rid, step) in self.llm_by_id_step:
            return self.llm_by_id_step[(rid, step)]
        vals = self.llm_by_kind.get(kind) or []
        return float(median(vals)) if vals else 0.0

    def download_delay(self, rid: str | None) -> float:
        if rid is not None and rid in self.download_by_id:
            return self.download_by_id[rid]
        return 0.0


def extract_recorded_timings(events_path: Path, *, slow_image_threshold_s: float) -> RecordedTimings:
    """Parse verified original segment events.jsonl for recorded LLM & image latencies."""
    llm_by_id_step: dict[tuple[str, str], float] = {}
    llm_by_kind: dict[str, list[float]] = defaultdict(list)
    download_by_id: dict[str, float] = {}
    download_all: list[float] = []
    saw_open = False
    saw_finish = False
    finish_event: dict[str, Any] | None = None
    event_count = 0

    with events_path.open("r", encoding="utf-8") as f:
        for raw_line in f:
            if not raw_line.endswith("\n"):
                raise ValueError(f"Truncated line in recorded events log: {events_path}")
            ev = json.loads(raw_line)
            event_count += 1
            kind = ev.get("event")
            if kind == "open":
                saw_open = True
            elif kind == "finish":
                saw_finish = True
                finish_event = ev
            elif kind == "response":
                send = ev.get("send")
                end = ev.get("end")
                if not (_is_nonneg_num(send) and _is_nonneg_num(end)):
                    continue
                dur = max(0.0, float(end) - float(send))
                role = ev.get("role")
                rid = ev.get("id")
                step = ev.get("step")
                req_kind = ev.get("kind")
                if role in ("4B", "9B"):
                    if isinstance(req_kind, str) and req_kind:
                        llm_by_kind[req_kind].append(dur)
                    if isinstance(rid, str) and rid and isinstance(step, str) and step:
                        llm_by_id_step[(rid, step)] = dur
                elif role == "download":
                    download_all.append(dur)
                    if isinstance(rid, str) and rid:
                        download_by_id[rid] = dur

    if not saw_open or not saw_finish or finish_event is None:
        raise ValueError(f"Recorded events log is incomplete (missing open/finish): {events_path}")

    slow_ids = frozenset(rid for rid, dur in download_by_id.items() if dur >= slow_image_threshold_s)
    summary = dict(
        events_count=event_count,
        llm_recorded_calls=sum(len(v) for v in llm_by_kind.values()),
        llm_by_kind={k: distribution(v) for k, v in sorted(llm_by_kind.items())},
        download_recorded_calls=len(download_all),
        download_dist=distribution(download_all),
        slow_image_threshold_s=slow_image_threshold_s,
        slow_image_recorded_count=len(slow_ids),
        recorded_finish_total=finish_event.get("total"),
        recorded_finish_failed=len(finish_event.get("failed") or ()),
    )
    return RecordedTimings(
        llm_by_id_step=llm_by_id_step,
        llm_by_kind=dict(llm_by_kind),
        download_by_id=download_by_id,
        download_all=download_all,
        slow_image_ids=slow_ids,
        slow_image_threshold_s=slow_image_threshold_s,
        summary=summary,
    )


@dataclass
class VerifiedRecording:
    work_dir: Path
    segment: str
    trial_dir: Path
    synthetic: bool
    plan: dict[str, Any]
    plan_sha256: str
    profile_path: Path
    profile_doc: dict[str, Any]
    profile_sha256: str
    release_path: Path
    release_sha256: str
    release_id: str
    release_digest: str
    allowed_ids: list[str] | None
    allowed_sha256: str | None
    done: dict[str, Any]
    events_path: Path
    events_sha256: str
    bundle_path: Path
    bundle_sha256: str
    events_db_sha256: str
    visual_history_sha256: str | None
    models: dict[str, str]
    settings: dict[str, Any]
    timings: RecordedTimings
    records: list[dict[str, Any]]
    plan_meta_by_id: dict[str, dict[str, Any]]
    default_concurrency: int


def verify_recording_inputs(
    *,
    work_dir: Path,
    segment: str,
    profile_json: Path | None = None,
    m2_release: Path | None = None,
    allowed_ids_path: Path = ALLOWED_PATH,
    synthetic: bool = False,
    source_mode: str = "replay_db",
    slow_image_threshold_s: float = DEFAULT_SLOW_IMAGE_THRESHOLD_S,
) -> VerifiedRecording:
    """Verify plan, allowlist, profile, release, done.json, events.jsonl and v2 events.db BEFORE reading records."""
    root = work_dir.resolve()
    if synthetic and source_mode == "mysql":
        raise ValueError("Synthetic mode cannot connect to live MySQL (--source mysql)")

    plan_path = root / "plan.json"
    plan_sha_path = root / "plan.sha256"
    if not plan_path.is_file() or not plan_sha_path.is_file():
        raise ValueError(f"Missing frozen plan.json or plan.sha256 in {root}")
    plan_sha = file_sha256(plan_path)
    declared_plan_sha = plan_sha_path.read_text(encoding="utf-8").strip()
    if plan_sha != declared_plan_sha:
        raise ValueError(f"Timing plan digest mismatch: expected {declared_plan_sha}, actual {plan_sha}")

    plan = read_json(plan_path)
    identity = plan.get("identity") or {}
    if identity.get("schema_version") != "v4.2" or identity.get("protocol") != "m4_v4.2":
        raise ValueError(
            f"Contention measurement requires formal M4 v4.2 plan (got schema_version={identity.get('schema_version')!r}, "
            f"protocol={identity.get('protocol')!r})"
        )

    is_fixture_plan = bool(identity.get("fixture"))
    if not synthetic and is_fixture_plan:
        raise ValueError(
            "Formal mode rejects fixture/synthetic recording plan.json; pass --synthetic ONLY for non-formal smoke runs"
        )

    allowed_ids: list[str] | None = None
    allowed_file_sha: str | None = None
    if not synthetic:
        allowed_ids = verify_allowed_ids(allowed_ids_path)
        allowed_file_sha = ALLOWED_SHA
        if identity.get("allowed") != ids_hash(allowed_ids):
            raise ValueError("plan.json allowed IDs hash does not match verified allowed_ids_v2.json")
        if identity.get("allowed_file_sha256") != ALLOWED_SHA:
            raise ValueError("plan.json allowed_file_sha256 does not match allowed_ids_v2.json")

    if segment not in M4_SIZES or segment == "scan":
        valid = [k for k in M4_SIZES if k != "scan"]
        raise ValueError(f"Segment {segment!r} is not a valid non-scan M4 segment; choose from {valid}")
    planned_seg = (plan.get("segments") or {}).get(segment)
    if not isinstance(planned_seg, dict) or not planned_seg.get("records"):
        raise ValueError(f"Segment {segment!r} missing from plan.json")

    # Verify frozen profile.json via SQLite round-trip (matching offline.py).
    resolved_profile = (profile_json or (root / "profile.json")).resolve()
    if not resolved_profile.is_file():
        raise ValueError(f"Missing frozen profile.json: {resolved_profile}")
    prof_sha = file_sha256(resolved_profile)
    if prof_sha != identity.get("profile"):
        raise ValueError(f"Profile SHA-256 mismatch: expected {identity.get('profile')}, actual {prof_sha}")
    profile_doc = read_json(resolved_profile)
    with TemporaryDirectory() as temp, closing(ProductIntelStore(temp)) as tmp_store:
        saved, _ = import_v4_bundle_to_store(tmp_store, profile_doc, import_vocab=False)
        compiled = load_v4_profile_from_store(tmp_store, saved["id"])
    if compiled.visual_contract is None:
        raise ReplayIntegrityError("Frozen profile does not enable v4.2 visual_contract")
    if identity.get("visual_contract_digest") and compiled.visual_contract.digest != identity["visual_contract_digest"]:
        raise ReplayIntegrityError("Visual contract digest mismatch against plan.json")

    # Verify frozen release.json.
    resolved_release = (m2_release or (root / "release.json")).resolve()
    if not resolved_release.is_file():
        raise ValueError(f"Missing frozen release.json: {resolved_release}")
    rel_sha = file_sha256(resolved_release)
    if rel_sha != identity.get("release"):
        raise ValueError(f"Release SHA-256 mismatch: expected {identity.get('release')}, actual {rel_sha}")
    release = load_m2_release(resolved_release, profile=compiled)
    if release.release_digest != identity.get("planning_release_digest"):
        raise ValueError("Planning release digest mismatch against plan.json")
    validate_visual_release(compiled.visual_contract, release)

    # Verify target segment trial directory, done.json, events.jsonl, and v2 events.db.
    trial_dir = latest(root, segment)
    if not trial_dir or not trial_dir.is_dir():
        raise ValueError(f"No recorded trial directory found for segment {segment!r} under {root}")
    done_path = trial_dir / "done.json"
    events_path = trial_dir / "events.jsonl"
    record_db_name = str(identity.get("record_db") or "events.db")
    bundle_path = trial_dir / record_db_name
    for req_file, label in ((done_path, "done.json"), (events_path, "events.jsonl"), (bundle_path, record_db_name)):
        if not req_file.is_file():
            raise ValueError(f"Segment {segment!r} trial {trial_dir.name} is incomplete (missing {label})")

    done = read_json(done_path)
    actual_events_sha = file_sha256(events_path)
    if done.get("events_sha256") != actual_events_sha:
        raise ValueError(
            f"Recorded events.jsonl SHA-256 mismatch in {trial_dir}: "
            f"done.json={done.get('events_sha256')}, actual={actual_events_sha}"
        )

    expected_order = [r["id"] for r in planned_seg["records"]]
    if ids_hash(expected_order) != planned_seg.get("order_sha256"):
        raise ValueError(f"Segment {segment!r} order_sha256 mismatch in plan.json")
    if allowed_ids is not None:
        allowed_set = set(allowed_ids)
        out_of_scope = [rid for rid in expected_order if rid not in allowed_set]
        if out_of_scope:
            raise ValueError(f"Segment {segment!r} contains {len(out_of_scope)} out-of-scope IDs outside allowed_ids_v2.json")

    timings = extract_recorded_timings(events_path, slow_image_threshold_s=slow_image_threshold_s)

    # Verify v2 ReplayBundle integrity & bindings BEFORE reading any record rows!
    events_db_sha = file_sha256(bundle_path)
    with closing(ReplayBundle.open_readonly(bundle_path, verify=True)) as bundle:
        if bundle.format_version != REPLAY_BUNDLE_FORMAT_VERSION:
            raise ReplayIntegrityError(f"Expected {REPLAY_BUNDLE_FORMAT_VERSION}, got {bundle.format_version!r}")
        if bundle.manifest.get("extra", {}).get("partial"):
            raise ReplayIntegrityError(f"Segment {segment!r} events.db is a partial/paused bundle")
        if "visualCompletion" not in (bundle.manifest.get("switches") or {}):
            raise ReplayIntegrityError(f"Segment {segment!r} events.db missing v4.2 visualCompletion switches")
        if bundle.manifest.get("expected_record_ids") != expected_order:
            raise ReplayIntegrityError(f"Segment {segment!r} events.db expected_record_ids differs from frozen plan.json")

        manifest_models = bundle.manifest.get("models") or {}
        primary_model = manifest_models.get("defaultModel") or manifest_models.get("9B") or MODELS["9B"]
        secondary_model = manifest_models.get("advancedModel") or manifest_models.get("4B") or MODELS["4B"]
        settings = dict(
            DEFAULT_MODEL_SETTINGS,
            engineMode="v4",
            defaultModel=dict(
                DEFAULT_MODEL_SETTINGS["defaultModel"],
                model=primary_model,
                baseUrl="http://offline-primary/v1",
            ),
            advancedModel=dict(
                DEFAULT_MODEL_SETTINGS["advancedModel"],
                enabled=True,
                enableThinking=False,
                model=secondary_model,
                baseUrl="http://offline-secondary/v1",
            ),
        )
        bind_visual_bundle(bundle, compiled, release, settings, images=True)

        # All integrity checks passed -> now load & verify frozen input records.
        frozen_rows = bundle.load_frozen_input_records()
        if [r["id"] for r in frozen_rows] != expected_order:
            raise ReplayIntegrityError(f"Segment {segment!r} frozen input snapshot IDs/order mismatch")
        for row in frozen_rows:
            ds = row["datasetName"]
            binding = compiled.binding_for(ds, row.get("ruleId")) or row.get("effectiveBinding") or {}
            rec_in = v4_input(row, binding, use_images=True)
            eff_imgs = extract_record_fields(rec_in, binding)[2]
            bundle.check_visual_input(
                row["id"],
                dict(row, effectiveImages=eff_imgs, effectiveBinding=visual_binding(ds, binding)),
            )

        bundle_sha = str(bundle.manifest.get("bundle_sha256") or "")
        visual_history_sha = bundle.manifest.get("visual_history_sha256")

    default_conc = int(done.get("concurrency") or 16)
    conc_file = root / "concurrency.json"
    if conc_file.is_file():
        try:
            default_conc = int(read_json(conc_file).get("selected") or default_conc)
        except Exception:
            pass

    plan_meta_by_id = {r["id"]: r for r in planned_seg["records"]}
    return VerifiedRecording(
        work_dir=root,
        segment=segment,
        trial_dir=trial_dir,
        synthetic=synthetic,
        plan=plan,
        plan_sha256=plan_sha,
        profile_path=resolved_profile,
        profile_doc=profile_doc,
        profile_sha256=prof_sha,
        release_path=resolved_release,
        release_sha256=rel_sha,
        release_id=release.release_id,
        release_digest=release.release_digest,
        allowed_ids=allowed_ids,
        allowed_sha256=allowed_file_sha,
        done=done,
        events_path=events_path,
        events_sha256=actual_events_sha,
        bundle_path=bundle_path,
        bundle_sha256=bundle_sha,
        events_db_sha256=events_db_sha,
        visual_history_sha256=visual_history_sha,
        models={"9B": primary_model, "4B": secondary_model},
        settings=settings,
        timings=timings,
        records=frozen_rows,
        plan_meta_by_id=plan_meta_by_id,
        default_concurrency=default_conc,
    )


# ---------------------------------------------------------------------------
# 2. Deterministic Equal-Workload Lane Split
# ---------------------------------------------------------------------------


def split_equal_lanes(
    verified: VerifiedRecording,
    *,
    requested_sample_items: int | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int], dict[str, Any]]:
    """Split verified records into two equal-size, strictly disjoint lanes per dataset.

    Within each dataset, records are ordered by the exact source cursor key
    `(emittedAt, recordIndex, id)`. The first `k_ds` records form `lane_0` (backfill) and the
    next `k_ds` records form `lane_1` (incremental burst), so both local SQLite replay and
    read-only MySQL `LimitedSource` read identical disjoint partitions without mutating rows.
    """
    by_ds: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in verified.records:
        meta = verified.plan_meta_by_id[row["id"]]
        by_ds[row["datasetName"]].append((meta["arrival"], meta["index"], row["id"], row))

    ordered_by_ds: dict[str, list[dict[str, Any]]] = {}
    max_pairs_by_ds: dict[str, int] = {}
    for ds in sorted(by_ds):
        items = [entry[3] for entry in sorted(by_ds[ds], key=lambda x: (x[0], x[1], x[2]))]
        ordered_by_ds[ds] = items
        max_pairs_by_ds[ds] = len(items) // 2

    max_per_lane = sum(max_pairs_by_ds.values())
    if max_per_lane < 1:
        raise ValueError(
            f"Insufficient paired samples in segment {verified.segment!r}: need at least 2 records in a dataset"
        )

    if requested_sample_items is not None:
        if type(requested_sample_items) is not int or requested_sample_items < 2 or requested_sample_items % 2 != 0:
            raise ValueError("--sample-items must be a positive even integer >= 2")
        target_per_lane = requested_sample_items // 2
        if target_per_lane > max_per_lane:
            raise ValueError(
                f"Requested sample_items={requested_sample_items} exceeds available balanced capacity {2 * max_per_lane} "
                f"in segment {verified.segment!r}"
            )
    else:
        target_per_lane = max_per_lane

    # Allocate `k_ds` proportionally across datasets so sum(k_ds) == target_per_lane.
    k_by_ds: dict[str, int] = {}
    if target_per_lane == max_per_lane:
        k_by_ds = {ds: cap for ds, cap in max_pairs_by_ds.items() if cap > 0}
    else:
        raw_alloc = {
            ds: (target_per_lane * cap) / max_per_lane for ds, cap in max_pairs_by_ds.items() if cap > 0
        }
        k_by_ds = {ds: min(max_pairs_by_ds[ds], int(math.floor(val))) for ds, val in raw_alloc.items()}
        rem = target_per_lane - sum(k_by_ds.values())
        ranked = sorted(
            raw_alloc,
            key=lambda ds: (-(raw_alloc[ds] - k_by_ds[ds]), -max_pairs_by_ds[ds], ds),
        )
        for ds in ranked:
            if rem <= 0:
                break
            if k_by_ds[ds] < max_pairs_by_ds[ds]:
                k_by_ds[ds] += 1
                rem -= 1
        k_by_ds = {ds: k for ds, k in k_by_ds.items() if k > 0}

    lane_0: list[dict[str, Any]] = []
    lane_1: list[dict[str, Any]] = []
    for ds in sorted(k_by_ds):
        k = k_by_ds[ds]
        lane_0.extend(ordered_by_ds[ds][:k])
        lane_1.extend(ordered_by_ds[ds][k : 2 * k])

    ids_0 = [r["id"] for r in lane_0]
    ids_1 = [r["id"] for r in lane_1]
    assert len(ids_0) == len(ids_1) == target_per_lane
    assert set(ids_0).isdisjoint(set(ids_1))

    def _lane_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
        rids = [r["id"] for r in rows]
        return dict(
            count=len(rids),
            order_sha256=ids_hash(rids),
            datasets=dict(sorted(Counter(r["datasetName"] for r in rows).items())),
            layers=dict(sorted(Counter(verified.plan_meta_by_id[rid]["layer"] for rid in rids).items())),
            with_image=sum(bool(verified.plan_meta_by_id[rid].get("image")) for rid in rids),
            recorded_slow_images=sum(rid in verified.timings.slow_image_ids for rid in rids),
        )

    manifest = dict(
        split_policy="per_dataset_cursor_prefix_suffix_equal_pairs",
        planned_total_items=2 * target_per_lane,
        planned_per_lane=target_per_lane,
        disjoint_verified=True,
        datasets_per_lane=dict(sorted(k_by_ds.items())),
        lane_0=_lane_summary(lane_0),
        lane_1=_lane_summary(lane_1),
    )
    return lane_0, lane_1, k_by_ds, manifest


# ---------------------------------------------------------------------------
# 3. Local Replay Source, Rate Limiter, Writer Lock & Contention Observer
# ---------------------------------------------------------------------------


def build_local_replay_source(
    db_dir: Path,
    records: list[dict[str, Any]],
    plan_meta_by_id: dict[str, dict[str, Any]],
) -> DesktopStore:
    """Populate a local SQLite DesktopStore strictly from verified frozen v2 input snapshots."""
    store = DesktopStore(db_dir)
    with closing(store._connect()) as conn, conn:
        for row in records:
            rid = row["id"]
            meta = plan_meta_by_id[rid]
            rule_id = row.get("ruleId") or ""
            cache_refs = row.get("cacheRefs") or []
            conn.execute(
                """INSERT INTO emitted_records (id, run_id, rule_id, rule_name, node_id,
                dataset_name, record_index, payload_json, deliveries_json, emitted_at, cache_refs_json)
                VALUES (?, 'replay', ?, 'name', 'node', ?, ?, ?, '[]', ?, ?)""",
                (
                    rid,
                    rule_id,
                    row["datasetName"],
                    int(meta["index"]),
                    preserve_order_json_dumps(row["payload"]),
                    str(meta["arrival"]),
                    json.dumps(cache_refs, ensure_ascii=False),
                ),
            )
    return store


class ContentionTrace(Trace):
    """Trace subclass that tags every event with the active contention lane."""

    def __call__(self, event, **fields):
        lane = _active_lane.get()
        if lane and "lane" not in fields:
            fields["lane"] = lane
        super().__call__(event, **fields)


class ContentionSlot(Slot):
    """Slot subclass that records whether acquisition genuinely waited on a full semaphore."""

    async def __aenter__(self):
        start = time.monotonic()
        contended = self.active >= self.capacity or self.locked()
        self.log(
            "queue",
            role=self.role,
            resource=self.role,
            queued=start,
            capacity=self.capacity,
            active=self.active,
            contended=contended,
        )
        await self.acquire()
        end = time.monotonic()
        self.active += 1
        if self.active > self.peak:
            self.peak = self.active
        info = dict(
            resource=self.role,
            queued=start,
            acquired=end,
            wait=end - start,
            capacity=self.capacity,
            active=self.active,
            peak=self.peak,
            contended=contended,
        )
        trace_quota.set(info)
        from .trace import _slot_frames

        _slot_frames.set((*_slot_frames.get(), (self.role, end)))
        self.log("acquire", role=self.role, **info)


class ContentionWriterLock:
    """Wraps SQLite store._lock to record wait/hold durations AND concurrent writer thread peak."""

    def __init__(self, lock: threading.RLock, log: ContentionTrace):
        self.lock = lock
        self.log = log
        self._meta_lock = threading.Lock()
        self._depths: dict[int, int] = {}
        self._stacks: dict[int, list[tuple[float, bool]]] = defaultdict(list)
        self.peak = 0

    def __enter__(self):
        tid = threading.get_ident()
        start = time.monotonic()
        contended = not self.lock.acquire(blocking=False)
        if contended:
            self.lock.acquire()
        acquired = time.monotonic()
        with self._meta_lock:
            prev_depth = self._depths.get(tid, 0)
            reentrant = prev_depth > 0
            self._depths[tid] = prev_depth + 1
            active_writers = len(self._depths)
            if active_writers > self.peak:
                self.peak = active_writers
            self._stacks[tid].append((acquired, reentrant))
        self.log(
            "writer",
            wait=acquired - start,
            acquired=acquired,
            active=active_writers,
            peak=self.peak,
            capacity=1,
            reentrant=reentrant,
            contended=contended,
        )
        return self

    def __exit__(self, *args):
        tid = threading.get_ident()
        released = time.monotonic()
        with self._meta_lock:
            stack = self._stacks.get(tid)
            acquired, reentrant = stack.pop() if stack else (released, False)
            depth = self._depths.get(tid, 1) - 1
            if depth <= 0:
                self._depths.pop(tid, None)
                self._stacks.pop(tid, None)
            else:
                self._depths[tid] = depth
            active_writers = len(self._depths)
        self.lock.release()
        self.log(
            "writer_release",
            acquired=acquired,
            released=released,
            hold=released - acquired,
            active=active_writers,
            capacity=1,
            reentrant=reentrant,
        )


class SlidingRateLimiter:
    """Async sliding-window quota matching schedule.RateLimit(limit, period_s)."""

    def __init__(self, name: str, limit: int, period_s: float, log: ContentionTrace):
        if type(limit) is not int or limit <= 0 or not _is_nonneg_num(period_s) or period_s <= 0:
            raise ValueError(f"Invalid rate limit for {name}: limit={limit}, period_s={period_s}")
        self.name = name
        self.limit = limit
        self.period_s = float(period_s)
        self.log = log
        self._lock = asyncio.Lock()
        self._timestamps: deque[float] = deque()

    async def acquire(self) -> float:
        start = time.monotonic()
        async with self._lock:
            while True:
                now = time.monotonic()
                cutoff = now - self.period_s
                while self._timestamps and self._timestamps[0] <= cutoff:
                    self._timestamps.popleft()
                if len(self._timestamps) < self.limit:
                    self._timestamps.append(now)
                    wait = now - start
                    if wait > 0:
                        self.log(
                            "rate_limit_wait",
                            resource=self.name,
                            limit=self.limit,
                            period_s=self.period_s,
                            wait=wait,
                            acquired=now,
                        )
                    return wait
                sleep_s = max(0.001, (self._timestamps[0] + self.period_s) - now)
                await asyncio.sleep(sleep_s)


def _bootstrap_store(svc: ProductIntelService, verified: VerifiedRecording) -> str:
    store = svc.store
    profile, compiled = import_v4_bundle_to_store(store, verified.profile_doc, import_vocab=False)
    release = load_m2_release(verified.release_path, profile=compiled)
    if release.release_digest != verified.release_digest:
        raise ValueError("Release digest changed during bootstrap")
    commit_v4_chunk(
        store,
        profile_id=profile["id"],
        profile_version=compiled.profile_version,
        items=[],
        m2_release=release,
        seed_declared_groups=True,
    )
    for b in store.list_bindings():
        store.update_binding(b["id"], dict(autoTrigger=b["datasetName"] in DATASETS))
    store.update_settings(verified.settings)
    return str(profile["id"])


@contextmanager
def observe_contention(
    *,
    svc: ProductIntelService,
    bundle: ReplayBundle,
    log: ContentionTrace,
    timings: RecordedTimings,
    driver_mode: str,
    time_scale: float,
    rate_limits: dict[str, tuple[int, float]],
    on_commit_cb=None,
    on_extract_start_cb=None,
):
    """Attach side-band contention instrumentation to ONE unmodified service/pool/store.

    Preserves normal global scheduler caps (`9B=8`, `4B=8`, `image=16`, `blocks=4`, `writer=1`).
    """
    pool = svc.v4.pool
    settings = svc.store.get_settings(include_secrets=True)
    # Normal v4.2 global caps: NEVER inflate or duplicate!
    pool.primary = ContentionSlot(Resources.MODEL_SLOTS, "9B", log)
    pool.secondary = ContentionSlot(Resources.MODEL_SLOTS, "4B", log)
    pool.image_slots = ContentionSlot(16, "image", log)
    page_slots = ContentionSlot(4, "page", log)
    pool.model = ModelClient(settings, replay_bundle=bundle, pool_transport=True)

    limiters = {
        rname: SlidingRateLimiter(rname, lim, per, log)
        for rname, (lim, per) in rate_limits.items()
    }

    orig_chat = pool.model.chat_completion
    orig_acquire = v4_dispatch.acquire_and_prepare_image
    orig_register = v4_attempts.register
    orig_finish = v4_attempts.finish
    orig_commit = v4_scheduler.finalize_and_persist_v4_chunk
    orig_take_block = pool.blocks.take
    orig_extract = pool.extract
    orig_sched_commit = svc.v4._commit
    writer_lock = ContentionWriterLock(svc.store._lock, log)

    async def timed_chat_completion(**kwargs):
        tier = kwargs.get("tier", "default")
        role = "4B" if tier == "advanced" else "9B"
        step = current_logical_call().removeprefix("v4.") or ("route" if tier == "advanced" else "text_extract")
        user_content = kwargs.get("user_content")
        has_img = isinstance(user_content, list) and any(
            isinstance(part, dict) and part.get("type") == "image_url" for part in user_content
        )
        if step == "visual":
            kind = "V"
        elif step == "text_extract" or role == "9B":
            kind = "T"
        else:
            kind = "R_image" if has_img else "R_text"

        if role in limiters:
            await limiters[role].acquire()

        rec_meta = trace_item.get()
        call_meta = dict(active_call.get())
        rid = rec_meta.get("id")
        delay_s = (timings.llm_delay(rid, step, kind) * time_scale) if driver_mode == "timed_replay" else 0.0
        pixels = rec_meta.get("pixels", 0) if has_img else 0

        send_m = time.monotonic()
        send_fields: dict[str, Any] = dict(
            role=role,
            kind=kind,
            step=step,
            payload_has_image=has_img,
            pixels=pixels,
            send=send_m,
            simulated_delay_s=delay_s,
            simulated_from_recording=(driver_mode == "timed_replay"),
        )
        for key in ("ordinal", "receipt", "receipt_ref", "request_digest", "position", "input_digest", "job", "block"):
            if key in call_meta and call_meta[key] is not None:
                send_fields[key] = call_meta[key]
        send_fields.update(trace_quota.get())
        log("send", **send_fields)

        if delay_s > 0:
            await asyncio.sleep(delay_s)

        try:
            res = await orig_chat(**kwargs)
        except Exception as exc:
            end_m = time.monotonic()
            http_code = getattr(exc, "status_code", None)
            log(
                "response",
                **send_fields,
                headers=end_m,
                end=end_m,
                http=http_code,
                error=type(exc).__name__,
                input_tokens=None,
                output_tokens=None,
                visual_tokens=None,
                finish_reason=None,
                truncated=False,
            )
            raise

        end_m = time.monotonic()
        usage = getattr(res, "usage", None) or {}
        log(
            "response",
            **send_fields,
            headers=end_m,
            end=end_m,
            http=getattr(res, "httpStatus", 200),
            input_tokens=usage.get("prompt_tokens"),
            output_tokens=usage.get("completion_tokens"),
            visual_tokens=None,
            finish_reason=getattr(res, "finishReason", "stop"),
            truncated=getattr(res, "finishReason", None) == "length",
        )
        return res

    async def timed_acquire_image(ref, *args, **kwargs):
        if "image_fetch" in limiters:
            await limiters["image_fetch"].acquire()
        rec_meta = trace_item.get()
        call_meta = dict(active_call.get())
        rid = rec_meta.get("id")
        rec_dl_s = timings.download_delay(rid)
        dl_delay_s = (rec_dl_s * time_scale) if driver_mode == "timed_replay" else 0.0
        is_slow = rec_dl_s >= timings.slow_image_threshold_s

        if dl_delay_s > 0:
            dl_start = time.monotonic()
            dl_fields = dict(
                role="download",
                kind="download",
                step="image_fetch",
                send=dl_start,
                simulated_delay_s=dl_delay_s,
                simulated_from_recording=True,
                is_slow_image=is_slow,
            )
            for key in ("ordinal", "receipt", "receipt_ref", "request_digest", "position", "input_digest", "job", "block"):
                if key in call_meta and call_meta[key] is not None:
                    dl_fields[key] = call_meta[key]
            dl_fields.update(trace_quota.get())
            log("send", **dl_fields)
            await asyncio.sleep(dl_delay_s)
            dl_end = time.monotonic()
            log("response", **dl_fields, headers=dl_end, end=dl_end, http=200)

        prep_start = time.monotonic()
        result = await orig_acquire(ref, *args, **kwargs)
        prep_elapsed = time.monotonic() - prep_start
        pixels = result.prepared.pixelArea if result.prepared else 0
        if result.prepared:
            trace_item.set(dict(trace_item.get(), pixels=pixels))
        log(
            "prepared",
            elapsed=prep_elapsed,
            status=result.status,
            branch=result.branch,
            consumer=kwargs.get("logical_call", "").removeprefix("v4."),
            pixels=pixels,
            original_size=list(result.originalSize) if result.originalSize else None,
            processed_size=list(result.prepared.processedSize) if result.prepared else None,
            sharpness=result.sharpness,
            http=result.httpStatus,
            recorded_download_s=rec_dl_s,
            simulated_download_s=dl_delay_s,
            is_slow_image=is_slow,
        )
        return result

    @asynccontextmanager
    async def take_block(incremental):
        start = time.monotonic()
        contended = pool.blocks.active >= 4
        async with orig_take_block(incremental):
            acquired = time.monotonic()
            log(
                "block_wait",
                incremental=bool(incremental),
                queued=start,
                acquired=acquired,
                wait=acquired - start,
                active=pool.blocks.active,
                peak=pool.blocks.peak,
                capacity=4,
                contended=contended,
            )
            try:
                yield
            finally:
                released = time.monotonic()
                log(
                    "block_release",
                    incremental=bool(incremental),
                    acquired=acquired,
                    released=released,
                    hold=released - acquired,
                    active=max(0, pool.blocks.active - 1),
                    capacity=4,
                )

    def registered(*args, **kwargs):
        start = time.monotonic()
        receipt = orig_register(*args, **kwargs)
        run = args[1] if len(args) > 1 else kwargs.get("run")
        ref = "/".join(receipt)
        meta = dict(
            receipt=list(receipt),
            receipt_ref=ref,
            job=run.job_id if run else None,
            block=run.block if run else None,
            position=kwargs.get("position"),
            step=kwargs.get("step"),
            ordinal=kwargs.get("ordinal"),
            input_digest=kwargs.get("input_digest"),
            item_key=kwargs.get("item_key"),
            revision=kwargs.get("revision"),
            role=kwargs.get("role"),
            request_digest=kwargs.get("request_digest"),
            origin=kwargs.get("origin"),
            redo_of=kwargs.get("redo_of"),
        )
        active_call.set(meta)
        log("register", elapsed=time.monotonic() - start, digest=kwargs["request_digest"], **meta)
        return receipt

    def finished(*args, **kwargs):
        start = time.monotonic()
        result = orig_finish(*args, **kwargs)
        receipt = list(args[2])
        ref = "/".join(receipt)
        fields = dict(kwargs)
        fields.update(
            elapsed=time.monotonic() - start,
            receipt=receipt,
            receipt_ref=ref,
            step=result.get("step"),
            ordinal=result.get("ordinal"),
            position=result.get("position"),
            input_digest=result.get("inputDigest"),
            request_digest=result.get("requestDigest"),
            role=result.get("role"),
            redo=result.get("redoOf"),
            image_status=result.get("imageStatus"),
            consumer=result.get("consumer"),
        )
        log("receipt", **fields)
        if active_call.get().get("receipt_ref") == ref:
            active_call.set(MappingProxyType({}))
        return result

    async def traced_extract(profile, raw, *args, **kwargs):
        if on_extract_start_cb is not None:
            on_extract_start_cb()
        run = kwargs.get("run")
        pos = kwargs.get("pos")
        with log.attempt(
            raw["id"],
            job=run.job_id if run else None,
            block=run.block if run else None,
            dataset=raw["datasetName"],
            position=pos.after if pos else None,
            input_digest=pos.input_digest if pos else None,
            revision=pos.revision if pos else None,
            item_key=pos.key if pos else None,
        ):
            entry = await orig_extract(profile, raw, *args, **kwargs)
            result = entry["result"]
            calls = result.get("calls") or {}
            visual = _compact_visual_trace((result.get("trace") or {}).get("visual"))
            fields = dict(
                status=result["status"],
                error=result.get("errorType"),
                failed_step=result.get("failedStep"),
                category=result["category"],
                calls=calls,
                image_triggered=bool(calls.get("calls4bImage") or calls.get("calls9bVisual")),
                early_group_cpu_ms=round(entry.get("earlyGroupingCpuNs", 0) / 1_000_000, 3),
            )
            if visual is not None:
                fields["visual"] = visual
            log("complete", **fields)
            return entry

    def committed(**kwargs):
        barrier_start = time.monotonic()
        result, stats = orig_commit(**kwargs)
        barrier_end = time.monotonic()
        cp = kwargs["checkpoint"]
        run = cp.run
        log(
            "commit",
            job=run.job_id,
            root=run.params["rootJobId"],
            kind=run.params["kind"],
            dataset=run.params["scope"]["datasetName"],
            block=run.block,
            ids=[p.rid for p in cp.positions],
            input_digests=[p.input_digest for p in cp.positions],
            barrier_start=barrier_start,
            barrier_end=barrier_end,
            barrier_s=barrier_end - barrier_start,
            stats=stats,
            **log.disk(svc.store),
        )
        return result, stats

    async def wrapped_sched_commit(cp, entries):
        res = await orig_sched_commit(cp, entries)
        if on_commit_cb is not None:
            on_commit_cb(cp)
        return res

    with ExitStack() as stack:
        for obj, attr, method in [
            (pool.model, "chat_completion", timed_chat_completion),
            (v4_dispatch, "acquire_and_prepare_image", timed_acquire_image),
            (v4_attempts, "register", registered),
            (v4_attempts, "finish", finished),
            (v4_scheduler, "finalize_and_persist_v4_chunk", committed),
            (svc.store, "_lock", writer_lock),
            (svc.v4, "pages", page_slots),
            (pool.blocks, "take", take_block),
            (pool, "extract", traced_extract),
            (svc.v4, "_commit", wrapped_sched_commit),
        ]:
            stack.enter_context(patch.object(obj, attr, method))
        yield writer_lock


# ---------------------------------------------------------------------------
# 4. Real-Scheduler Sub-Runners (Single Controls, Dual Contention, Scan Solo)
# ---------------------------------------------------------------------------


def _make_source(
    *,
    source_mode: str,
    run_dir: Path,
    records: list[dict[str, Any]],
    plan_meta_by_id: dict[str, dict[str, Any]],
    log: ContentionTrace,
):
    if source_mode == "mysql":
        ids = [r["id"] for r in records]
        base = LimitedSource(ids, log)
    elif source_mode == "replay_db":
        base = build_local_replay_source(run_dir / "source_db", records, plan_meta_by_id)
    else:
        raise ValueError(f"Unsupported source_mode: {source_mode!r}")
    return TimedSource(base, log)


def _enqueue_burst_chunks(
    svc: ProductIntelService,
    source: TimedSource,
    records: list[dict[str, Any]],
    log: ContentionTrace,
    *,
    chunk_size: int,
) -> list[str]:
    """Enqueue records via real `on_records_persisted` in fixed burst chunks per (dataset, ruleId)."""
    tickets: list[str] = []
    by_group: dict[tuple[str, str | None], list[str]] = defaultdict(list)
    for row in records:
        by_group[(row["datasetName"], row.get("ruleId"))].append(row["id"])
    for (ds, _rule_key), rids in sorted(by_group.items(), key=lambda kv: (kv[0][0], kv[0][1] or "")):
        for off in range(0, len(rids), chunk_size):
            batch_ids = rids[off : off + chunk_size]
            t0 = time.monotonic()
            loaded = source.read_emitted_ids(batch_ids)
            sub_groups: dict[str | None, list[dict[str, Any]]] = defaultdict(list)
            for rid in batch_ids:
                rec = loaded[rid]
                sub_groups[rec["ruleId"]].append(rec)
            for actual_rule, recs in sub_groups.items():
                sub_ids = [r["id"] for r in recs]
                with patch.object(svc.v4, "notify"):
                    t_ids = svc.on_records_persisted(
                        dataset_name=ds,
                        rule_id=actual_rule,
                        record_ids=sub_ids,
                        items=[r["payload"] for r in recs],
                    )
                if len(t_ids) != 1:
                    raise RuntimeError(f"Expected 1 inbox ticket for {ds}, got {t_ids!r}")
                tickets.append(t_ids[0])
                log("inbox", ids=sub_ids, job=t_ids[0], source="callback", elapsed=time.monotonic() - t0)
                t0 = time.monotonic()
    return tickets


async def _drain_specific_tickets(
    svc: ProductIntelService,
    pid: str,
    config: dict[str, Any],
    expected_tickets: list[str],
    log: ContentionTrace,
    *,
    max_admit: int = 4,
) -> None:
    """Admit and run exact enqueued tickets up to `max_admit` concurrently via real `admit_next`."""
    remaining = set(expected_tickets)
    while remaining:
        batch_tasks = []
        for _ in range(min(max_admit, len(remaining))):
            jid = jobs.admit_next(svc.store, pid, config)
            if not jid:
                break
            if jid not in remaining:
                raise RuntimeError(f"Unexpected ticket admitted ahead of lane_1 burst tickets: {jid}")
            remaining.remove(jid)
            log("admit", job=jid)
            batch_tasks.append(svc.v4.launch(jid))
        if not batch_tasks:
            raise RuntimeError(f"Failed to admit {len(remaining)} pending lane_1 tickets")
        await asyncio.gather(*batch_tasks)


async def _run_scan_round(
    svc: ProductIntelService,
    source: TimedSource,
    scopes: list[dict[str, Any]],
    config: dict[str, Any],
    log: ContentionTrace,
    *,
    number: int,
) -> dict[str, Any]:
    """Run one real `Scheduler._scan` PK walk across all active scopes."""
    datasets = tuple(sorted(s["datasetName"] for s in scopes))
    start_iso = utc_now_iso()
    start_m = time.monotonic()
    log("scan_start", number=number, datasets=datasets, start=start_iso)
    bound = await asyncio.to_thread(source.emitted_window, dataset_name=datasets, by_id=True)
    current = []
    for scope in scopes:
        jid = await asyncio.to_thread(
            windows.start_window,
            svc.store,
            source,
            scope,
            config,
            kind="scan",
            force=True,
            scan_bound=(start_iso, bound),
        )
        if not jid:
            raise RuntimeError(f"Scan window not admitted for {scope['datasetName']}")
        current.append(jid)
    await svc.v4._scan(current, datasets, config)
    with svc.store._borrow_readonly_conn() as conn:
        totals = [
            json.loads(r["payload_json"])
            for r in conn.execute(
                """SELECT payload_json FROM pi_v4_inbox WHERE kind IN ('scanned','settled')
                   AND json_extract(payload_json,'$.start')=?""",
                (start_iso,),
            ).fetchall()
        ]
    if len(totals) != len(scopes):
        raise RuntimeError(f"Incomplete scan round {number}: expected {len(scopes)} scopes, got {len(totals)}")
    end_m = time.monotonic()
    state = dict(number=number, start=start_iso, end=utc_now_iso(), elapsed_s=end_m - start_m, scopes=totals)
    log("scan_end", **state)
    return state


async def _execute_single_run(
    *,
    run_name: str,
    lane_kind: str,
    run_dir: Path,
    verified: VerifiedRecording,
    records: list[dict[str, Any]],
    k_by_ds: dict[str, int],
    source_mode: str,
    driver_mode: str,
    time_scale: float,
    concurrency: int,
    burst_chunk_size: int,
    rate_limits: dict[str, tuple[int, float]],
) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    log = ContentionTrace(run_dir)
    source = _make_source(
        source_mode=source_mode,
        run_dir=run_dir,
        records=records,
        plan_meta_by_id=verified.plan_meta_by_id,
        log=log,
    )
    svc = ProductIntelService(run_dir / "store", desktop_store=source)
    try:
        pid = _bootstrap_store(svc, verified)
        profile, release, config, _ = svc.v4.context(pid)
        log(
            "open",
            run=run_name,
            lane_kind=lane_kind,
            protocol="m4_v4.2",
            schema_version=profile.schema_version,
            concurrency=concurrency,
            model_slots=Resources.MODEL_SLOTS,
            source_mode=source_mode,
            driver_mode=driver_mode,
            time_scale=time_scale,
            expected_items=len(records),
            free=shutil.disk_usage(run_dir).free,
            **log.disk(svc.store),
        )
        with closing(ReplayBundle.open_readonly(verified.bundle_path, verify=True)) as bundle:
            bind_visual_bundle(bundle, profile, release, verified.settings, images=True)
            with observe_contention(
                svc=svc,
                bundle=bundle,
                log=log,
                timings=verified.timings,
                driver_mode=driver_mode,
                time_scale=time_scale,
                rate_limits=rate_limits,
            ):
                tok = _active_lane.set(run_name)
                try:
                    log("begin", **log.disk(svc.store))
                    if lane_kind == "backfill":
                        async def _launch_ds(ds: str, limit: int):
                            return await svc.start_dataset_batch(
                                profile_id=pid,
                                dataset_name=ds,
                                limit=limit,
                                baseline=False,
                                engine="v4",
                                wait_for_completion=True,
                                concurrency=concurrency,
                            )

                        await asyncio.gather(*(_launch_ds(ds, k) for ds, k in sorted(k_by_ds.items())))
                    elif lane_kind == "incremental":
                        tickets = _enqueue_burst_chunks(svc, source, records, log, chunk_size=burst_chunk_size)
                        await _drain_specific_tickets(svc, pid, config, tickets, log)
                    else:
                        raise ValueError(f"Unknown lane_kind: {lane_kind}")
                    log("end", **log.disk(svc.store))
                finally:
                    _active_lane.reset(tok)
                    await svc.close()
        with svc.store._borrow_readonly_conn() as conn:
            total = int(conn.execute("SELECT COUNT(*) FROM pi_items").fetchone()[0])
            failed = [
                dict(id=r[0])
                for r in conn.execute("SELECT source_record_id FROM pi_items WHERE last_attempt_status='failed'")
            ]
        log("finish", total=total, failed=failed, expected_items=len(records), **log.disk(svc.store))
    finally:
        svc.store.close()
        log.file.close()


async def _execute_dual_and_scan_solo(
    *,
    dual_dir: Path,
    scan_solo_dir: Path,
    verified: VerifiedRecording,
    lane_0: list[dict[str, Any]],
    lane_1: list[dict[str, Any]],
    k_by_ds: dict[str, int],
    source_mode: str,
    driver_mode: str,
    time_scale: float,
    concurrency: int,
    burst_chunk_size: int,
    rate_limits: dict[str, tuple[int, float]],
    run_concurrent_scan: bool = True,
) -> None:
    dual_dir.mkdir(parents=True, exist_ok=True)
    scan_solo_dir.mkdir(parents=True, exist_ok=True)
    all_records = [*lane_0, *lane_1]
    log = ContentionTrace(dual_dir)
    source = _make_source(
        source_mode=source_mode,
        run_dir=dual_dir,
        records=all_records,
        plan_meta_by_id=verified.plan_meta_by_id,
        log=log,
    )
    svc = ProductIntelService(dual_dir / "store", desktop_store=source)
    try:
        pid = _bootstrap_store(svc, verified)
        profile, release, config, _ = svc.v4.context(pid)
        active_datasets = set(k_by_ds.keys())
        bindings = config["bindings"]
        scopes = [auto_scope(b, bindings) for b in bindings if b["autoTrigger"] and b["datasetName"] in active_datasets]

        log(
            "open",
            run="dual",
            protocol="m4_v4.2",
            schema_version=profile.schema_version,
            concurrency=concurrency,
            model_slots=Resources.MODEL_SLOTS,
            source_mode=source_mode,
            driver_mode=driver_mode,
            time_scale=time_scale,
            expected_items=len(all_records),
            lane_0_items=len(lane_0),
            lane_1_items=len(lane_1),
            free=shutil.disk_usage(dual_dir).free,
            **log.disk(svc.store),
        )

        lane_0_started = asyncio.Event()

        def _on_extract_start():
            if not lane_0_started.is_set():
                lane_0_started.set()

        with closing(ReplayBundle.open_readonly(verified.bundle_path, verify=True)) as bundle:
            bind_visual_bundle(bundle, profile, release, verified.settings, images=True)
            with observe_contention(
                svc=svc,
                bundle=bundle,
                log=log,
                timings=verified.timings,
                driver_mode=driver_mode,
                time_scale=time_scale,
                rate_limits=rate_limits,
                on_extract_start_cb=_on_extract_start,
            ):
                log("begin", **log.disk(svc.store))

                async def _run_lane_0():
                    tok = _active_lane.set("lane_0")
                    try:
                        async def _launch_ds(ds: str, limit: int):
                            return await svc.start_dataset_batch(
                                profile_id=pid,
                                dataset_name=ds,
                                limit=limit,
                                baseline=False,
                                engine="v4",
                                wait_for_completion=True,
                                concurrency=concurrency,
                            )

                        await asyncio.gather(*(_launch_ds(ds, k) for ds, k in sorted(k_by_ds.items())))
                    finally:
                        _active_lane.reset(tok)

                bg_lane_0 = asyncio.create_task(_run_lane_0())
                try:
                    await asyncio.wait_for(lane_0_started.wait(), timeout=2.0)
                except TimeoutError:
                    pass

                # Enqueue lane_1 burst chunks while lane_0 backfill is actively running (so lane_1
                # tickets strictly precede any scan handoff tickets in pi_v4_inbox FIFO order).
                tok_l1 = _active_lane.set("lane_1")
                try:
                    backlog_active = not bg_lane_0.done()
                    log("insertion", backlog_active=backlog_active, count=len(lane_1))
                    lane_1_tickets = _enqueue_burst_chunks(svc, source, lane_1, log, chunk_size=burst_chunk_size)
                finally:
                    _active_lane.reset(tok_l1)

                async def _run_lane_1():
                    tok = _active_lane.set("lane_1")
                    try:
                        await _drain_specific_tickets(svc, pid, config, lane_1_tickets, log)
                    finally:
                        _active_lane.reset(tok)

                async def _run_concurrent_scan():
                    tok = _active_lane.set("scan_concurrent")
                    try:
                        await _run_scan_round(svc, source, scopes, config, log, number=1)
                    finally:
                        _active_lane.reset(tok)

                tasks = [bg_lane_0, asyncio.create_task(_run_lane_1())]
                if run_concurrent_scan:
                    tasks.append(asyncio.create_task(_run_concurrent_scan()))
                await asyncio.gather(*tasks)
                log("end", **log.disk(svc.store))
                await svc.close()

        with svc.store._borrow_readonly_conn() as conn:
            total = int(conn.execute("SELECT COUNT(*) FROM pi_items").fetchone()[0])
            failed = [
                dict(id=r[0])
                for r in conn.execute("SELECT source_record_id FROM pi_items WHERE last_attempt_status='failed'")
            ]
        log("finish", total=total, failed=failed, expected_items=len(all_records), **log.disk(svc.store))

        # Now run baseline solo scan on the EXACT SAME settled store and source (zero concurrent streams).
        scan_log = ContentionTrace(scan_solo_dir)
        solo_base = (
            LimitedSource([r["id"] for r in all_records], scan_log)
            if source_mode == "mysql"
            else source.source
        )
        solo_source = TimedSource(solo_base, scan_log)
        svc_solo = ProductIntelService(dual_dir / "store", desktop_store=solo_source)
        try:
            _, _, solo_config, _ = svc_solo.v4.context(pid)
            scan_log(
                "open",
                run="scan_solo",
                protocol="m4_v4.2",
                schema_version=profile.schema_version,
                source_mode=source_mode,
                expected_items=len(all_records),
                free=shutil.disk_usage(scan_solo_dir).free,
                **scan_log.disk(svc_solo.store),
            )
            with closing(ReplayBundle.open_readonly(verified.bundle_path, verify=True)) as bundle:
                bind_visual_bundle(bundle, profile, release, verified.settings, images=True)
                with observe_contention(
                    svc=svc_solo,
                    bundle=bundle,
                    log=scan_log,
                    timings=verified.timings,
                    driver_mode="offline_replay",
                    time_scale=0.0,
                    rate_limits=rate_limits,
                ):
                    tok_s = _active_lane.set("scan_solo")
                    try:
                        scan_log("begin", **scan_log.disk(svc_solo.store))
                        await _run_scan_round(svc_solo, solo_source, scopes, solo_config, scan_log, number=2)
                        scan_log("end", **scan_log.disk(svc_solo.store))
                    finally:
                        _active_lane.reset(tok_s)
                        await svc_solo.close()
            scan_log("finish", total=total, failed=failed, expected_items=len(all_records), **scan_log.disk(svc_solo.store))
        finally:
            svc_solo.store.close()
            scan_log.file.close()
    finally:
        svc.store.close()
        log.file.close()


# ---------------------------------------------------------------------------
# 5. Pure Offline Raw-Log Analyzer (Used by BOTH Measurement & --recompute)
# ---------------------------------------------------------------------------


def _peak_rate_in_window(timestamps: list[float], window_s: float) -> int:
    if not timestamps:
        return 0
    ordered = sorted(timestamps)
    q: deque[float] = deque()
    peak = 0
    for ts in ordered:
        q.append(ts)
        cutoff = ts - window_s
        while q and q[0] < cutoff:
            q.popleft()
        if len(q) > peak:
            peak = len(q)
    return peak


def analyze_run_events(events_path: Path) -> dict[str, Any]:
    """Deterministically analyze one independent raw events.jsonl log completely offline."""
    if not events_path.is_file():
        raise ValueError(f"Raw events log missing: {events_path}")
    log_sha = file_sha256(events_path)
    lines = _count_lines(events_path)
    if lines == 0:
        raise ValueError(f"Raw events log is empty: {events_path}")

    begin_m: float | None = None
    active_start: float | None = None
    end_el: float = 0.0
    last_non_scan_commit_el: float | None = None
    open_ev: dict[str, Any] | None = None
    finish_ev: dict[str, Any] | None = None
    counts: Counter[str] = Counter()

    gpu_intervals: list[tuple[float, float]] = []
    shared_intervals: list[tuple[float, float]] = []
    shared_local_only_intervals: list[tuple[float, float]] = []
    shared_excl_scan_intervals: list[tuple[float, float]] = []

    res_caps: dict[str, set[int]] = defaultdict(set)
    res_peaks: Counter[str] = Counter()
    writer_peak = 0
    writer_waits_non_reentrant: list[float] = []
    writer_contended_waits: list[float] = []
    writer_holds_non_reentrant: list[float] = []
    block_waits_all: list[float] = []
    block_waits_contended: list[float] = []
    block_waits_bulk: list[float] = []
    block_waits_fast: list[float] = []
    block_holds: list[float] = []
    slot_waits: dict[str, list[float]] = defaultdict(list)
    slot_contended_waits: dict[str, list[float]] = defaultdict(list)
    scan_page_wait_s = 0.0
    rate_limit_waits: dict[str, list[float]] = defaultdict(list)

    send_timestamps_by_role: dict[str, list[float]] = defaultdict(list)
    lane_spans: dict[str, list[float]] = {}  # lane -> [min_el, max_el]
    per_attempt_steps: Counter[tuple[str, int, str]] = Counter()
    completed_attempts: list[dict[str, Any]] = []
    over_calls = 0

    non_scan_ok_versions: set[tuple[str, str | None]] = set()
    non_scan_failed_items: set[str] = set()
    backlog_active_count = 0

    scan_starts: dict[int, tuple[float, float]] = {}
    scans: list[dict[str, Any]] = []
    scan_commit_s = 0.0
    non_scan_commit_s = 0.0
    grouping_cpu_s = 0.0
    early_grouping_cpu_s = 0.0
    ledger_commit_s = 0.0
    wal_checkpoints = 0
    wal_checkpoint_ms = 0.0
    register_s = 0.0
    receipt_s = 0.0
    prepared_s = 0.0
    read_s = 0.0
    sql_select_s = 0.0
    sql_explain_s = 0.0
    sql_examined = 0
    sql_missing_plan_rows = 0
    sql_queries = 0
    simulated_llm_s = 0.0
    simulated_download_s = 0.0
    slow_images_replayed = 0
    images_prepared = 0
    peak_rss_kb = 0
    peak_wal_bytes = 0

    def _touch_lane(lane: Any, el: float) -> None:
        if not isinstance(lane, str) or lane not in ("lane_0", "lane_1"):
            return
        if lane not in lane_spans:
            lane_spans[lane] = [el, el]
        else:
            if el < lane_spans[lane][0]:
                lane_spans[lane][0] = el
            if el > lane_spans[lane][1]:
                lane_spans[lane][1] = el

    for ev in read_events(events_path.parent):
        kind = ev.get("event")
        if not isinstance(kind, str):
            continue
        counts[kind] += 1
        m_val = ev.get("m")
        if not _is_nonneg_num(m_val):
            continue
        if kind == "open":
            open_ev = ev
            if begin_m is None:
                begin_m = float(m_val)
        if begin_m is None:
            begin_m = float(m_val)
        el = max(0.0, float(m_val) - begin_m)
        end_el = max(end_el, el)

        lane = ev.get("lane")
        if kind in ("start", "complete", "commit", "block_wait", "block_release", "send", "response", "inbox"):
            _touch_lane(lane, el)

        if kind == "begin" and active_start is None:
            active_start = el
        elif kind == "insertion":
            backlog_active_count += int(bool(ev.get("backlog_active")))
        elif kind == "send":
            role = str(ev.get("role") or "")
            if role:
                send_timestamps_by_role[role].append(el)
            rid, att, step = ev.get("id"), ev.get("attempt"), ev.get("step")
            if rid is not None and att is not None and step:
                per_attempt_steps[(str(rid), int(att), str(step))] += 1
        elif kind == "response":
            send_m = ev.get("send")
            end_m = ev.get("end")
            if _is_nonneg_num(send_m) and _is_nonneg_num(end_m):
                s_el = max(0.0, float(send_m) - begin_m)
                e_el = max(s_el, float(end_m) - begin_m)
                role = ev.get("role")
                if role in ("4B", "9B"):
                    gpu_intervals.append((s_el, e_el))
                    simulated_llm_s += float(ev.get("simulated_delay_s") or 0.0)
                elif role == "download":
                    shared_intervals.append((s_el, e_el))
                    shared_excl_scan_intervals.append((s_el, e_el))
                    simulated_download_s += e_el - s_el
        elif kind == "prepared":
            images_prepared += 1
            if ev.get("is_slow_image"):
                slow_images_replayed += 1
            dur = float(ev.get("elapsed") or 0.0)
            prepared_s += dur
            if dur > 0:
                iv = (max(0.0, el - dur), el)
                shared_intervals.append(iv)
                shared_local_only_intervals.append(iv)
                shared_excl_scan_intervals.append(iv)
        elif kind == "register":
            dur = float(ev.get("elapsed") or 0.0)
            register_s += dur
            if dur > 0:
                iv = (max(0.0, el - dur), el)
                shared_intervals.append(iv)
                shared_local_only_intervals.append(iv)
                shared_excl_scan_intervals.append(iv)
        elif kind == "receipt":
            dur = float(ev.get("elapsed") or 0.0)
            receipt_s += dur
            if dur > 0:
                iv = (max(0.0, el - dur), el)
                shared_intervals.append(iv)
                shared_local_only_intervals.append(iv)
                shared_excl_scan_intervals.append(iv)
        elif kind in ("read", "inbox"):
            dur = float(ev.get("elapsed") or 0.0)
            if kind == "read":
                read_s += dur
            if dur > 0:
                iv = (max(0.0, el - dur), el)
                shared_intervals.append(iv)
                shared_local_only_intervals.append(iv)
                if lane != "scan_concurrent":
                    shared_excl_scan_intervals.append(iv)
        elif kind == "sql":
            sql_queries += 1
            sel = float(ev.get("select_s") or 0.0)
            exp = float(ev.get("explain_s") or 0.0)
            sql_select_s += sel
            sql_explain_s += exp
            if ev.get("plan"):
                if ev.get("examined") is None:
                    sql_missing_plan_rows += 1
                else:
                    sql_examined += int(ev["examined"])
            dur = sel + exp
            if dur > 0:
                iv = (max(0.0, el - dur), el)
                shared_intervals.append(iv)
                shared_local_only_intervals.append(iv)
                if lane != "scan_concurrent":
                    shared_excl_scan_intervals.append(iv)
        elif kind == "rate_limit_wait":
            rname = str(ev.get("resource") or "unknown")
            wait_s = float(ev.get("wait") or 0.0)
            rate_limit_waits[rname].append(wait_s)
            if wait_s > 0:
                iv = (max(0.0, el - wait_s), el)
                shared_intervals.append(iv)
                shared_local_only_intervals.append(iv)
                shared_excl_scan_intervals.append(iv)
        elif kind in ("queue", "acquire", "release"):
            rname = ev.get("resource") or ev.get("role")
            if rname:
                if ev.get("capacity") is not None:
                    res_caps[rname].add(int(ev["capacity"]))
                if ev.get("active") is not None:
                    res_peaks[rname] = max(res_peaks[rname], int(ev["active"]))
                if ev.get("peak") is not None:
                    res_peaks[rname] = max(res_peaks[rname], int(ev["peak"]))
            if kind == "acquire" and rname and ev.get("wait") is not None:
                w_slot = float(ev["wait"])
                slot_waits[str(rname)].append(w_slot)
                if ev.get("contended") is True:
                    slot_contended_waits[str(rname)].append(w_slot)
                if rname == "page" and lane == "scan_concurrent":
                    scan_page_wait_s += w_slot
                if rname == "page" and ev.get("contended") is True and w_slot > 0:
                    iv = (max(0.0, el - w_slot), el)
                    shared_intervals.append(iv)
                    shared_local_only_intervals.append(iv)
                    if lane != "scan_concurrent":
                        shared_excl_scan_intervals.append(iv)
        elif kind in ("block_wait", "block_release"):
            if ev.get("capacity") is not None:
                res_caps["block"].add(int(ev["capacity"]))
            if ev.get("active") is not None:
                res_peaks["block"] = max(res_peaks["block"], int(ev["active"]))
            if ev.get("peak") is not None:
                res_peaks["block"] = max(res_peaks["block"], int(ev["peak"]))
            if kind == "block_wait":
                w = float(ev.get("wait") or 0.0)
                block_waits_all.append(w)
                if ev.get("contended") is True:
                    block_waits_contended.append(w)
                if ev.get("incremental"):
                    block_waits_fast.append(w)
                else:
                    block_waits_bulk.append(w)
                if w > 0:
                    iv = (max(0.0, el - w), el)
                    shared_intervals.append(iv)
                    shared_local_only_intervals.append(iv)
                    if lane != "scan_concurrent":
                        shared_excl_scan_intervals.append(iv)
            else:
                if ev.get("hold") is not None:
                    block_holds.append(float(ev["hold"]))
        elif kind in ("writer", "writer_release"):
            if ev.get("capacity") is not None:
                res_caps["writer"].add(int(ev["capacity"]))
            if ev.get("active") is not None:
                writer_peak = max(writer_peak, int(ev["active"]))
                res_peaks["writer"] = max(res_peaks["writer"], int(ev["active"]))
            if ev.get("peak") is not None:
                writer_peak = max(writer_peak, int(ev["peak"]))
                res_peaks["writer"] = max(res_peaks["writer"], int(ev["peak"]))
            reentrant = bool(ev.get("reentrant"))
            if kind == "writer" and not reentrant and ev.get("wait") is not None:
                w_val = float(ev["wait"])
                writer_waits_non_reentrant.append(w_val)
                if ev.get("contended") is True:
                    writer_contended_waits.append(w_val)
            if kind == "writer_release":
                hold = float(ev.get("hold") or 0.0)
                if not reentrant:
                    writer_holds_non_reentrant.append(hold)
                if hold > 0:
                    iv = (max(0.0, el - hold), el)
                    shared_intervals.append(iv)
                    shared_local_only_intervals.append(iv)
                    if lane != "scan_concurrent":
                        shared_excl_scan_intervals.append(iv)
        elif kind == "complete":
            completed_attempts.append(ev)
            c = ev.get("calls") or {}
            rid, att = ev.get("id"), ev.get("attempt")
            r_tot = int(c.get("calls4bText", 0)) + int(c.get("calls4bImage", 0))
            t_calls = int(c.get("calls9bText", 0))
            v_calls = int(c.get("calls9bVisual", 0))
            img_f = per_attempt_steps.get((str(rid), int(att), "image_fetch"), 0) if (rid and att is not None) else 0
            if r_tot > 1 or t_calls > 1 or v_calls > 1 or (t_calls + v_calls) > 2 or img_f > 1:
                over_calls += 1
        elif kind == "scan_start":
            scan_starts[int(ev.get("number") or 1)] = (float(ev["t"]), el)
        elif kind == "scan_end":
            num = int(ev.get("number") or 1)
            start_t, start_el = scan_starts.get(num, (float(ev["t"]), el))
            dur = float(ev.get("elapsed_s") if ev.get("elapsed_s") is not None else max(float(ev["t"]) - start_t, el - start_el))
            scopes_out = ev.get("scopes") or []
            scans.append(
                dict(
                    number=num,
                    start_el=start_el,
                    end_el=el,
                    elapsed_s=dur,
                    scanned=sum(int(s.get("scanned") or 0) for s in scopes_out),
                    differences=sum(int(s.get("differences") or 0) for s in scopes_out),
                    handoffs=sum(int(s.get("handoffs") or 0) for s in scopes_out),
                )
            )
        elif kind == "commit":
            stats = ev.get("stats") or {}
            barrier_s = float(ev.get("barrier_s") or (stats.get("groupingAndLedgerWallMs", 0.0) / 1000.0))
            if ev.get("kind") == "scan":
                scan_commit_s += barrier_s
            else:
                non_scan_commit_s += barrier_s
                last_non_scan_commit_el = el
                grouping_cpu_s += float(stats.get("groupingCpuMs", 0.0)) / 1000.0
                early_grouping_cpu_s += float(stats.get("earlyGroupingCpuMs", 0.0)) / 1000.0
                ledger_commit_s += float(stats.get("ledgerCommitWallMs", 0.0)) / 1000.0
                ids_list = ev.get("ids") or []
                dig_list = ev.get("input_digests") or []
                outcomes = stats.get("outcomes") or []
                for idx_i, (rid, outcome) in enumerate(zip(ids_list, outcomes, strict=True)):
                    dig = dig_list[idx_i] if idx_i < len(dig_list) else None
                    if outcome in ("ok", "cached"):
                        non_scan_ok_versions.add((str(rid), dig))
                    elif outcome in ("failed", "manual"):
                        non_scan_failed_items.add(str(rid))
            for cp_ev in stats.get("walCheckpoints") or ():
                wal_checkpoints += 1
                if isinstance(cp_ev, dict):
                    wal_checkpoint_ms += float(cp_ev.get("wallMs") or cp_ev.get("elapsedMs") or 0.0)
            if barrier_s > 0:
                iv = (max(0.0, el - barrier_s), el)
                shared_intervals.append(iv)
                shared_local_only_intervals.append(iv)
                if ev.get("kind") != "scan":
                    shared_excl_scan_intervals.append(iv)
        elif kind == "finish":
            finish_ev = ev

        peak_rss_kb = max(peak_rss_kb, int(ev.get("rss_kb") or 0))
        peak_wal_bytes = max(peak_wal_bytes, int(ev.get("wal") or 0))

    complete = open_ev is not None and finish_ev is not None
    w_start = active_start if active_start is not None else 0.0
    w_end = last_non_scan_commit_el if last_non_scan_commit_el is not None else end_el
    if w_end <= w_start:
        w_end = end_el
    good_n = len(non_scan_ok_versions)

    win = _decompose_window(w_start, w_end, max(1, good_n), "whole", gpu_intervals, shared_intervals)
    win_local = _decompose_window(w_start, w_end, max(1, good_n), "local_only", gpu_intervals, shared_local_only_intervals)
    win_excl_scan = _decompose_window(w_start, w_end, max(1, good_n), "excl_scan", gpu_intervals, shared_excl_scan_intervals)

    lane_overlap_s = 0.0
    if "lane_0" in lane_spans and "lane_1" in lane_spans:
        lo = max(lane_spans["lane_0"][0], lane_spans["lane_1"][0])
        hi = min(lane_spans["lane_0"][1], lane_spans["lane_1"][1])
        lane_overlap_s = max(0.0, hi - lo)

    scan_overlap_s = 0.0
    if scans and last_non_scan_commit_el is not None:
        s0 = scans[0]
        lo = max(w_start, s0["start_el"])
        hi = min(last_non_scan_commit_el, s0["end_el"])
        scan_overlap_s = max(0.0, hi - lo)

    resources_summary: dict[str, dict[str, Any]] = {}
    for rname in sorted(set(res_caps) | set(res_peaks)):
        caps = sorted(res_caps.get(rname, ()))
        resources_summary[rname] = dict(
            capacities=caps,
            max_capacity=max(caps) if caps else None,
            peak_active=int(res_peaks.get(rname, 0)),
        )

    cap_violations: list[str] = []
    for rname, limit in NORMAL_SCHEDULER_CAPS.items():
        rinfo = resources_summary.get(rname)
        if not rinfo:
            continue
        obs_cap = rinfo.get("max_capacity")
        obs_peak = rinfo.get("peak_active", 0)
        if (obs_cap is not None and obs_cap > limit) or obs_peak > limit:
            cap_violations.append(f"资源 {rname} 实测上限/峰值({obs_cap}/{obs_peak})超过正常调度器上限 {limit}")

    writer_contended_count = len(writer_contended_waits)
    writer_wait_gt0 = sum(1 for w in writer_waits_non_reentrant if w > 0.0)
    writer_wait_ge_50us = sum(1 for w in writer_waits_non_reentrant if w >= 5e-5)

    return dict(
        path=str(events_path),
        sha256=log_sha,
        lines=lines,
        complete=complete,
        expected_items=(open_ev or {}).get("expected_items"),
        finish_total=(finish_ev or {}).get("total") if finish_ev else None,
        finish_failed=len((finish_ev or {}).get("failed") or ()) if finish_ev else None,
        good=good_n,
        failed_items=len(non_scan_failed_items),
        over_calls=over_calls,
        counts=dict(counts),
        window=win,
        window_local_only=win_local,
        window_excl_scan=win_excl_scan,
        lane_spans={k: [_round6(v[0]), _round6(v[1])] for k, v in sorted(lane_spans.items())},
        lane_overlap_s=_round6(lane_overlap_s),
        backlog_active_count=backlog_active_count,
        scans=scans,
        scan_overlap_s=_round6(scan_overlap_s),
        scan_page_wait_s=_round6(scan_page_wait_s),
        scan_commit_s=_round6(scan_commit_s),
        non_scan_commit_s=_round6(non_scan_commit_s),
        resources=resources_summary,
        observed_peak_blocks=int(res_peaks.get("block", 0)),
        observed_peak_writer=int(writer_peak),
        cap_violations=cap_violations,
        waits=dict(
            writer_non_reentrant=distribution(writer_waits_non_reentrant),
            writer_contended=distribution(writer_contended_waits),
            writer_contended_count=writer_contended_count,
            writer_contended_total_s=_round6(sum(writer_contended_waits)),
            writer_wait_gt0=writer_wait_gt0,
            writer_wait_ge_50us=writer_wait_ge_50us,
            writer_wait_total_s=_round6(sum(writer_waits_non_reentrant)),
            writer_hold_non_reentrant=distribution(writer_holds_non_reentrant),
            block_all=distribution(block_waits_all),
            block_contended=distribution(block_waits_contended),
            block_contended_count=len(block_waits_contended),
            block_bulk=distribution(block_waits_bulk),
            block_fast=distribution(block_waits_fast),
            block_hold=distribution(block_holds),
            slots={k: distribution(v) for k, v in sorted(slot_waits.items())},
            slots_contended={k: distribution(v) for k, v in sorted(slot_contended_waits.items())},
            rate_limits={k: distribution(v) for k, v in sorted(rate_limit_waits.items())},
        ),
        rates=dict(
            peak_per_1s={k: _peak_rate_in_window(v, 1.0) for k, v in sorted(send_timestamps_by_role.items())},
            peak_per_10s={k: _peak_rate_in_window(v, 10.0) for k, v in sorted(send_timestamps_by_role.items())},
        ),
        breakdown=dict(
            grouping_cpu_s=_round6(grouping_cpu_s),
            early_grouping_cpu_s=_round6(early_grouping_cpu_s),
            ledger_commit_s=_round6(ledger_commit_s),
            wal_checkpoints=wal_checkpoints,
            wal_checkpoint_ms=round(wal_checkpoint_ms, 3),
            register_s=_round6(register_s),
            receipt_s=_round6(receipt_s),
            prepared_s=_round6(prepared_s),
            read_s=_round6(read_s),
            sql_queries=sql_queries,
            sql_select_s=_round6(sql_select_s),
            sql_explain_s=_round6(sql_explain_s),
            sql_examined=sql_examined,
            sql_missing_plan_rows=sql_missing_plan_rows,
            simulated_llm_s=_round6(simulated_llm_s),
            simulated_download_s=_round6(simulated_download_s),
            images_prepared=images_prepared,
            slow_images_replayed=slow_images_replayed,
            peak_rss_kb=peak_rss_kb,
            peak_wal_bytes=peak_wal_bytes,
        ),
    )


# ---------------------------------------------------------------------------
# 6. External Supply Evidence Auditor (Never Accepts Bare Booleans or Local Reads)
# ---------------------------------------------------------------------------


def verify_external_evidence(
    evidence_path: Path | None,
    *,
    slow_image_threshold_s: float,
) -> dict[str, Any]:
    """Independently audit optional external CDN / MySQL measurement logs by SHA-256 and raw lines."""
    result: dict[str, Any] = dict(
        provided=evidence_path is not None,
        path=str(evidence_path.resolve()) if evidence_path is not None else None,
        sha256=None,
        image_cdn=dict(verified=False, errors=[], metrics={}),
        mysql_source=dict(verified=False, errors=[], metrics={}),
        rate_limits=dict(verified=False, errors=[], declared={}),
    )
    if evidence_path is None:
        result["image_cdn"]["errors"].append("未提供外部图床双流与慢图实测证据")
        result["mysql_source"]["errors"].append("未提供外部 MySQL 并发源读与全扫证据")
        result["rate_limits"]["errors"].append("未提供外部供给限流窗口实测或配额核验记录")
        return result

    resolved = evidence_path.resolve()
    if not resolved.is_file():
        msg = f"外部证据文件不存在: {resolved}"
        result["image_cdn"]["errors"].append(msg)
        result["mysql_source"]["errors"].append(msg)
        result["rate_limits"]["errors"].append(msg)
        return result

    result["sha256"] = file_sha256(resolved)
    try:
        doc = read_json(resolved)
    except Exception as exc:
        msg = f"外部证据文件 JSON 无效: {exc}"
        result["image_cdn"]["errors"].append(msg)
        result["mysql_source"]["errors"].append(msg)
        return result
    if not isinstance(doc, dict):
        msg = "外部证据顶层须为 JSON 对象"
        result["image_cdn"]["errors"].append(msg)
        result["mysql_source"]["errors"].append(msg)
        return result

    base_dir = resolved.parent

    # A. External image CDN slow-image + dual-stream evidence
    img_sec = doc.get("image_cdn")
    if not isinstance(img_sec, dict):
        result["image_cdn"]["errors"].append("外部证据缺 image_cdn 节")
    else:
        errs = result["image_cdn"]["errors"]
        log_rel = img_sec.get("log_path")
        decl_sha = img_sec.get("log_sha256")
        if not isinstance(log_rel, str) or not log_rel.strip() or not _is_sha256(decl_sha):
            errs.append("image_cdn 缺少有效的原始日志路径或 log_sha256")
        else:
            log_file = (base_dir / log_rel).resolve()
            if not log_file.is_file():
                errs.append(f"image_cdn 原始日志缺失: {log_file}")
            elif file_sha256(log_file) != decl_sha:
                errs.append("image_cdn 原始日志 SHA-256 校验失败（疑似篡改）")
            else:
                lanes_seen: dict[str, list[float]] = {}
                hosts: set[str] = set()
                fetches = 0
                slow_cnt = 0
                max_fetch = 0.0
                dl_intervals: list[tuple[float, float]] = []
                thr = float(img_sec.get("slow_image_threshold_s") or slow_image_threshold_s)
                with log_file.open("r", encoding="utf-8") as f:
                    for raw_line in f:
                        if not raw_line.endswith("\n"):
                            errs.append("image_cdn 原始日志存在截断行")
                            break
                        rec = json.loads(raw_line)
                        host = str(rec.get("host") or "").strip().lower()
                        if host in _LOOPBACK_HOSTS or host.startswith("127.") or host.startswith("file:"):
                            errs.append(f"image_cdn 原始日志包含本机/回环地址 {host!r}，不得冒充外网图床")
                            break
                        hosts.add(host)
                        el_s = rec.get("elapsed_s")
                        if not _is_nonneg_num(el_s) or float(el_s) <= 0:
                            errs.append("image_cdn 原始日志存在无效耗时")
                            break
                        dur = float(el_s)
                        fetches += 1
                        if dur >= thr:
                            slow_cnt += 1
                        if dur > max_fetch:
                            max_fetch = dur
                        lane = str(rec.get("lane") or "")
                        start_t = rec.get("start_m", rec.get("t"))
                        if _is_nonneg_num(start_t):
                            st = float(start_t)
                            en = st + dur
                            dl_intervals.append((st, en))
                            if lane:
                                if lane not in lanes_seen:
                                    lanes_seen[lane] = [st, en]
                                else:
                                    lanes_seen[lane][0] = min(lanes_seen[lane][0], st)
                                    lanes_seen[lane][1] = max(lanes_seen[lane][1], en)
                if fetches <= 0:
                    errs.append("image_cdn 原始日志无有效外网取图记录")
                if slow_cnt <= 0 or max_fetch < thr:
                    errs.append(f"image_cdn 原始日志未覆盖慢图（阈值 {thr}s，实测最大 {max_fetch:.3f}s）")
                overlap_s = 0.0
                if len(lanes_seen) >= 2:
                    spans = list(lanes_seen.values())
                    overlap_s = max(0.0, min(spans[0][1], spans[1][1]) - max(spans[0][0], spans[1][0]))
                if len(lanes_seen) < 2 or overlap_s <= 0:
                    errs.append("image_cdn 原始日志未证明双流并发重叠取图")
                if img_sec.get("total_fetches") is not None and int(img_sec["total_fetches"]) != fetches:
                    errs.append("image_cdn 声明的 total_fetches 与原始日志不符")
                if img_sec.get("slow_image_count") is not None and int(img_sec["slow_image_count"]) != slow_cnt:
                    errs.append("image_cdn 声明的 slow_image_count 与原始日志不符")
                result["image_cdn"]["metrics"] = dict(
                    log_path=str(log_file),
                    log_sha256=decl_sha,
                    hosts=sorted(hosts),
                    total_fetches=fetches,
                    slow_image_threshold_s=thr,
                    slow_image_count=slow_cnt,
                    max_fetch_s=_round6(max_fetch),
                    dual_overlap_s=_round6(overlap_s),
                    union_fetch_s=_round6(union_seconds(dl_intervals)),
                )
                if not errs:
                    result["image_cdn"]["verified"] = True

    # B. External MySQL concurrent scan evidence (optional when --source replay_db was used)
    mysql_sec = doc.get("mysql_source")
    if not isinstance(mysql_sec, dict):
        result["mysql_source"]["errors"].append("外部证据缺 mysql_source 节")
    else:
        errs = result["mysql_source"]["errors"]
        log_rel = mysql_sec.get("log_path")
        decl_sha = mysql_sec.get("log_sha256")
        if not isinstance(log_rel, str) or not log_rel.strip() or not _is_sha256(decl_sha):
            errs.append("mysql_source 缺少有效的原始日志路径或 log_sha256")
        else:
            log_file = (base_dir / log_rel).resolve()
            if not log_file.is_file():
                errs.append(f"mysql_source 原始日志缺失: {log_file}")
            elif file_sha256(log_file) != decl_sha:
                errs.append("mysql_source 原始日志 SHA-256 校验失败（疑似篡改）")
            else:
                examined = 0
                missing_plan = 0
                select_s = 0.0
                sql_cnt = 0
                with log_file.open("r", encoding="utf-8") as f:
                    for raw_line in f:
                        if not raw_line.endswith("\n"):
                            errs.append("mysql_source 原始日志存在截断行")
                            break
                        rec = json.loads(raw_line)
                        if rec.get("event") == "sql":
                            sql_cnt += 1
                            if rec.get("plan"):
                                if rec.get("examined") is None:
                                    missing_plan += 1
                                else:
                                    examined += int(rec["examined"])
                            select_s += float(rec.get("select_s") or 0.0)
                solo_s = mysql_sec.get("solo_scan_s")
                conc_s = mysql_sec.get("concurrent_scan_s")
                handover_s = mysql_sec.get("handover_overhead_s", 0.0)
                if sql_cnt <= 0 or examined <= 0 or missing_plan > 0 or select_s <= 0:
                    errs.append("mysql_source 原始日志缺少有效的 MySQL PK 实查行数或 EXPLAIN ANALYZE 耗时")
                if not (_is_nonneg_num(solo_s) and float(solo_s) > 0 and _is_nonneg_num(conc_s) and float(conc_s) > 0):
                    errs.append("mysql_source 缺少有效的单扫与并发扫实测耗时")
                if not _is_nonneg_num(handover_s):
                    errs.append("mysql_source handover_overhead_s 无效")
                if mysql_sec.get("read_only_verified") is not True:
                    errs.append("mysql_source 未确认只读会话校验")
                result["mysql_source"]["metrics"] = dict(
                    log_path=str(log_file),
                    log_sha256=decl_sha,
                    sql_queries=sql_cnt,
                    examined_rows=examined,
                    missing_plan_rows=missing_plan,
                    select_s=_round6(select_s),
                    solo_scan_s=_round6(float(solo_s)) if _is_nonneg_num(solo_s) else None,
                    concurrent_scan_s=_round6(float(conc_s)) if _is_nonneg_num(conc_s) else None,
                    handover_overhead_s=_round6(float(handover_s)) if _is_nonneg_num(handover_s) else None,
                )
                if not errs:
                    result["mysql_source"]["verified"] = True

    # C. External rate limits declaration
    rl_sec = doc.get("rate_limits")
    if isinstance(rl_sec, dict) and isinstance(rl_sec.get("basis"), str) and rl_sec["basis"].strip():
        result["rate_limits"]["verified"] = True
        result["rate_limits"]["declared"] = rl_sec
    else:
        result["rate_limits"]["errors"].append("外部证据缺少限流核验依据 rate_limits.basis")

    return result


# ---------------------------------------------------------------------------
# 7. Assemble Report from Analyzed Raw Runs (Shared by Measurement & Recompute)
# ---------------------------------------------------------------------------


def assemble_contention_report(
    *,
    command: list[str],
    parameters: dict[str, Any],
    source_recording: dict[str, Any],
    lanes: dict[str, Any],
    run_s0: dict[str, Any],
    run_s1: dict[str, Any],
    run_dual: dict[str, Any],
    run_scan_solo: dict[str, Any],
    external_audit: dict[str, Any],
    synthetic: bool,
    raw_dir: Path,
) -> dict[str, Any]:
    """Compute all bill_m4.py shared_contention fields, provenance and gaps strictly from raw runs."""
    source_mode = str(parameters["source_mode"])
    driver_mode = str(parameters["driver_mode"])
    time_scale = float(parameters["time_scale"])
    planned_total = int(lanes["planned_total_items"])
    planned_per_lane = int(lanes["planned_per_lane"])

    integrity_errors: list[str] = []
    evidence_gaps: list[str] = []

    if synthetic:
        evidence_gaps.append("当前为合成模式（--synthetic），仅用于本地烟测与回归，禁止当作正式实测证据")

    for label, run in (
        ("single_lane_0", run_s0),
        ("single_lane_1", run_s1),
        ("dual", run_dual),
        ("scan_solo", run_scan_solo),
    ):
        if not run["complete"]:
            integrity_errors.append(f"{label} 原始事件流不完整（缺少 open 或 finish）")
        if run["over_calls"] > 0:
            integrity_errors.append(f"{label} 存在 {run['over_calls']} 次逐尝试调用越限")
        for v in run["cap_violations"]:
            integrity_errors.append(f"{label}: {v}")

    g0 = int(run_s0["good"])
    g1 = int(run_s1["good"])
    g_dual = int(run_dual["good"])
    if g0 <= 0 or g1 <= 0 or g_dual <= 0:
        integrity_errors.append(f"有效成功样本不足（single_0={g0}, single_1={g1}, dual={g_dual}）")
    if g_dual != g0 + g1:
        integrity_errors.append(
            f"单双流有效样本分母不一致（single_0={g0} + single_1={g1} != dual={g_dual}）"
        )
    if (run_s0["finish_total"] or 0) != planned_per_lane or (run_s1["finish_total"] or 0) != planned_per_lane:
        integrity_errors.append(
            f"单流落库总数与计划分路不符（single_0={run_s0['finish_total']}, single_1={run_s1['finish_total']}, planned={planned_per_lane}）"
        )
    if (run_dual["finish_total"] or 0) != planned_total:
        integrity_errors.append(
            f"双流落库总数与计划样本量不符（dual={run_dual['finish_total']}, planned={planned_total}）"
        )

    # Exact denominator alignment with bill_m4.py:
    #   single_stream_shared_s = (S_0 + S_1) / 2  =>  2 * single_stream_shared_s == S_0 + S_1
    #   dual_stream_shared_s   = S_dual           =>  shared_uplift = max(1.0, S_dual / (S_0 + S_1))
    #   sample_items           = g_dual (= g0 + g1) => dual_shared_per_item = S_dual / sample_items
    s0_shared = float(run_s0["window"]["u_shared"])
    s1_shared = float(run_s1["window"]["u_shared"])
    dual_shared = float(run_dual["window"]["u_shared"])
    single_sum_shared = s0_shared + s1_shared
    single_stream_shared_s = _round6(single_sum_shared / 2.0)
    dual_stream_shared_s = _round6(dual_shared)

    # Fold verified external image CDN contention overhead conservatively if it exceeds local replay.
    ext_img_union = (external_audit.get("image_cdn", {}).get("metrics") or {}).get("union_fetch_s")
    if external_audit["image_cdn"]["verified"] and _is_nonneg_num(ext_img_union):
        sim_dl_dual = float(run_dual["breakdown"]["simulated_download_s"])
        if float(ext_img_union) > sim_dl_dual:
            dual_stream_shared_s = _round6(dual_stream_shared_s + (float(ext_img_union) - sim_dl_dual))

    shared_uplift = (
        max(1.0, dual_stream_shared_s / (2.0 * single_stream_shared_s))
        if single_stream_shared_s > 0
        else 1.0
    )
    dual_shared_per_item = (dual_stream_shared_s / g_dual) if g_dual > 0 else None

    # Scan contention factor & handover overhead from raw logs (or verified external MySQL evidence).
    dual_scans = run_dual.get("scans") or []
    solo_scans = run_scan_solo.get("scans") or []
    scan_dual_s = float(dual_scans[0]["elapsed_s"]) if dual_scans else None
    scan_solo_s = float(solo_scans[0]["elapsed_s"]) if solo_scans else None
    local_scan_factor = (
        max(1.0, scan_dual_s / scan_solo_s)
        if (scan_dual_s is not None and scan_solo_s is not None and scan_solo_s > 0)
        else 1.0
    )
    local_handover_overhead_s = max(
        0.0, float(run_dual["scan_commit_s"]) - float(run_scan_solo["scan_commit_s"])
    )

    scan_contention_factor = local_scan_factor
    scan_handover_overhead_s = local_handover_overhead_s
    if source_mode != "mysql" and external_audit["mysql_source"]["verified"]:
        mm = external_audit["mysql_source"]["metrics"]
        ext_factor = max(1.0, float(mm["concurrent_scan_s"]) / float(mm["solo_scan_s"]))
        scan_contention_factor = max(scan_contention_factor, ext_factor)
        scan_handover_overhead_s = max(scan_handover_overhead_s, float(mm["handover_overhead_s"] or 0.0))

    scan_contention_factor = _round6(scan_contention_factor)
    scan_handover_overhead_s = _round6(scan_handover_overhead_s)

    observed_peak_blocks = int(run_dual["observed_peak_blocks"])
    observed_peak_writer = int(run_dual["observed_peak_writer"])

    # ---- Honest local coverage checks (NEVER hardcoded True!) ----
    caps_ok = not integrity_errors and 1 <= observed_peak_blocks <= 4 and observed_peak_writer == 1

    # 1. Local burst coverage: real lane overlap + full global 4-block saturation + burst queueing.
    dual_wall = float(run_dual["window"]["wall"])
    lane_overlap_s = float(run_dual["lane_overlap_s"])
    block_wait_events = int(run_dual["waits"]["block_all"].get("n") or 0)
    block_contended_count = int(run_dual["waits"].get("block_contended_count") or 0)
    page_contended_count = int(((run_dual["waits"].get("slots_contended") or {}).get("page") or {}).get("n") or 0)
    queue_pressure_count = block_contended_count + page_contended_count
    local_burst_ok = (
        caps_ok
        and lane_overlap_s > 0.0
        and run_dual["counts"].get("inbox", 0) > 0
        and observed_peak_blocks == 4
        and queue_pressure_count > 0
    )
    local_burst_gaps: list[str] = []
    if not caps_ok:
        local_burst_gaps.append("存在完整性或调度上限越界")
    if lane_overlap_s <= 0.0:
        local_burst_gaps.append("双流未产生实际时间重叠（lane_overlap_s == 0）")
    if observed_peak_blocks < 4:
        local_burst_gaps.append(
            f"样本或并发不足以打满全局 4 块池（observed_peak_blocks={observed_peak_blocks} < 4）"
        )
    if queue_pressure_count <= 0:
        local_burst_gaps.append("双流未观测到全局 4 块/页槽排队竞争（block/page contended == 0）")

    # 2. Local SQLite writer lock-wait coverage: single writer == 1 AND genuine OS lock contention observed!
    writer_contended_count = int(run_dual["waits"]["writer_contended_count"])
    writer_contended_max = float(run_dual["waits"]["writer_contended"].get("max") or 0.0)
    local_lock_wait_ok = (
        caps_ok and observed_peak_writer == 1 and writer_contended_count > 0 and writer_contended_max > 0.0
    )
    local_lock_wait_gaps: list[str] = []
    if observed_peak_writer != 1:
        local_lock_wait_gaps.append(f"SQLite 单写约束未满足（observed_peak_writer={observed_peak_writer}）")
    if writer_contended_count <= 0 or writer_contended_max <= 0.0:
        local_lock_wait_gaps.append("双流原始事件中未观测到真实跨线程 SQLite 写锁争用（contended == 0）")

    # 3. Local slow-image slot replay coverage (strictly distinct from external CDN measurement!).
    slow_images_replayed = int(run_dual["breakdown"]["slow_images_replayed"])
    images_prepared = int(run_dual["breakdown"]["images_prepared"])
    local_slow_image_ok = (
        caps_ok
        and driver_mode == "timed_replay"
        and abs(time_scale - 1.0) < 1e-9
        and images_prepared > 0
        and slow_images_replayed > 0
    )
    local_slow_image_gaps: list[str] = []
    if driver_mode != "timed_replay":
        local_slow_image_gaps.append(f"当前驱动为 {driver_mode}，未按实录耗时重放慢图占槽")
    elif abs(time_scale - 1.0) >= 1e-9:
        local_slow_image_gaps.append(f"时延缩放 time_scale={time_scale} != 1.0，不得作正式慢图占槽证据")
    if images_prepared <= 0:
        local_slow_image_gaps.append("双流样本中无实际取图/预处理事件")
    if slow_images_replayed <= 0:
        local_slow_image_gaps.append(
            f"所选实录样本中无达到慢图阈值（{parameters['slow_image_threshold_s']}s）的慢图记录"
        )

    # 4. Local scan + incremental insert preemption coverage (distinct from real MySQL scan!).
    scan_overlap_s = float(run_dual["scan_overlap_s"])
    local_scan_insert_ok = (
        caps_ok
        and run_dual["backlog_active_count"] > 0
        and bool(dual_scans)
        and bool(solo_scans)
        and scan_overlap_s > 0.0
        and len(run_dual["waits"]["block_fast"].get("n") and [1] or []) > 0
        and len(run_dual["waits"]["block_bulk"].get("n") and [1] or []) > 0
    )
    local_scan_insert_gaps: list[str] = []
    if run_dual["backlog_active_count"] <= 0:
        local_scan_insert_gaps.append("增量插队时存量回填未处于活动状态（backlog_active == 0）")
    if not dual_scans or not solo_scans:
        local_scan_insert_gaps.append("缺少并发核漏或单扫基线事件")
    elif scan_overlap_s <= 0.0:
        local_scan_insert_gaps.append("并发核漏未与双流处理产生实际时间重叠（scan_overlap_s == 0）")

    # ---- External supply verification (NEVER faked with local file reads!) ----
    live_mysql_scan_ok = (
        source_mode == "mysql"
        and not synthetic
        and run_dual["breakdown"]["sql_queries"] > 0
        and run_dual["breakdown"]["sql_examined"] > 0
        and run_dual["breakdown"]["sql_missing_plan_rows"] == 0
        and run_dual["breakdown"]["sql_select_s"] > 0.0
        and run_scan_solo["breakdown"]["sql_examined"] > 0
        and run_scan_solo["breakdown"]["sql_missing_plan_rows"] == 0
    )
    external_mysql_ok = live_mysql_scan_ok or (not synthetic and external_audit["mysql_source"]["verified"])
    external_image_cdn_ok = not synthetic and external_audit["image_cdn"]["verified"]
    external_rate_limits_ok = not synthetic and external_audit["rate_limits"]["verified"]

    # ---- Top-level bill_m4.py booleans (strict truthfulness!) ----
    if driver_mode == "timed_replay" and abs(time_scale - 1.0) >= 1e-9:
        evidence_gaps.append(f"模型/取图时延缩放 time_scale={time_scale} != 1.0，不得作正式时序证据")

    covers_burst = bool(local_burst_ok and (driver_mode == "offline_replay" or abs(time_scale - 1.0) < 1e-9))
    covers_lock_wait = bool(local_lock_wait_ok)
    covers_slow_image = bool(local_slow_image_ok and external_image_cdn_ok)
    covers_scan_and_insert = bool(local_scan_insert_ok and external_mysql_ok)

    if not covers_burst:
        evidence_gaps.extend(local_burst_gaps or ["双流突发竞争覆盖不全"])
    if not covers_lock_wait:
        evidence_gaps.extend(local_lock_wait_gaps or ["SQLite 单写锁等待覆盖不全"])
    if not covers_slow_image:
        if not local_slow_image_ok:
            evidence_gaps.extend(local_slow_image_gaps)
        if not external_image_cdn_ok:
            evidence_gaps.append(
                "外部图床慢图与双流网络并发尚未实测（本机回放仅读 events.db 本地块，严禁冒充外网取图；须按方案 §11.3 另核外网取图记录）"
            )
    if not covers_scan_and_insert:
        if not local_scan_insert_ok:
            evidence_gaps.extend(local_scan_insert_gaps)
        if not external_mysql_ok:
            if source_mode == "mysql":
                evidence_gaps.append(
                    "外部 MySQL 并发源读或单扫基线缺少完整 SQL 执行计划与检查行数记录（sql_queries / sql_examined / sql_missing_plan_rows 校验未过）"
                )
            else:
                evidence_gaps.append(
                    "外部 MySQL 并发源读与全扫竞争尚未实测（当前源模式为 replay_db 本机 SQLite，严禁冒充 MySQL；须在 india 以 --source mysql 或附经核验的 MySQL 原始日志补测）"
                )
    if not external_rate_limits_ok:
        evidence_gaps.append("外部供给限流窗口尚未附独立核验依据（须按方案 §11.3 核对图床/源库/端点限额记录）")
    if driver_mode == "offline_replay":
        evidence_gaps.append("当前使用 offline_replay 零模型延迟压测（仅测极限本机 CPU/SQLite 竞争，未重放实录模型时序）")

    evidence_gaps = list(dict.fromkeys([*integrity_errors, *evidence_gaps]))

    mode_prefix = "synthetic_" if synthetic else ""
    mode_str = f"{mode_prefix}dual_stream_{driver_mode}"

    raw_logs = {}
    for key, run in (
        ("single_lane_0", run_s0),
        ("single_lane_1", run_s1),
        ("dual", run_dual),
        ("scan_solo", run_scan_solo),
    ):
        p = Path(run["path"])
        try:
            rel = str(p.relative_to(raw_dir.parent))
        except ValueError:
            rel = str(p)
        raw_logs[key] = dict(path=rel, abs_path=str(p), sha256=run["sha256"], lines=run["lines"])
    raw_logs_manifest_sha256 = _manifest_digest(
        {k: dict(sha256=v["sha256"], lines=v["lines"]) for k, v in sorted(raw_logs.items())}
    )

    formal_eligible = (
        not synthetic
        and not integrity_errors
        and caps_ok
        and covers_burst
        and covers_slow_image
        and covers_lock_wait
        and covers_scan_and_insert
        and (driver_mode == "timed_replay" and abs(time_scale - 1.0) < 1e-9)
    )

    cost_provenance = dict(
        from_recording=[
            "商品冻结输入快照与有效绑定（来自已验签 v2 events.db input_snapshots）",
            "R/T/V 模型的真实请求/响应内容与严格解析结果（来自 v2 events.db record_events）",
            *(
                ["R/T/V 模型服务时延与原图下载耗时分布（来自已验签 events.jsonl send/response 时钟）"]
                if driver_mode == "timed_replay"
                else []
            ),
        ],
        measured_locally=[
            "正式 ProductIntelService / Scheduler / Resources 调度开销与事件循环交错",
            "全局 4 块池（BlockSlots）、增量 3:1 插队抢占、块等待与块持有时长",
            "单一 SQLite 工作库写入锁（store._lock，writer_slots==1）等待与持有时长",
            "步骤票据登记/回执（v4_attempts.register/finish）、前置与最终归组 CPU、差集账本提交与 WAL 检查点",
            "本地 Pillow 图像解码、清晰度复核与送模图校验（acquire_and_prepare_image 回放路径）",
            "并发核漏（Scheduler._scan）在本地 SQLite 层的块竞争与差异交接（handoff）提交开销",
            *(["真实只读 MySQL 源读与 PK 扫描竞争（LimitedSource + EXPLAIN ANALYZE）"] if live_mysql_scan_ok else []),
        ],
        pending_external_measurement=[
            *(
                []
                if external_image_cdn_ok
                else ["外部图床真实双流并发下载、带宽竞争、慢图长尾与 CDN 限流/429/503（须独立外网取图记录核验）"]
            ),
            *(
                []
                if external_mysql_ok
                else ["india 真实只读 MySQL product_hub.emitted_records 双流并发回填源读 + 全表 PK 扫描竞争与 EXPLAIN ANALYZE 行数/耗时"]
            ),
            *(
                []
                if external_rate_limits_ok
                else ["外部图床、源库与模型端点的真实限流配额与补额周期核验"]
            ),
            "物理双组（2×A100 + 2×L4）独立端点隔离拓扑与 M5 正式回填前真实跨物理卡换卡空窗",
        ],
    )

    report_obj: dict[str, Any] = {
        # ---- Exact top-level fields aligned with bill_m4.py & bill.py _contention_report_error ----
        "mode": mode_str,
        "sample_items": g_dual,
        "single_stream_shared_s": single_stream_shared_s,
        "dual_stream_shared_s": dual_stream_shared_s,
        "scan_contention_factor": scan_contention_factor,
        "scan_handover_overhead_s": scan_handover_overhead_s,
        "observed_peak_blocks": observed_peak_blocks,
        "observed_peak_writer": observed_peak_writer,
        "covers_burst": covers_burst,
        "covers_slow_image": covers_slow_image,
        "covers_lock_wait": covers_lock_wait,
        "covers_scan_and_insert": covers_scan_and_insert,
        # ---- Structured audit, provenance, raw logs & recompute metadata ----
        "schema_version": SCHEMA_VERSION,
        "execution_mode": "synthetic" if synthetic else "formal",
        "synthetic": synthetic,
        "formal_eligible": formal_eligible,
        "command": command,
        "parameters": parameters,
        "source_recording": source_recording,
        "lanes": lanes,
        "raw_logs": raw_logs,
        "raw_logs_manifest_sha256": raw_logs_manifest_sha256,
        "denominator_alignment": dict(
            formula_shared_uplift="max(1.0, dual_stream_shared_s / (2.0 * single_stream_shared_s))",
            formula_dual_shared_per_item="dual_stream_shared_s / sample_items",
            single_lane_0_good=g0,
            single_lane_1_good=g1,
            dual_good=g_dual,
            single_sum_equals_dual=(g0 + g1 == g_dual),
            single_lane_0_shared_s=_round6(s0_shared),
            single_lane_1_shared_s=_round6(s1_shared),
            single_sum_shared_s=_round6(single_sum_shared),
            shared_uplift=_round6(shared_uplift),
            dual_shared_per_item=_round6(dual_shared_per_item) if dual_shared_per_item is not None else None,
        ),
        "timings": dict(
            single_lane_0_wall_s=_round6(float(run_s0["window"]["wall"])),
            single_lane_1_wall_s=_round6(float(run_s1["window"]["wall"])),
            dual_wall_s=_round6(dual_wall),
            dual_local_only_shared_s=_round6(float(run_dual["window_local_only"]["u_shared"])),
            dual_excl_scan_shared_s=_round6(float(run_dual["window_excl_scan"]["u_shared"])),
            single_lane_0_local_only_shared_s=_round6(float(run_s0["window_local_only"]["u_shared"])),
            single_lane_1_local_only_shared_s=_round6(float(run_s1["window_local_only"]["u_shared"])),
            lane_overlap_s=_round6(lane_overlap_s),
            lane_overlap_ratio=_round6(lane_overlap_s / dual_wall) if dual_wall > 0 else 0.0,
            scan_solo_s=_round6(scan_solo_s) if scan_solo_s is not None else None,
            scan_concurrent_s=_round6(scan_dual_s) if scan_dual_s is not None else None,
            scan_page_wait_s=run_dual["scan_page_wait_s"],
            scan_active_exec_s=(
                _round6(max(0.0, scan_dual_s - float(run_dual["scan_page_wait_s"])))
                if scan_dual_s is not None
                else None
            ),
            scan_overlap_s=_round6(scan_overlap_s),
            scan_solo_commit_s=run_scan_solo["scan_commit_s"],
            scan_concurrent_commit_s=run_dual["scan_commit_s"],
            local_scan_contention_factor=_round6(local_scan_factor),
            local_scan_handover_overhead_s=_round6(local_handover_overhead_s),
            dual_waits=run_dual["waits"],
            single_lane_0_waits=run_s0["waits"],
            single_lane_1_waits=run_s1["waits"],
            dual_breakdown=run_dual["breakdown"],
            single_lane_0_breakdown=run_s0["breakdown"],
            single_lane_1_breakdown=run_s1["breakdown"],
        ),
        "concurrency": dict(
            normal_scheduler_caps=NORMAL_SCHEDULER_CAPS,
            caps_ok=caps_ok,
            integrity_errors=integrity_errors,
            single_lane_0_resources=run_s0["resources"],
            single_lane_1_resources=run_s1["resources"],
            dual_resources=run_dual["resources"],
            scan_solo_resources=run_scan_solo["resources"],
            dual_rates=run_dual["rates"],
        ),
        "coverage": dict(
            local_observed=dict(
                burst=dict(
                    ok=local_burst_ok,
                    gaps=local_burst_gaps,
                    lane_overlap_s=_round6(lane_overlap_s),
                    peak_blocks=observed_peak_blocks,
                    block_wait_events=block_wait_events,
                    block_contended_count=block_contended_count,
                    page_contended_count=page_contended_count,
                ),
                lock_wait=dict(
                    ok=local_lock_wait_ok,
                    gaps=local_lock_wait_gaps,
                    peak_writer=observed_peak_writer,
                    writer_contended_count=writer_contended_count,
                    max_contended_wait_s=_round6(writer_contended_max),
                ),
                slow_image_replay=dict(ok=local_slow_image_ok, gaps=local_slow_image_gaps, images_prepared=images_prepared, slow_images_replayed=slow_images_replayed),
                scan_and_insert_local=dict(ok=local_scan_insert_ok, gaps=local_scan_insert_gaps, backlog_active_count=run_dual["backlog_active_count"], scan_overlap_s=_round6(scan_overlap_s)),
            ),
            external_verified=dict(
                live_mysql_scan_ok=live_mysql_scan_ok,
                image_cdn_slow_image=external_image_cdn_ok,
                mysql_concurrent_scan=external_mysql_ok,
                rate_limits=external_rate_limits_ok,
                audit=external_audit,
            ),
        ),
        "cost_provenance": cost_provenance,
        "evidence_gaps": evidence_gaps,
        "runs": dict(
            single_lane_0=run_s0,
            single_lane_1=run_s1,
            dual=run_dual,
            scan_solo=run_scan_solo,
        ),
    }
    report_obj["calendar_claim_template"] = {k: report_obj[k] for k in BILL_CLAIM_KEYS}
    return report_obj


# ---------------------------------------------------------------------------
# 8. Pure Offline Recompute & Tamper/Integrity Verification
# ---------------------------------------------------------------------------


def recompute_contention_report(report_path: Path) -> dict[str, Any]:
    """Recompute and verify an existing shared-contention.json completely offline (network blocked)."""
    resolved = report_path.resolve()
    errors: list[str] = []
    if not resolved.is_file():
        return dict(ok=False, errors=[f"报告文件不存在: {resolved}"])

    with (
        patch("socket.socket.connect", side_effect=AssertionError("live socket blocked during recompute")),
        patch.object(httpx.AsyncClient, "send", side_effect=AssertionError("live HTTP blocked during recompute")),
    ):
        actual_sha = file_sha256(resolved)
        sha_sidecar = resolved.with_suffix(".sha256")
        if sha_sidecar.is_file():
            declared_sidecar = sha_sidecar.read_text(encoding="utf-8").strip().split()[0]
            if declared_sidecar != actual_sha:
                errors.append(f"shared-contention.sha256 摘要不符: sidecar={declared_sidecar}, actual={actual_sha}")

        try:
            doc = read_json(resolved)
        except Exception as exc:
            return dict(ok=False, sha256=actual_sha, errors=[f"报告 JSON 格式无效: {exc}"])
        if not isinstance(doc, dict):
            return dict(ok=False, sha256=actual_sha, errors=["报告顶层必须为 JSON 对象"])

        raw_logs = doc.get("raw_logs")
        if not isinstance(raw_logs, dict):
            return dict(ok=False, sha256=actual_sha, errors=["报告缺少 raw_logs 原始日志索引"])

        expected_manifest_input: dict[str, dict[str, Any]] = {}
        analyzed: dict[str, dict[str, Any]] = {}
        for key in ("single_lane_0", "single_lane_1", "dual", "scan_solo"):
            meta = raw_logs.get(key)
            if not isinstance(meta, dict):
                errors.append(f"缺少原始日志项 {key}")
                continue
            rel_path = meta.get("path")
            abs_path = meta.get("abs_path")
            decl_sha = meta.get("sha256")
            decl_lines = meta.get("lines")
            cand = (resolved.parent / rel_path) if isinstance(rel_path, str) else None
            if cand is None or not cand.is_file():
                cand = Path(abs_path) if isinstance(abs_path, str) else None
            if cand is None or not cand.is_file():
                errors.append(f"原始日志文件缺失: {key}")
                continue
            real_sha = file_sha256(cand)
            real_lines = _count_lines(cand)
            if not _is_sha256(decl_sha) or real_sha != decl_sha:
                errors.append(f"原始日志 {key} SHA-256 不符（疑似篡改）: declared={decl_sha}, actual={real_sha}")
                continue
            if decl_lines != real_lines:
                errors.append(f"原始日志 {key} 行数不符: declared={decl_lines}, actual={real_lines}")
                continue
            expected_manifest_input[key] = dict(sha256=real_sha, lines=real_lines)
            try:
                analyzed[key] = analyze_run_events(cand)
            except Exception as exc:
                errors.append(f"原始日志 {key} 解析失败: {exc}")

        if len(expected_manifest_input) == 4:
            if _manifest_digest(expected_manifest_input) != doc.get("raw_logs_manifest_sha256"):
                errors.append("raw_logs_manifest_sha256 校验失败")

        if len(analyzed) != 4:
            return dict(ok=False, sha256=actual_sha, errors=errors)

        params = doc.get("parameters") or {}
        lanes = doc.get("lanes") or {}
        ext_path_str = ((doc.get("coverage") or {}).get("external_verified") or {}).get("audit", {}).get("path")
        ext_path = Path(ext_path_str) if isinstance(ext_path_str, str) and ext_path_str else None
        external_audit = verify_external_evidence(
            ext_path,
            slow_image_threshold_s=float(params.get("slow_image_threshold_s", DEFAULT_SLOW_IMAGE_THRESHOLD_S)),
        )

        # Reconstruct raw_dir from dual log path.
        dual_log_path = Path(analyzed["dual"]["path"])
        raw_dir = dual_log_path.parent.parent
        recomputed = assemble_contention_report(
            command=list(doc.get("command") or []),
            parameters=params,
            source_recording=doc.get("source_recording") or {},
            lanes=lanes,
            run_s0=analyzed["single_lane_0"],
            run_s1=analyzed["single_lane_1"],
            run_dual=analyzed["dual"],
            run_scan_solo=analyzed["scan_solo"],
            external_audit=external_audit,
            synthetic=bool(doc.get("synthetic")),
            raw_dir=raw_dir,
        )

        # Check every bill claim field for exact agreement (catches fabricated booleans or altered numbers!).
        mismatches: list[str] = []
        for k in BILL_CLAIM_KEYS:
            if k not in doc:
                mismatches.append(f"报告缺少字段 {k}")
                continue
            got = doc[k]
            exp = recomputed[k]
            if isinstance(got, bool) != isinstance(exp, bool):
                mismatches.append(f"字段 {k} 类型不符: report={got!r}, recomputed={exp!r}")
            elif isinstance(exp, float):
                if not _is_nonneg_num(got) or abs(float(got) - exp) > 1e-6:
                    mismatches.append(f"字段 {k} 复算不符: report={got!r}, recomputed={exp!r}")
            elif got != exp:
                mismatches.append(f"字段 {k} 复算不符: report={got!r}, recomputed={exp!r}")
        errors.extend(mismatches)

        # Reject cap/integrity errors even if the report itself recorded them consistently.
        integrity_errs = recomputed["concurrency"]["integrity_errors"]
        if integrity_errs:
            errors.extend(integrity_errs)

        # Reject synthetic report claiming formal_eligible=True.
        if doc.get("synthetic") and doc.get("formal_eligible"):
            errors.append("合成模式报告非法声明 formal_eligible=True")
        if doc.get("formal_eligible") != recomputed["formal_eligible"]:
            errors.append(
                f"formal_eligible 复算不符: report={doc.get('formal_eligible')!r}, recomputed={recomputed['formal_eligible']!r}"
            )

        return dict(
            ok=not errors,
            sha256=actual_sha,
            errors=errors,
            synthetic=bool(recomputed["synthetic"]),
            formal_eligible=bool(recomputed["formal_eligible"]),
            evidence_gaps=recomputed["evidence_gaps"],
            recomputed_claim={k: recomputed[k] for k in BILL_CLAIM_KEYS},
        )


# ---------------------------------------------------------------------------
# 9. Top-Level Runner & CLI Entrypoint
# ---------------------------------------------------------------------------


def _parse_rate_limits(raw_list: list[str]) -> dict[str, tuple[int, float]]:
    out: dict[str, tuple[int, float]] = {}
    for entry in raw_list:
        if "=" not in entry or "/" not in entry:
            raise ValueError(f"Invalid --rate-limit {entry!r}; expected NAME=LIMIT/PERIOD_S (e.g. image_fetch=30/1.0)")
        name, spec = entry.split("=", 1)
        lim_s, per_s = spec.split("/", 1)
        lim = int(lim_s)
        per = float(per_s)
        if lim <= 0 or not math.isfinite(per) or per <= 0:
            raise ValueError(f"Invalid rate limit values in {entry!r}")
        out[name.strip()] = (lim, per)
    return out


def run_contention(
    *,
    work_dir: Path,
    output: Path,
    segment: str = "stock",
    profile_json: Path | None = None,
    m2_release: Path | None = None,
    allowed_ids_path: Path = ALLOWED_PATH,
    sample_items: int | None = None,
    driver_mode: str = "timed_replay",
    source_mode: str = "replay_db",
    time_scale: float = 1.0,
    concurrency: int | None = None,
    burst_chunk_size: int = DEFAULT_BURST_CHUNK_SIZE,
    slow_image_threshold_s: float = DEFAULT_SLOW_IMAGE_THRESHOLD_S,
    rate_limits: dict[str, tuple[int, float]] | None = None,
    external_evidence: Path | None = None,
    raw_dir: Path | None = None,
    synthetic: bool = False,
    run_concurrent_scan: bool = True,
    command: list[str] | None = None,
) -> tuple[dict[str, Any], str]:
    """Execute full single-stream controls + dual-stream shared contention measurement."""
    if driver_mode not in ("timed_replay", "offline_replay"):
        raise ValueError(f"Unsupported --driver {driver_mode!r}; choose 'timed_replay' or 'offline_replay'")
    if source_mode not in ("replay_db", "mysql"):
        raise ValueError(f"Unsupported --source {source_mode!r}; choose 'replay_db' or 'mysql'")
    if not _is_nonneg_num(time_scale) or (driver_mode == "timed_replay" and time_scale <= 0):
        raise ValueError("--time-scale must be positive for timed_replay")
    if burst_chunk_size < 1 or burst_chunk_size > 256:
        raise ValueError("--burst-chunk-size must be in 1..256")
    if not _is_nonneg_num(slow_image_threshold_s) or slow_image_threshold_s <= 0:
        raise ValueError("--slow-image-threshold must be > 0")

    # Step 1: Strictly verify ALL frozen recording inputs BEFORE reading any records!
    verified = verify_recording_inputs(
        work_dir=work_dir,
        segment=segment,
        profile_json=profile_json,
        m2_release=m2_release,
        allowed_ids_path=allowed_ids_path,
        synthetic=synthetic,
        source_mode=source_mode,
        slow_image_threshold_s=slow_image_threshold_s,
    )

    # Step 2: Deterministic equal-workload disjoint lane split.
    lane_0, lane_1, k_by_ds, lanes_manifest = split_equal_lanes(verified, requested_sample_items=sample_items)
    eff_concurrency = int(concurrency if concurrency is not None else verified.default_concurrency)
    if not 1 <= eff_concurrency <= 64:
        raise ValueError("--concurrency must be between 1 and 64")
    rl_map = dict(rate_limits or {})

    output_path = output.resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    resolved_raw_dir = (raw_dir or (output_path.parent / f"{output_path.stem}-raw")).resolve()
    if resolved_raw_dir.exists() and any(resolved_raw_dir.iterdir()):
        raise ValueError(f"Raw log directory already exists and is non-empty (use a fresh directory): {resolved_raw_dir}")
    resolved_raw_dir.mkdir(parents=True, exist_ok=True)

    # Step 3: Execute real-scheduler runs under strict network guards.
    async def _run_all():
        await _execute_single_run(
            run_name="single_lane_0",
            lane_kind="backfill",
            run_dir=resolved_raw_dir / "single-lane-0",
            verified=verified,
            records=lane_0,
            k_by_ds=k_by_ds,
            source_mode=source_mode,
            driver_mode=driver_mode,
            time_scale=time_scale,
            concurrency=eff_concurrency,
            burst_chunk_size=burst_chunk_size,
            rate_limits=rl_map,
        )
        await _execute_single_run(
            run_name="single_lane_1",
            lane_kind="incremental",
            run_dir=resolved_raw_dir / "single-lane-1",
            verified=verified,
            records=lane_1,
            k_by_ds=k_by_ds,
            source_mode=source_mode,
            driver_mode=driver_mode,
            time_scale=time_scale,
            concurrency=eff_concurrency,
            burst_chunk_size=burst_chunk_size,
            rate_limits=rl_map,
        )
        await _execute_dual_and_scan_solo(
            dual_dir=resolved_raw_dir / "dual",
            scan_solo_dir=resolved_raw_dir / "scan-solo",
            verified=verified,
            lane_0=lane_0,
            lane_1=lane_1,
            k_by_ds=k_by_ds,
            source_mode=source_mode,
            driver_mode=driver_mode,
            time_scale=time_scale,
            concurrency=eff_concurrency,
            burst_chunk_size=burst_chunk_size,
            rate_limits=rl_map,
            run_concurrent_scan=run_concurrent_scan,
        )

    with ExitStack() as net_guard:
        net_guard.enter_context(
            patch.object(httpx.AsyncClient, "send", side_effect=AssertionError("live HTTP blocked during contention measurement"))
        )
        if source_mode == "replay_db":
            net_guard.enter_context(
                patch("socket.socket.connect", side_effect=AssertionError("live socket blocked during offline contention measurement"))
            )
        asyncio.run(_run_all())

    # Step 4: Independently analyze the 4 raw event logs from disk (same path as --recompute).
    run_s0 = analyze_run_events(resolved_raw_dir / "single-lane-0" / "events.jsonl")
    run_s1 = analyze_run_events(resolved_raw_dir / "single-lane-1" / "events.jsonl")
    run_dual = analyze_run_events(resolved_raw_dir / "dual" / "events.jsonl")
    run_scan_solo = analyze_run_events(resolved_raw_dir / "scan-solo" / "events.jsonl")

    # Step 5: Audit optional external supply evidence.
    external_audit = verify_external_evidence(external_evidence, slow_image_threshold_s=slow_image_threshold_s)

    parameters = dict(
        work_dir=str(verified.work_dir),
        segment=verified.segment,
        driver_mode=driver_mode,
        source_mode=source_mode,
        time_scale=time_scale,
        concurrency=eff_concurrency,
        burst_chunk_size=burst_chunk_size,
        slow_image_threshold_s=slow_image_threshold_s,
        rate_limits={k: dict(limit=v[0], period_s=v[1]) for k, v in sorted(rl_map.items())},
        run_concurrent_scan=run_concurrent_scan,
        synthetic=synthetic,
        measured_at_utc=utc_now_iso(),
    )
    source_recording = dict(
        work_dir=str(verified.work_dir),
        segment=verified.segment,
        trial=verified.trial_dir.name,
        plan_sha256=verified.plan_sha256,
        profile_sha256=verified.profile_sha256,
        release_id=verified.release_id,
        release_sha256=verified.release_sha256,
        release_digest=verified.release_digest,
        allowed_file_sha256=verified.allowed_sha256,
        done_revision=verified.done.get("revision"),
        done_concurrency=verified.done.get("concurrency"),
        events_jsonl_sha256=verified.events_sha256,
        events_db_sha256=verified.events_db_sha256,
        bundle_sha256=verified.bundle_sha256,
        visual_history_sha256=verified.visual_history_sha256,
        models=verified.models,
        recorded_timing_summary=verified.timings.summary,
    )

    report_obj = assemble_contention_report(
        command=command or list(sys.argv),
        parameters=parameters,
        source_recording=source_recording,
        lanes=lanes_manifest,
        run_s0=run_s0,
        run_s1=run_s1,
        run_dual=run_dual,
        run_scan_solo=run_scan_solo,
        external_audit=external_audit,
        synthetic=synthetic,
        raw_dir=resolved_raw_dir,
    )
    save_json(output_path, report_obj)
    report_sha = file_sha256(output_path)
    output_path.with_suffix(".sha256").write_text(f"{report_sha}\n", encoding="utf-8")
    return report_obj, report_sha


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m scripts.m3_capacity.contention",
        description="M4 §11.2–11.4 executable dual-stream shared-host contention measurement & offline recompute.",
    )
    p.add_argument(
        "--recompute",
        type=Path,
        default=None,
        help="Offline recompute and verify an existing shared-contention.json from its raw logs (network disabled)",
    )
    p.add_argument("--work-dir", type=Path, help="Frozen M4 v4.2 recording directory (with plan.json/profile.json/release.json)")
    p.add_argument("--output", type=Path, default=None, help="Output path for shared-contention.json (default: <work-dir>/shared-contention.json)")
    p.add_argument("--raw-dir", type=Path, default=None, help="Directory for independent raw event logs (default: <output-stem>-raw)")
    p.add_argument("--segment", default="stock", help="Completed v4.2 segment to drive measurement (e.g. stock or c16)")
    p.add_argument("--profile-json", type=Path, default=None, help="Override path to frozen profile.json")
    p.add_argument("--m2-release", type=Path, default=None, help="Override path to frozen release.json")
    p.add_argument("--allowed-ids", type=Path, default=ALLOWED_PATH, help="Path to allowed_ids_v2.json (formal mode)")
    p.add_argument("--sample-items", type=int, default=None, help="Total even sample items across both lanes (2*N); defaults to max balanced pairs in segment")
    p.add_argument(
        "--driver",
        choices=["timed_replay", "offline_replay"],
        default="timed_replay",
        help="timed_replay sleeps for recorded model/image durations under v2 replay; offline_replay runs 0ms model sleep CPU stress",
    )
    p.add_argument(
        "--source",
        choices=["replay_db", "mysql"],
        default="replay_db",
        help="replay_db uses local SQLite from verified events.db (100%% offline); mysql uses read-only LimitedSource on india",
    )
    p.add_argument(
        "--time-scale",
        type=float,
        default=1.0,
        help="Multiplier for recorded delays in timed_replay (formal requires 1.0; !=1.0 is flagged as non-formal gap)",
    )
    p.add_argument("--concurrency", type=int, default=None, help="Per-job extraction concurrency (global caps remain 9B=8, 4B=8, image=16, blocks=4, writer=1)")
    p.add_argument("--burst-chunk-size", type=int, default=DEFAULT_BURST_CHUNK_SIZE, help="Chunk size for lane_1 on_records_persisted burst callbacks (1..256)")
    p.add_argument("--slow-image-threshold", type=float, default=DEFAULT_SLOW_IMAGE_THRESHOLD_S, help="Threshold in seconds to classify recorded slow images")
    p.add_argument(
        "--rate-limit",
        action="append",
        default=[],
        metavar="RESOURCE=LIMIT/PERIOD_S",
        help="Optional sliding-window rate limit enforced on 9B, 4B, or image_fetch",
    )
    p.add_argument(
        "--external-evidence",
        type=Path,
        default=None,
        help="Optional JSON linking independently verified external image-CDN / MySQL raw logs + SHA-256",
    )
    p.add_argument(
        "--synthetic",
        action="store_true",
        help="Explicitly allow non-formal local synthetic/fixture recordings (strictly separated from formal evidence)",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    cli = build_parser()
    args = cli.parse_args(argv)
    os.umask(0o077)

    if args.recompute is not None:
        audit = recompute_contention_report(args.recompute)
        print(json.dumps(audit, ensure_ascii=False, indent=2))
        return 0 if audit["ok"] else 1

    if args.work_dir is None:
        cli.error("--work-dir is required unless --recompute is specified")

    out_path = args.output or (args.work_dir.resolve() / "shared-contention.json")
    rl_map = _parse_rate_limits(args.rate_limit)
    cmd = ["python", "-m", "scripts.m3_capacity.contention", *(argv if argv is not None else sys.argv[1:])]
    report_obj, report_sha = run_contention(
        work_dir=args.work_dir,
        output=out_path,
        segment=args.segment,
        profile_json=args.profile_json,
        m2_release=args.m2_release,
        allowed_ids_path=args.allowed_ids,
        sample_items=args.sample_items,
        driver_mode=args.driver,
        source_mode=args.source,
        time_scale=args.time_scale,
        concurrency=args.concurrency,
        burst_chunk_size=args.burst_chunk_size,
        slow_image_threshold_s=args.slow_image_threshold,
        rate_limits=rl_map,
        external_evidence=args.external_evidence,
        raw_dir=args.raw_dir,
        synthetic=args.synthetic,
        command=cmd,
    )
    summary = dict(
        output=str(out_path.resolve()),
        evidence_sha256=report_sha,
        mode=report_obj["mode"],
        synthetic=report_obj["synthetic"],
        formal_eligible=report_obj["formal_eligible"],
        sample_items=report_obj["sample_items"],
        single_stream_shared_s=report_obj["single_stream_shared_s"],
        dual_stream_shared_s=report_obj["dual_stream_shared_s"],
        shared_uplift=report_obj["denominator_alignment"]["shared_uplift"],
        scan_contention_factor=report_obj["scan_contention_factor"],
        scan_handover_overhead_s=report_obj["scan_handover_overhead_s"],
        observed_peak_blocks=report_obj["observed_peak_blocks"],
        observed_peak_writer=report_obj["observed_peak_writer"],
        covers=dict(
            burst=report_obj["covers_burst"],
            slow_image=report_obj["covers_slow_image"],
            lock_wait=report_obj["covers_lock_wait"],
            scan_and_insert=report_obj["covers_scan_and_insert"],
        ),
        evidence_gaps=report_obj["evidence_gaps"],
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 1 if report_obj["concurrency"]["integrity_errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
