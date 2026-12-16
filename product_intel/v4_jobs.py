"""Durable V4 jobs. Only the managed scheduler may decide a runner is orphaned."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
from typing import Any
from uuid import uuid4

from geefox_actuator.models.events import utc_now_iso
from product_intel.store import ProductIntelStore

PAGE = 256
BLOCK = 32
COUNTERS = ("scanned", "processed", "succeeded", "failed", "skipped", "cacheHits", "differences", "handoffs")


class Conflict(RuntimeError):
    """Re-read the durable boundary before retrying."""


def encode(value, *, ordered=False):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=not ordered, allow_nan=False)


def digest(value, *, ordered=False):
    return hashlib.sha256(encode(value, ordered=ordered).encode()).hexdigest()


def new_id():
    return "job_" + uuid4().hex


@contextmanager
def write(store):
    with store._lock:
        conn = store.get_v4_writer_conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def scope_for(profile_id, dataset, *, rule_id=None, binding=None):
    result = dict(profileId=profile_id, datasetName=dataset, ruleId=rule_id, bindingId=None)
    if binding:
        if binding["profileId"] != profile_id or binding["datasetName"] != dataset:
            raise Conflict("Binding scope mismatch")
        if binding.get("ruleId") and rule_id and binding["ruleId"] != rule_id:
            raise Conflict("Rule mismatch")
        result.update(bindingId=binding["id"], ruleId=rule_id or binding.get("ruleId"),
                      bindingRule=binding.get("ruleId"), textFields=binding["textFields"],
                      imageFields=binding["imageFields"])
    return result


_VISUAL_CONFIG_CACHE: dict[tuple[str, str, str], dict[str, Any]] = {}


def extraction_config(compiled, *, models, request, images):
    """Pass the effective public request options, never connections or credentials."""
    def public_options(value):
        if isinstance(value, dict):
            return {k: public_options(v) for k, v in value.items()
                    if k.lower().replace("_", "") not in ("baseurl", "endpoint", "apikey", "token", "headers",
                                                         "authorization", "password", "secret")}
        if isinstance(value, list):
            return [public_options(v) for v in value]
        return value

    config = dict(profileVersion=compiled.profile_version, digests=compiled.digests,
                  engine=compiled.schema_version, models=public_options(models),
                  request=public_options(request), images=images)
    if compiled.visual_contract:
        ck = (
            str(compiled.digests.get("bundleDigest") or ""),
            compiled.visual_contract.digest,
            encode(compiled.pixel_params),
        )
        vis_cached = _VISUAL_CONFIG_CACHE.get(ck)
        if vis_cached is None:
            from .v4_extractor import build_v4_text_extract_prompt_and_schema
            from .v4_router import build_v4_route_prompt_and_schema
            from .v4_visual_completion import visual_protocol

            vis_cached = dict(
                visualContractDigest=compiled.visual_contract.digest,
                visualCompletion=visual_protocol(compiled),
                fieldContractsDigest=digest([compiled.bindings_by_dataset,
                                             [compiled.rule_bindings[k] for k in sorted(compiled.rule_bindings)]]),
                routeTemplateDigest=digest(build_v4_route_prompt_and_schema(compiled)),
                textTemplateDigests={
                    cat: digest(build_v4_text_extract_prompt_and_schema(branch, branch.effective_attrs))
                    for cat, branch in compiled.branches_by_category.items() if branch.effective_attrs
                },
            )
            _VISUAL_CONFIG_CACHE[ck] = vis_cached

        # The release belongs in each plan, never in the item input identity.
        vc = vis_cached["visualCompletion"]
        config.update(
            visualContractDigest=vis_cached["visualContractDigest"],
            visualCompletion=dict(vc, pixelParams=dict(vc["pixelParams"]), templates=dict(vc["templates"])),
            fieldContractsDigest=vis_cached["fieldContractsDigest"],
            routeTemplateDigest=vis_cached["routeTemplateDigest"],
            textTemplateDigests=dict(vis_cached["textTemplateDigests"]),
        )
    return config


def check_scope(conn, scope, *, automatic=False):
    if not scope["bindingId"]:
        if automatic:
            raise Conflict("An automatic stream requires a binding")
        return
    row = conn.execute("SELECT * FROM pi_dataset_bindings WHERE id=?", (scope["bindingId"],)).fetchone()
    if not row or not row["enabled"] or (automatic and not row["auto_trigger"]):
        raise Conflict("Binding unavailable")
    current = scope_for(scope["profileId"], scope["datasetName"], rule_id=scope["ruleId"],
                        binding=ProductIntelStore._row_to_binding(row))
    if "excludeRules" in scope:
        rules = conn.execute("""SELECT rule_id FROM pi_dataset_bindings WHERE profile_id=?
            AND dataset_name=? AND enabled AND auto_trigger AND rule_id IS NOT NULL ORDER BY rule_id""",
            (scope["profileId"], scope["datasetName"]))
        current["excludeRules"] = [r[0] for r in rules if r[0]]
    if current != scope:
        raise Conflict("Binding changed")


def bindings_for(conn, profile_id):
    rows = conn.execute("""SELECT * FROM pi_dataset_bindings WHERE profile_id=? AND enabled ORDER BY id""",
                        (profile_id,))
    return [{k: v for k, v in ProductIntelStore._row_to_binding(row).items() if k not in ("createdAt", "updatedAt")}
            for row in rows]


def anchor_digest(conn, profile_id):
    """Manual changes to route anchors and config aliases can bypass profile.version."""
    routes = conn.execute("""SELECT n.id,g.id,g.canonical_name,g.group_code,g.status FROM pi_tree_nodes n
        JOIN pi_attr_groups g ON g.id=n.route_group_id WHERE n.profile_id=? ORDER BY n.id""", (profile_id,))
    # Route labels come from tree anchors above. Their redundant zero-hit
    # aliases can be cleaned by publication without changing M1.
    aliases = conn.execute("""SELECT a.id,a.raw_alias,g.attr_code,g.scope_key,g.canonical_name,g.group_code,g.status
        FROM pi_attr_aliases a JOIN pi_attr_groups g ON g.id=a.group_id
        WHERE a.profile_id=? AND a.source='config' AND NOT EXISTS (
            SELECT 1 FROM pi_tree_nodes n WHERE n.profile_id=a.profile_id AND n.route_group_id=g.id
        ) ORDER BY a.group_id,a.id""", (profile_id,))
    return digest([[tuple(r) for r in routes], [tuple(r) for r in aliases]])


def release_state(conn, profile_id, config, *, prechecked=False):
    if "bindings" in config and not prechecked:
        from .v4_dispatch import model_contract
        if anchor_digest(conn, profile_id) != config["anchors"]:
            raise Conflict("Route anchors changed")
        if bindings_for(conn, profile_id) != config["bindings"]:
            raise Conflict("Binding configuration changed")
        if model_contract(ProductIntelStore.settings_from_conn(conn)) != config["models"]:
            raise Conflict("Model configuration changed")
    row = conn.execute("""SELECT p.version, r.release_id, r.release_digest FROM pi_profiles p
        JOIN pi_v4_release r ON r.profile_id=p.id AND r.release_id=p.active_release_id
        WHERE p.id=?""", (profile_id,)).fetchone()
    if not row or row["version"] != config["profileVersion"] or not row["release_digest"]:
        raise Conflict("Missing active release or extraction configuration changed")
    return [row["release_id"], row["release_digest"]]


def load_job(conn, job_id):
    row = conn.execute("SELECT * FROM pi_jobs WHERE id=? AND v4_kind IS NOT NULL", (job_id,)).fetchone()
    if not row:
        raise KeyError(job_id)
    return row


@dataclass(frozen=True)
class Run:
    job_id: str
    token: str
    params: dict[str, Any]
    cursor: dict[str, Any]

    @property
    def profile_id(self):
        return self.params["scope"]["profileId"]

    @property
    def block(self):
        return self.cursor["block"] + 1


def active_jobs(store):
    """Read-only enumeration. Opening a store never steals a running job."""
    with store._borrow_readonly_conn() as conn:
        return [dict(row) for row in conn.execute("""SELECT id,profile_id,v4_kind,status FROM pi_jobs
            WHERE v4_kind IS NOT NULL AND status IN ('queued','running') ORDER BY status,created_at,id""")]


def read_run(store, job_id):
    with store._borrow_readonly_conn() as conn:
        row = load_job(conn, job_id)
        if row["status"] != "running" or not row["v4_run_token"]:
            raise Conflict("No active runner")
        return Run(job_id, row["v4_run_token"], json.loads(row["job_params_json"]),
                   json.loads(row["resume_cursor_json"]))


def verify_owner(conn, job_id, params, cursor):
    kind = params["kind"]
    if kind not in ("catchup", "scan"):
        return
    stream = conn.execute("SELECT * FROM pi_v4_streams WHERE stream_key=?", (params["streamKey"],)).fetchone()
    if not stream or stream["contract_json"] != encode(params["scope"]):
        raise Conflict("Stream scope changed")
    if kind == "scan":
        if stream["scan_owner_id"] != job_id:
            raise Conflict("Scan owner changed")
    elif stream["owner_job_id"] != job_id or json.loads(stream["committed_after_json"]) != cursor["after"]:
        raise Conflict("Stream cursor changed")


def running(conn, run, *, allow_cancel=False):
    row = load_job(conn, run.job_id)
    if (row["status"] != "running" or row["v4_run_token"] != run.token or not run.token
            or row["profile_id"] != run.profile_id):
        raise Conflict("Stale runner")
    if row["cancel_requested"] and not allow_cancel:
        raise Conflict("Cancelled")
    return row


def insert_job(conn, job_id, params, cursor, *, parent=None):
    scope = params["scope"]
    pid = scope["profileId"]
    ProductIntelStore._check_profile_maintenance_conn(conn, pid)
    check_scope(conn, scope, automatic=params.get("automatic", False))
    release = release_state(conn, pid, params["config"])
    if not parent:
        params.update(protocol=1, rootJobId=job_id, initialRelease=release, attemptCount=0, failures=0)
    conn.execute("""INSERT INTO pi_jobs(id,profile_id,dataset_name,rule_id,binding_id,trigger_source,
        v4_kind,total,job_params_json,resume_cursor_json,resumed_from,created_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (job_id, pid, scope["datasetName"], scope["ruleId"], scope["bindingId"], "v4_" + params["kind"],
         params["kind"], cursor["remaining"] or 0, encode(params), encode(cursor), parent, utc_now_iso()))


