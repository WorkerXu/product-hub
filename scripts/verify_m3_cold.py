"""Three independent cold ledgers with a strict v2 replay of fictional input."""
import argparse
import asyncio
from contextlib import closing
import hashlib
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
from product_intel import v4_scheduler
from product_intel.mock_model import MockModelTransport
from product_intel.model_client import ModelClient
from product_intel.replay_bundle import ReplayBundle
from product_intel.service import ProductIntelService
from product_intel.v4_export import export_v4_group_index_from_sqlite, result_to_prediction_record
from product_intel.v4_ledger import commit_v4_chunk
from product_intel.v4_m2_release import load_m2_release
from product_intel.v4_profile import import_v4_bundle_to_store, load_v4_bundle_from_dir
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


class Local(MockModelTransport):
    async def handle_async_request(self, request):
        if request.method == "GET":
            model = DEFAULT_MODEL_9B if request.url.host == "primary" else DEFAULT_MODEL_4B
            return httpx.Response(200, json={"data": [{"id": model}]})
        return await super().handle_async_request(request)


def expose(source, records, offset):
    with closing(source._connect()) as db, db:
        db.executemany("""INSERT INTO emitted_records
            (id,run_id,rule_id,rule_name,node_id,dataset_name,record_index,payload_json,deliveries_json,emitted_at)
            VALUES(?,'run','rule','name','node',?,?,?,'[]','2026-01-01T00:00:00Z')""",
            [(r["id"], DATASET, i, json.dumps(r["payload"], ensure_ascii=False))
             for i, r in enumerate(records, offset)])


async def run(out, release_path, mode):
    folder = out / mode
    folder.mkdir()
    order = ids(mode)
    record = mode == "B"
    path = out / "events.db"
    bundle = ReplayBundle.open_for_record(path) if record else ReplayBundle.open_readonly(path, verify=True)
    rows = [fictional(i) for i in order] if record else bundle.load_frozen_input_records(record_ids=order)
    assert [r["id"] for r in rows] == order
    source = DesktopStore(folder / "source")
    transport = Local()
    svc = ProductIntelService(folder, desktop_store=source, transport=transport)
    store = svc.store
    profile, compiled = import_v4_bundle_to_store(store, load_v4_bundle_from_dir(lexicon_dir=LEX), import_vocab=False)
    pid = profile["id"]
    release = load_m2_release(release_path, profile=compiled)
    assert release.release_digest == "9198399ff76d3c65aae29520fa2a78c8687ba7e6caaa8fc26454dcd143608f5e"
    commit_v4_chunk(store, profile_id=pid, profile_version=compiled.profile_version,
                    items=[], m2_release=release, seed_declared_groups=True)
    store.update_settings(dict(engineMode="v4",
                               defaultModel=dict(baseUrl="http://primary/v1", model=DEFAULT_MODEL_9B),
                               advancedModel=dict(enabled=True, enableThinking=False,
                                                  baseUrl="http://secondary/v1", model=DEFAULT_MODEL_4B)))
    for binding in store.list_bindings():
        store.update_binding(binding["id"], dict(autoTrigger=binding["datasetName"] == DATASET))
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
        if mode == "I":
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
            result = await svc.process_batch(profile_id=pid, engine="v4", concurrency=8 if mode == "P" else 1,
                                             items=[dict(recordId=r["id"], sourceDataset=DATASET,
                                                         item=r["payload"], ruleId="rule") for r in rows])
            assert result["succeededItems"] == 100, (result["status"], result.get("reason"))
            assert [r["recordId"] for r in result["items"]] == order
    assert started == order and sorted(finished) == sorted(order)
    if mode == "P":
        assert finished != order
    committed = [rid for b in blocks for rid, status in zip(b["ids"], b["outcomes"]) if status == "ok"]
    assert committed == order
    if record:
        bundle.seal_manifest(expected_record_ids=order)
    else:
        assert not transport.call_count
    write(folder / "order.json", dict(started=started, finished=finished, blocks=blocks))
    with store._borrow_readonly_conn() as db:
        saved = db.execute("SELECT * FROM pi_items ORDER BY rowid").fetchall()
        assert [r["source_record_id"] for r in saved] == order
        assert not db.execute("SELECT 1 FROM pi_v4_inbox WHERE kind IN ('debt','execution','queued')").fetchone()
    predictions = []
    absent = 0
    for row in saved:
        category = row["routed_category"]
        attrs = json.loads(row["attributes_json"])
        branch = compiled.branches_by_category[category]
        absent += len(set(branch.effective_attrs_by_code) - set(attrs))
        predictions.append(result_to_prediction_record(dict(recordId=row["source_record_id"], category=category,
                           status=row["last_attempt_status"], attributes=attrs, groups=json.loads(row["groups_json"]))))
    with (folder / "predictions.jsonl").open("w") as f:
        for pred in predictions:
            print(json.dumps(pred, ensure_ascii=False), file=f)
    index = export_v4_group_index_from_sqlite(store.db_path, profile_id=pid, out_json_path=folder / "groups.json")
    ledger = score_a10(export_ledger_snapshot_from_sqlite(store.db_path, profile_id=pid))
    assert ledger["status"] == "pass" and index["memberships"]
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
    args = parser.parse_args()
    out = args.work_dir
    if args.mode:
        asyncio.run(run(out, args.m2_release, args.mode))
        return
    out.mkdir(mode=0o700)
    write(out / "expected.json", {mode: ids(mode) for mode in "BIP"})
    predictions = {}
    for seed, mode in enumerate("BIP"):
        subprocess.run([sys.executable, *sys.argv, "--mode", mode], check=True,
                       env=dict(os.environ, PYTHONHASHSEED=str(seed)))
        path = out / mode / "predictions.jsonl"
        raw_ids = [json.loads(line)["record_id"] for line in path.read_text().splitlines()]
        assert raw_ids == ids(mode) and len(set(raw_ids)) == 100 and set(raw_ids) == set(ids("B"))
        predictions[mode] = load_predictions_jsonl(path)
    lexicon = load_lexicon(LEX)
    for name, mode in (("A8", "I"), ("A9", "P")):
        report = score_a8_or_a9(name, predictions["B"], predictions[mode], ids("B"), lexicon)
        write(out / (name + ".json"), report)
        assert report["passed"] and report["comparable_attributes"]
        print(name, report["consistent_attributes"], report["comparable_attributes"])


if __name__ == "__main__":
    main()
