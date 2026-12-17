"""Durable request receipts. No transport or parsing runs under the SQLite writer lock."""
from __future__ import annotations

import json
from uuid import uuid4

from geefox_actuator.models.events import utc_now_iso
from product_intel.store import ProductIntelStore, ProfileMaintenanceError
from product_intel.v4_jobs import Conflict, Run, add_debt, digest, encode, load_job, running, write

RETRY_ROUNDS = 2
WHITESPACE_PENALTY = {1: 0.25, 2: 0.5}


def previous_failure(conn, row, stream_key):
    if row["failure_state"]:
        return json.loads(row["failure_state"])
    # On upgrade an old failed row has no summary yet. Only unresolved, committed
    # failures of this digest are evidence. Duplicate positions share one root job.
    history = conn.execute("""SELECT job_id, MAX(created_at) AS failed_at FROM pi_v4_inbox
        WHERE stream_key=? AND record_id IS NOT NULL AND record_id=? AND kind='debt'
        AND json_extract(payload_json,'$.reason')='failed'
        AND json_extract(payload_json,'$.inputDigest')=?
        GROUP BY job_id ORDER BY failed_at DESC LIMIT ?""",
        (stream_key, row["source_record_id"], row["v4_seen_digest"], RETRY_ROUNDS + 1)).fetchall()
    return dict(itemId=row["id"], itemKey=row["item_key"], recordId=row["source_record_id"],
                datasetName=row["source_dataset"], inputDigest=row["v4_seen_digest"],
                failureCount=max(1, len(history)), lastError=row["last_attempt_error"],
                lastJobId=history[0]["job_id"] if history else None, failedAt=row["last_attempt_at"], references={})


def update_failures(conn, checkpoint, statuses, current, now):
    """Apply at most one transition per key, even for duplicate manifest positions."""
    run = checkpoint.run
    stream = run.params["streamKey"]
    for pos in {p.key: p for p in checkpoint.positions}.values():
        prior = pos.prior_failure
        if statuses.get(pos.key) == "failed":
            _record_failure(conn, run, pos, current, now)
        elif prior and statuses.get(pos.key) == "ok":
            conn.execute("DELETE FROM pi_v4_inbox WHERE ticket_id=? AND part_no=0",
                         ("failure:" + prior["itemId"],))
        elif stream and pos.skip == "manual" and prior.get("streamKey") != stream:
            # Bind an imported summary or an explicit failure to the observing stream.
            _save_failure(conn, run, prior)
        elif prior and not pos.skip and run.params["kind"] == "scan" and prior["inputDigest"] != pos.input_digest:
            # Retain the reset across a crash before the handoff, even on A → B → A.
            reset = dict(prior, inputDigest=pos.input_digest, failureCount=0,
                         lastError=None, lastJobId=None, failedAt=now, references={})
            reset.pop("whitespaceRun", None)
            _save_failure(conn, run, reset)


def _record_failure(conn, run, pos, current, now):
    """Replace one item's streak in the ledger/checkpoint transaction, before ticket archival."""
    row = conn.execute("""SELECT id,last_attempt_error FROM pi_items WHERE profile_id=? AND item_key=?
                          AND item_key IS NOT NULL AND item_key!=''""", (run.profile_id, pos.key)).fetchone()
    previous = pos.prior_failure
    count = 1
    if previous and previous["inputDigest"] == pos.input_digest:
        count += previous["failureCount"]
    failed = {call["step"]: (f"{ticket}/{key}", call) for ticket, data in current.items()
              for key, call in data["calls"].items()
              if call["itemKey"] == pos.key and call["status"] == "failed" and call["inputDigest"] == pos.input_digest}
    refs = {step: ref for step, (ref, _) in failed.items()}
    data = dict(itemId=row["id"], itemKey=pos.key, recordId=pos.rid, datasetName=pos.dataset,
                inputDigest=pos.input_digest, failureCount=count, lastError=row["last_attempt_error"],
                lastJobId=run.job_id, failedAt=now, references=refs)
    if "text_extract" in failed:
        _, call = failed["text_extract"]
        if call["role"] == "9B" and call["errorType"] == "truncation" and call.get("whitespaceRun"):
            data["whitespaceRun"] = call["whitespaceRun"]
    _save_failure(conn, run, data)


