"""Unit tests proving general-purpose non-browser workflows run cleanly without Chrome."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any

import pytest

from backend.store import DesktopStore
from geefox_actuator.browser.provider import StandardPlaywrightProvider
from geefox_actuator.engine.compiler import workflow_requires_browser
from geefox_actuator.engine.kernel import ActuatorRunner
from geefox_actuator.engine.output_sinks import OutputEmitContext
from geefox_actuator.models.ir import GFlowWorkflow
from geefox_actuator.node_manager import NodeManagerStore


class _MockApiState:
    def __init__(self) -> None:
        self.rows: list[str] = [
            "2026-12-01,100.0,102.5,103.0,99.5,12000",
            "2026-12-02,102.5,104.0,105.0,102.0,15000",
            "2026-12-03,104.0,103.2,106.0,102.8,11000",
        ]


@pytest.fixture()
def mock_stock_http_server():
    state = _MockApiState()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = json.dumps({
                "rc": 0,
                "requestPath": self.path,
                "data": {
                    "code": "600519",
                    "name": "MOCK_STOCK",
                    "klines": list(state.rows),
                },
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}/api/kline?symbol=600519&fqt=1", state
    finally:
        server.shutdown()
        server.server_close()


def _build_full_and_incremental_workflow(api_url: str) -> GFlowWorkflow:
    return GFlowWorkflow.model_validate({
        "version": "1.0",
        "id": "wf_stock_non_browser",
        "name": "Stock Full + Incremental Test",
        "settings": {"browserMode": "none"},
        "inputs": [
            {"name": "syncMode", "type": "string", "default": "full", "required": False},
            {"name": "symbol", "type": "string", "default": "600519", "required": False},
        ],
        "stateSchema": [{"name": "items", "type": "array", "initialValue": []}],
        "nodes": [
            {"id": "start", "slug": "start", "type": "flow.start", "label": "Start", "position": {"x": 80, "y": 160}, "config": {}},
            {
                "id": "read_wm",
                "slug": "read_wm",
                "type": "io.cache",
                "label": "Read Watermark",
                "position": {"x": 320, "y": 160},
                "config": {
                    "profileId": "",
                    "operation": "get",
                    "namespace": "stock_wm",
                    "key": "{{ $input.symbol }}",
                    "hashKey": False,
                },
            },
            {
                "id": "fetch",
                "slug": "fetch",
                "type": "net.http_request",
                "label": "Fetch Stock API",
                "position": {"x": 560, "y": 160},
                "config": {
                    "method": "GET",
                    "url": api_url,
                    "inheritBrowserSession": False,
                    "responseType": "json",
                },
            },
            {
                "id": "parse",
                "slug": "parse",
                "type": "code.script",
                "label": "Parse & Filter Klines",
                "position": {"x": 800, "y": 160},
                "config": {
                    "runtime": "purePython",
                    "args": [
                        {"key": "payload", "value": "{{ fetch.json }}"},
                        {"key": "watermark", "value": "{{ read_wm.value }}"},
                        {"key": "syncMode", "value": "{{ $input.syncMode }}"},
                        {"key": "symbol", "value": "{{ $input.symbol }}"},
                    ],
                    "code": """
def run(ctx):
    payload = ctx.args.get("payload") or {}
    data = payload.get("data") or {}
    symbol = str(ctx.args.get("symbol") or data.get("code") or "")
    sync_mode = str(ctx.args.get("syncMode") or "incremental")
    watermark = str(ctx.args.get("watermark") or "")
    rows = []
    latest = watermark
    for line in data.get("klines") or []:
        parts = str(line).split(",")
        if len(parts) < 6:
            continue
        trade_date = parts[0]
        if trade_date > latest:
            latest = trade_date
        if sync_mode == "incremental" and watermark and trade_date < watermark:
            continue
        rows.append({
            "record_key": f"{symbol}:{trade_date}",
            "symbol": symbol,
            "trade_date": trade_date,
            "open": float(parts[1]),
            "close": float(parts[2]),
            "high": float(parts[3]),
            "low": float(parts[4]),
            "volume": int(float(parts[5])),
        })
    return {"items": rows, "count": len(rows), "latestWatermark": latest}
