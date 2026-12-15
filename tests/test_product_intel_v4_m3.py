"""Real SQLite sources and ledgers. All records, results and transports are fictional."""
from contextlib import closing
from dataclasses import replace
import json
import multiprocessing
import os
import signal
import sqlite3

import pytest

from backend.store import DesktopStore
from product_intel import v4_attempts as attempts
from product_intel import v4_jobs as jobs
from product_intel import v4_windows as windows
from product_intel.schemas import BatchRunDatasetRequest
from product_intel.store import ProductIntelStore, ProfileMaintenanceError
from product_intel.v4_checkpoint import prepare_block
from product_intel.v4_ledger import commit_v4_chunk
from product_intel.v4_m2_release import compile_m2_release
from test_product_intel_v4_m2_phase_a import _assert_a10_pass
from test_product_intel_v4_m2_phase_c import _setup_synth_env

DS = "ds_synth_a"
TS = "2026-02-01T00:00:00Z"


@pytest.fixture
def env(tmp_path):
    store, profile, compiled, lex = _setup_synth_env(tmp_path)
    pid = profile["id"]
    release = compile_m2_release(dict(releaseId="base", lexiconDir=str(lex)), profile=compiled)
    commit_v4_chunk(store, profile_id=pid, profile_version=compiled.profile_version,
                    items=[], m2_release=release, seed_declared_groups=True)
    binding = store.list_bindings(profile_id=pid, dataset_name=DS)[0]
    binding = store.update_binding(binding["id"], {"autoTrigger": True})
    scope = jobs.scope_for(pid, DS, binding=binding)
    config = jobs.extraction_config(compiled, models={"primary": "mock"}, request={}, images=False)
    source = DesktopStore(tmp_path / "source")
    yield store, source, scope, config, release
    store.close()


def populate(source, n):
    with closing(source._connect()) as conn, conn:
        conn.executemany("""INSERT INTO emitted_records
            (id,run_id,rule_id,rule_name,node_id,dataset_name,record_index,payload_json,deliveries_json,emitted_at)
            VALUES(?,'run','rule','name','node',?,0,?,'[]',?)""",
            [(f"i{i:04}", DS, json.dumps(dict(title="A", keep=int(i not in (2, 4)))), TS) for i in range(n)])


def change(source, rid, title, ts=TS):
    with closing(source._connect()) as conn, conn:
        conn.execute("UPDATE emitted_records SET payload_json=?, emitted_at=? WHERE id=?",
                     (json.dumps(dict(title=title, keep=1)), ts, rid))


def start(env, **kwargs):
    store, source, scope, config, _ = env
    ticket = windows.start_window(store, source, scope, config, **kwargs)
    return jobs.claim(store, ticket, config)


def block(env, run):
    store, source, *_ = env
    return prepare_block(store, run, windows.read_page(store, source, run), source=source)


def entries(cp, *, failed=(), value="A", category="甲", alias=None):
    items = []
    for p in cp.needed.values():
        surface = alias or value
        group = dict(attrCode="color", groupCode="fiction_" + value, scopeKey="", canonicalName=value,
                     normalizedAlias=surface, rawAlias=surface, valueType="coarse", status="active")
        result = dict(recordId=p.rid, sourceDataset=p.dataset, status="ok", category=category,
                      attributes={}, groups=dict(color=group), contentHash="same-text")
        if p.rid in failed:
            result.update(status="failed", groups={}, failedStep="text", errorType="timeout")
        items.append(dict(result=result, fieldTexts={"title": value}, images=[], inputDigest=p.input_digest))
    return items


def submit(store, release, cp, batch=None, **kwargs):
    return commit_v4_chunk(store, profile_id=cp.run.profile_id,
                           profile_version=cp.run.params["config"]["profileVersion"],
                           items=entries(cp) if batch is None else batch, m2_release=release, checkpoint=cp, **kwargs)


def finish_job(env, run):
    store, _, _, _, release = env
    while True:
        stats = submit(store, release, block(env, run))
        if stats["cursor"]["eof"]:
            return stats["cursor"]
        run = replace(run, cursor=stats["cursor"])


def audit(store, pid):
    """No writer helpers: recompute membership independently from observations and stored item IDs."""
    with closing(store._connect()) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        for table, column in (("pi_attr_groups", "a.group_id"), ("pi_attr_aliases", "o.alias_id")):
            assert not conn.execute(f"""WITH actual AS (
                SELECT {column} k,COUNT(DISTINCT o.item_key) n FROM pi_item_observations o
                JOIN pi_attr_aliases a ON o.alias_id=a.id WHERE o.profile_id=? GROUP BY {column})
                SELECT id FROM {table} LEFT JOIN actual ON id=k
                WHERE profile_id=? AND hit_count!=COALESCE(n,0)""", (pid, pid)).fetchall()
        groups = {tuple(r) for r in conn.execute("""SELECT item_key,group_id FROM pi_item_observations o
            JOIN pi_attr_aliases a ON o.alias_id=a.id""")}
        assert groups == {(r[0], g["groupId"]) for r in conn.execute("SELECT item_key,groups_json FROM pi_items")
                          for g in json.loads(r[1]).values()}
        assert not conn.execute("""SELECT attr_code,status,count(*) FROM pi_attr_groups GROUP BY attr_code,status
            EXCEPT SELECT attr_code,status,group_count FROM pi_v4_group_totals""").fetchall()
    _assert_a10_pass(store.db_path, pid)


