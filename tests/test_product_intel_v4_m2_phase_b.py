"""Phase B regression tests: S3 writer reuse & WAL checkpoints, S5 FastAPI pagination & indexes,
3.0.8 equivalence loading, and V4 scale driver entrypoints.
"""

from __future__ import annotations

import asyncio
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from typing import Any

from fastapi import FastAPI
import httpx
import pytest

from backend.product_intel_routes import create_product_intel_router
from product_intel.offline_eval import main as offline_eval_main
from product_intel.service import ProductIntelService
from product_intel.store import ProductIntelStore
from product_intel.v4_engine import finalize_and_persist_v4_chunk
from product_intel.v4_ledger import commit_v4_chunk
from product_intel.v4_m2_release import (
    V4M2ReleaseError,
    build_base_m2_release_from_lexicon,
    compile_m2_release,
)
from product_intel.v4_profile import (
    DEFAULT_V4_PROFILE_DIR,
    compile_v4_bundle,
    import_v4_bundle_to_store,
    load_v4_bundle_from_dir,
)
from product_intel.v4_scale_bench import (
    collect_s3_explain_query_plans,
    collect_s5_explain_query_plans,
    measure_s5_pagination_fastapi,
    seed_v4_scale_groups_db,
)
from tools.attr_eval.adapter_product_intel import export_ledger_snapshot_from_sqlite
from tools.attr_eval.score import score_a10


def _make_v4_item(
    *,
    compiled: Any,
    record_id: str,
    category: str,
    attributes: dict[str, Any],
    dataset: str = "ds_phase_b",
) -> dict[str, Any]:
    br = compiled.branches_by_category[category]
    title = " ".join(str(v.get("value") or "") for v in attributes.values() if isinstance(v, dict))
    return {
        "result": {
            "recordId": record_id,
            "sourceDataset": dataset,
            "status": "ok",
            "category": category,
            "attributes": attributes,
            "groups": {},
            "oovEvidences": [],
            "matchedNodePath": [
                {"nodeId": compiled.root_node_id, "name": "root", "depth": 0},
                {"nodeId": br.node_id, "name": br.name, "depth": 1},
            ],
            "calls": {"calls9bText": 0, "calls9bVisual": 0, "calls4b": 0, "calls4bText": 0, "calls4bImage": 0},
            "spanStats": {"checked": len(attributes), "directHit": len(attributes), "fallbackHit": 0, "rejected": 0, "byAttr": {}},
            "contentHash": f"hash_{record_id}",
            "latencyMs": 1.0,
            "trace": {"engine": "v4", "route": {"method": "cpu", "category": category}, "extract": {}},
        },
        "fieldTexts": {"title": title},
        "images": [],
        "binding": None,
        "sourceRevision": "rev_1",
        "m1SemanticDigest": None,
    }


def test_v308_equivalence_release_compilation_and_strict_hierarchy_guard() -> None:
    base_doc = {
        "schemaVersion": "v4_m2_release.v1",
        "releaseId": "rel_308_guard_test",
        "lexiconDir": "docs/attr-vocab/v3.0.8",
        "lexiconVersion": "3.0.8",
        "equivalenceTablePath": "docs/attr-vocab/v3.0.8/equivalence.json",
        "equivalenceTableSha256": "94e96f4563b04c1d60a50bfff4b287e071c05b0fdb8a85e367090d6757773678",
        "approvedRules": [],
        "declaredGroups": [],
    }
    # Without explicit exception, hierarchy edge in 3.0.8 concepts.json MUST be rejected
    with pytest.raises(V4M2ReleaseError, match="hierarchy collapse"):
        compile_m2_release(base_doc)

    # With explicit config-driven grandfathered pair, all 594 equivalence groups compile cleanly
    ok_doc = {
        **base_doc,
        "allowedEquivalenceExceptions": [["shape_rectangular", "shape_rectangle"]],
    }
    rel = compile_m2_release(ok_doc)
    assert rel.lexicon_version == "3.0.8"
    assert len(rel.equivalence_map) >= 739
    assert rel.resolve_representative_concept_id("shape_rectangular") == "shape_rectangle"


