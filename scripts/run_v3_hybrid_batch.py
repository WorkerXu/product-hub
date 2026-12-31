"""CLI runner for the production v3 4-Stage Hybrid Luxury Pipeline.

Supports running Stage 1 (WeMM-Ecom pure text) and Stage 2+3+4 (Qwen4 + isolated dsh + Keenable + Dual-Image Vision + Store Upsert)
separately or end-to-end so single-GPU deployments can cleanly swap models between Stage 1 and Stage 2/3.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys
import time
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from product_intel.store import ProductIntelStore
from product_intel.v3_hybrid_pipeline import (
    build_v3_audit_bundle,
    run_stage1_text_batch,
    run_stage2_search_batch,
    run_stage3_vision_batch,
)


async def _run_stage1(args: argparse.Namespace) -> None:
    samples = json.loads(Path(args.samples).read_text(encoding="utf-8"))
    if isinstance(samples, dict) and "items" in samples:
        samples = samples["items"]
    t0 = time.perf_counter()
    res = await run_stage1_text_batch(
        samples,
        base_url=args.base_url,
        model_name=args.s1_model,
        concurrency=args.s1_concurrency,
    )
    wall = time.perf_counter() - t0
    ok_cnt = sum(1 for r in res if r.get("status") == "ok")
    valid_mc = sum(1 for r in res if r.get("hasValidModelCode"))
    out = {
        "stage": "stage1_v3_pure_text",
        "model": args.s1_model,
        "total": len(res),
        "ok": ok_cnt,
        "hasValidModelCode": valid_mc,
        "wallSec": round(wall, 2),
        "items": res,
    }
    Path(args.s1_out).write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Stage 1 v3 DONE: {ok_cnt}/{len(res)} ok, valid_model={valid_mc} in {wall:.1f}s ({len(res)/max(0.1,wall)*3600:.0f}/hr)", flush=True)


async def _run_stage234(args: argparse.Namespace) -> None:
    s1_data = json.loads(Path(args.s1_out).read_text(encoding="utf-8"))
    s1_items = s1_data["items"]
    keenable_key = Path(args.keenable_key_file).read_text(encoding="utf-8").strip()

    store = ProductIntelStore(Path(args.data_dir)) if args.data_dir else None
    ref_dir = store.ref_images_dir if store is not None else Path(args.ref_cache_dir)
    ref_dir.mkdir(parents=True, exist_ok=True)

    done_cnt = 0
    total = len(s1_items)

    def _on_s2_progress(r: dict[str, Any]) -> None:
        nonlocal done_cnt
        done_cnt += 1
        print(
            f"  [S2 {done_cnt:3d}/{total}] #{r.get('idx'):3} [{r.get('evidence_grade','-')}] "
            f"{'CACHE ' if r.get('cacheHit') else ''}{(r.get('search_query') or '(no_model)')[:30]:30s} "
            f"cat={str(r.get('category') or '-'):5s} attrs={len(r.get('attributes') or {}):2d} "
            f"diffs={len(r.get('s1_s2_diffs') or [])} refs={len(r.get('validated_ref_images') or [])} "
            f"{r.get('latencySec',0):5.1f}s",
            flush=True,
        )

    t_s2 = time.perf_counter()
    s2_items = await run_stage2_search_batch(
        s1_items,
        ref_cache_dir=ref_dir,
        keenable_api_key=keenable_key,
        dsh_bin=args.dsh_bin,
        dsh_profile=args.dsh_profile,
        dsh_base_patch=Path(args.dsh_patch),
        model_cache_store=store,
        concurrency=args.s2_concurrency,
        progress_cb=_on_s2_progress,
    )
    s2_wall = time.perf_counter() - t_s2
    grades = {g: sum(1 for r in s2_items if r.get("evidence_grade") == g) for g in ("A", "B", "C", "D")}
    refs_cnt = sum(1 for r in s2_items if r.get("validated_ref_images"))
    cache_hits = sum(1 for r in s2_items if r.get("cacheHit"))
    print(f"Stage 2 v3 DONE in {s2_wall:.1f}s: grades={grades}, refImgs={refs_cnt}/{total}, cacheHits={cache_hits}", flush=True)
    if args.s2_out:
        Path(args.s2_out).write_text(
            json.dumps({"wallSec": round(s2_wall, 2), "grades": grades, "refImgs": refs_cnt, "cacheHits": cache_hits, "items": s2_items}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    s2_by_id = {str(r["recordId"]): r for r in s2_items}
    t_s3 = time.perf_counter()
    s3_items = await run_stage3_vision_batch(
        s1_items,
        s2_by_id,
        ref_cache_dir=ref_dir,
        base_url=args.base_url,
        model_name=args.s3_model,
        concurrency=args.s3_concurrency,
    )
    s3_wall = time.perf_counter() - t_s3
    dual_cnt = sum(1 for r in s3_items if r.get("mode") == "dual_image_verify")
    wrong_cnt = sum(1 for r in s3_items if r.get("photo_match") == "wrong_photo")
    vm_cnt = sum(1 for r in s3_items if r.get("photo_match") == "variant_mismatch")
    print(f"Stage 3 v3 DONE in {s3_wall:.1f}s: dual={dual_cnt}/{total}, wrong_photo={wrong_cnt}, variant_mismatch={vm_cnt}", flush=True)
    if args.s3_out:
        Path(args.s3_out).write_text(
            json.dumps({"wallSec": round(s3_wall, 2), "dual": dual_cnt, "wrongPhoto": wrong_cnt, "variantMismatch": vm_cnt, "items": s3_items}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    s3_by_id = {str(r["recordId"]): r for r in s3_items}
    bundles: list[dict[str, Any]] = []
    auto_ok = 0
    pending = 0
    prio_cnt = {"high": 0, "medium": 0, "low": 0}
    for s1 in s1_items:
        rid = str(s1["recordId"])
        s2 = s2_by_id.get(rid) or {}
        s3 = s3_by_id.get(rid) or {}
        b = build_v3_audit_bundle(s1, s2, s3)
        if b["reviewStatus"] == "auto_approved":
            auto_ok += 1
        else:
            pending += 1
            if b["reviewPriority"] in prio_cnt:
                prio_cnt[b["reviewPriority"]] += 1
        rec_out = {
            "idx": s1.get("idx"),
            "recordId": rid,
            "dataset": s1.get("dataset"),
            "rawTitle": s1.get("rawTitle"),
            "imageUrl": s1.get("imageUrl"),
            "boundFields": s1.get("boundFields") or {},
            **b,
        }
        bundles.append(rec_out)
        if store is not None and args.profile_id:
            ds = str(s1.get("dataset") or "manual")
            imgs = [str(s1["imageUrl"])] if s1.get("imageUrl") else []
            store.upsert_v3_parsed_item(
                profile_id=args.profile_id,
                source_dataset=ds,
                source_record_id=rid,
                item_key=f"{ds}::{rid}",
                input_text=str(s1.get("rawTitle") or ""),
                input_images=imgs,
                bound_fields=dict(s1.get("boundFields") or {}),
                routed_category=b["finalCategory"],
                attributes=b["attributes"],
                v3_audit=b["v3Audit"],
                evidence_grade=b["evidenceGrade"],
                review_status=b["reviewStatus"],
                review_priority=b["reviewPriority"],
                image_triggered=b["imageTriggered"],
            )

    if args.bundle_out:
        Path(args.bundle_out).write_text(
            json.dumps(
                {
                    "total": len(bundles),
                    "autoApproved": auto_ok,
                    "pendingReview": pending,
                    "priorities": prio_cnt,
                    "grades": grades,
                    "refImgs": refs_cnt,
                    "dualVerified": dual_cnt,
                    "wrongPhoto": wrong_cnt,
                    "variantMismatch": vm_cnt,
                    "s2WallSec": round(s2_wall, 2),
                    "s3WallSec": round(s3_wall, 2),
                    "items": bundles,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    print(
        f"Stage 4 v3 DONE: total={len(bundles)}, auto_approved={auto_ok}, pending_review={pending} (prio={prio_cnt})",
        flush=True,
    )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", choices=["1", "234", "all"], required=True)
    ap.add_argument("--samples", default="")
    ap.add_argument("--s1-out", required=True)
    ap.add_argument("--s2-out", default="")
    ap.add_argument("--s3-out", default="")
    ap.add_argument("--bundle-out", default="")
    ap.add_argument("--data-dir", default="")
    ap.add_argument("--profile-id", default="prof_108a2cdad2")
    ap.add_argument("--ref-cache-dir", default="/tmp/product_intel_ref_imgs")
    ap.add_argument("--base-url", default="http://127.0.0.1:18010/v1")
    ap.add_argument("--s1-model", default="tencent/WeMM-Ecom-35B-A3B-FP8")
    ap.add_argument("--s3-model", default="Qwen/Qwen4-35B-A3B-FP8")
    ap.add_argument("--s1-concurrency", type=int, default=16)
    ap.add_argument("--s2-concurrency", type=int, default=10)
    ap.add_argument("--s3-concurrency", type=int, default=16)
    ap.add_argument("--keenable-key-file", default="/home/ubuntu/.config/keenable/api_key")
    ap.add_argument("--dsh-bin", default="dsh")
    ap.add_argument("--dsh-profile", default="ecom-search")
    ap.add_argument("--dsh-patch", default="/home/ubuntu/.dsh/profiles/ecom-search/override.patch.yml")
    args = ap.parse_args()

    if args.stage in ("1", "all"):
        asyncio.run(_run_stage1(args))
    if args.stage in ("234", "all"):
        asyncio.run(_run_stage234(args))


if __name__ == "__main__":
    main()
