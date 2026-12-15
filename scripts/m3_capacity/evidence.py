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


def visual_funnel_and_pv(
    planned,
    first_attempts,
    all_attempts,
    applied_by_rid,
    layers,
    allowed_cells,
    bundle_path,
):
    """M4 §11.2 formal visual accounting: first-attempt pV denominator, redo load, and 15-cell funnel."""
    images = {}
    if bundle_path and bundle_path.is_file():
        with closing(ReplayBundle.open_readonly(bundle_path, verify=True)) as bundle:
            for r in bundle.load_frozen_input_records():
                if "effectiveImages" in r:
                    images[r["id"]] = bool(r["effectiveImages"])
                elif "images" in r:
                    images[r["id"]] = bool(r["images"])

    first_total = Counter()
    by_category = defaultdict(Counter)
    image_stats = Counter()
    cells = {}
    for cat, codes in sorted((allowed_cells or {}).items()):
        for code in sorted(codes):
            cells[f"{cat}.{code}"] = dict(
                category=cat,
                attr=code,
                category_ok=0,
                missing_before_visual=0,
                eligible=0,
                quality_passed=0,
                sent=0,
                answered=0,
                applied=0,
                admission_reasons=Counter(),
                visual_reasons=Counter(),
                projection_reasons=Counter(),
            )

    for row in planned.get("records", []):
        rid = row["id"]
        layer = layers[row["layer"]]
        first = first_attempts.get(rid)
        has_image = images.get(rid, row.get("image", True))
        image_from_plan = int(rid not in images)
        calls = (first or {}).get("calls") or {}
        v_sent = int(bool(calls.get("calls9bVisual")))
        status = (first or {}).get("status")
        failed_step = (first or {}).get("failed_step")
        # Items that failed before reaching visual decision and have an image are budgeted
        # in the sensitivity upper bound (at most 1 V per item).
        unknown_imaged = int(
            bool(has_image)
            and (first is None or (status == "failed" and failed_step in ("route", "text_extract", "image_fetch", None, "unknown")))
        )
        first_total.update(
            n=1,
            images=int(bool(has_image)),
            v_sent=v_sent,
            unknown_imaged=unknown_imaged,
            image_from_plan=image_from_plan,
        )
        layer["first_n"] += 1
        layer["first_V"] += v_sent
        layer["first_V_unknown_imaged"] += unknown_imaged
        layer["first_R_text"] += int(calls.get("calls4bText", 0))
        layer["first_R_image"] += int(calls.get("calls4bImage", 0))
        layer["first_T"] += int(calls.get("calls9bText", 0))

        if not first:
            continue
        vis = first.get("visual") or {}
        img_audit = vis.get("image") or {}
        img_status = img_audit.get("status")
        if img_status:
            image_stats[f"status:{img_status}"] += 1
        if img_audit.get("first_use"):
            image_stats[f"first_use:{img_audit['first_use']}"] += 1
        if img_audit.get("reused"):
            image_stats["reused"] += 1
        v_stage = vis.get("stage")
        if v_stage:
            image_stats[f"stage:{v_stage}"] += 1

        cat = first.get("category", "UNKNOWN")
        by_category[cat].update(n=1, images=int(bool(has_image)), v_sent=v_sent, unknown_imaged=unknown_imaged)
        if status != "ok" or cat not in (allowed_cells or {}):
            continue
        v_slots = vis.get("slots") or {}
        applied_map = applied_by_rid.get(rid) or {}
        missing_set = set(first.get("missing") or ()) | set(first.get("absent") or ())
        for code in sorted(allowed_cells[cat]):
            cell = cells[f"{cat}.{code}"]
            cell["category_ok"] += 1
            slot = v_slots.get(code) or {}
            is_eligible = bool(slot.get("eligible"))
            is_missing = code in missing_set or is_eligible
            if is_missing:
                cell["missing_before_visual"] += 1
            if slot.get("reason"):
                cell["admission_reasons"][slot["reason"]] += 1
            if is_eligible:
                cell["eligible"] += 1
                if v_stage in ("visual", "completed") or v_sent:
                    cell["quality_passed"] += 1
                if v_sent:
                    cell["sent"] += 1
                    if slot.get("accepted"):
                        cell["answered"] += 1
                        app_info = applied_map.get(code) or {}
                        if app_info.get("applied"):
                            cell["applied"] += 1
                        if app_info.get("projection_reason"):
                            cell["projection_reasons"][app_info["projection_reason"]] += 1
            if slot.get("visual_reason"):
                cell["visual_reasons"][slot["visual_reason"]] += 1

    # Separate redo load from first-attempt pV denominator.
    redo_load = Counter()
    seen_first = set()
    for e in all_attempts:
        rid = e.get("id")
        if rid not in seen_first:
            seen_first.add(rid)
            continue
        c = e.get("calls") or {}
        redo_load["attempts"] += 1
        redo_load["R_text"] += int(c.get("calls4bText", 0))
        redo_load["R_image"] += int(c.get("calls4bImage", 0))
        redo_load["T"] += int(c.get("calls9bText", 0))
        redo_load["V"] += int(c.get("calls9bVisual", 0))

    n_first = first_total["n"]
    p_v = first_total["v_sent"] / n_first if n_first else None
    p_v_upper = (first_total["v_sent"] + first_total["unknown_imaged"]) / n_first if n_first else None

    for cell in cells.values():
        cell["admission_reasons"] = dict(cell["admission_reasons"])
        cell["visual_reasons"] = dict(cell["visual_reasons"])
        cell["projection_reasons"] = dict(cell["projection_reasons"])

    return dict(
        first_attempt=dict(
            **first_total,
            pV=p_v,
            pV_upper=p_v_upper,
        ),
        redo_load=dict(redo_load),
        image_stats=dict(image_stats),
        missing_profile=not allowed_cells,
        categories={
            cat: dict(
                **cnt,
                pV=cnt["v_sent"] / cnt["n"] if cnt["n"] else None,
                pV_upper=(cnt["v_sent"] + cnt["unknown_imaged"]) / cnt["n"] if cnt["n"] else None,
            )
            for cat, cnt in sorted(by_category.items())
        },
        cells=cells,
    )
