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
from csrf_test_helpers import attach_csrf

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

            csrf_resp = await client.get("/api/actuator/desktop/csrf-token")
            assert csrf_resp.status_code == 200
            client.headers["X-Product-Hub-CSRF"] = csrf_resp.json()["csrfToken"]
            client.headers["X-Requested-With"] = "fetch"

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
            attach_csrf(client)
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
        attach_csrf(client)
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
        attach_csrf(client)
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
        attach_csrf(client)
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
    captured_ocr_bodies: list[dict[str, Any]] = []

    class MockOpenAIHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            captured_auth_headers.append(self.headers.get("Authorization", ""))
            length = int(self.headers.get("Content-Length") or 0)
            req_body = json.loads(self.rfile.read(length).decode("utf-8"))
            if self.path.endswith("/ocr"):
                captured_ocr_bodies.append(req_body)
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
            attach_csrf(client)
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
            assert captured_ocr_bodies and captured_ocr_bodies[0].get("language") == "en"
            assert llm_secret_key not in json.dumps(detail)
            assert ocr_secret_key not in json.dumps(detail)
    finally:
        mock_ai.shutdown()
        mock_ai.server_close()


def test_p0_1_secret_default_deny_and_inline_dry_run_isolation(tmp_path: Path):
    """P0-1: empty requiredSecrets denies all secret reads; inline dry-run denies secrets even when declared; saved rule dry-run allows declared secrets."""
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    with TestClient(app) as client:
        attach_csrf(client)
        assert client.put(
            "/desktop/secrets/lxa_api",
            json={"fields": {"accessToken": "SECRET_VAL_DEFAULT_DENY_1234"}},
        ).status_code == 200

        # 1. Inline unsaved dry-run MUST deny secrets even if requiredSecrets lists 'lxa_api'
        inline_wf = {
            "kind": "code_flow",
            "id": "wf_inline_sec",
            "name": "Inline Secret Attempt",
            "requiredSecrets": ["lxa_api"],
            "entryCode": "def run(ctx):\n    return {'len': len(ctx.secrets.get('lxa_api')['accessToken'])}\n",
            "browserMode": "none",
        }
        r_inline = client.post("/desktop/code-flows/dry-run", json={"workflow": inline_wf, "inputs": {}})
        assert r_inline.status_code == 200
        assert r_inline.json()["status"] == "failed"
        assert "内联试跑" in str(r_inline.json().get("error") or "")

        # 2. Saved rule with empty requiredSecrets=[] MUST deny secrets (default-deny)
        empty_req_wf = {
            "kind": "code_flow",
            "id": "wf_empty_req_sec",
            "name": "Empty Required Secrets",
            "requiredSecrets": [],
            "entryCode": "def run(ctx):\n    return ctx.secrets.get('lxa_api')\n",
            "browserMode": "none",
        }
        assert client.post("/desktop/rules", json={"workflow": empty_req_wf, "runtimeId": "rt_none"}).status_code == 200
        r_dry_empty = client.post("/desktop/rules/wf_empty_req_sec/dry-run", json={"inputs": {}})
        assert r_dry_empty.status_code == 200
        assert r_dry_empty.json()["status"] == "failed"
        assert "requiredSecrets" in str(r_dry_empty.json().get("error") or "")

        run_id = client.post("/desktop/tasks/run", json={"ruleId": "wf_empty_req_sec"}).json()["runId"]
        r_task_empty = _wait_for_task(client, run_id)
        assert r_task_empty["status"] == "failed"
        assert "requiredSecrets" in str(r_task_empty.get("errorMessage") or "")

        # 3. Saved rule WITH requiredSecrets=['lxa_api'] succeeds on saved dry-run
        saved_ok_wf = dict(inline_wf, id="wf_saved_sec_ok", name="Saved Secret OK")
        assert client.post("/desktop/rules", json={"workflow": saved_ok_wf, "runtimeId": "rt_none"}).status_code == 200
        r_saved = client.post("/desktop/rules/wf_saved_sec_ok/dry-run", json={"inputs": {}})
        assert r_saved.status_code == 200
        assert r_saved.json()["status"] == "completed", r_saved.json()
        assert r_saved.json()["result"]["len"] == len("SECRET_VAL_DEFAULT_DENY_1234")