def initial_cursor(after=None, limit=0):
    return dict(after=after, block=0, remaining=limit or None, **dict.fromkeys(COUNTERS, 0))


def pause_unclaimed(store, job_id, reason):
    """A queued job whose frozen configuration disappeared still owns its window."""
    with write(store) as conn:
        row = load_job(conn, job_id)
        ProductIntelStore._check_profile_maintenance_conn(conn, row["profile_id"])
        conn.execute("""UPDATE pi_jobs SET status='paused',error_message=?,finished_at=?,
            resume_cursor_json=json_set(resume_cursor_json,'$.reason',?)
            WHERE id=? AND status='queued' AND v4_run_token IS NULL""",
            (reason, utc_now_iso(), reason, job_id))


def claim(store, job_id, config):
    with write(store) as conn:
        row = load_job(conn, job_id)
        params = json.loads(row["job_params_json"])
        cursor = json.loads(row["resume_cursor_json"])
        if params["config"] != config:
            raise Conflict("Extraction configuration changed")
        ProductIntelStore._check_profile_maintenance_conn(conn, row["profile_id"])
        check_scope(conn, params["scope"], automatic=params.get("automatic", False))
        release_state(conn, row["profile_id"], config)
        verify_owner(conn, job_id, params, cursor)
        token = uuid4().hex
        if conn.execute("""UPDATE pi_jobs SET status='running',v4_run_token=?,started_at=?
                          WHERE id=? AND status='queued' AND cancel_requested=0 AND v4_run_token IS NULL""",
                        (token, utc_now_iso(), job_id)).rowcount != 1:
            raise Conflict("Job already claimed")
        return Run(job_id, token, params, cursor)


