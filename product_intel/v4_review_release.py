"""V4 M2 Phase C review decisions, immutable release publishing, in-place delta recomputation, and rollback.

Implements M2 design §§6.2 & 6.3:
- Batch decisions (`submit_review_decisions`): approve / reject / assign target concept with
  operator, reason, idempotency key, conflict checks, brand-scope/protected-feature validation,
  and audit trail in `pi_jobs`.
- Release publication (`publish_review_release`): freezes approved decisions (or explicit release
  snapshot) into an immutable `pi_v4_release` row, pauses normal reads/writes on the profile via
  `pi_profiles.maintenance_job_id`, diffs old vs new snapshots, locates all affected items
  (retired/redirected alias observations + new-rule matches over bound fields/OOV including prior
  MISSING items), recomputes in 32-item chunks through the unified `commit_v4_chunk` ledger writer,
  reconciles directory/0-hit items, runs full bidirectional A10 audit, and atomically flips
  `active_release_id` + clears `maintenance_job_id`.
- Rollback (`rollback_review_release`): reverse delta recomputation to any historical release of
  the same profile using the exact same chunked writer and A10 audit, preserving all historical
  releases and original candidate decisions.
- Crash / mid-recompute failure recovery: failed publish/rollback leaves `maintenance_job_id` set
  and `active_release_id` unchanged; retrying publish or invoking rollback computes the union
  affected scope and reconciles cleanly against current actual DB memberships.
- Full-CPU rebuild equivalence verifier (`verify_release_equivalence_against_full_rebuild`) for
  zero-drift A10 and member/count parity checks.
"""

from __future__ import annotations

from collections import defaultdict
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import time
from typing import Any, Callable, Mapping
import uuid

from geefox_actuator.models.events import utc_now_iso
from product_intel.store import ProductIntelStore, ProfileMaintenanceError
from product_intel.v4_grouping import (
    _attr_granularity,
    _passes_protected_feature_guard,
    apply_v4_m2_grouping,
    normalize_oov_evidence_surface,
    restore_m1_base_attributes,
)
from product_intel.v4_ledger import (
    DEFAULT_MAX_CHUNK_SIZE,
    commit_v4_chunk,
    extract_persisted_group_ids,
)
from product_intel.v4_m2_release import (
    KEY_ENCODING_VERSION,
    RELEASE_SCHEMA_VERSION,
    CompiledM2Release,
    V4M2ReleaseError,
    build_base_m2_release_from_lexicon,
    compile_m2_release,
    format_scope_key,
)
from product_intel.v4_profile import CompiledV4Profile, load_v4_profile_from_store
from tools.attr_eval.adapter_product_intel import (
    export_ledger_snapshot_from_sqlite,
    is_legal_alias_group_scope,
)
from tools.attr_eval.score import score_a10


class ReviewNotFoundError(KeyError):
    """Raised when a profile, candidate, or release cannot be found (HTTP 404)."""


class ReviewConflictError(ValueError):
    """Raised on idempotency mismatch, stale baseReleaseId, multi-target conflict, or active maintenance (HTTP 409)."""


class ReviewValidationError(ValueError):
    """Raised when review decision or release parameters fail semantic validation (HTTP 422)."""


class ReviewEquivalenceError(RuntimeError):
    """Raised when `--verify-equivalence` detects drift against full CPU rebuild."""

    def __init__(self, message: str, *, report: dict[str, Any]) -> None:
        super().__init__(message)
        self.report = report
        self.equivalence_check = dict(report.get("equivalenceCheck") or {})


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _sha256_json(obj: Any) -> str:
    return hashlib.sha256(_canonical_json(obj).encode("utf-8")).hexdigest()


def _safe_json_loads(raw: Any, default: Any) -> Any:
    if raw is None:
        return default
    if not isinstance(raw, str):
        return raw
    s = raw.strip()
    if not s:
        return default
    try:
        return json.loads(s)
    except Exception:
        return default


def _load_compiled_profile(store: ProductIntelStore, profile_id: str, compiled: CompiledV4Profile | None) -> CompiledV4Profile:
    if compiled is not None and compiled.profile_id == profile_id:
        return compiled
    try:
        return load_v4_profile_from_store(store, profile_id)
    except KeyError as exc:
        raise ReviewNotFoundError(f"Profile not found: {profile_id}") from exc


def _compile_stored_release(
    store: ProductIntelStore,
    release_id: str,
    *,
    compiled: CompiledV4Profile,
    expected_profile_id: str | None = None,
) -> CompiledM2Release:
    rel_row = store.get_v4_release(release_id)
    if rel_row is None:
        raise ReviewNotFoundError(f"Release not found: {release_id}")
    if expected_profile_id and rel_row["profileId"] != expected_profile_id:
        raise ReviewValidationError(
            f"Release '{release_id}' belongs to profile '{rel_row['profileId']}', not '{expected_profile_id}'."
        )
    snap = dict(rel_row.get("snapshot") or {})
    if not snap.get("releaseId"):
        snap["releaseId"] = rel_row["releaseId"]
    # Choose lexicon: if snapshot specifies lexiconDir or matches compiled lexicon, compile cleanly
    lex_override = None
    snap_lex_sha = str(snap.get("lexiconManifestSha256") or "").strip()
    if not snap.get("lexiconDir") and compiled.lexicon is not None:
        if not snap_lex_sha or compiled.lexicon.manifest_sha256 == snap_lex_sha:
            lex_override = compiled.lexicon
    return compile_m2_release(snap, lexicon=lex_override, profile=compiled)


def _load_active_or_base_release(
    store: ProductIntelStore,
    *,
    compiled: CompiledV4Profile,
    active_release_id: str | None,
    m2_release: CompiledM2Release | None = None,
) -> CompiledM2Release:
    if m2_release is not None:
        return m2_release
    if active_release_id:
        rel_row = store.get_v4_release(active_release_id)
        if rel_row is not None:
            return _compile_stored_release(
                store,
                active_release_id,
                compiled=compiled,
                expected_profile_id=compiled.profile_id,
            )
    if compiled.lexicon is None:
        raise ReviewValidationError(f"Profile '{compiled.profile_id}' has no public lexicon configured.")
    return build_base_m2_release_from_lexicon(compiled.lexicon, profile=compiled)


# ----------------------------------------------------------------------
# Action 2: POST /review/decisions
# ----------------------------------------------------------------------