def _save_failure(conn, run, data):
    data = dict(data, streamKey=run.params["streamKey"])
    kind = "manual" if data["failureCount"] > RETRY_ROUNDS else "retry_state"
    conn.execute("""INSERT INTO pi_v4_inbox(ticket_id,part_no,profile_id,binding_id,kind,created_at,
        payload_json,stream_key,record_id,job_id) VALUES(?,0,?,?,?,?,?,?,?,?)
        ON CONFLICT(ticket_id,part_no) DO UPDATE SET kind=excluded.kind,created_at=excluded.created_at,
        binding_id=excluded.binding_id,stream_key=excluded.stream_key,payload_json=excluded.payload_json,
        job_id=excluded.job_id""",
        ("failure:" + data["itemId"], run.profile_id, run.params["scope"]["bindingId"], kind, data["failedAt"],
         encode(data), run.params["streamKey"], data["recordId"], data["lastJobId"]))


def manual_review(store, profile_id):
    """Current exhausted inputs only. Historical failed calls stay on their jobs."""
    with store._borrow_readonly_conn() as conn:
        return [json.loads(row[0]) for row in conn.execute("""SELECT payload_json FROM pi_v4_inbox
            WHERE profile_id=? AND kind='manual' ORDER BY created_at,ticket_id""", (profile_id,))]


def tickets(conn, job_id, block=None):
    sql = "SELECT ticket_id,part_no,payload_json FROM pi_v4_inbox WHERE job_id=? AND kind='execution'"
    args = [job_id]
    if block is not None:
        sql += " AND block_no=?"
        args.append(block)
    sql += " ORDER BY ticket_id,part_no"
    out = {}
    for r in conn.execute(sql, args):
        tid = r["ticket_id"]
        payload = json.loads(r["payload_json"])
        if r["part_no"] == 0:
            data = dict(payload)
            data["calls"] = dict(data.get("calls") or {})
            out[tid] = data
        else:
            target = out.get(tid)
            if target is not None:
                target["calls"][payload["key"]] = payload["call"]
    for data in out.values():
        if len(data["calls"]) > 1:
            data["calls"] = dict(sorted(data["calls"].items(), key=lambda kv: kv[1].get("registeredAt", "")))
    return out


def _call_part_no(conn, ticket: str, key: str):
    pno = int(key[:15], 16) or 1
    while True:
        row = conn.execute(
            "SELECT payload_json FROM pi_v4_inbox WHERE ticket_id=? AND part_no=?",
            (ticket, pno),
        ).fetchone()
        if row is None:
            return pno, None
        payload = json.loads(row["payload_json"])
        if payload.get("key") == key:
            return pno, payload["call"]
        pno += 1


def _save_header(conn, profile_id, job_id, block_no, ticket, data):
    header = {k: v for k, v in data.items() if k != "calls"}
    conn.execute("""INSERT INTO pi_v4_inbox(ticket_id,part_no,profile_id,kind,created_at,payload_json,
        job_id,block_no) VALUES(?,0,?,'execution',?,?,?,?)
        ON CONFLICT(ticket_id,part_no) DO UPDATE SET payload_json=excluded.payload_json""",
        (ticket, profile_id, utc_now_iso(), encode(header), job_id, block_no))


def _save_call(conn, profile_id, job_id, block_no, ticket, pno, key, call):
    conn.execute("""INSERT INTO pi_v4_inbox(ticket_id,part_no,profile_id,kind,created_at,payload_json,
        job_id,block_no) VALUES(?,?,?,'execution',?,?,?,?)
        ON CONFLICT(ticket_id,part_no) DO UPDATE SET payload_json=excluded.payload_json""",
        (ticket, pno, profile_id, call["registeredAt"], encode({"key": key, "call": call}), job_id, block_no))