def test_migration_legacy_cursor_and_rollback(env):
    store, _, scope, *_ = env
    cursor = dict(afterEmittedAt=TS, afterRecordId="i0000")
    old = store.create_job(profile_id=scope["profileId"], dataset_name=DS, resume_cursor=cursor)
    with closing(store._connect()) as conn:
        conn.execute("DROP INDEX idx_v4_active_jobs")
        for table in ("pi_v4_streams", "pi_v4_inbox"):
            conn.execute("DROP TABLE " + table)
        for name in ("v4_kind", "v4_run_token", "v4_next_job_id"):
            conn.execute("ALTER TABLE pi_jobs DROP COLUMN " + name)
        for name in ("v4_seen_digest", "v4_seen_revision", "v4_input_digest", "v4_row_version"):
            conn.execute("ALTER TABLE pi_items DROP COLUMN " + name)
        conn.commit()
        conn.set_authorizer(lambda op, table, *_: sqlite3.SQLITE_DENY
                            if op == sqlite3.SQLITE_CREATE_TABLE and table == "pi_v4_streams" else sqlite3.SQLITE_OK)
        with pytest.raises(sqlite3.DatabaseError), conn:
            store._migrate_schema_conn(conn)
        conn.set_authorizer(None)
        assert "v4_kind" not in store._table_columns(conn, "pi_jobs")
        assert not store._table_columns(conn, "pi_v4_inbox")
        for _ in range(2):
            with conn:
                store._migrate_schema_conn(conn)
        assert len(conn.execute("SELECT * FROM sqlite_master WHERE name LIKE 'trg_seq_%'").fetchall()) == 39
    assert store.get_job(old["id"]) == old


def test_source_bounds_offset_legacy_cursor_and_empty(env):
    store, source, scope, config, release = env
    empty = start(env)
    populate(source, 513)
    assert finish_job(env, empty)["scanned"] == 0
    with closing(source._connect()) as db, db:
        db.execute("UPDATE emitted_records SET record_index=1 WHERE id='i0000'")
    assert BatchRunDatasetRequest(profileId="p", datasetName=DS, afterRecordIndex=0).afterRecordIndex == 0
    query = source.query_emitted_records_cursor
    page = query(dataset_name=DS, after_emitted_at=TS, after_id="i0512")
    assert [r["id"] for r in page["records"]] == ["i0000"]
    assert not query(dataset_name=DS, after_emitted_at=TS)["records"]
    with pytest.raises(ValueError):
        query(dataset_name=DS, after_emitted_at=TS, after_id="gone")
    run = start(env, offset=1)
    assert run.cursor["after"] == [TS, 0, "i0001"]
    assert run.params["high"] == [TS, 1, "i0000"]
    change(source, "i0000", "later", "2030")
    assert len(windows.read_page(store, source, run)) == 256
    result = finish_job(env, run)
    assert result["scanned"] == result["succeeded"] == 511
    assert result["after"] == [TS, 0, "i0512"]
    assert finish_job(env, start(env, offset=999))["scanned"] == 0
    assert windows.watermarks(store, scope)["after"] is None
    audit(store, scope["profileId"])


def test_limit_filter_pause_resume_and_replay(env):
    store, source, scope, config, release = env
    populate(source, 513)
    assert finish_job(env, start(env, limit=4))["processed"] == 4
    run = start(env, limit=37, record_filter=[dict(field="keep", op="in", values=[1]),
                                              dict(field="title", op="ne", values=["X"])])
    cp = block(env, run)
    batch = entries(cp, failed=["i0010"])
    cursor = submit(store, release, cp, batch)["cursor"]
    assert [cursor[k] for k in ("scanned", "processed", "succeeded", "failed", "cacheHits", "remaining")] == [
        32, 30, 29, 1, 3, 7]
    assert cursor["after"] == [TS, 0, "i0031"]
    assert submit(store, release, cp, batch)["replayed"]
    attempts.stop(store, run, "503")
    next_id = jobs.resume(store, run.job_id, config)
    assert jobs.resume(store, run.job_id, config) == next_id
    new = jobs.claim(store, next_id, config)
    result = finish_job(env, new)
    assert result["processed"] == 37 and result["after"][-1] == "i0038" and not result["remaining"]
    assert store.get_job(next_id)["processed"] == 7
    assert windows.watermarks(store, scope)["after"] is None
    with pytest.raises(jobs.Conflict):
        submit(store, release, replace(cp, run=replace(run, token="obsolete")))
    audit(store, scope["profileId"])


