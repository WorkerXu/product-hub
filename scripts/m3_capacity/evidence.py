"""Offline evidence for merged M4 requests and exhausted M3 retries."""

import sqlite3
from collections import Counter, defaultdict
from contextlib import closing

from product_intel.replay_bundle import ReplayBundle
from product_intel.v4_attempts import RETRY_ROUNDS
from product_intel.v4_profile import _expand_branch_effective_attrs

from .source import read, sha


DEBT_QUERY = """SELECT DISTINCT record_id AS id, json_extract(payload_json, '$.reason') AS reason,
    json_extract(payload_json, '$.inputDigest') AS input_digest
    FROM pi_v4_inbox WHERE kind='debt' ORDER BY record_id, reason, input_digest"""


def visual_slots(path, expected):
    if not path.is_file():
        return {}
    if sha(path) != expected:
        raise ValueError("Frozen profile digest mismatch")
    profile = read(path)
    allowed = {}
    for branch in profile["branches"]:
        name = branch.get("routeCanonicalName") or branch["name"]
        attrs = _expand_branch_effective_attrs(profile["rootAttributes"], branch, branch["routeAttrCode"])
        allowed[name] = {
            a["code"] for a in attrs
            if not branch.get("terminal") and a.get("imagePolicy") == "on_missing"
            and not (a.get("parseConfig") or {}).get("textOnly")
        }
    return allowed


def visual_demand(planned, service, layers, allowed, bundle_path):
    # M3 may have a main image without ever sending it to the router. Use the
    # actual input snapshots (including no-image rows), not 4B request counts.
    images = {}
    if bundle_path and bundle_path.is_file():
        with closing(ReplayBundle.open_readonly(bundle_path, verify=True)) as bundle:
            images = {r["id"]: bool(r["images"]) for r in bundle.load_frozen_input_records() if "images" in r}
    by_category = defaultdict(Counter)
    slots = defaultdict(Counter)
    total = Counter()
    for row in planned["records"]:
        rid = row["id"]
        result = service.get(rid, {})
        category = result.get("category", "UNKNOWN")
        layer = layers[row["layer"]]
        has_image = images.get(rid, row.get("image", True))
        eligible = allowed.get(category)
        known = result.get("status") == "ok" and eligible is not None
        missing = set()
        if known and has_image:
            missing = eligible.intersection(result["slots"]).intersection(result["missing"] + result["absent"])
            slots[category].update(missing)
        # A failed text step never reached the visual decision. Budget one
        # potential request if the item is eventually resolved, not one per slot.
        reserve = int(has_image and not known)
        hit = int(bool(missing))
        counts = dict(n=1, images=int(has_image), merged=hit, unknown=reserve, image_from_plan=int(rid not in images))
        total.update(counts)
        by_category[category].update(counts)
        layer["V_population"] += 1
        layer["V_reserved"] += hit + reserve

    def rates(counts):
        n = counts["n"]
        return dict(counts, rate=counts["merged"] / n, upper_rate=(counts["merged"] + counts["unknown"]) / n)

    return dict(
        **rates(total),
        missing_profile=not allowed,
        categories={
            name: dict(
                **rates(counts),
                attributes={
                    code: dict(n=slots[name][code], rate=slots[name][code] / counts["n"])
                    for code in sorted(allowed.get(name, ()))
                },
            )
            for name, counts in by_category.items()
        },
    )


def exhausted_failures(folder, finish, retries, failures):
    """Only discount known terminal IDs from the *capacity* blocker, never the ledger."""
    manual = []
    persisted = {r["recordId"]: r for r in finish.get("manual", [])}
    for row in finish["failed"]:
        rid = row["id"]
        attempts = failures.get(rid, [])
        if "manual" in finish:
            # A scan or a callback can supply a redo without a harness retry event.
            state = persisted.get(rid)
            if not state or state["failureCount"] != RETRY_ROUNDS + 1:
                continue
            attempts = [a for a in attempts if a.get("inputDigest") == state["inputDigest"]]
        elif retries.get(rid) != set(range(1, RETRY_ROUNDS + 1)):
            continue  # Older recordings have only explicit retry rounds and archived calls.
        if len(attempts) != RETRY_ROUNDS + 1 or not attempts[0].get("inputDigest"):
            continue
        if len({a.get("inputDigest") for a in attempts}) != 1:
            continue
        errors = [a["errorType"] for a in attempts]
        manual.append(dict(id=rid, input_digest=attempts[0]["inputDigest"], errors=errors,
                           failure_count=len(attempts), last_error=persisted.get(rid, {}).get("lastError", errors[-1])))

    debt = finish["debt"]
    pending = len(finish["failed"]) != len(manual)
    if manual and debt["n"]:
        items = debt.get("items")
        db = folder / "store" / "product_intel.db"
        if items is None and db.is_file():
            # Pre-fix sealed segments logged only a count. Equal counts alone
            # do not prove that the outstanding IDs belong to these failures.
            with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
                conn.row_factory = sqlite3.Row
                items = [dict(r) for r in conn.execute(DEBT_QUERY)]
        expected = {r["id"]: r["input_digest"] for r in manual}
        items = items or []
        if {r["id"] for r in items} != expected.keys() or debt["n"] != len(manual):
            pending = True
        for item in items:
            # A moved, unknown or uncommitted position can share a failed ID.
            if item["reason"] not in ("arrival", "retry", "failed", "difference"):
                pending = True
            if item["reason"] == "difference" and not item["input_digest"]:
                pending = True
            if item["input_digest"] and expected.get(item["id"]) != item["input_digest"]:
                pending = True
    elif debt["n"]:
        pending = True
    return dict(manual=manual, pending=pending)