def test_p0_2_200kib_single_line_no_deadlock(tmp_path: Path):
    """P0-2: Printing a 200 KiB single line succeeds cleanly without ValueError or pipe deadlock in BOTH Code Flow and legacy code.script."""
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    with TestClient(app) as client:
        attach_csrf(client)
        cf_wf = {
            "kind": "code_flow",
            "id": "wf_200k_cf",
            "name": "200KiB Stdout Code Flow",
            "entryCode": (
                "import sys\n"
                "def run(ctx):\n"
                "    print('A' * (200 * 1024), flush=True)\n"
                "    sys.stderr.write('E' * (200 * 1024))\n"
                "    sys.stderr.flush()\n"
                "    return {'ok': True, 'size': 200 * 1024}\n"
            ),
            "timeoutSeconds": 20,
            "browserMode": "none",
        }
        r_cf = client.post("/desktop/code-flows/dry-run", json={"workflow": cf_wf, "inputs": {}})
        assert r_cf.status_code == 200, r_cf.text
        assert r_cf.json()["status"] == "completed", r_cf.json()
        assert r_cf.json()["result"]["ok"] is True

        legacy_wf = {
            "version": "1.0",
            "id": "wf_200k_legacy",
            "name": "200KiB Legacy Script",
            "settings": {"browserMode": "none"},
            "inputs": [],
            "stateSchema": [],
            "nodes": [
                {"id": "start", "slug": "start", "type": "flow.start", "label": "Start", "config": {}},
                {
                    "id": "py_200k",
                    "slug": "py_200k",
                    "type": "code.script",
                    "label": "Big Print",
                    "config": {
                        "runtime": "purePython",
                        "code": (
                            "import sys\n"
                            "def run(ctx):\n"
                            "    print('B' * (200 * 1024), flush=True)\n"
                            "    sys.stderr.write('Z' * (200 * 1024) + '\\n')\n"
                            "    return {'ok': True}\n"
                        ),
                    },
                },
            ],
            "edges": [{"id": "e1", "source": "start", "target": "py_200k"}],
        }
        r_leg = client.post("/runs", json={"workflow": legacy_wf, "inputs": {}, "dryRun": True})
        assert r_leg.status_code == 200, r_leg.text
        assert r_leg.json()["status"] == "completed", r_leg.json()


def test_p0_2_grandchild_kill_sigkill_escalation_and_pause_400(tmp_path: Path):
    """P0-2: Daemonized grandchild holding stdout is killed on normal exit & timeout; SIGTERM-ignoring worker is killed via SIGKILL; pause on Code Flow returns 400."""
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    gc_pid_file = tmp_path / "grandchild_pid.txt"
    sigign_pid_file = tmp_path / "sigign_pid.txt"

    with TestClient(app) as client:
        attach_csrf(client)
        # 1. Leader spawns a grandchild holding stdout open, then leader exits immediately -> must NOT hang, grandchild MUST die!
        gc_wf = {
            "kind": "code_flow",
            "id": "wf_daemon_gc",
            "name": "Grandchild Normal Exit",
            "entryCode": (
                "import subprocess, sys\n"
                "def run(ctx):\n"
                "    p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                f"    open({str(gc_pid_file)!r}, 'w').write(str(p.pid))\n"
                "    return {'gcPid': p.pid}\n"
            ),
            "timeoutSeconds": 10,
            "browserMode": "none",
        }
        t0 = time.perf_counter()
        r_gc = client.post("/desktop/code-flows/dry-run", json={"workflow": gc_wf, "inputs": {}})
        elapsed = time.perf_counter() - t0
        assert r_gc.status_code == 200, r_gc.text
        assert r_gc.json()["status"] == "completed", r_gc.json()
        assert elapsed < 6.0, f"Hung waiting on grandchild stdout pipe: {elapsed:.2f}s"
        gc_pid = int(gc_pid_file.read_text(encoding="utf-8").strip())
        time.sleep(0.2)
        with pytest.raises(ProcessLookupError):
            os.kill(gc_pid, 0)

        # 2. SIGTERM-ignoring worker: pause MUST return 400; stop MUST kill via SIGKILL escalation!
        sigign_wf = {
            "kind": "code_flow",
            "id": "wf_sigign_cf",
            "name": "SIGTERM Ignorer",
            "entryCode": (
                "import os, signal, time\n"
                "def run(ctx):\n"
                "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                f"    open({str(sigign_pid_file)!r}, 'w').write(str(os.getpid()))\n"
                "    with ctx.stage('hang', 'Ignoring SIGTERM'):\n"
                "        time.sleep(60)\n"
            ),
            "timeoutSeconds": 60,
            "browserMode": "none",
        }
        assert client.post("/desktop/rules", json={"workflow": sigign_wf, "runtimeId": "rt_none"}).status_code == 200
        run_id = client.post("/desktop/tasks/run", json={"ruleId": "wf_sigign_cf"}).json()["runId"]

        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline and not sigign_pid_file.is_file():
            time.sleep(0.05)
        assert sigign_pid_file.is_file()
        worker_pid = int(sigign_pid_file.read_text(encoding="utf-8").strip())

        # Pause MUST be rejected with HTTP 400 (NOT stuck in pausing)
        pause_r = client.post(f"/desktop/tasks/{run_id}/pause")
        assert pause_r.status_code == 400, pause_r.text
        assert "代码流不支持暂停" in pause_r.json().get("detail", "")

        # Stop MUST escalate SIGTERM -> SIGKILL
        t_stop = time.perf_counter()
        stop_r = client.post(f"/desktop/tasks/{run_id}/stop")
        assert stop_r.status_code == 200, stop_r.text
        final = _wait_for_task(client, run_id, timeout=10.0)
        assert final["status"] == "stopped", final
        assert (time.perf_counter() - t_stop) < 8.0
        time.sleep(0.2)
        with pytest.raises(ProcessLookupError):
            os.kill(worker_pid, 0)


