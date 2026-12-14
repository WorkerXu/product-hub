"""Verify and strictly consume the selected complete attempt for every recorded ID."""

from contextlib import closing
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from product_intel.model_client import ModelClient
from product_intel.replay_bundle import ReplayBundle
from product_intel.schemas import DEFAULT_MODEL_SETTINGS
from product_intel.store import ProductIntelStore
from product_intel.v4_engine import (
    _compact_v4_semantic_result,
    _extract_single_v4_m1,
    v4_input,
)
from product_intel.v4_profile import import_v4_bundle_to_store, load_v4_profile_from_store

from .source import SIZES, read, sha
from .trace import Slot
from .visual import probe


class Offline:
    def __call__(self, *args, **kwargs):
        pass

    def attempt(self, *args, **kwargs):
        from contextlib import nullcontext

        return nullcontext()


async def replay(args):
    root = args.work_dir
    if sha(root / "plan.json") != (root / "plan.sha256").read_text().strip():
        raise ValueError("Timing plan digest mismatch")
    plan = read(root / "plan.json")
    profile_path = args.profile_json or root / "profile.json"
    if sha(profile_path) != plan["identity"]["profile"]:
        raise ValueError("Replay profile differs from recording")
    # Recording uses the service's SQLite round-trip (including normalized
    # attribute defaults), not the pre-import compiler result.
    with TemporaryDirectory() as temp, closing(ProductIntelStore(temp)) as store:
        saved, _ = import_v4_bundle_to_store(store, read(profile_path), import_vocab=False)
        profile = load_v4_profile_from_store(store, saved["id"])
    for name in args.segments.split(","):
        if name not in SIZES:
            raise ValueError(name)
        folders = sorted((root / name).glob("[0-9]*"))
        if not folders:
            continue
        path = folders[-1] / plan["identity"]["record_db"]
        if not path.exists() or not (folders[-1] / "done.json").exists():
            raise ValueError(f"{name} is incomplete")
        with closing(ReplayBundle.open_readonly(path, verify=True)) as bundle:
            order = [] if name == "scan" else [row["id"] for row in plan["segments"][name]["records"]]
            if bundle.manifest["expected_record_ids"] != order or bundle.manifest["extra"]["partial"]:
                raise ValueError(f"{name} manifest differs from the frozen run")
            rows = bundle.load_frozen_input_records()
            models = bundle.manifest["models"]
            settings = dict(
                DEFAULT_MODEL_SETTINGS,
                defaultModel=dict(DEFAULT_MODEL_SETTINGS["defaultModel"], model=models["9B"]),
                advancedModel=dict(
                    DEFAULT_MODEL_SETTINGS["advancedModel"],
                    enabled=True,
                    baseUrl="http://offline/v1",
                    enableThinking=False,
                    model=models["4B"],
                ),
            )
            with patch.object(httpx.AsyncClient, "send", side_effect=AssertionError("live HTTP")) as guard:
                client = ModelClient(settings, replay_bundle=bundle)
                for row in rows:
                    if name == "visual":
                        observed = await probe(
                            client, None, profile, row, row["upper"], Slot(1, "9B", Offline()), Offline()
                        )
                    else:
                        record = v4_input(row, profile.bindings_by_dataset[row["datasetName"]])
                        entry = await _extract_single_v4_m1(
                            compiled=profile, record=record, model_client=client, strict_image_faults=True
                        )
                        observed = _compact_v4_semantic_result(entry["result"])
                    expected = bundle.get_recorded_semantic_result(row["id"])["semantic_result"]
                    if name == "visual":
                        expected.pop("prep_s", None)
                        observed.pop("prep_s", None)
                    if expected != observed:
                        raise ValueError(f"{name} semantic mismatch {row['id']}")
                guard.assert_not_called()
                await client.aclose()
            print("replayed", name, len(rows), flush=True)