def test_s3_reused_writer_connection_controlled_wal_checkpoints_and_rollback(tmp_path: Path) -> None:
    store = ProductIntelStore(tmp_path / "wal_store")
    store.configure_v4_writer(synchronous="FULL", checkpoint_interval_chunks=2)
    bundle = load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR)
    profile, compiled = import_v4_bundle_to_store(store, bundle, import_vocab=False)
    rel = build_base_m2_release_from_lexicon(compiled.lexicon, profile=compiled, release_id="rel_wal_1")

    cat = next(c for c, b in compiled.branches_by_category.items() if not b.terminal)
    # Chunk 1: opens persistent writer connection
    e1 = [_make_v4_item(compiled=compiled, record_id=f"r1_{i}", category=cat, attributes={"model_code": {"code": "model_code", "status": "ok", "rawValue": f"MC-1-{i}", "value": f"MC-1-{i}", "parsedValue": f"MC-1-{i}", "source": "structured", "sourceField": "model_code", "span": f"MC-1-{i}"}}) for i in range(4)]
    _, st1 = finalize_and_persist_v4_chunk(
        compiled=compiled, extracted_entries=e1, m2_release=rel, store=store, persist_result=True, compact_trace=True, seed_declared_groups=True
    )
    conn_ref = store._v4_writer_conn
    assert conn_ref is not None
    assert "walCheckpoints" not in st1

    # Chunk 2: reuses the EXACT same SQLite connection object and triggers periodic PASSIVE checkpoint
    e2 = [_make_v4_item(compiled=compiled, record_id=f"r2_{i}", category=cat, attributes={"model_code": {"code": "model_code", "status": "ok", "rawValue": f"MC-2-{i}", "value": f"MC-2-{i}", "parsedValue": f"MC-2-{i}", "source": "structured", "sourceField": "model_code", "span": f"MC-2-{i}"}}) for i in range(4)]
    _, st2 = finalize_and_persist_v4_chunk(
        compiled=compiled, extracted_entries=e2, m2_release=rel, store=store, persist_result=True, compact_trace=True, seed_declared_groups=False
    )
    assert store._v4_writer_conn is conn_ref
    assert len(st2.get("walCheckpoints") or []) == 1
    assert st2["walCheckpoints"][0]["mode"] == "PASSIVE"

    # Rollback test on persistent connection leaves zero partial changes
    e_bad = [_make_v4_item(compiled=compiled, record_id="r_bad", category=cat, attributes={"model_code": {"code": "model_code", "status": "ok", "rawValue": "MC-BAD", "value": "MC-BAD", "parsedValue": "MC-BAD", "source": "structured", "sourceField": "model_code", "span": "MC-BAD"}})]
    res_bad, _ = finalize_and_persist_v4_chunk(
        compiled=compiled, extracted_entries=e_bad, m2_release=rel, store=None, persist_result=False
    )

    def _boom(_conn: sqlite3.Connection) -> None:
        raise RuntimeError("injected rollback failure")

    with pytest.raises(RuntimeError, match="injected rollback failure"):
        commit_v4_chunk(
            store,
            profile_id=profile["id"],
            profile_version=1,
            items=[{"result": res_bad[0], "fieldTexts": {"title": "MC-BAD"}, "images": []}],
            m2_release=rel,
            inject_error_hook=_boom,
        )

    # Final TRUNCATE checkpoint shrinks WAL to 0 and A10 passes with 0 drift
    cp_end = store.close_v4_writer(checkpoint_truncate=True)
    assert cp_end is not None
    assert cp_end["walBytesAfter"] == 0
    assert store._v4_writer_conn is None

    a10 = score_a10(export_ledger_snapshot_from_sqlite(store.db_path, profile_id=profile["id"]))
    assert a10["status"] == "pass"
    assert a10["drift_groups"] == 0
    assert a10["material_conflict_groups"] == 0
    assert a10["missing_groups"] == 0