def test_scan_rounds_debt_and_lost_notification(env):
    store, source, scope, config, release = env
    populate(source, 513)
    baseline = start(env, baseline=True)
    assert windows.watermarks(store, scope)["baselinePending"] == baseline.job_id
    finish_job(env, baseline)
    assert windows.start_window(store, source, scope, config, kind="catchup") is None
    first = start(env, kind="scan")
    cursor = submit(store, release, block(env, first))["cursor"]
    assert cursor["after"] == "i0031" and not cursor["differences"]
    attempts.stop(store, first, "interrupt", orphan=True)
    change(source, "i0002", "B", "2000")
    change(source, "i0004", "same K")
    with closing(source._connect()) as conn, conn:
        for rid in ("a0000", "z9999"):
            conn.execute("""INSERT INTO emitted_records
                (id,run_id,rule_id,rule_name,node_id,dataset_name,record_index,payload_json,deliveries_json,emitted_at)
                VALUES(?,'run','rule','name','node',?,0,'{}','[]','2000')""", (rid, DS))
    new = jobs.claim(store, jobs.resume(store, first.job_id, config), config)
    assert new.params["high"] == "i0512" and new.cursor == cursor
    assert finish_job(env, new)["scanned"] == 513
    one = windows.watermarks(store, scope)
    assert one["scanned"] == one["processed"] and one["unknown"][0] == first.params["started"]
    assert windows.start_window(store, source, scope, config, kind="scan") is None
    second = start(env, kind="scan", force=True)
    assert second.cursor["after"] is None and second.params["high"] == "z9999"
    assert finish_job(env, second)["differences"] == 4
    closing_time = jobs.utc_now_iso()
    two = windows.freeze_watermarks(store, scope, closing_time)
    assert two["processed"] == one["processed"] and two["scanned"]["rootJobId"] == second.job_id
    assert len(two["debts"]) == 4
    next_job = jobs.admit_next(store, scope["profileId"], config)
    retry = jobs.claim(store, next_job, config)
    cp = block(env, retry)
    submit(store, release, cp, entries(cp, failed=[cp.positions[0].rid]))
    assert windows.watermarks(store, scope)["processed"] == one["processed"]
    third = start(env, kind="scan", force=True)
    finish_job(env, third)
    while ticket := jobs.admit_next(store, scope["profileId"], config):
        finish_job(env, jobs.claim(store, ticket, config))
    done = windows.watermarks(store, scope)
    assert not done["debts"] and done["processed"]["rootJobId"] == third.job_id
    assert two["unknown"] == [second.params["started"], closing_time]
    assert windows.freeze_watermarks(store, scope, closing_time) == two
    audit(store, scope["profileId"])


def test_inbox_lock_and_cancel(env):
    store, source, scope, config, release = env
    populate(source, 260)
    run = start(env, kind="catchup")
    cp = block(env, run)
    receipt = register(store, run)
    with jobs.write(store) as db:
        db.execute("UPDATE pi_profiles SET maintenance_job_id='review'")
        seq = db.execute("SELECT change_seq FROM pi_profile_state_seq").fetchone()[0]
    ticket = jobs.receive(store, scope, [f"i{i:04}" for i in range(260)])
    with pytest.raises(ProfileMaintenanceError):
        jobs.admit_next(store, scope["profileId"], config)
    with pytest.raises(ProfileMaintenanceError):
        submit(store, release, cp)
    assert attempts.stop(store, run, "exit", orphan=True) == "waitingMaintenance"
    assert attempts.finish(store, run, receipt, status="ok")["status"] == "unknown"
    with jobs.write(store) as db:
        assert db.execute("SELECT change_seq FROM pi_profile_state_seq").fetchone()[0] == seq
        assert db.execute("SELECT count(*) FROM pi_v4_inbox WHERE kind='queued'").fetchone()[0] == 2
        db.execute("UPDATE pi_profiles SET maintenance_job_id=NULL")
    assert attempts.stop(store, run, "exit", orphan=True) == "paused"
    assert jobs.admit_next(store, scope["profileId"], config) == ticket
    run = jobs.claim(store, ticket, config)
    cp = block(env, run)
    jobs.request_cancel(store, ticket)
    with pytest.raises(jobs.Conflict):
        submit(store, release, cp)
    assert attempts.stop(store, run, "cancel") == "cancelled"
    result = finish_job(env, jobs.claim(store, jobs.resume(store, ticket, config), config))
    assert result["processed"] == 260
    assert windows.watermarks(store, scope)["after"] is None


def register(store, run, ordinal=0):
    return attempts.register(store, run, position=0, step="text", ordinal=ordinal, item_key=DS + ":i0000",
                             revision=None, input_digest="input", role="9B", request_digest="request")


def test_terminal_retry_preserves_failure_and_survives_second_block_pause(env):
    store, source, scope, config, release = env
    populate(source, 33)
    original = start(env)
    cp = block(env, original)
    first = cp.positions[0]
    call = dict(step="text_extract", ordinal=1, item_key=first.key, record_id=first.rid,
                revision=None, input_digest=first.input_digest, role="9B", request_digest="unchanged")
    receipt = attempts.register(store, original, position=first.after, **call)
    attempts.finish(store, original, receipt, status="failed", http_status=200, error_type="truncation")
    submit(store, release, cp, entries(cp, failed=[first.rid]))
    finish_job(env, jobs.read_run(store, original.job_id))
    ref = "/".join(receipt)
    retry = dict(round=1, references={jobs.digest([1, first.key, "text_extract", 1]): ref})
    with jobs.write(store) as conn:
        jobs.enqueue(conn, scope, [f"i{i:04}" for i in range(33)], automatic=True, retry=retry)
    jid = jobs.admit_next(store, scope["profileId"], config)
    run = jobs.claim(store, jid, config)
    cp = block(env, run)
    retry_receipt = attempts.register(store, run, position=1, **call)
    assert attempts.finish(store, run, retry_receipt, status="ok")["redoOf"] == ref
    submit(store, release, cp)
    run = jobs.read_run(store, jid)
    assert not run.params["redo"] and run.params["retry"] == retry
    assert attempts.stop(store, run, "pause") == "paused"
    successor = jobs.resume(store, jid, config)
    finish_job(env, jobs.claim(store, successor, config))
    assert store.get_job(original.job_id)["jobParams"]["attempts"][ref]["status"] == "failed"
    assert not windows.watermarks(store, scope)["debts"]

