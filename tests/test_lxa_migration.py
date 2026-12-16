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
from csrf_test_helpers import attach_csrf

from backend.lxa_migration_defs import (
    LXA_ACTIVE_RULE_IDS,
    LXA_CLIENT_CODE,
    LXA_OPTIONAL_LEGACY_RULE_IDS,
    LXA_RULE_IDS,
    LXA_SECRET_PROFILE_NAME,
    LXA_SHARED_MODULE_NAME,
)
from backend.server import create_desktop_app
from scripts.migrate_lxa_to_code_flows import (
    migrate_schedule_secrets,
    run_migration,
    seed_lxa_dedupe_and_merge_duplicates,
)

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
        self.paged_products_by_series: dict[int, list[list[dict[str, Any]]]] = {}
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
                    if sid in outer.paged_products_by_series:
                        pages = outer.paged_products_by_series[sid]
                        rows = pages[page - 1] if 1 <= page <= len(pages) else []
                        has_more = page < len(pages)
                        data = {"data": rows, "has_more": has_more}
                    else:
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


def _seed_legacy_lxa_graph_rules(client: TestClient, *, include_optional_legacy: bool = True) -> None:
    targets = [
        ("wf_1277057711ff", "雷小安分类品牌系列同步"),
        ("wf_779e4bec9626", "雷小安商品全量与新品增量同步"),
    ]
    if include_optional_legacy:
        targets.append(("wf_37646e056fc9", "雷小安新品增量同步"))
    for rid, name in targets:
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
    """Test scripts/migrate_lxa_to_code_flows.py dry-run, exclusive backup, pre-migration snapshot, apply, and zero-bump idempotency."""
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    backup_file = tmp_path / "backups" / "lxa_pre_migration.json"
    backup_file_2 = tmp_path / "backups" / "lxa_pre_migration_2.json"

    with TestClient(app) as client:
        attach_csrf(client)
        _seed_legacy_lxa_graph_rules(client, include_optional_legacy=True)
        transport = _TestClientTransport(client)
        all_present_ids = set(LXA_ACTIVE_RULE_IDS) | set(LXA_OPTIONAL_LEGACY_RULE_IDS)

        # 1. Dry-run must NOT mutate anything
        dry_plan = run_migration(api_base="http://testserver", apply=False, backup_file=backup_file, transport=transport)
        assert dry_plan["mode"] == "dry-run"
        assert dry_plan["activeEngine"] == "sqlite"
        assert dry_plan["sharedModule"]["action"] == "create"
        assert dry_plan["secretProfile"]["action"] == "create_placeholder"
        assert len(dry_plan["rules"]) == 2
        assert len(dry_plan["optionalLegacyRules"]) == 1
        assert dry_plan["optionalLegacyRules"][0]["action"] == "update_to_code_flow"
        assert not backup_file.exists()
        assert client.get(f"/desktop/shared-modules/{LXA_SHARED_MODULE_NAME}").status_code == 404
        assert client.get(f"/desktop/secrets/{LXA_SECRET_PROFILE_NAME}").status_code == 404
        assert client.get("/desktop/rules/wf_1277057711ff").json()["flowKind"] == "graph"

        # 2. Apply creates backup, lxa_client shared module, lxa_api placeholder, snapshots original graph, and converts present rules
        apply_res = run_migration(api_base="http://testserver", apply=True, backup_file=backup_file, transport=transport)
        assert apply_res["verified"] is True
        assert apply_res["backedUpCount"] == 3
        assert backup_file.is_file()
        backup_data = json.loads(backup_file.read_text(encoding="utf-8"))
        assert {r["id"] for r in backup_data["rules"]} == all_present_ids
        assert all(r["flowKind"] == "graph" for r in backup_data["rules"])

        mod = client.get(f"/desktop/shared-modules/{LXA_SHARED_MODULE_NAME}").json()
        assert len(mod["referencedBy"]) == 3
        mod_ver_after_first = mod["version"]
        rule_versions_after_first: dict[str, int] = {}
        for rid in all_present_ids:
            r = client.get(f"/desktop/rules/{rid}").json()
            assert r["flowKind"] == "code"
            assert r["workflow"]["kind"] == "code_flow"
            rule_versions_after_first[rid] = r["version"]
            # Pre-migration graph version MUST have been snapshotted automatically in rule_snapshots!
            snaps = client.get(f"/desktop/rules/{rid}/snapshots").json()["snapshots"]
            assert any(s["flowKind"] == "graph" and s["version"] == 1 for s in snaps), snaps
            assert any(s["flowKind"] == "code" and s["version"] == 2 for s in snaps), snaps

        # 3. Exclusive backup guard: re-running with the SAME backup file MUST raise FileExistsError without overwriting!
        with pytest.raises(FileExistsError):
            run_migration(api_base="http://testserver", apply=True, backup_file=backup_file, transport=transport)

        # 4. Populate real secret values in lxa_api, then re-run --apply idempotently with a fresh backup file ->
        # secrets MUST be preserved AND versions MUST NOT bump!
        _configure_lxa_secrets(client, "http://127.0.0.1:9999")
        rerun_res = run_migration(api_base="http://testserver", apply=True, backup_file=backup_file_2, transport=transport)
        assert rerun_res["verified"] is True
        assert rerun_res["secretProfile"]["action"] == "preserve_existing"
        assert rerun_res["sharedModule"]["action"] == "unchanged"
        assert all(r["action"] == "unchanged" for r in rerun_res["rules"])
        assert client.get(f"/desktop/shared-modules/{LXA_SHARED_MODULE_NAME}").json()["version"] == mod_ver_after_first
        for rid, expected_ver in rule_versions_after_first.items():
            assert client.get(f"/desktop/rules/{rid}").json()["version"] == expected_ver

        resolved = app.state.desktop_store.resolve_secret_profile(LXA_SECRET_PROFILE_NAME)
        assert resolved["accessToken"] == MOCK_TOKEN
        assert resolved["signKey"] == MOCK_SIGN_KEY
        assert resolved["decryptKey"] == MOCK_DECRYPT_KEY