def test_s5_fastapi_single_txn_materialized_hitcount_totals_and_covering_plans(tmp_path: Path) -> None:
    store = ProductIntelStore(tmp_path / "s5_store")
    bundle = load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR)
    profile, compiled = import_v4_bundle_to_store(store, bundle, import_vocab=False)
    pid = profile["id"]

    seed_info = seed_v4_scale_groups_db(
        store,
        profile_id=pid,
        target_groups=400,
        seed=20261213,
        hot_alias_count=20,
        hot_obs_count=120,
    )
    assert seed_info["groupsAfter"] == 400

    # Verify covering index plans exist for status != 'merged', status='active', status='pending', scopeKey
    s5_plans = collect_s5_explain_query_plans(
        store, pid, largest_attr="model_code", sample_scope=seed_info["largestScopeKey"]
    )
    for k in (
        "page_exclude_merged_deep_offset",
        "page_largest_attr_middle",
        "page_status_active",
        "page_status_pending",
        "page_scope_exclude_merged",
        "page_scope_and_status_active",
        "query_q_groups_covering",
        "query_q_aliases_covering",
    ):
        assert any("COVERING INDEX" in ln for ln in s5_plans[k]), f"{k} not using covering index: {s5_plans[k]}"

    s3_plans = collect_s3_explain_query_plans(store, pid)
    for k in ("pi_items_batch_lookup", "pi_item_observations_batch_lookup", "pi_attr_groups_unique_lookup", "pi_attr_aliases_unique_lookup"):
        assert any("SEARCH" in ln for ln in s3_plans[k]), f"S3 {k} not using index SEARCH: {s3_plans[k]}"

    # Verify V4 /groups path executes ZERO `COUNT(DISTINCT` SQL statements!
    traced_sql: list[str] = []
    orig_open_ro = store._open_readonly_conn

    def _traced_open_ro() -> sqlite3.Connection:
        c = orig_open_ro()
        c.set_trace_callback(traced_sql.append)
        return c

    store._open_readonly_conn = _traced_open_ro  # type: ignore[method-assign]
    try:
        s5_rep = asyncio.run(measure_s5_pagination_fastapi(store, pid, page_size=25, trials=3))
    finally:
        store._open_readonly_conn = orig_open_ro  # type: ignore[method-assign]

    assert not any("COUNT(DISTINCT" in sql.upper() for sql in traced_sql), "V4 /groups must NOT run live COUNT(DISTINCT)"
    assert s5_rep["finalGroupCount"] == 400
    assert s5_rep["cases"]["hotAliasPage"]["verifiedFullAliases"] is True
    assert s5_rep["cases"]["hotAliasPage"]["returnedAliasesTotal"] >= 20
    assert s5_rep["cases"]["queryZeroHit"]["reportedTotal"] == 0
    assert s5_rep["cases"]["queryHighFreq"]["reportedTotal"] > 0

    # Verify brand-scoped alias pointing to parentless shared style group is STILL found by q + scopeKey=""!
    with store._lock, closing(store._connect()) as conn, conn:
        conn.execute(
            """
            INSERT INTO pi_attr_groups (
                id, profile_id, attr_code, scope_key, group_code, canonical_name,
                status, hit_count, natural_key_json, value_type, version, created_at, updated_at
            ) VALUES ('grp_shared_style_q', ?, 'bag_style', '', 'SHARED_STYLE_Q', 'SHARED_TOTE',
                      'active', 3, '["bag_style",[],"coarse","c_tote"]', 'coarse', 1, '2026-01-01', '2026-01-01')
            """,
            (pid,),
        )
        conn.execute(
            """
            INSERT INTO pi_attr_aliases (
                id, profile_id, attr_code, scope_key, group_id,
                raw_alias, normalized_alias, source, hit_count, created_at
            ) VALUES ('als_shared_style_q', ?, 'bag_style', 'brand:brand_x', 'grp_shared_style_q',
                      'BRAND_X_NICK_UNIQUE', 'brand_x_nick_unique', 'nickname', 3, '2026-01-01')
            """,
            (pid,),
        )
    page_q = store.list_groups_page(profile_id=pid, scope_key="", query="BRAND_X_NICK_UNIQUE", limit=50, offset=0)
    assert page_q["total"] == 1
    assert page_q["groups"][0]["id"] == "grp_shared_style_q"
    assert page_q["groups"][0]["hitCount"] == 3

    # Verify pi_v4_group_totals stays synced across API create / update status / merge / delete
    g_new = store.create_group(profile_id=pid, attr_code="bag_style", canonical_name="SYNC_TEST_A", status="pending")
    g_new2 = store.create_group(profile_id=pid, attr_code="bag_style", canonical_name="SYNC_TEST_B", status="active")
    store.update_group(g_new["id"], status="active")
    store.merge_groups([g_new2["id"]], g_new["id"])
    store.delete_group(g_new2["id"])
    # Recount actual non-merged via SQL vs pi_v4_group_totals-backed count_groups
    with closing(store._open_readonly_conn()) as rconn:
        actual_cnt = int(
            rconn.execute(
                "SELECT COUNT(*) FROM pi_attr_groups WHERE profile_id = ? AND status != 'merged'",
                (pid,),
            ).fetchone()[0]
        )
        # Note: grp_shared_style_q was inserted via raw SQL above, so adjust +1 expected diff or re-sync
        assert store.count_groups(profile_id=pid, exclude_merged=True) == actual_cnt - 1
    store.close()


