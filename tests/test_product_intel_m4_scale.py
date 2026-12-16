"""Small offline checks for the S4 driver. Only the CLI may certify the frozen workload."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from product_intel.v4_profile import V4_VISUAL_PROFILE_DIR, load_v4_bundle_from_dir
from scripts.m3_capacity.scale import measure
from scripts.m3_capacity.source import DATASETS, save
from scripts.verify_m3_cold import visual_fictional
from tools.attr_eval.adapter_product_intel import export_ledger_snapshot_from_sqlite
from tools.attr_eval.score import score_a10


async def test_scale_with_and_without_visual_evidence(tmp_path):
    candidate = Path("/tmp/m25perf/candidate.json")
    if not candidate.is_file():
        pytest.skip("Approved candidate snapshot unavailable")
    ids = [f"mock-{i:03d}" for i in range(32)]
    save(tmp_path / "ids.json", ids)
    save(tmp_path / "profile.json", load_v4_bundle_from_dir(V4_VISUAL_PROFILE_DIR))
    records = tmp_path / "rows.jsonl"
    with records.open("w") as out:
        for rid in reversed(ids):
            print(json.dumps(visual_fictional(rid)), file=out)

    for images in (False, True):
        work = tmp_path / ("visual" if images else "text")
        work.mkdir()
        args = SimpleNamespace(
            work_dir=work, record_ids=tmp_path / "ids.json", records_jsonl=records,
            profile_json=tmp_path / "profile.json", m2_release=candidate, images=images,
            primary_url="http://primary/v1", secondary_url="http://secondary/v1",
        )
        with patch("socket.socket.connect", side_effect=AssertionError("Network disabled")):
            result = await measure(args, expected_count=len(ids))
        assert result["outcomes"] == {"ok": 32}
        assert set(result["sources"]) == set(DATASETS)
        assert len(result["chunkCpuMs"]) == 1
        assert result["visual"]["V"] == (32 if images else 0)
        assert bool(result["visual"]["applied"]) is images
        assert score_a10(export_ledger_snapshot_from_sqlite(work / "product_intel.db"))["passed"]
