"""Regression tests for Phase 2 code-review P0, P1, and P2 fixes."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import sys
from typing import Any

from fastapi.testclient import TestClient
from csrf_test_helpers import attach_csrf
import httpx
import pg8000.dbapi
import pymysql
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
MCP_DIR = REPO_ROOT / "mcp-server"
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

from backend.db_adapter import translate_placeholders
from backend.server import create_desktop_app
from backend.store import DesktopStore
from geefox_actuator.node_manager import NodeManagerStore
from product_hub_mcp.client import ProductHubApiError, ProductHubClient
from product_hub_mcp.server import create_mcp_server


class _TestClientTransport(httpx.AsyncBaseTransport):
    """Bridge async httpx calls into FastAPI's TestClient."""

    def __init__(self, tc: TestClient) -> None:
        self._tc = tc

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.url.query:
            path += "?" + request.url.query.decode("utf-8")
        resp = self._tc.request(
            request.method,
            path,
            content=request.content,
            headers=dict(request.headers),
        )
        return httpx.Response(
            status_code=resp.status_code,
            headers=resp.headers,
            content=resp.content,
            request=request,
        )


async def _call_tool(mcp: Any, name: str, args: dict[str, Any] | None = None) -> Any:
    raw = await mcp.call_tool(name, args or {})
    if getattr(raw, "isError", False):
        msg = raw.content[0].text if getattr(raw, "content", None) else str(raw)
        raise RuntimeError(msg)
    if hasattr(raw, "structured_content") and isinstance(raw.structured_content, dict):
        return raw.structured_content
    if hasattr(raw, "content") and raw.content:
        return json.loads(raw.content[0].text)
    if isinstance(raw, tuple) and len(raw) == 2 and isinstance(raw[1], dict):
        return raw[1]
    if isinstance(raw, list) and raw and hasattr(raw[0], "text"):
        return json.loads(raw[0].text)
    return raw


class _DummyPyMySQLConn:
    """Minimal connection mock supporting PyMySQL Cursor.mogrify escaping."""

    encoding = "utf8mb4"

    def escape(self, obj: Any, mapping: Any = None) -> str:
        if isinstance(obj, str):
            return "'" + obj.replace("'", "''") + "'"
        if obj is None:
            return "NULL"
        return str(obj)


# ---------------------------------------------------------------------------
# P0-1: MySQL placeholder escaping, task_runs.flow_kind column & backfill
# ---------------------------------------------------------------------------


def test_p0_1_translate_placeholders_mysql_and_postgres_escaping():
    cur = pymysql.cursors.Cursor(_DummyPyMySQLConn())

    # Literal % inside LIKE combined with ? placeholders (formerly crashed PyMySQL with ValueError)
    sql_like = (
        """SELECT run_id FROM task_runs WHERE workflow_snapshot_json LIKE '%"kind": "code_flow"%' """
        """AND rule_id = ? LIMIT ? OFFSET ?"""
    )
    mysql_sql = translate_placeholders(sql_like, "mysql")
    formatted = cur.mogrify(mysql_sql, ("wf_1", 20, 0))
    assert """LIKE '%"kind": "code_flow"%'""" in formatted
    assert "LIMIT 20 OFFSET 0" in formatted

    # Empty params tuple with literal % (PyMySQL still runs % formatting when args == ())
    sql_no_qmark = """SELECT * FROM task_runs WHERE rule_name LIKE '%demo%'"""
    mysql_no_qmark = translate_placeholders(sql_no_qmark, "mysql")
    assert cur.mogrify(mysql_no_qmark, ()) == """SELECT * FROM task_runs WHERE rule_name LIKE '%demo%'"""

    # Existing %% must not be double-escaped to %%%%
    sql_already_escaped = """SELECT * FROM t WHERE a LIKE '%%abc%%' AND b = ?"""
    mysql_already = translate_placeholders(sql_already_escaped, "mysql")
    assert mysql_already == """SELECT * FROM t WHERE a LIKE '%%abc%%' AND b = %s"""
    assert cur.mogrify(mysql_already, (42,)) == """SELECT * FROM t WHERE a LIKE '%abc%' AND b = 42"""

    # PostgreSQL pg8000 format paramstyle: inside single quotes stays literal %, outside quotes escapes %
    pg_sql = translate_placeholders(
        """SELECT * FROM task_runs WHERE workflow_snapshot_json LIKE '%"kind"%' AND (queue_seq % 2 = 0) LIMIT ?""",
        "postgresql",
    )
    pg_out, pg_vals = pg8000.dbapi.convert_paramstyle("format", pg_sql, (15,))
    assert """LIKE '%"kind"%'""" in pg_out
    assert "queue_seq % 2 = 0" in pg_out
    assert "LIMIT $1" in pg_out
    assert pg_vals == (15,)

    # SQLite remains untouched
    assert translate_placeholders(sql_like, "sqlite") == sql_like