def enqueue(conn, scope, records, *, automatic, round_id=None, config=None, bypass_cache=False, now=None,
            differences=None, concurrency=16, retry=None):
    """Automatic input consists solely of source IDs. Keep explicit field order intact."""
    ticket = new_id()
    now = now or utc_now_iso()
    stream = digest(scope) if scope["bindingId"] else None
    parts = []
    for offset in range(0, max(len(records), 1), PAGE):
        values = records[offset:offset + PAGE]
        parts.append(dict(values=values, digest=digest(values, ordered=True)))
    meta = dict(scope=scope, kind="manifest", automatic=automatic, roundId=round_id, streamKey=stream,
                count=len(records), parts=len(parts), bypassCache=bypass_cache, limit=0, concurrency=concurrency,
                inputDigest=digest([part["digest"] for part in parts]))
    if retry is not None:
        meta["retry"] = retry
    parts[0]["meta"] = meta
    conn.executemany("""INSERT INTO pi_v4_inbox(ticket_id,part_no,profile_id,binding_id,kind,
        created_at,payload_json,stream_key,round_id) VALUES(?,?,?,?,?,?,?,?,?)""",
        [(ticket, i, scope["profileId"], scope["bindingId"], "queued" if automatic else "input",
          now, encode(part, ordered=True), stream, round_id) for i, part in enumerate(parts)])
    if automatic:
        reason = "retry" if retry is not None else "arrival"
        for rid in dict.fromkeys(records):
            pos = differences.get(rid) if differences else None
            add_debt(conn, scope, rid, ticket, now, round_id=round_id,
                     input_digest=pos.input_digest if pos else None,
                     reason=(pos.skip or "difference") if pos else reason)
    else:
        insert_job(conn, ticket, dict(meta, config=config), initial_cursor(0))
    return ticket


