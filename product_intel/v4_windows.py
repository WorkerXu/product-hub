"""Read-only source windows. SQL owns the ordering, SQLite owns durable progress."""
from __future__ import annotations

from datetime import datetime, timedelta
import json

from geefox_actuator.models.events import utc_now_iso
from product_intel.v4_jobs import (
    PAGE, Conflict, add_debt, digest, encode, enqueue, initial_cursor, insert_job, new_id, write,
)


def source_key(record):
    return [record["emittedAt"], record["recordIndex"], record["id"]]


def _stream(conn, key):
    return conn.execute("SELECT * FROM pi_v4_streams WHERE stream_key=?", (key,)).fetchone()


def start_window(store, source, scope, config, *, kind="backfill", limit=0, offset=0, lower=None,
                 record_filter=None, baseline=False, bypass_cache=False, force=False,
                 scan_bound=None, concurrency=16):
    """Claim a bounded window. Never hold the writer across a source query."""
    from product_intel.service import _normalize_record_filter

    if kind not in ("backfill", "catchup", "scan") or limit < 0 or offset < 0 or not 1 <= concurrency <= 64:
        raise ValueError("Invalid window")
    automatic = baseline or kind != "backfill"
    if automatic and (offset or lower or record_filter or limit or not scope["bindingId"]):
        raise ValueError("Only a full binding can advance a stream")
    if baseline and kind != "backfill":
        raise ValueError("Baseline must be a full backfill")
    key = digest(scope) if scope["bindingId"] else None
    start = utc_now_iso()
    if automatic:
        with store._borrow_readonly_conn() as conn:
            previous = _stream(conn, key)
        if previous:
            if previous["contract_json"] != encode(scope):
                raise Conflict("Stream key collision")
            if baseline:
                raise Conflict("Stream already exists")
            if kind == "scan":
                if previous["scan_owner_id"]:
                    return None
                if not force and not previous["wake_at"] and (previous["next_due_at"] or "") > start:
                    return None
            elif previous["owner_job_id"]:
                return None
            else:
                lower = json.loads(previous["committed_after_json"])
    if kind == "scan" and scan_bound is not None:
        start, window = scan_bound
    else:
        window = source.emitted_window(
            dataset_name=scope["datasetName"], rule_id=scope["ruleId"], lower=lower, offset=offset,
            by_id=kind == "scan", **_exclusions(scope),
        )
    high = window["high"]
    if high is None and kind == "catchup":
        return None
    job_id = new_id()
    params = dict(kind=kind, scope=scope, config=config, streamKey=key, automatic=automatic,
                  started=start, high=high, limit=limit, offset=offset, lower=lower,
                  recordFilter=_normalize_record_filter(record_filter), bypassCache=bypass_cache,
                  baseline=baseline, concurrency=concurrency)
    with write(store) as conn:
        if automatic:
            current = _stream(conn, key)
            if bool(current) != bool(previous):
                raise Conflict("Concurrent stream initialization")
            if current:
                if kind == "catchup":
                    if current["owner_job_id"] or json.loads(current["committed_after_json"]) != lower:
                        raise Conflict("Catchup already advanced")
                elif current["scan_owner_id"] or current["scanned_round_id"] != previous["scanned_round_id"]:
                    raise Conflict("Scan already advanced")
            else:
                conn.execute("""INSERT INTO pi_v4_streams(stream_key,profile_id,binding_id,dataset_name,
                    rule_id,contract_json,baseline_high_json,baseline_job_id,committed_after_json)
                    VALUES(?,?,?,?,?,?,?,?,?)""",
                    (key, scope["profileId"], scope["bindingId"], scope["datasetName"], scope["ruleId"],
                     encode(scope), encode(high) if baseline else None, job_id if baseline else None,
                     encode(high if baseline else None)))
            if kind == "scan":
                due = (datetime.fromisoformat(start) + timedelta(hours=12)).isoformat()
                conn.execute("""UPDATE pi_v4_streams SET scan_owner_id=?,next_due_at=?,wake_at=NULL
                    WHERE stream_key=?""", (job_id, due, key))
            if kind == "catchup":
                conn.execute("UPDATE pi_v4_streams SET owner_job_id=? WHERE stream_key=?", (job_id, key))
        insert_job(conn, job_id, params, initial_cursor(window["after"], limit))
    return job_id


def wake_scan(store, scope):
    with write(store) as conn:
        conn.execute("UPDATE pi_v4_streams SET wake_at=? WHERE stream_key=?", (utc_now_iso(), digest(scope)))


def _exclusions(scope):
    return {"excluded_rules": scope["excludeRules"]} if scope.get("excludeRules") else {}