def submit_review_decisions(
    store: ProductIntelStore,
    *,
    profile_id: str,
    candidate_ids: list[str],
    action: str,
    operator: str,
    reason: str,
    idempotency_key: str,
    target_concept_id: str | None = None,
    rule_kind: str | None = None,
    applicable_categories: list[str] | None = None,
    allowed_fields: list[str] | None = None,
    base_release_id: str | None = None,
    compiled: CompiledV4Profile | None = None,
    m2_release: CompiledM2Release | None = None,
) -> dict[str, Any]:
    """Batch approve, reject, or assign target concepts for review candidates with idempotency & audit trail."""
    clean_action = str(action or "").strip().lower()
    if clean_action not in ("approve", "reject", "assign"):
        raise ReviewValidationError(f"Unsupported decision action: {action!r}; expected 'approve', 'reject', or 'assign'.")
    clean_op = str(operator or "").strip()
    clean_reason = str(reason or "").strip()
    clean_idem = str(idempotency_key or "").strip()
    if not clean_op:
        raise ReviewValidationError("Decision requires non-empty 'operator'.")
    if not clean_reason:
        raise ReviewValidationError("Decision requires non-empty 'reason'.")
    if not clean_idem:
        raise ReviewValidationError("Decision requires non-empty 'idempotencyKey'.")

    ordered_cids = list(dict.fromkeys(str(c).strip() for c in (candidate_ids or []) if str(c or "").strip()))
    if not ordered_cids:
        raise ReviewValidationError("Decision requires at least one candidateId.")

    clean_target = str(target_concept_id or "").strip() or None
    if clean_action == "assign" and not clean_target:
        raise ReviewValidationError("Action 'assign' requires explicit 'targetConceptId'.")
    if clean_action == "reject" and clean_target:
        raise ReviewValidationError("Action 'reject' must not specify 'targetConceptId'.")

    clean_rk = str(rule_kind or "").strip().lower() or None
    if clean_rk and clean_rk not in ("official", "synonym", "nickname"):
        raise ReviewValidationError(f"Invalid ruleKind={rule_kind!r}.")

    eff_cats = sorted({str(c).strip() for c in (applicable_categories or []) if str(c).strip()})
    eff_fields = sorted({str(f).strip() for f in (allowed_fields or []) if str(f).strip()})
    clean_base_rel = str(base_release_id or "").strip() or None

    req_fingerprint = _sha256_json(
        {
            "profileId": profile_id,
            "candidateIds": sorted(ordered_cids),
            "action": clean_action,
            "targetConceptId": clean_target,
            "ruleKind": clean_rk,
            "applicableCategories": eff_cats,
            "allowedFields": eff_fields,
            "baseReleaseId": clean_base_rel,
            "operator": clean_op,
        }
    )

    comp = _load_compiled_profile(store, profile_id, compiled)
    now = utc_now_iso()

    with store._lock, closing(store._connect()) as conn, conn:
        prow = conn.execute(
            "SELECT id, active_release_id, maintenance_job_id FROM pi_profiles WHERE id = ?",
            (profile_id,),
        ).fetchone()
        if prow is None:
            raise ReviewNotFoundError(f"Profile not found: {profile_id}")
        if prow["maintenance_job_id"]:
            raise ProfileMaintenanceError(profile_id, str(prow["maintenance_job_id"]))
        active_rel_id = prow["active_release_id"]

        # 1. Idempotency check in pi_jobs
        prev_job = conn.execute(
            """
            SELECT id, job_params_json FROM pi_jobs
            WHERE profile_id = ? AND dataset_name = 'v4_review_decision' AND rule_id = ?
            LIMIT 1
            """,
            (profile_id, clean_idem),
        ).fetchone()
        if prev_job is not None:
            prev_params = _safe_json_loads(prev_job["job_params_json"], {})
            if prev_params.get("requestFingerprint") == req_fingerprint:
                saved_res = dict(prev_params.get("decisionResult") or {})
                saved_res["idempotentReplay"] = True
                return saved_res
            raise ReviewConflictError(
                f"Idempotency key '{clean_idem}' was already used with a different decision payload."
            )

        # 2. Validate baseReleaseId if supplied
        if clean_base_rel and active_rel_id and clean_base_rel != str(active_rel_id):
            raise ReviewConflictError(
                f"Stale baseReleaseId '{clean_base_rel}'; profile active release is '{active_rel_id}'."
            )

        # 3. Fetch and verify candidate ownership
        ph = ",".join("?" for _ in ordered_cids)
        rows = conn.execute(
            f"SELECT * FROM pi_v4_review_candidate WHERE id IN ({ph})",
            ordered_cids,
        ).fetchall()
        by_id = {str(r["id"]): store._row_to_review_candidate(r) for r in rows}
        missing_cids = [cid for cid in ordered_cids if cid not in by_id]
        if missing_cids:
            raise ReviewNotFoundError(f"Review candidate(s) not found: {missing_cids[:10]}")
        wrong_prof = [cid for cid in ordered_cids if by_id[cid]["profileId"] != profile_id]
        if wrong_prof:
            raise ReviewValidationError(f"Candidate(s) do not belong to profile '{profile_id}': {wrong_prof[:10]}")

        # 4. Load active release for lexicon/equivalence/protection validation
        rel = _load_active_or_base_release(
            store,
            compiled=comp,
            active_release_id=str(active_rel_id) if active_rel_id else None,
            m2_release=m2_release,
        )
        lex = rel.lexicon

        # Pre-load existing approved unpublished candidates for same-key conflict detection
        existing_approved_by_key: dict[tuple[str, str, str], tuple[str, str]] = {}
        for erow in conn.execute(
            """
            SELECT id, attr_code, brand_scope, normalized_surface, target_concept_id
            FROM pi_v4_review_candidate
            WHERE profile_id = ? AND review_status = 'approved' AND decided_release_id IS NULL
              AND target_concept_id IS NOT NULL
            """,
            (profile_id,),
        ).fetchall():
            if str(erow["id"]) in by_id:
                continue
            k = (str(erow["attr_code"]), str(erow["brand_scope"] or ""), str(erow["normalized_surface"]))
            existing_approved_by_key[k] = (str(erow["id"]), str(erow["target_concept_id"]))

        # 5. Validate every candidate decision
        updates: list[tuple[Any, ...]] = []
        batch_key_targets: dict[tuple[str, str, str], str] = {}
        updated_count = 0
        unchanged_count = 0
        resolved_targets: list[str] = []

        for cid in ordered_cids:
            cand = by_id[cid]
            attr_code = cand["attrCode"]
            brand_scope = cand["brandScope"]
            norm_surf = cand["normalizedSurface"]
            raw_surf = cand["rawSurface"]

            if clean_action == "reject":
                new_status = "rejected"
                new_target_cid: str | None = None
                new_target_name: str | None = None
                new_rk: str | None = None
                new_cats: list[str] = []
                new_fields: list[str] = []
            else:
                raw_t = clean_target or cand.get("targetConceptId") or cand.get("suggestedTargetConceptId")
                if not raw_t:
                    raise ReviewValidationError(
                        f"Candidate '{cid}' ({attr_code}/{norm_surf}) has no targetConceptId and no suggestedTargetConceptId."
                    )
                rep_cid = rel.resolve_representative_concept_id(str(raw_t))
                ent = lex.concepts.get(rep_cid) if rep_cid else None
                if not rep_cid or ent is None:
                    raise ReviewValidationError(
                        f"Candidate '{cid}' targetConceptId '{raw_t}' does not exist in lexicon {lex.version}."
                    )
                if attr_code not in ent.attributes:
                    raise ReviewValidationError(
                        f"Candidate '{cid}' cross-attribute target: attr='{attr_code}' not in concept '{rep_cid}' attrs={ent.attributes}."
                    )

                # Brand-scope & granularity check from compiled profile + lexicon concept
                attr_requires_brand = bool(ent.brand_scopes) or ent.requires_brand_scope
                granularity = "coarse"
                for br in comp.branches_by_category.values():
                    adef = br.effective_attrs_by_code.get(attr_code)
                    if adef is not None:
                        if "brand" in (adef.get("scopeAttrCodes") or []):
                            attr_requires_brand = True
                        granularity = _attr_granularity(adef)
                        break

                rep_brand = rel.resolve_representative_concept_id(brand_scope) if brand_scope else ""
                target_brands = {rel.resolve_representative_concept_id(b) or b for b in ent.brand_scopes}
                if attr_requires_brand:
                    if not rep_brand:
                        raise ReviewValidationError(
                            f"Candidate '{cid}' for brand-scoped attribute '{attr_code}' cannot be approved without brandScope."
                        )
                    if target_brands and rep_brand not in target_brands:
                        raise ReviewValidationError(
                            f"Candidate '{cid}' brandScope '{rep_brand}' mismatches target '{rep_cid}' brand_scopes={sorted(target_brands)}."
                        )
                elif not rep_brand and rel.is_surface_brand_only(attr_code, norm_surf):
                    raise ReviewValidationError(
                        f"Candidate '{cid}' surface '{raw_surf}' is brand-only and cannot be approved without brandScope."
                    )

                # Protected feature & hierarchy collapse guard
                extra_pf = rel.protected_feature_res.get(attr_code, ())
                if not _passes_protected_feature_guard(
                    attr_code=attr_code,
                    granularity=granularity,
                    raw_surface=raw_surf or norm_surf,
                    target_concept_id=rep_cid,
                    m2_release=rel,
                    extra_res=extra_pf,
                ):
                    raise ReviewValidationError(
                        f"Candidate '{cid}' ('{raw_surf}' -> '{rep_cid}') violated protected-feature or hierarchy guard."
                    )

                ukey = (attr_code, rep_brand, norm_surf)
                prev_in_batch = batch_key_targets.get(ukey)
                if prev_in_batch is not None and prev_in_batch != rep_cid:
                    raise ReviewConflictError(
                        f"Conflicting targets within batch for {ukey}: '{prev_in_batch}' vs '{rep_cid}'."
                    )
                batch_key_targets[ukey] = rep_cid

                prev_existing = existing_approved_by_key.get(ukey)
                if prev_existing is not None and prev_existing[1] != rep_cid:
                    raise ReviewConflictError(
                        f"Candidate '{cid}' conflicts with already-approved unpublished candidate "
                        f"'{prev_existing[0]}' for {ukey}: '{prev_existing[1]}' vs '{rep_cid}'."
                    )

                new_status = "approved"
                new_target_cid = rep_cid
                new_target_name = ent.canonical_label
                new_rk = clean_rk or cand.get("ruleKind") or cand.get("suggestedRuleKind") or ("nickname" if rep_brand else "synonym")
                new_cats = list(eff_cats)
                new_fields = list(eff_fields)
                resolved_targets.append(rep_cid)

            same_state = (
                cand["reviewStatus"] == new_status
                and cand.get("targetConceptId") == new_target_cid
                and (cand.get("ruleKind") or None) == new_rk
                and sorted(cand.get("applicableCategories") or []) == new_cats
                and sorted(cand.get("allowedFields") or []) == new_fields
            )
            if cand.get("decidedReleaseId") is not None:
                if not same_state:
                    raise ReviewConflictError(
                        f"Candidate '{cid}' was already published in release '{cand['decidedReleaseId']}' and cannot be altered."
                    )
                unchanged_count += 1
                continue

            if same_state and cand.get("decidedAt") is not None:
                unchanged_count += 1
                continue

            updated_count += 1
            updates.append(
                (
                    new_status,
                    new_target_cid,
                    new_target_name,
                    new_rk,
                    json.dumps(new_cats, ensure_ascii=False, separators=(",", ":")),
                    json.dumps(new_fields, ensure_ascii=False, separators=(",", ":")),
                    clean_op,
                    clean_reason,
                    clean_idem,
                    clean_base_rel or (str(active_rel_id) if active_rel_id else None),
                    now,
                    now,
                    cid,
                )
            )

        if updates:
            conn.executemany(
                """
                UPDATE pi_v4_review_candidate
                SET review_status = ?,
                    target_concept_id = ?,
                    target_canonical_name = ?,
                    rule_kind = ?,
                    applicable_categories_json = ?,
                    allowed_fields_json = ?,
                    decision_operator = ?,
                    decision_reason = ?,
                    decision_idempotency_key = ?,
                    decision_base_release_id = ?,
                    decided_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                updates,
            )

        decision_job_id = f"pijob_{uuid.uuid4().hex[:10]}"
        eff_target_out = (
            resolved_targets[0]
            if resolved_targets and len(set(resolved_targets)) == 1
            else clean_target
        )
        decision_result: dict[str, Any] = {
            "jobId": decision_job_id,
            "profileId": profile_id,
            "action": clean_action,
            "targetConceptId": eff_target_out,
            "operator": clean_op,
            "reason": clean_reason,
            "idempotencyKey": clean_idem,
            "baseReleaseId": clean_base_rel or (str(active_rel_id) if active_rel_id else None),
            "processedCount": len(ordered_cids),
            "updatedCount": updated_count,
            "unchangedCount": unchanged_count,
            "idempotentReplay": False,
            "candidateIds": ordered_cids,
            "decidedAt": now,
        }
        job_params = {
            "operation": "review_decision",
            "requestFingerprint": req_fingerprint,
            "operator": clean_op,
            "reason": clean_reason,
            "idempotencyKey": clean_idem,
            "baseReleaseId": decision_result["baseReleaseId"],
            "action": clean_action,
            "targetConceptId": eff_target_out,
            "candidateIds": ordered_cids,
            "decidedAt": now,
            "decisionResult": decision_result,
        }
        conn.execute(
            """
            INSERT INTO pi_jobs (
                id, profile_id, dataset_name, rule_id, trigger_source, status,
                total, processed, succeeded, failed, job_params_json,
                started_at, finished_at, created_at
            ) VALUES (?, ?, 'v4_review_decision', ?, 'review_api', 'completed', ?, ?, ?, 0, ?, ?, ?, ?)
            """,
            (
                decision_job_id,
                profile_id,
                clean_idem,
                len(ordered_cids),
                len(ordered_cids),
                len(ordered_cids),
                json.dumps(job_params, ensure_ascii=False, separators=(",", ":")),
                now,
                now,
                now,
            ),
        )

    return decision_result


# ----------------------------------------------------------------------
# Snapshot Diff & Affected-Item Discovery (M2 Design §6.3)
# ----------------------------------------------------------------------

def _rule_sig(r: Any) -> tuple[Any, ...]:
    return (
        r.target_concept_id,
        r.target_canonical_name,
        r.target_group_scope_key,
        r.rule_kind,
        tuple(sorted(r.applicable_categories)),
        tuple(sorted(r.allowed_fields)),
    )


def compute_release_diff(
    old_release: CompiledM2Release | None,
    new_release: CompiledM2Release,
    *,
    compiled: CompiledV4Profile,
) -> dict[str, Any]:
    """Compute complete structural diff between two immutable M2 release snapshots."""
    if old_release is None:
        return {
            "requiresFullScan": True,
            "fullScanReasons": ["no_prior_release"],
            "lexiconChanged": True,
            "removedOrChangedRules": [],
            "addedOrChangedRules": list(new_release.rules_by_key.values()),
            "changedEquivalenceConceptIds": set(new_release.equivalence_map.keys()),
            "changedBrandOnlyKeys": set(new_release.brand_only_allowed_brands.keys()) if new_release.brand_only_allowed_brands else set(),
            "declaredGroupsAdded": list(new_release.declared_groups),
            "declaredGroupsRemoved": [],
            "declaredGroupsRenamed": [],
        }

    full_reasons: list[str] = []
    lex_changed = old_release.lexicon_manifest_sha256 != new_release.lexicon_manifest_sha256
    if lex_changed:
        full_reasons.append("lexicon_manifest_changed")
    if old_release.key_encoding_version != new_release.key_encoding_version:
        full_reasons.append("key_encoding_changed")
    if old_release.r65_rule_sha256 != new_release.r65_rule_sha256:
        full_reasons.append("r65_rule_changed")
    if (old_release.raw_snapshot.get("protectedFeaturePatterns") or {}) != (
        new_release.raw_snapshot.get("protectedFeaturePatterns") or {}
    ):
        full_reasons.append("protected_feature_patterns_changed")

    # Parent attributes (e.g. 'brand') whose change cascades to child scoped attributes
    parent_attrs: set[str] = set()
    for br in compiled.branches_by_category.values():
        for a in br.effective_attrs:
            for p in (a.get("scopeAttrCodes") or []):
                if str(p).strip():
                    parent_attrs.add(str(p).strip())

    old_rules = old_release.rules_by_key
    new_rules = new_release.rules_by_key
    removed_or_changed = []
    added_or_changed = []

    for k, old_r in old_rules.items():
        new_r = new_rules.get(k)
        if new_r is None or _rule_sig(old_r) != _rule_sig(new_r):
            removed_or_changed.append(old_r)
            if old_r.attr_code in parent_attrs:
                full_reasons.append(f"parent_attr_rule_changed:{old_r.attr_code}")

    for k, new_r in new_rules.items():
        old_r = old_rules.get(k)
        if old_r is None or _rule_sig(old_r) != _rule_sig(new_r):
            added_or_changed.append(new_r)
            if new_r.attr_code in parent_attrs:
                full_reasons.append(f"parent_attr_rule_changed:{new_r.attr_code}")

    old_eq = old_release.equivalence_map
    new_eq = new_release.equivalence_map
    changed_eq_cids: set[str] = set()
    for cid in set(old_eq.keys()) | set(new_eq.keys()):
        if old_eq.get(cid) != new_eq.get(cid):
            changed_eq_cids.add(cid)
            if old_eq.get(cid):
                changed_eq_cids.add(str(old_eq[cid]))
            if new_eq.get(cid):
                changed_eq_cids.add(str(new_eq[cid]))
    for cid in changed_eq_cids:
        ent = new_release.lexicon.concepts.get(cid) or old_release.lexicon.concepts.get(cid)
        if ent and any(a in parent_attrs for a in ent.attributes):
            full_reasons.append("parent_attr_equivalence_changed")
            break

    old_bo = old_release.brand_only_allowed_brands or {}
    new_bo = new_release.brand_only_allowed_brands or {}
    changed_bo_keys: set[tuple[str, str]] = set()
    for bk in set(old_bo.keys()) | set(new_bo.keys()):
        if old_bo.get(bk) != new_bo.get(bk):
            changed_bo_keys.add(bk)

    old_decl = {(g.attr_code, g.scope_key, g.group_code): g for g in old_release.declared_groups}
    new_decl = {(g.attr_code, g.scope_key, g.group_code): g for g in new_release.declared_groups}
    decl_added = [g for k, g in new_decl.items() if k not in old_decl]
    decl_removed = [g for k, g in old_decl.items() if k not in new_decl]
    decl_renamed = [
        (old_decl[k], new_decl[k])
        for k in set(old_decl.keys()) & set(new_decl.keys())
        if old_decl[k].canonical_name != new_decl[k].canonical_name or old_decl[k].status != new_decl[k].status
    ]

    return {
        "requiresFullScan": bool(full_reasons),
        "fullScanReasons": sorted(set(full_reasons)),
        "lexiconChanged": lex_changed,
        "removedOrChangedRules": removed_or_changed,
        "addedOrChangedRules": added_or_changed,
        "changedEquivalenceConceptIds": changed_eq_cids,
        "changedBrandOnlyKeys": changed_bo_keys,
        "declaredGroupsAdded": decl_added,
        "declaredGroupsRemoved": decl_removed,
        "declaredGroupsRenamed": decl_renamed,
    }


def _find_affected_item_keys_conn(
    conn: sqlite3.Connection,
    *,
    profile_id: str,
    old_release: CompiledM2Release | None,
    target_release: CompiledM2Release,
    diff: Mapping[str, Any],
    extra_interrupted_release_ids: set[str] | None = None,
) -> tuple[list[str], int, dict[str, int]]:
    """Locate ALL item_keys that could possibly be affected by transitioning to `target_release`."""
    affected: set[str] = set()
    scanned = 0
    breakdown = {
        "fromRetiredOrRedirectedObs": 0,
        "fromPendingOrExistingAliasObs": 0,
        "fromEquivalenceObs": 0,
        "fromBrandOnlyScan": 0,
        "fromRuleOovScan": 0,
        "fromNewRuleSourceScan": 0,
        "fromInterruptedRecovery": 0,
        "fromFullScan": 0,
    }

    eff_item_where = (
        "profile_id = ? AND item_key IS NOT NULL AND item_key != '' "
        "AND (LOWER(COALESCE(status, 'completed')) IN ('completed', 'ok') OR last_success_release_id IS NOT NULL)"
    )

    # Path 0: Full scan when global invariants changed
    if diff["requiresFullScan"]:
        rows = conn.execute(
            f"SELECT item_key FROM pi_items WHERE {eff_item_where} ORDER BY item_key ASC",
            (profile_id,),
        ).fetchall()
        for r in rows:
            ik = str(r["item_key"])
            affected.add(ik)
        scanned = len(rows)
        breakdown["fromFullScan"] = len(rows)
        return sorted(affected), scanned, breakdown

    lex_t = target_release.lexicon

    def _collect_obs_for_alias_ids(
        alias_ids: set[str],
        *,
        breakdown_key: str,
        allowed_brands: set[str] | None = None,
    ) -> None:
        if not alias_ids:
            return
        aid_list = sorted(alias_ids)
        for off in range(0, len(aid_list), 400):
            sl = aid_list[off : off + 400]
            ph = ",".join("?" for _ in sl)
            if allowed_brands is None:
                obs_rows = conn.execute(
                    f"SELECT DISTINCT item_key FROM pi_item_observations WHERE profile_id = ? AND alias_id IN ({ph})",
                    [profile_id, *sl],
                ).fetchall()
            else:
                b_list = sorted(allowed_brands)
                ph_b = ",".join("?" for _ in b_list)
                obs_rows = conn.execute(
                    f"""
                    SELECT DISTINCT o.item_key
                    FROM pi_item_observations o
                    JOIN pi_items i ON i.profile_id = o.profile_id AND i.item_key = o.item_key
                    WHERE o.profile_id = ?
                      AND o.alias_id IN ({ph})
                      AND (i.canonical_brand IN ({ph_b}) OR i.canonical_brand IS NULL)
                    """,
                    [profile_id, *sl, *b_list],
                ).fetchall()
            for orow in obs_rows:
                ik = str(orow["item_key"])
                if ik not in affected:
                    affected.add(ik)
                    breakdown[breakdown_key] += 1

    # Path 1a: Retired or redirected rules -> reverse lookup via pi_attr_aliases + pi_item_observations
    rem_rules = diff["removedOrChangedRules"]
    if rem_rules:
        rem_alias_ids: set[str] = set()
        for r in rem_rules:
            for arow in conn.execute(
                """
                SELECT id FROM pi_attr_aliases
                WHERE profile_id = ? AND attr_code = ? AND scope_key = ? AND normalized_alias = ?
                """,
                (profile_id, r.attr_code, r.alias_scope_key, r.normalized_surface),
            ).fetchall():
                rem_alias_ids.add(str(arow["id"]))
        _collect_obs_for_alias_ids(rem_alias_ids, breakdown_key="fromRetiredOrRedirectedObs")

    # Path 1a-add: Added or modified rules -> reverse lookup existing & pending aliases using canonical R9.1 normalization
    # Covers exact alias key hits, brand-scoped rules over unscoped pending aliases, narrowing suppression, and format variants.
    add_rules = diff["addedOrChangedRules"]
    all_changed_rules = [*add_rules, *rem_rules]
    if all_changed_rules:
        exact_scope_aids: set[str] = set()
        unscoped_aid_brands: dict[str, set[str]] = defaultdict(set)

        # 1) Indexed exact-key lookup for added/modified rules (unfiltered by category/field!)
        for r in add_rules:
            for arow in conn.execute(
                """
                SELECT id FROM pi_attr_aliases
                WHERE profile_id = ? AND attr_code = ? AND scope_key = ? AND normalized_alias = ?
                """,
                (profile_id, r.attr_code, r.alias_scope_key, r.normalized_surface),
            ).fetchall():
                exact_scope_aids.add(str(arow["id"]))
            if r.alias_scope_key:
                # Brand-scoped rule on an unscoped attr (e.g. shared style/material) can absorb/block scope_key='' pending alias
                for arow in conn.execute(
                    """
                    SELECT id FROM pi_attr_aliases
                    WHERE profile_id = ? AND attr_code = ? AND scope_key = '' AND normalized_alias = ?
                    """,
                    (profile_id, r.attr_code, r.normalized_surface),
                ).fetchall():
                    unscoped_aid_brands[str(arow["id"])].add(r.brand_scope)

        # 2) Format-normalized sweep over pending aliases for affected attr_codes via target_release.lexicon.normalize
        rule_surfs_by_attr_scope: dict[tuple[str, str], set[str]] = defaultdict(set)
        brand_rule_surfs_by_attr: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
        affected_attr_codes = sorted({r.attr_code for r in all_changed_rules})
        for r in all_changed_rules:
            rule_surfs_by_attr_scope[(r.attr_code, r.alias_scope_key)].add(r.normalized_surface)
            if r.brand_scope:
                brand_rule_surfs_by_attr[r.attr_code][r.normalized_surface].add(r.brand_scope)

        for off in range(0, len(affected_attr_codes), 400):
            ac_sl = affected_attr_codes[off : off + 400]
            ph_ac = ",".join("?" for _ in ac_sl)
            for arow in conn.execute(
                f"""
                SELECT a.id, a.attr_code, a.scope_key, a.normalized_alias, a.raw_alias
                FROM pi_attr_aliases a
                LEFT JOIN pi_attr_groups g ON g.id = a.group_id
                WHERE a.profile_id = ?
                  AND a.attr_code IN ({ph_ac})
                  AND (a.rule_kind = 'pending_oov' OR g.status = 'pending')
                """,
                [profile_id, *ac_sl],
            ).fetchall():
                aid = str(arow["id"])
                ac = str(arow["attr_code"])
                sk = str(arow["scope_key"] or "")
                cand_norms: set[str] = set()
                na = lex_t.normalize(str(arow["normalized_alias"] or ""), attr_code=ac)
                if na:
                    cand_norms.add(na)
                nr = lex_t.normalize(str(arow["raw_alias"] or ""), attr_code=ac)
                if nr:
                    cand_norms.add(nr)
                if not cand_norms:
                    continue
                if cand_norms & rule_surfs_by_attr_scope.get((ac, sk), set()):
                    exact_scope_aids.add(aid)
                if sk == "" and ac in brand_rule_surfs_by_attr:
                    bmap = brand_rule_surfs_by_attr[ac]
                    for cn in cand_norms:
                        if cn in bmap:
                            unscoped_aid_brands[aid].update(bmap[cn])

        _collect_obs_for_alias_ids(exact_scope_aids, breakdown_key="fromPendingOrExistingAliasObs")
        if unscoped_aid_brands:
            aids_by_brand_set: dict[frozenset[str], set[str]] = defaultdict(set)
            for aid, bset in unscoped_aid_brands.items():
                if aid not in exact_scope_aids and bset:
                    aids_by_brand_set[frozenset(bset)].add(aid)
            for bset_f, aids in aids_by_brand_set.items():
                _collect_obs_for_alias_ids(
                    aids,
                    breakdown_key="fromPendingOrExistingAliasObs",
                    allowed_brands=set(bset_f),
                )

    # Path 1b: Changed equivalence concept IDs -> groups -> aliases -> observations
    eq_cids = sorted(diff["changedEquivalenceConceptIds"])
    if eq_cids:
        eq_gids: set[str] = set()
        for off in range(0, len(eq_cids), 400):
            sl = eq_cids[off : off + 400]
            ph = ",".join("?" for _ in sl)
            for grow in conn.execute(
                f"SELECT id FROM pi_attr_groups WHERE profile_id = ? AND target_concept_id IN ({ph})",
                [profile_id, *sl],
            ).fetchall():
                eq_gids.add(str(grow["id"]))
        if eq_gids:
            gid_list = sorted(eq_gids)
            for off in range(0, len(gid_list), 400):
                sl = gid_list[off : off + 400]
                ph = ",".join("?" for _ in sl)
                for orow in conn.execute(
                    f"""
                    SELECT DISTINCT o.item_key
                    FROM pi_item_observations o
                    JOIN pi_attr_aliases a ON a.id = o.alias_id
                    WHERE o.profile_id = ? AND a.group_id IN ({ph})
                    """,
                    [profile_id, *sl],
                ).fetchall():
                    ik = str(orow["item_key"])
                    if ik not in affected:
                        affected.add(ik)
                        breakdown["fromEquivalenceObs"] += 1

    # Path 1c: Changed brand-only surface restrictions
    bo_keys = diff["changedBrandOnlyKeys"]
    if bo_keys:
        bo_by_attr: dict[str, set[str]] = defaultdict(set)
        for bo_attr, bo_surf in bo_keys:
            bo_by_attr[bo_attr].add(bo_surf)
        # First check observations on aliases matching those surfaces
        for bo_attr, bo_surfs in bo_by_attr.items():
            s_list = sorted(bo_surfs)
            for off in range(0, len(s_list), 400):
                sl = s_list[off : off + 400]
                ph = ",".join("?" for _ in sl)
                for orow in conn.execute(
                    f"""
                    SELECT DISTINCT o.item_key
                    FROM pi_item_observations o
                    JOIN pi_attr_aliases a ON a.id = o.alias_id
                    WHERE o.profile_id = ? AND a.attr_code = ? AND a.normalized_alias IN ({ph})
                    """,
                    [profile_id, bo_attr, *sl],
                ).fetchall():
                    ik = str(orow["item_key"])
                    if ik not in affected:
                        affected.add(ik)
                        breakdown["fromBrandOnlyScan"] += 1
        # Also scan items whose bound fields or attributes contain any changed brand-only surface
        cur = conn.execute(
            f"SELECT item_key, bound_fields_json, attributes_json FROM pi_items WHERE {eff_item_where}",
            (profile_id,),
        )
        for row in cur:
            scanned += 1
            ik = str(row["item_key"])
            if ik in affected:
                continue
            raw_blob = f"{row['bound_fields_json'] or ''} {row['attributes_json'] or ''}"
            matched_bo = False
            for bo_attr, bo_surfs in bo_by_attr.items():
                norm_blob = lex_t.normalize(raw_blob, attr_code=bo_attr)
                if any(sf in norm_blob for sf in bo_surfs):
                    matched_bo = True
                    break
            if matched_bo:
                affected.add(ik)
                breakdown["fromBrandOnlyScan"] += 1

    # Path 2a: OOV evidence scan for ALL added/modified/removed rules WITHOUT category/field narrowing filters.
    # Catches format-normalized OOV absorption (scalar + multi-value), narrowed-rule pending suppression on publish,
    # and pending restoration on rollback (including previously suppressed or deduplicated OOVs).
    if all_changed_rules:
        oov_surfs_by_brand: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
        for r in all_changed_rules:
            oov_surfs_by_brand[r.brand_scope][r.attr_code].add(r.normalized_surface)

        for b_scope, surfs_by_attr in oov_surfs_by_brand.items():
            oov_clauses = [
                eff_item_where,
                "oov_evidences_json IS NOT NULL",
                "oov_evidences_json != ''",
                "oov_evidences_json != '[]'",
            ]
            oov_params: list[Any] = [profile_id]
            if b_scope:
                oov_clauses.append("(canonical_brand = ? OR canonical_brand IS NULL)")
                oov_params.append(b_scope)
            cur_oov = conn.execute(
                f"SELECT item_key, oov_evidences_json FROM pi_items WHERE {' AND '.join(oov_clauses)}",
                oov_params,
            )
            for row in cur_oov:
                scanned += 1
                ik = str(row["item_key"])
                if ik in affected:
                    continue
                oov_evs = _safe_json_loads(row["oov_evidences_json"], [])
                if not isinstance(oov_evs, list) or not oov_evs:
                    continue
                hit_oov = False
                for ev in oov_evs:
                    if not isinstance(ev, Mapping):
                        continue
                    ev_ac = str(ev.get("attrCode") or "").strip()
                    target_surfs = surfs_by_attr.get(ev_ac)
                    if not target_surfs:
                        continue
                    ev_ns = normalize_oov_evidence_surface(ev, lexicon=lex_t, attr_code=ev_ac)
                    if ev_ns and ev_ns in target_surfs:
                        hit_oov = True
                        break
                if hit_oov:
                    affected.add(ik)
                    breakdown["fromRuleOovScan"] += 1

    # Path 2b: Bound-field scan for added/modified rules (plus conflict-unblock removed rules)
    # Indexed by (profile_id, routed_category, canonical_brand) to catch prior MISSING / dual-slot items.
    field_scan_rules: list[Any] = list(add_rules)
    if rem_rules:
        seen_fkeys = {(r.attr_code, r.alias_scope_key, r.normalized_surface) for r in field_scan_rules}
        for r in rem_rules:
            # Removing a rule can unblock a competing rule in target_release that previously abstained on conflict
            if (
                (r.attr_code, r.brand_scope) in target_release.rules_by_attr_brand
                or (r.attr_code, "") in target_release.rules_by_attr_brand
            ):
                fk_r = (r.attr_code, r.alias_scope_key, r.normalized_surface)
                if fk_r not in seen_fkeys:
                    seen_fkeys.add(fk_r)
                    field_scan_rules.append(r)

    if field_scan_rules:
        # Group rules by brand_scope so brand-scoped rules only scan matching brand items!
        rules_by_brand: dict[str, list[Any]] = defaultdict(list)
        for r in field_scan_rules:
            rules_by_brand[r.brand_scope].append(r)

        for b_scope, r_list in rules_by_brand.items():
            # Determine if ALL rules in this brand bucket restrict categories
            all_have_cats = all(bool(r.applicable_categories) for r in r_list)
            cat_union = sorted({c for r in r_list for c in r.applicable_categories}) if all_have_cats else []

            clauses = [eff_item_where]
            params: list[Any] = [profile_id]
            if b_scope:
                clauses.append("canonical_brand = ?")
                params.append(b_scope)
            if cat_union:
                ph_c = ",".join("?" for _ in cat_union)
                clauses.append(f"routed_category IN ({ph_c})")
                params.extend(cat_union)
            where_sql = " AND ".join(clauses)

            # Precompute rules by attr_code
            rules_by_attr: dict[str, list[Any]] = defaultdict(list)
            for r in r_list:
                rules_by_attr[r.attr_code].append(r)

            cur = conn.execute(
                f"SELECT item_key, routed_category, bound_fields_json FROM pi_items WHERE {where_sql}",
                params,
            )
            for row in cur:
                scanned += 1
                ik = str(row["item_key"])
                if ik in affected:
                    continue
                cat = str(row["routed_category"] or "")
                field_texts = _safe_json_loads(row["bound_fields_json"], {})
                if not isinstance(field_texts, Mapping) or not field_texts:
                    continue

                hit = False
                for ac, ac_rules in rules_by_attr.items():
                    applicable_r = [r for r in ac_rules if (not r.applicable_categories or cat in r.applicable_categories)]
                    if not applicable_r:
                        continue
                    for fk, fv in field_texts.items():
                        if not fv:
                            continue
                        norm_fv = lex_t.normalize(str(fv), attr_code=ac)
                        if not norm_fv:
                            continue
                        for r in applicable_r:
                            if r.normalized_surface in norm_fv and target_release.rule_matches_context(
                                r, category=cat, source_field=str(fk)
                            ):
                                hit = True
                                break
                        if hit:
                            break
                    if hit:
                        break
                if hit:
                    affected.add(ik)
                    breakdown["fromNewRuleSourceScan"] += 1

    # Path 3: Interrupted maintenance recovery (items already stamped with failed job's release ID or mismatched release)
    if extra_interrupted_release_ids:
        rel_list = sorted(r for r in extra_interrupted_release_ids if r and r != target_release.release_id)
        if rel_list:
            ph_r = ",".join("?" for _ in rel_list)
            for row in conn.execute(
                f"""
                SELECT item_key FROM pi_items
                WHERE {eff_item_where} AND last_success_release_id IN ({ph_r})
                """,
                [profile_id, *rel_list],
            ).fetchall():
                ik = str(row["item_key"])
                if ik not in affected:
                    affected.add(ik)
                    breakdown["fromInterruptedRecovery"] += 1

    return sorted(affected), max(scanned, len(affected)), breakdown


def _snapshot_counts_conn(conn: sqlite3.Connection, profile_id: str) -> dict[str, Any]:
    g_rows = conn.execute(
        "SELECT id, group_code, attr_code, scope_key, status, hit_count FROM pi_attr_groups WHERE profile_id = ? AND status IN ('active', 'pending')",
        (profile_id,),
    ).fetchall()
    total_groups = len(g_rows)
    total_hits = sum(int(r["hit_count"] or 0) for r in g_rows)
    hits_by_group_code = {
        (str(r["attr_code"]), str(r["scope_key"]), str(r["group_code"])): int(r["hit_count"] or 0)
        for r in g_rows
    }
    obs_count = int(
        conn.execute(
            "SELECT COUNT(*) FROM pi_item_observations WHERE profile_id = ?",
            (profile_id,),
        ).fetchone()[0]
    )
    return {
        "groupCount": total_groups,
        "totalGroupHitSum": total_hits,
        "observationCount": obs_count,
        "hitsByGroupCode": hits_by_group_code,
    }


def _reconcile_and_audit_conn(
    conn: sqlite3.Connection,
    *,
    profile_id: str,
    target_release: CompiledM2Release,
    now: str,
) -> dict[str, Any]:
    """Reconcile declared groups, clean 0-hit retired items, and verify exact A10 + totals invariants."""
    # 1. Sync declared_in_release_id & canonical renames for target release's declared groups
    for dg in target_release.declared_groups:
        grow = conn.execute(
            """
            SELECT id, status, canonical_name, declared_in_release_id
            FROM pi_attr_groups
            WHERE profile_id = ? AND attr_code = ? AND scope_key = ? AND group_code = ?
            """,
            (profile_id, dg.attr_code, dg.scope_key, dg.group_code),
        ).fetchone()
        if grow is None:
            gid = f"grp_{uuid.uuid4().hex[:12]}"
            conn.execute(
                """
                INSERT INTO pi_attr_groups (
                    id, profile_id, attr_code, scope_key, group_code, canonical_name,
                    status, hit_count, natural_key_json, value_type, target_concept_id,
                    declared_in_release_id, version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    gid,
                    profile_id,
                    dg.attr_code,
                    dg.scope_key,
                    dg.group_code,
                    dg.canonical_name,
                    dg.status,
                    dg.natural_key_json,
                    dg.value_type,
                    dg.target_concept_id,
                    target_release.release_id,
                    now,
                    now,
                ),
            )
        else:
            if (
                str(grow["declared_in_release_id"] or "") != target_release.release_id
                or str(grow["canonical_name"]) != dg.canonical_name
                or str(grow["status"]) != dg.status
            ):
                conn.execute(
                    """
                    UPDATE pi_attr_groups
                    SET declared_in_release_id = ?, canonical_name = ?, status = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (target_release.release_id, dg.canonical_name, dg.status, now, grow["id"]),
                )

    # Clear declared_in_release_id on groups no longer declared in target_release
    decl_rows = conn.execute(
        "SELECT id, attr_code, scope_key, group_code FROM pi_attr_groups WHERE profile_id = ? AND declared_in_release_id IS NOT NULL",
        (profile_id,),
    ).fetchall()
    undeclare_ids = [
        str(r["id"])
        for r in decl_rows
        if not target_release.is_declared_group(str(r["attr_code"]), str(r["scope_key"]), str(r["group_code"]))
    ]
    if undeclare_ids:
        for off in range(0, len(undeclare_ids), 400):
            sl = undeclare_ids[off : off + 400]
            ph = ",".join("?" for _ in sl)
            conn.execute(
                f"UPDATE pi_attr_groups SET declared_in_release_id = NULL, updated_at = ? WHERE id IN ({ph})",
                [now, *sl],
            )

    # 2. Remove unreferenced 0-hit aliases (safe: zero observations reference them)
    del_aliases_cur = conn.execute(
        """
        DELETE FROM pi_attr_aliases
        WHERE profile_id = ?
          AND hit_count = 0
          AND NOT EXISTS (
              SELECT 1 FROM pi_item_observations o WHERE o.alias_id = pi_attr_aliases.id
          )
        """,
        (profile_id,),
    )
    cleaned_aliases = int(del_aliases_cur.rowcount or 0)

    # 3. Remove unreferenced 0-hit dynamic (non-declared) groups
    del_groups_cur = conn.execute(
        """
        DELETE FROM pi_attr_groups
        WHERE profile_id = ?
          AND hit_count = 0
          AND declared_in_release_id IS NULL
          AND NOT EXISTS (
              SELECT 1 FROM pi_item_observations o
              JOIN pi_attr_aliases a ON a.id = o.alias_id
              WHERE a.group_id = pi_attr_groups.id
          )
          AND NOT EXISTS (
              SELECT 1 FROM pi_tree_nodes n WHERE n.route_group_id = pi_attr_groups.id
          )
        """,
        (profile_id,),
    )
    cleaned_groups = int(del_groups_cur.rowcount or 0)

    # 4. Sync pi_v4_group_totals cleanly in the same transaction
    conn.execute("DELETE FROM pi_v4_group_totals WHERE profile_id = ?", (profile_id,))
    conn.execute(
        """
        INSERT INTO pi_v4_group_totals (profile_id, attr_code, status, group_count, updated_at)
        SELECT profile_id, attr_code, status, COUNT(*), ?
        FROM pi_attr_groups
        WHERE profile_id = ?
        GROUP BY profile_id, attr_code, status
        """,
        (now, profile_id),
    )

    # 5. Full in-transaction A10 + alias/group/items bidirectional audit!
    neg_g = conn.execute(
        "SELECT id, hit_count FROM pi_attr_groups WHERE profile_id = ? AND hit_count < 0 LIMIT 5",
        (profile_id,),
    ).fetchall()
    if neg_g:
        raise RuntimeError(f"Audit failed: negative group hit_count: {[dict(r) for r in neg_g]}")

    neg_a = conn.execute(
        "SELECT id, hit_count FROM pi_attr_aliases WHERE profile_id = ? AND hit_count < 0 LIMIT 5",
        (profile_id,),
    ).fetchall()
    if neg_a:
        raise RuntimeError(f"Audit failed: negative alias hit_count: {[dict(r) for r in neg_a]}")

    # Check alias hit_count == COUNT(DISTINCT obs.item_key)
    bad_alias_hits = conn.execute(
        """
        SELECT a.id, a.hit_count, COUNT(DISTINCT o.item_key) AS actual_cnt
        FROM pi_attr_aliases a
        LEFT JOIN pi_item_observations o ON o.alias_id = a.id
        WHERE a.profile_id = ?
        GROUP BY a.id
        HAVING a.hit_count != actual_cnt
        LIMIT 5
        """,
        (profile_id,),
    ).fetchall()
    if bad_alias_hits:
        raise RuntimeError(f"Audit failed: alias hit_count drift: {[dict(r) for r in bad_alias_hits]}")

    # Check group hit_count + bidirectional observation <-> pi_items.groups_json + scope legality
    group_rows = conn.execute(
        "SELECT id, attr_code, scope_key, status, hit_count FROM pi_attr_groups WHERE profile_id = ? AND status IN ('active', 'pending')",
        (profile_id,),
    ).fetchall()
    group_by_id = {str(r["id"]): r for r in group_rows}

    obs_items_by_gid: dict[str, set[str]] = defaultdict(set)
    for orow in conn.execute(
        """
        SELECT o.item_key, o.attr_code AS obs_attr, o.scope_key AS obs_scope,
               a.id AS alias_id, a.group_id, a.attr_code AS alias_attr, a.scope_key AS alias_scope
        FROM pi_item_observations o
        LEFT JOIN pi_attr_aliases a ON a.id = o.alias_id
        WHERE o.profile_id = ?
        """,
        (profile_id,),
    ).fetchall():
        if orow["alias_id"] is None or orow["group_id"] is None:
            raise RuntimeError(f"Audit failed: orphan observation detected for item '{orow['item_key']}'.")
        gid = str(orow["group_id"])
        grow = group_by_id.get(gid)
        if grow is None:
            raise RuntimeError(f"Audit failed: observation references inactive/missing group '{gid}'.")
        if not is_legal_alias_group_scope(
            str(orow["alias_attr"]),
            str(orow["alias_scope"]),
            str(grow["scope_key"]),
            group_attr_code=str(grow["attr_code"]),
            obs_attr_code=str(orow["obs_attr"]),
            obs_scope_key=str(orow["obs_scope"]),
        ):
            raise RuntimeError(
                f"Audit failed: illegal cross-scope alias->group pointer alias={orow['alias_id']} -> group={gid}."
            )
        obs_items_by_gid[gid].add(str(orow["item_key"]))

    items_by_gid: dict[str, set[str]] = defaultdict(set)
    for irow in conn.execute(
        """
        SELECT item_key, groups_json FROM pi_items
        WHERE profile_id = ?
          AND item_key IS NOT NULL AND item_key != ''
          AND (LOWER(COALESCE(status, 'completed')) IN ('completed', 'ok') OR last_success_release_id IS NOT NULL)
        """,
        (profile_id,),
    ).fetchall():
        ik = str(irow["item_key"])
        gobj = _safe_json_loads(irow["groups_json"], {})
        for gid in extract_persisted_group_ids(gobj):
            items_by_gid[gid].add(ik)

    drift_groups = 0
    conflict_groups = 0
    for gid, grow in group_by_id.items():
        rec_cnt = int(grow["hit_count"])
        obs_set = obs_items_by_gid.get(gid, set())
        it_set = items_by_gid.get(gid, set())
        if obs_set != it_set:
            conflict_groups += 1
        if rec_cnt != len(obs_set):
            drift_groups += 1

    # Also ensure no item references a deleted/unknown group
    dangling_gids = set(items_by_gid.keys()) - set(group_by_id.keys())
    if drift_groups > 0 or conflict_groups > 0 or dangling_gids:
        raise RuntimeError(
            f"Audit failed: drift_groups={drift_groups}, conflict_groups={conflict_groups}, "
            f"dangling_item_groups={sorted(dangling_gids)[:5]}"
        )

    return {
        "cleanedAliases": cleaned_aliases,
        "cleanedDynamicGroups": cleaned_groups,
        "auditedGroups": len(group_by_id),
        "driftGroups": 0,
        "conflictGroups": 0,
    }


def _execute_in_place_recompute(
    store: ProductIntelStore,
    *,
    compiled: CompiledV4Profile,
    operation: str,  # "publish" | "rollback"
    target_release: CompiledM2Release,
    from_release: CompiledM2Release | None,
    operator: str,
    reason: str,
    included_candidate_ids: list[str] | None = None,
    max_chunk_size: int = DEFAULT_MAX_CHUNK_SIZE,
    inject_chunk_error_hook: Callable[[int, sqlite3.Connection], None] | None = None,
    verify_equivalence: bool = False,
    equivalence_verifier: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Unified in-place 32-item chunked delta recomputation & rollback engine inside maintenance window."""
    t_wall0 = time.perf_counter()
    t_cpu0 = time.process_time()
    profile_id = compiled.profile_id
    now_start = utc_now_iso()
    job_id = f"pijob_{uuid.uuid4().hex[:10]}"
    ds_name = "v4_release_publish" if operation == "publish" else "v4_release_rollback"

    from_rel_id = from_release.release_id if from_release is not None else None
    from_rel_digest = from_release.release_digest if from_release is not None else None

    # ------------------------------------------------------------------
    # Step 1: Acquire profile maintenance lock atomically (or take over failed maintenance job)
    # ------------------------------------------------------------------
    resumed_from_job_id: str | None = None
    extra_interrupted_rel_ids: set[str] = set()
    interrupted_target_release: CompiledM2Release | None = None

    with store._lock:
        conn = store.get_v4_writer_conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            prow = conn.execute(
                "SELECT id, active_release_id, maintenance_job_id FROM pi_profiles WHERE id = ?",
                (profile_id,),
            ).fetchone()
            if prow is None:
                raise ReviewNotFoundError(f"Profile not found: {profile_id}")

            cur_maint_id = prow["maintenance_job_id"]
            if cur_maint_id:
                jrow = conn.execute("SELECT * FROM pi_jobs WHERE id = ?", (cur_maint_id,)).fetchone()
                if jrow is not None and str(jrow["status"]) in ("running", "queued"):
                    raise ReviewConflictError(
                        f"Profile '{profile_id}' already has an active maintenance job '{cur_maint_id}'."
                    )
                # Failed/interrupted maintenance window -> take over safely and include interrupted release in diff!
                resumed_from_job_id = str(cur_maint_id)
                if jrow is not None:
                    prev_p = _safe_json_loads(jrow["job_params_json"], {})
                    prev_to = str(prev_p.get("toReleaseId") or "").strip()
                    prev_from = str(prev_p.get("fromReleaseId") or "").strip()
                    if prev_to:
                        extra_interrupted_rel_ids.add(prev_to)
                        if prev_to != target_release.release_id and prev_to != from_rel_id:
                            try:
                                interrupted_target_release = _compile_stored_release(
                                    store, prev_to, compiled=compiled, expected_profile_id=profile_id
                                )
                            except Exception:
                                interrupted_target_release = None
                    if prev_from:
                        extra_interrupted_rel_ids.add(prev_from)

            # Persist immutable target release snapshot into pi_v4_release (if absent)
            existing_rel = conn.execute(
                "SELECT release_id FROM pi_v4_release WHERE release_id = ?",
                (target_release.release_id,),
            ).fetchone()
            if existing_rel is None:
                eff_parent_id = target_release.parent_release_id
                if eff_parent_id:
                    parent_exists = conn.execute(
                        "SELECT 1 FROM pi_v4_release WHERE release_id = ?",
                        (eff_parent_id,),
                    ).fetchone()
                    if parent_exists is None:
                        eff_parent_id = None
                conn.execute(
                    """
                    INSERT INTO pi_v4_release (
                        release_id, profile_id, parent_release_id, release_digest,
                        key_encoding_version, lexicon_version, lexicon_manifest_sha256,
                        equivalence_table_sha256, approved_batch_id, snapshot_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        target_release.release_id,
                        profile_id,
                        eff_parent_id,
                        target_release.release_digest,
                        target_release.key_encoding_version,
                        target_release.lexicon_version,
                        target_release.lexicon_manifest_sha256,
                        target_release.equivalence_table_sha256,
                        target_release.approved_batch_id or job_id,
                        json.dumps(target_release.raw_snapshot, ensure_ascii=False, separators=(",", ":")),
                        now_start,
                    ),
                )

            init_job_params = {
                "operation": operation,
                "operator": operator,
                "reason": reason,
                "fromReleaseId": from_rel_id,
                "fromReleaseDigest": from_rel_digest,
                "toReleaseId": target_release.release_id,
                "toReleaseDigest": target_release.release_digest,
                "includedCandidateIds": list(included_candidate_ids or []),
                "resumedFromJobId": resumed_from_job_id,
                "startedAt": now_start,
            }
            conn.execute(
                """
                INSERT INTO pi_jobs (
                    id, profile_id, dataset_name, rule_id, trigger_source, resumed_from,
                    status, total, processed, succeeded, failed, job_params_json,
                    started_at, created_at
                ) VALUES (?, ?, ?, ?, 'review_api', ?, 'running', 0, 0, 0, 0, ?, ?, ?)
                """,
                (
                    job_id,
                    profile_id,
                    ds_name,
                    target_release.release_id,
                    resumed_from_job_id,
                    json.dumps(init_job_params, ensure_ascii=False, separators=(",", ":")),
                    now_start,
                    now_start,
                ),
            )
            conn.execute(
                "UPDATE pi_profiles SET maintenance_job_id = ?, updated_at = ? WHERE id = ?",
                (job_id, now_start, profile_id),
            )
            before_counts = _snapshot_counts_conn(conn, profile_id)
            conn.execute("COMMIT")
            store._v4_ensured_releases.add((profile_id, target_release.release_id))
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

    # ------------------------------------------------------------------
    # Steps 2-6: Diff, scan, 32-item chunked recompute, reconcile, audit, atomic flip
    # ------------------------------------------------------------------
    try:
        diff = compute_release_diff(from_release, target_release, compiled=compiled)
        # If recovering from an interrupted release job, union diff against interrupted release as well
        if interrupted_target_release is not None:
            diff_int = compute_release_diff(interrupted_target_release, target_release, compiled=compiled)
            if diff_int["requiresFullScan"]:
                diff["requiresFullScan"] = True
                diff["fullScanReasons"] = sorted(set(diff["fullScanReasons"]) | set(diff_int["fullScanReasons"]))
            else:
                # Merge rule diffs so any item touched by interrupted release is included
                seen_rem = {(r.attr_code, r.alias_scope_key, r.normalized_surface) for r in diff["removedOrChangedRules"]}
                for r in diff_int["removedOrChangedRules"]:
                    k = (r.attr_code, r.alias_scope_key, r.normalized_surface)
                    if k not in seen_rem:
                        seen_rem.add(k)
                        diff["removedOrChangedRules"].append(r)
                seen_add = {(r.attr_code, r.alias_scope_key, r.normalized_surface) for r in diff["addedOrChangedRules"]}
                for r in diff_int["addedOrChangedRules"]:
                    k = (r.attr_code, r.alias_scope_key, r.normalized_surface)
                    if k not in seen_add:
                        seen_add.add(k)
                        diff["addedOrChangedRules"].append(r)
                diff["changedEquivalenceConceptIds"] |= diff_int["changedEquivalenceConceptIds"]
                diff["changedBrandOnlyKeys"] |= diff_int["changedBrandOnlyKeys"]

        with closing(store._open_readonly_conn()) as rconn:
            rconn.execute("BEGIN")
            try:
                affected_keys, scanned_items, scan_breakdown = _find_affected_item_keys_conn(
                    rconn,
                    profile_id=profile_id,
                    old_release=from_release,
                    target_release=target_release,
                    diff=diff,
                    extra_interrupted_release_ids=extra_interrupted_rel_ids or None,
                )
            finally:
                try:
                    rconn.execute("ROLLBACK")
                except Exception:
                    pass

        # Verify source fields are recoverable on affected items (Design §6.3)
        cap = max(1, int(max_chunk_size))
        actually_changed_items = 0
        chunks_processed = 0
        ledger_agg = {
            "newGroupsCreated": 0,
            "newAliasesCreated": 0,
            "cleanedDynamicGroups": 0,
            "observationsAdded": 0,
            "observationsRemoved": 0,
        }

        for chunk_idx, off in enumerate(range(0, len(affected_keys), cap)):
            batch_keys = affected_keys[off : off + cap]
            ph = ",".join("?" for _ in batch_keys)
            with closing(store._open_readonly_conn()) as rconn:
                item_rows = rconn.execute(
                    f"""
                    SELECT id, item_key, source_dataset, source_record_id, source_revision,
                           input_text, input_images_json, bound_fields_json, oov_evidences_json,
                           routed_category, attributes_json, groups_json, matched_node_path_json,
                           trace_json, content_hash, last_attempt_status, last_attempt_error, last_attempt_at
                    FROM pi_items
                    WHERE profile_id = ? AND item_key IN ({ph})
                    ORDER BY item_key ASC
                    """,
                    [profile_id, *batch_keys],
                ).fetchall()

            chunk_entries: list[dict[str, Any]] = []
            preserve_failed_attempts: list[tuple[str, str | None, str | None, str]] = []
            missing_src_keys: list[str] = []

            for irow in item_rows:
                ik = str(irow["item_key"])
                raw_bf = irow["bound_fields_json"]
                field_texts = _safe_json_loads(raw_bf, None)
                input_text = str(irow["input_text"] or "")
                if not isinstance(field_texts, dict) or (not field_texts and input_text.strip()):
                    missing_src_keys.append(ik)
                    continue

                images = _safe_json_loads(irow["input_images_json"], [])
                oov_evs = _safe_json_loads(irow["oov_evidences_json"], [])
                persisted_attrs = _safe_json_loads(irow["attributes_json"], {})
                old_groups_obj = _safe_json_loads(irow["groups_json"], {})
                node_path = _safe_json_loads(irow["matched_node_path_json"], [])
                trace_obj = _safe_json_loads(irow["trace_json"], {})

                ds = str(irow["source_dataset"] or "")
                rid = str(irow["source_record_id"] or "")
                cat = str(irow["routed_category"] or "")
                binding = compiled.bindings_by_dataset.get(ds) if ds else None

                base_m1_attrs = restore_m1_base_attributes(persisted_attrs if isinstance(persisted_attrs, Mapping) else {})
                base_res = {
                    "recordId": rid,
                    "sourceDataset": ds,
                    "status": "ok",
                    "category": cat,
                    "attributes": base_m1_attrs,
                    "groups": {},
                    "oovEvidences": oov_evs if isinstance(oov_evs, list) else [],
                    "matchedNodePath": node_path if isinstance(node_path, list) else [],
                    "contentHash": str(irow["content_hash"] or ""),
                    "trace": trace_obj if isinstance(trace_obj, dict) else {},
                }
                new_res = apply_v4_m2_grouping(
                    compiled=compiled,
                    m2_release=target_release,
                    item_result=base_res,
                    field_texts=field_texts,
                    binding=binding,
                )

                old_gcodes = {
                    (str(g.get("attrCode")), str(g.get("scopeKey") or ""), str(g.get("groupCode")))
                    for g in _iter_group_entries_flat(old_groups_obj)
                }
                new_gcodes = {
                    (str(g.get("attrCode")), str(g.get("scopeKey") or ""), str(g.get("groupCode")))
                    for g in _iter_group_entries_flat(new_res.get("groups"))
                }
                if old_gcodes != new_gcodes or new_res.get("attributes") != persisted_attrs:
                    actually_changed_items += 1

                chunk_entries.append(
                    {
                        "result": new_res,
                        "fieldTexts": field_texts,
                        "images": images if isinstance(images, list) else [],
                        "inputText": input_text,
                        "sourceRevision": irow["source_revision"],
                        "itemKey": ik,
                    }
                )
                if str(irow["last_attempt_status"] or "").lower() == "failed":
                    preserve_failed_attempts.append(
                        (
                            str(irow["last_attempt_status"]),
                            irow["last_attempt_error"],
                            irow["last_attempt_at"],
                            str(irow["id"]),
                        )
                    )

            if missing_src_keys:
                raise ReviewValidationError(
                    f"Cannot complete {operation}: {len(missing_src_keys)} affected item(s) lack recoverable "
                    f"bound_fields_json (same-revision source fields missing): {missing_src_keys[:5]}"
                )

            hook_fn = (
                (lambda c, _idx=chunk_idx: inject_chunk_error_hook(_idx, c))
                if inject_chunk_error_hook is not None
                else None
            )
            c_stats = commit_v4_chunk(
                store,
                profile_id=profile_id,
                profile_version=compiled.profile_version,
                items=chunk_entries,
                m2_release=target_release,
                compact_trace=True,
                seed_declared_groups=False,
                max_chunk_size=cap,
                inject_error_hook=hook_fn,
                allow_maintenance_job_id=job_id,
            )
            chunks_processed += 1
            for k in ledger_agg:
                ledger_agg[k] += int(c_stats.get(k) or 0)

            # Restore failed-after-success last_attempt metadata if any recomputed item previously had one
            if preserve_failed_attempts:
                with store._lock:
                    wconn = store.get_v4_writer_conn()
                    wconn.execute("BEGIN IMMEDIATE")
                    try:
                        wconn.executemany(
                            """
                            UPDATE pi_items
                            SET last_attempt_status = ?, last_attempt_error = ?, last_attempt_at = ?
                            WHERE id = ?
                            """,
                            preserve_failed_attempts,
                        )
                        wconn.execute("COMMIT")
                    except Exception:
                        try:
                            wconn.execute("ROLLBACK")
                        except Exception:
                            pass
                        raise

        # ------------------------------------------------------------------
        # Finalize: Reconcile directory, verify A10=0, optional full-rebuild equivalence check,
        # then atomically flip active_release_id & end maintenance (M2 Design §6.3).
        # ------------------------------------------------------------------
        now_reconcile = utc_now_iso()
        published_cands = list(included_candidate_ids or [])

        with store._lock:
            conn = store.get_v4_writer_conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                audit_info = _reconcile_and_audit_conn(
                    conn,
                    profile_id=profile_id,
                    target_release=target_release,
                    now=now_reconcile,
                )
                after_counts = _snapshot_counts_conn(conn, profile_id)

                # Compute member & count diffs between before and after
                before_map = before_counts["hitsByGroupCode"]
                after_map = after_counts["hitsByGroupCode"]
                changed_group_counts = 0
                for gk in set(before_map.keys()) | set(after_map.keys()):
                    if before_map.get(gk, 0) != after_map.get(gk, 0):
                        changed_group_counts += 1

                member_diff = {
                    "observationsAdded": ledger_agg["observationsAdded"],
                    "observationsRemoved": ledger_agg["observationsRemoved"],
                    "observationsBefore": before_counts["observationCount"],
                    "observationsAfter": after_counts["observationCount"],
                    "actuallyChangedItems": actually_changed_items,
                }
                count_diff = {
                    "groupsBefore": before_counts["groupCount"],
                    "groupsAfter": after_counts["groupCount"],
                    "groupHitSumBefore": before_counts["totalGroupHitSum"],
                    "groupHitSumAfter": after_counts["totalGroupHitSum"],
                    "changedGroupCountEntries": changed_group_counts,
                    "cleanedDynamicGroups": ledger_agg["cleanedDynamicGroups"] + audit_info["cleanedDynamicGroups"],
                    "cleanedAliases": audit_info["cleanedAliases"],
                }

                if not verify_equivalence:
                    now_end = now_reconcile
                    wall_ms = round((time.perf_counter() - t_wall0) * 1000.0, 2)
                    cpu_ms = round((time.process_time() - t_cpu0) * 1000.0, 2)

                    # Bind published candidates' decided_release_id ONLY on publish (rollback keeps original decisions!)
                    if operation == "publish" and published_cands:
                        for off in range(0, len(published_cands), 400):
                            sl = published_cands[off : off + 400]
                            ph = ",".join("?" for _ in sl)
                            conn.execute(
                                f"""
                                UPDATE pi_v4_review_candidate
                                SET decided_release_id = ?, updated_at = ?
                                WHERE profile_id = ? AND id IN ({ph})
                                """,
                                [target_release.release_id, now_end, profile_id, *sl],
                            )

                    result_payload: dict[str, Any] = {
                        "jobId": job_id,
                        "operation": operation,
                        "profileId": profile_id,
                        "operator": operator,
                        "reason": reason,
                        "fromReleaseId": from_rel_id,
                        "fromReleaseDigest": from_rel_digest,
                        "toReleaseId": target_release.release_id,
                        "toReleaseDigest": target_release.release_digest,
                        "resumedFromJobId": resumed_from_job_id,
                        "approvedCandidateCount": len(published_cands),
                        "publishedCandidateIds": published_cands if operation == "publish" else [],
                        "scannedItems": scanned_items,
                        "affectedItems": len(affected_keys),
                        "actuallyChangedItems": actually_changed_items,
                        "chunksProcessed": chunks_processed,
                        "scanBreakdown": scan_breakdown,
                        "memberDiff": member_diff,
                        "countDiff": count_diff,
                        "audit": audit_info,
                        "maintenanceWindowWallMs": wall_ms,
                        "maintenanceWindowCpuMs": cpu_ms,
                        "startedAt": now_start,
                        "finishedAt": now_end,
                    }

                    conn.execute(
                        "UPDATE pi_profiles SET active_release_id = ?, maintenance_job_id = NULL, updated_at = ? WHERE id = ?",
                        (target_release.release_id, now_end, profile_id),
                    )
                    conn.execute(
                        """
                        UPDATE pi_jobs
                        SET status = 'completed',
                            total = ?,
                            processed = ?,
                            succeeded = ?,
                            failed = 0,
                            job_params_json = ?,
                            finished_at = ?
                        WHERE id = ?
                        """,
                        (
                            len(affected_keys),
                            scanned_items,
                            len(affected_keys),
                            json.dumps(result_payload, ensure_ascii=False, separators=(",", ":")),
                            now_end,
                            job_id,
                        ),
                    )
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise

        if not verify_equivalence:
            return result_payload

        # Run full-rebuild equivalence check INSIDE the maintenance window BEFORE flipping active_release_id!
        verifier_fn = equivalence_verifier or verify_release_equivalence_against_full_rebuild
        eq_res = verifier_fn(
            store,
            compiled=compiled,
            target_release=target_release,
            max_chunk_size=cap,
        )
        now_end = utc_now_iso()
        wall_ms = round((time.perf_counter() - t_wall0) * 1000.0, 2)
        cpu_ms = round((time.process_time() - t_cpu0) * 1000.0, 2)
        eq_passed = bool(isinstance(eq_res, Mapping) and eq_res.get("equivalent") is True)

        result_payload = {
            "jobId": job_id,
            "operation": operation,
            "profileId": profile_id,
            "operator": operator,
            "reason": reason,
            "fromReleaseId": from_rel_id,
            "fromReleaseDigest": from_rel_digest,
            "toReleaseId": target_release.release_id,
            "toReleaseDigest": target_release.release_digest,
            "resumedFromJobId": resumed_from_job_id,
            "approvedCandidateCount": len(published_cands),
            "publishedCandidateIds": published_cands if (operation == "publish" and eq_passed) else [],
            "scannedItems": scanned_items,
            "affectedItems": len(affected_keys),
            "actuallyChangedItems": actually_changed_items,
            "chunksProcessed": chunks_processed,
            "scanBreakdown": scan_breakdown,
            "memberDiff": member_diff,
            "countDiff": count_diff,
            "audit": audit_info,
            "verificationFailed": not eq_passed,
            "equivalenceCheck": eq_res,
            "maintenanceWindowWallMs": wall_ms,
            "maintenanceWindowCpuMs": cpu_ms,
            "startedAt": now_start,
            "finishedAt": now_end,
        }

        if not eq_passed:
            # M2 Design §6.3: Failure MUST NOT mark release active and MUST leave maintenance_job_id set
            # without silent auto-rollback so diffs/state remain intact for diagnosis, retry, or explicit rollback.
            result_payload["status"] = "failed"
            result_payload["autoRolledBack"] = False
            diff_cnt = int(eq_res.get("diffCount") or len(eq_res.get("diffs") or [])) if isinstance(eq_res, Mapping) else 1
            err_msg = (
                f"Equivalence verification failed during {operation} "
                f"({from_rel_id} -> {target_release.release_id}): diffCount={diff_cnt}"
            )
            with store._lock:
                conn = store.get_v4_writer_conn()
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        """
                        UPDATE pi_jobs
                        SET status = 'failed',
                            total = ?,
                            processed = ?,
                            succeeded = ?,
                            failed = ?,
                            error_message = ?,
                            job_params_json = ?,
                            finished_at = ?
                        WHERE id = ?
                        """,
                        (
                            len(affected_keys),
                            scanned_items,
                            len(affected_keys),
                            max(1, diff_cnt),
                            err_msg,
                            json.dumps(result_payload, ensure_ascii=False, separators=(",", ":")),
                            now_end,
                            job_id,
                        ),
                    )
                    conn.execute("COMMIT")
                except Exception:
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
                    raise
            raise ReviewEquivalenceError(err_msg, report=result_payload)

        # Equivalence passed -> atomically bind candidates, flip active_release_id, clear maintenance lock, complete job
        with store._lock:
            conn = store.get_v4_writer_conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                if operation == "publish" and published_cands:
                    for off in range(0, len(published_cands), 400):
                        sl = published_cands[off : off + 400]
                        ph = ",".join("?" for _ in sl)
                        conn.execute(
                            f"""
                            UPDATE pi_v4_review_candidate
                            SET decided_release_id = ?, updated_at = ?
                            WHERE profile_id = ? AND id IN ({ph})
                            """,
                            [target_release.release_id, now_end, profile_id, *sl],
                        )
                conn.execute(
                    "UPDATE pi_profiles SET active_release_id = ?, maintenance_job_id = NULL, updated_at = ? WHERE id = ?",
                    (target_release.release_id, now_end, profile_id),
                )
                conn.execute(
                    """
                    UPDATE pi_jobs
                    SET status = 'completed',
                        total = ?,
                        processed = ?,
                        succeeded = ?,
                        failed = 0,
                        job_params_json = ?,
                        finished_at = ?
                    WHERE id = ?
                    """,
                    (
                        len(affected_keys),
                        scanned_items,
                        len(affected_keys),
                        json.dumps(result_payload, ensure_ascii=False, separators=(",", ":")),
                        now_end,
                        job_id,
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise

        return result_payload

    except ReviewEquivalenceError:
        raise
    except Exception as exc:
        # Failure leaves `active_release_id` untouched and keeps `maintenance_job_id = job_id` for resume or rollback!
        now_fail = utc_now_iso()
        try:
            with store._lock:
                conn = store.get_v4_writer_conn()
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    UPDATE pi_jobs
                    SET status = 'failed',
                        error_message = ?,
                        finished_at = ?
                    WHERE id = ?
                    """,
                    (str(exc), now_fail, job_id),
                )
                conn.execute("COMMIT")
        except Exception:
            pass
        raise


def _iter_group_entries_flat(groups_obj: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not isinstance(groups_obj, Mapping):
        return out
    for val in groups_obj.values():
        if isinstance(val, Mapping):
            if "items" in val or "pending" in val:
                for sub in (val.get("items") or []):
                    if isinstance(sub, Mapping) and sub.get("groupCode"):
                        out.append(dict(sub))
                for sub in (val.get("pending") or []):
                    if isinstance(sub, Mapping) and sub.get("groupCode"):
                        out.append(dict(sub))
            elif val.get("groupCode"):
                out.append(dict(val))
        elif isinstance(val, list):
            for sub in val:
                if isinstance(sub, Mapping) and sub.get("groupCode"):
                    out.append(dict(sub))
    return out


# ----------------------------------------------------------------------
# Action 3: POST /review/releases
# ----------------------------------------------------------------------

def publish_review_release(
    store: ProductIntelStore,
    *,
    profile_id: str,
    operator: str,
    reason: str,
    base_release_id: str | None = None,
    release_id: str | None = None,
    candidate_ids: list[str] | None = None,
    release_snapshot: Mapping[str, Any] | None = None,
    compiled: CompiledV4Profile | None = None,
    max_chunk_size: int = DEFAULT_MAX_CHUNK_SIZE,
    inject_chunk_error_hook: Callable[[int, sqlite3.Connection], None] | None = None,
    verify_equivalence: bool = False,
    equivalence_verifier: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Freeze approved candidates (or explicit snapshot) into a new immutable release and delta-recompute in place."""
    clean_op = str(operator or "").strip()
    clean_reason = str(reason or "").strip()
    if not clean_op:
        raise ReviewValidationError("Release publish requires non-empty 'operator'.")
    if not clean_reason:
        raise ReviewValidationError("Release publish requires non-empty 'reason'.")

    comp = _load_compiled_profile(store, profile_id, compiled)
    mstate = store.get_profile_maintenance_state(profile_id)
    active_rel_id = mstate["activeReleaseId"]

    eff_base_rel_id = str(base_release_id or "").strip() or (str(active_rel_id) if active_rel_id else None)
    if base_release_id and active_rel_id and str(base_release_id).strip() != str(active_rel_id):
        raise ReviewConflictError(
            f"baseReleaseId '{base_release_id}' does not match profile activeReleaseId '{active_rel_id}'."
        )

    from_release = (
        _compile_stored_release(store, eff_base_rel_id, compiled=comp, expected_profile_id=profile_id)
        if (eff_base_rel_id and store.get_v4_release(eff_base_rel_id) is not None)
        else (
            build_base_m2_release_from_lexicon(comp.lexicon, profile=comp)
            if comp.lexicon is not None
            else None
        )
    )

    new_rel_id = str(release_id or "").strip() or f"rel_{uuid.uuid4().hex[:12]}"
    included_cands: list[dict[str, Any]] = []

    if release_snapshot is not None:
        snap_doc = dict(release_snapshot)
        snap_doc["releaseId"] = str(snap_doc.get("releaseId") or new_rel_id)
        if eff_base_rel_id and not snap_doc.get("parentReleaseId"):
            snap_doc["parentReleaseId"] = eff_base_rel_id
        try:
            target_release = compile_m2_release(snap_doc, profile=comp)
        except V4M2ReleaseError as exc:
            raise ReviewValidationError(f"Release snapshot validation failed: {exc}") from exc
    else:
        # Build new release snapshot from base release + approved unpublished candidates
        with closing(store._open_readonly_conn()) as rconn:
            if candidate_ids is not None:
                ordered = list(dict.fromkeys(str(c).strip() for c in candidate_ids if str(c or "").strip()))
                if not ordered:
                    raise ReviewValidationError("candidateIds must not be empty when explicitly supplied.")
                ph = ",".join("?" for _ in ordered)
                rows = rconn.execute(
                    f"SELECT * FROM pi_v4_review_candidate WHERE id IN ({ph})",
                    ordered,
                ).fetchall()
                by_id = {str(r["id"]): store._row_to_review_candidate(r) for r in rows}
                missing = [cid for cid in ordered if cid not in by_id]
                if missing:
                    raise ReviewNotFoundError(f"Approved candidate(s) not found: {missing[:10]}")
                for cid in ordered:
                    c = by_id[cid]
                    if c["profileId"] != profile_id:
                        raise ReviewValidationError(f"Candidate '{cid}' does not belong to profile '{profile_id}'.")
                    if c["reviewStatus"] != "approved":
                        raise ReviewValidationError(
                            f"Candidate '{cid}' has reviewStatus={c['reviewStatus']!r}; only 'approved' candidates can be published."
                        )
                    included_cands.append(c)
            else:
                rows = rconn.execute(
                    """
                    SELECT * FROM pi_v4_review_candidate
                    WHERE profile_id = ? AND review_status = 'approved' AND decided_release_id IS NULL
                    ORDER BY distinct_item_count DESC, id ASC
                    """,
                    (profile_id,),
                ).fetchall()
                included_cands = [store._row_to_review_candidate(r) for r in rows]

        base_snap = dict(from_release.raw_snapshot) if from_release is not None else {
            "schemaVersion": RELEASE_SCHEMA_VERSION,
            "keyEncodingVersion": KEY_ENCODING_VERSION,
            "approvedRules": [],
            "declaredGroups": [],
        }

        # Merge existing rules with newly approved candidates (candidate updates same alias key cleanly)
        rules_by_ukey: dict[tuple[str, str, str], dict[str, Any]] = {}
        for r in (base_snap.get("approvedRules") or []):
            rk = (
                str(r.get("attrCode") or ""),
                str(r.get("aliasScopeKey") or ""),
                str(r.get("normalizedSurface") or ""),
            )
            rules_by_ukey[rk] = dict(r)

        for cand in included_cands:
            b_scope = cand["brandScope"]
            al_scope = format_scope_key((("brand", b_scope),)) if b_scope else ""
            ukey = (cand["attrCode"], al_scope, cand["normalizedSurface"])
            rules_by_ukey[ukey] = {
                "ruleId": f"rule_{cand['id']}",
                "attrCode": cand["attrCode"],
                "surface": cand["rawSurface"],
                "normalizedSurface": cand["normalizedSurface"],
                "ruleKind": cand.get("ruleKind") or cand.get("suggestedRuleKind") or ("nickname" if b_scope else "synonym"),
                "brandScope": b_scope,
                "targetConceptId": cand["targetConceptId"],
                "targetCanonicalName": cand.get("targetCanonicalName") or "",
                "applicableCategories": list(cand.get("applicableCategories") or []),
                "allowedFields": list(cand.get("allowedFields") or []),
                "provenance": f"review_candidate:{cand['id']}",
                "approvedBatchId": cand["batchId"],
            }

        new_snap = dict(base_snap)
        new_snap["releaseId"] = new_rel_id
        new_snap["parentReleaseId"] = eff_base_rel_id
        new_snap["approvedRules"] = sorted(rules_by_ukey.values(), key=lambda x: str(x.get("ruleId") or ""))

        lex_override = from_release.lexicon if (from_release is not None and not new_snap.get("lexiconDir")) else None
        try:
            target_release = compile_m2_release(new_snap, lexicon=lex_override, profile=comp)
        except V4M2ReleaseError as exc:
            raise ReviewValidationError(f"Compiled release validation failed: {exc}") from exc

    return _execute_in_place_recompute(
        store,
        compiled=comp,
        operation="publish",
        target_release=target_release,
        from_release=from_release,
        operator=clean_op,
        reason=clean_reason,
        included_candidate_ids=[c["id"] for c in included_cands],
        max_chunk_size=max_chunk_size,
        inject_chunk_error_hook=inject_chunk_error_hook,
        verify_equivalence=verify_equivalence,
        equivalence_verifier=equivalence_verifier,
    )


# ----------------------------------------------------------------------
# Action 4: POST /review/releases/{release_id}/rollback
# ----------------------------------------------------------------------

def rollback_review_release(
    store: ProductIntelStore,
    *,
    profile_id: str,
    target_release_id: str,
    operator: str,
    reason: str,
    compiled: CompiledV4Profile | None = None,
    max_chunk_size: int = DEFAULT_MAX_CHUNK_SIZE,
    inject_chunk_error_hook: Callable[[int, sqlite3.Connection], None] | None = None,
    verify_equivalence: bool = False,
    equivalence_verifier: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Roll back a V4 profile to a historical immutable release via reverse delta recomputation."""
    clean_op = str(operator or "").strip()
    clean_reason = str(reason or "").strip()
    clean_target = str(target_release_id or "").strip()
    if not clean_op:
        raise ReviewValidationError("Rollback requires non-empty 'operator'.")
    if not clean_reason:
        raise ReviewValidationError("Rollback requires non-empty 'reason'.")
    if not clean_target:
        raise ReviewValidationError("Rollback requires non-empty 'releaseId'.")

    comp = _load_compiled_profile(store, profile_id, compiled)
    target_release = _compile_stored_release(
        store,
        clean_target,
        compiled=comp,
        expected_profile_id=profile_id,
    )
    mstate = store.get_profile_maintenance_state(profile_id)
    cur_active_id = mstate["activeReleaseId"]
    from_release = (
        _compile_stored_release(store, str(cur_active_id), compiled=comp, expected_profile_id=profile_id)
        if (cur_active_id and store.get_v4_release(str(cur_active_id)) is not None)
        else None
    )

    return _execute_in_place_recompute(
        store,
        compiled=comp,
        operation="rollback",
        target_release=target_release,
        from_release=from_release,
        operator=clean_op,
        reason=clean_reason,
        included_candidate_ids=None,
        max_chunk_size=max_chunk_size,
        inject_chunk_error_hook=inject_chunk_error_hook,
        verify_equivalence=verify_equivalence,
        equivalence_verifier=equivalence_verifier,
    )


# ----------------------------------------------------------------------
# Full CPU Rebuild Equivalence Verifier (M2 Design §6.3 + Prompt §4)
# ----------------------------------------------------------------------

def _extract_canonical_db_state(db_path: Path, profile_id: str) -> dict[str, Any]:
    with closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=30.0)) as conn:
        conn.row_factory = sqlite3.Row
        # Identify 0-hit tree route anchor groups (created by profile tree setup, not data grouping)
        anchor_rows = conn.execute(
            """
            SELECT g.id, g.attr_code, g.status
            FROM pi_attr_groups g
            WHERE g.profile_id = ?
              AND g.hit_count = 0
              AND g.declared_in_release_id IS NULL
              AND EXISTS (SELECT 1 FROM pi_tree_nodes n WHERE n.route_group_id = g.id)
            """,
            (profile_id,),
        ).fetchall()
        anchor_ids = {str(r["id"]) for r in anchor_rows}
        anchor_totals_adj: dict[tuple[str, str], int] = defaultdict(int)
        for r in anchor_rows:
            anchor_totals_adj[(str(r["attr_code"]), str(r["status"]))] += 1

        g_rows = conn.execute(
            """
            SELECT id, attr_code, scope_key, group_code, canonical_name, status, hit_count, declared_in_release_id
            FROM pi_attr_groups
            WHERE profile_id = ? AND status IN ('active', 'pending')
            ORDER BY attr_code ASC, scope_key ASC, group_code ASC
            """,
            (profile_id,),
        ).fetchall()
        id_to_key: dict[str, tuple[str, str, str]] = {}
        groups_meta: dict[tuple[str, str, str], dict[str, Any]] = {}
        for r in g_rows:
            gid = str(r["id"])
            if gid in anchor_ids:
                continue
            gk = (str(r["attr_code"]), str(r["scope_key"]), str(r["group_code"]))
            id_to_key[gid] = gk
            groups_meta[gk] = {
                "canonicalName": str(r["canonical_name"]),
                "status": str(r["status"]),
                "hitCount": int(r["hit_count"]),
                "declared": r["declared_in_release_id"] is not None,
            }

        members_by_gkey: dict[tuple[str, str, str], set[str]] = {gk: set() for gk in groups_meta}
        for orow in conn.execute(
            """
            SELECT o.item_key, a.group_id
            FROM pi_item_observations o
            JOIN pi_attr_aliases a ON a.id = o.alias_id
            WHERE o.profile_id = ?
            """,
            (profile_id,),
        ).fetchall():
            gk = id_to_key.get(str(orow["group_id"]))
            if gk is not None:
                members_by_gkey[gk].add(str(orow["item_key"]))

        totals: dict[tuple[str, str], int] = {}
        for r in conn.execute(
            "SELECT attr_code, status, group_count FROM pi_v4_group_totals WHERE profile_id = ? AND group_count > 0",
            (profile_id,),
        ).fetchall():
            tk = (str(r["attr_code"]), str(r["status"]))
            adj = int(r["group_count"]) - anchor_totals_adj.get(tk, 0)
            if adj > 0:
                totals[tk] = adj

    return {
        "groupsMeta": groups_meta,
        "membersByGroupKey": {k: sorted(v) for k, v in members_by_gkey.items()},
        "totals": totals,
    }


def verify_release_equivalence_against_full_rebuild(
    store: ProductIntelStore,
    *,
    compiled: CompiledV4Profile,
    target_release: CompiledM2Release,
    max_chunk_size: int = DEFAULT_MAX_CHUNK_SIZE,
) -> dict[str, Any]:
    """Compare live in-place DB against a fresh full-CPU rebuild at the exact same item watermark.

    Verifies:
    - Identical group catalog (group_code, attr_code, scope_key, canonical_name, status, hit_count, 0-hit declared groups)
    - Identical deduplicated item memberships per group
    - Identical `pi_v4_group_totals`
    - A10 = 0 drift / 0 conflicts on BOTH databases.
    """
    profile_id = compiled.profile_id
    # Read all items from the live DB at current watermark
    with closing(store._open_readonly_conn()) as rconn:
        item_rows = rconn.execute(
            """
            SELECT item_key, source_dataset, source_record_id, source_revision,
                   input_text, input_images_json, bound_fields_json, oov_evidences_json,
                   routed_category, attributes_json, matched_node_path_json, trace_json,
                   content_hash, status, last_success_release_id
            FROM pi_items
            WHERE profile_id = ? AND item_key IS NOT NULL AND item_key != ''
              AND (LOWER(COALESCE(status, 'completed')) IN ('completed', 'ok') OR last_success_release_id IS NOT NULL)
            ORDER BY item_key ASC
            """,
            (profile_id,),
        ).fetchall()

    with tempfile.TemporaryDirectory(prefix="v4_m2_equiv_rebuild_") as td:
        fresh_store = ProductIntelStore(Path(td))
        # Create minimal matching profile row in fresh_store so foreign keys match
        now = utc_now_iso()
        with fresh_store._lock, closing(fresh_store._connect()) as fconn, fconn:
            fconn.execute(
                """
                INSERT INTO pi_profiles (
                    id, name, description, discover_undiscovered, version, created_at, updated_at
                ) VALUES (?, ?, '', 0, ?, ?, ?)
                """,
                (profile_id, compiled.profile_name, compiled.profile_version, now, now),
            )

        rebuilt_entries: list[dict[str, Any]] = []
        for irow in item_rows:
            field_texts = _safe_json_loads(irow["bound_fields_json"], {})
            images = _safe_json_loads(irow["input_images_json"], [])
            oov_evs = _safe_json_loads(irow["oov_evidences_json"], [])
            persisted_attrs = _safe_json_loads(irow["attributes_json"], {})
            node_path = _safe_json_loads(irow["matched_node_path_json"], [])
            trace_obj = _safe_json_loads(irow["trace_json"], {})
            ds = str(irow["source_dataset"] or "")
            binding = compiled.bindings_by_dataset.get(ds) if ds else None

            base_res = {
                "recordId": str(irow["source_record_id"] or ""),
                "sourceDataset": ds,
                "status": "ok",
                "category": str(irow["routed_category"] or ""),
                "attributes": restore_m1_base_attributes(persisted_attrs if isinstance(persisted_attrs, Mapping) else {}),
                "groups": {},
                "oovEvidences": oov_evs if isinstance(oov_evs, list) else [],
                "matchedNodePath": node_path if isinstance(node_path, list) else [],
                "contentHash": str(irow["content_hash"] or ""),
                "trace": trace_obj if isinstance(trace_obj, dict) else {},
            }
            grouped = apply_v4_m2_grouping(
                compiled=compiled,
                m2_release=target_release,
                item_result=base_res,
                field_texts=field_texts if isinstance(field_texts, dict) else {},
                binding=binding,
            )
            rebuilt_entries.append(
                {
                    "result": grouped,
                    "fieldTexts": field_texts if isinstance(field_texts, dict) else {},
                    "images": images if isinstance(images, list) else [],
                    "inputText": str(irow["input_text"] or ""),
                    "sourceRevision": irow["source_revision"],
                    "itemKey": str(irow["item_key"]),
                }
            )

        commit_v4_chunk(
            fresh_store,
            profile_id=profile_id,
            profile_version=compiled.profile_version,
            items=rebuilt_entries,
            m2_release=target_release,
            compact_trace=True,
            seed_declared_groups=True,
            max_chunk_size=max_chunk_size,
        )
        fresh_store.close_v4_writer(checkpoint_truncate=True)

        inc_state = _extract_canonical_db_state(store.db_path, profile_id)
        full_state = _extract_canonical_db_state(fresh_store.db_path, profile_id)

        a10_inc = score_a10(export_ledger_snapshot_from_sqlite(store.db_path, profile_id=profile_id))
        a10_full = score_a10(export_ledger_snapshot_from_sqlite(fresh_store.db_path, profile_id=profile_id))

    diffs: list[str] = []
    if inc_state["groupsMeta"] != full_state["groupsMeta"]:
        inc_keys = set(inc_state["groupsMeta"].keys())
        full_keys = set(full_state["groupsMeta"].keys())
        only_inc = sorted(inc_keys - full_keys)
        only_full = sorted(full_keys - inc_keys)
        if only_inc:
            diffs.append(f"groups_only_in_incremental:{only_inc[:5]}")
        if only_full:
            diffs.append(f"groups_only_in_full_rebuild:{only_full[:5]}")
        for k in sorted(inc_keys & full_keys):
            if inc_state["groupsMeta"][k] != full_state["groupsMeta"][k]:
                diffs.append(f"group_meta_diff:{k}:inc={inc_state['groupsMeta'][k]} vs full={full_state['groupsMeta'][k]}")
    if inc_state["membersByGroupKey"] != full_state["membersByGroupKey"]:
        for k in sorted(set(inc_state["membersByGroupKey"].keys()) | set(full_state["membersByGroupKey"].keys())):
            mi = inc_state["membersByGroupKey"].get(k, [])
            mf = full_state["membersByGroupKey"].get(k, [])
            if mi != mf:
                diffs.append(f"member_diff:{k}:inc={len(mi)} vs full={len(mf)}")
    if inc_state["totals"] != full_state["totals"]:
        diffs.append(f"totals_diff:inc={inc_state['totals']} vs full={full_state['totals']}")
    a10_inc_ok = (a10_inc.get("status") == "pass" and int(a10_inc.get("drift_groups") or 0) == 0) or (
        len(item_rows) == 0
        and len(inc_state["groupsMeta"]) == 0
        and int(a10_inc.get("drift_groups") or 0) == 0
    )
    a10_full_ok = (a10_full.get("status") == "pass" and int(a10_full.get("drift_groups") or 0) == 0) or (
        len(item_rows) == 0
        and len(full_state["groupsMeta"]) == 0
        and int(a10_full.get("drift_groups") or 0) == 0
    )
    if not a10_inc_ok:
        diffs.append(f"a10_incremental_failed:{a10_inc}")
    if not a10_full_ok:
        diffs.append(f"a10_full_rebuild_failed:{a10_full}")

    return {
        "equivalent": len(diffs) == 0,
        "itemWatermarkCount": len(item_rows),
        "incrementalGroupCount": len(inc_state["groupsMeta"]),
        "fullRebuildGroupCount": len(full_state["groupsMeta"]),
        "diffCount": len(diffs),
        "diffs": diffs[:20],
        "a10Incremental": a10_inc,
        "a10FullRebuild": a10_full,
    }