""",
                },
            },
            {
                "id": "dedup",
                "slug": "dedup",
                "type": "io.cache",
                "label": "Dedup Seen Rows",
                "position": {"x": 1040, "y": 160},
                "config": {
                    "profileId": "",
                    "operation": "filterNew",
                    "namespace": "stock_rows",
                    "items": {"$kind": "ref", "path": "parse.items"},
                    "itemKeyExpr": "record_key",
                    "writeMode": "markImmediately",
                    "ttlSeconds": "0",
                },
            },
            {
                "id": "emit",
                "slug": "emit",
                "type": "output.emit",
                "label": "Emit Stock Rows",
                "position": {"x": 1280, "y": 160},
                "config": {
                    "source": {"$kind": "ref", "path": "dedup.freshItems"},
                    "datasetName": "stock_kline_daily",
                    "outputTargets": ["local_db"],
                    "dedupeKey": "record_key",
                },
            },
            {
                "id": "save_wm",
                "slug": "save_wm",
                "type": "io.cache",
                "label": "Save Watermark",
                "position": {"x": 1520, "y": 160},
                "config": {
                    "profileId": "",
                    "operation": "set",
                    "namespace": "stock_wm",
                    "key": "{{ $input.symbol }}",
                    "value": "{{ parse.latestWatermark }}",
                    "hashKey": False,
                    "ttlSeconds": "0",
                },
            },
        ],
        "edges": [
            {"id": "e1", "source": "start", "target": "read_wm"},
            {"id": "e2", "source": "read_wm", "target": "fetch"},
            {"id": "e3", "source": "fetch", "target": "parse"},
            {"id": "e4", "source": "parse", "target": "dedup"},
            {"id": "e5", "source": "dedup", "target": "emit"},
            {"id": "e6", "source": "emit", "target": "save_wm"},
        ],
    })


def test_workflow_requires_browser_detection():
    pure_api_wf = _build_full_and_incremental_workflow("http://127.0.0.1/api")
    assert workflow_requires_browser(pure_api_wf) is False

    always_wf = pure_api_wf.model_copy(deep=True)
    always_wf.settings["browserMode"] = "always"
    assert workflow_requires_browser(always_wf) is True

    browser_node_wf = GFlowWorkflow.model_validate({
        "version": "1.0",
        "id": "wf_browser",
        "name": "Browser Workflow",
        "settings": {"browserMode": "auto"},
        "nodes": [
            {"id": "start", "slug": "start", "type": "flow.start", "label": "Start", "position": {"x": 0, "y": 0}, "config": {}},
            {"id": "nav", "slug": "nav", "type": "page.navigate", "label": "Open", "position": {"x": 200, "y": 0}, "config": {"url": "https://example.com"}},
        ],
        "edges": [{"id": "e1", "source": "start", "target": "nav"}],
    })
    assert workflow_requires_browser(browser_node_wf) is True


@pytest.mark.asyncio
async def test_non_browser_full_incremental_and_dryrun_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mock_stock_http_server,
):
    # Guarantee no local browser executable is ever touched or required.
    def _no_browser(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Browser should never be launched for browserMode='none' workflows")

    monkeypatch.setattr(StandardPlaywrightProvider, "start", _no_browser)

    api_url, state = mock_stock_http_server
    wf = _build_full_and_incremental_workflow(api_url)
    node_manager = NodeManagerStore(tmp_path / "node-manager")

    # 1. Dry-run must succeed and NOT pollute production cache.db
    dry_runner = ActuatorRunner(
        artifact_dir=str(tmp_path / "artifacts"),
        node_manager=node_manager,
        allow_output_delivery=False,
    )
    dry_result = await dry_runner.run(wf, inputs={"syncMode": "full", "symbol": "600519"})
    assert dry_result.status == "completed", dry_result.error
    fetch_trace = next(tr for tr in dry_result.traces if tr.slug == "fetch")
    assert fetch_trace.output["json"]["requestPath"] == "/api/kline?symbol=600519&fqt=1"
    assert len(dry_result.datasets["stock_kline_daily"]) == 3
    prod_cache_db = tmp_path / "cache" / "cache.db"
    assert not prod_cache_db.exists(), "Dry-run must not create or mutate production cache.db"

    # 2. Production full run writes 3 rows + dedup keys + watermark
    prod_runner = ActuatorRunner(
        artifact_dir=str(tmp_path / "artifacts"),
        node_manager=node_manager,
        allow_output_delivery=True,
    )
    full_result = await prod_runner.run(wf, inputs={"syncMode": "full", "symbol": "600519"})
    assert full_result.status == "completed", full_result.error
    assert len(full_result.datasets["stock_kline_daily"]) == 3
    assert prod_cache_db.exists()
    with sqlite3.connect(prod_cache_db) as conn:
        entry_count = conn.execute("SELECT COUNT(*) FROM cache_entries").fetchone()[0]
    assert entry_count == 4  # 3 row dedup keys + 1 watermark key

    # 3. Incremental re-run with unchanged API emits 0 duplicate rows
    inc_noop = await prod_runner.run(wf, inputs={"syncMode": "incremental", "symbol": "600519"})
    assert inc_noop.status == "completed", inc_noop.error
    assert len(inc_noop.datasets.get("stock_kline_daily", [])) == 0

    # 4. Upstream gains 2 new rows -> incremental emits ONLY the 2 new rows
    state.rows.extend([
        "2026-12-04,103.2,106.5,107.0,103.0,18000",
        "2026-12-05,106.5,108.0,109.2,106.0,21000",
    ])
    inc_delta = await prod_runner.run(wf, inputs={"syncMode": "incremental", "symbol": "600519"})
    assert inc_delta.status == "completed", inc_delta.error
    emitted_delta = inc_delta.datasets["stock_kline_daily"]
    assert [row["trade_date"] for row in emitted_delta] == ["2026-12-04", "2026-12-05"]


def _build_post_persist_incremental_workflow(api_url: str) -> GFlowWorkflow:
    """Workflow implementing read-only checkNew -> idempotent output.emit -> commitKeys -> advanceWatermark."""
    return GFlowWorkflow.model_validate({
        "version": "1.0",
        "id": "wf_post_persist_inc",
        "name": "Post-Persist Incremental & Idempotent Full Sync",
        "settings": {"browserMode": "none"},
        "inputs": [
            {"name": "syncMode", "type": "string", "default": "incremental", "required": False},
            {"name": "symbol", "type": "string", "default": "600519", "required": False},
        ],
        "stateSchema": [],
        "nodes": [
            {"id": "start", "slug": "start", "type": "flow.start", "label": "Start", "position": {"x": 0, "y": 0}, "config": {"browserMode": "none"}},
            {
                "id": "read_wm",
                "slug": "read_wm",
                "type": "io.cache",
                "label": "Read Watermark",
                "position": {"x": 200, "y": 0},
                "config": {"operation": "get", "namespace": "wm_post_persist", "key": "{{ $input.symbol }}", "hashKey": False, "defaultValue": ""},
            },
            {
                "id": "fetch",
                "slug": "fetch",
                "type": "net.http_request",
                "label": "Fetch",
                "position": {"x": 400, "y": 0},
                "config": {"method": "GET", "url": api_url, "inheritBrowserSession": False, "responseType": "json"},
            },
            {
                "id": "parse",
                "slug": "parse",
                "type": "code.script",
                "label": "Parse",
                "position": {"x": 600, "y": 0},
                "config": {
                    "runtime": "purePython",
                    "args": [
                        {"key": "payload", "value": "{{ fetch.json }}"},
                        {"key": "watermark", "value": "{{ read_wm.value }}"},
                        {"key": "syncMode", "value": "{{ $input.syncMode }}"},
                        {"key": "symbol", "value": "{{ $input.symbol }}"},
                    ],
                    "code": """