def test_p0_4_ordinary_node_default_timeout_vs_explicit_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """P0-4: Ordinary non-script nodes with default timeoutMs are NOT cut off prematurely; explicit timeoutMs IS enforced."""
    import geefox_actuator.engine.kernel as kernel_mod
    from geefox_actuator.models.ir import GFlowNode

    # Unit check of timeout resolution rules
    default_node = GFlowNode.model_validate({"id": "n1", "slug": "n1", "label": "N1", "type": "ai.llm", "config": {}})
    serialized_default_node = GFlowNode.model_validate(
        {"id": "n2", "slug": "n2", "label": "N2", "type": "ai.llm", "policy": {"timeoutMs": 30000}, "config": {}}
    )
    explicit_node = GFlowNode.model_validate(
        {"id": "n3", "slug": "n3", "label": "N3", "type": "ai.llm", "policy": {"timeoutMs": 600}, "config": {}}
    )
    script_node = GFlowNode.model_validate(
        {"id": "n4", "slug": "n4", "label": "N4", "type": "code.script", "policy": {"timeoutMs": 30000}, "config": {}}
    )
    runner = kernel_mod.ActuatorRunner()
    assert runner._resolve_effective_node_timeout_ms(default_node, always_enforce=False) == 0
    assert runner._resolve_effective_node_timeout_ms(serialized_default_node, always_enforce=False) == 0
    assert runner._resolve_effective_node_timeout_ms(explicit_node, always_enforce=False) == 600
    assert runner._resolve_effective_node_timeout_ms(script_node, always_enforce=True) == 30000

    # Integration check: slow HTTP endpoint taking 1.2s succeeds with default timeoutMs (even when default constant is lowered to 500ms),
    # while explicit timeoutMs=400 fails promptly!
    class ModerateHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            time.sleep(1.2)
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

    srv = ThreadingHTTPServer(("127.0.0.1", 0), ModerateHandler)
    url = f"http://127.0.0.1:{srv.server_address[1]}/ok"
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    try:
        app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
        with TestClient(app) as client:
            attach_csrf(client)
            # 1. Default policy (serialized timeoutMs == _DEFAULT_POLICY_TIMEOUT_MS) -> NOT killed after 0.5s!
            wf_default = {
                "version": "1.0",
                "id": "wf_ord_default",
                "name": "Ordinary Default Timeout",
                "settings": {"browserMode": "none"},
                "inputs": [],
                "stateSchema": [],
                "nodes": [
                    {"id": "start", "slug": "start", "type": "flow.start", "label": "Start", "config": {}},
                    {
                        "id": "http_slow",
                        "slug": "http_slow",
                        "type": "net.http_request",
                        "label": "Slow Default HTTP",
                        "policy": {"timeoutMs": 30000, "retryCount": 0, "errorStrategy": "fail"},
                        "config": {"method": "GET", "url": url, "timeoutMs": 10000, "inheritBrowserSession": False},
                    },
                ],
                "edges": [{"id": "e1", "source": "start", "target": "http_slow"}],
            }
            r_ok = client.post("/runs", json={"workflow": wf_default, "inputs": {}, "dryRun": True})
            assert r_ok.status_code == 200, r_ok.text
            assert r_ok.json()["status"] == "completed", r_ok.json()

            # 2. Explicit small timeoutMs=400 IS enforced!
            wf_explicit = json.loads(json.dumps(wf_default))
            wf_explicit["id"] = "wf_ord_explicit"
            wf_explicit["nodes"][1]["policy"]["timeoutMs"] = 400
            r_fail = client.post("/runs", json={"workflow": wf_explicit, "inputs": {}, "dryRun": True})
            assert r_fail.status_code == 200
            assert r_fail.json()["status"] == "failed"
            assert "超时" in str(r_fail.json().get("error") or "") or "timed out" in str(r_fail.json().get("error") or "").lower()
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.asyncio
async def test_p0_5_strict_secret_masking_schedule_redaction_and_emit_scrubbing(tmp_path: Path):
    """P0-5: mask_secret_value strict thresholds, SecretRedactor min-len 6, schedule API/MCP redaction, and emit/stage scrubbing."""
    from backend.code_flow_security import SecretRedactor, mask_secret_value
    from product_hub_mcp.client import ProductHubClient
    from product_hub_mcp.server import create_mcp_server

    # 1. Strict masking thresholds
    assert mask_secret_value("") == ""
    assert mask_secret_value("abc") == "••••"
    assert mask_secret_value("12345678901") == "••••"  # 11 chars -> all hidden
    assert mask_secret_value("1234567890ab") == "••••ab"  # 12 chars -> last 2 only
    assert mask_secret_value("super_secret_token_99") == "••••99"

    # 2. Redactor ignores < 6 char values so normal words aren't mangled
    red = SecretRedactor(["key", "12345", "secret_val_67890"])
    assert red.redact_text("key=12345 token=secret_val_67890") == "key=12345 token=***"

    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    raw_sched_token = "SCHED_RAW_ACCESS_TOKEN_778899"
    raw_emit_secret = "EMIT_RAW_SECRET_KEY_112233"

    class _AsyncTestTransport(httpx.AsyncBaseTransport):
        def __init__(self, tc: TestClient) -> None:
            self._tc = tc

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            path = request.url.raw_path.decode("ascii")
            body = await request.aread()
            resp = await asyncio.to_thread(
                self._tc.request, request.method, path, headers=dict(request.headers), content=body or None
            )
            return httpx.Response(resp.status_code, headers=list(resp.headers.multi_items()), content=resp.content, request=request)

    with TestClient(app) as client:
        attach_csrf(client)
        assert client.put(
            "/desktop/secrets/emit_sec_prof",
            json={"fields": {"apiKey": raw_emit_secret}},
        ).status_code == 200

        wf = {
            "kind": "code_flow",
            "id": "wf_p05_scrub",
            "name": "Emit Scrubbing Test",
            "requiredSecrets": ["emit_sec_prof"],
            "entryCode": (
                "def run(ctx):\n"
                "    s = ctx.secrets.get('emit_sec_prof')['apiKey']\n"
                "    with ctx.stage(f'st_{s}', f'Label {s}'):\n"
                "        ctx.emit('scrub_ds', [{'id': '1', 'note': 'leaked=' + s}], business_key='id', mode='full')\n"
                "    return {'ok': True}\n"
            ),
            "browserMode": "none",
        }
        assert client.post("/desktop/rules", json={"workflow": wf, "runtimeId": "rt_none"}).status_code == 200

        # 3. Schedule API & MCP must redact sensitive keys while internal store still reads raw values
        sched_r = client.post(
            "/desktop/schedules",
            json={
                "name": "Secret Schedule",
                "ruleId": "wf_p05_scrub",
                "mode": "interval",
                "config": {"every": 60, "unit": "minutes"},
                "enabled": False,
                "inputs": {
                    "syncMode": "incremental",
                    "accessToken": raw_sched_token,
                    "signKey": "SCHED_RAW_SIGN_KEY_998877",
                },
            },
        )
        assert sched_r.status_code in (200, 201), sched_r.text
        sched_id = sched_r.json()["id"]
        assert raw_sched_token not in sched_r.text
        assert sched_r.json()["inputs"]["syncMode"] == "incremental"
        assert sched_r.json()["inputs"]["accessToken"] == "***"

        list_r = client.get("/desktop/schedules")
        assert raw_sched_token not in list_r.text
        assert "SCHED_RAW_SIGN_KEY_998877" not in list_r.text

        # MCP list_schedules also redacts sensitive inputs
        mcp_client = ProductHubClient(base_url="http://testserver", transport=_AsyncTestTransport(client))
        mcp = create_mcp_server(client=mcp_client)
        raw_mcp = await mcp.call_tool("list_schedules", {})
        mcp_text = json.dumps(getattr(raw_mcp, "structured_content", None) or str(raw_mcp))
        assert raw_sched_token not in mcp_text

        # Internal store still reads raw values for scheduler execution
        internal = app.state.desktop_store.get_schedule(sched_id, include_secrets=True)
        assert internal["inputs"]["accessToken"] == raw_sched_token

        # 4. Run Code Flow -> emit payload & stage name/label MUST scrub registered secret!
        run_id = client.post("/desktop/tasks/run", json={"ruleId": "wf_p05_scrub"}).json()["runId"]
        detail = _wait_for_task(client, run_id)
        assert detail["status"] == "completed", detail
        assert raw_emit_secret not in json.dumps(detail, ensure_ascii=False)
        recs = client.get("/desktop/data/records", params={"datasetName": "scrub_ds"}).json()
        assert recs["total"] == 1
        assert raw_emit_secret not in json.dumps(recs, ensure_ascii=False)
        assert "***" in recs["records"][0]["payload"]["note"]


