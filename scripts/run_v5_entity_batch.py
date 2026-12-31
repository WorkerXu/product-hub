"""CLI runner for the v5 Entity-First Open-Attribute Luxury Product Pipeline.

Supports --stage 1 (WeMM-Ecom pure text) and --stage 2345 (Qwen4 multimodal: Step 2 model recovery
+ Step 3 pure-VLM visual grouping + Step 4 sequential session open-attribute enrichment + Step 5
independent vision referee) so single-GPU deployments can cleanly swap models between Step 1 and Steps 2-5.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys
import time

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from product_intel.store import ProductIntelStore
from product_intel.v5_entity_pipeline import (
    KeenableClient,
    run_v5_stage1_skeleton,
    run_v5_stage2_recover_models,
    run_v5_stage3_pure_vlm_grouping,
    run_v5_stage4_open_enrich_sessions,
    run_v5_stage5_vision_referee,
)


async def _run_s1(args: argparse.Namespace) -> None:
    samples = json.loads(Path(args.samples).read_text(encoding="utf-8"))
    if isinstance(samples, dict) and "items" in samples:
        samples = samples["items"]
    t0 = time.perf_counter()
    res = await run_v5_stage1_skeleton(
        samples,
        base_url=args.base_url,
        model_name=args.s1_model,
        concurrency=args.s1_concurrency,
    )
    wall = time.perf_counter() - t0
    ok = sum(1 for r in res if r.get("status") == "ok")
    vm = sum(1 for r in res if r.get("hasValidModelCode"))
    Path(args.s1_out).write_text(
        json.dumps({"total": len(res), "ok": ok, "hasValidModelCode": vm, "wallSec": round(wall, 2), "items": res}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"v5 Stage 1 DONE: {ok}/{len(res)} ok, validModel={vm}, noModel={len(res)-vm} in {wall:.1f}s", flush=True)


async def _run_s2345(args: argparse.Namespace) -> None:
    s1_items = json.loads(Path(args.s1_out).read_text(encoding="utf-8"))["items"]
    api_key = Path(args.keenable_key_file).read_text(encoding="utf-8").strip()
    keenable = KeenableClient(api_key)
    store = ProductIntelStore(Path(args.data_dir))
    ref_dir = store.ref_images_dir
    ref_dir.mkdir(parents=True, exist_ok=True)

    # Step 2: Multimodal model recovery on no-model items (zero vectors!)
    t2 = time.perf_counter()
    s2_items = await run_v5_stage2_recover_models(
        s1_items,
        keenable=keenable,
        base_url=args.base_url,
        model_name=args.vlm_model,
        concurrency=args.s2_concurrency,
        progress_cb=lambda r: print(
            f"  [S2 Recover] #{r.get('idx')} {r.get('brand')} -> {r.get('resolvedModelCode')} ({r.get('modelResolutionSource')}) {r.get('recoveryLatencySec',0):.1f}s",
            flush=True,
        ),
    )
    w2 = time.perf_counter() - t2
    rec_ok = sum(1 for r in s2_items if r.get("modelResolutionSource") == "vision_search_recovered")
    pend_cnt = sum(1 for r in s2_items if r.get("modelResolutionSource") == "pending_model")
    print(f"v5 Stage 2 DONE in {w2:.1f}s: recovered={rec_ok}, pending_model={pend_cnt}", flush=True)

    # Step 3: Pure-VLM visual grouping
    t3 = time.perf_counter()
    entities = await run_v5_stage3_pure_vlm_grouping(
        s2_items,
        store=store,
        profile_id=args.profile_id,
        base_url=args.base_url,
        model_name=args.vlm_model,
        concurrency=args.s3_concurrency,
        progress_cb=lambda msg: print(msg, flush=True),
    )
    w3 = time.perf_counter() - t3
    print(f"v5 Stage 3 DONE in {w3:.1f}s: {len(s2_items)} records -> {len(entities)} Standard Products", flush=True)

    # Step 4: Multimodal photo + source-DB open-schema enrichment (sequential session reuse!)
    t4 = time.perf_counter()
    s4_res = await run_v5_stage4_open_enrich_sessions(
        entities,
        store=store,
        profile_id=args.profile_id,
        keenable=keenable,
        ref_cache_dir=ref_dir,
        base_url=args.base_url,
        model_name=args.vlm_model,
        session_concurrency=args.s4_concurrency,
        progress_cb=lambda msg: print(msg, flush=True),
    )
    w4 = time.perf_counter() - t4
    print(f"v5 Stage 4 DONE in {w4:.1f}s: enriched {len(s4_res)} Standard Products", flush=True)

    # Step 5: Independent Vision Referee
    t5 = time.perf_counter()
    eids = [str(e["entityId"]) for e in entities]
    s5_res = await run_v5_stage5_vision_referee(
        eids,
        store=store,
        profile_id=args.profile_id,
        ref_cache_dir=ref_dir,
        base_url=args.base_url,
        model_name=args.vlm_model,
        concurrency=args.s5_concurrency,
        progress_cb=lambda msg: print(msg, flush=True),
    )
    w5 = time.perf_counter() - t5
    print(f"v5 Stage 5 DONE in {w5:.1f}s: refereed {len(s5_res)} Standard Products", flush=True)

    tree = store.v5.get_catalog_tree(args.profile_id)
    print("v5 CATALOG SUMMARY:", json.dumps(tree["summary"], ensure_ascii=False), flush=True)
    if args.summary_out:
        Path(args.summary_out).write_text(
            json.dumps(
                {
                    "wallSec": {"s2": round(w2, 2), "s3": round(w3, 2), "s4": round(w4, 2), "s5": round(w5, 2)},
                    "summary": tree["summary"],
                    "s4": s4_res,
                    "s5": s5_res,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", choices=["1", "2345", "all"], required=True)
    ap.add_argument("--samples", default="")
    ap.add_argument("--s1-out", required=True)
    ap.add_argument("--summary-out", default="")
    ap.add_argument("--data-dir", required=True)
    ap.add_argument("--profile-id", default="prof_108a2cdad2")
    ap.add_argument("--base-url", default="http://127.0.0.1:18010/v1")
    ap.add_argument("--s1-model", default="tencent/WeMM-Ecom-35B-A3B-FP8")
    ap.add_argument("--vlm-model", default="Qwen/Qwen4-35B-A3B-FP8")
    ap.add_argument("--s1-concurrency", type=int, default=16)
    ap.add_argument("--s2-concurrency", type=int, default=8)
    ap.add_argument("--s3-concurrency", type=int, default=8)
    ap.add_argument("--s4-concurrency", type=int, default=6)
    ap.add_argument("--s5-concurrency", type=int, default=12)
    ap.add_argument("--keenable-key-file", default="/home/ubuntu/.config/keenable/api_key")
    args = ap.parse_args()

    if args.stage in ("1", "all"):
        asyncio.run(_run_s1(args))
    if args.stage in ("2345", "all"):
        asyncio.run(_run_s2345(args))


if __name__ == "__main__":
    main()
