"""Durable request receipts. No transport or parsing runs under the SQLite writer lock."""
from __future__ import annotations

import json
from uuid import uuid4

from geefox_actuator.models.events import utc_now_iso
from product_intel.store import ProductIntelStore, ProfileMaintenanceError
from product_intel.v4_jobs import Conflict, Run, add_debt, digest, encode, load_job, running, write


def tickets(conn, job_id, block=None):
    sql = "SELECT ticket_id,payload_json FROM pi_v4_inbox WHERE job_id=? AND kind='execution'"
    args = [job_id]
    if block is not None:
        sql += " AND block_no=?"
        args.append(block)
    return {r["ticket_id"]: json.loads(r["payload_json"]) for r in conn.execute(sql, args)}


def _save(conn, run, ticket, data):
    conn.execute("""INSERT INTO pi_v4_inbox(ticket_id,part_no,profile_id,kind,created_at,payload_json,
        job_id,block_no) VALUES(?,0,?,'execution',?,?,?,?)
        ON CONFLICT(ticket_id,part_no) DO UPDATE SET payload_json=excluded.payload_json""",
        (ticket, run.profile_id, utc_now_iso(), encode(data), run.job_id, run.block))


def _new(run):
    return dict(jobId=run.job_id, token=run.token, block=run.block, calls={})


def register(store, run: Run, *, position, step, ordinal, item_key, revision, input_digest,
             role, request_digest, origin="model", record_id=None):
    """Wait for this commit before dispatch. A receipt identifies exactly one call."""
    with write(store) as conn:
        row = running(conn, run)
        ProductIntelStore._check_profile_maintenance_conn(conn, row["profile_id"])
        params = json.loads(row["job_params_json"])
        cursor = json.loads(row["resume_cursor_json"])
        active = tickets(conn, run.job_id)
        if any(t.get("reason") for t in active.values()) or params["failures"] >= 256:
            raise Conflict("Stop dispatch")
        if not cursor["block"] < run.block <= cursor["block"] + 2:
            raise Conflict("Outside dispatch window")
        ticket, data = next(((k, v) for k, v in active.items() if v["block"] == run.block),
                            (uuid4().hex, _new(run)))
        key = digest([position, item_key, step, ordinal])
        if key in data["calls"]:
            raise Conflict("Request already registered")
        call = dict(status="in_flight", position=position, step=step, ordinal=ordinal,
                    itemKey=item_key, recordId=record_id, sourceRevision=revision, inputDigest=input_digest,
                    role=role, requestDigest=request_digest, origin=origin, registeredAt=utc_now_iso())
        previous = params.get("redo", {}).get(key)
        if previous:
            call["redoOf"] = previous
        data["calls"][key] = call
        _save(conn, run, ticket, data)
    return ticket, key


def finish(store, run, receipt, *, status, http_status=None, error_type=None, tier=None,
           transport=None, pause_reason=None):
    """Record a parsed outcome or a positively confirmed withdrawal. First receipt wins."""
    if status not in ("ok", "failed", "unsent"):
        raise ValueError("Invalid receipt status")
    ticket, key = receipt
    with write(store) as conn:
        running(conn, run, allow_cancel=True)
        data = tickets(conn, run.job_id, run.block).get(ticket)
        if not data or data["token"] != run.token or key not in data["calls"]:
            raise Conflict("Stale receipt")
        call = data["calls"][key]
        if call["status"] != "in_flight":
            return call
        if http_status == 503 and call["origin"] == "model":
            status, pause_reason = "failed", "model_503"
        call.update(status=status, httpStatus=http_status, errorType=error_type, tier=tier,
                    transport=transport, finishedAt=utc_now_iso())
        if status == "failed":
            call["failedStep"] = call["step"]
        if pause_reason:
            data.setdefault("reason", pause_reason)
        _save(conn, run, ticket, data)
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
            retry = not committed or call["itemKey"] in discarded
            if retry or status != "ok" or "redoOf" in call:
                params.setdefault("attempts", {})[ref] = dict(call, block=data["block"], committed=not retry)
            if not committed:
                params.setdefault("redo", {})[key] = ref
            else:
                params.get("redo", {}).pop(key, None)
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