def run(ctx):
    payload = ctx.args.get("payload") or {}
    data = payload.get("data") or {}
    symbol = str(ctx.args.get("symbol") or "600519")
    sync_mode = str(ctx.args.get("syncMode") or "incremental")
    watermark = str(ctx.args.get("watermark") or "")
    rows = []
    latest = ""
    for line in data.get("klines") or []:
        parts = str(line).split(",")
        if len(parts) < 6:
            continue
        dt = parts[0]
        if dt > latest:
            latest = dt
        if sync_mode == "incremental" and watermark and dt < watermark:
            continue
        rows.append({
            "record_key": f"{symbol}:{dt}",
            "symbol": symbol,
            "trade_date": dt,
            "close": float(parts[2]),
        })
    return {"items": rows, "count": len(rows), "latestWatermark": latest}
""",
                },
            },
            {
                "id": "mode_branch",
                "slug": "mode_branch",
                "type": "control.branch",
                "label": "Full or Incremental",
                "position": {"x": 800, "y": 0},
                "config": {"mode": "structured", "left": "{{ $input.syncMode }}", "operator": "eq", "right": "full"},
            },
            {
                "id": "emit_full",
                "slug": "emit_full",
                "type": "output.emit",
                "label": "Emit Full",
                "position": {"x": 1000, "y": -80},
                "config": {
                    "source": {"$kind": "ref", "path": "parse.items"},
                    "datasetName": "stock_daily_post",
                    "dedupeKey": "record_key",
                    "outputTargets": ["local_db"],
                    "onTargetError": "continue_and_log",  # local_db failure MUST STILL FAIL!
                },
            },
            {
                "id": "commit_full",
                "slug": "commit_full",
                "type": "io.cache",
                "label": "Commit Full Keys",
                "position": {"x": 1200, "y": -80},
                "config": {
                    "operation": "commitKeys",
                    "namespace": "dedup_post_persist",
                    "items": {"$kind": "ref", "path": "parse.items"},
                    "itemKeyExpr": "record_key",
                    "ttlSeconds": "0",
                },
            },
            {
                "id": "wm_full",
                "slug": "wm_full",
                "type": "io.cache",
                "label": "Advance Watermark Full",
                "position": {"x": 1400, "y": -80},
                "config": {
                    "operation": "advanceWatermark",
                    "namespace": "wm_post_persist",
                    "key": "{{ $input.symbol }}",
                    "value": {"$kind": "ref", "path": "parse.latestWatermark"},
                    "hashKey": False,
                    "ttlSeconds": "0",
                },
            },
            {
                "id": "check_inc",
                "slug": "check_inc",
                "type": "io.cache",
                "label": "Check Unseen (Read-Only)",
                "position": {"x": 1000, "y": 80},
                "config": {
                    "operation": "checkNew",
                    "namespace": "dedup_post_persist",
                    "items": {"$kind": "ref", "path": "parse.items"},
                    "itemKeyExpr": "record_key",
                },
            },
            {
                "id": "emit_inc",
                "slug": "emit_inc",
                "type": "output.emit",
                "label": "Emit Incremental",
                "position": {"x": 1200, "y": 80},
                "config": {
                    "source": {"$kind": "ref", "path": "check_inc.freshItems"},
                    "datasetName": "stock_daily_post",
                    "dedupeKey": "record_key",
                    "outputTargets": ["local_db"],
                    "onTargetError": "continue_and_log",  # local_db failure MUST STILL FAIL!
                },
            },
            {
                "id": "commit_inc",
                "slug": "commit_inc",
                "type": "io.cache",
                "label": "Commit Inc Keys",
                "position": {"x": 1400, "y": 80},
                "config": {
                    "operation": "commitKeys",
                    "namespace": "dedup_post_persist",
                    "items": {"$kind": "ref", "path": "check_inc.freshItems"},
                    "itemKeyExpr": "record_key",
                    "ttlSeconds": "0",
                },
            },
            {
                "id": "wm_inc",
                "slug": "wm_inc",
                "type": "io.cache",
                "label": "Advance Watermark Inc",
                "position": {"x": 1600, "y": 80},
                "config": {
                    "operation": "advanceWatermark",
                    "namespace": "wm_post_persist",
                    "key": "{{ $input.symbol }}",
                    "value": {"$kind": "ref", "path": "parse.latestWatermark"},
                    "hashKey": False,
                    "ttlSeconds": "0",
                },
            },
        ],
        "edges": [
            {"id": "e1", "source": "start", "target": "read_wm"},
            {"id": "e2", "source": "read_wm", "target": "fetch"},
            {"id": "e3", "source": "fetch", "target": "parse"},
            {"id": "e4", "source": "parse", "target": "mode_branch"},
            {"id": "e5", "source": "mode_branch", "sourceHandle": "if_true", "target": "emit_full"},
            {"id": "e6", "source": "emit_full", "target": "commit_full"},
            {"id": "e7", "source": "commit_full", "target": "wm_full"},
            {"id": "e8", "source": "mode_branch", "sourceHandle": "else", "target": "check_inc"},
            {"id": "e9", "source": "check_inc", "target": "emit_inc"},
            {"id": "e10", "source": "emit_inc", "target": "commit_inc"},
            {"id": "e11", "source": "commit_inc", "target": "wm_inc"},
        ],
    })


@pytest.mark.asyncio
async def test_post_persist_zero_data_loss_on_db_failure_and_monotonic_watermark(
    tmp_path: Path,
    mock_stock_http_server,
):
    api_url, state = mock_stock_http_server
    wf = _build_post_persist_incremental_workflow(api_url)
    node_manager = NodeManagerStore(tmp_path / "node-manager")
    store = DesktopStore(tmp_path / "data")
    prod_cache_db = tmp_path / "cache" / "cache.db"

    attach_called = {"count": 0}

    def _failing_persist(**kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("Simulated SQLite disk full")

    def _track_attach(updates: dict[str, Any]) -> int:
        attach_called["count"] += 1
        return store.attach_emitted_record_cache_refs(updates)

    # Run 1: Simulated Data Center write failure on incremental -> MUST fail step & commit 0 cache keys
    failing_ctx = OutputEmitContext(
        run_id="run_fail_1",
        rule_id=wf.id,
        rule_name=wf.name,
        persist_records=_failing_persist,
        attach_cache_refs=_track_attach,
    )
    runner_fail = ActuatorRunner(
        artifact_dir=str(tmp_path / "artifacts"),
        node_manager=node_manager,
        allow_output_delivery=True,
        dry_run=False,
        emit_context=failing_ctx,
    )
    res_fail = await runner_fail.run(wf, inputs={"syncMode": "incremental", "symbol": "600519"})
    assert res_fail.status == "failed"
    assert "Simulated SQLite disk full" in (res_fail.error or "")
    emit_trace = next(tr for tr in res_fail.traces if tr.slug == "emit_inc")
    assert emit_trace.status == "error"
    assert not any(tr.slug in ("commit_inc", "wm_inc") for tr in res_fail.traces)
    assert attach_called["count"] == 0

    # Cache DB must have 0 committed keys so retrying will NOT lose a single row
    if prod_cache_db.exists():
        with sqlite3.connect(prod_cache_db) as conn:
            assert conn.execute("SELECT COUNT(*) FROM cache_entries").fetchone()[0] == 0
    assert store.query_emitted_records(rule_id=wf.id)["total"] == 0

    # Run 2: Retry incremental with healthy Data Center -> ALL 3 rows persisted cleanly (zero data loss!)
    healthy_ctx = OutputEmitContext(
        run_id="run_ok_2",
        rule_id=wf.id,
        rule_name=wf.name,
        persist_records=store.record_emitted_items,
        attach_cache_refs=_track_attach,
    )
    runner_ok = ActuatorRunner(
        artifact_dir=str(tmp_path / "artifacts"),
        node_manager=node_manager,
        allow_output_delivery=True,
        dry_run=False,
        emit_context=healthy_ctx,
    )
    res_ok = await runner_ok.run(wf, inputs={"syncMode": "incremental", "symbol": "600519"})
    assert res_ok.status == "completed", res_ok.error
    emit_ok_trace = next(tr for tr in res_ok.traces if tr.slug == "emit_inc")
    assert emit_ok_trace.output["insertedCount"] == 3
    assert emit_ok_trace.output["dedupedCount"] == 0
    assert store.query_emitted_records(rule_id=wf.id, dataset_name="stock_daily_post")["total"] == 3
    assert attach_called["count"] == 1
    with sqlite3.connect(prod_cache_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM cache_entries").fetchone()[0] == 4  # 3 keys + 1 watermark

    # Monotonic watermark check: an older batch must NEVER regress watermark below 2026-12-03
    state.rows = ["2026-12-01,100.0,101.0,103.0,99.5,12000"]
    res_older = await runner_ok.run(wf, inputs={"syncMode": "full", "symbol": "600519"})
    assert res_older.status == "completed", res_older.error
    wm_trace = next(tr for tr in res_older.traces if tr.slug == "wm_full")
    assert wm_trace.output["advanced"] is False
    assert wm_trace.output["written"] is False
    assert wm_trace.output["value"] == "2026-12-03"


@pytest.mark.asyncio
async def test_repeated_full_sync_and_concurrent_writes_zero_duplicates(
    tmp_path: Path,
    mock_stock_http_server,
):
    api_url, state = mock_stock_http_server
    wf = _build_post_persist_incremental_workflow(api_url)
    node_manager = NodeManagerStore(tmp_path / "node-manager")
    store = DesktopStore(tmp_path / "data")

    for run_idx in range(1, 4):
        if run_idx == 2:
            # Modify close price on run 2 to verify in-place update without duplicates
            state.rows[0] = "2026-12-01,100.0,999.9,103.0,99.5,12000"
        runner = ActuatorRunner(
            artifact_dir=str(tmp_path / "artifacts"),
            node_manager=node_manager,
            allow_output_delivery=True,
            dry_run=False,
            emit_context=OutputEmitContext(
                run_id=f"run_full_{run_idx}",
                rule_id=wf.id,
                rule_name=wf.name,
                persist_records=store.record_emitted_items,
                attach_cache_refs=store.attach_emitted_record_cache_refs,
            ),
        )
        res = await runner.run(wf, inputs={"syncMode": "full", "symbol": "600519"})
        assert res.status == "completed", res.error
        emit_tr = next(tr for tr in res.traces if tr.slug == "emit_full")
        if run_idx == 1:
            assert emit_tr.output["insertedCount"] == 3
            assert emit_tr.output["dedupedCount"] == 0
        else:
            assert emit_tr.output["insertedCount"] == 0
            assert emit_tr.output["dedupedCount"] == 3

    queried = store.query_emitted_records(rule_id=wf.id, dataset_name="stock_daily_post", limit=50)
    assert queried["total"] == 3
    by_key = {rec["businessKey"]: rec["payload"] for rec in queried["records"]}
    assert by_key["600519:2026-12-01"]["close"] == 999.9

    # Concurrent multi-threaded writes with identical (rule_id, dataset_name, dedupe_key) -> ZERO duplicates
    shared_items = [
        {"record_key": f"conc:{i}", "val": i}
        for i in range(10)
    ]

    def _worker(worker_id: int) -> dict[str, Any]:
        return store.record_emitted_items(
            run_id=f"conc_run_{worker_id}",
            rule_id="rule_concurrent",
            rule_name="Concurrent Rule",
            node_id="emit",
            dataset_name="conc_ds",
            items=[{**item, "worker": worker_id} for item in shared_items],
            dedupe_key="record_key",
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_worker, range(12)))

    assert all(r["persistedCount"] == 10 for r in results)
    assert sum(r["insertedCount"] for r in results) == 10
    assert store.query_emitted_records(rule_id="rule_concurrent", dataset_name="conc_ds", limit=100)["total"] == 10


@pytest.mark.asyncio
async def test_dry_run_side_effect_isolation_across_all_nodes(tmp_path: Path):
    node_manager = NodeManagerStore(tmp_path / "node-manager")
    live_file_root = tmp_path / "live_files"
    live_file_root.mkdir()
    live_db_path = tmp_path / "live_db" / "prod.db"

    # Configure external Redis cache (unreachable port 1), live file write profile, live SQLite DB,
    # live webhook notify (unreachable port 1), and whitelisted system.shell profile.
    redis_prof = node_manager.save_profile(
        "builtin.cache",
        None,
        name="Unreachable Prod Redis",
        values={"driver": "redis", "host": "127.0.0.1", "port": 1, "db": 0, "keyPrefix": "prod"},
        is_default=False,
        enable_after_save=True,
    )
    file_prof = node_manager.save_profile(
        "io.file",
        None,
        name="Live File Dir",
        values={"rootDir": str(live_file_root), "allowWrite": True},
        is_default=True,
        enable_after_save=True,
    )
    db_prof = node_manager.save_profile(
        "io.database",
        None,
        name="Live Prod DB",
        values={"driver": "sqlite", "sqlitePath": str(live_db_path)},
        is_default=True,
        enable_after_save=True,
    )
    notify_prof = node_manager.save_profile(
        "net.notify",
        None,
        name="Live Webhook Notify",
        values={"provider": "custom", "webhookUrl": "http://127.0.0.1:1/never-called"},
        is_default=True,
        enable_after_save=True,
    )
    shell_prof = node_manager.save_profile(
        "system.shell",
        None,
        name="Controlled Shell",
        values={"confirmRisk": True, "allowedCommands": "echo", "maxTimeoutSeconds": 10},
        is_default=True,
        enable_after_save=True,
    )

    wf = GFlowWorkflow.model_validate({
        "version": "1.0",
        "id": "wf_dryrun_isolation_full",
        "name": "Dry-Run Isolation Test",
        "settings": {"browserMode": "none"},
        "nodes": [
            {"id": "start", "slug": "start", "type": "flow.start", "label": "Start", "config": {"browserMode": "none"}},
            {
                "id": "redis_set",
                "slug": "redis_set",
                "type": "io.cache",
                "label": "Redis Set",
                "config": {
                    "profileId": redis_prof["id"],
                    "operation": "set",
                    "namespace": "ns1",
                    "key": "k1",
                    "value": "dry_val",
                    "hashKey": False,
                },
            },
            {
                "id": "redis_get",
                "slug": "redis_get",
                "type": "io.cache",
                "label": "Redis Get",
                "config": {
                    "profileId": redis_prof["id"],
                    "operation": "get",
                    "namespace": "ns1",
                    "key": "k1",
                    "hashKey": False,
                },
            },
            {
                "id": "write_file",
                "slug": "write_file",
                "type": "io.file",
                "label": "Write Live File",
                "config": {
                    "profileId": file_prof["id"],
                    "operation": "writeJson",
                    "path": "nested/report.json",
                    "data": [{"ok": True}],
                },
            },
            {
                "id": "db_upsert",
                "slug": "db_upsert",
                "type": "io.database",
                "label": "DB Upsert",
                "config": {
                    "profileId": db_prof["id"],
                    "operation": "upsertBatch",
                    "table": "items",
                    "conflictKeys": ["id"],
                    "items": [{"id": "1", "name": "alpha"}],
                },
            },
            {
                "id": "db_exec",
                "slug": "db_exec",
                "type": "io.database",
                "label": "DB Execute Write",
                "config": {
                    "profileId": db_prof["id"],
                    "operation": "execute",
                    "sql": "INSERT INTO items (id, name) VALUES ('2', 'beta')",
                },
            },
            {
                "id": "notify",
                "slug": "notify",
                "type": "net.notify",
                "label": "Notify Live",
                "config": {
                    "profileId": notify_prof["id"],
                    "title": "Alert",
                    "content": "Should be blocked in dry-run",
                },
            },
            {
                "id": "shell_cmd",
                "slug": "shell_cmd",
                "type": "system.shell",
                "label": "Run Shell",
                "config": {
                    "profileId": shell_prof["id"],
                    "command": "echo",
                    "args": ["SHOULD_NOT_EXECUTE"],
                },
            },
            {
                "id": "custom_script",
                "slug": "custom_script",
                "type": "code.script",
                "label": "User Script",
                "config": {
                    "runtime": "purePython",
                    "code": "def run(ctx):\n    return {'sawDryRun': ctx.dry_run, 'items': [{'id': '1'}]}\n",
                },
            },
            {
                "id": "emit",
                "slug": "emit",
                "type": "output.emit",
                "label": "Emit",
                "config": {
                    "source": {"$kind": "ref", "path": "custom_script.items"},
                    "datasetName": "dry_ds",
                    "outputTargets": ["local_db"],
                },
            },
        ],
        "edges": [
            {"id": "e1", "source": "start", "target": "redis_set"},
            {"id": "e2", "source": "redis_set", "target": "redis_get"},
            {"id": "e3", "source": "redis_get", "target": "write_file"},
            {"id": "e4", "source": "write_file", "target": "db_upsert"},
            {"id": "e5", "source": "db_upsert", "target": "db_exec"},
            {"id": "e6", "source": "db_exec", "target": "notify"},
            {"id": "e7", "source": "notify", "target": "shell_cmd"},
            {"id": "e8", "source": "shell_cmd", "target": "custom_script"},
            {"id": "e9", "source": "custom_script", "target": "emit"},
        ],
    })

    runner = ActuatorRunner(
        artifact_dir=str(tmp_path / "artifacts"),
        node_manager=node_manager,
        allow_output_delivery=False,
        dry_run=True,
    )
    result = await runner.run(wf)
    assert result.status == "completed", result.error

    by_slug = {tr.slug: tr.output for tr in result.traces}
    # Redis redirected to ephemeral SQLite -> works inside dry-run without touching port 1
    assert by_slug["redis_set"]["dryRunSimulated"] is True
    assert by_slug["redis_set"]["dryRunIsolatedBackend"] == "redis"
    assert by_slug["redis_get"]["found"] is True
    assert by_slug["redis_get"]["value"] == "dry_val"

    # io.file wrote to temp sandbox (cleaned up after run!) and NEVER touched live_file_root
    assert by_slug["write_file"]["dryRunSimulated"] is True
    assert by_slug["write_file"]["blockedSideEffect"] == "file_write"
    assert not (live_file_root / "nested" / "report.json").exists()
    assert not Path(by_slug["write_file"]["sandboxPath"]).exists()

    # io.database blocked live writes and NEVER created live_db_path
    assert by_slug["db_upsert"]["dryRunSimulated"] is True
    assert by_slug["db_upsert"]["blockedSideEffect"] == "database_write"
    assert by_slug["db_exec"]["dryRunSimulated"] is True
    assert by_slug["db_exec"]["blockedSideEffect"] == "database_write"
    assert not live_db_path.exists()

    # net.notify & system.shell blocked and simulated
    assert by_slug["notify"]["dryRunSimulated"] is True
    assert by_slug["notify"]["blockedSideEffect"] == "net_notify"
    assert by_slug["notify"]["sent"] is False
    assert by_slug["shell_cmd"]["dryRunSimulated"] is True
    assert by_slug["shell_cmd"]["blockedSideEffect"] == "system_shell"
    assert by_slug["shell_cmd"]["stdout"] == ""

    # code.script saw ctx.dry_run=True and is reported in dryRunMeta.unverifiedSideEffectNodes
    assert by_slug["custom_script"]["sawDryRun"] is True
    assert result.dryRunMeta is not None
    unverified_ids = {entry["nodeId"] for entry in result.dryRunMeta["unverifiedSideEffectNodes"]}
    assert "custom_script" in unverified_ids
    simulated_ids = {entry["nodeId"] for entry in result.dryRunMeta["simulatedSideEffectNodes"]}
    assert {"redis_set", "write_file", "db_upsert", "db_exec", "notify", "shell_cmd"} <= simulated_ids