def freeze_manifest(store, scope, records, config, *, bypass_cache=False, concurrency=16):
    with write(store) as conn:
        return enqueue(conn, scope, records, automatic=False, config=config, bypass_cache=bypass_cache,
                       concurrency=concurrency)


def receive(store, scope, ids):
    if not scope["bindingId"] or not ids or any(not isinstance(i, str) or not i.strip() for i in ids):
        raise ValueError("Automatic intake needs a binding and persistent IDs")
    with write(store) as conn:
        return enqueue(conn, scope, ids, automatic=True)


def add_debt(conn, scope, rid, ticket, now, *, round_id=None, input_digest=None, reason="arrival"):
    conn.execute("""INSERT INTO pi_v4_inbox(ticket_id,part_no,profile_id,binding_id,kind,created_at,
        payload_json,stream_key,record_id,round_id,job_id) VALUES(?,0,?,?,'debt',?,?,?,?,?,?)""",
        (new_id(), scope["profileId"], scope["bindingId"], now,
         encode(dict(inputDigest=input_digest, reason=reason)), digest(scope), rid, round_id, ticket))


def check_manifest(conn, ticket, kind):
    hashes = []
    meta = None
    count = 0
    for i, row in enumerate(conn.execute("""SELECT part_no,payload_json FROM pi_v4_inbox
        WHERE ticket_id=? AND kind=? ORDER BY part_no""", (ticket, kind))):
        part = json.loads(row["payload_json"])
        if i == 0:
            meta = part["meta"]
        if row["part_no"] != i or digest(part["values"], ordered=True) != part["digest"]:
            raise Conflict("Damaged manifest part")
        hashes.append(part["digest"])
        count += len(part["values"])
    if not meta or len(hashes) != meta["parts"] or count != meta["count"] or digest(hashes) != meta["inputDigest"]:
        raise Conflict("Incomplete manifest")
    return meta


