"""End-to-end LXA migration & Astra acceptance tests (single shared module, stage failure isolation, fault-injected zero-dup recovery)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import uvicorn
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.padding import PKCS7
from fastapi.testclient import TestClient

from backend.lxa_migration_defs import (
    LXA_CLIENT_CODE,
    LXA_RULE_IDS,
    LXA_SECRET_PROFILE_NAME,
    LXA_SHARED_MODULE_NAME,
)
from backend.server import create_desktop_app
from scripts.migrate_lxa_to_code_flows import run_migration

REPO_ROOT = Path(__file__).resolve().parents[1]

MOCK_TOKEN = "lxa_test_bearer_token_2026"
MOCK_SIGN_KEY = "lxa_test_hmac_sign_key_2026"
MOCK_DECRYPT_KEY = "1234567890abcdef"  # 16-byte AES-128 key


def _encrypt_lxa_payload(obj: Any, decrypt_key: str) -> str:
    raw_json = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    padder = PKCS7(128).padder()
    padded = padder.update(raw_json) + padder.finalize()
    iv = os.urandom(16)
    key = decrypt_key.encode("utf-8")[:16]
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    ct = encryptor.update(padded) + encryptor.finalize()
    return base64.b64encode(iv + ct).decode("ascii")


def _verify_lxa_signature(params: dict[str, str], headers: Any, sign_key: str) -> bool:
    auth = headers.get("authorization") or ""
    if auth != f"Bearer {MOCK_TOKEN}":
        return False
    nonce = headers.get("noncestr") or ""
    ts = headers.get("timestamp") or ""
    sig = headers.get("scenestr") or ""
    if not nonce or not ts or not sig:
        return False
    signed: dict[str, Any] = dict(params)
    signed["noncestr"] = nonce
    signed["timestamp"] = ts
    payload = "&".join(f"{k}={signed[k]}" for k in sorted(signed))
    expected = hmac.new(sign_key.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig)


class MockLxaServer:
    """Realistic 雷小安 mock API implementing HMAC-SHA256 verification and AES-128-CBC responses."""

    def __init__(self) -> None:
        self.fail_brands = False
        self.requests_log: list[dict[str, Any]] = []
        self.products_by_series: dict[int, list[dict[str, Any]]] = {
            101: [
                {
                    "id": 9001,
                    "title": "LV Neverfull MM",
                    "tag_hot": 1,
                    "tag_new": 0,
                    "average_market_price": {
                        "average_market_price": 850000,
                        "price_float_month": 1.2,
                        "recommend_min_recycle_price": 700000,
                        "recommend_max_recycle_price": 780000,
                    },
                    "history_price": [{"price": 1450000, "created_at": "2026-01-01"}],
                    "media": {"official_positive_images": "https://img.example.test/9001.jpg"},
                },
                {
                    "id": 9002,
                    "title": "LV Neverfull GM",
                    "tag_hot": 0,
                    "tag_new": 1,
                    "average_market_price": {
                        "average_market_price": 920000,
                        "price_float_month": -0.5,
                        "recommend_min_recycle_price": 760000,
                        "recommend_max_recycle_price": 840000,
                    },
                    "history_price": [{"price": 1580000, "created_at": "2026-02-01"}],
                    "media": {"official_positive_images": "https://img.example.test/9002.jpg"},
                },
            ],
            102: [
                {
                    "id": 9003,
                    "title": "LV Speedy 25",
                    "tag_hot": 1,
                    "tag_new": 0,
                    "average_market_price": {"average_market_price": 780000},
                    "history_price": [{"price": 1350000, "created_at": "2026-01-15"}],
                    "media": {"official_positive_images": "https://img.example.test/9003.jpg"},
                },
                {
                    "id": 9004,
                    "title": "LV Speedy 30",
                    "tag_hot": 0,
                    "tag_new": 1,
                    "average_market_price": {"average_market_price": 810000},
                    "history_price": [{"price": 1410000, "created_at": "2026-02-15"}],
                    "media": {"official_positive_images": "https://img.example.test/9004.jpg"},
                },
            ],
        }
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                raw_qs = parse_qs(parsed.query, keep_blank_values=True)
                params = {k: v[-1] for k, v in raw_qs.items()}
                outer.requests_log.append({
                    "path": parsed.path,
                    "params": params,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                })

                if not _verify_lxa_signature(params, self.headers, MOCK_SIGN_KEY):
                    self._send_json({"code": 12001, "message": "signature invalid", "is_encrypt": False, "data": None})
                    return

                if parsed.path == "/app/v1/m-category/list":
                    data = {
                        "data": [
                            {"id": 1, "name": "箱包", "parent_id": 0, "children": []},
                        ]
                    }
                elif parsed.path == "/app/v1/m-category/catalog-options":
                    data = {
                        "data": [
                            {"id": 11, "name": "托特包", "parent_id": 1},
                        ],
                        "last_page": 1,
                    }
                elif parsed.path == "/app/v1/m-brand/catalog-preview":
                    if outer.fail_brands:
                        self._send_json({"code": 5001, "message": "upstream brand service failed", "is_encrypt": False, "data": None})
                        return
                    data = {
                        "data": [
                            {"id": 20, "name": "Louis Vuitton", "chinese_brand_name": "路易威登", "english_brand_name": "Louis Vuitton"},
                        ],
                        "last_page": 1,
                    }
                elif parsed.path == "/app/v1/trading-attribute/series-options":
                    data = {
                        "data": [
                            {"id": 101, "name": "Neverfull", "other_name": "妈咪包", "series": "https://img.example.test/s101.jpg"},
                            {"id": 102, "name": "Speedy", "other_name": "枕头包", "series": "https://img.example.test/s102.jpg"},
                        ],
                        "last_page": 1,
                    }
                elif parsed.path == "/app/v1/m-series/header-preview":
                    sid = int(params.get("id") or 101)
                    data = {
                        "id": sid,
                        "name": "Neverfull" if sid == 101 else "Speedy",
                        "brand": {"id": 20, "name": "Louis Vuitton", "category": {"id": 1, "name": "箱包"}},
                    }
                elif parsed.path == "/app/v1/platform/list-es-v4":
                    sid = int(params.get("p_series_id") or 0)
                    page = int(params.get("page") or 1)
                    rows = outer.products_by_series.get(sid, []) if page == 1 else []
                    data = {"data": rows, "has_more": False}
                else:
                    self._send_json({"code": 404, "message": f"unknown path {parsed.path}", "is_encrypt": False, "data": None}, status=404)
                    return

                self._send_json({
                    "code": 0,
                    "message": "ok",
                    "is_encrypt": True,
                    "data": _encrypt_lxa_payload(data, MOCK_DECRYPT_KEY),
                })

            def _send_json(self, obj: dict[str, Any], status: int = 200) -> None:
                body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class _TestClientTransport(httpx.BaseTransport):
    def __init__(self, tc: TestClient) -> None:
        self._tc = tc

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode("ascii")
        resp = self._tc.request(
            request.method,
            path,
            headers=dict(request.headers),
            content=request.content,
        )
        return httpx.Response(
            status_code=resp.status_code,
            headers=resp.headers,
            content=resp.content,
            request=request,
        )


def _seed_legacy_lxa_graph_rules(client: TestClient) -> None:
    for rid, name in (
        ("wf_1277057711ff", "雷小安分类品牌系列同步"),
        ("wf_779e4bec9626", "雷小安商品全量与新品增量同步"),
        ("wf_37646e056fc9", "雷小安新品增量同步"),
    ):
        legacy_wf = {
            "version": "1.0",
            "id": rid,
            "name": name,
            "description": "Legacy graph workflow before migration",
            "settings": {"browserMode": "none"},
            "inputs": [],
            "stateSchema": [],
            "nodes": [{"id": "start", "slug": "start", "type": "flow.start", "label": "Start", "config": {}}],
            "edges": [],
        }
        r = client.post("/desktop/rules", json={"workflow": legacy_wf, "runtimeId": "rt_none"})
        assert r.status_code == 200, r.text


def _wait_for_task(client: TestClient, run_id: str, timeout: float = 20.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        resp = client.get(f"/desktop/tasks/{run_id}")
        assert resp.status_code == 200, resp.text
        last = resp.json()
        if last.get("status") in {"completed", "failed", "stopped"}:
            return last
        time.sleep(0.1)
    raise AssertionError(f"Task {run_id} timed out; last={last}")


def _configure_lxa_secrets(client: TestClient, base_url: str) -> None:
    resp = client.put(
        f"/desktop/secrets/{LXA_SECRET_PROFILE_NAME}",
        json={
            "description": "Test LXA API credentials",
            "fields": {
                "accessToken": MOCK_TOKEN,
                "signKey": MOCK_SIGN_KEY,
                "decryptKey": MOCK_DECRYPT_KEY,
                "registrationId": "test-reg-001",
                "baseUrl": base_url,
            },
        },
    )
    assert resp.status_code == 200, resp.text


def test_lxa_migration_cli_dry_run_backup_apply_and_idempotency(tmp_path: Path):
    """Test scripts/migrate_lxa_to_code_flows.py dry-run, backup, apply, and idempotent re-run preserving existing secrets."""
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    backup_file = tmp_path / "backups" / "lxa_pre_migration.json"

    with TestClient(app) as client:
        _seed_legacy_lxa_graph_rules(client)
        transport = _TestClientTransport(client)

        # 1. Dry-run must NOT mutate anything
        dry_plan = run_migration(api_base="http://testserver", apply=False, backup_file=backup_file, transport=transport)
        assert dry_plan["mode"] == "dry-run"
        assert dry_plan["sharedModule"]["action"] == "create"
        assert dry_plan["secretProfile"]["action"] == "create_placeholder"
        assert len(dry_plan["rules"]) == 3
        assert not backup_file.exists()
        assert client.get(f"/desktop/shared-modules/{LXA_SHARED_MODULE_NAME}").status_code == 404
        assert client.get(f"/desktop/secrets/{LXA_SECRET_PROFILE_NAME}").status_code == 404
        assert client.get("/desktop/rules/wf_1277057711ff").json()["flowKind"] == "graph"

        # 2. Apply creates backup, lxa_client shared module, lxa_api placeholder, and converts all 3 rules to Code Flows
        apply_res = run_migration(api_base="http://testserver", apply=True, backup_file=backup_file, transport=transport)
        assert apply_res["verified"] is True
        assert apply_res["backedUpCount"] == 3
        assert backup_file.is_file()
        backup_data = json.loads(backup_file.read_text(encoding="utf-8"))
        assert {r["id"] for r in backup_data["rules"]} == set(LXA_RULE_IDS)
        assert all(r["flowKind"] == "graph" for r in backup_data["rules"])

        mod = client.get(f"/desktop/shared-modules/{LXA_SHARED_MODULE_NAME}").json()
        assert len(mod["referencedBy"]) == 3
        for rid in LXA_RULE_IDS:
            r = client.get(f"/desktop/rules/{rid}").json()
            assert r["flowKind"] == "code"
            assert r["workflow"]["kind"] == "code_flow"

        # 3. Populate real secret values in lxa_api, then re-run --apply idempotently -> secrets MUST be preserved!
        _configure_lxa_secrets(client, "http://127.0.0.1:9999")
        rerun_res = run_migration(api_base="http://testserver", apply=True, transport=transport)
        assert rerun_res["verified"] is True
        assert rerun_res["secretProfile"]["action"] == "preserve_existing"
        resolved = app.state.desktop_store.resolve_secret_profile(LXA_SECRET_PROFILE_NAME)
        assert resolved["accessToken"] == MOCK_TOKEN
        assert resolved["signKey"] == MOCK_SIGN_KEY
        assert resolved["decryptKey"] == MOCK_DECRYPT_KEY


def test_astra_criterion_1_single_shared_module_change_affects_all_3_flows(tmp_path: Path):
    """Astra Criterion 1: Editing signing behavior ONLY in shared/lxa_client takes effect across ALL 3 migrated LXA Code Flows."""
    mock_lxa = MockLxaServer()
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    try:
        with TestClient(app) as client:
            _seed_legacy_lxa_graph_rules(client)
            run_migration(api_base="http://testserver", apply=True, transport=_TestClientTransport(client))
            _configure_lxa_secrets(client, mock_lxa.base_url)

            # Edit ONLY shared/lxa_client to inject a new signing marker header
            marker_header = "x-lxa-sign-version"
            marker_value = "v2-single-shared-module"
            patched_code = LXA_CLIENT_CODE.replace(
                '"accept-encoding": "identity",',
                f'"accept-encoding": "identity",\n        "{marker_header}": "{marker_value}",',
            )
            assert marker_value in patched_code
            upd = client.put(
                f"/desktop/shared-modules/{LXA_SHARED_MODULE_NAME}",
                json={"code": patched_code},
            )
            assert upd.status_code == 200, upd.text

            # Run Flow 1: wf_1277057711ff (Dimensions)
            mock_lxa.requests_log.clear()
            r1 = _wait_for_task(
                client,
                client.post(
                    "/desktop/tasks/run",
                    json={"ruleId": "wf_1277057711ff", "inputs": {"syncMode": "full", "disablePauses": True}},
                ).json()["runId"],
            )
            assert r1["status"] == "completed", r1
            assert mock_lxa.requests_log, "Flow 1 made no HTTP requests"
            assert all(req["headers"].get(marker_header) == marker_value for req in mock_lxa.requests_log)

            # Run Flow 2: wf_779e4bec9626 (Products full/inc)
            mock_lxa.requests_log.clear()
            r2 = _wait_for_task(
                client,
                client.post(
                    "/desktop/tasks/run",
                    json={"ruleId": "wf_779e4bec9626", "inputs": {"syncMode": "full", "disablePauses": True}},
                ).json()["runId"],
            )
            assert r2["status"] == "completed", r2
            assert mock_lxa.requests_log, "Flow 2 made no HTTP requests"
            assert all(req["headers"].get(marker_header) == marker_value for req in mock_lxa.requests_log)

            # Run Flow 3: wf_37646e056fc9 (New products inc)
            mock_lxa.requests_log.clear()
            r3 = _wait_for_task(
                client,
                client.post(
                    "/desktop/tasks/run",
                    json={"ruleId": "wf_37646e056fc9", "inputs": {"categoryId": 1, "disablePauses": True}},
                ).json()["runId"],
            )
            assert r3["status"] == "completed", r3
            assert mock_lxa.requests_log, "Flow 3 made no HTTP requests"
            assert all(req["headers"].get(marker_header) == marker_value for req in mock_lxa.requests_log)
    finally:
        mock_lxa.close()


def test_astra_criterion_2_sync_brands_failure_observability_and_checkpoint_not_advanced(tmp_path: Path):
    """Astra Criterion 2: Simulating sync_brands failure shows sync_categories completed with row count, sync_brands failed, and catalog checkpoint NOT advanced."""
    mock_lxa = MockLxaServer()
    mock_lxa.fail_brands = True
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    try:
        with TestClient(app) as client:
            _seed_legacy_lxa_graph_rules(client)
            run_migration(api_base="http://testserver", apply=True, transport=_TestClientTransport(client))
            _configure_lxa_secrets(client, mock_lxa.base_url)

            run_id = client.post(
                "/desktop/tasks/run",
                json={"ruleId": "wf_1277057711ff", "inputs": {"syncMode": "full", "disablePauses": True}},
            ).json()["runId"]
            detail = _wait_for_task(client, run_id)
            assert detail["status"] == "failed", detail

            stages_by_name = {s["name"]: s for s in detail.get("stages") or []}
            assert stages_by_name["fetch_dimensions"]["status"] == "completed"
            assert stages_by_name["sync_categories"]["status"] == "completed"
            assert stages_by_name["sync_categories"]["metrics"]["inserted"] == 2
            assert stages_by_name["sync_categories"]["datasets"]["lxa_categories"]["inserted"] == 2

            assert stages_by_name["sync_brands"]["status"] == "failed"
            assert "upstream brand service failed" in str(stages_by_name["sync_brands"].get("error") or "")

            assert "sync_series" not in stages_by_name
            assert "update_catalog_checkpoint" not in stages_by_name

            # Verify catalog checkpoint in shared KV was NOT written/advanced!
            check_wf = {
                "kind": "code_flow",
                "id": "wf_check_catalog_empty",
                "name": "Check Catalog",
                "entryCode": (
                    "def run(ctx):\n"
                    "    return {\n"
                    "        'catalog': ctx.kv.get('lxa_shared_state_v2', 'series_catalog', None),\n"
                    "        'cp': ctx.checkpoint.get('last_dimension_sync', None, namespace='checkpoint:wf_1277057711ff'),\n"
                    "    }\n"
                ),
                "browserMode": "none",
            }
            check_res = client.post("/desktop/code-flows/dry-run", json={"workflow": check_wf}).json()
            assert check_res["status"] == "completed"
            assert check_res["result"]["catalog"] is None
            assert check_res["result"]["cp"] is None
    finally:
        mock_lxa.close()


def test_astra_criterion_3_fault_injection_after_emit_recovery_and_cross_flow_dedup(tmp_path: Path):
    """Astra Criterion 3: Abort right after ctx.emit persists rows and before checkpoint advances -> re-run has 0 missing, 0 duplicate rows across BOTH wf_779e4bec9626 & wf_37646e056fc9, and accurate checkpoint."""
    mock_lxa = MockLxaServer()
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    try:
        with TestClient(app) as client:
            _seed_legacy_lxa_graph_rules(client)
            run_migration(api_base="http://testserver", apply=True, transport=_TestClientTransport(client))
            _configure_lxa_secrets(client, mock_lxa.base_url)

            # Step 1: Run dimension sync cleanly so series_catalog has series 101 & 102
            dim_run = _wait_for_task(
                client,
                client.post(
                    "/desktop/tasks/run",
                    json={"ruleId": "wf_1277057711ff", "inputs": {"syncMode": "full", "disablePauses": True}},
                ).json()["runId"],
            )
            assert dim_run["status"] == "completed", dim_run

            # Step 2: Inject fault right AFTER ctx.emit persists Series 1 (p9001, p9002) to Data Center
            # and BEFORE dedupe.commit and BEFORE ctx.checkpoint.set!
            fault_fired = {"count": 0}

            def _fault_after_first_product_emit(dataset: str, items: list[Any], persist_res: dict[str, Any]) -> None:
                if dataset == "lxa_market_products" and fault_fired["count"] == 0:
                    fault_fired["count"] += 1
                    raise RuntimeError("FAULT_INJECTED_AFTER_PERSIST_BEFORE_CHECKPOINT")

            app.state.code_flow_emit_hook = _fault_after_first_product_emit

            aborted_run = _wait_for_task(
                client,
                client.post(
                    "/desktop/tasks/run",
                    json={"ruleId": "wf_779e4bec9626", "inputs": {"syncMode": "full", "disablePauses": True}},
                ).json()["runId"],
            )
            assert fault_fired["count"] == 1
            assert aborted_run["status"] == "failed"
            assert "FAULT_INJECTED_AFTER_PERSIST_BEFORE_CHECKPOINT" in str(aborted_run.get("errorMessage") or "")

            # Confirm Series 1 rows WERE persisted to Data Center before the abort, while checkpoint did NOT advance!
            mid_recs = client.get("/desktop/data/records", params={"datasetName": "lxa_market_products", "limit": 50}).json()
            assert mid_recs["total"] == 2
            assert sorted(r["payload"]["product_id"] for r in mid_recs["records"]) == [9001, 9002]

            inspect_cp_wf = {
                "kind": "code_flow",
                "id": "wf_inspect_prod_cp",
                "name": "Inspect Product Checkpoint",
                "entryCode": (
                    "def run(ctx):\n"
                    "    return ctx.checkpoint.get('product_sync_state', {}, namespace='lxa_shared_state_v2')\n"
                ),
                "browserMode": "none",
            }
            cp_mid = client.post("/desktop/code-flows/dry-run", json={"workflow": inspect_cp_wf}).json()["result"]
            assert not cp_mid.get("cursor_full")
            assert not cp_mid.get("baseline_complete")

            # Step 3: Clear fault injection and RE-RUN wf_779e4bec9626 -> 0 missing, 0 duplicates, checkpoint advances!
            app.state.code_flow_emit_hook = None
            recovered_run = _wait_for_task(
                client,
                client.post(
                    "/desktop/tasks/run",
                    json={"ruleId": "wf_779e4bec9626", "inputs": {"syncMode": "full", "disablePauses": True}},
                ).json()["runId"],
            )
            assert recovered_run["status"] == "completed", recovered_run

            after_recover_recs = client.get("/desktop/data/records", params={"datasetName": "lxa_market_products", "limit": 50}).json()
            assert after_recover_recs["total"] == 4
            assert sorted(r["payload"]["product_id"] for r in after_recover_recs["records"]) == [9001, 9002, 9003, 9004]

            cp_after = client.post("/desktop/code-flows/dry-run", json={"workflow": inspect_cp_wf}).json()["result"]
            assert cp_after["baseline_complete"] is True
            assert cp_after["cursor_full"] == ""
            assert bool(cp_after.get("last_full_completed_at"))

            # Step 4: Add ONE brand-new product (9005) and run wf_37646e056fc9 (新品增量同步) ->
            # Unified dataset dedup across wf_779e4bec9626 & wf_37646e056fc9 inserts ONLY 9005, 0 duplicates!
            mock_lxa.products_by_series[102].insert(0, {
                "id": 9005,
                "title": "LV Speedy Nano New",
                "tag_hot": 0,
                "tag_new": 1,
                "average_market_price": {"average_market_price": 1200000},
                "history_price": [{"price": 1600000, "created_at": "2026-03-01"}],
                "media": {"official_positive_images": "https://img.example.test/9005.jpg"},
            })

            inc_run = _wait_for_task(
                client,
                client.post(
                    "/desktop/tasks/run",
                    json={"ruleId": "wf_37646e056fc9", "inputs": {"categoryId": 1, "disablePauses": True}},
                ).json()["runId"],
            )
            assert inc_run["status"] == "completed", inc_run
            inc_stage = {s["name"]: s for s in inc_run["stages"]}["sync_new_products"]
            assert inc_stage["metrics"]["inserted"] == 1
            assert inc_stage["metrics"]["skipped"] == 4

            final_recs = client.get("/desktop/data/records", params={"datasetName": "lxa_market_products", "limit": 50}).json()
            assert final_recs["total"] == 5
            assert sorted(r["payload"]["product_id"] for r in final_recs["records"]) == [9001, 9002, 9003, 9004, 9005]
    finally:
        mock_lxa.close()