def belongs(scope, row):
    return (row["datasetName"] == scope["datasetName"]
            and (not scope["ruleId"] or row["ruleId"] == scope["ruleId"])
            and row["ruleId"] not in scope.get("excludeRules", ()))


def validate_source(scope, records, ids):
    if any(rid not in records for rid in ids):
        raise Conflict("Missing source ID")
    for rid in ids:
        r = records[rid]
        if r["id"] != rid or r["datasetName"] != scope["datasetName"]:
            raise Conflict("Source identity changed")
        if not belongs(scope, r):
            raise Conflict("Source binding changed")


def read_page(store, source, run):
    params, after = run.params, run.cursor["after"]
    scope, kind = params["scope"], params["kind"]
    if kind == "manifest":
        if after == params["count"]:
            return []
        with store._borrow_readonly_conn() as conn:
            row = conn.execute("""SELECT payload_json FROM pi_v4_inbox
                WHERE ticket_id=? AND part_no=? AND kind='input'""",
                (params["rootJobId"], after // PAGE)).fetchone()
        if not row:
            raise Conflict("Missing manifest part")
        part = json.loads(row[0])
        if digest(part["values"], ordered=True) != part["digest"]:
            raise Conflict("Manifest part changed")
        values = part["values"][after % PAGE:]
        if not params["automatic"]:
            return values
        records = source.read_emitted_ids(values)
        validate_source(scope, records, values)
        return [records[rid] for rid in values]
    high = params["high"]
    if high is None or after == high:
        return []
    args = dict(dataset_name=scope["datasetName"], rule_id=scope["ruleId"], high=high, **_exclusions(scope))
    if kind == "scan":
        return source.scan_emitted_ids(**args, after=after)
    ts, index, rid = after or (None, None, None)
    return source.query_emitted_records_cursor(
        **args, after_emitted_at=ts, after_record_index=index, after_id=rid, limit=PAGE,
    )["records"]


def handoff(conn, params, missing, now):
    """Persist per-round references even when a prior attempt is still pending."""
    scope = params["scope"]
    root = params["rootJobId"]
    fresh = {}
    for pos in missing:
        # Multiple rounds may reference one unclaimed input. A completed failed
        # job or an already executing job cannot absorb a new obligation.
        pending = conn.execute("""SELECT d.job_id FROM pi_v4_inbox d JOIN pi_v4_inbox q
            ON q.ticket_id=d.job_id AND q.part_no=0 AND q.kind='queued'
            WHERE d.stream_key=? AND d.record_id IS NOT NULL AND d.record_id=? AND d.kind='debt'
              AND json_extract(d.payload_json,'$.inputDigest')=? LIMIT 1""",
            (params["streamKey"], pos.rid, pos.input_digest)).fetchone()
        if pending:
            add_debt(conn, scope, pos.rid, pending["job_id"], now, round_id=root,
                     input_digest=pos.input_digest, reason=pos.skip or "difference")
        else:
            fresh[pos.rid] = pos
    if fresh:
        enqueue(conn, scope, list(fresh), automatic=True, round_id=root, now=now, differences=fresh)
    return int(bool(fresh))


def resolve(conn, key, pos, now, observed_at):
    # Keep original detection times, attempts, and round references for audit.
    conn.execute("""UPDATE pi_v4_inbox SET kind='resolved',
        payload_json=json_set(payload_json,'$.settledAt',?,'$.settledDigest',?)
        WHERE stream_key=? AND record_id IS NOT NULL AND record_id=? AND kind='debt' AND +created_at<=?""",
        (now, pos.input_digest, key, pos.rid, observed_at))


def settle(conn, key, now):
    # Rounds are serial. The first hole blocks all later rounds, even empty ones.
    while True:
        row = conn.execute("""SELECT ticket_id,created_at FROM pi_v4_inbox
            WHERE stream_key=? AND kind='scanned' ORDER BY created_at,ticket_id LIMIT 1""", (key,)).fetchone()
        if not row:
            return
        root = row["ticket_id"]
        if conn.execute("""SELECT 1 FROM pi_v4_inbox WHERE stream_key=? AND kind='debt'
            AND created_at<=? LIMIT 1""", (key, row["created_at"])).fetchone():
            return
        if conn.execute("SELECT 1 FROM pi_v4_inbox WHERE round_id=? AND kind='debt' LIMIT 1", (root,)).fetchone():
            return
        conn.execute("""UPDATE pi_v4_inbox SET kind='settled',payload_json=json_set(payload_json,'$.settledAt',?)
            WHERE ticket_id=? AND kind='scanned'""", (now, root))
        conn.execute("UPDATE pi_v4_streams SET settled_round_id=? WHERE stream_key=?", (root, key))


def advance_stream(conn, run, cursor, now):
    params, eof = run.params, cursor["eof"]
    key = params["streamKey"]
    if not key:
        return
    if params["kind"] == "catchup":
        conn.execute("UPDATE pi_v4_streams SET committed_after_json=?,owner_job_id=? WHERE stream_key=?",
                     (encode(cursor["after"]), None if eof else run.job_id, key))
    if params.get("baseline") and eof:
        conn.execute("UPDATE pi_v4_streams SET baseline_job_id=NULL WHERE stream_key=?", (key,))
    if params["kind"] == "scan" and eof:
        root, scope = params["rootJobId"], params["scope"]
        data = dict(start=params["started"], high=params["high"], end=now, finalJobId=run.job_id,
                    scanned=cursor["scanned"], differences=cursor["differences"], handoffs=cursor["handoffs"],
                    manual=cursor["manual"])
        conn.execute("""INSERT INTO pi_v4_inbox(ticket_id,part_no,profile_id,binding_id,kind,created_at,
            payload_json,stream_key) VALUES(?,0,?,?,'scanned',?,?,?)""",
            (root, run.profile_id, scope["bindingId"], params["started"], encode(data), key))
        conn.execute("UPDATE pi_v4_streams SET scanned_round_id=?,scan_owner_id=NULL WHERE stream_key=?",
                     (root, key))
    settle(conn, key, now)


def watermarks(store, scope, *, until=None):
    """A consistent report at observation time. Preserve this snapshot for day-end accounting."""
    key = digest(scope)
    with store._borrow_readonly_conn() as conn:
        conn.execute("BEGIN")
        try:
            stream = _stream(conn, key)
            def boundary(column):
                if not stream or not stream[column]:
                    return None
                row = conn.execute("SELECT payload_json FROM pi_v4_inbox WHERE ticket_id=? AND part_no=0",
                                   (stream[column],)).fetchone()
                return dict(json.loads(row[0]), rootJobId=stream[column])

            scanned = boundary("scanned_round_id")
            result = dict(scanned=scanned, processed=boundary("settled_round_id"),
                          unknown=[scanned["start"] if scanned else None, until or utc_now_iso()],
                          after=json.loads(stream["committed_after_json"]) if stream else None,
                          baselinePending=stream["baseline_job_id"] if stream else None,
                          hasBaseline=bool(stream and stream["baseline_high_json"] is not None))
            for name, column in (("scan", "scan_owner_id"), ("catchup", "owner_job_id")):
                if stream and stream[column]:
                    row = conn.execute("SELECT resume_cursor_json,job_params_json FROM pi_jobs WHERE id=?",
                                       (stream[column],)).fetchone()
                    result[name] = dict(jobId=stream[column], after=json.loads(row[0])["after"],
                                        high=json.loads(row[1])["high"])
            result["debts"] = [dict(r) for r in conn.execute("""SELECT record_id,MIN(created_at) first_seen,
                COUNT(*) refs,group_concat(DISTINCT json_extract(payload_json,'$.reason')) reasons
                FROM pi_v4_inbox WHERE stream_key=? AND kind='debt' GROUP BY record_id""", (key,))]
            result["manual"] = [json.loads(r[0]) for r in conn.execute("""SELECT payload_json FROM pi_v4_inbox
                WHERE stream_key=? AND kind='manual' ORDER BY created_at,ticket_id""", (key,))]
            return result
        finally:
            conn.rollback()


def close_day(store, observed):
    """Freeze at the first real poll across UTC midnight, retaining the actual observation time."""
    with store._borrow_readonly_conn() as conn:
        scopes = [json.loads(r[0]) for r in conn.execute("SELECT contract_json FROM pi_v4_streams")]
    for scope in scopes:
        freeze_watermarks(store, scope, observed)


def freeze_watermarks(store, scope, until):
    """Keep the original close-of-day evidence even after subsequent rounds settle."""
    key = digest(scope)
    ticket = digest(["watermarks", key, until])
    snapshot = watermarks(store, scope, until=until)
    with write(store) as conn:
        conn.execute("""INSERT OR IGNORE INTO pi_v4_inbox
            (ticket_id,part_no,profile_id,binding_id,kind,created_at,payload_json,stream_key)
            VALUES(?,0,?,?,'watermarks',?,?,?)""",
            (ticket, scope["profileId"], scope["bindingId"], utc_now_iso(), encode(snapshot), key))
        return json.loads(conn.execute("SELECT payload_json FROM pi_v4_inbox WHERE ticket_id=?",
                                       (ticket,)).fetchone()[0])