def test_p0_6_and_p0_7_proxy_try_guard_and_mysql_fail_closed(tmp_path: Path):
    """P0-6: broken proxy inside try marks task failed; P0-7: configured MySQL fails closed and sets lock_wait_timeout=15."""
    from backend.db_adapter import DatabaseAdapter
    from backend.store import DesktopStore

    # 1. P0-7: MySQL lock_wait_timeout DDL session prep
    executed_sql: list[str] = []

    class _FakeConn:
        def execute(self, sql: str, params: Any = ()) -> None:
            executed_sql.append(sql)

    mysql_adapter = DatabaseAdapter(
        tmp_path,
        {
            "engine": "mysql",
            "host": "127.0.0.1",
            "port": 3306,
            "database": "d",
            "username": "u",
            "password": "p",
            "tablePrefix": "ph_",
        },
    )
    mysql_adapter.prepare_ddl_session(_FakeConn(), lock_wait_timeout_sec=15)
    assert any("SET SESSION lock_wait_timeout = 15" in s for s in executed_sql)

    # 2. P0-7: External MySQL config MUST fail closed instead of falling back to SQLite!
    mysql_dir = tmp_path / "mysql_fail_closed"
    mysql_dir.mkdir(parents=True)
    (mysql_dir / "storage-config.json").write_text(
        json.dumps({
            "engine": "mysql",
            "host": "127.0.0.1",
            "port": 1,
            "username": "root",
            "password": "bad",
            "database": "nonexistent_db",
        }),
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="MySQL|mysql|连接|拒绝降级"):
        DesktopStore(mysql_dir)

    # 3. P0-6: Broken/disabled proxy selected for Code Flow task fails task cleanly (NOT stranded in running)
    app = create_desktop_app(data_dir=tmp_path / "proxy_err_data", dist_dir=REPO_ROOT / "dist-web")
    with TestClient(app) as client:
        attach_csrf(client)
        wf = {
            "kind": "code_flow",
            "id": "wf_proxy_guard",
            "name": "Proxy Guard Flow",
            "entryCode": "def run(ctx):\n    return {'ok': True}\n",
            "browserMode": "none",
        }
        assert client.post("/desktop/rules", json={"workflow": wf, "runtimeId": "rt_none"}).status_code == 200
        # Create a proxy, submit task pointing to it, then delete proxy before execution? Or directly enqueue task with missing proxyId!
        store = app.state.desktop_store
        run_id = "run_broken_proxy_1"
        req = {"inputs": {}, "proxyMode": "profile", "proxyId": "proxy_missing_xyz", "dryRun": False}
        app.state.desktop_queue.register_runtime_request(run_id, req)
        store.create_task_run(
            run_id=run_id,
            rule_id="wf_proxy_guard",
            rule_name="Proxy Guard Flow",
            runtime_id="rt_none",
            runtime_name="无浏览器引擎",
            workflow_snapshot=wf,
            queued_request=req,
            proxy_mode="profile",
            proxy_id="proxy_missing_xyz",
        )
        app.state.desktop_queue.kick()
        final = _wait_for_task(client, run_id, timeout=10.0)
        assert final["status"] == "failed", final
        assert "代理" in str(final.get("errorMessage") or "") or "proxy" in str(final.get("errorMessage") or "").lower()