def test_astra_criterion_1_single_shared_module_change_affects_all_3_flows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Astra Criterion 1: Editing signing behavior ONLY in shared/lxa_client takes effect across ALL present migrated LXA Code Flows."""
    monkeypatch.setenv("PRODUCT_HUB_ALLOW_LOCAL_TEST_URL", "1")
    mock_lxa = MockLxaServer()
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    try:
        with TestClient(app) as client:
            attach_csrf(client)
            _seed_legacy_lxa_graph_rules(client, include_optional_legacy=True)
            run_migration(
                api_base="http://testserver",
                apply=True,
                backup_file=tmp_path / "backup_c1.json",
                transport=_TestClientTransport(client),
            )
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


def test_astra_criterion_2_sync_brands_failure_observability_and_checkpoint_not_advanced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Astra Criterion 2: Simulating sync_brands failure shows sync_categories completed with row count, sync_brands failed, and catalog checkpoint NOT advanced."""
    monkeypatch.setenv("PRODUCT_HUB_ALLOW_LOCAL_TEST_URL", "1")
    mock_lxa = MockLxaServer()
    mock_lxa.fail_brands = True
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    try:
        with TestClient(app) as client:
            attach_csrf(client)
            _seed_legacy_lxa_graph_rules(client, include_optional_legacy=False)
            run_migration(
                api_base="http://testserver",
                apply=True,
                backup_file=tmp_path / "backup_c2.json",
                transport=_TestClientTransport(client),
            )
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