# The child never acknowledges the injected point. The parent kills it there,
# waits for the kernel to release its locks and reopens the on-disk database.
def barrier(pipe, point):
    pipe.send(point)
    pipe.recv()


def reopen_block(store, run):
    source = DesktopStore(store.data_dir.parent / "source")
    release = compile_m2_release(dict(releaseId="base", lexiconDir=str(store.data_dir.parent / "synth_lex")))
    return release, block((store, source), run)


def crash_writer(path, pipe, run, point, failed=()):
    store = ProductIntelStore(path)
    release, cp = reopen_block(store, run)
    writer = store.get_v4_writer_conn()

    def trace(sql):
        sql = " ".join(sql.split()).upper()
        if point == "observations" and sql.startswith("UPDATE PI_ATTR_ALIASES SET HIT_COUNT"):
            barrier(pipe, point)
        if point == "counts" and sql.startswith("INSERT INTO PI_ITEMS"):
            barrier(pipe, point)
        if point == "handoff" and sql.startswith("UPDATE PI_JOBS SET PROCESSED"):
            barrier(pipe, point)
        if point == "before" and sql == "BEGIN IMMEDIATE":
            barrier(pipe, point)

    writer.set_trace_callback(trace)
    if point == "ack":
        store.record_v4_chunk_committed = lambda: barrier(pipe, point)
    hook = (lambda conn: barrier(pipe, point)) if point == "job" else None
    submit(store, release, cp, entries(cp, failed=failed), inject_error_hook=hook)


def kill_at(proc, pipe, point):
    try:
        assert pipe.poll(15) and pipe.recv() == point
        os.kill(proc.pid, signal.SIGKILL)
        proc.join(15)
        assert proc.exitcode == -signal.SIGKILL
    finally:
        if proc.is_alive():
            proc.kill()
            proc.join()
        pipe.close()


def spawn(fn, store, *args):
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    proc = ctx.Process(target=fn, args=(store.data_dir, child, *args))
    proc.start()
    child.close()
    return proc, parent


@pytest.mark.parametrize("mode,point", [
    (mode, point) for mode in ("catchup", "filtered", "empty", "scan", "cache", "limit")
    for point in ("before", "job", "ack")
] + [("catchup", "observations"), ("catchup", "counts"), ("scan", "handoff")])
def test_checkpoint_sigkill(env, mode, point):
    store, source, scope, config, release = env
    populate(source, 0 if mode == "empty" else 513)
    opts = {}
    if mode == "cache":
        finish_job(env, start(env, limit=32))
    if mode == "filtered":
        opts.update(record_filter=[dict(field="title", op="not_in", values=["A"])])
    if mode == "limit":
        opts.update(limit=37, offset=3)
    if mode in ("catchup", "scan"):
        opts.update(kind=mode)
    run = start(env, **opts)
    if mode == "limit":
        first = block(env, run)
        run = replace(run, cursor=submit(store, release, first, entries(first, failed=["i0007"]))["cursor"])
    cp = block(env, run)
    proc, pipe = spawn(crash_writer, store, run, point)
    kill_at(proc, pipe, point)
    with closing(ProductIntelStore(store.data_dir)) as fresh:
        job = fresh.get_job(run.job_id)
        assert job["resumeCursor"]["block"] == run.cursor["block"] + int(point == "ack")
        if point == "ack":
            assert submit(fresh, release, cp)["replayed"]
        else:
            assert job["resumeCursor"] == run.cursor
        with closing(fresh._connect()) as db:
            assert db.execute("SELECT COUNT(*) FROM pi_v4_inbox WHERE kind='queued'").fetchone()[0] == int(
                mode == "scan" and point == "ack")
            expected = 32 if mode == "cache" else run.cursor["processed"]
            if mode in ("limit", "catchup") and point == "ack":
                expected += len(cp.positions)
            assert db.execute("SELECT COUNT(*) FROM pi_items").fetchone()[0] == expected
        if job["status"] == "running":
            attempts.stop(fresh, run, "exit", orphan=True)
            next_id = jobs.resume(fresh, run.job_id, config)
            resumed = jobs.claim(fresh, next_id, config)
            done = finish_job((fresh, *env[1:]), resumed)
        else:
            done = job["resumeCursor"]
        assert done["scanned"] == {"limit": 37, "empty": 0}.get(mode, 513)
        if mode == "scan":
            assert done["differences"] == 513 and done["handoffs"] == 17
            assert len(windows.watermarks(fresh, scope)["debts"]) == 513
        elif mode == "filtered":
            assert done["skipped"] == 513 and not done["processed"]
        elif mode == "limit":
            assert done["failed"] == 1 and done["remaining"] == 0
        elif mode == "cache":
            assert done["cacheHits"] == 32
        audit(fresh, scope["profileId"])


def transport_child(path, pipe, run, point):
    store = ProductIntelStore(path)
    if point == "before":
        barrier(pipe, point)
    receipt = register(store, run)
    if point == "registered":
        barrier(pipe, point)
    # Pipe is the isolated transport; its peer owns the actual response.
    pipe.send("sent")
    status = pipe.recv()
    if point == "received":
        barrier(pipe, point)
    if point == "result":
        store.get_v4_writer_conn().set_trace_callback(
            lambda sql: barrier(pipe, point) if sql == "COMMIT" else None)
    attempts.finish(store, run, receipt, status="ok" if status == 200 else "failed", http_status=status)
    barrier(pipe, "persisted")


