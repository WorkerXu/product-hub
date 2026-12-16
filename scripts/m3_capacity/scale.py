"""Run the frozen S4 workload through the visual scheduler, with mock images and models."""

import argparse
import asyncio
import os
import time
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from product_intel import v4_jobs as jobs
from product_intel.offline_eval import iter_record_chunks_from_jsonl, load_record_ids_json
from product_intel.service import ProductIntelService
from product_intel.v4_checkpoint import prepare_block
from product_intel.v4_scale_bench import v4_gc_frozen_scope
from scripts.verify_m3_cold import Local
from tools.attr_eval.adapter_product_intel import export_ledger_snapshot_from_sqlite
from tools.attr_eval.score import score_a10

from .driver import MODELS, bootstrap
from .source import DATASETS, save, sha

SCALE_DIGEST = "bdd4bdbc5f17a1c6c2cb44585d26564b86504bcbe691e678d6ff9bd144295b96"


async def measure(args, *, expected_count=100000):
    """Include setup, receipts, grouping, ledger, checkpoints and shutdown in the clock."""
    cpu, wall = time.process_time(), time.perf_counter()
    order = load_record_ids_json(args.record_ids)
    if len(order) != expected_count:
        raise ValueError(f"Expected {expected_count} distinct IDs")
    service = ProductIntelService(args.work_dir, transport=Local(record_requests=False))
    store = service.store
    scheduler = service.v4
    times = []
    outcomes, sources, visual_counts = Counter(), Counter(), Counter()
    try:
        pid = bootstrap(service, args, MODELS)
        profile, release, config, settings = scheduler.context(pid, use_images=args.images)
        if not profile.visual_contract:
            raise ValueError("Expected v4.2 visual profile")
        pool = scheduler.pool
        model = pool.client(settings)
        startup = time.process_time() - cpu
        slots = asyncio.Semaphore(1)
        with v4_gc_frozen_scope():
            for rows in iter_record_chunks_from_jsonl(
                args.records_jsonl, record_ids=order, require_id=True, chunk_size=jobs.BLOCK,
            ):
                offset = len(times) * jobs.BLOCK
                if len(rows) != jobs.BLOCK or [r["id"] for r in rows] != order[offset:offset + jobs.BLOCK]:
                    raise ValueError("Incomplete or out-of-order S4 input")
                ticket = jobs.freeze_manifest(store, jobs.scope_for(pid, ""), rows, config, concurrency=1)
                run = jobs.claim(store, ticket, config)
                block = prepare_block(store, run, rows)
                saved = {}
                await scheduler._extract([(block, rows)], profile, slots, model, pool.generation, saved, release)
                entries = [saved[key, pos.input_digest] for key, pos in block.needed.items()]
                results, stats = await scheduler._commit(block, entries)
                if not stats["cursor"]["eof"] or stats["cursor"]["processed"] != len(rows):
                    raise ValueError("Incomplete S4 checkpoint")
                times.append(stats["groupingAndLedgerCpuMs"])
                outcomes.update(stats["outcomes"])
                sources.update(r["datasetName"] for r in rows)
                for result in results:
                    plan = result["trace"]["visual"]
                    visual_counts["V"] += result["calls"]["calls9bVisual"]
                    visual_counts["applied"] += sum(bool(s.get("applied")) for s in plan["slots"].values())
                if len(times) % 250 == 0:
                    print("blocks", len(times), "cpu", time.process_time() - cpu, flush=True)
    finally:
        await service.close()
        wal = store.close_v4_writer(checkpoint_truncate=True)
        store.close()

    return dict(cpu=time.process_time() - cpu, wall=time.perf_counter() - wall, startupCpu=startup,
                wal=wal, sources=sources, outcomes=outcomes, chunkCpuMs=times, visual=visual_counts,
                images=args.images, release=release.release_digest, profile=profile.digests)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("work-dir", "record-ids", "records-jsonl", "profile-json", "m2-release"):
        parser.add_argument("--" + flag, required=True, type=Path)
    parser.add_argument("--images", action=argparse.BooleanOptionalAction, required=True)
    args = parser.parse_args()
    args.primary_url = "http://primary/v1"
    args.secondary_url = "http://secondary/v1"
    if sha(args.record_ids) != SCALE_DIGEST:
        parser.error("Expected the frozen S4 ID manifest")
    os.umask(0o077)
    args.work_dir.mkdir()
    with patch("socket.socket.connect", side_effect=AssertionError("Network disabled")):
        result = asyncio.run(measure(args))
    result.update(manifest=SCALE_DIGEST, input_sha256=sha(args.records_jsonl))
    save(args.work_dir / "s4.json", result)
    ledger = score_a10(export_ledger_snapshot_from_sqlite(args.work_dir / "product_intel.db"))
    save(args.work_dir / "a10.json", ledger)
    times = result["chunkCpuMs"]
    print("CPU", result["cpu"], "blocks", len(times), "peak_ms", max(times, default=None),
          "visual", result["visual"], "A10", ledger["status"])
    if (result["outcomes"] != {"ok": 100000} or set(result["sources"]) != set(DATASETS)
            or len(times) != 3125 or max(times) > 200 or result["cpu"] > 900 or not ledger["passed"]):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