def test_astra_criterion_3_fault_injection_after_emit_recovery_and_cross_flow_dedup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Astra Criterion 3: Abort right after ctx.emit persists rows and before checkpoint advances -> re-run has 0 missing, 0 duplicate rows across BOTH wf_779e4bec9626 & wf_37646e056fc9, and accurate checkpoint."""
    monkeypatch.setenv("PRODUCT_HUB_ALLOW_LOCAL_TEST_URL", "1")
    mock_lxa = MockLxaServer()
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    try:
        with TestClient(app) as client:
            attach_csrf(client)
            _seed_legacy_lxa_graph_rules(client, include_optional_legacy=True)
            run_migration(
                api_base="http://testserver",
                apply=True,
                backup_file=tmp_path / "backup_c3.json",
                transport=_TestClientTransport(client),
            )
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


def test_lxa_fixed_https_origin_blocks_arbitrary_base_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """P0-1: LXA client pins production host to https://api.leixiaoan.com and rejects non-official baseUrl overrides."""
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    with TestClient(app) as client:
        attach_csrf(client)
        _seed_legacy_lxa_graph_rules(client, include_optional_legacy=False)
        run_migration(
            api_base="http://testserver",
            apply=True,
            backup_file=tmp_path / "backup_url.json",
            transport=_TestClientTransport(client),
        )
        _configure_lxa_secrets(client, "https://api.leixiaoan.com")

        # 1. Without PRODUCT_HUB_ALLOW_LOCAL_TEST_URL=1, even http://127.0.0.1 override MUST be rejected!
        monkeypatch.delenv("PRODUCT_HUB_ALLOW_LOCAL_TEST_URL", raising=False)
        r_local_blocked = client.post(
            "/desktop/rules/wf_1277057711ff/dry-run",
            json={"inputs": {"syncMode": "full", "baseUrl": "http://127.0.0.1:9999"}},
        ).json()
        assert r_local_blocked["status"] == "failed"
        assert "not allowed" in str(r_local_blocked.get("error") or "")

        # 2. Even WITH PRODUCT_HUB_ALLOW_LOCAL_TEST_URL=1, arbitrary external host MUST be rejected!
        monkeypatch.setenv("PRODUCT_HUB_ALLOW_LOCAL_TEST_URL", "1")
        r_evil_blocked = client.post(
            "/desktop/rules/wf_1277057711ff/dry-run",
            json={"inputs": {"syncMode": "full", "baseUrl": "https://evil-attacker.example.com"}},
        ).json()
        assert r_evil_blocked["status"] == "failed"
        assert "not allowed" in str(r_evil_blocked.get("error") or "")


def test_lxa_migration_guards_require_engine_404_and_no_legacy_creation(tmp_path: Path):
    """P0-7 + P0-3: require-engine mismatch rejected, missing active rule rejected without --allow-create, legacy wf_376 never created."""
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    with TestClient(app) as client:
        attach_csrf(client)
        transport = _TestClientTransport(client)

        # 1. --require-engine mysql against SQLite target MUST fail
        with pytest.raises(RuntimeError, match="engine mismatch"):
            run_migration(
                api_base="http://testserver",
                apply=False,
                require_engine="mysql",
                transport=transport,
            )

        # 2. --apply without --backup-file MUST fail
        _seed_legacy_lxa_graph_rules(client, include_optional_legacy=False)
        with pytest.raises(ValueError, match="backup-file"):
            run_migration(api_base="http://testserver", apply=True, backup_file=None, transport=transport)

        # 3. Missing active rule (delete wf_779) MUST fail without --allow-create
        assert client.delete("/desktop/rules/wf_779e4bec9626").status_code == 200
        with pytest.raises(RuntimeError, match="Refusing to create missing"):
            run_migration(
                api_base="http://testserver",
                apply=True,
                backup_file=tmp_path / "backup_missing.json",
                allow_create=False,
                transport=transport,
            )

        # 4. With --allow-create, missing active rule IS created, while absent optional legacy wf_376 is NEVER created!
        res = run_migration(
            api_base="http://testserver",
            apply=True,
            backup_file=tmp_path / "backup_allow_create.json",
            allow_create=True,
            require_engine="sqlite",
            transport=transport,
        )
        assert res["verified"] is True
        assert {r["ruleId"] for r in res["verifiedRules"]} == set(LXA_ACTIVE_RULE_IDS)
        assert client.get("/desktop/rules/wf_37646e056fc9").status_code == 404