@pytest.mark.parametrize("status", [200, 503])
@pytest.mark.parametrize("point", ["before", "registered", "sent", "received", "result", "persisted"])
def test_request_sigkill(env, point, status):
    store, source, scope, config, release = env
    populate(source, 1)
    run = start(env, limit=37)
    proc, pipe = spawn(transport_child, store, run, point)
    if point in ("received", "result", "persisted"):
        assert pipe.poll(15) and pipe.recv() == "sent"
        pipe.send(status)
    kill_at(proc, pipe, point)
    with closing(ProductIntelStore(store.data_dir)) as fresh:
        assert jobs.active_jobs(fresh)[0]["id"] == run.job_id
        recovered = jobs.read_run(fresh, run.job_id)
        for _ in range(2):
            assert attempts.stop(fresh, recovered, "exit", orphan=True) == "paused"
        job = fresh.get_job(run.job_id)
        assert job["resumeCursor"]["remaining"] == 37 and job["processed"] == 0
        archived = job["jobParams"].get("attempts", {})
        if point == "before":
            assert archived == {}
        else:
            original, = archived.values()
            expected = ("failed" if status == 503 else "ok") if point == "persisted" else "unknown"
            assert original["status"] == expected
        redo = jobs.claim(fresh, jobs.resume(fresh, run.job_id, config), config)
        receipt = register(fresh, redo)
        call = attempts.finish(fresh, redo, receipt, status="ok", http_status=200)
        if archived:
            assert call["redoOf"] == next(iter(archived))
        assert attempts.finish(fresh, redo, receipt, status="failed") == call
        assert finish_job((fresh, *env[1:]), redo)["succeeded"] == 1
        assert fresh.get_job(run.job_id) == dict(job, nextJobId=redo.job_id)
        audit(fresh, scope["profileId"])


def race_writer(path, pipe, run, args):
    with closing(ProductIntelStore(path)) as store:
        release, cp = reopen_block(store, run)
        batch = entries(cp, **args)
        barrier(pipe, "ready")
        try:
            pipe.send(submit(store, release, cp, batch)["outcomes"])
        except jobs.Conflict:
            pipe.send("conflict")


def release_child(proc, pipe, expected):
    pipe.send("continue")
    assert pipe.poll(10) and pipe.recv() == expected
    proc.join(10)
    assert proc.exitcode == 0
    pipe.close()


def test_cross_process_revision_and_a10(env):
    store, source, scope, config, release = env
    populate(source, 1)

    def writer(value, **args):
        cp = block(env, start(env, bypass_cache=True))
        child, pipe = spawn(race_writer, store, cp.run, dict(value=value, **args))
        assert pipe.poll(10) and pipe.recv() == "ready"
        return child, pipe, cp

    def accept(value, **args):
        proc, pipe, _ = writer(value, **args)
        release_child(proc, pipe, ["failed" if args.get("failed") else "ok"])
        audit(store, scope["profileId"])

    def item():
        with closing(store._connect()) as db:
            return dict(db.execute("SELECT * FROM pi_items").fetchone())

    # Both runners observe absence; just one can materialize the first item.
    proc, pipe, cp = writer("A")
    accept("A")
    release_child(proc, pipe, "conflict")
    assert item()["v4_row_version"] == 1
    attempts.stop(store, cp.run, "conflict", retry_block=True)
    assert finish_job(env, cp.run)["succeeded"] == 1
    proc, pipe, _ = writer("A")
    change(source, "i0000", "B")
    accept("B", category="乙")
    assert item()["routed_category"] == "乙"
    change(source, "i0000", "A")
    accept("A")
    release_child(proc, pipe, "conflict")  # digest returned to A; local version did not
    assert item()["v4_row_version"] == 4

    proc, pipe, _ = writer("A")
    change(source, "i0000", "B")
    accept("B", failed=["i0000"])
    failed = item()
    assert failed["last_attempt_status"] == "failed" and failed["routed_category"] == "甲"
    assert failed["v4_input_digest"] != failed["v4_seen_digest"]
    release_child(proc, pipe, "conflict")
    assert item() == failed
    accept("B", category="乙")
    change(source, "i0000", "B2")
    old = item()
    accept("B", category="乙", alias="B2")
    assert json.loads(item()["groups_json"])["color"]["groupId"] == json.loads(old["groups_json"])["color"]["groupId"]
    with closing(store._connect()) as db:
        assert dict(db.execute("SELECT normalized_alias,hit_count FROM pi_attr_aliases WHERE attr_code='color'")) == {
            "B": 0, "B2": 1}
    before = item()
    for _ in range(2):
        ticket = jobs.receive(store, scope, ["i0000", "i0000"])
        assert jobs.admit_next(store, scope["profileId"], config) == ticket
        assert finish_job(env, jobs.claim(store, ticket, config))["cacheHits"] == 2
    assert item() == before
    audit(store, scope["profileId"])