def _save(conn, run, ticket, data):
    block_no = data.get("block", run.block)
    _save_header(conn, run.profile_id, run.job_id, block_no, ticket, data)
    for k, c in (data.get("calls") or {}).items():
        pno, _ = _call_part_no(conn, ticket, k)
        _save_call(conn, run.profile_id, run.job_id, block_no, ticket, pno, k, c)


def _new(run):
    return dict(jobId=run.job_id, token=run.token, block=run.block, calls={})


def register(store, run: Run, *, position, step, ordinal, item_key, revision, input_digest,
             role, request_digest, origin="model", record_id=None, redo_of=None):
    """Wait for this commit before dispatch. A receipt identifies exactly one call."""
    key = digest([position, item_key, step, ordinal])
    pno = int(key[:15], 16) or 1
    with write(store) as conn:
        row = conn.execute(
            """SELECT j.status,j.v4_run_token,j.profile_id,j.cancel_requested,
                      p.maintenance_job_id,
                      json_extract(j.resume_cursor_json,'$.block') AS cur_block,
                      json_extract(j.job_params_json,'$.failures') AS failures,
                      json_extract(j.job_params_json,'$.redo.' || ?) AS redo_ref,
                      json_extract(j.job_params_json,'$.redoInputs.' || ?) AS redo_input
               FROM pi_jobs j LEFT JOIN pi_profiles p ON p.id=j.profile_id
               WHERE j.id=? AND j.v4_kind IS NOT NULL""",
            (key, key, run.job_id),
        ).fetchone()
        if not row:
            raise KeyError(run.job_id)
        if (row["status"] != "running" or row["v4_run_token"] != run.token or not run.token
                or row["profile_id"] != run.profile_id):
            raise Conflict("Stale runner")
        if row["cancel_requested"]:
            raise Conflict("Cancelled")
        if row["maintenance_job_id"]:
            ProductIntelStore._check_profile_maintenance_conn(conn, row["profile_id"])
        headers = {
            r["ticket_id"]: json.loads(r["payload_json"])
            for r in conn.execute(
                "SELECT ticket_id,payload_json FROM pi_v4_inbox WHERE job_id=? AND kind='execution' AND part_no=0",
                (run.job_id,),
            )
        }
        if any(t.get("reason") for t in headers.values()) or int(row["failures"] or 0) >= 256:
            raise Conflict("Stop dispatch")
        cur_block = int(row["cur_block"])
        if not cur_block < run.block <= cur_block + 2:
            raise Conflict("Outside dispatch window")
        found = next(((k, v) for k, v in headers.items() if v["block"] == run.block), None)
        if found is None:
            ticket = uuid4().hex
            hdr = dict(jobId=run.job_id, token=run.token, block=run.block)
            _save_header(conn, run.profile_id, run.job_id, run.block, ticket, hdr)
        else:
            ticket, hdr = found
            if key in (hdr.get("calls") or {}):
                raise Conflict("Request already registered")
        call = dict(status="in_flight", position=position, step=step, ordinal=ordinal,
                    itemKey=item_key, recordId=record_id, sourceRevision=revision, inputDigest=input_digest,
                    role=role, requestDigest=request_digest, origin=origin, registeredAt=utc_now_iso())
        previous = row["redo_ref"]
        redo_in = row["redo_input"]
        if redo_in is not None and redo_in != input_digest:
            previous = None
        previous = previous or redo_of
        if previous:
            call["redoOf"] = previous
        encoded_call = encode({"key": key, "call": call})
        while True:
            ins = conn.execute(
                """INSERT OR IGNORE INTO pi_v4_inbox(ticket_id,part_no,profile_id,kind,created_at,payload_json,
                   job_id,block_no) VALUES(?,?,?,'execution',?,?,?,?)""",
                (ticket, pno, run.profile_id, call["registeredAt"], encoded_call, run.job_id, run.block),
            )
            if ins.rowcount == 1:
                break
            existing = conn.execute(
                "SELECT payload_json FROM pi_v4_inbox WHERE ticket_id=? AND part_no=?",
                (ticket, pno),
            ).fetchone()
            if existing and json.loads(existing["payload_json"]).get("key") == key:
                raise Conflict("Request already registered")
            pno += 1
    return ticket, key