def test_lxa_wf779_trial_mode_isolation_and_bloom_primary_stop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """P0-3: wf_779 trialMode writes to lxa_market_products_trial without touching prod state/dedupe; incremental uses Bloom primary stop + seen_in_run."""
    monkeypatch.setenv("PRODUCT_HUB_ALLOW_LOCAL_TEST_URL", "1")
    mock_lxa = MockLxaServer()
    mock_lxa.paged_products_by_series[101] = [
        [{"id": 1001, "title": "P1001", "average_market_price": {"average_market_price": 10000}}],
        [{"id": 1002, "title": "P1002", "average_market_price": {"average_market_price": 20000}}],
        [{"id": 1003, "title": "P1003", "average_market_price": {"average_market_price": 30000}}],
        [{"id": 1004, "title": "P1004", "average_market_price": {"average_market_price": 40000}}],
    ]
    mock_lxa.paged_products_by_series[102] = [
        [{"id": 2001, "title": "P2001", "average_market_price": {"average_market_price": 50000}}],
    ]
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    try:
        with TestClient(app) as client:
            attach_csrf(client)
            _seed_legacy_lxa_graph_rules(client, include_optional_legacy=False)
            run_migration(
                api_base="http://testserver",
                apply=True,
                backup_file=tmp_path / "backup_trial.json",
                transport=_TestClientTransport(client),
            )
            _configure_lxa_secrets(client, mock_lxa.base_url)

            # 1. Seed series catalog via wf_1277057711ff
            dim_run = _wait_for_task(
                client,
                client.post(
                    "/desktop/tasks/run",
                    json={"ruleId": "wf_1277057711ff", "inputs": {"syncMode": "full", "disablePauses": True}},
                ).json()["runId"],
            )
            assert dim_run["status"] == "completed", dim_run

            # 2. Run wf_779 with trialMode=True, syncMode=full, maxPagesFull=1 ->
            # MUST write to lxa_market_products_trial, truncate cleanly, and NOT touch prod dataset, prod dedupe, or prod checkpoint!
            trial_run = _wait_for_task(
                client,
                client.post(
                    "/desktop/tasks/run",
                    json={
                        "ruleId": "wf_779e4bec9626",
                        "inputs": {
                            "syncMode": "full",
                            "trialMode": True,
                            "seriesId": 101,
                            "maxPagesFull": 1,
                            "disablePauses": True,
                        },
                    },
                ).json()["runId"],
            )
            assert trial_run["status"] == "completed", trial_run
            trial_recs = client.get("/desktop/data/records", params={"datasetName": "lxa_market_products_trial"}).json()
            assert trial_recs["total"] == 1
            assert trial_recs["records"][0]["payload"]["product_id"] == 1001
            assert trial_recs["records"][0]["payload"]["sync_mode"] == "trial"

            # Prod dataset & prod checkpoint & prod dedupe MUST be completely untouched!
            prod_recs_before = client.get("/desktop/data/records", params={"datasetName": "lxa_market_products"}).json()
            assert prod_recs_before["total"] == 0

            inspect_state_wf = {
                "kind": "code_flow",
                "id": "wf_inspect_state_trial",
                "name": "Inspect State",
                "entryCode": (
                    "def run(ctx):\n"
                    "    return {\n"
                    "        'state': ctx.checkpoint.get('product_sync_state', {}, namespace='lxa_shared_state_v2'),\n"
                    "        'fresh': ctx.dedupe.check_new('dataset:lxa_market_products', ['product:1001']),\n"
                    "    }\n"
                ),
                "browserMode": "none",
            }
            insp = client.post("/desktop/code-flows/dry-run", json={"workflow": inspect_state_wf}).json()["result"]
            assert insp["state"] == {}
            assert insp["fresh"] == ["product:1001"]

            # 3. Seed Bloom with page 1 (1001) & page 2 (1002) ONLY (leaving dataset:lxa_market_products EMPTY to prove Bloom is PRIMARY!)
            seed_bloom_wf = {
                "kind": "code_flow",
                "id": "wf_seed_bloom_only",
                "name": "Seed Bloom Only",
                "sharedModules": ["lxa_client"],
                "entryCode": (
                    "from shared.lxa_client import BloomFilter, PRODUCT_SYNC_STATE_KEY, SHARED_STATE_NAMESPACE\n"
                    "def run(ctx):\n"
                    "    b = BloomFilter()\n"
                    "    b.add(1001)\n"
                    "    b.add(1002)\n"
                    "    ctx.checkpoint.set(PRODUCT_SYNC_STATE_KEY, {'baseline_complete': True, 'bloom': b.encode()}, namespace=SHARED_STATE_NAMESPACE)\n"
                    "    return {'ok': True}\n"
                ),
                "browserMode": "none",
            }
            assert client.post("/desktop/rules", json={"workflow": seed_bloom_wf, "runtimeId": "rt_none"}).status_code == 200
            assert _wait_for_task(client, client.post("/desktop/tasks/run", json={"ruleId": "wf_seed_bloom_only"}).json()["runId"])["status"] == "completed"

            # Run incremental for series 101: page 1 (1001 in bloom) & page 2 (1002 in bloom) ->
            # Bloom primary check stops after 2 consecutive empty pages (pages 3 & 4 NEVER requested)!
            mock_lxa.requests_log.clear()
            inc_bloom_run = _wait_for_task(
                client,
                client.post(
                    "/desktop/tasks/run",
                    json={"ruleId": "wf_779e4bec9626", "inputs": {"syncMode": "incremental", "seriesId": 101, "disablePauses": True}},
                ).json()["runId"],
            )
            assert inc_bloom_run["status"] == "completed", inc_bloom_run
            prod_pages = [int(req["params"]["page"]) for req in mock_lxa.requests_log if req["path"] == "/app/v1/platform/list-es-v4"]
            assert prod_pages == [1, 2], f"Expected Bloom 2-empty-page stop at [1, 2], got {prod_pages}"

            # 4. In-run dedup across pages: page 1 returns new product 1099, page 2 repeats 1099 (pagination shift) + known 1001 ->
            # 1099 is emitted ONCE (not twice!) and page 2 counts as 0 fresh!
            mock_lxa.paged_products_by_series[101] = [
                [{"id": 1099, "title": "P1099 New", "average_market_price": {"average_market_price": 99000}}],
                [{"id": 1099, "title": "P1099 Shifted", "average_market_price": {"average_market_price": 99000}}, {"id": 1001, "title": "P1001"}],
                [{"id": 1002, "title": "P1002"}],
                [{"id": 1004, "title": "P1004 Should Not Reach"}],
            ]
            mock_lxa.requests_log.clear()
            shift_run = _wait_for_task(
                client,
                client.post(
                    "/desktop/tasks/run",
                    json={"ruleId": "wf_779e4bec9626", "inputs": {"syncMode": "incremental", "seriesId": 101, "disablePauses": True}},
                ).json()["runId"],
            )
            assert shift_run["status"] == "completed", shift_run
            shift_pages = [int(req["params"]["page"]) for req in mock_lxa.requests_log if req["path"] == "/app/v1/platform/list-es-v4"]
            assert shift_pages == [1, 2, 3], f"Expected stop after 2 consecutive empty pages (2, 3), got {shift_pages}"
            recs_after = client.get("/desktop/data/records", params={"datasetName": "lxa_market_products"}).json()
            assert recs_after["total"] == 1
            assert recs_after["records"][0]["payload"]["product_id"] == 1099
    finally:
        mock_lxa.close()