def test_source_commit_gap_and_reconciliation(env, monkeypatch):
    store, source, scope, config, release = env
    populate(source, 1)
    cp = block(env, start(env, kind="catchup"))
    read = source.read_emitted_ids

    def race(ids):
        old = read(ids)
        change(source, "i0000", "B")
        return old

    monkeypatch.setattr(source, "read_emitted_ids", race)
    submit(store, release, cp)
    monkeypatch.setattr(source, "read_emitted_ids", read)
    assert finish_job(env, start(env, kind="scan"))["differences"] == 1
    job = jobs.admit_next(store, scope["profileId"], config)
    cp = block(env, jobs.claim(store, job, config))
    submit(store, release, cp, entries(cp, value="B"))
    assert finish_job(env, start(env, kind="scan", force=True))["differences"] == 0
    assert not windows.watermarks(store, scope)["debts"]
    audit(store, scope["profileId"])

def test_trusted_revision_failure_and_supersession(env):
    store, _, scope, config, release = env
    config = dict(config, revisionType="integer")

    def prepare(version, title):
        records = [dict(id="i0000", sourceRevision=version, payload={"title": title})]
        ticket = jobs.freeze_manifest(store, scope, records, config)
        return prepare_block(store, jobs.claim(store, ticket, config), records)

    submit(store, release, prepare(9, "A"))
    cp = prepare(10, "B")
    submit(store, release, cp, entries(cp, failed=["i0000"]))
    stats = submit(store, release, prepare(9, "A"))
    assert stats["outcomes"] == ["superseded"] and stats["cursor"]["skipped"] == 1
    with closing(store._connect()) as db:
        row = db.execute("SELECT * FROM pi_items").fetchone()
        assert row["source_revision"] == "9" and row["v4_seen_revision"] == "10"
        assert row["last_attempt_status"] == "failed" and row["v4_row_version"] == 2
    with pytest.raises(jobs.Conflict):
        prepare(10, "ambiguous")
    with pytest.raises(jobs.Conflict):
        prepare("11", "incomparable")
    cp = prepare(10, "B")
    submit(store, release, cp, entries(cp, value="B"))
    assert submit(store, release, prepare(10, "B"))["outcomes"] == ["cached"]
    audit(store, scope["profileId"])


def test_manifest_identity_limit_and_config_guards(env):
    store, source, scope, config, release = env
    records = [dict(id=f"m{i}", payload={"b": "B", "a": "A"}) for i in range(257)]
    ticket = jobs.freeze_manifest(store, scope, records, config)
    with pytest.raises(jobs.Conflict):
        jobs.claim(store, ticket, dict(config, images=True))
    run = jobs.claim(store, ticket, config)
    page = windows.read_page(store, source, run)
    assert len(page) == 256 and list(page[0]["payload"]) == ["b", "a"]
    cp = block(env, run)
    with pytest.raises(ValueError):
        submit(store, release, replace(cp, positions=cp.positions + cp.positions[:1]))
    with pytest.raises(jobs.Conflict):
        submit(store, release, cp, entries(cp)[:-1])
    with pytest.raises(jobs.Conflict):
        submit(store, replace(release, release_digest="stale"), cp)
    with pytest.raises(ValueError):
        store.update_job(run.job_id, status="completed")
    assert store.get_job(ticket)["processed"] == 0
    assert finish_job(env, run)["processed"] == 257
    with pytest.raises(jobs.Conflict):
        prepare_block(store, run, [dict(text="no content key")])
    with pytest.raises(jobs.Conflict):
        prepare_block(store, run, [dict(id="x", text="A"), dict(id="x", text="B")])
    with pytest.raises(jobs.Conflict):
        prepare_block(store, run, [dict(id="m0", payload={"a": "A", "b": "B"})])


def test_moved_position_handoff_and_conflict_rollback(env):
    store, source, scope, config, release = env
    populate(source, 3)
    run = start(env, kind="catchup")
    cp = block(env, run)
    change(source, "i0000", "B")
    with pytest.raises(jobs.Conflict):
        submit(store, release, cp)
    assert store.get_job(run.job_id)["resumeCursor"] == run.cursor
    change(source, "i0000", "B", "2030")
    result = submit(store, release, cp)
    assert result["outcomes"] == ["moved", "ok", "ok"]
    assert result["cursor"]["after"] == [TS, 0, "i0002"]
    ticket = jobs.admit_next(store, scope["profileId"], config)
    run = jobs.claim(store, ticket, config)
    cp = block(env, run)
    assert cp.positions[0].rid == "i0000"
    submit(store, release, cp, entries(cp, value="B"))
    assert not windows.watermarks(store, scope)["debts"]
    assert finish_job(env, start(env, kind="catchup"))["cacheHits"] == 1
    audit(store, scope["profileId"])


