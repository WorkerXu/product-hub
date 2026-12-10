"""Regression tests for SQLite cache pinning/unlimited cap and Code Flow read-only dataset queries."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from backend.code_flow_runner import CodeFlowRunner
from backend.store import DesktopStore
from geefox_actuator.engine.nodes.cache_nodes import (
    _SqliteCacheBackend,
    _parse_max_entries,
    ensure_sqlite_cache_schema,
)
from geefox_actuator.node_manager import NodeManagerStore


def test_parse_max_entries_supports_unlimited_zero() -> None:
    assert _parse_max_entries(None) == 0
    assert _parse_max_entries("") == 0
    assert _parse_max_entries(0) == 0
    assert _parse_max_entries(-5) == 0
    assert _parse_max_entries(50) == 100
    assert _parse_max_entries(250_000) == 250_000


def test_sqlite_cache_unlimited_and_pinned_eviction_protection(tmp_path: Path) -> None:
    async def _run() -> None:
        # 1. Unlimited mode (max_entries=0): never evicts even > 150 rows.
        unlimited = _SqliteCacheBackend(tmp_path / "unlimited.db", max_entries=0)
        for idx in range(160):
            await unlimited.set(f"geefox:k:{idx}", idx, ttl_seconds=0)
        with sqlite3.connect(tmp_path / "unlimited.db") as conn:
            assert conn.execute("SELECT COUNT(*) FROM cache_entries").fetchone()[0] == 160

        # 2. Bounded mode (max_entries=100): pinned entries survive heavy unpinned writes,
        # and TTL entries are evicted before permanent unpinned entries.
        bounded = _SqliteCacheBackend(tmp_path / "bounded.db", max_entries=100)
        await bounded.set("geefox:state:series_catalog", ["s1", "s2"], ttl_seconds=0, pinned=True)
        await bounded.set("geefox:checkpoint:wf1:cursor", {"pos": 42}, ttl_seconds=0, pinned=True)

        # Insert 60 temporary TTL keys + 80 permanent unpinned keys (> 100 unpinned cap).
        for idx in range(60):
            await bounded.set(f"geefox:tmp:{idx}", idx, ttl_seconds=3600, pinned=False)
        for idx in range(80):
            await bounded.set(f"geefox:perm:{idx}", idx, ttl_seconds=0, pinned=False)

        found_cat, val_cat, _ = await bounded.get("geefox:state:series_catalog")
        found_chk, val_chk, _ = await bounded.get("geefox:checkpoint:wf1:cursor")
        assert found_cat is True and val_cat == ["s1", "s2"]
        assert found_chk is True and val_chk == {"pos": 42}

        with sqlite3.connect(tmp_path / "bounded.db") as conn:
            unpinned_cnt = conn.execute("SELECT COUNT(*) FROM cache_entries WHERE pinned = 0").fetchone()[0]
            pinned_cnt = conn.execute("SELECT COUNT(*) FROM cache_entries WHERE pinned = 1").fetchone()[0]
            perm_surviving = conn.execute(
                "SELECT COUNT(*) FROM cache_entries WHERE k LIKE 'geefox:perm:%'"
            ).fetchone()[0]
            tmp_surviving = conn.execute(
                "SELECT COUNT(*) FROM cache_entries WHERE k LIKE 'geefox:tmp:%'"
            ).fetchone()[0]
        assert pinned_cnt == 2
        assert unpinned_cnt == 100
        # All 80 permanent unpinned keys should survive while 40 of 60 TTL keys are evicted first.
        assert perm_surviving == 80
        assert tmp_surviving == 20

    asyncio.run(_run())


def test_legacy_sqlite_cache_schema_upgrade_pins_checkpoints(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE cache_entries (k TEXT PRIMARY KEY, v TEXT NOT NULL, expires_at REAL, updated_at REAL NOT NULL DEFAULT 0)"
        )
        conn.execute(
            "INSERT INTO cache_entries (k, v, expires_at, updated_at) VALUES (?, ?, NULL, 100.0)",
            ("geefox:checkpoint:wf_x:cursor", '{"_t":"j","v":{"p":1}}'),
        )
        conn.execute(
            "INSERT INTO cache_entries (k, v, expires_at, updated_at) VALUES (?, ?, NULL, 100.0)",
            ("geefox:dataset:prod:abc", '{"_t":"j","v":true}'),
        )
        ensure_sqlite_cache_schema(conn)
        rows = dict(conn.execute("SELECT k, pinned FROM cache_entries").fetchall())
    assert rows["geefox:checkpoint:wf_x:cursor"] == 1
    assert rows["geefox:dataset:prod:abc"] == 0


def test_code_flow_persistent_kv_survives_cache_cap_and_datasets_read_all(tmp_path: Path) -> None:
    async def _run() -> None:
        data_dir = tmp_path / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        store = DesktopStore(data_dir)
        nm = NodeManagerStore(data_dir / "artifacts" / "node-manager")
        # Default SQLite cache profile should default to unlimited (maxEntries == 0)
        default_prof = nm.resolve_profile("builtin.cache", "")
        assert default_prof["values"]["maxEntries"] == 0

        # Force a small cap (100) to prove persistent ctx.kv & ctx.checkpoint still cannot be evicted.
        nm.save_profile(
            "builtin.cache",
            default_prof["id"],
            name=default_prof["name"],
            values={**default_prof["values"], "maxEntries": 100},
            is_default=True,
        )

        runner = CodeFlowRunner(store=store, node_manager=nm)

        wf_seed: dict[str, Any] = {
            "kind": "code_flow",
            "version": "1.0",
            "id": "wf_seed",
            "name": "Seed State and Dataset",
            "entryCode": (
                "def run(ctx):\n"
                "    ctx.kv.set('shared_state', 'catalog', [{'id': i} for i in range(5)])\n"
                "    ctx.checkpoint.set('sync_cursor', {'cursor': 'series:1'})\n"
                "    ctx.emit('lxa_series', [{'record_key': f'series:{i}', 'series_id': i, 'category_id': 1, 'brand_id': 2, 'name': f'S{i}'} for i in range(1, 6)], mode='full', business_key='record_key')\n"
                "    return {'seeded': 5}\n"
            ),
            "inputs": [],
            "outputs": [{"datasetName": "lxa_series", "businessKeyField": "record_key"}],
            "browserMode": "none",
        }
        res_seed = await runner.run(wf_seed, rule_id="wf_seed", rule_name="Seed")
        assert res_seed.status == "completed", res_seed.error

        # Write 150 dedupe keys + 20 TTL cache entries to trigger eviction under maxEntries=100.
        wf_pressure: dict[str, Any] = {
            "kind": "code_flow",
            "version": "1.0",
            "id": "wf_pressure",
            "name": "Cache Pressure",
            "entryCode": (
                "def run(ctx):\n"
                "    ctx.dedupe.commit('big_dedupe', [f'k{i}' for i in range(150)])\n"
                "    for i in range(20):\n"
                "        ctx.kv.set('tmp_cache', f't{i}', i, ttl_seconds=600)\n"
                "    cat = ctx.kv.get('shared_state', 'catalog', [])\n"
                "    chk = ctx.checkpoint.get('sync_cursor', {}, namespace='checkpoint:wf_seed')\n"
                "    rows = ctx.datasets.read_all('lxa_series', page_size=2)\n"
                "    return {'catLen': len(cat), 'chk': chk, 'datasetCount': len(rows), 'firstKey': rows[0]['record_key']}\n"
            ),
            "inputs": [],
            "outputs": [],
            "browserMode": "none",
        }
        res_pressure = await runner.run(wf_pressure, rule_id="wf_pressure", rule_name="Pressure")
        assert res_pressure.status == "completed", res_pressure.error
        assert res_pressure.result["catLen"] == 5
        assert res_pressure.result["chk"] == {"cursor": "series:1"}
        assert res_pressure.result["datasetCount"] == 5
        assert res_pressure.result["firstKey"] == "series:1"

    asyncio.run(_run())