def test_lxa_wf127_dimension_cache_refs_deletion_resync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """P0-3: wf_1277057711ff records lxa_dim_v2_* cache_refs on emitted_records so Data Center deletion clears cache and next incremental re-emits."""
    monkeypatch.setenv("PRODUCT_HUB_ALLOW_LOCAL_TEST_URL", "1")
    mock_lxa = MockLxaServer()
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    try:
        with TestClient(app) as client:
            attach_csrf(client)
            _seed_legacy_lxa_graph_rules(client, include_optional_legacy=False)
            run_migration(
                api_base="http://testserver",
                apply=True,
                backup_file=tmp_path / "backup_dim.json",
                transport=_TestClientTransport(client),
            )
            _configure_lxa_secrets(client, mock_lxa.base_url)

            # 1. Full dimension sync
            r_full = _wait_for_task(
                client,
                client.post(
                    "/desktop/tasks/run",
                    json={"ruleId": "wf_1277057711ff", "inputs": {"syncMode": "full", "disablePauses": True}},
                ).json()["runId"],
            )
            assert r_full["status"] == "completed", r_full

            cats = client.get("/desktop/data/records", params={"datasetName": "lxa_categories"}).json()
            assert cats["total"] == 2
            # Verify cache_refs linked to lxa_dim_v2_categories
            first_cat_detail = client.get(f"/desktop/data/records/{cats['records'][0]['id']}").json()["record"]
            assert any(ref.get("namespace") == "lxa_dim_v2_categories" for ref in (first_cat_detail.get("cacheRefs") or []))

            # 2. Incremental sync immediately -> 0 inserted (all skipped)
            r_inc1 = _wait_for_task(
                client,
                client.post(
                    "/desktop/tasks/run",
                    json={"ruleId": "wf_1277057711ff", "inputs": {"syncMode": "incremental", "disablePauses": True}},
                ).json()["runId"],
            )
            assert r_inc1["status"] == "completed", r_inc1
            st_cat1 = {s["name"]: s for s in r_inc1["stages"]}["sync_categories"]
            assert st_cat1["metrics"]["inserted"] == 0
            assert st_cat1["metrics"]["skipped"] == 2

            # 3. Delete one category record with deleteCache=True -> next incremental MUST re-emit ONLY that 1 record!
            del_r = client.post(
                "/desktop/data/records/delete",
                json={"ids": [cats["records"][0]["id"]], "deleteCache": True},
            )
            assert del_r.status_code == 200, del_r.text

            r_inc2 = _wait_for_task(
                client,
                client.post(
                    "/desktop/tasks/run",
                    json={"ruleId": "wf_1277057711ff", "inputs": {"syncMode": "incremental", "disablePauses": True}},
                ).json()["runId"],
            )
            assert r_inc2["status"] == "completed", r_inc2
            st_cat2 = {s["name"]: s for s in r_inc2["stages"]}["sync_categories"]
            assert st_cat2["metrics"]["inserted"] == 1
            assert st_cat2["metrics"]["skipped"] == 1
    finally:
        mock_lxa.close()