def test_p0_1_task_runs_flow_kind_migration_backfill_and_no_false_positive(tmp_path: Path):
    data_dir = tmp_path / "data"
    store = DesktopStore(data_dir=data_dir)

    # Intercept every SQL executed during task_page and verify PyMySQL mogrify succeeds cleanly
    executed_sqls: list[tuple[str, tuple[Any, ...]]] = []
    orig_connect = store._db.connect

    class _TracingConn:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def __enter__(self) -> "_TracingConn":
            self._inner.__enter__()
            return self

        def __exit__(self, *args: Any) -> bool:
            return self._inner.__exit__(*args)

        def close(self) -> None:
            self._inner.close()

        def begin_immediate(self) -> None:
            self._inner.begin_immediate()

        def execute(self, sql: str, params: Any = ()) -> Any:
            executed_sqls.append((sql, tuple(params)))
            return self._inner.execute(sql, params)

        def executemany(self, sql: str, seq: Any) -> Any:
            return self._inner.executemany(sql, seq)

    # 1. Legacy graph workflow whose node config contains `"kind": "code_flow"` MUST stay flowKind == "graph"
    tricky_graph_wf = {
        "version": "1.0",
        "id": "rule_tricky_graph",
        "name": "Tricky Graph Flow",
        "description": "Contains literal code_flow text inside node config",
        "nodes": [
            {
                "id": "n1",
                "slug": "step_1",
                "label": "Step 1",
                "type": "code.script",
                "config": {
                    "code": 'payload = {"kind": "code_flow"}\nreturn payload',
                    "sample": {"kind": "code_flow"},
                },
            }
        ],
        "edges": [],
    }
    code_wf = {
        "kind": "code_flow",
        "version": "1.0",
        "id": "wf_real_code",
        "name": "Real Code Flow",
        "description": "True code flow",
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

    store.save_rule(tricky_graph_wf)
    store.save_rule(code_wf, runtime_id="rt_none")

    store.create_task_run(
        run_id="run_graph_tricky",
        rule_id="rule_tricky_graph",
        rule_name="Tricky Graph Flow",
        runtime_id="rt_none",
        runtime_name="无浏览器引擎",
        workflow_snapshot=tricky_graph_wf,
    )
    store.create_task_run(
        run_id="run_real_code",
        rule_id="wf_real_code",
        rule_name="Real Code Flow",
        runtime_id="rt_none",
        runtime_name="无浏览器引擎",
        workflow_snapshot=code_wf,
    )

    # Verify fresh listing classifies both accurately & composite index exists
    store._db.connect = lambda: _TracingConn(orig_connect())  # type: ignore[method-assign]
    try:
        page_all = store.task_page(page=1, page_size=20)
        page_filtered = store.task_page(page=1, page_size=20, rule_id="rule_tricky_graph")
        page_search = store.task_page(page=1, page_size=20, query="Tricky")
    finally:
        store._db.connect = orig_connect  # type: ignore[method-assign]

    by_id = {t["runId"]: t for t in page_all["tasks"]}
    assert by_id["run_graph_tricky"]["flowKind"] == "graph"
    assert by_id["run_real_code"]["flowKind"] == "code"
    assert len(page_filtered["tasks"]) == 1
    assert page_filtered["tasks"][0]["flowKind"] == "graph"
    assert len(page_search["tasks"]) == 1

    # Verify EVERY SQL captured by task_page formats cleanly under PyMySQL mogrify!
    cur = pymysql.cursors.Cursor(_DummyPyMySQLConn())
    for sql, params in executed_sqls:
        assert "LIKE '%\"kind\"" not in sql
        mysql_sql = translate_placeholders(sql, "mysql")
        cur.mogrify(mysql_sql, params)

    # Verify composite index idx_task_runs_rule_started exists
    with sqlite3.connect(data_dir / "desktop.db") as raw_conn:
        idx_names = {row[1] for row in raw_conn.execute("PRAGMA index_list(task_runs)").fetchall()}
        assert "idx_task_runs_rule_started" in idx_names

        # Simulate legacy DB upgrade: recreate task_runs WITHOUT flow_kind column, keep both rows, re-init store
        raw_conn.execute("ALTER TABLE task_runs RENAME TO task_runs_old")
        raw_conn.execute(
            """
            CREATE TABLE task_runs (
                run_id TEXT PRIMARY KEY,
                rule_id TEXT NOT NULL,
                rule_name TEXT NOT NULL,
                runtime_id TEXT NOT NULL,
                runtime_name TEXT NOT NULL,
                status TEXT NOT NULL,
                progress_text TEXT NOT NULL,
                total_steps INTEGER NOT NULL DEFAULT 0,
                completed_steps INTEGER NOT NULL DEFAULT 0,
                total_rows INTEGER NOT NULL DEFAULT 0,
                duration_ms REAL NOT NULL DEFAULT 0,
                error_message TEXT,
                workflow_snapshot_json TEXT NOT NULL,
                traces_json TEXT NOT NULL,
                datasets_json TEXT NOT NULL,
                diagnostics_json TEXT,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                execution_started_at TEXT,
                request_json TEXT,
                trigger_source TEXT NOT NULL DEFAULT 'manual',
                schedule_id TEXT,
                schedule_name TEXT,
                queue_seq INTEGER NOT NULL DEFAULT 0,
                proxy_mode TEXT NOT NULL DEFAULT 'inherit',
                proxy_id TEXT,
                proxy_name TEXT
            )
            """
        )
        raw_conn.execute(
            """
            INSERT INTO task_runs (
                run_id, rule_id, rule_name, runtime_id, runtime_name, status, progress_text,
                total_steps, completed_steps, total_rows, duration_ms, error_message,
                workflow_snapshot_json, traces_json, datasets_json, diagnostics_json,
                started_at, finished_at, execution_started_at, request_json,
                trigger_source, schedule_id, schedule_name, queue_seq,
                proxy_mode, proxy_id, proxy_name
            )
            SELECT
                run_id, rule_id, rule_name, runtime_id, runtime_name, status, progress_text,
                total_steps, completed_steps, total_rows, duration_ms, error_message,
                workflow_snapshot_json, traces_json, datasets_json, diagnostics_json,
                started_at, finished_at, execution_started_at, request_json,
                trigger_source, schedule_id, schedule_name, queue_seq,
                proxy_mode, proxy_id, proxy_name
            FROM task_runs_old
            """
        )
        raw_conn.execute("DROP TABLE task_runs_old")
        raw_conn.commit()

    upgraded_store = DesktopStore(data_dir=data_dir)
    upgraded_page = upgraded_store.task_page(page=1, page_size=20)
    upgraded_by_id = {t["runId"]: t for t in upgraded_page["tasks"]}
    assert upgraded_by_id["run_graph_tricky"]["flowKind"] == "graph"
    assert upgraded_by_id["run_real_code"]["flowKind"] == "code"


# ---------------------------------------------------------------------------
# P0-2 & P1-5 & P1-6: Zero plaintext credential leakage + node_manager hardening
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_2_zero_credential_leakage_across_discovery_and_short_secret_mask(tmp_path: Path):
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    secrets_to_never_leak = [
        "r3d1sSecretPass99",
        "feishu_hook_token_abc123",
        "ding_token_xyz987",
        "wecom_key_secret_456",
        "ocr_query_secret_key",
        "ocr_static_secret_body",
        "ocr_hdr_secret_str",
        "http_hdr_secret_list",
        "webhook_secret_path_tok",
        "webhook_custom_hdr_secret",
        "webhook_bearer_secret",
        "mqSuperSecretPass",
        "kafkaSaslSecretPass",
        "rtProxyPass888",
        "cdp_secret_session_uuid",
        "cdp_query_tok_777",
        "p5wrd",  # 5-char short password
    ]

    with TestClient(app) as tc:
        attach_csrf(tc)
        # 1. Seed Node Manager capabilities with sensitive URLs, headers, staticBodyJson, and 5-char short password
        assert tc.put(
            "/node-manager/configs/builtin.cache/profiles/new",
            json={
                "name": "Redis Secret",
                "values": {
                    "driver": "redis",
                    "connectionUrl": "redis://:r3d1sSecretPass99@redis.internal:6379/2?ssl_cert=abc",
                    "host": "redis.internal",
                    "port": 6379,
                    "password": "p5wrd",
                },
                "isDefault": False,
            },
        ).status_code == 200

        for pname, provider, wurl in (
            ("Feishu Bot", "feishu", "https://open.feishu.cn/open-apis/bot/v2/hook/feishu_hook_token_abc123"),
            ("Ding Bot", "dingtalk", "https://oapi.dingtalk.com/robot/send?access_token=ding_token_xyz987"),
            ("WeCom Bot", "wecom", "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=wecom_key_secret_456"),
        ):
            r = tc.put(
                "/node-manager/configs/net.notify/profiles/new",
                json={
                    "name": pname,
                    "values": {"provider": provider, "webhookUrl": wurl, "webhookSecret": "p5wrd"},
                    "isDefault": provider == "feishu",
                },
            )
            assert r.status_code == 200
            # Short 5-char password MUST mask as "••••" (zero plaintext chars)
            assert r.json()["profile"]["maskedSecrets"]["webhookSecret"] == "••••"

        assert tc.put(
            "/node-manager/configs/doc.ocr/profiles/new",
            json={
                "name": "OCR Secret",
                "values": {
                    "endpointUrl": "https://ocr.internal:8866/predict?api_key=ocr_query_secret_key",
                    "authType": "query",
                    "authHeaderName": "api_key",
                    "apiKey": "sk-ocr-long-secret-token-99",
                    "extraHeaders": "X-Ocr-Secret: ocr_hdr_secret_str\nX-Trace: 1",
                    "staticBodyJson": '{"secret_param": "ocr_static_secret_body"}',
                },
                "isDefault": True,
            },
        ).status_code == 200

        assert tc.put(
            "/node-manager/configs/net.http_request/profiles/new",
            json={
                "name": "HTTP Secret",
                "values": {
                    "baseUrl": "https://user:p5wrd@api.internal/v1?token=ocr_query_secret_key",
                    "authType": "bearer",
                    "apiKey": "p5wrd",
                    "defaultHeaders": [{"key": "X-Auth", "value": "http_hdr_secret_list"}],
                },
                "isDefault": True,
            },
        ).status_code == 200

        # 2. Seed Output Targets (Webhook + RabbitMQ + Kafka)
        wh_resp = tc.post(
            "/desktop/output-targets",
            json={
                "name": "Sensitive Webhook",
                "kind": "webhook",
                "config": {
                    "url": "https://hooks.internal/v2/webhook_secret_path_tok?key=webhook_bearer_secret",
                    "method": "POST",
                    "headers": {"X-Api-Secret": "webhook_custom_hdr_secret"},
                    "authType": "bearer",
                    "authToken": "webhook_bearer_secret",
                },
            },
        )
        assert wh_resp.status_code == 201
        wh_obj = wh_resp.json().get("target", wh_resp.json())
        assert "webhook_secret_path_tok" not in wh_obj["summary"]
        assert wh_obj["summary"] == "POST https://hooks.internal"

        mq_resp = tc.post(
            "/desktop/output-targets",
            json={
                "name": "Sensitive RabbitMQ",
                "kind": "rabbitmq",
                "config": {
                    "url": "amqp://admin:mqSuperSecretPass@mq.internal:5672/prod",
                    "queue": "items_q",
                },
            },
        )
        assert mq_resp.status_code == 201
        mq_obj = mq_resp.json().get("target", mq_resp.json())
        assert "mqSuperSecretPass" not in mq_obj["summary"]

        kafka_resp = tc.post(
            "/desktop/output-targets",
            json={
                "name": "Sensitive Kafka",
                "kind": "kafka",
                "config": {
                    "bootstrapServers": "kafka.internal:9092",
                    "topic": "items",
                    "securityProtocol": "SASL_SSL",
                    "saslUsername": "producer",
                    "saslPassword": "kafkaSaslSecretPass",
                },
            },
        )
        assert kafka_resp.status_code == 201

        # 3. Seed Runtime with proxyUrl credentials & tokenized cdpEndpoint
        rt_resp = tc.put(
            "/desktop/runtimes/rt_local_chrome",
            json={
                "proxyUrl": "http://puser:rtProxyPass888@proxy.internal:8080",
                "cdpEndpoint": "ws://cdp.internal:9222/devtools/browser/cdp_secret_session_uuid?token=cdp_query_tok_777",
            },
        )
        assert rt_resp.status_code == 200

        client = ProductHubClient(base_url="http://testserver", transport=_TestClientTransport(tc))
        mcp = create_mcp_server(client=client, export_dir=tmp_path / "data" / "exports")

        caps = await _call_tool(mcp, "list_capabilities")
        targets = await _call_tool(mcp, "list_output_targets")
        runtimes = await _call_tool(mcp, "list_runtimes")

        combined_dump = json.dumps({"caps": caps, "targets": targets, "runtimes": runtimes})
        for secret in secrets_to_never_leak:
            assert secret not in combined_dump, f"Plaintext secret leaked: {secret}"

        # Verify positive safe metadata is still present
        assert caps["ok"] is True
        assert all(v["status"] == "ok" for v in caps["sectionStatus"].values())
        assert "ctx.notify" not in caps["capabilities"]["net.notify"]["sdkMethod"]

        redis_prof = next(p for p in caps["capabilities"]["io.cache"]["profiles"] if p["name"] == "Redis Secret")
        assert redis_prof["config"]["connectionUrlConfigured"] is True
        assert redis_prof["config"]["connectionOrigin"] == "redis://redis.internal:6379"
        assert "connectionUrl" not in redis_prof["config"]
        assert redis_prof["maskedSecrets"]["password"] == "••••"

        ocr_prof = caps["capabilities"]["doc.ocr"]["profiles"][0]
        assert ocr_prof["config"]["endpointUrl"] == "https://ocr.internal:8866/predict"
        assert ocr_prof["config"]["headerCount"] == 2
        assert ocr_prof["config"]["hasStaticBody"] is True
        assert "staticBodyJson" not in ocr_prof["config"]
        assert "extraHeaders" not in ocr_prof["config"]
        assert ocr_prof["maskedSecrets"]["apiKey"] == "••••99"

        http_prof = caps["capabilities"]["net.http_request"]["profiles"][0]
        assert http_prof["config"]["baseUrl"] == "https://api.internal/v1"
        assert http_prof["config"]["headerCount"] == 1
        assert "defaultHeaders" not in http_prof["config"]

        # P1-6: Output targets must NOT emit fake enabled: false
        for ext in caps["outputTargets"]["externalTargets"]:
            assert "enabled" not in ext
        for ext in targets["externalTargets"]:
            assert "enabled" not in ext

        wh_target = next(t for t in targets["externalTargets"] if t["kind"] == "webhook")
        assert wh_target["config"]["urlConfigured"] is True
        assert wh_target["config"]["urlOrigin"] == "https://hooks.internal"
        assert wh_target["config"]["headerCount"] == 1
        assert "headers" not in wh_target["config"]
        assert "url" not in wh_target["config"]

        chrome_rt = next(r for r in runtimes["browserRuntimes"] if r["id"] == "rt_local_chrome")
        assert chrome_rt["proxyConfigured"] is True
        assert chrome_rt["proxyOrigin"] == "http://proxy.internal:8080"
        assert chrome_rt["cdpConfigured"] is True
        assert chrome_rt["cdpOrigin"] == "ws://cdp.internal:9222"
        assert "proxyUrl" not in chrome_rt
        assert "cdpEndpoint" not in chrome_rt


@pytest.mark.asyncio
async def test_p1_5_node_manager_clear_secrets_masked_placeholder_and_parent_package_enable(tmp_path: Path):
    nm = NodeManagerStore(tmp_path / "node-manager")

    # 1. Save an ai.llm profile with a 5-char short secret
    saved = nm.save_profile(
        "ai.llm",
        None,
        name="Short Secret LLM",
        values={"mode": "custom", "baseUrl": "https://llm.test/v1", "apiKey": "pw123", "model": "gpt-4o-mini"},
        is_default=True,
    )
    pid = saved["id"]
    assert saved["maskedSecrets"]["apiKey"] == "••••"

    # Saving a masked placeholder MUST NOT overwrite the real saved secret!
    nm.save_profile(
        "ai.llm",
        pid,
        name="Short Secret LLM",
        values={"mode": "custom", "baseUrl": "https://llm.test/v1", "apiKey": "••••", "model": "gpt-4o-mini"},
        is_default=True,
    )
    assert nm.resolve_profile("ai.llm", pid)["values"]["apiKey"] == "pw123"

    # 2. Clicking "清除已存密钥" then "测试连接" (clear_secrets=["apiKey"]) MUST fail missing apiKey instead of reusing old secret!
    test_res = await nm.test_profile(
        "ai.llm",
        {"mode": "custom", "baseUrl": "https://llm.test/v1", "apiKey": "", "model": "gpt-4o-mini"},
        profile_id=pid,
        clear_secrets=["apiKey"],
    )
    assert test_res["ok"] is False
    assert "apiKey" in str(test_res.get("error") or "")
    # Existing saved secret remains untouched until actually saved
    assert nm.resolve_profile("ai.llm", pid)["values"]["apiKey"] == "pw123"

    # 3. Parent package enable: builtin.storage_system starts disabled (defaultEnabled=False).
    # Saving & enabling node-level capability io.database MUST enable parent package too!
    assert nm.is_package_enabled("builtin.storage_system") is False
    nm.save_profile(
        "io.database",
        None,
        name="Local DB",
        values={"driver": "sqlite", "sqlitePath": "test_p1_5.db"},
        is_default=True,
        enable_after_save=True,
    )
    assert nm.is_package_enabled("builtin.storage_system") is True
    assert nm.is_node_enabled("io.database") is True
    avail = nm.node_availability("io.database")
    assert avail["status"] == "available"
    assert avail["enabled"] is True
    assert avail["usable"] is True


# ---------------------------------------------------------------------------
# P0-4: Forbid non-empty default on secret: true Code Flow inputs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_4_forbid_secret_input_plaintext_default(tmp_path: Path):
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    with TestClient(app) as tc:
        attach_csrf(tc)
        bad_wf = {
            "kind": "code_flow",
            "version": "1.0",
            "id": "wf_bad_secret_default",
            "name": "Bad Secret Default",
            "entryCode": "def run(ctx):\n    return {}\n",
            "inputs": [
                {"name": "apiToken", "type": "string", "secret": True, "default": "plaintext-leak"},
            ],
        }
        # REST POST /desktop/rules -> 422
        r_post = tc.post("/desktop/rules", json={"workflow": bad_wf, "runtimeId": "rt_none"})
        assert r_post.status_code == 422
        assert "Secret Profiles" in r_post.json()["detail"] or "凭据" in r_post.json()["detail"]

        # REST inline dry-run -> 422
        r_dry = tc.post("/desktop/code-flows/dry-run", json={"workflow": bad_wf})
        assert r_dry.status_code == 422

        # MCP create_code_flow -> fails with HTTP 422
        client = ProductHubClient(base_url="http://testserver", transport=_TestClientTransport(tc))
        mcp = create_mcp_server(client=client, export_dir=tmp_path / "data" / "exports")
        with pytest.raises(Exception):
            await _call_tool(mcp, "create_code_flow", {
                "name": "MCP Bad Secret Default",
                "entryCode": "def run(ctx):\n    return {}\n",
                "inputs": [{"name": "apiToken", "type": "string", "secret": True, "default": "leak"}],
            })

        # Empty string or None default on secret: true IS allowed
        good_wf = {
            **bad_wf,
            "id": "wf_good_secret_input",
            "inputs": [
                {"name": "apiToken", "type": "string", "secret": True, "default": ""},
                {"name": "otherSecret", "type": "string", "secret": True, "default": None},
            ],
        }
        r_ok = tc.post("/desktop/rules", json={"workflow": good_wf, "runtimeId": "rt_none"})
        assert r_ok.status_code == 200
        saved_inputs = r_ok.json()["workflow"]["inputs"]
        assert saved_inputs[0]["default"] is None


# ---------------------------------------------------------------------------
# P1-2: Prevent silent overwrite on "Create New" for Secrets & Shared Modules
# ---------------------------------------------------------------------------


def test_p1_2_secret_profile_create_only_409_and_shared_module_expected_version_0(tmp_path: Path):
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    with TestClient(app) as tc:
        attach_csrf(tc)
        # 1. Create secret profile -> 201
        r1 = tc.post(
            "/desktop/secrets",
            json={"name": "dup_secret", "description": "first", "fields": {"apiKey": "secret-val-1111"}},
        )
        assert r1.status_code == 201

        # 2. Duplicate POST /desktop/secrets (default createOnly=True) -> 409, does NOT merge or overwrite!
        r2 = tc.post(
            "/desktop/secrets",
            json={"name": "dup_secret", "description": "second", "fields": {"apiKey": "secret-val-2222"}},
        )
        assert r2.status_code == 409
        resolved = app.state.desktop_store.resolve_secret_profile("dup_secret")
        assert resolved["apiKey"] == "secret-val-1111"

        # 3. Shared module expectedVersion=0 blocks silent overwrite with 409
        m1 = tc.put(
            "/desktop/shared-modules/dup_mod",
            json={"code": "X = 1\n", "description": "v1", "expectedVersion": 0},
        )
        assert m1.status_code == 200
        m2 = tc.put(
            "/desktop/shared-modules/dup_mod",
            json={"code": "X = 2\n", "description": "v2", "expectedVersion": 0},
        )
        assert m2.status_code == 409


# ---------------------------------------------------------------------------
# P1-6, P1-8 & P2 MCP hardening tests
# ---------------------------------------------------------------------------


class _SelectiveFaultTransport(httpx.AsyncBaseTransport):
    """Wraps a real TestClient transport and injects 500 errors on configured paths."""

    def __init__(self, inner: httpx.AsyncBaseTransport, fail_paths: set[str], status: int = 500) -> None:
        self._inner = inner
        self._fail_paths = fail_paths
        self._status = status

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.path in self._fail_paths:
            return httpx.Response(
                status_code=self._status,
                json={"detail": f"Injected failure on {request.url.path}"},
                request=request,
            )
        return await self._inner.handle_async_request(request)


@pytest.mark.asyncio
async def test_p1_6_p1_8_and_p2_mcp_hardening(tmp_path: Path):
    data_dir = tmp_path / "data"
    exports_dir = data_dir / "exports"
    app = create_desktop_app(data_dir=data_dir, dist_dir=REPO_ROOT / "dist-web")
    with TestClient(app) as tc:
        attach_csrf(tc)
        base_transport = _TestClientTransport(tc)
        client = ProductHubClient(base_url="http://testserver", transport=base_transport)
        mcp = create_mcp_server(client=client, export_dir=exports_dir)

        # P1-6: Partial failure surfaces per-section errors; total failure raises
        partial_client = ProductHubClient(
            base_url="http://testserver",
            transport=_SelectiveFaultTransport(base_transport, {"/desktop/proxies", "/node-manager/packages"}),
        )
        partial_mcp = create_mcp_server(client=partial_client, export_dir=exports_dir)
        partial_caps = await _call_tool(partial_mcp, "list_capabilities")
        assert partial_caps["ok"] is False
        assert partial_caps["sectionStatus"]["proxies"]["status"] == "error"
        assert partial_caps["sectionStatus"]["capabilities"]["status"] == "error"
        assert partial_caps["sectionStatus"]["runtimes"]["status"] == "ok"
        assert "proxies" in partial_caps["errors"]
        assert "capabilities" in partial_caps["errors"]

        all_fail_paths = {
            "/desktop/runtimes",
            "/desktop/proxies",
            "/desktop/output-targets",
            "/desktop/secrets",
            "/desktop/shared-modules",
            "/node-manager/packages",
        }
        total_fail_mcp = create_mcp_server(
            client=ProductHubClient(
                base_url="http://testserver",
                transport=_SelectiveFaultTransport(base_transport, all_fail_paths),
            ),
            export_dir=exports_dir,
        )
        with pytest.raises(Exception, match="all sections failed"):
            await _call_tool(total_fail_mcp, "list_capabilities")

        # Seed two Code Flows (Flow A emits a record so export_data_records has real data)
        r_a = await _call_tool(mcp, "create_code_flow", {
            "name": "Flow A",
            "entryCode": (
                "def run(ctx):\n"
                "    ctx.emit('export_ds', [{'record_key': 'k1', 'v': 1}], business_key='record_key', mode='full')\n"
                "    return {'a': 1}\n"
            ),
        })
        r_b = await _call_tool(mcp, "create_code_flow", {
            "name": "Flow B",
            "entryCode": "def run(ctx):\n    return {'b': 2}\n",
        })
        await _call_tool(mcp, "run_workflow_task", {"ruleId": r_a["rule"]["id"]})
        await _call_tool(mcp, "run_workflow_task", {"ruleId": r_b["rule"]["id"]})

        # P2: list_tasks supports ruleId filter
        tasks_a = await _call_tool(mcp, "list_tasks", {"ruleId": r_a["rule"]["id"]})
        assert tasks_a["total"] == 1
        assert all(t["ruleId"] == r_a["rule"]["id"] for t in tasks_a["tasks"])

        # P1-8: export_data_records confinement (allow inside exports_dir, reject traversal & external absolute paths)
        ok_export = await _call_tool(mcp, "export_data_records", {"format": "json", "outputPath": "reports/out.json"})
        assert ok_export["ok"] is True
        expected_out = (exports_dir / "reports" / "out.json").resolve()
        assert Path(ok_export["outputPath"]) == expected_out
        assert expected_out.is_file()

        with pytest.raises(Exception, match="path traversal|confined exports"):
            await _call_tool(mcp, "export_data_records", {"format": "json", "outputPath": "../escape.json"})

        outside_abs = str((tmp_path / "outside.json").resolve())
        with pytest.raises(Exception, match="confined exports"):
            await _call_tool(mcp, "export_data_records", {"format": "json", "outputPath": outside_abs})
        assert not (tmp_path / "outside.json").exists()

        # P2: dry_run_code_flow rejects legacy graph rule IDs cleanly
        legacy_wf = {
            "version": "1.0",
            "id": "rule_legacy_graph",
            "name": "Legacy Graph",
            "nodes": [{"id": "n1", "slug": "step_1", "label": "Step 1", "type": "code.script", "config": {"code": "return 1"}}],
            "edges": [],
        }
        assert tc.post("/desktop/rules", json={"workflow": legacy_wf}).status_code == 200
        dry_legacy = await _call_tool(mcp, "dry_run_code_flow", {"ruleId": "rule_legacy_graph"})
        assert dry_legacy["ok"] is False
        assert dry_legacy["flowKind"] == "graph"
        assert "legacy graph" in dry_legacy["error"].lower()

        # P2: inspect_step & review_output map 404 to not-found, but surface real 500 errors
        not_found_step = await _call_tool(mcp, "inspect_step", {"runId": "run_missing_404", "nodeIdOrSlug": "fetch"})
        assert not_found_step["found"] is False

        not_found_rev = await _call_tool(mcp, "review_output", {
            "runId": "run_missing_404",
            "decision": "repair",
            "reason": "test",
        })
        assert not_found_rev["ok"] is False
        assert "not found" in not_found_rev["error"].lower()

        err500_mcp = create_mcp_server(
            client=ProductHubClient(
                base_url="http://testserver",
                transport=_SelectiveFaultTransport(base_transport, {"/desktop/tasks/run_boom_500"}, status=500),
            ),
            export_dir=exports_dir,
        )
        with pytest.raises(Exception, match="500|Injected failure"):
            await _call_tool(err500_mcp, "inspect_step", {"runId": "run_boom_500", "nodeIdOrSlug": "fetch"})
        with pytest.raises(Exception, match="500|Injected failure"):
            await _call_tool(err500_mcp, "review_output", {
                "runId": "run_boom_500",
                "decision": "accept",
                "reason": "test",
            })


def test_dbrow_normalizes_mysql_decimal_and_task_page_returns_int_stats(tmp_path: Path) -> None:
    """Regression: MySQL SUM() returns Decimal -> FastAPI JSON string, which broke Task Center stats."""
    from decimal import Decimal
    from backend.db_adapter import DBRow
    from backend.store import DesktopStore

    row = DBRow(
        ["total", "running", "completed", "totalRows", "avgMs"],
        [30, Decimal("0"), Decimal("28"), Decimal("365387"), Decimal("12.5")],
    )
    as_dict = dict(row)
    assert as_dict == {
        "total": 30,
        "running": 0,
        "completed": 28,
        "totalRows": 365387,
        "avgMs": 12.5,
    }
    assert type(as_dict["completed"]) is int
    assert type(as_dict["totalRows"]) is int
    assert type(as_dict["avgMs"]) is float

    store = DesktopStore(data_dir=tmp_path / "task_stats_int")
    page = store.task_page(page=1, page_size=10)
    for key in ("total", "running", "paused", "queued", "completed", "failed", "totalRows"):
        assert type(page["stats"][key]) is int