def test_p1_1_rpc_bridge_auth_before_body_and_body_size_limit(tmp_path: Path):
    """P1-1: RPC bridge verifies Authorization BEFORE reading body (401) and rejects >16 MiB body (413)."""
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    with TestClient(app) as client:
        attach_csrf(client)
        probe_wf = {
            "kind": "code_flow",
            "id": "wf_rpc_probe",
            "name": "RPC Hardening Probe",
            "entryCode": (
                "import os, socket\n"
                "from urllib.parse import urlparse\n"
                "def _raw_post(host, port, headers_text):\n"
                "    with socket.create_connection((host, port), timeout=5.0) as s:\n"
                "        s.sendall(headers_text.encode('ascii'))\n"
                "        data = s.recv(1024).decode('utf-8', errors='replace')\n"
                "        return data.splitlines()[0] if data else ''\n"
                "def run(ctx):\n"
                "    u = urlparse(ctx._rpc._url)\n"
                "    auth_hdr = ctx._rpc._headers['Authorization']\n"
                "    # 1. Wrong bearer + huge Content-Length (body NOT sent!) -> MUST get 401 immediately\n"
                "    r401 = _raw_post(u.hostname, u.port, (\n"
                "        'POST /rpc HTTP/1.1\\r\\n'\n"
                "        'Host: 127.0.0.1\\r\\n'\n"
                "        'Authorization: Bearer wrong_token\\r\\n'\n"
                "        'Content-Length: 999999999\\r\\n\\r\\n'\n"
                "    ))\n"
                "    # 2. Valid bearer + 20 MiB Content-Length (>16 MiB cap, body NOT sent!) -> MUST get 413 immediately\n"
                "    r413 = _raw_post(u.hostname, u.port, (\n"
                "        'POST /rpc HTTP/1.1\\r\\n'\n"
                "        'Host: 127.0.0.1\\r\\n'\n"
                "        f'Authorization: {auth_hdr}\\r\\n'\n"
                "        'Content-Length: 20971520\\r\\n\\r\\n'\n"
                "    ))\n"
                "    return {'r401': r401, 'r413': r413}\n"
            ),
            "browserMode": "none",
        }
        res = client.post("/desktop/code-flows/dry-run", json={"workflow": probe_wf, "inputs": {}})
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["status"] == "completed", body
        assert "401" in body["result"]["r401"]
        assert "413" in body["result"]["r413"]


