"""Verify and strictly consume the selected complete attempt for every recorded ID."""

from contextlib import closing
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from product_intel.model_client import ModelClient
from product_intel.replay_bundle import ReplayBundle
from product_intel.replay_errors import ReplayIntegrityError
from product_intel.schemas import DEFAULT_MODEL_SETTINGS
from product_intel.store import ProductIntelStore
from product_intel.v4_engine import (
    _compact_v4_semantic_result,
    _extract_single_v4_m1,
    bind_visual_bundle,
    v4_input,
    visual_binding,
)
from product_intel.v4_m2_release import load_m2_release
from product_intel.v4_profile import import_v4_bundle_to_store, load_v4_profile_from_store
from product_intel.v4_router import extract_record_fields

from .source import M4_SIZES, SIZES, read, sha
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
    identity = plan["identity"]
    is_visual = identity.get("schema_version") == "v4.2"
    profile_path = args.profile_json or root / "profile.json"
    if sha(profile_path) != identity["profile"]:
        raise ValueError("Replay profile differs from recording")
    # Recording uses the service's SQLite round-trip (including normalized
    # attribute defaults), not the pre-import compiler result.
    with TemporaryDirectory() as temp, closing(ProductIntelStore(temp)) as store:
        saved, _ = import_v4_bundle_to_store(store, read(profile_path), import_vocab=False)
        profile = load_v4_profile_from_store(store, saved["id"])
    if is_visual != (profile.visual_contract is not None):
        raise ReplayIntegrityError("Replay profile schemaVersion does not match plan protocol")

    planning_release = None
    if is_visual:
        release_path = getattr(args, "m2_release", None) or (root / "release.json")
        if not release_path.is_file():
            raise ValueError("v4.2 replay requires --m2-release or frozen release.json")
        if sha(release_path) != identity["release"]:
            raise ValueError("Replay planning release differs from recording")
        planning_release = load_m2_release(release_path, profile=profile)
        if planning_release.release_digest != identity["planning_release_digest"]:
            raise ValueError("Replay planning release digest mismatch")

    valid_sizes = M4_SIZES if is_visual else SIZES
    seg_arg = getattr(args, "segments", None)
    names = seg_arg.split(",") if seg_arg else list(valid_sizes)

    for name in names:
        if name not in valid_sizes:
            raise ValueError(name)
        folders = sorted((root / name).glob("[0-9]*"))
        if not folders:
            continue
        path = folders[-1] / identity["record_db"]
        if not path.exists() or not (folders[-1] / "done.json").exists():
            raise ValueError(f"{name} is incomplete")
        with closing(ReplayBundle.open_readonly(path, verify=True)) as bundle:
            order = [] if name == "scan" else [row["id"] for row in plan["segments"][name]["records"]]
            if bundle.manifest["expected_record_ids"] != order or bundle.manifest.get("extra", {}).get("partial"):
                raise ValueError(f"{name} manifest differs from the frozen run")
            if is_visual and name != "scan":
                if "visualCompletion" not in (bundle.manifest.get("switches") or {}):
                    raise ReplayIntegrityError(f"{name} is missing v4.2 visualCompletion switches")
            rows = bundle.load_frozen_input_records()
            models = bundle.manifest["models"]
            primary_model = models.get("defaultModel") or models.get("9B")
            secondary_model = models.get("advancedModel") or models.get("4B")
            settings = dict(
                DEFAULT_MODEL_SETTINGS,
                defaultModel=dict(DEFAULT_MODEL_SETTINGS["defaultModel"], model=primary_model),
                advancedModel=dict(
                    DEFAULT_MODEL_SETTINGS["advancedModel"],
                    enabled=True,
                    baseUrl="http://offline/v1",
                    enableThinking=False,
                    model=secondary_model,
                ),
            )
            if is_visual and name != "scan":
                bind_visual_bundle(bundle, profile, planning_release, settings, images=True)
            with (
                patch("socket.socket.connect", side_effect=AssertionError("live socket")),
                patch.object(httpx.AsyncClient, "send", side_effect=AssertionError("live HTTP")) as guard,
            ):
                client = ModelClient(settings, replay_bundle=bundle)
                for row in rows:
                    if name == "visual":
                        observed = await probe(
                            client, None, profile, row, row["upper"], Slot(1, "9B", Offline()), Offline()
                        )
                    elif is_visual:
                        ds = row["datasetName"]
                        binding = profile.binding_for(ds, row.get("ruleId")) or row.get("effectiveBinding") or {}
                        record = v4_input(row, binding, use_images=True)
                        eff_imgs = extract_record_fields(record, binding)[2]
                        bundle.check_visual_input(
                            row["id"],
                            dict(row, effectiveImages=eff_imgs, effectiveBinding=visual_binding(ds, binding)),
                        )
                        if row.get("effectiveBinding"):
                            record["recordedBinding"] = row["effectiveBinding"]
                        if "effectiveImages" in row:
                            record["expectedImages"] = row["effectiveImages"]
                        entry = await _extract_single_v4_m1(
                            compiled=profile,
                            record=record,
                            model_client=client,
                            planning_release=planning_release,
                            use_images=True,
                            strict_image_faults=True,
                        )
                        observed = _compact_v4_semantic_result(entry["result"])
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