def admit_next(store, profile_id, config):
    with write(store) as conn:
        ProductIntelStore._check_profile_maintenance_conn(conn, profile_id)
        row = conn.execute("""SELECT ticket_id FROM pi_v4_inbox WHERE profile_id=? AND kind='queued'
            AND part_no=0 ORDER BY created_at,ticket_id LIMIT 1""", (profile_id,)).fetchone()
        if row is None:
            return None
        ticket = row["ticket_id"]
        meta = check_manifest(conn, ticket, "queued")
        if meta["scope"]["profileId"] != profile_id or digest(meta["scope"]) != meta["streamKey"]:
            raise Conflict("Inbox scope mismatch")
        params = dict(meta, config=config)
        if "retry" in meta:
            # Preserve the frozen links across successors as the active redo map drains.
            params["redo"] = meta["retry"]["references"].copy()
        insert_job(conn, ticket, params, initial_cursor(0))
        conn.execute("UPDATE pi_v4_inbox SET kind='input' WHERE ticket_id=?", (ticket,))
        return ticket


def successor(conn, job_id, config):
    row = load_job(conn, job_id)
    if row["v4_next_job_id"]:
        return row["v4_next_job_id"]
    params = json.loads(row["job_params_json"])
    cursor = json.loads(row["resume_cursor_json"])
    if row["status"] not in ("paused", "cancelled", "failed") or row["v4_run_token"] or cursor.get("eof"):
        raise Conflict("Not resumable")
    if params["config"] != config:
        raise Conflict("Extraction configuration changed")
    if conn.execute("SELECT 1 FROM pi_v4_inbox WHERE job_id=? AND kind='execution'", (job_id,)).fetchone():
        raise Conflict("Unarchived attempts")
    if params["kind"] == "manifest":
        meta = check_manifest(conn, params["rootJobId"], "input")
        if any(params[k] != v for k, v in meta.items()):
            raise Conflict("Manifest changed")
    verify_owner(conn, job_id, params, cursor)
    next_id = new_id()
    params.pop("attempts", None)
    params.pop("requestCounts", None)
    params.update(attemptCount=0, failures=0)
    cursor.pop("reason", None)
    insert_job(conn, next_id, params, cursor, parent=job_id)
    if conn.execute("UPDATE pi_jobs SET v4_next_job_id=? WHERE id=? AND v4_next_job_id IS NULL",
                    (next_id, job_id)).rowcount != 1:
        raise Conflict("Successor already exists")
    if params["kind"] in ("catchup", "scan"):
        column = "scan_owner_id" if params["kind"] == "scan" else "owner_job_id"
        conn.execute(f"UPDATE pi_v4_streams SET {column}=? WHERE stream_key=?", (next_id, params["streamKey"]))
    return next_id


def resume(store, job_id, config):
    with write(store) as conn:
        return successor(conn, job_id, config)


def request_cancel(store, job_id):
    with write(store) as conn:
        row = load_job(conn, job_id)
        ProductIntelStore._check_profile_maintenance_conn(conn, row["profile_id"])
        if row["v4_next_job_id"] or row["status"] not in ("queued", "running", "paused"):
            raise Conflict("Not cancellable")
        conn.execute("""UPDATE pi_jobs SET cancel_requested=1,
            status=CASE WHEN status='running' THEN status ELSE 'cancelled' END,
            finished_at=CASE WHEN status='running' THEN NULL ELSE ? END WHERE id=?""", (utc_now_iso(), job_id))