def test_lxa_schedule_secret_migration_dedupe_seeding_and_duplicate_merge(tmp_path: Path):
    """P0-3 + P0-7: Schedule secret migration extracts plaintext secrets -> encrypted lxa_api -> scrubs schedules; seeds dedupe & merges cross-rule duplicates."""
    data_dir = tmp_path / "data"
    app = create_desktop_app(data_dir=data_dir, dist_dir=REPO_ROOT / "dist-web")
    with TestClient(app) as client:
        attach_csrf(client)
        _seed_legacy_lxa_graph_rules(client, include_optional_legacy=False)
        store = app.state.desktop_store

        # Pre-populate one existing field in lxa_api (`registrationId`) to verify existing values are preserved!
        store.save_secret_profile(
            LXA_SECRET_PROFILE_NAME,
            description="Existing partial profile",
            fields={"registrationId": "existing-reg-keep-me"},
        )

        # Seed 3 paused schedules mirroring live `india` with plaintext secrets + non-secret params
        sched_defs = [
            (
                "Dim Sync Schedule",
                "wf_1277057711ff",
                {
                    "syncMode": "incremental",
                    "accessToken": MOCK_TOKEN,
                    "signKey": MOCK_SIGN_KEY,
                    "decryptKey": MOCK_DECRYPT_KEY,
                    "registrationId": "sched-reg-001",
                },
            ),
            (
                "Prod Full Schedule",
                "wf_779e4bec9626",
                {
                    "syncMode": "full",
                    "trialMode": False,
                    "maxSeriesBatch": 100,
                    "accessToken": MOCK_TOKEN,
                    "signKey": MOCK_SIGN_KEY,
                    "decryptKey": MOCK_DECRYPT_KEY,
                    "registrationId": "sched-reg-001",
                },
            ),
            (
                "Prod Inc Schedule",
                "wf_779e4bec9626",
                {
                    "syncMode": "incremental",
                    "trialMode": False,
                    "maxSeriesBatch": 100,
                    "accessToken": MOCK_TOKEN,
                    "signKey": MOCK_SIGN_KEY,
                    "decryptKey": MOCK_DECRYPT_KEY,
                    "registrationId": "sched-reg-001",
                },
            ),
        ]
        sched_ids: list[str] = []
        for name, rid, inputs in sched_defs:
            r = client.post(
                "/desktop/schedules",
                json={
                    "name": name,
                    "ruleId": rid,
                    "mode": "interval",
                    "config": {"every": 60, "unit": "minutes"},
                    "enabled": False,
                    "inputs": inputs,
                },
            )
            assert r.status_code in (200, 201), r.text
            sched_ids.append(r.json()["id"])

        # Seed cross-rule legacy duplicate rows for product:9001 and a category row with cache_key
        store.record_emitted_items(
            run_id="r_old_1",
            rule_id="wf_779e4bec9626",
            rule_name="Products",
            node_id="emit_full",
            dataset_name="lxa_market_products",
            items=[{"record_key": "product:9001", "product_id": 9001, "title": "Old"}],
            dedupe_key="record_key",
            dedup_scope="rule",
        )
        store.record_emitted_items(
            run_id="r_old_2",
            rule_id="wf_37646e056fc9",
            rule_name="New Products",
            node_id="emit_new",
            dataset_name="lxa_market_products",
            items=[{"record_key": "product:9001", "product_id": 9001, "title": "Newer"}],
            dedupe_key="record_key",
            dedup_scope="rule",
        )
        store.record_emitted_items(
            run_id="r_old_dim",
            rule_id="wf_1277057711ff",
            rule_name="Dims",
            node_id="emit_cat",
            dataset_name="lxa_categories",
            items=[{"record_key": "category:1", "cache_key": "category:1:hash_abc", "name": "箱包"}],
            dedupe_key="record_key",
            dedup_scope="rule",
        )
        assert client.get("/desktop/data/records", params={"datasetName": "lxa_market_products"}).json()["total"] == 2

        # Run full migration WITH schedule secret migration + dedupe seeding!
        res = run_migration(
            api_base="http://testserver",
            apply=True,
            backup_file=tmp_path / "backup_full_mig.json",
            migrate_secrets_from_data_dir=data_dir,
            seed_dedupe_from_data_dir=data_dir,
            transport=_TestClientTransport(client),
        )
        assert res["verified"] is True
        assert set(res["secretProfile"]["verifiedConfiguredFields"]) >= {"accessToken", "signKey", "decryptKey", "registrationId"}

        # 1. Verify encrypted lxa_api has extracted secrets AND preserved existing registrationId!
        resolved = store.resolve_secret_profile(LXA_SECRET_PROFILE_NAME)
        assert resolved["accessToken"] == MOCK_TOKEN
        assert resolved["signKey"] == MOCK_SIGN_KEY
        assert resolved["decryptKey"] == MOCK_DECRYPT_KEY
        assert resolved["registrationId"] == "existing-reg-keep-me"

        # 2. Verify all 3 schedules scrubbed accessToken/signKey/decryptKey while keeping non-secret params intact!
        for sid in sched_ids:
            raw_sched = store.get_schedule(sid, include_secrets=True)
            inputs = raw_sched["inputs"]
            assert "accessToken" not in inputs
            assert "signKey" not in inputs
            assert "decryptKey" not in inputs
            assert inputs["registrationId"] == "sched-reg-001"
            assert inputs["syncMode"] in ("full", "incremental")

        # 3. Verify legacy cross-rule duplicate rows merged into 1 row
        assert res["dedupeSeeding"]["mergedDuplicatesDeleted"] == 1
        merged_prods = client.get("/desktop/data/records", params={"datasetName": "lxa_market_products"}).json()
        assert merged_prods["total"] == 1

        # 4. Verify dedupe namespaces (`dataset:lxa_market_products` & `lxa_dim_v2_categories`) were seeded!
        check_dedupe_wf = {
            "kind": "code_flow",
            "id": "wf_check_seeded_dedupe",
            "name": "Check Seeded Dedupe",
            "entryCode": (
                "def run(ctx):\n"
                "    return {\n"
                "        'prodFresh': ctx.dedupe.check_new('dataset:lxa_market_products', ['product:9001', 'product:9999']),\n"
                "        'catFresh': ctx.dedupe.check_new('lxa_dim_v2_categories', ['category:1:hash_abc', 'category:2:hash_new']),\n"
                "    }\n"
            ),
            "browserMode": "none",
        }
        chk = client.post("/desktop/code-flows/dry-run", json={"workflow": check_dedupe_wf}).json()
        assert chk["status"] == "completed", chk
        assert chk["result"]["prodFresh"] == ["product:9999"]
        assert chk["result"]["catFresh"] == ["category:2:hash_new"]

