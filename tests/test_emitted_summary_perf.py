"""Regression tests for indexed emitted_data_summary() and non-blocking bootstrap stats."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path

from fastapi.testclient import TestClient

from backend.server import create_desktop_app
from backend.store import DesktopStore


def _minimal_code_flow(name: str) -> dict:
    return {
        "kind": "code_flow",
        "version": "1.0",
        "name": name,
        "description": "summary test flow",
        "entryCode": "def run(ctx):\n    return {'ok': True}\n",
        "inputs": [],
        "outputs": [],
        "requiredSecrets": [],
        "sharedModules": [],
        "dependsOn": [],
        "autoTriggerOnUpstream": False,
        "timeoutSeconds": 60,
        "browserMode": "none",
    }


def test_emitted_data_summary_accuracy_and_invalidation(tmp_path: Path) -> None:
    store = DesktopStore(tmp_path)
    rule_a = store.save_rule(_minimal_code_flow("标准库同步 A"), runtime_id="rt_none")
    rule_b = store.save_rule(_minimal_code_flow("行情同步 B"), runtime_id="rt_none")

    store.record_emitted_items(
        run_id="run_a1",
        rule_id=rule_a["id"],
        rule_name=rule_a["name"],
        schedule_id=None,
        trigger_source="manual",
        node_id="code_emit",
        dataset_name="std_products",
        items=[{"record_key": "k1", "title": "Watch 1"}, {"record_key": "k2", "title": "Watch 2"}],
        business_keys=["k1", "k2"],
        dedup_scope="dataset",
    )
    res_b = store.record_emitted_items(
        run_id="run_b1",
        rule_id=rule_b["id"],
        rule_name=rule_b["name"],
        schedule_id=None,
        trigger_source="manual",
        node_id="code_emit",
        dataset_name="lxa_products",
        items=[{"record_key": "m1", "title": "Bag 1"}],
        business_keys=["m1"],
        dedup_scope="dataset",
    )

    summary = store.emitted_data_summary()
    assert summary["stats"]["totalRecords"] == 3
    assert summary["stats"]["todayRecords"] == 3
    assert summary["stats"]["datasetCount"] == 2
    assert summary["stats"]["deliveryErrorCount"] == 0
    assert {r["ruleName"] for r in summary["ruleOptions"]} == {"标准库同步 A", "行情同步 B"}
    assert {d["datasetName"]: d["count"] for d in summary["datasetOptions"]} == {
        "std_products": 2,
        "lxa_products": 1,
    }

    # Filtered dataset_name query reuses summary count cleanly and matches exact rows
    ds_page = store.query_emitted_records(dataset_name="std_products", limit=10)
    assert ds_page["total"] == 2
    assert len(ds_page["records"]) == 2
    assert ds_page["stats"]["totalRecords"] == 3

    flow_page = store.query_emitted_records(rule_id=rule_a["id"], limit=1, offset=1)
    assert flow_page["total"] == 2
    assert [r["ruleId"] for r in flow_page["records"]] == [rule_a["id"]]
    assert store.query_emitted_records(rule_id=rule_a["id"], dataset_name="lxa_products")["total"] == 0

    with closing(store._connect()) as conn:
        for dataset_name, index_name in (
            (None, "idx_emitted_records_rule_time"),
            ("std_products", "idx_emitted_records_rule_ds_time"),
        ):
            where, params = store._build_emitted_where(rule_id=rule_a["id"], dataset_name=dataset_name)
            plan = conn.execute(
                f"EXPLAIN QUERY PLAN SELECT * FROM emitted_records {where} "
                "ORDER BY emitted_at DESC, record_index DESC LIMIT 40 OFFSET 0",
                params,
            ).fetchall()
            details = [row["detail"] for row in plan]
            assert any(index_name in detail for detail in details)
            assert not any("TEMP B-TREE" in detail for detail in details)

    # Delivery error update invalidates summary cache immediately
    rec_b_id = res_b["recordIds"][0]
    store.append_record_delivery(rec_b_id, {"targetId": "t1", "status": "error", "error": "boom"})
    after_err = store.emitted_data_summary()
    assert after_err["stats"]["deliveryErrorCount"] == 1

    # Rule rename invalidates summary cache so ruleOptions reflects updated ruleName
    renamed_wf = {**rule_a["workflow"], "id": rule_a["id"], "name": "标准库同步 A（更名）"}
    store.save_rule(renamed_wf, runtime_id="rt_none")
    after_rename = store.emitted_data_summary()
    assert any(r["ruleName"] == "标准库同步 A（更名）" for r in after_rename["ruleOptions"])

    # Deleted rule falls back to stored rule_name in emitted_records
    store.delete_rule(rule_b["id"])
    after_del_rule = store.emitted_data_summary()
    assert any(r["ruleId"] == rule_b["id"] and r["ruleName"] == "行情同步 B" for r in after_del_rule["ruleOptions"])

    # Deleting emitted records invalidates summary cache immediately
    deleted = store.delete_emitted_records(dataset_name="std_products")
    assert deleted == 2
    after_del_rec = store.emitted_data_summary()
    assert after_del_rec["stats"]["totalRecords"] == 1
    assert after_del_rec["stats"]["datasetCount"] == 1


def test_desktop_bootstrap_and_datasets_use_fast_summary(tmp_path: Path) -> None:
    app = create_desktop_app(data_dir=tmp_path)
    with TestClient(app) as client:
        store: DesktopStore = app.state.desktop_store
        rule = store.save_rule(_minimal_code_flow("快路径验证"), runtime_id="rt_none")
        store.record_emitted_items(
            run_id="run_fast_1",
            rule_id=rule["id"],
            rule_name=rule["name"],
            schedule_id=None,
            trigger_source="manual",
            node_id="code_emit",
            dataset_name="fast_ds",
            items=[{"record_key": "r1", "v": 1}],
            business_keys=["r1"],
            dedup_scope="dataset",
        )

        boot = client.get("/desktop/bootstrap")
        assert boot.status_code == 200
        body = boot.json()
        assert body["dataStats"]["totalRecords"] == 1
        assert body["dataStats"]["datasetCount"] == 1
        assert any(r["id"] == rule["id"] for r in body["rules"])

        ds_resp = client.get("/desktop/product-intel/datasets")
        assert ds_resp.status_code == 200
        assert any(d["datasetName"] == "fast_ds" and d["count"] == 1 for d in ds_resp.json()["datasets"])
