"""Three independent cold ledgers with fictional input or an existing v2 recording."""
import argparse
import asyncio
from contextlib import closing
import hashlib
from itertools import groupby
import json
import os
from pathlib import Path
import random
import subprocess
import sys
from unittest.mock import patch

import httpx

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.store import DesktopStore
from product_intel import v4_jobs, v4_scheduler
from product_intel.mock_model import MockModelTransport
from product_intel.model_client import ModelClient
from product_intel.replay_bundle import ReplayBundle
from product_intel.service import ProductIntelService
from product_intel.v4_export import export_v4_group_index_from_sqlite, export_v4_predictions_from_sqlite
from product_intel.v4_ledger import commit_v4_chunk
from product_intel.v4_m2_release import load_m2_release
from product_intel.v4_profile import V4_VISUAL_PROFILE_DIR, import_v4_bundle_to_store, load_v4_bundle_from_dir
from product_intel.v4_review_vote import DEFAULT_MODEL_4B, DEFAULT_MODEL_9B
from tools.attr_eval.adapter_product_intel import export_ledger_snapshot_from_sqlite
from tools.attr_eval.lexicon import load_lexicon
from tools.attr_eval.schema import load_predictions_jsonl
from tools.attr_eval.score import score_a8_or_a9, score_a10

DATASET = "std_sku_products"
LEX = Path("docs/attr-vocab/v3.0.9")
SEED = 20261214


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def ids(order):
    result = [f"mock-{i:03}" for i in range(100)]
    if order == "P":
        random.Random(SEED).shuffle(result)
    return result


def fictional(rid):
    n = int(rid[-3:])
    names = ["星海机械腕表 40mm 精钢 黑色", "新月皮革手提包", "云石项链 银", "米色棉质外套",
             "棕色皮革运动鞋", "羊毛围巾"]
    name = names[n % len(names)]
    return dict(id=rid, datasetName=DATASET, payload=dict(title=f"{name} {n}", sku_name=name,
                                                         brand_name="虚构星河", model=f"M{n % 9:03}"))