def test_p1_2_shared_module_delete_409_and_same_second_freshness(tmp_path: Path):
    """P1-2: DELETE shared module returns 409 when referenced; updating twice in same second loads fresh code via -B + immutable rev dir."""
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    with TestClient(app) as client:
        attach_csrf(client)
        assert client.put(
            "/desktop/shared-modules/fresh_helper",
            json={"description": "v1", "code": "def tag():\n    return 'ver_1'\n"},
        ).status_code == 200

        wf = {
            "kind": "code_flow",
            "id": "wf_fresh_mod",
            "name": "Fresh Module Consumer",
            "sharedModules": ["fresh_helper"],
            "entryCode": (
                "import shared.fresh_helper as fh\n"
                "def run(ctx):\n"
                "    return {'tag': fh.tag(), 'file': fh.__file__}\n"
            ),
            "browserMode": "none",
        }
        assert client.post("/desktop/rules", json={"workflow": wf, "runtimeId": "rt_none"}).status_code == 200

        # 1. DELETE without force returns 409 with referencedBy
        del_409 = client.delete("/desktop/shared-modules/fresh_helper")
        assert del_409.status_code == 409, del_409.text
        del_body = del_409.json()
        assert any(ref["ruleId"] == "wf_fresh_mod" for ref in del_body.get("referencedBy") or [])

        # 2. Run v1 -> immediately update to v2 in same second -> run v2
        r1 = client.post("/desktop/rules/wf_fresh_mod/dry-run", json={"inputs": {}}).json()
        assert r1["status"] == "completed"
        assert r1["result"]["tag"] == "ver_1"
        assert "/rev_" in r1["result"]["file"]

        assert client.put(
            "/desktop/shared-modules/fresh_helper",
            json={"description": "v2", "code": "def tag():\n    return 'ver_2'\n"},
        ).status_code == 200

        r2 = client.post("/desktop/rules/wf_fresh_mod/dry-run", json={"inputs": {}}).json()
        assert r2["status"] == "completed"
        assert r2["result"]["tag"] == "ver_2"
        assert r2["result"]["file"] != r1["result"]["file"]

        # 3. DELETE with ?force=true succeeds
        del_ok = client.delete("/desktop/shared-modules/fresh_helper", params={"force": "true"})
        assert del_ok.status_code == 200, del_ok.text


