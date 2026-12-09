"""Unit tests proving general-purpose non-browser workflows run cleanly without Chrome."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any

import pytest

from geefox_actuator.browser.provider import StandardPlaywrightProvider
from geefox_actuator.engine.compiler import workflow_requires_browser
from geefox_actuator.engine.kernel import ActuatorRunner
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
