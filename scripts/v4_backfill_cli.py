#!/usr/bin/env python3
"""Sanctioned local CLI for managing durable V4 dataset backfill jobs via ProductIntelStore.

Queued/resumed jobs are persisted directly into `pi_jobs` using the exact same
`v4_windows.start_window` / `v4_jobs.resume` contracts that `Scheduler._watch()` polls.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.store import DesktopStore
from product_intel import v4_jobs as jobs, v4_windows as windows
from product_intel.service import ProductIntelService
from product_intel.store import ProductIntelStore
from product_intel.v4_dispatch import auto_scope, select_binding


DEFAULT_DATASETS = (
    "std_sku_products",
    "lxa_market_products",
    "ahs_unmapped_sku_products",
    "xbiao_watch_products",
    "dw_saas_dwd_ahs_sku_spu_info",
)


def _open_service(data_dir: Path) -> tuple[ProductIntelStore, DesktopStore, ProductIntelService]:
    desktop_store = DesktopStore(data_dir)
    pi_store = ProductIntelStore(data_dir)
    service = ProductIntelService(pi_store, desktop_store=desktop_store)
    return pi_store, desktop_store, service


def _leaf_backfills(pi_store: ProductIntelStore, profile_id: str, datasets: list[str]) -> list[dict]:
    all_jobs = pi_store.list_jobs(profile_id=profile_id, limit=300)
    resumed_from = {j.get("resumedFrom") for j in all_jobs if j.get("resumedFrom")}
    leaves: list[dict] = []
    seen_ds: set[str] = set()
    for j in all_jobs:
        if j.get("v4Kind") != "backfill" or j.get("status") == "cancelled":
            continue
        if j.get("nextJobId") or j["id"] in resumed_from:
            continue
        if (j.get("jobParams") or {}).get("limit") not in (0, None):
            continue
        ds = j.get("datasetName")
        if ds in datasets and ds not in seen_ds:
            seen_ds.add(ds)
            leaves.append(j)
    return leaves


def _sync_stream_due(pi_store: ProductIntelStore, profile_id: str, all_done: bool) -> int:
    conn = sqlite3.connect(str(pi_store.db_path), timeout=30)
    try:
        completed_items = int(
            conn.execute(
                "SELECT COUNT(*) FROM pi_items WHERE profile_id=? AND status='completed'",
                (profile_id,),
            ).fetchone()[0]
        )
        with conn:
            if not all_done:
                due_7d = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=7)).isoformat()
                conn.execute(
                    "UPDATE pi_v4_streams SET next_due_at=?, wake_at=NULL WHERE profile_id=? AND scan_owner_id IS NULL",
                    (due_7d, profile_id),
                )
            else:
                now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
                conn.execute(
                    "UPDATE pi_v4_streams SET next_due_at=? WHERE profile_id=? AND next_due_at > ?",
                    (now_iso, profile_id, now_iso),
                )
        return completed_items
    finally:
        conn.close()


def cmd_start(args: argparse.Namespace) -> int:
    pi_store, desktop_store, service = _open_service(args.data_dir)
    _, _, config, _ = service.v4.context(args.profile_id, use_images=True)
    bindings = config["bindings"]
    launched = []
    for ds in args.datasets:
        binding = select_binding(bindings, ds, None)
        if not binding:
            raise RuntimeError(f"No enabled binding found for dataset {ds}")
        scope = jobs.scope_for(args.profile_id, ds, rule_id=None, binding=binding)
        if binding.get("autoTrigger"):
            scope = auto_scope(binding, bindings)
        jid = windows.start_window(
            pi_store,
            desktop_store,
            scope,
            config,
            kind="backfill",
            limit=args.limit,
            concurrency=args.concurrency,
            bypass_cache=args.bypass_cache,
        )
        job = pi_store.get_job(jid)
        launched.append({"dataset": ds, "id": jid, "status": job["status"]})
    print(json.dumps({"launched": launched}, ensure_ascii=False))
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    pi_store, _, service = _open_service(args.data_dir)
    leaves = _leaf_backfills(pi_store, args.profile_id, args.datasets)
    by_ds = {j["datasetName"]: j for j in leaves}
    actions: list[str] = []
    for ds in args.datasets:
        cur = by_ds.get(ds)
        if cur is None or cur.get("status") != "paused":
            continue
        _, _, config, _ = service.v4.context(cur["profileId"], cur["jobParams"]["config"])
        new_id = jobs.resume(pi_store, cur["id"], config)
        conn = sqlite3.connect(str(pi_store.db_path), timeout=30)
        try:
            with conn:
                conn.execute(
                    "UPDATE pi_v4_streams SET baseline_job_id=? WHERE profile_id=? AND baseline_job_id=?",
                    (new_id, args.profile_id, cur["id"]),
                )
        finally:
            conn.close()
        actions.append(f"resumed:{ds}:{cur['id']}->{new_id}")

    leaves2 = _leaf_backfills(pi_store, args.profile_id, args.datasets)
    by_ds2 = {j["datasetName"]: j for j in leaves2}
    all_done = len(by_ds2) == len(args.datasets) and all(by_ds2[d]["status"] == "completed" for d in args.datasets)
    completed_items = _sync_stream_due(pi_store, args.profile_id, all_done)
    out = {
        "actions": actions,
        "completed_items": completed_items,
        "all_done": all_done,
        "leaves": [
            {
                "id": j["id"],
                "ds": j["datasetName"],
                "st": j["status"],
                "ok": j.get("succeeded") or 0,
                "p": j.get("processed") or 0,
                "f": j.get("failed") or 0,
                "err": j.get("errorMessage") or "",
            }
            for j in leaves2
        ],
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    pi_store, _, _ = _open_service(args.data_dir)
    leaves = _leaf_backfills(pi_store, args.profile_id, args.datasets)
    by_ds = {j["datasetName"]: j for j in leaves}
    all_done = len(by_ds) == len(args.datasets) and all(by_ds[d]["status"] == "completed" for d in args.datasets)
    completed_items = _sync_stream_due(pi_store, args.profile_id, all_done)
    out = {
        "completed_items": completed_items,
        "all_done": all_done,
        "leaves": [
            {
                "id": j["id"],
                "ds": j["datasetName"],
                "st": j["status"],
                "ok": j.get("succeeded") or 0,
                "p": j.get("processed") or 0,
                "f": j.get("failed") or 0,
                "err": j.get("errorMessage") or "",
            }
            for j in leaves
        ],
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="Manage durable V4 dataset backfill jobs.")
    p.add_argument("--data-dir", type=Path, default=ROOT / "data")
    p.add_argument("--profile-id", default="prof_108a2cdad2")
    p.add_argument("--datasets", default=",".join(DEFAULT_DATASETS))
    sub = p.add_subparsers(dest="cmd", required=True)

    ps = sub.add_parser("start")
    ps.add_argument("--limit", type=int, default=0)
    ps.add_argument("--concurrency", type=int, default=16)
    ps.add_argument("--bypass-cache", action="store_true")

    sub.add_parser("resume")
    sub.add_parser("status")

    args = p.parse_args()
    args.datasets = [d.strip() for d in args.datasets.split(",") if d.strip()]
    if args.cmd == "start":
        return cmd_start(args)
    if args.cmd == "resume":
        return cmd_resume(args)
    return cmd_status(args)


if __name__ == "__main__":
    raise SystemExit(main())