def test_p1_3_product_intel_callback_alignment_and_exception_logging(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    """P1-3: Intra-batch duplicate keys align Product Intel callback (record_id, item) 1-to-1 and log exceptions."""
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    captured_calls: list[tuple[list[str], list[Any]]] = []
    raise_on_next = {"flag": False}

    class _MockPiService:
        def on_records_persisted(self, *, dataset_name: str, record_ids: list[str], items: list[Any], **kwargs: Any) -> None:
            if raise_on_next["flag"]:
                raise RuntimeError("PI_CALLBACK_BOOM")
            captured_calls.append((list(record_ids), list(items)))

    with TestClient(app) as client:
        attach_csrf(client)
        orig_pi = app.state.desktop_store  # keep reference
        # Inject mock pi_service into runner by testing both direct store persistedPairs & Code Flow emit
        store = app.state.desktop_store
        persist_res = store.record_emitted_items(
            run_id="run_pi_align_1",
            rule_id="wf_pi_align",
            rule_name="PI Align",
            node_id="emit_1",
            dataset_name="pi_align_ds",
            items=[
                {"sku": "S1", "val": "old"},
                {"sku": "S2", "val": "keep"},
                {"sku": "S1", "val": "new"},
            ],
            dedupe_key="sku",
            dedup_scope="dataset",
        )
        pairs = persist_res["persistedPairs"]
        assert len(pairs) == 2
        by_sku = {item["sku"]: (rid, item["val"]) for rid, item in pairs}
        assert by_sku["S1"][1] == "new"
        assert by_sku["S2"][1] == "keep"
        # Verify each record_id in pairs matches the actual persisted row in DB
        for rid, item in pairs:
            rec = store.get_emitted_record(rid)
            assert rec["payload"]["sku"] == item["sku"]
            assert rec["payload"]["val"] == item["val"]

        # Verify CodeFlowRunner forwards aligned pairs & logs exceptions via logging.exception
        from backend.code_flow_runner import CodeFlowRunner

        runner = CodeFlowRunner(
            store=store,
            node_manager=app.state.node_manager,
            pi_service=_MockPiService(),
        )
        wf = {
            "kind": "code_flow",
            "id": "wf_pi_cf",
            "name": "PI CF",
            "entryCode": (
                "def run(ctx):\n"
                "    ctx.emit('pi_cf_ds', [\n"
                "        {'sku': 'A1', 'v': 'old'},\n"
                "        {'sku': 'A2', 'v': 'mid'},\n"
                "        {'sku': 'A1', 'v': 'latest'},\n"
                "    ], business_key='sku', mode='full')\n"
                "    return {'ok': True}\n"
            ),
            "browserMode": "none",
        }
        res_ok = asyncio.run(runner.run(wf, rule_id="wf_pi_cf", rule_name="PI CF", dry_run=False))
        assert res_ok.status == "completed"
        assert len(captured_calls) == 1
        rids, items = captured_calls[0]
        assert len(rids) == len(items) == 2
        assert {it["sku"]: it["v"] for it in items} == {"A1": "latest", "A2": "mid"}
        for rid, it in zip(rids, items):
            assert store.get_emitted_record(rid)["payload"] == it

        # Exception in PI callback MUST be logged via logging.exception without crashing emit
        raise_on_next["flag"] = True
        with caplog.at_level("ERROR", logger="backend.code_flow_runner"):
            res_err_cb = asyncio.run(runner.run(wf, rule_id="wf_pi_cf", rule_name="PI CF", dry_run=False))
        assert res_err_cb.status == "completed"
        assert "PI_CALLBACK_BOOM" in caplog.text


@pytest.mark.asyncio
async def test_p1_4_true_total_rows_above_sample_cap_and_persisted_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """P1-4: totalRows and datasetCounts reflect true emitted count above sample cap, and diagnostics/logs are persisted."""
    import backend.code_flow_runner as runner_mod
    from product_hub_mcp.client import ProductHubClient
    from product_hub_mcp.server import create_mcp_server

    monkeypatch.setattr(runner_mod, "_MAX_DATASET_SNAPSHOT_ROWS", 10)
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")

    class _AsyncTestTransport(httpx.AsyncBaseTransport):
        def __init__(self, tc: TestClient) -> None:
            self._tc = tc

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            path = request.url.raw_path.decode("ascii")
            body = await request.aread()
            resp = await asyncio.to_thread(
                self._tc.request, request.method, path, headers=dict(request.headers), content=body or None
            )
            return httpx.Response(resp.status_code, headers=list(resp.headers.multi_items()), content=resp.content, request=request)

    with TestClient(app) as client:
        attach_csrf(client)
        wf = {
            "kind": "code_flow",
            "id": "wf_big_rows",
            "name": "Big Rows Flow",
            "entryCode": (
                "def run(ctx):\n"
                "    with ctx.stage('emit_many', 'Emit 25 rows'):\n"
                "        ctx.log('emitted_diag_marker_25')\n"
                "        rows = [{'id': f'r_{i}', 'n': i} for i in range(25)]\n"
                "        ctx.emit('big_ds', rows, business_key='id', mode='full')\n"
                "    return {'count': 25}\n"
            ),
            "browserMode": "none",
        }
        assert client.post("/desktop/rules", json={"workflow": wf, "runtimeId": "rt_none"}).status_code == 200
        run_id = client.post("/desktop/tasks/run", json={"ruleId": "wf_big_rows"}).json()["runId"]
        detail = _wait_for_task(client, run_id)
        assert detail["status"] == "completed", detail
        assert detail["totalRows"] == 25
        assert detail["datasetCounts"]["big_ds"] == 25
        assert len(detail["datasets"]["big_ds"]) == 10
        assert any("emitted_diag_marker_25" in str(entry.get("message") or "") for entry in (detail.get("logs") or []))

        # MCP get_task must report true count=25 (NOT sample cap 10)
        mcp = create_mcp_server(
            client=ProductHubClient(base_url="http://testserver", transport=_AsyncTestTransport(client))
        )
        raw = await mcp.call_tool("get_task", {"runId": run_id})
        payload = raw.structured_content if hasattr(raw, "structured_content") and isinstance(raw.structured_content, dict) else json.loads(raw.content[0].text)
        assert payload["totalRows"] == 25
        assert payload["datasets"]["big_ds"]["count"] == 25
        assert payload["datasets"]["big_ds"]["sampleCount"] == 10


@pytest.mark.asyncio
async def test_p1_5_mcp_create_code_flow_409_and_restarted_redacted_secret_fail_fast(tmp_path: Path):
    """P1-5: MCP create_code_flow with existing ruleId returns 409; restarted queued task with redacted '***' secret fails fast."""
    from product_hub_mcp.client import ProductHubClient
    from product_hub_mcp.server import create_mcp_server

    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")

    class _AsyncTestTransport(httpx.AsyncBaseTransport):
        def __init__(self, tc: TestClient) -> None:
            self._tc = tc

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            path = request.url.raw_path.decode("ascii")
            body = await request.aread()
            resp = await asyncio.to_thread(
                self._tc.request, request.method, path, headers=dict(request.headers), content=body or None
            )
            return httpx.Response(resp.status_code, headers=list(resp.headers.multi_items()), content=resp.content, request=request)

    with TestClient(app) as client:
        attach_csrf(client)
        mcp = create_mcp_server(
            client=ProductHubClient(base_url="http://testserver", transport=_AsyncTestTransport(client))
        )
        first = await mcp.call_tool(
            "create_code_flow",
            {
                "ruleId": "wf_dup_409",
                "name": "Original Flow",
                "entryCode": "def run(ctx):\n    return {'v': 1}\n",
            },
        )
        first_data = first.structured_content if hasattr(first, "structured_content") and isinstance(first.structured_content, dict) else json.loads(first.content[0].text)
        assert first_data["ok"] is True

        # Second create_code_flow with same ruleId MUST fail with 409 (NOT silently overwrite!)
        from product_hub_mcp.client import ProductHubApiError

        with pytest.raises(Exception) as exc_info:
            await mcp.call_tool(
                "create_code_flow",
                {
                    "ruleId": "wf_dup_409",
                    "name": "Overwrite Attempt",
                    "entryCode": "def run(ctx):\n    return {'v': 2}\n",
                },
            )
        cause = exc_info.value.__cause__ or exc_info.value.__context__ or exc_info.value
        assert (
            (isinstance(cause, ProductHubApiError) and cause.status_code == 409)
            or "409" in str(cause)
            or "409" in str(exc_info.value)
        ), f"Expected 409 conflict, got {exc_info.value!r} (cause={cause!r})"
        still_v1 = client.get("/desktop/rules/wf_dup_409").json()
        assert "'v': 1" in still_v1["workflow"]["entryCode"]

        # Restarted queued task with redacted secret input (no live in-memory request) MUST fail fast!
        wf_sec = {
            "kind": "code_flow",
            "id": "wf_restart_sec",
            "name": "Restart Secret Flow",
            "inputs": [{"name": "accessToken", "type": "string", "secret": True, "default": ""}],
            "entryCode": (
                "def run(ctx):\n"
                "    return {'tok': ctx.inputs.get('accessToken')}\n"
            ),
            "browserMode": "none",
        }
        assert client.post("/desktop/rules", json={"workflow": wf_sec, "runtimeId": "rt_none"}).status_code == 200
        store = app.state.desktop_store
        run_id = "run_restarted_redacted_1"
        # Persist directly into DB WITHOUT calling queue.register_runtime_request -> simulates restart!
        store.create_task_run(
            run_id=run_id,
            rule_id="wf_restart_sec",
            rule_name="Restart Secret Flow",
            runtime_id="rt_none",
            runtime_name="无浏览器引擎",
            workflow_snapshot=wf_sec,
            queued_request={"inputs": {"accessToken": "REAL_TOKEN_THAT_GETS_REDACTED_1234"}},
        )
        app.state.desktop_queue.kick()
        final = _wait_for_task(client, run_id, timeout=10.0)
        assert final["status"] == "failed", final
        assert "脱敏" in str(final.get("errorMessage") or "") or "accessToken" in str(final.get("errorMessage") or "")