def finish(store, run, receipt, *, status, http_status=None, error_type=None, tier=None,
           transport=None, pause_reason=None, whitespace_run=0, image_status=None, consumer=None):
    """Record a parsed outcome or a positively confirmed withdrawal. First receipt wins."""
    if status not in ("ok", "failed", "unsent"):
        raise ValueError("Invalid receipt status")
    ticket, key = receipt
    pno = int(key[:15], 16) or 1
    with write(store) as conn:
        row = conn.execute(
            """SELECT j.status,j.v4_run_token,j.profile_id,
                      h.kind AS h_kind,h.job_id AS h_job_id,h.block_no AS h_block_no,h.payload_json AS h_payload,
                      c.payload_json AS c_payload
               FROM pi_jobs j
               LEFT JOIN pi_v4_inbox h ON h.ticket_id=? AND h.part_no=0
               LEFT JOIN pi_v4_inbox c ON c.ticket_id=? AND c.part_no=?
               WHERE j.id=? AND j.v4_kind IS NOT NULL""",
            (ticket, ticket, pno, run.job_id),
        ).fetchone()
        if not row:
            raise KeyError(run.job_id)
        if (row["status"] != "running" or row["v4_run_token"] != run.token or not run.token
                or row["profile_id"] != run.profile_id):
            raise Conflict("Stale runner")
        if (not row["h_payload"] or row["h_kind"] != "execution"
                or row["h_job_id"] != run.job_id or row["h_block_no"] != run.block):
            raise Conflict("Stale receipt")
        hdr = json.loads(row["h_payload"])
        if hdr.get("token") != run.token:
            raise Conflict("Stale receipt")
        call = None
        if row["c_payload"]:
            cp = json.loads(row["c_payload"])
            if cp.get("key") == key:
                call = cp["call"]
            else:
                pno, call = _call_part_no(conn, ticket, key)
        legacy_in_hdr = False
        if call is None and key in (hdr.get("calls") or {}):
            call = hdr["calls"][key]
            legacy_in_hdr = True
        if call is None:
            raise Conflict("Stale receipt")
        if call["status"] != "in_flight":
            return call
        if http_status == 503 and call["origin"] == "model":
            status, pause_reason = "failed", "model_503"
        call.update(status=status, httpStatus=http_status, errorType=error_type, tier=tier,
                    transport=transport, finishedAt=utc_now_iso())
        if image_status:
            call.update(imageStatus=image_status, consumer=consumer)
        if status == "failed":
            call["failedStep"] = call["step"]
            if whitespace_run:
                call["whitespaceRun"] = whitespace_run
        if pause_reason:
            hdr.setdefault("reason", pause_reason)
        if legacy_in_hdr:
            conn.execute(
                "UPDATE pi_v4_inbox SET payload_json=? WHERE ticket_id=? AND part_no=0",
                (encode(hdr), ticket),
            )
        else:
            conn.execute(
                "UPDATE pi_v4_inbox SET payload_json=? WHERE ticket_id=? AND part_no=?",
                (encode({"key": key, "call": call}), ticket, pno),
            )
            if pause_reason:
                _save_header(conn, run.profile_id, run.job_id, run.block, ticket, hdr)
        return call


