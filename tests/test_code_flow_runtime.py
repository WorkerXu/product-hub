"""Phase 1 Code Flow runtime hardening, SDK, security, dry-run, snapshots, and host proxy tests."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import socket
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from backend.server import create_desktop_app

REPO_ROOT = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _wait_for_task(client: TestClient, run_id: str, *, timeout: float = 20.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        resp = client.get(f"/desktop/tasks/{run_id}")
        assert resp.status_code == 200, resp.text
        last = resp.json()
        if last.get("status") in {"completed", "failed", "stopped"}:
            return last
        time.sleep(0.1)
    raise AssertionError(f"Task {run_id} did not finish within {timeout}s; last={last}")


@pytest.mark.asyncio
async def test_non_blocking_event_loop_code_flow_and_legacy_code_script(tmp_path: Path):
    """Running sync time.sleep(1.5) in BOTH Code Flow and legacy code.script must NOT block /api/actuator/health."""
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    serve_task = asyncio.create_task(server.serve())
    base_url = f"http://127.0.0.1:{port}"

    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=10.0) as client:
            # Wait for server startup
            for _ in range(50):
                try:
                    r = await client.get("/api/actuator/health")
                    if r.status_code == 200:
                        break
                except Exception:
                    pass
                await asyncio.sleep(0.05)
            else:
                raise AssertionError("uvicorn test server did not start")

            # 1. Code Flow with sync time.sleep(1.5)
            cf_workflow = {
                "kind": "code_flow",
                "id": "wf_sleep_cf",
                "name": "Sleep Code Flow",
                "entryCode": (
                    "import time\n"
                    "def run(ctx):\n"
                    "    with ctx.stage('nap', 'Nap'):\n"
                    "        time.sleep(1.5)\n"
                    "    return {'slept': True}\n"
                ),
                "timeoutSeconds": 30,
                "browserMode": "none",
            }
            cf_req = asyncio.create_task(
                client.post(
                    "/api/actuator/desktop/code-flows/dry-run",
                    json={"workflow": cf_workflow, "inputs": {}},
                )
            )
            await asyncio.sleep(0.25)

            cf_health_latencies: list[float] = []
            for _ in range(4):
                t0 = time.perf_counter()
                h = await client.get("/api/actuator/health")
                dt = (time.perf_counter() - t0) * 1000.0
                assert h.status_code == 200
                cf_health_latencies.append(dt)
                await asyncio.sleep(0.15)

            cf_resp = await cf_req
            assert cf_resp.status_code == 200, cf_resp.text
            assert cf_resp.json()["status"] == "completed"
            assert max(cf_health_latencies) < 250.0, f"Code Flow blocked event loop: {cf_health_latencies}"

            # 2. Legacy graph workflow with purePython code.script calling time.sleep(1.5)
            legacy_workflow = {
                "version": "1.0",
                "id": "wf_sleep_legacy",
                "name": "Sleep Legacy Script",
                "settings": {"browserMode": "none"},
                "inputs": [],
                "stateSchema": [{"name": "items", "type": "array", "initialValue": []}],
                "nodes": [
                    {"id": "start", "slug": "start", "type": "flow.start", "label": "Start", "config": {}},
                    {
                        "id": "py_sleep",
                        "slug": "py_sleep",
                        "type": "code.script",
                        "label": "Sleep Python",
                        "config": {
                            "runtime": "purePython",
                            "code": "import time\ndef run(ctx):\n    time.sleep(1.5)\n    return {'slept': True}\n",
                        },
                    },
                ],
                "edges": [{"id": "e1", "source": "start", "target": "py_sleep"}],
            }
            legacy_req = asyncio.create_task(
                client.post(
                    "/api/actuator/runs",
                    json={"workflow": legacy_workflow, "inputs": {}, "dryRun": True},
                )
            )
            await asyncio.sleep(0.25)

            legacy_health_latencies: list[float] = []
            for _ in range(4):
                t0 = time.perf_counter()
                h = await client.get("/api/actuator/health")
                dt = (time.perf_counter() - t0) * 1000.0
                assert h.status_code == 200
                legacy_health_latencies.append(dt)
                await asyncio.sleep(0.15)

            legacy_resp = await legacy_req
            assert legacy_resp.status_code == 200, legacy_resp.text
            assert legacy_resp.json()["status"] == "completed"
            assert max(legacy_health_latencies) < 250.0, f"Legacy code.script blocked event loop: {legacy_health_latencies}"
    finally:
        server.should_exit = True
        await serve_task


def test_hard_timeout_and_cancellation_kills_worker_process_group(tmp_path: Path):
    """Hard timeout (Code Flow, legacy code.script, ordinary node) and task stop must terminate child process groups."""
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    pid_file_timeout = tmp_path / "timeout_pids.json"
    pid_file_cancel = tmp_path / "cancel_pid.txt"

    # Slow HTTP server for ordinary node timeoutMs check
    class SlowHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            time.sleep(4.0)
            body = b'{"ok": true}'
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except Exception:
                pass

        def log_message(self, format: str, *args: Any) -> None:
            return

    slow_srv = ThreadingHTTPServer(("127.0.0.1", 0), SlowHandler)
    slow_url = f"http://127.0.0.1:{slow_srv.server_address[1]}/slow"
    slow_thread = threading.Thread(target=slow_srv.serve_forever, daemon=True)
    slow_thread.start()

    try:
        with TestClient(app) as client:
            # 1. Code Flow hard timeout kills BOTH worker and its spawned grandchild subprocess
            cf_timeout_wf = {
                "kind": "code_flow",
                "id": "wf_timeout_cf",
                "name": "Stuck Code Flow",
                "entryCode": (
                    "import json, os, subprocess, sys, time\n"
                    "def run(ctx):\n"
                    "    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
                    f"    with open({str(pid_file_timeout)!r}, 'w') as fh:\n"
                    "        json.dump({'worker': os.getpid(), 'child': child.pid}, fh)\n"
                    "    time.sleep(30)\n"
                ),
                "timeoutSeconds": 10,
                "browserMode": "none",
            }
            t0 = time.perf_counter()
            res = client.post(
                "/desktop/code-flows/dry-run",
                json={"workflow": cf_timeout_wf, "inputs": {}, "timeoutSeconds": 1.2},
            )
            elapsed = time.perf_counter() - t0
            assert res.status_code == 200, res.text
            body = res.json()
            assert body["status"] == "failed"
            err_cf = str(body.get("error") or "").lower()
            assert "timed out" in err_cf or "超时" in err_cf, err_cf
            assert elapsed < 6.0, f"Code Flow timeout took too long: {elapsed:.2f}s"

            assert pid_file_timeout.is_file()
            pids = json.loads(pid_file_timeout.read_text(encoding="utf-8"))
            time.sleep(0.2)
            assert not _pid_alive(int(pids["worker"])), "Worker PID survived timeout!"
            assert not _pid_alive(int(pids["child"])), "Grandchild PID survived process-group kill!"

            # 2. Legacy code.script hard timeout via policy.timeoutMs
            legacy_timeout_wf = {
                "version": "1.0",
                "id": "wf_timeout_legacy",
                "name": "Stuck Legacy Script",
                "settings": {"browserMode": "none"},
                "inputs": [],
                "stateSchema": [],
                "nodes": [
                    {"id": "start", "slug": "start", "type": "flow.start", "label": "Start", "config": {}},
                    {
                        "id": "stuck_py",
                        "slug": "stuck_py",
                        "type": "code.script",
                        "label": "Stuck Python",
                        "policy": {"timeoutMs": 1000, "retryCount": 0, "errorStrategy": "fail"},
                        "config": {
                            "runtime": "purePython",
                            "code": "import time\ndef run(ctx):\n    time.sleep(30)\n    return 1\n",
                        },
                    },
                ],
                "edges": [{"id": "e1", "source": "start", "target": "stuck_py"}],
            }
            t0 = time.perf_counter()
            r_leg = client.post("/runs", json={"workflow": legacy_timeout_wf, "inputs": {}, "dryRun": True})
            elapsed_leg = time.perf_counter() - t0
            assert r_leg.status_code == 200, r_leg.text
            assert r_leg.json()["status"] == "failed"
            err_leg = str(r_leg.json().get("error") or "").lower()
            assert "timed out" in err_leg or "超时" in err_leg, err_leg
            assert elapsed_leg < 6.0

            # 3. Ordinary node timeoutMs enforcement in kernel.py (net.http_request)
            http_timeout_wf = {
                "version": "1.0",
                "id": "wf_timeout_http",
                "name": "Ordinary Node Timeout",
                "settings": {"browserMode": "none"},
                "inputs": [],
                "stateSchema": [],
                "nodes": [
                    {"id": "start", "slug": "start", "type": "flow.start", "label": "Start", "config": {}},
                    {
                        "id": "slow_http",
                        "slug": "slow_http",
                        "type": "net.http_request",
                        "label": "Slow HTTP",
                        "policy": {"timeoutMs": 600, "retryCount": 0, "errorStrategy": "fail"},
                        "config": {
                            "method": "GET",
                            "url": slow_url,
                            "timeoutMs": 15000,
                            "inheritBrowserSession": False,
                        },
                    },
                ],
                "edges": [{"id": "e1", "source": "start", "target": "slow_http"}],
            }
            t0 = time.perf_counter()
            r_http = client.post("/runs", json={"workflow": http_timeout_wf, "inputs": {}, "dryRun": True})
            elapsed_http = time.perf_counter() - t0
            assert r_http.status_code == 200, r_http.text
            assert r_http.json()["status"] == "failed"
            err_http = str(r_http.json().get("error") or "").lower()
            assert "timed out" in err_http or "超时" in err_http, err_http
            assert elapsed_http < 2.5, f"Ordinary node timeoutMs not enforced: {elapsed_http:.2f}s"

            # 4. Task cancellation kills worker process group cleanly
            cf_cancel_wf = {
                "kind": "code_flow",
                "id": "wf_cancel_cf",
                "name": "Cancellable Code Flow",
                "entryCode": (
                    "import os, time\n"
                    "def run(ctx):\n"
                    f"    with open({str(pid_file_cancel)!r}, 'w') as fh:\n"
                    "        fh.write(str(os.getpid()))\n"
                    "    with ctx.stage('wait', 'Waiting'):\n"
                    "        time.sleep(30)\n"
                ),
                "timeoutSeconds": 60,
                "browserMode": "none",
            }
            save_r = client.post("/desktop/rules", json={"workflow": cf_cancel_wf, "runtimeId": "rt_none"})
            assert save_r.status_code == 200, save_r.text

            run_r = client.post("/desktop/tasks/run", json={"ruleId": "wf_cancel_cf", "inputs": {}})
            assert run_r.status_code in (200, 202), run_r.text
            run_id = run_r.json()["runId"]

            # Wait until worker subprocess writes its PID
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline and not pid_file_cancel.is_file():
                time.sleep(0.05)
            assert pid_file_cancel.is_file(), "Worker did not start in time"
            worker_pid = int(pid_file_cancel.read_text(encoding="utf-8").strip())

            stop_r = client.post(f"/desktop/tasks/{run_id}/stop")
            assert stop_r.status_code == 200, stop_r.text

            final = _wait_for_task(client, run_id, timeout=8.0)
            assert final["status"] == "stopped", final
            time.sleep(0.2)
            assert not _pid_alive(worker_pid), "Worker PID survived task cancellation!"
    finally:
        slow_srv.shutdown()
        slow_srv.server_close()


def test_secret_profiles_encryption_isolation_and_redaction(tmp_path: Path):
    """Verify encrypted secret_profiles CRUD, requiredSecrets allowlist, and zero secret leaks in DB/API/logs/tracebacks."""
    data_dir = tmp_path / "data"
    app = create_desktop_app(data_dir=data_dir, dist_dir=REPO_ROOT / "dist-web")

    raw_token = "LIVE_ACCESS_TOKEN_SECRET_987654"
    raw_sign = "LIVE_SIGN_KEY_SECRET_ABCDEF"
    raw_decrypt = "0123456789ABCDEF"
    raw_runtime_secret = "RUNTIME_OVERRIDE_SECRET_XYZ789"

    with TestClient(app) as client:
        # 1. Create secret profile via /api/actuator/desktop/secrets (tests PathRewriteMiddleware too)
        created = client.post(
            "/api/actuator/desktop/secrets",
            json={
                "name": "lxa_api",
                "description": "LXA production credentials",
                "fields": {
                    "accessToken": raw_token,
                    "signKey": raw_sign,
                    "decryptKey": raw_decrypt,
                    "registrationId": "reg-001",
                },
            },
        )
        assert created.status_code in (200, 201), created.text
        sec_body = created.json()
        assert sec_body["name"] == "lxa_api"
        assert set(sec_body["fieldNames"]) == {"accessToken", "signKey", "decryptKey", "registrationId"}
        for secret_val in (raw_token, raw_sign, raw_decrypt):
            assert secret_val not in created.text

        # 2. Verify SQLite stores Fernet ciphertext, NEVER plaintext
        conn = sqlite3.connect(str(data_dir / "desktop.db"))
        row = conn.execute("SELECT encrypted_fields_json FROM secret_profiles WHERE name = 'lxa_api'").fetchone()
        conn.close()
        assert row is not None
        raw_db_json = str(row[0])
        for secret_val in (raw_token, raw_sign, raw_decrypt):
            assert secret_val not in raw_db_json
        assert "enc:fernet:" in raw_db_json

        # 3. Partial update preserves omitted/empty/masked fields & deleteFields deletes explicitly
        upd = client.put(
            "/desktop/secrets/lxa_api",
            json={
                "description": "Updated desc",
                "fields": {
                    "accessToken": "",  # empty -> preserve
                    "decryptKey": "***",  # masked placeholder -> preserve
                    "registrationId": "reg-002",  # updated
                },
            },
        )
        assert upd.status_code == 200, upd.text
        assert set(upd.json()["fieldNames"]) == {"accessToken", "signKey", "decryptKey", "registrationId"}
        assert raw_token not in upd.text

        del_field = client.put(
            "/desktop/secrets/lxa_api",
            json={"fields": {}, "deleteFields": ["registrationId"]},
        )
        assert del_field.status_code == 200
        assert set(del_field.json()["fieldNames"]) == {"accessToken", "signKey", "decryptKey"}

        # 4. Enforce requiredSecrets allowlist
        unauthorized_wf = {
            "kind": "code_flow",
            "id": "wf_unauth_sec",
            "name": "Unauthorized Secret Access",
            "entryCode": "def run(ctx):\n    return ctx.secrets.get('lxa_api')\n",
            "requiredSecrets": ["some_other_profile"],
            "browserMode": "none",
        }
        unauth_res = client.post("/desktop/code-flows/dry-run", json={"workflow": unauthorized_wf, "inputs": {}})
        assert unauth_res.status_code == 200
        assert unauth_res.json()["status"] == "failed"
        assert "requiredSecrets" in str(unauth_res.json().get("error") or "")

        # 5. Live Code Flow receives real secrets + runtime secret input, attempts to print/log them -> all redacted!
        expected_hash = hashlib.sha256(f"{raw_token}|{raw_sign}|{raw_decrypt}|{raw_runtime_secret}".encode()).hexdigest()
        leak_test_wf = {
            "kind": "code_flow",
            "id": "wf_sec_leak_test",
            "name": "Secret Redaction Test",
            "inputs": [
                {"name": "customSecret", "type": "string", "secret": True, "default": ""},
                {"name": "failAfterLog", "type": "boolean", "default": False},
            ],
            "requiredSecrets": ["lxa_api"],
            "entryCode": (
                "import hashlib\n"
                "def run(ctx):\n"
                "    sec = ctx.secrets.get('lxa_api')\n"
                "    rt = ctx.inputs.get('customSecret') or ''\n"
                "    digest = hashlib.sha256((sec['accessToken'] + '|' + sec['signKey'] + '|' + sec['decryptKey'] + '|' + rt).encode()).hexdigest()\n"
                "    with ctx.stage('check', 'Check Secrets') as st:\n"
                "        print('STDOUT LEAK:', sec['accessToken'], sec['signKey'], rt)\n"
                "        ctx.log('LOG LEAK: ' + sec['accessToken'] + ' / ' + rt, raw=sec['decryptKey'])\n"
                "        ctx.emit('sec_audit', [{'id': 'a1', 'digest': digest}], business_key='id', mode='full')\n"
                "        st.metric('digest', digest)\n"
                "        if ctx.inputs.get('failAfterLog'):\n"
                "            raise RuntimeError(f'CRASH LEAK {sec[\"signKey\"]} {rt}')\n"
                "    return {'digest': digest}\n"
            ),
            "browserMode": "none",
        }
        assert client.post("/desktop/rules", json={"workflow": leak_test_wf, "runtimeId": "rt_none"}).status_code == 200

        # Run 1: Success run
        submit_ok = client.post(
            "/desktop/tasks/run",
            json={"ruleId": "wf_sec_leak_test", "inputs": {"customSecret": raw_runtime_secret, "failAfterLog": False}},
        )
        assert submit_ok.status_code in (200, 202), submit_ok.text
        run_ok = _wait_for_task(client, submit_ok.json()["runId"])
        assert run_ok["status"] == "completed", run_ok
        # Worker received the genuine live secret values (verified via SHA-256 digest)
        assert run_ok["stages"][0]["metrics"]["digest"] == expected_hash
        run_ok_text = json.dumps(run_ok, ensure_ascii=False)
        for secret_val in (raw_token, raw_sign, raw_decrypt, raw_runtime_secret):
            assert secret_val not in run_ok_text, f"Raw secret leaked in Task API response: {secret_val}"

        # Run 2: Failing run (traceback redaction)
        submit_fail = client.post(
            "/desktop/tasks/run",
            json={"ruleId": "wf_sec_leak_test", "inputs": {"customSecret": raw_runtime_secret, "failAfterLog": True}},
        )
        assert submit_fail.status_code in (200, 202), submit_fail.text
        run_fail = _wait_for_task(client, submit_fail.json()["runId"])
        assert run_fail["status"] == "failed"
        run_fail_text = json.dumps(run_fail, ensure_ascii=False)
        for secret_val in (raw_token, raw_sign, raw_decrypt, raw_runtime_secret):
            assert secret_val not in run_fail_text, f"Raw secret leaked in failed Task API response: {secret_val}"

        # Inspect entire task_runs table in SQLite -> ZERO raw secret strings anywhere!
        conn = sqlite3.connect(str(data_dir / "desktop.db"))
        dump_rows = conn.execute("SELECT request_json, traces_json, error_message, progress_text FROM task_runs").fetchall()
        conn.close()
        all_db_text = json.dumps(dump_rows, ensure_ascii=False)
        for secret_val in (raw_token, raw_sign, raw_decrypt, raw_runtime_secret):
            assert secret_val not in all_db_text, f"Raw secret leaked in task_runs DB table: {secret_val}"


def test_dry_run_side_effect_isolation(tmp_path: Path):
    """ctx.emit, ctx.kv.set, ctx.checkpoint.set, ctx.dedupe.commit, ctx.db.upsert_batch, ctx.file.write_text must NOT mutate real state in dry_run."""
    data_dir = tmp_path / "data"
    app = create_desktop_app(data_dir=data_dir, dist_dir=REPO_ROOT / "dist-web")
    sandbox_file_dir = tmp_path / "files_root"
    sandbox_file_dir.mkdir(parents=True, exist_ok=True)
    ext_db_path = tmp_path / "ext.db"

    conn = sqlite3.connect(str(ext_db_path))
    conn.execute("CREATE TABLE items (id TEXT PRIMARY KEY, val TEXT)")
    conn.execute("INSERT INTO items (id, val) VALUES ('seed', 'orig')")
    conn.commit()
    conn.close()

    with TestClient(app) as client:
        # Configure DB and File profiles via node manager API
        db_prof = client.put(
            "/node-manager/configs/io.database/profiles/new",
            json={"name": "test_ext_db", "values": {"driver": "sqlite", "sqlitePath": str(ext_db_path)}, "isDefault": True, "enableAfterSave": True},
        )
        assert db_prof.status_code == 200, db_prof.text
        file_prof = client.put(
            "/node-manager/configs/io.file/profiles/new",
            json={"name": "test_files", "values": {"rootDir": str(sandbox_file_dir), "allowWrite": True}, "isDefault": True, "enableAfterSave": True},
        )
        assert file_prof.status_code == 200, file_prof.text

        # Seed real KV + checkpoint + dedupe + emitted_records using a real seed flow
        seed_wf = {
            "kind": "code_flow",
            "id": "wf_dry_seed",
            "name": "Seed Flow",
            "entryCode": (
                "def run(ctx):\n"
                "    ctx.kv.set('ns_dry', 'k1', 'real_v1')\n"
                "    ctx.checkpoint.set('cp1', {'pos': 1})\n"
                "    ctx.dedupe.commit('ded_dry', ['existing_key'])\n"
                "    ctx.emit('dry_ds', [{'id': 'seed_1', 'v': 1}], business_key='id', mode='full')\n"
                "    return {'seeded': True}\n"
            ),
            "browserMode": "none",
        }
        assert client.post("/desktop/rules", json={"workflow": seed_wf, "runtimeId": "rt_none"}).status_code == 200
        seed_run = _wait_for_task(client, client.post("/desktop/tasks/run", json={"ruleId": "wf_dry_seed"}).json()["runId"])
        assert seed_run["status"] == "completed", seed_run

        # Now save and dry-run a mutating Code Flow
        mut_wf = {
            "kind": "code_flow",
            "id": "wf_dry_target",
            "name": "Dry Run Target",
            "entryCode": (
                "def run(ctx):\n"
                "    before_kv = ctx.kv.get('ns_dry', 'k1')\n"
                "    ctx.kv.set('ns_dry', 'k1', 'mutated_in_dry')\n"
                "    after_kv = ctx.kv.get('ns_dry', 'k1')\n"
                "    ctx.checkpoint.set('cp1', {'pos': 999}, namespace='checkpoint:wf_dry_seed')\n"
                "    fresh1 = ctx.dedupe.check_new('ded_dry', ['existing_key', 'new_key'])\n"
                "    ctx.dedupe.commit('ded_dry', ['new_key'])\n"
                "    fresh2 = ctx.dedupe.check_new('ded_dry', ['new_key'])\n"
                "    emit_res = ctx.emit('dry_ds', [{'id': 'dry_row_1', 'v': 2}], business_key='id', mode='incremental')\n"
                "    db_res = ctx.db.upsert_batch('items', [{'id': 'dry_db_1', 'val': 'nope'}], ['id'])\n"
                "    file_res = ctx.file.write_text('should_not_exist.txt', 'nope')\n"
                "    return {\n"
                "        'before_kv': before_kv, 'after_kv': after_kv,\n"
                "        'fresh1': fresh1, 'fresh2': fresh2,\n"
                "        'emit_res': emit_res, 'db_res': db_res, 'file_res': file_res,\n"
                "    }\n"
            ),
            "browserMode": "none",
        }
        assert client.post("/desktop/rules", json={"workflow": mut_wf, "runtimeId": "rt_none"}).status_code == 200

        dry_resp = client.post("/desktop/rules/wf_dry_target/dry-run", json={"inputs": {}})
        assert dry_resp.status_code == 200, dry_resp.text
        dry_body = dry_resp.json()
        assert dry_body["status"] == "completed", dry_body
        res = dry_body["result"]
        assert res["before_kv"] == "real_v1"
        assert res["after_kv"] == "mutated_in_dry"
        assert res["fresh1"] == ["new_key"]
        assert res["fresh2"] == []
        assert res["emit_res"]["dryRun"] is True
        assert res["emit_res"]["inserted"] == 1
        assert res["db_res"]["dryRun"] is True
        assert res["file_res"]["dryRun"] is True

        # Verify ZERO real mutations occurred!
        # 1. Data Center only has the 1 seeded row (not dry_row_1)
        recs = client.get("/desktop/data/records", params={"datasetName": "dry_ds"}).json()
        assert recs["total"] == 1
        assert recs["records"][0]["payload"]["id"] == "seed_1"

        # 2. External SQLite DB untouched
        conn = sqlite3.connect(str(ext_db_path))
        db_rows = conn.execute("SELECT id, val FROM items ORDER BY id").fetchall()
        conn.close()
        assert db_rows == [("seed", "orig")]

        # 3. File NOT created on disk
        assert not (sandbox_file_dir / "should_not_exist.txt").exists()

        # 4. Real KV, checkpoint, and dedupe keys untouched (verified by a second dry-run reading real state)
        verify_wf = {
            "kind": "code_flow",
            "id": "wf_dry_verify",
            "name": "Verify Unchanged",
            "entryCode": (
                "def run(ctx):\n"
                "    return {\n"
                "        'kv': ctx.kv.get('ns_dry', 'k1'),\n"
                "        'cp': ctx.checkpoint.get('cp1', None, namespace='checkpoint:wf_dry_seed'),\n"
                "        'fresh': ctx.dedupe.check_new('ded_dry', ['existing_key', 'new_key']),\n"
                "    }\n"
            ),
            "browserMode": "none",
        }
        ver = client.post("/desktop/code-flows/dry-run", json={"workflow": verify_wf}).json()
        assert ver["status"] == "completed", ver
        assert ver["result"]["kv"] == "real_v1"
        assert ver["result"]["cp"] == {"pos": 1}
        assert ver["result"]["fresh"] == ["new_key"]


def test_dataset_dedup_snapshots_shared_modules_and_upstream_trigger(tmp_path: Path):
    """Verify dataset-scoped dedup across flows, rule-scoped legacy dedup, snapshots/rollback, shared module validation, and upstream auto-trigger with cycle guard."""
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    with TestClient(app) as client:
        # 1. Shared modules validation & CRUD
        bad_name = client.put("/desktop/shared-modules/Bad-Name", json={"code": "X = 1\n"})
        assert bad_name.status_code in (400, 422)
        bad_syn = client.put("/desktop/shared-modules/good_mod", json={"code": "def broken(:\n"})
        assert bad_syn.status_code in (400, 422)
        ok_mod = client.put(
            "/desktop/shared-modules/price_fmt",
            json={"description": "Price formatter", "code": "def fmt(v):\n    return round(float(v), 2)\n"},
        )
        assert ok_mod.status_code == 200, ok_mod.text
        assert ok_mod.json()["version"] == 1

        # 2. Code Flow A & B writing same dataset + same business_key -> dataset-scoped dedup prevents cross-rule duplicates
        wf_a = {
            "kind": "code_flow",
            "id": "wf_ds_a",
            "name": "Dataset Writer A",
            "sharedModules": ["price_fmt"],
            "entryCode": (
                "from shared.price_fmt import fmt\n"
                "def run(ctx):\n"
                "    r = ctx.emit('shared_products', [{'sku': 'SKU-1', 'price': fmt(19.999)}, {'sku': 'SKU-2', 'price': fmt(29.5)}], business_key='sku', mode='full')\n"
                "    return r\n"
            ),
            "browserMode": "none",
        }
        wf_b = {
            "kind": "code_flow",
            "id": "wf_ds_b",
            "name": "Dataset Writer B",
            "dependsOn": ["wf_ds_a"],
            "autoTriggerOnUpstream": True,
            "entryCode": (
                "def run(ctx):\n"
                "    r = ctx.emit('shared_products', [{'sku': 'SKU-1', 'price': 20.0}, {'sku': 'SKU-3', 'price': 39.0}], business_key='sku', mode='full')\n"
                "    return r\n"
            ),
            "browserMode": "none",
        }
        assert client.post("/desktop/rules", json={"workflow": wf_a, "runtimeId": "rt_none"}).status_code == 200
        assert client.post("/desktop/rules", json={"workflow": wf_b, "runtimeId": "rt_none"}).status_code == 200

        # Shared module reports referencing Code Flows
        mod_detail = client.get("/desktop/shared-modules/price_fmt").json()
        assert any(ref["ruleId"] == "wf_ds_a" for ref in mod_detail["referencedBy"])

        # Running A automatically triggers downstream B (autoTriggerOnUpstream=True)
        run_a_id = client.post("/desktop/tasks/run", json={"ruleId": "wf_ds_a"}).json()["runId"]
        res_a = _wait_for_task(client, run_a_id)
        assert res_a["status"] == "completed"

        # Wait for downstream B task to complete
        deadline = time.monotonic() + 10.0
        b_task: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            tasks = client.get("/desktop/tasks", params={"pageSize": 20}).json()["tasks"]
            found = [t for t in tasks if t["ruleId"] == "wf_ds_b" and t["status"] == "completed"]
            if found:
                b_task = found[0]
                break
            time.sleep(0.1)
        assert b_task is not None, "Downstream Code Flow wf_ds_b was not auto-triggered!"

        # Total rows in shared_products MUST be 3 (SKU-1 deduplicated across wf_ds_a & wf_ds_b!)
        recs = client.get("/desktop/data/records", params={"datasetName": "shared_products"}).json()
        assert recs["total"] == 3
        skus = sorted(r["payload"]["sku"] for r in recs["records"])
        assert skus == ["SKU-1", "SKU-2", "SKU-3"]

        # 3. Legacy rule-scoped dedup backward compatibility (two rules -> 2 rows allowed when dedup_scope='rule')
        store = app.state.desktop_store
        store.record_emitted_items(
            run_id="r_leg_1",
            rule_id="leg_a",
            rule_name="Leg A",
            node_id="emit_a",
            dataset_name="legacy_ds",
            items=[{"sku": "L1"}],
            dedupe_key="sku",
            dedup_scope="rule",
        )
        store.record_emitted_items(
            run_id="r_leg_2",
            rule_id="leg_b",
            rule_name="Leg B",
            node_id="emit_b",
            dataset_name="legacy_ds",
            items=[{"sku": "L1"}],
            dedupe_key="sku",
            dedup_scope="rule",
        )
        leg_recs = client.get("/desktop/data/records", params={"datasetName": "legacy_ds"}).json()
        assert leg_recs["total"] == 2

        # 4. Snapshots & rollback
        wf_a_v2 = dict(wf_a, entryCode="def run(ctx):\n    return {'v': 2}\n")
        put_v2 = client.put("/desktop/rules/wf_ds_a", json={"workflow": wf_a_v2, "runtimeId": "rt_none"})
        assert put_v2.status_code == 200
        assert put_v2.json()["version"] == 2

        snaps = client.get("/desktop/rules/wf_ds_a/snapshots").json()["snapshots"]
        assert [s["version"] for s in snaps] == [2, 1]

        rolled = client.post("/desktop/rules/wf_ds_a/snapshots/1/rollback")
        assert rolled.status_code == 200, rolled.text
        assert rolled.json()["version"] == 3
        assert "from shared.price_fmt import fmt" in rolled.json()["workflow"]["entryCode"]

        # 5. Cycle guard: make wf_ds_a depend on wf_ds_b with autoTriggerOnUpstream=True -> triggers once each, no infinite loop!
        wf_a_cyc = dict(wf_a_v2, dependsOn=["wf_ds_b"], autoTriggerOnUpstream=True)
        assert client.put("/desktop/rules/wf_ds_a", json={"workflow": wf_a_cyc, "runtimeId": "rt_none"}).status_code == 200
        before_count = client.get("/desktop/tasks", params={"pageSize": 50}).json()["total"]
        cyc_run_id = client.post("/desktop/tasks/run", json={"ruleId": "wf_ds_a"}).json()["runId"]
        _wait_for_task(client, cyc_run_id)
        time.sleep(0.8)
        after_tasks = client.get("/desktop/tasks", params={"pageSize": 50}).json()
        # A triggered B, B saw A already in upstreamChain and did NOT re-trigger A -> exactly +2 tasks
        assert after_tasks["total"] == before_count + 2


def test_host_capability_proxies_db_file_llm_ocr(tmp_path: Path):
    """Verify ctx.db, ctx.file, ctx.llm, and ctx.ocr execute on host over RPC without exposing provider keys to worker."""
    data_dir = tmp_path / "data"
    app = create_desktop_app(data_dir=data_dir, dist_dir=REPO_ROOT / "dist-web")
    files_dir = tmp_path / "managed_files"
    files_dir.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "managed.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE products (sku TEXT PRIMARY KEY, title TEXT)")
    conn.commit()
    conn.close()

    llm_secret_key = "sk-host-only-llm-key-99999"
    ocr_secret_key = "sk-host-only-ocr-key-88888"
    captured_auth_headers: list[str] = []

    class MockOpenAIHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            captured_auth_headers.append(self.headers.get("Authorization", ""))
            length = int(self.headers.get("Content-Length") or 0)
            req_body = json.loads(self.rfile.read(length).decode("utf-8"))
            if self.path.endswith("/ocr"):
                resp = json.dumps({"text": "EXTRACTED TEXT FROM RECEIPT"}).encode("utf-8")
            else:
                model = str(req_body.get("model") or "")
                content = json.dumps({"category": "bag", "confidence": 0.98})
                resp = json.dumps({
                    "id": "chatcmpl-test",
                    "model": model,
                    "choices": [{"message": {"role": "assistant", "content": content}}],
                    "usage": {"total_tokens": 25},
                }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def log_message(self, format: str, *args: Any) -> None:
            return

    mock_ai = ThreadingHTTPServer(("127.0.0.1", 0), MockOpenAIHandler)
    ai_base = f"http://127.0.0.1:{mock_ai.server_address[1]}/v1"
    ai_thread = threading.Thread(target=mock_ai.serve_forever, daemon=True)
    ai_thread.start()

    try:
        with TestClient(app) as client:
            assert client.put(
                "/node-manager/configs/io.database/profiles/new",
                json={"name": "prod_db", "values": {"driver": "sqlite", "sqlitePath": str(db_path)}, "isDefault": True, "enableAfterSave": True},
            ).status_code == 200
            assert client.put(
                "/node-manager/configs/io.file/profiles/new",
                json={"name": "prod_files", "values": {"rootDir": str(files_dir), "allowWrite": True}, "isDefault": True, "enableAfterSave": True},
            ).status_code == 200
            assert client.put(
                "/node-manager/configs/ai.llm/profiles/new",
                json={
                    "name": "prod_llm",
                    "values": {"mode": "custom", "baseUrl": ai_base, "apiKey": llm_secret_key, "model": "mock-gpt"},
                    "isDefault": True,
                    "enableAfterSave": True,
                },
            ).status_code == 200
            assert client.put(
                "/node-manager/configs/doc.ocr/profiles/new",
                json={
                    "name": "prod_ocr",
                    "values": {
                        "endpointUrl": f"{ai_base}/ocr",
                        "method": "POST",
                        "authType": "bearer",
                        "apiKey": ocr_secret_key,
                        "payloadMode": "json_base64",
                        "imageFieldName": "image",
                        "textPath": "text",
                    },
                    "isDefault": True,
                    "enableAfterSave": True,
                },
            ).status_code == 200

            proxy_wf = {
                "kind": "code_flow",
                "id": "wf_host_proxies",
                "name": "Host Proxy Test",
                "entryCode": (
                    "import os\n"
                    "def run(ctx):\n"
                    "    # Ensure provider keys are NOT present in worker process env\n"
                    "    env_dump = ' '.join(os.environ.values())\n"
                    "    ctx.db.upsert_batch('products', [{'sku': 'P1', 'title': 'Bag A'}], ['sku'])\n"
                    "    rows = ctx.db.query('SELECT sku, title FROM products ORDER BY sku')\n"
                    "    ctx.file.write_text('notes/out.txt', 'hello-host-file')\n"
                    "    txt = ctx.file.read_text('notes/out.txt')\n"
                    "    llm_res = ctx.llm.complete('classify this', json_mode=True)\n"
                    "    ocr_res = ctx.ocr.recognize(b'fake-png-bytes', language='en')\n"
                    "    return {\n"
                    "        'db_rows': rows,\n"
                    "        'file_text': txt,\n"
                    "        'llm_data': llm_res['data'],\n"
                    "        'ocr_text': ocr_res['text'],\n"
                    "        'env_has_llm_key': 'sk-host-only-llm-key' in env_dump,\n"
                    "        'env_has_ocr_key': 'sk-host-only-ocr-key' in env_dump,\n"
                    "    }\n"
                ),
                "browserMode": "none",
            }
            assert client.post("/desktop/rules", json={"workflow": proxy_wf, "runtimeId": "rt_none"}).status_code == 200
            run_id = client.post("/desktop/tasks/run", json={"ruleId": "wf_host_proxies"}).json()["runId"]
            detail = _wait_for_task(client, run_id)
            assert detail["status"] == "completed", detail

            # Verify DB + File actually persisted on host
            conn = sqlite3.connect(str(db_path))
            assert conn.execute("SELECT sku, title FROM products").fetchall() == [("P1", "Bag A")]
            conn.close()
            assert (files_dir / "notes" / "out.txt").read_text(encoding="utf-8") == "hello-host-file"

            # Verify host sent the real provider Bearer tokens (worker never had them)
            assert f"Bearer {llm_secret_key}" in captured_auth_headers
            assert f"Bearer {ocr_secret_key}" in captured_auth_headers
            assert llm_secret_key not in json.dumps(detail)
            assert ocr_secret_key not in json.dumps(detail)
    finally:
        mock_ai.shutdown()
        mock_ai.server_close()
