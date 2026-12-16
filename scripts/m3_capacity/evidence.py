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
    *,
    attempt_signals=None,
    applied_by_version=None,
):
    """M4 §11.2 formal visual accounting: first-attempt pV denominator, redo load, and 15-cell funnel.

    - Separates distinct input versions `(record_id, input_digest)` so a rewritten input version
      counts as a fresh first attempt rather than a redo of an older version.
    - Never treats a technical failure after V was sent (e.g. transport error, 503, schema_error,
      or uncommitted abort) as `v_sent = 0` or `sent = 0`.
    - Explicitly separates `model_answered`, `answered` (CPU-accepted visual answer), `applied`
      (adopted after M2 text projection), and `not_applied` (shadowed/blocked at projection).
    """
    images = {}
    bundle_audit = None
    if bundle_path and bundle_path.is_file():
        with closing(ReplayBundle.open_readonly(bundle_path, verify=True)) as bundle:
            for r in bundle.load_frozen_input_records():
                if "effectiveImages" in r:
                    images[r["id"]] = bool(r["effectiveImages"])
                elif "images" in r:
                    images[r["id"]] = bool(r["images"])
            conn = bundle._open_ro()
            has_va = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='visual_attempts'"
            ).fetchone()
            va_total = va_finished = va_uncommitted = 0
            if has_va:
                row_va = conn.execute(
                    "SELECT COUNT(*) AS n, SUM(CASE WHEN finished_at IS NOT NULL THEN 1 ELSE 0 END) AS fin "
                    "FROM visual_attempts"
                ).fetchone()
                va_total = int(row_va["n"] or 0)
                va_finished = int(row_va["fin"] or 0)
                va_uncommitted = va_total - va_finished
            bundle_audit = dict(
                has_visual_run="visual_run" in (bundle.manifest or {}),
                visual_history_sha256=(bundle.manifest or {}).get("visual_history_sha256"),
                visual_attempts_total=va_total,
                visual_attempts_finished=va_finished,
                visual_attempts_uncommitted=va_uncommitted,
            )

    # Normalize `first_attempts` to per-rid ordered list of `(version_key, entry)` so both
    # legacy `dict[rid, entry]` and version-aware `dict[(rid, input_digest), entry]` work cleanly.
    versions_by_rid = defaultdict(list)
    for k, entry in (first_attempts or {}).items():
        if isinstance(k, tuple) and len(k) == 2:
            rid_k, dig_k = k
        else:
            rid_k = k
            dig_k = (entry or {}).get("input_digest")
        versions_by_rid[rid_k].append(((rid_k, dig_k), entry))

    signals = attempt_signals or {}
    applied_ver_map = applied_by_version or {}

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
                visual_failed=0,
                model_answered=0,
                answered=0,
                applied=0,
                not_applied=0,
                admission_reasons=Counter(),
                visual_reasons=Counter(),
                projection_reasons=Counter(),
            )

    planned_records = planned.get("records", [])
    planned_ids = {r["id"] for r in planned_records}
    distinct_versions = 0
    for row in planned_records:
        rid = row["id"]
        layer = layers[row["layer"]]
        ver_entries = versions_by_rid.get(rid) or [((rid, None), None)]
        has_image = images.get(rid, row.get("image", True))
        image_from_plan = int(rid not in images)

        for ver_key, first in ver_entries:
            distinct_versions += 1
            att_no = (first or {}).get("attempt")
            sig = signals.get((rid, att_no)) if att_no is not None else (signals.get((rid, 1)) or {})
            sig = sig or {}
            calls = (first or {}).get("calls") or {}
            v_sent = int(
                bool(calls.get("calls9bVisual"))
                or bool(sig.get("V_sent"))
                or bool(sig.get("visual_sent"))
            )
            r_text = max(int(calls.get("calls4bText", 0)), int(sig.get("R_text_sent", 0)))
            r_img = max(int(calls.get("calls4bImage", 0)), int(sig.get("R_image_sent", 0)))
            t_sent = max(int(calls.get("calls9bText", 0)), int(sig.get("T_sent", 0)))
            status = (first or {}).get("status") or ("uncommitted_prefix" if sig else None)
            failed_step = (first or {}).get("failed_step")
            # Items that failed BEFORE reaching V (and never sent V) with an image are budgeted
            # in the sensitivity upper bound (at most 1 V per item). Never double-count if V was sent!
            failed_before_v = (
                (first is None and not v_sent)
                or (
                    status != "ok"
                    and not v_sent
                    and failed_step in ("route", "text_extract", "image_fetch", None, "unknown", "uncommitted_prefix")
                )
            )
            unknown_imaged = int(bool(has_image) and failed_before_v)
            first_total.update(
                n=1,
                images=int(bool(has_image)),
                v_sent=v_sent,
                v_failed=int(bool(v_sent) and status != "ok"),
                unknown_imaged=unknown_imaged,
                image_from_plan=image_from_plan,
            )
            layer["first_n"] += 1
            layer["first_V"] += v_sent
            layer["first_V_unknown_imaged"] += unknown_imaged
            layer["first_R_text"] += r_text
            layer["first_R_image"] += r_img
            layer["first_T"] += t_sent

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
            funnel_cat = first.get("routed_category") if (cat == "FAILED" and first.get("routed_category")) else cat
            by_category[funnel_cat].update(
                n=1, images=int(bool(has_image)), v_sent=v_sent, unknown_imaged=unknown_imaged
            )
            if funnel_cat not in (allowed_cells or {}):
                continue
            v_slots = vis.get("slots") or {}
            eligible_codes = set(vis.get("eligible_codes") or ())
            if status != "ok" and not v_slots and not eligible_codes:
                continue
            applied_map = (
                (applied_ver_map.get(ver_key) if ver_key in applied_ver_map else applied_by_rid.get(rid))
                if status == "ok"
                else {}
            ) or {}
            missing_set = set(first.get("missing") or ()) | set(first.get("absent") or ())
            for code in sorted(allowed_cells[funnel_cat]):
                cell = cells[f"{funnel_cat}.{code}"]
                if status == "ok":
                    cell["category_ok"] += 1
                slot = v_slots.get(code) or {}
                is_eligible = bool(slot.get("eligible")) or (code in eligible_codes)
                is_missing = code in missing_set or is_eligible
                if is_missing:
                    cell["missing_before_visual"] += 1
                if slot.get("reason"):
                    cell["admission_reasons"][slot["reason"]] += 1
                if is_eligible:
                    cell["eligible"] += 1
                    passed_quality = (v_stage in ("visual", "completed") or bool(v_sent)) and v_stage not in (
                        "no_image",
                        "size_gate_skipped",
                        "low_sharpness",
                        "image_fetch",
                        "images_disabled",
                        "completion_disabled",
                    )
                    if passed_quality:
                        cell["quality_passed"] += 1
                    if v_sent:
                        cell["sent"] += 1
                        if status != "ok":
                            cell["visual_failed"] += 1
                            err_reason = first.get("error") or vis.get("error_type") or "visual_failed"
                            cell["visual_reasons"][err_reason] += 1
                        else:
                            cand = slot.get("candidate")
                            v_reason = slot.get("visual_reason")
                            if slot.get("accepted") or (
                                cand is not None
                                and v_reason
                                not in (
                                    "abstain_token",
                                    "no_image",
                                    "low_sharpness",
                                    "size_gate_skipped",
                                    "images_disabled",
                                    "completion_disabled",
                                    None,
                                )
                            ):
                                cell["model_answered"] += 1
                            if slot.get("accepted"):
                                cell["answered"] += 1
                                app_info = applied_map.get(code) or {}
                                if app_info.get("applied"):
                                    cell["applied"] += 1
                                else:
                                    cell["not_applied"] += 1
                                    cell["projection_reasons"][
                                        app_info.get("projection_reason") or "not_applied"
                                    ] += 1
                if slot.get("visual_reason"):
                    cell["visual_reasons"][slot["visual_reason"]] += 1

    # Separate redo load from first-attempt pV denominator using `(rid, input_digest)` version keys
    # so a new input version of the same ID is NOT misclassified as a redo!
    redo_load = Counter()
    seen_first = set()
    counted_signal_attempts = set()
    for e in all_attempts:
        rid = e.get("id")
        ver_key = (rid, e.get("input_digest"))
        att_no = e.get("attempt")
        if att_no is not None:
            counted_signal_attempts.add((rid, att_no))
        if ver_key not in seen_first:
            seen_first.add(ver_key)
            continue
        c = e.get("calls") or {}
        sig = signals.get((rid, att_no)) if att_no is not None else {}
        sig = sig or {}
        redo_load["attempts"] += 1
        redo_load["R_text"] += max(int(c.get("calls4bText", 0)), int(sig.get("R_text_sent", 0)))
        redo_load["R_image"] += max(int(c.get("calls4bImage", 0)), int(sig.get("R_image_sent", 0)))
        redo_load["T"] += max(int(c.get("calls9bText", 0)), int(sig.get("T_sent", 0)))
        redo_load["V"] += max(int(c.get("calls9bVisual", 0)), int(sig.get("V_sent", 0)))

    # Account for uncommitted/aborted attempts that emitted `send`/`receipt` without ever reaching `complete`.
    for (rid, att_no), sig in sorted(signals.items()):
        if (rid, att_no) in counted_signal_attempts:
            continue
        ver_key = (rid, sig.get("input_digest"))
        if ver_key not in seen_first:
            seen_first.add(ver_key)
            continue
        redo_load["attempts"] += 1
        redo_load["uncommitted_attempts"] += 1
        redo_load["R_text"] += int(sig.get("R_text_sent", 0))
        redo_load["R_image"] += int(sig.get("R_image_sent", 0))
        redo_load["T"] += int(sig.get("T_sent", 0))
        redo_load["V"] += int(sig.get("V_sent", 0))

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
            distinct_ids=len(planned_ids),
            distinct_versions=distinct_versions,
            new_input_versions=max(0, distinct_versions - len(planned_ids)),
            pV=p_v,
            pV_upper=p_v_upper,
        ),
        redo_load=dict(redo_load),
        image_stats=dict(image_stats),
        bundle_audit=bundle_audit,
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