def test_receipts_pause_cancel_and_atomic_segment(env):
    store, source, scope, config, release = env
    populate(source, 33)
    run = start(env, kind="catchup")
    cp = block(env, run)
    r1, r2 = register(store, run), register(store, run, 1)
    assert attempts.finish(store, run, r1, status="failed", http_status=503)["status"] == "failed"
    with pytest.raises(jobs.Conflict):
        register(store, run, 2)
    with pytest.raises(jobs.Conflict):
        submit(store, release, cp)
    assert attempts.stop(store, run, "endpoint") == "draining"
    attempts.finish(store, run, r2, status="ok")
    assert attempts.stop(store, run, "endpoint") == "paused"
    old = store.get_job(run.job_id)
    assert old["processed"] == old["failed"] == 0
    assert old["jobParams"]["attempts"]["/".join(r1)]["httpStatus"] == 503
    run = jobs.claim(store, jobs.resume(store, run.job_id, config), config)
    cp = block(env, run)
    for n in range(256):
        receipt = register(store, run, n)
        attempts.finish(store, run, receipt, status="failed", http_status=400)
    result = submit(store, release, cp, entries(cp, failed=["i0000"]))
    assert store.get_job(run.job_id)["jobParams"]["failures"] == 256
    assert jobs.resume(store, run.job_id, config) == result["nextJobId"]
    following = jobs.claim(store, result["nextJobId"], config)
    assert following.cursor["failed"] == 1 and following.params["failures"] == 0
    assert finish_job(env, following)["processed"] == 33
    audit(store, scope["profileId"])


def resume_child(path, pipe, job_id, config):
    with closing(ProductIntelStore(path)) as store:
        barrier(pipe, "ready")
        pipe.send(jobs.resume(store, job_id, config))


def test_concurrent_resume(env):
    store, source, scope, config, _ = env
    populate(source, 3)
    run = start(env, kind="scan")
    attempts.stop(store, run, "interrupt")
    children = [spawn(resume_child, store, run.job_id, config) for _ in range(2)]
    for proc, pipe in children:
        assert pipe.poll(10) and pipe.recv() == "ready"
    for proc, pipe in children:
        pipe.send("go")
    results = set()
    for proc, pipe in children:
        assert pipe.poll(10)
        results.add(pipe.recv())
        proc.join(10)
        assert proc.exitcode == 0
        pipe.close()
    assert results == {store.get_job(run.job_id)["nextJobId"]}
    assert windows.watermarks(store, scope)["scan"]["jobId"] in results
    assert finish_job(env, jobs.claim(store, results.pop(), config))["scanned"] == 3

def test_maintenance_reprojection_preserves_last_failure(env):
    store, source, scope, config, release = env
    populate(source, 1)
    finish_job(env, start(env))
    change(source, "i0000", "B")
    cp = block(env, start(env))
    submit(store, release, cp, entries(cp, failed=["i0000"]))
    with jobs.write(store) as conn:
        before = dict(conn.execute("SELECT * FROM pi_items").fetchone())
        conn.execute("UPDATE pi_profiles SET maintenance_job_id='owner'")
    batch = entries(cp, alias="A2")
    kwargs = dict(profile_id=scope["profileId"], profile_version=config["profileVersion"],
                  items=batch, m2_release=release, allow_maintenance_job_id="owner")
    commit_v4_chunk(store, **kwargs)
    with jobs.write(store) as conn:
        after = dict(conn.execute("SELECT * FROM pi_items").fetchone())
        for key in ("v4_seen_digest", "v4_seen_revision", "v4_input_digest", "source_revision",
                    "last_attempt_status", "last_attempt_at", "last_attempt_error"):
            assert before[key] == after[key]
        assert after["v4_row_version"] == before["v4_row_version"] + 1
        conn.execute("UPDATE pi_profiles SET maintenance_job_id=NULL")
    with pytest.raises(jobs.Conflict):
        commit_v4_chunk(store, **kwargs)
    audit(store, scope["profileId"])


def test_empty_scan_duplicate_round_and_ordered_images(env):
    store, source, scope, config, release = env
    assert windows.watermarks(store, scope)["unknown"][0] is None
    assert finish_job(env, start(env, kind="scan"))["scanned"] == 0
    empty = windows.watermarks(store, scope)
    assert empty["processed"] == empty["scanned"] and empty["scanned"]["high"] is None
    populate(source, 1)
    first = finish_job(env, start(env, kind="scan", force=True))
    second = finish_job(env, start(env, kind="scan", force=True))
    assert first["handoffs"] == 1 and second["handoffs"] == 0
    assert windows.watermarks(store, scope)["debts"][0]["refs"] == 2
    ticket = jobs.admit_next(store, scope["profileId"], config)
    finish_job(env, jobs.claim(store, ticket, config))
    assert windows.watermarks(store, scope)["processed"]["high"] == "i0000"
    config = dict(config, images=True)
    records = [dict(id="images", images=["url1", "url2"], expectedImageSha256ByIndex={"0": "sha"})]
    for expected in ("ok", "cached"):
        ticket = jobs.freeze_manifest(store, scope, records, config)
        run = jobs.claim(store, ticket, config)
        result = submit(store, release, block(env, run))
        assert result["committedItems"] == int(expected == "ok") and result["outcomes"] == [expected]