def archive(conn, params, outstanding, *, committed=False, discarded=()):
    """Move receipts and delete tickets in the same transaction as the job change."""
    for ticket, data in outstanding.items():
        for key, call in data["calls"].items():
            status = call["status"]
            if status == "in_flight":
                raise Conflict("Request still in flight")
            ref = f"{ticket}/{key}"
            params["attemptCount"] += 1
            if status in ("failed", "unknown"):
                params["failures"] += 1
            if params["config"].get("visualContractDigest"):
                counts = params.setdefault("requestCounts", {}).setdefault(call["step"], {})
                counts[status] = counts.get(status, 0) + 1
            retry = not committed or call["itemKey"] in discarded
            if retry or status != "ok" or "redoOf" in call:
                params.setdefault("attempts", {})[ref] = dict(call, block=data["block"], committed=not retry)
            if not committed:
                params.setdefault("redo", {})[key] = ref
                params.setdefault("redoInputs", {})[key] = call["inputDigest"]
            else:
                params.get("redo", {}).pop(key, None)
                params.get("redoInputs", {}).pop(key, None)
        conn.execute("DELETE FROM pi_v4_inbox WHERE ticket_id=?", (ticket,))


def stop(store, run, reason, *, orphan=False, status="paused", retry_block=False):
    """Only the owner supervisor may set orphan after confirming runner exit.

    A live pause drains requests first. During maintenance just annotate the ticket.
    A conflict can discard one attempt and keep the same running job and cursor.
    """
    if status not in ("paused", "cancelled", "failed"):
        raise ValueError(status)
    with write(store) as conn:
        row = load_job(conn, run.job_id)
        if row["status"] != "running" and not row["v4_run_token"]:
            return row["status"]
        running(conn, run, allow_cancel=True)
        cursor = json.loads(row["resume_cursor_json"])
        params = json.loads(row["job_params_json"])
        outstanding = tickets(conn, run.job_id)
        pending = False
        for data in outstanding.values():
            if data["token"] != run.token:
                raise Conflict("Ticket owner changed")
            for call in data["calls"].values():
                if call["status"] == "in_flight":
                    if orphan:
                        call.update(status="unknown", recoveredAt=utc_now_iso())
                    else:
                        pending = True
            if data.get("reason"):
                reason, retry_block = data["reason"], False
        if row["cancel_requested"]:
            status, reason, retry_block = "cancelled", "cancelled", False
        try:
            ProductIntelStore._check_profile_maintenance_conn(conn, row["profile_id"])
            locked = False
        except ProfileMaintenanceError:
            locked = True
        if locked or pending:
            if not outstanding:
                outstanding[uuid4().hex] = _new(run)
            for ticket, data in outstanding.items():
                data.setdefault("reason", reason)
                _save(conn, run, ticket, data)
            return "waitingMaintenance" if locked else "draining"
        if params.get("streamKey") and params["kind"] in ("catchup", "backfill"):
            scope = params["scope"]
            prefix = scope["datasetName"] + ":"
            unpaid = {}
            for data in outstanding.values():
                for call in data["calls"].values():
                    if call["itemKey"].startswith(prefix) and call["status"] != "unsent":
                        unpaid.setdefault(call["itemKey"][len(prefix):], call)
            for rid, call in unpaid.items():
                add_debt(conn, scope, rid, params["rootJobId"], call["registeredAt"],
                         input_digest=call["inputDigest"], reason=call["status"] + "_uncommitted")
        archive(conn, params, outstanding)
        if retry_block and not orphan and params["failures"] < 256:
            conn.execute("UPDATE pi_jobs SET job_params_json=? WHERE id=?", (encode(params), run.job_id))
            return "running"
        cursor["reason"] = reason
        conn.execute("""UPDATE pi_jobs SET status=?,v4_run_token=NULL,finished_at=?,error_message=?,
                        job_params_json=?,resume_cursor_json=? WHERE id=? AND v4_run_token=?""",
                     (status, utc_now_iso(), reason, encode(params), encode(cursor), run.job_id, run.token))
        return status


def failure_prediction(call, *, attribute=None):
    """Export one confirmed failure, independently of any later item result."""
    from .v4_export import result_to_prediction_record

    if call["status"] != "failed" or not call.get("recordId"):
        return None
    attrs = {attribute: {"status": "failed"}} if attribute else {}
    return result_to_prediction_record(dict(recordId=call["recordId"], status="failed",
                                             category="FAILED", attributes=attrs, groups={}))