def visual_fictional(rid):
    # Include structured inputs and every source domain in both 50-item halves.
    index = int(rid[-3:])
    fixtures = [
        ("xbiao_watch_products", dict(
            title="新月腕表", model="XR-171", sex="男士", movement_type="自动机械", movement_model="XY-41",
            case_diameter_raw="40mm", case_thickness_raw="11mm", case_material="精钢", bezel_material="陶瓷",
            crystal_material="蓝宝石水晶玻璃", buckle_type="针扣", water_resistance="50米",
            power_reserve="40小时", functions="日期显示",
        )),
        ("lxa_market_products", dict(title="云环 手提包 2021年", material_name="皮革",
                                     size_class_name="小号", size_name="25×13×9cm")),
        (DATASET, dict(title="繁星 18K白金戒指", properties_map={"圈号": "15号", "金属材质": "18K白金"})),
        ("ahs_unmapped_sku_products", dict(title="云舟 FW21 男士外套", properties_map={"季节": "FW21"})),
        (DATASET, dict(title="云石 运动鞋")),
        (DATASET, dict(title="云霞 羊毛围巾")),
        (DATASET, dict(title="云海", category_name="箱包")),
    ]
    ds, payload = fixtures[(index % 50) // 7 % len(fixtures)]
    return dict(id=rid, datasetName=ds, payload=payload, ruleId="rule", text="虚构附注",
                images=["https://fiction.invalid/" + rid], cacheRefs=[dict(key=rid)])


class Local(MockModelTransport):
    async def handle_async_request(self, request):
        if request.method == "GET" and request.url.path.endswith("/models"):
            model = DEFAULT_MODEL_9B if request.url.host == "primary" else DEFAULT_MODEL_4B
            return httpx.Response(200, json={"data": [{"id": model}]})
        return await super().handle_async_request(request)


class FrozenSource(DesktopStore):
    """Restore v2 explicit inputs alongside the payload at every authoritative read."""

    def __init__(self, folder, rows):
        super().__init__(folder)
        self.inputs = {r["id"]: r for r in rows}

    def _row_to_emitted_record(self, row, *, include_payload=True):
        record = super()._row_to_emitted_record(row, include_payload=include_payload)
        original = self.inputs.get(record["id"])
        if original:
            for key in ("text", "images", "cacheRefs", "expectedImageSha256ByIndex", "effectiveImages"):
                if key in original:
                    record[key] = original[key]
            record["ruleId"] = original.get("ruleId")
        return record


def expose(source, records, offset):
    with closing(source._connect()) as db, db:
        db.executemany("""INSERT INTO emitted_records
            (id,run_id,rule_id,rule_name,node_id,dataset_name,record_index,payload_json,deliveries_json,emitted_at)
            VALUES(?,'run',?,'name','node',?,?,?,'[]','2026-01-01T00:00:00Z')""",
            [(r["id"], r.get("ruleId") or "rule", r["datasetName"], i, json.dumps(r["payload"], ensure_ascii=False))
             for i, r in enumerate(records, offset)])


def by_scope(rows):
    return groupby(rows, key=lambda r: (r["datasetName"], r.get("ruleId")))


async def mixed_incremental(svc, source, folder, pid, rows, attach, use_images):
    first, last = rows[:50], rows[50:]
    expose(source, first, 0)
    offsets = {}
    for (ds, rule), group in by_scope(first):
        batch = list(group)
        key = ds, rule
        offset = offsets.get(key, 0)
        job = await svc.start_dataset_batch(
            profile_id=pid, dataset_name=ds, rule_id=rule, limit=len(batch), offset=offset,
            wait_for_completion=True, concurrency=1, use_images=use_images,
        )
        assert job["processed"] == len(batch), job
        offsets[key] = offset + len(batch)
    with svc.store._borrow_readonly_conn() as db:
        assert db.execute("SELECT COUNT(*) FROM pi_items").fetchone()[0] == 50
    await svc.close()
    svc.store.close()
    svc = ProductIntelService(folder, desktop_store=source, transport=svc._transport)
    attach(svc)
    expose(source, last, 50)
    # Admit in source order before the first automatic catch-up can overtake a callback.
    config = svc.v4.context(pid, use_images=use_images)[2]
    for repeat in range(2):
        for (ds, rule), group in by_scope(last):
            batch = list(group)
            with patch.object(svc.v4, "notify"):
                tickets = svc.on_records_persisted(dataset_name=ds, rule_id=rule,
                    record_ids=[r["id"] for r in batch], items=[r["payload"] for r in batch])
            jid = v4_jobs.admit_next(svc.store, pid, config)
            assert tickets == [jid]
            job = await svc.v4.run(jid, True)
            assert job["processed"] == len(batch)
            if repeat:
                assert job["cacheHitCount"] + job["failed"] == len(batch)
        if use_images:
            await svc.v4.poll()
            await svc.wait_background_jobs(300)
    return svc


async def run(out, release_path, mode, existing=None, profile_json=None, visual=False):
    folder = out / mode
    folder.mkdir()
    order = json.loads((out / "expected.json").read_text())[mode] if existing else ids(mode)
    record = mode == "B" and not existing
    path = existing or out / "events.db"
    bundle = ReplayBundle.open_for_record(path) if record else ReplayBundle.open_readonly(path, verify=True)
    rows = [fictional(i) for i in order] if record else bundle.load_frozen_input_records(record_ids=order)
    assert [r["id"] for r in rows] == order
    if profile_json:
        snapshot = json.loads(profile_json.read_text())
    elif visual:
        snapshot = load_v4_bundle_from_dir(V4_VISUAL_PROFILE_DIR)
    else:
        snapshot = load_v4_bundle_from_dir(lexicon_dir=LEX)
    visual = snapshot["schemaVersion"] == "v4.2"
    if visual and record:
        rows = [visual_fictional(rid) for rid in order]
    use_images = bundle.manifest.get("switches", {}).get("includeImages", True) if visual else True
    source = FrozenSource(folder / "source", rows if visual else [])
    transport = Local()
    svc = ProductIntelService(folder, desktop_store=source, transport=transport)
    store = svc.store
    profile, compiled = import_v4_bundle_to_store(store, snapshot, import_vocab=False)
    pid = profile["id"]
    release = load_m2_release(release_path, profile=compiled)
    assert release.release_digest == "9198399ff76d3c65aae29520fa2a78c8687ba7e6caaa8fc26454dcd143608f5e"
    commit_v4_chunk(store, profile_id=pid, profile_version=compiled.profile_version,
                    items=[], m2_release=release, seed_declared_groups=True)
    models = bundle.manifest.get("models", {})
    store.update_settings(dict(engineMode="v4",
                               defaultModel=dict(baseUrl="http://primary/v1", model=models.get("defaultModel") or models.get("9B", DEFAULT_MODEL_9B)),
                               advancedModel=dict(enabled=True, enableThinking=False,
                                                  baseUrl="http://secondary/v1", model=models.get("advancedModel") or models.get("4B", DEFAULT_MODEL_4B))))
    for binding in store.list_bindings():
        store.update_binding(binding["id"], dict(autoTrigger=binding["datasetName"] in {r["datasetName"] for r in rows}))
    with store._borrow_readonly_conn() as db:
        for table in ("pi_items", "pi_item_observations", "pi_v4_streams", "pi_jobs", "pi_v4_inbox"):
            assert not db.execute("SELECT 1 FROM " + table).fetchone()
        assert not db.execute("SELECT 1 FROM pi_attr_groups WHERE hit_count<>0").fetchone()

    blocks, started, finished = [], [], []
    commit = v4_scheduler.finalize_and_persist_v4_chunk

    def traced(**kwargs):
        result = commit(**kwargs)
        cp = kwargs["checkpoint"]
        blocks.append(dict(kind=cp.run.params["kind"], block=cp.run.block,
                           ids=[p.rid for p in cp.positions], outcomes=result[1]["outcomes"]))
        return result

    def attach(service):
        pool = service.v4.pool
        pool.model = ModelClient(service.store.get_settings(include_secrets=True),
                                 replay_bundle=bundle, transport=transport, pool_transport=True)
        extract = pool.extract

        async def observe(profile, raw, *args, **kwargs):
            started.append(raw["id"])
            if mode == "P" and len(started) % 8 == 1:
                await asyncio.sleep(.04)
            result = await extract(profile, raw, *args, **kwargs)
            finished.append(raw["id"])
            return result
        pool.extract = observe

    attach(svc)
    with patch.object(v4_scheduler, "finalize_and_persist_v4_chunk", traced):
        if mode == "I" and (existing or visual):
            svc = await mixed_incremental(svc, source, folder, pid, rows, attach, use_images)
            store = svc.store
        elif mode == "I":
            expose(source, rows[:50], 0)
            job = await svc.start_dataset_batch(profile_id=pid, dataset_name=DATASET, limit=0, baseline=True,
                                                wait_for_completion=True, concurrency=1)
            assert job["succeeded"] == 50 and started == order[:50], job
            await svc.close()
            store.close()
            svc = ProductIntelService(folder, desktop_store=source, transport=transport)
            store = svc.store
            attach(svc)
            expose(source, rows[50:], 50)
            for _ in range(2):
                tickets = svc.on_records_persisted(dataset_name=DATASET, rule_id="rule", record_ids=order[50:],
                                                   items=[r["payload"] for r in rows[50:]])
                await svc.wait_background_jobs(90)
                assert store.get_job(tickets[0])["status"] == "completed"
            assert store.get_job(tickets[0])["cacheHitCount"] == 50
        else:
            svc.v4.block_size = 17 if mode == "P" else 32
            items = []
            for row in rows:
                item = dict(recordId=row["id"], sourceDataset=row["datasetName"], item=row["payload"],
                            ruleId=row.get("ruleId") if visual else "rule")
                if visual:
                    for key in ("text", "images", "expectedImageSha256ByIndex", "cacheRefs"):
                        if key in row:
                            item[key] = row[key]
                items.append(item)
            result = await svc.process_batch(profile_id=pid, engine="v4", concurrency=8 if mode == "P" else 1,
                                             use_images=use_images, items=items)
            assert result["succeededItems"] + (result["failedItems"] if existing else 0) == 100
            assert [r["recordId"] for r in result["items"]] == order
    assert started[:100] == order and sorted(finished) == sorted(started)
    if mode == "P":
        assert finished != order
    committed = [rid for b in blocks for rid, status in zip(b["ids"], b["outcomes"], strict=True)
                 if status in ("ok", "failed")]
    assert committed[:100] == order
    if record:
        bundle.seal_manifest(expected_record_ids=order)
    else:
        assert not transport.call_count
    write(folder / "order.json", dict(started=started, finished=finished, blocks=blocks))
    with store._borrow_readonly_conn() as db:
        saved = db.execute("SELECT * FROM pi_items ORDER BY rowid").fetchall()
        assert [r["source_record_id"] for r in saved] == order
        failed = {r["source_record_id"] for r in saved if r["last_attempt_status"] == "failed"}
        assert set(started[100:] + committed[100:]) <= failed
        assert not db.execute("SELECT 1 FROM pi_v4_inbox WHERE kind IN ('execution','queued')").fetchone()
        assert {r[0] for r in db.execute("SELECT record_id FROM pi_v4_inbox WHERE kind='debt'")} <= failed
    absent = 0
    for row in saved:
        category = row["routed_category"]
        attrs = json.loads(row["attributes_json"] or "{}")
        if category in compiled.branches_by_category:
            branch = compiled.branches_by_category[category]
            absent += len(set(branch.effective_attrs_by_code) - set(attrs))
    predictions = export_v4_predictions_from_sqlite(
        store.db_path, profile_id=pid, out_path=folder / "predictions.jsonl", expected_record_ids=order,
    )
    index = export_v4_group_index_from_sqlite(store.db_path, profile_id=pid, out_json_path=folder / "groups.json")
    ledger = score_a10(export_ledger_snapshot_from_sqlite(store.db_path, profile_id=pid))
    assert ledger["status"] == "pass" and (existing or index["memberships"])
    write(folder / "a10.json", ledger)
    print(mode, hashlib.sha256("\n".join(started).encode()).hexdigest(),
          "blocks", [len(b["ids"]) for b in blocks if "ok" in b["outcomes"]],
          "failed", sum(r["item_status"] == "FAILED" for r in predictions), "absent", absent, "MISSING",
          sum(v == "MISSING" for r in predictions for v in r["attributes"].values()),
          "memberships", len(index["memberships"]), "A10", ledger["status"])
    await svc.close()
    store.close()
    bundle.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--m2-release", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--mode", choices=list("BIP"))
    parser.add_argument("--bundle", type=Path)
    parser.add_argument("--visual", action="store_true", help="Use the explicit v4.2 profile and synthetic images")
    parser.add_argument("--profile-json", type=Path)
    args = parser.parse_args()
    out = args.work_dir
    if args.mode:
        with patch("socket.socket.connect", side_effect=AssertionError("Network disabled")):
            asyncio.run(run(out, args.m2_release, args.mode, args.bundle, args.profile_json, args.visual))
        return
    out.mkdir(mode=0o700)
    orders = {mode: ids(mode) for mode in "BIP"}
    if args.bundle:
        with closing(ReplayBundle.open_readonly(args.bundle, verify=True)) as bundle:
            original = bundle.manifest["expected_record_ids"]
            if len(original) != 100 or len(set(original)) != 100:
                raise ValueError("Expected a frozen 100-ID manifest")
            shuffled = original.copy()
            random.Random(SEED).shuffle(shuffled)
            orders = dict(B=original, I=original, P=shuffled)
    write(out / "expected.json", orders)
    predictions = {}
    for seed, mode in enumerate("BIP"):
        subprocess.run([sys.executable, *sys.argv, "--mode", mode], check=True,
                       env=dict(os.environ, PYTHONHASHSEED=str(seed)))
        path = out / mode / "predictions.jsonl"
        raw_ids = [json.loads(line)["record_id"] for line in path.read_text().splitlines()]
        assert raw_ids == orders[mode] and len(set(raw_ids)) == 100 and set(raw_ids) == set(orders["B"])
        predictions[mode] = load_predictions_jsonl(path)
    lexicon = load_lexicon(LEX)
    for name, mode in (("A8", "I"), ("A9", "P")):
        a, b = ("I", "B") if name == "A8" else ("B", mode)
        report = score_a8_or_a9(name, predictions[a], predictions[b], orders["B"], lexicon)
        if args.bundle and report["comparable_attributes"] < 30:
            report.update(status="unverifiable", passed=None, verdict="不可核验",
                          reason="可比属性不足 30，双侧无成员的属性不计分母",
                          observed=report["comparable_attributes"], required=30)
        write(out / (name + ".json"), report)
        if not args.bundle:
            assert report["passed"] and report["comparable_attributes"]
        print(name, report["consistent_attributes"], report["comparable_attributes"], report["status"])


if __name__ == "__main__":
    main()