def test_image_baseline_scan_and_incremental_intake(env):
    store, source, scope, config, release = env
    config["images"] = True
    populate(source, 5)
    urls = ["https://fixture.invalid/a", "https://fixture.invalid/b"]
    with closing(source._connect()) as db, db:
        db.execute("UPDATE emitted_records SET payload_json=?,cache_refs_json=?",
                   (json.dumps(dict(title="A", image_url=urls)), '[{"key":"a"}]'))
    assert finish_job(env, start(env, baseline=True))["succeeded"] == 5
    assert finish_job(env, start(env, kind="scan"))["differences"] == 0
    jobs.receive(store, scope, ["i0000"])
    jid = jobs.admit_next(store, scope["profileId"], config)
    assert finish_job(env, jobs.claim(store, jid, config))["cacheHits"] == 1
    with closing(source._connect()) as db, db:
        db.execute("UPDATE emitted_records SET cache_refs_json=? WHERE id='i0001'", ('[{"key":"b"}]',))
        db.execute("UPDATE emitted_records SET payload_json=? WHERE id='i0002'",
                   (json.dumps(dict(title="A", image_url=urls[::-1])),))
        db.execute("UPDATE emitted_records SET payload_json=? WHERE id='i0003'",
                   (json.dumps(dict(title="A", image_url=[urls[0], "https://fixture.invalid/c"])),))
        db.execute("UPDATE emitted_records SET payload_json=? WHERE id='i0004'",
                   (json.dumps(dict(title="B", image_url=urls)),))
        db.execute("""INSERT INTO emitted_records
            (id,run_id,rule_id,rule_name,node_id,dataset_name,record_index,payload_json,deliveries_json,emitted_at)
            VALUES('insert','run','rule','name','node',?,0,'{}','[]','2000')""", (DS,))
    scan = finish_job(env, start(env, kind="scan", force=True))
    assert scan["differences"] == 5 and scan["handoffs"] == 1
    jid = jobs.admit_next(store, scope["profileId"], config)
    cp = block(env, jobs.claim(store, jid, config))
    assert {p.rid for p in cp.needed.values()} == {"i0001", "i0002", "i0003", "i0004", "insert"}
    with closing(source._connect()) as db, db:
        db.execute("UPDATE emitted_records SET cache_refs_json='[]' WHERE id='i0001'")
    with pytest.raises(jobs.Conflict, match="Source changed"):
        submit(store, release, cp)
    finish_job(env, cp.run)
    assert finish_job(env, start(env, kind="scan", force=True))["differences"] == 0
    audit(store, scope["profileId"])


@pytest.mark.parametrize("point", ["job", "ack"])
def test_manual_after_two_redos_sigkill_and_new_input(env, point):
    store, source, scope, config, release = env
    pid, rid = scope["profileId"], "i0000"
    populate(source, 1)
    finish_job(env, start(env, baseline=True))
    change(source, rid, "B")
    for count in range(1, 4):
        scan = finish_job(env, start(env, kind="scan", force=True))
        assert scan["differences"] == scan["handoffs"] == 1
        jid = jobs.admit_next(store, pid, config)
        run = jobs.claim(store, jid, config)
        cp = block(env, run)
        if count == 3:
            proc, pipe = spawn(crash_writer, store, run, point, [rid])
            kill_at(proc, pipe, point)
            if point == "job":
                assert not attempts.manual_review(store, pid)
                attempts.stop(store, run, "exit", orphan=True)
                run = jobs.claim(store, jobs.resume(store, jid, config), config)
                cp = block(env, run)
        batch = entries(cp, failed=[rid])
        result = submit(store, release, cp, batch)
        assert result["cursor"]["failed"] == 1 and result["outcomes"] == ["failed"]
        assert submit(store, release, cp, batch)["replayed"]
        with closing(store._connect()) as db:
            state, = db.execute("SELECT payload_json FROM pi_v4_inbox WHERE kind IN ('retry_state','manual')")
            assert json.loads(state[0])["failureCount"] == count
        audit(store, pid)

    with closing(ProductIntelStore(store.data_dir)) as fresh:
        manual, = attempts.manual_review(fresh, pid)
        assert manual["inputDigest"] == cp.positions[0].input_digest
        assert manual["failureCount"] == 3 and "timeout" in manual["lastError"]
        assert manual["recordId"] == rid
    for _ in range(3):
        scan = finish_job(env, start(env, kind="scan", force=True))
        assert scan["manual"] == 1 and scan["differences"] == scan["handoffs"] == 0
        assert jobs.admit_next(store, pid, config) is None
    jobs.receive(store, scope, [rid])
    callback = jobs.claim(store, jobs.admit_next(store, pid, config), config)
    assert finish_job(env, callback)["outcomes"] == ["manual"]
    marks = windows.watermarks(store, scope)
    assert marks["manual"] == [manual] and marks["debts"] and not marks["processed"]
    with closing(store._connect()) as db:
        row = db.execute("SELECT * FROM pi_items").fetchone()
        assert row["v4_row_version"] == 4 and row["last_attempt_status"] == "failed"
        assert row["status"] == "completed" and json.loads(row["groups_json"])
    # Older stores have only the failed item, its archived calls and unresolved debts.
    with jobs.write(store) as db:
        db.execute("DELETE FROM pi_v4_inbox WHERE kind='manual'")
    legacy_scan = finish_job(env, start(env, kind="scan", force=True))
    assert legacy_scan["manual"] == 1 and not legacy_scan["handoffs"]
    restored, = attempts.manual_review(store, pid)
    assert restored["failureCount"] == 3 and restored["inputDigest"] == manual["inputDigest"]
    change(source, rid, "C")
    assert finish_job(env, start(env, kind="scan", force=True))["differences"] == 1
    assert not attempts.manual_review(store, pid)
    run = jobs.claim(store, jobs.admit_next(store, pid, config), config)
    cp = block(env, run)
    assert cp.positions[0].input_digest != manual["inputDigest"]
    assert submit(store, release, cp, entries(cp, value="C"))["outcomes"] == ["ok"]
    marks = windows.watermarks(store, scope)
    assert not marks["debts"] and marks["processed"] == marks["scanned"]
    audit(store, pid)
