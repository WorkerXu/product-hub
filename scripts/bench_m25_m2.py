"""Rerun M2 S3–S5 on fictional records with the frozen candidate release."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import closing
import json
from pathlib import Path
import subprocess
import sys
import time

import httpx
from fastapi import FastAPI

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.product_intel_routes import create_product_intel_router
from product_intel.service import ProductIntelService
from product_intel.v4_scale_bench import measure_s5_pagination_fastapi

CANDIDATE = "9198399ff76d3c65aae29520fa2a78c8687ba7e6caaa8fc26454dcd143608f5e"


def generate_records(path):
    datasets = ["xbiao_watch_products", "std_sku_products", "lxa_market_products", "ahs_unmapped_sku_products"]
    titles = ["星海机械腕表 40mm 精钢 黑色", "新月皮革手提包", "云石项链 银", "米色棉质外套", "棕色皮革运动鞋", "羊毛围巾"]
    with path.open("x", encoding="utf-8") as output:
        for i in range(100_000):
            title = titles[i % len(titles)]
            model = f"M{i:06d}"
            record = dict(id=f"synth{i:06d}", datasetName=datasets[i % len(datasets)],
                          payload=dict(title=f"{title} {model}", sku_name=title, model=model, brand_name="虚构星河"))
            print(json.dumps(record, ensure_ascii=False), file=output)


def offline(work, release, stage, *args):
    output = work / f"{stage}.json"
    with (work / f"{stage}.log").open("w") as log:
        subprocess.run([sys.executable, "-m", "product_intel.offline_eval", "--engine", "v4",
                        "--m2-release", release, "--chunk-size", "32", "--include-chunks",
                        "--output", output, *args], stdout=log, check=True)
    report = json.loads(output.read_text())
    assert report["meta"]["m2ReleaseDigest"] == CANDIDATE
    return report


async def search(client, profile_id, exclude, query):
    """Time serialized FastAPI responses, including the default merged-group path."""
    pages = {}
    total = None
    for page in ("first", "middle", "tail"):
        if total == 0:
            break
        offset = 0
        if page == "middle":
            offset = total // 100 * 50
        elif page == "tail":
            offset = (total - 1) // 50 * 50
        params = dict(profileId=profile_id, q=query, limit=50, offset=offset)
        if exclude:
            params["excludeMerged"] = "true"
        durations = []
        first_ids = None
        for _ in range(10):
            start = time.perf_counter()
            response = await client.get("/desktop/product-intel/groups", params=params)
            durations.append((time.perf_counter() - start) * 1000)
            response.raise_for_status()
            body = response.json()
            if total is None:
                total = body["total"]
                assert (total == 0) == query.startswith("__no_such")
            ids = [g["id"] for g in body["groups"]]
            assert body["total"] == total and len(ids) == len(set(ids)) == min(50, total - offset)
            if first_ids is None:
                first_ids = ids
            assert ids == first_ids
        pages[page] = dict(total=total, offset=offset, ms=durations)
    return pages


async def s5(work):
    service = ProductIntelService(work / "tier")
    with closing(service.store) as store:
        profile = store.list_profiles(include_attributes=False)[0]["id"]
        standard = await measure_s5_pagination_fastapi(store, profile, page_size=50, trials=10)
        assert standard["finalGroupCount"] >= 200_000
        times = {"paging": [], "excludeMerged": [], "includeMerged": []}
        for case in standard["cases"].values():
            params = case["params"]
            bucket = "paging"
            if "q" in params:
                bucket = "excludeMerged" if params.get("excludeMerged") else "includeMerged"
            times[bucket].extend([case["coldWallMs"], case["warmWallMs"]["max"]])
        app = FastAPI()
        app.include_router(create_product_intel_router(service))
        extra = {}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            for key in ("excludeMerged", "includeMerged"):
                for query in ("a", "00", "G01", "__no_such_token_99999__"):
                    pages = await search(client, profile, key == "excludeMerged", query)
                    for page, result in pages.items():
                        times[key].extend(result["ms"])
                        extra[f"{key}-{query}-{page}"] = result
        assert len(extra) == 20
        maxima = {k: max(v) for k, v in times.items()}
        (work / "s5.json").write_text(json.dumps(dict(standard=standard, extra=extra, maxMs=maxima), indent=2))
        print("S5", standard["finalGroupCount"], maxima)
        assert maxima["paging"] <= 50 and maxima["excludeMerged"] <= 200 and maxima["includeMerged"] <= 600


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--m2-release", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    args = parser.parse_args()
    work = args.work_dir
    work.mkdir(mode=0o700, parents=True)
    tier = work / "tier"
    report = offline(work, args.m2_release, "s3", "--s3-tier-benchmark", "--work-dir", tier)
    print("S3", report["s3Summary"], report["s3Tiers"][-1]["overallCpuMs"],
          report["s3Scaling"]["slopeP50CpuMsPer10kGroups"], flush=True)
    assert report["s3Summary"]["totalMeasuredFullChunks"] == 320
    assert report["s3Summary"]["totalOverBudgetChunks"] == 0
    records = work / "mock.jsonl"
    generate_records(records)
    report = offline(work, args.m2_release, "s4", "--mode", "mock", "--records-jsonl", records,
                     "--preseeded-work-dir", tier, "--work-dir", work / "s4work",
                     "--concurrency", "1", "--use-secondary", "--no-images")
    print("S4", report["summary"], report["s3"]["groupingAndLedgerCpuMs"], flush=True)
    assert report["summary"]["succeededRecords"] == 100_000 and report["s4"]["totalCpuSec"] <= 900
    assert report["s3"]["measuredFullChunksCount"] == 3125 and report["s3"]["overBudgetChunksCount"] == 0
    asyncio.run(s5(work))


if __name__ == "__main__":
    main()