def test_v4_scale_driver_cli_s3_tiers_s5_only_and_preseeded_include_chunks(tmp_path: Path) -> None:
    s3_out = tmp_path / "s3_report.json"
    work_dir = tmp_path / "s3_work"
    rc1 = offline_eval_main(
        [
            "--engine",
            "v4",
            "--s3-tier-benchmark",
            "--s3-tiers",
            "120,240",
            "--s3-chunks-per-workload",
            "2",
            "--chunk-size",
            "8",
            "--s5-page-size",
            "20",
            "--s5-trials",
            "2",
            "--work-dir",
            str(work_dir),
            "--include-chunks",
            "--output",
            str(s3_out),
        ]
    )
    assert rc1 == 0
    rep1 = json.loads(s3_out.read_text(encoding="utf-8"))
    assert len(rep1["s3Tiers"]) == 2
    assert rep1["s3Tiers"][1]["actualGroupsStart"] >= 240
    assert rep1["s3Summary"]["allChunksWithin200msCpu"] is True
    assert len(rep1["chunks"]) == 2 * 4 * 2
    assert rep1["s5"]["finalGroupCount"] >= 240
    assert "s3ExplainQueryPlans" in rep1

    # Re-run S5-only benchmark against the pre-seeded work-dir
    s5_out = tmp_path / "s5_report.json"
    rc2 = offline_eval_main(
        [
            "--engine",
            "v4",
            "--s5-benchmark-only",
            "--preseeded-work-dir",
            str(work_dir),
            "--s5-page-size",
            "20",
            "--s5-trials",
            "2",
            "--output",
            str(s5_out),
        ]
    )
    assert rc2 == 0
    rep2 = json.loads(s5_out.read_text(encoding="utf-8"))
    assert rep2["s5"]["finalGroupCount"] >= 240
    assert rep2["s5"]["cases"]["firstPage"]["verifiedExactTotal"] is True

    # Run streaming V4 mock eval against a preseeded DB with --include-chunks & S4 stage breakdown
    jsonl_p = tmp_path / "mini.jsonl"
    with jsonl_p.open("w", encoding="utf-8") as fh:
        for i in range(16):
            fh.write(
                json.dumps(
                    {
                        "id": f"mini_{i:03d}",
                        "datasetName": "xbiao_watch_products",
                        "payload": {"title": f"劳力士 40mm 精钢 黑色 M{i:04d}"},
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
    s4_out = tmp_path / "s4_report.json"
    rc3 = offline_eval_main(
        [
            "--engine",
            "v4",
            "--mode",
            "mock",
            "--records-jsonl",
            str(jsonl_p),
            "--preseeded-work-dir",
            str(work_dir),
            "--work-dir",
            str(tmp_path / "s4_work"),
            "--chunk-size",
            "8",
            "--concurrency",
            "1",
            "--use-secondary",
            "--no-images",
            "--include-chunks",
            "--s5-page-size",
            "20",
            "--s5-trials",
            "2",
            "--output",
            str(s4_out),
        ]
    )
    assert rc3 == 0
    rep3 = json.loads(s4_out.read_text(encoding="utf-8"))
    assert rep3["summary"]["totalRecords"] == 16
    assert len(rep3["chunks"]) == 2
    assert "stageBreakdownCpuSec" in rep3["s4"]
    assert rep3["s4"]["walCheckpoints"]["finalCheckpoint"]["walBytesAfter"] == 0
    assert rep3["s5"]["finalGroupCount"] >= 240
