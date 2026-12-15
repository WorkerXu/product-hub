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

from collections import Counter, defaultdict
from contextlib import closing
import hashlib
import json
import logging
from pathlib import Path
import random
import sqlite3
import threading
import tempfile
import time
from typing import Any, Mapping
import uuid

from geefox_actuator.models.events import utc_now_iso
from product_intel.store import ProductIntelStore
from product_intel.v4_grouping import (
    apply_v4_m2_grouping,
    iter_multi_atoms,
    normalize_oov_evidence_surface,
    restore_m1_base_attributes,
)
from product_intel.v4_ledger import (
    DEFAULT_MAX_CHUNK_SIZE,
    commit_v4_chunk,
    extract_persisted_group_ids,
)
from product_intel.v4_m2_release import (
    CompiledM2Release,
    compile_m2_release,
)
from product_intel.v4_profile import CompiledV4Profile, load_v4_profile_from_store
from tools.attr_eval.adapter_product_intel import (
    export_ledger_snapshot_from_sqlite,
    is_legal_alias_group_scope,
)
from tools.attr_eval.score import score_a10


from .v4_review_decisions import (
    ReviewConflictError,
    ReviewNotFoundError,
    ReviewValidationError,
    ReviewForbiddenError,
    ReviewActor,
    script_actor,
    definition,
    sync_definitions,
    release_from_conn,
    create_profile_concept_and_approve,
    submit_review_decisions,
)


logger = logging.getLogger(__name__)
_LIVE_JOBS: set[str] = set()
_JOBS_LOCK = threading.RLock()


def recover_review_jobs(store):
    with closing(store._connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute("""SELECT j.id FROM pi_jobs j JOIN pi_profiles p ON p.maintenance_job_id=j.id
            WHERE j.status IN ('queued','running') AND j.dataset_name IN ('v4_release_publish','v4_release_rollback')""")
        with _JOBS_LOCK:
            for r in rows.fetchall():
                if r[0] not in _LIVE_JOBS:
                    conn.execute(
                        """UPDATE pi_jobs SET status='failed',error_message='interrupted',
                                    job_params_json=json_set(COALESCE(job_params_json,'{}'),'$.phase','failed'),finished_at=?
                                    WHERE id=?""",
                        (utc_now_iso(), r[0]),
                    )


__all__ = [
    "ReviewConflictError",
    "ReviewNotFoundError",
    "ReviewValidationError",
    "ReviewForbiddenError",
    "ReviewEquivalenceError",
    "submit_review_decisions",
    "create_profile_concept_and_approve",
    "publish_review_release",
    "rollback_review_release",
    "preview_review_release",
    "verify_release_equivalence_against_full_rebuild",
    "compute_release_diff",
    "recover_review_jobs",
]


class ReviewEquivalenceError(RuntimeError):
    """Raised when the mandatory equivalence check detects drift against full CPU rebuild."""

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

    def signatures(release):
        return (
            {
                pc["conceptId"]: (
                    pc["canonicalName"],
                    pc.get("brandScope"),
                    sorted(pc["applicableCategories"]),
                    sorted(pc["allowedFields"]),
                )
                for pc in release.raw_snapshot.get("profileConcepts", [])
            }
            if release
            else {}
        )

    previous, current = signatures(old_release), signatures(new_release)
    multi_attrs = {
        a["code"]
        for branch in compiled.branches_by_category.values()
        for a in branch.effective_attrs
        if a.get("multiValue")
    }
    pc_diff = dict(
        multiValueAttrs=multi_attrs,
        profileConceptsAdded=current.keys() - previous.keys(),
        profileConceptsRemoved=previous.keys() - current.keys(),
        profileConceptsModified={k for k in previous.keys() & current.keys() if previous[k] != current[k]},
    )
    if old_release is None:
        return {
            **pc_diff,
            "requiresFullScan": True,
            "fullScanReasons": ["no_prior_release"],
            "lexiconChanged": True,
            "removedOrChangedRules": [],
            "addedOrChangedRules": list(new_release.rules_by_key.values()),
            "changedEquivalenceConceptIds": set(new_release.equivalence_map.keys()),
            "changedBrandOnlyKeys": set(new_release.brand_only_allowed_brands.keys())
            if new_release.brand_only_allowed_brands
            else set(),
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
            for p in a.get("scopeAttrCodes") or []:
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
        **pc_diff,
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
        "fromProfileConceptGroups": 0,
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

    # Path 1d also catches members whose alias disappeared or changed scope.
    removed = sorted(set(diff.get("profileConceptsRemoved", ())) | set(diff.get("profileConceptsModified", ())))
    for start in range(0, len(removed), 400):
        ids = removed[start : start + 400]
        aliases = conn.execute(
            f"""SELECT a.id FROM pi_attr_groups g JOIN pi_attr_aliases a ON a.group_id=g.id
            WHERE g.profile_id=? AND g.target_concept_id IN ({",".join("?" * len(ids))})""",
            [profile_id, *ids],
        )
        _collect_obs_for_alias_ids({r[0] for r in aliases}, breakdown_key="fromProfileConceptGroups")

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
            # Rejected profile-rule atoms have no pending ledger entry either. Include
            # missing/conflicting/other brands so rollback restores that pending entry.
            scope = "" if r.target_concept_id.startswith("pconcept_") else r.brand_scope
            oov_surfs_by_brand[scope][r.attr_code].add(r.normalized_surface)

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

    # Scan bound fields even when the currently projected slot is occupied by
    # an image. A withdrawn alias may also unblock a previously masked image.
    # Indexed by (profile_id, routed_category, canonical_brand) to catch prior MISSING / dual-slot items.
    field_scan_rules: list[Any] = list(add_rules)
    if rem_rules:
        seen_fkeys = {(r.attr_code, r.alias_scope_key, r.normalized_surface) for r in field_scan_rules}
        for r in rem_rules:
            # Removing a rule can unblock a competing rule in target_release that previously abstained on conflict
            if target_release.visual_binding or (r.attr_code, r.brand_scope) in target_release.rules_by_attr_brand or (
                r.attr_code,
                "",
            ) in target_release.rules_by_attr_brand:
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
                clauses.append("(canonical_brand = ? OR canonical_brand IS NULL)")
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

            multi_attrs = diff["multiValueAttrs"] & rules_by_attr.keys()
            extra_columns = ", attributes_json" if multi_attrs else ""
            cur = conn.execute(
                f"SELECT item_key, routed_category, bound_fields_json{extra_columns} FROM pi_items WHERE {where_sql}",
                params,
            )
            for row in cur:
                scanned += 1
                ik = str(row["item_key"])
                if ik in affected:
                    continue
                cat = str(row["routed_category"] or "")
                field_texts = _safe_json_loads(row["bound_fields_json"], {})
                if not isinstance(field_texts, Mapping):
                    field_texts = {}
                # M1 may have already parsed atoms from structured inputs absent from
                # bound_fields_json. Look through the original slot on re-publication.
                attributes = None
                hit = False
                for ac, ac_rules in rules_by_attr.items():
                    applicable_r = [
                        r for r in ac_rules if (not r.applicable_categories or cat in r.applicable_categories)
                    ]
                    if not applicable_r:
                        continue
                    if ac in multi_attrs:
                        if attributes is None:
                            attributes = _safe_json_loads(row["attributes_json"], {})
                        slot = attributes.get(ac) or {}
                        original = slot.get("_m1OriginalSlot", slot)
                        for raw, field in iter_multi_atoms(original):
                            norm = lex_t.normalize(raw, attr_code=ac)
                            if any(
                                r.normalized_surface == norm
                                and target_release.rule_matches_context(r, category=cat, source_field=field)
                                for r in applicable_r
                            ):
                                hit = True
                                break
                        if hit:
                            break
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
        (str(r["attr_code"]), str(r["scope_key"]), str(r["group_code"])): int(r["hit_count"] or 0) for r in g_rows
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
    store,
    *,
    profile_id,
    operation,
    target_release_id,
    operator,
    preview_fingerprint,
    idempotency_key,
    base_release_id,
    candidate_ids=None,
    release_snapshot=None,
    reason="",
    max_chunk_size=32,
    inject_chunk_error_hook=None,
    async_execution=False,
    _session=None,
):
    if not preview_fingerprint or not idempotency_key.strip() or not 1 <= max_chunk_size <= 32:
        raise ReviewValidationError("invalid_release_request")
    actor = _session if isinstance(_session, ReviewActor) else script_actor(operator)
    operator = actor.operator
    t_wall0 = time.perf_counter()
    t_cpu0 = time.process_time()
    now_start = utc_now_iso()
    job_id = f"pijob_{uuid.uuid4().hex[:10]}"
    ds_name = "v4_release_publish" if operation == "publish" else "v4_release_rollback"
    request_fp = _sha256_json(
        [
            operation,
            preview_fingerprint,
            actor.audit(),
            reason,
            base_release_id,
            target_release_id,
            sorted(candidate_ids) if candidate_ids is not None else None,
            release_snapshot,
            max_chunk_size,
        ]
    )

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
            existing = conn.execute(
                """SELECT * FROM pi_jobs WHERE profile_id=? AND dataset_name=?
                AND json_extract(job_params_json,'$.idempotencyKey')=? LIMIT 1""",
                (profile_id, ds_name, idempotency_key),
            ).fetchone()
            if existing:
                saved = json.loads(existing["job_params_json"])
                if saved["requestFingerprint"] != request_fp:
                    raise ReviewConflictError("idempotency_conflict")
                if existing["status"] == "failed" and not async_execution:
                    if saved.get("verificationFailed"):
                        raise ReviewEquivalenceError("equivalence_verification_failed", report=saved)
                    raise ReviewConflictError("release_failed", jobId=existing["id"])
                conn.rollback()
                return {**saved, "status": existing["status"], "jobId": existing["id"], "idempotentReplay": True}
            try:
                compiled, from_release, target_release, cands, audit, prev = _prepare(
                    conn,
                    store,
                    profile_id,
                    operation,
                    base_release_id,
                    target_release_id,
                    candidate_ids,
                    release_snapshot,
                    locked=True,
                )
            except (ReviewNotFoundError, ValueError, KeyError) as exc:
                if isinstance(exc, ReviewConflictError):
                    raise
                seq = conn.execute(
                    "SELECT change_seq FROM pi_profile_state_seq WHERE profile_id=?", (profile_id,)
                ).fetchone()
                if not seq:
                    raise ReviewNotFoundError(profile_id) from exc
                raise ReviewConflictError("preview_stale", currentProfileChangeSeq=seq[0]) from exc
            if audit["previewFingerprint"] != preview_fingerprint:
                raise ReviewConflictError("preview_stale", currentProfileChangeSeq=audit["profileChangeSeq"])
            from_rel_id, from_rel_digest = base_release_id, from_release.release_digest
            included_candidate_ids = [c["id"] for c in cands]
            cur_maint_id = conn.execute(
                "SELECT maintenance_job_id FROM pi_profiles WHERE id=?", (profile_id,)
            ).fetchone()[0]
            extra_interrupted_rel_ids.update(prev.get("interruptedReleaseIds", []))
            if cur_maint_id:
                resumed_from_job_id = cur_maint_id
                prev_to = prev.get("toReleaseId")
                extra_interrupted_rel_ids.update(v for v in (prev.get("fromReleaseId"), prev_to) if v)
                if prev_to and prev_to not in (target_release.release_id, from_rel_id):
                    interrupted_target_release = release_from_conn(conn, compiled, prev_to)

            # Persist immutable target release snapshot into pi_v4_release (if absent)
            existing_rel = conn.execute(
                "SELECT release_id,profile_id,release_digest FROM pi_v4_release WHERE release_id = ?",
                (target_release.release_id,),
            ).fetchone()
            if existing_rel and (existing_rel[1] != profile_id or existing_rel[2] != target_release.release_digest):
                raise ReviewConflictError("immutable_release_conflict")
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
                **actor.audit(),
                **audit,
                "jobId": job_id,
                "idempotencyKey": idempotency_key,
                "requestFingerprint": request_fp,
                "phase": "scan",
                "chunksProcessed": 0,
                "totalChunks": 0,
                "interruptedReleaseIds": sorted(extra_interrupted_rel_ids),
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
            with _JOBS_LOCK:
                conn.execute("COMMIT")
                _LIVE_JOBS.add(job_id)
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
    def run():
        try:
            diff = _recovery_diff(from_release, target_release, compiled, interrupted_target_release)
            with closing(store._open_readonly_conn()) as rconn:
                before_counts = _snapshot_counts_conn(rconn, profile_id)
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

            def progress(phase):
                init_job_params.update(
                    phase=phase, chunksProcessed=chunks_processed, totalChunks=(len(affected_keys) + cap - 1) // cap
                )
                store.update_job(
                    job_id,
                    jobParams=init_job_params,
                    total=len(affected_keys),
                    processed=min(chunks_processed * cap, len(affected_keys)),
                )

            progress("recompute")
            for chunk_idx, off in enumerate(range(0, len(affected_keys), cap)):
                batch_keys = affected_keys[off : off + cap]
                ph = ",".join("?" for _ in batch_keys)
                with closing(store._open_readonly_conn()) as rconn:
                    item_rows = rconn.execute(
                        f"""
                        SELECT id, item_key, source_dataset, source_record_id, source_revision,
                               input_text, input_images_json, bound_fields_json, oov_evidences_json,
                               routed_category, attributes_json, groups_json, matched_node_path_json,
                               trace_json, content_hash, image_triggered, last_attempt_status, last_attempt_error, last_attempt_at
                        FROM pi_items
                        WHERE profile_id = ? AND item_key IN ({ph})
                        ORDER BY item_key ASC
                        """,
                        [profile_id, *batch_keys],
                    ).fetchall()

                chunk_entries: list[dict[str, Any]] = []

                for irow in item_rows:
                    ik = str(irow["item_key"])
                    new_res, field_texts, _, _, changed = _regroup(irow, compiled, target_release)
                    input_text = irow["input_text"] or ""
                    images = _safe_json_loads(irow["input_images_json"], [])
                    actually_changed_items += int(changed)
                    chunk_entries.append(
                        {
                            "result": new_res,
                            "m1OovEvidences": _safe_json_loads(irow["oov_evidences_json"], []) if compiled.visual_contract else None,
                            "fieldTexts": field_texts,
                            "images": images if isinstance(images, list) else [],
                            "inputText": input_text,
                            "sourceRevision": irow["source_revision"],
                            "itemKey": ik,
                        }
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
                progress("recompute")
                for k in ledger_agg:
                    ledger_agg[k] += int(c_stats.get(k) or 0)

            # ------------------------------------------------------------------
            # Finalize: Reconcile directory, verify A10=0, mandatory full-rebuild equivalence check,
            # then atomically flip active_release_id & end maintenance (M2 Design §6.3).
            # ------------------------------------------------------------------
            progress("reconcile")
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

                    conn.execute("COMMIT")
                except Exception:
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
                    raise

            progress("verification")
            # Do not promote a result if anything changed while the independent verifier ran.
            with closing(store._open_readonly_conn()) as check:
                verify_seq = check.execute(
                    "SELECT change_seq FROM pi_profile_state_seq WHERE profile_id=?", (profile_id,)
                ).fetchone()[0]
            try:
                eq_res = verify_release_equivalence_against_full_rebuild(
                    store,
                    compiled=compiled,
                    target_release=target_release,
                    max_chunk_size=cap,
                )
            except Exception as exc:
                eq_res = {"equivalent": False, "diffs": [str(exc)], "diffCount": 1}
            now_end = utc_now_iso()
            wall_ms = round((time.perf_counter() - t_wall0) * 1000.0, 2)
            cpu_ms = round((time.process_time() - t_cpu0) * 1000.0, 2)
            eq_passed = bool(isinstance(eq_res, Mapping) and eq_res.get("equivalent") is True)

            result_payload = {
                **init_job_params,
                "phase": "completed" if eq_passed else "failed",
                "profileId": profile_id,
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
                diff_cnt = (
                    int(eq_res.get("diffCount") or len(eq_res.get("diffs") or [])) if isinstance(eq_res, Mapping) else 1
                )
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
                    current = conn.execute(
                        """SELECT p.maintenance_job_id,s.change_seq
                        FROM pi_profiles p JOIN pi_profile_state_seq s ON s.profile_id=p.id WHERE p.id=?""",
                        (profile_id,),
                    ).fetchone()
                    if not current or current[0] != job_id or current[1] != verify_seq:
                        raise ReviewConflictError("verification_state_changed", jobId=job_id)
                    if operation == "publish" and published_cands:
                        for off in range(0, len(published_cands), 400):
                            sl = published_cands[off : off + 400]
                            ph = ",".join("?" for _ in sl)
                            conn.execute(
                                f"""
                                UPDATE pi_v4_review_candidate
                                SET decided_release_id = ?, updated_at = ?, row_version=row_version+1
                                WHERE profile_id = ? AND id IN ({ph})
                                """,
                                [target_release.release_id, now_end, profile_id, *sl],
                            )
                    sync_definitions(conn, profile_id, target_release)
                    result_payload["activeProfileConceptIds"] = sorted(target_release.profile_concepts_by_id)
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

            store._notify("release_activated", target_release.release_id, {"profileId": profile_id})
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
                            job_params_json = json_set(job_params_json,'$.phase','failed','$.finishedAt',?),
                            finished_at = ?
                        WHERE id = ?
                        """,
                        (str(exc), now_fail, now_fail, job_id),
                    )
                    conn.execute("COMMIT")
            except Exception:
                logger.exception("Failed to persist interruption of review job %s", job_id)
            raise
        finally:
            with _JOBS_LOCK:
                _LIVE_JOBS.discard(job_id)

    if not async_execution:
        return run()

    def background():
        try:
            run()
        except Exception:
            # run() persists the diagnostic and deliberately retains the maintenance lock.
            logger.exception("Review job %s failed", job_id)

    try:
        threading.Thread(target=background, name=job_id, daemon=True).start()
    except Exception as exc:
        with _JOBS_LOCK:
            _LIVE_JOBS.discard(job_id)
        store.update_job(job_id, status="failed", errorMessage=str(exc), finishedAt=utc_now_iso())
        raise
    return dict(jobId=job_id, profileId=profile_id, status="running", toReleaseId=target_release.release_id)


def _iter_group_entries_flat(groups_obj: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not isinstance(groups_obj, Mapping):
        return out
    for val in groups_obj.values():
        if isinstance(val, Mapping):
            if "items" in val or "pending" in val:
                for sub in val.get("items") or []:
                    if isinstance(sub, Mapping) and sub.get("groupCode"):
                        out.append(dict(sub))
                for sub in val.get("pending") or []:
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
# Shared preparation for read-only preview and atomic maintenance lock acquisition
# ----------------------------------------------------------------------


def _prepare(conn, store, pid, mode, base, target, candidate_ids, snapshot, *, locked=False):
    row = conn.execute(
        """SELECT p.active_release_id,p.maintenance_job_id,s.change_seq,j.status,j.job_params_json
        FROM pi_profiles p JOIN pi_profile_state_seq s ON s.profile_id=p.id
        LEFT JOIN pi_jobs j ON j.id=p.maintenance_job_id WHERE p.id=?""",
        (pid,),
    ).fetchone()
    if not row:
        raise ReviewNotFoundError(pid)
    active, lock, seq, status, params = row
    if lock and status in ("running", "queued"):
        raise ReviewConflictError("maintenance_already_running", jobId=lock)
    if base != active:
        raise ReviewConflictError("preview_stale" if locked else "stale_base_release", currentProfileChangeSeq=seq)
    if mode not in ("publish", "rollback") or (mode == "rollback" and (not target or candidate_ids is not None)):
        raise ReviewValidationError("invalid_preview_scope")
    ids = sorted(set(candidate_ids)) if candidate_ids is not None else None
    if ids == []:
        raise ReviewValidationError("invalid_preview_scope")
    scope = [pid, mode, base, target, ids]
    # Never reuse request or service caches here. Every DB read shares conn's snapshot.
    compiled = load_v4_profile_from_store(store, pid, conn=conn)
    prior = release_from_conn(conn, compiled, active)
    rid = target or "rel_" + _sha256_json([scope, seq])[:16]
    scope = [pid, mode, base, rid, ids]
    cands = []
    if mode == "rollback":
        dest = release_from_conn(conn, compiled, rid)
    elif snapshot is not None:
        doc = dict(snapshot)
        doc.setdefault("releaseId", rid)
        doc.setdefault("parentReleaseId", base)
        dest = compile_m2_release(doc, profile=compiled)
    else:
        rows = conn.execute(
            """SELECT * FROM pi_v4_review_candidate WHERE profile_id=? AND review_status='approved'
                       AND decided_release_id IS NULL ORDER BY id""",
            (pid,),
        )
        selected = set(ids) if ids is not None else None
        cands = [
            store._row_to_review_candidate(r, include_samples=False)
            for r in rows
            if selected is None or r["id"] in selected
        ]
        if ids is not None and len(cands) != len(ids):
            raise ReviewConflictError(
                "preview_stale" if locked else "already_published_immutable", currentProfileChangeSeq=seq
            )
        doc = dict(prior.raw_snapshot, releaseId=rid, parentReleaseId=base)
        rules = {(r["attrCode"], r["aliasScopeKey"], r["normalizedSurface"]): dict(r) for r in doc["approvedRules"]}
        concepts = {pc["conceptId"]: pc for pc in doc.get("profileConcepts", [])}
        groups = list(doc["declaredGroups"])
        decision_targets = {}
        for c in cands:
            brand = prior.resolve_representative_concept_id(c["brandScope"]) or ""
            scope_key = "brand:" + brand if brand else ""
            k = (c["attrCode"], scope_key, c["normalizedSurface"])
            tid = c["targetConceptId"]
            if decision_targets.setdefault(k, tid) != tid:
                raise ReviewConflictError("same_key_multi_target_conflict", candidateId=c["id"])
            rules[k] = dict(
                ruleId="rule_" + c["id"],
                attrCode=c["attrCode"],
                surface=c["rawSurface"],
                normalizedSurface=k[2],
                ruleKind=c["ruleKind"] or c["suggestedRuleKind"],
                brandScope=brand,
                targetConceptId=tid,
                targetCanonicalName=c["targetCanonicalName"],
                applicableCategories=c["applicableCategories"],
                allowedFields=c["allowedFields"],
                provenance="review_candidate:" + c["id"],
                approvedBatchId=c["batchId"],
            )
            if tid and tid.startswith("pconcept_") and tid not in concepts:
                reg = conn.execute(
                    """SELECT * FROM pi_v4_profile_concepts WHERE profile_id=?
                              AND concept_id=? AND status='staged'""",
                    (pid, tid),
                ).fetchone()
                if not reg:
                    raise ReviewConflictError("preview_stale", currentProfileChangeSeq=seq)
                pc = concepts[tid] = definition(reg)
                created = conn.execute(
                    """SELECT id FROM pi_jobs WHERE profile_id=?
                    AND dataset_name='v4_profile_concept_create' AND rule_id=?""",
                    (pid, reg["created_idempotency_key"]),
                ).fetchone()
                if created:
                    pc["provenance"] = "review_ui:" + created["id"]
                groups.append(
                    dict(
                        attrCode=pc["attrCode"],
                        scopeKey=scope_key,
                        targetConceptId=tid,
                        canonicalName=pc["canonicalName"],
                        valueType="coarse" if pc["granularity"] == "coarse" else "concept",
                    )
                )
        for tid, pc in concepts.items():
            b = pc["brandScope"]
            k = (pc["attrCode"], "brand:" + b if b else "", pc["normalizedCanonicalName"])
            rule = rules.get(k)
            if rule and rule["targetConceptId"] != tid:
                raise ReviewConflictError("same_key_multi_target_conflict")
            rules[k] = dict(
                rule or {},
                ruleId="rule_pconcept_canon_" + tid,
                ruleKind="official",
                attrCode=k[0],
                brandScope=b,
                targetConceptId=tid,
                surface=pc["canonicalName"],
                applicableCategories=pc["applicableCategories"],
                allowedFields=pc["allowedFields"],
                provenance=rule["provenance"] if rule else pc["provenance"],
            )
        doc.update(approvedRules=list(rules.values()), profileConcepts=list(concepts.values()), declaredGroups=groups)
        dest = compile_m2_release(doc, lexicon=prior.lexicon, profile=compiled)
    fingerprint = _sha256_json(
        [seq, scope, prior.release_digest, dest.release_digest, compiled.lexicon.manifest_sha256]
    )
    pending = [c["id"] for c in cands if c["spotCheckStatus"] == "pending_spot_check"]
    audit = dict(
        profileChangeSeq=seq,
        previewFingerprint=fingerprint,
        pendingSpotCheckCandidateIds=pending,
        pendingSpotCheckCount=len(pending),
        addedProfileConceptIds=sorted(dest.profile_concepts_by_id.keys() - prior.profile_concepts_by_id.keys()),
    )
    return compiled, prior, dest, cands, audit, _safe_json_loads(params, {})


def restore_m1_entry(row, binding=None, *, compiled=None):
    """Use the stored M1 evidence, including original slots displaced by M2."""
    fields = _safe_json_loads(row["bound_fields_json"], None)
    if not isinstance(fields, dict) or (not fields and str(row["input_text"] or "").strip()):
        raise ReviewValidationError("missing_bound_fields", "Missing bound_fields_json for " + row["item_key"])
    persisted = _safe_json_loads(row["attributes_json"], {})
    ds = row["source_dataset"] or ""
    trace = _safe_json_loads(row["trace_json"], {})
    if compiled:
        binding = compiled.binding_for(ds, trace.get("bindingRuleId"))
    plan = trace.get("visual")
    if plan:
        slots = {}
        for code, decision in plan["slots"].items():
            slots[code] = {k: v for k, v in decision.items() if k not in ("applied", "projectionReason")}
        trace["visual"] = dict(plan, slots=slots)
        if _sha256_json(trace["visual"]) != trace.get("visualEvidenceDigest"):
            raise ReviewValidationError("visual_evidence_digest_mismatch")
    elif trace.get("visualEvidenceDigest") or any(
        isinstance(v, dict) and v.get("source") == "image" for v in persisted.values()
    ):
        raise ReviewValidationError("missing_visual_evidence")
    if "calls" not in trace:
        route = trace.get("route") or {}
        trace["calls"] = {k: route[k] for k in ("calls4b", "calls4bImage", "calls4bText") if k in route}
        if "image_triggered" in row.keys() and row["image_triggered"]:
            trace["calls"].setdefault("calls4bImage", 1)
    data = dict(
        recordId=row["source_record_id"] or "",
        sourceDataset=ds,
        status="ok",
        category=row["routed_category"] or "",
        attributes=restore_m1_base_attributes(persisted),
        groups={},
        oovEvidences=_safe_json_loads(row["oov_evidences_json"], []),
        matchedNodePath=_safe_json_loads(row["matched_node_path_json"], []),
        contentHash=row["content_hash"] or "",
        calls={}, trace=trace,
    )
    return dict(result=data, fieldTexts=fields, binding=binding,
                images=_safe_json_loads(row["input_images_json"], []))


def _regroup(row, compiled, release):
    entry = restore_m1_entry(row, compiled=compiled)
    fields = entry["fieldTexts"]
    persisted = _safe_json_loads(row["attributes_json"], {})
    result = apply_v4_m2_grouping(
        compiled=compiled,
        m2_release=release,
        item_result=entry["result"],
        field_texts=fields,
        binding=entry["binding"],
    )

    def groups(obj):
        return {
            (str(g.get("attrCode")), str(g.get("scopeKey") or ""), str(g.get("groupCode"))): g
            for g in _iter_group_entries_flat(obj)
        }

    before = groups(_safe_json_loads(row["groups_json"], {}))
    after = groups(result["groups"])
    return result, fields, before, after, before.keys() != after.keys() or result["attributes"] != persisted


def _recovery_diff(prior, dest, compiled, interrupted):
    diff = compute_release_diff(prior, dest, compiled=compiled)
    if interrupted:
        other = compute_release_diff(interrupted, dest, compiled=compiled)
        diff["requiresFullScan"] |= other["requiresFullScan"]
        for key in ("removedOrChangedRules", "addedOrChangedRules", "fullScanReasons"):
            diff[key].extend(item for item in other[key] if item not in diff[key])
        for key in (
            "changedEquivalenceConceptIds",
            "changedBrandOnlyKeys",
            "profileConceptsRemoved",
            "profileConceptsModified",
        ):
            diff[key] |= other[key]
    return diff


def preview_review_release(
    store,
    *,
    profile_id,
    mode="publish",
    base_release_id=None,
    target_release_id=None,
    candidate_ids=None,
    release_snapshot=None,
    exact_preview_max_items=20000,
):
    if not 1 <= exact_preview_max_items <= 20000:
        raise ReviewValidationError("invalid_preview_limit")
    with closing(store._open_readonly_conn()) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        comp, prior, dest, cands, audit, prev = _prepare(
            conn, store, profile_id, mode, base_release_id, target_release_id, candidate_ids, release_snapshot
        )
        interrupted_id = prev.get("toReleaseId")
        interrupted = release_from_conn(conn, comp, interrupted_id) if interrupted_id else None
        diff = _recovery_diff(prior, dest, comp, interrupted)
        keys, scanned, breakdown = _find_affected_item_keys_conn(
            conn,
            profile_id=profile_id,
            old_release=prior,
            target_release=dest,
            diff=diff,
            extra_interrupted_release_ids=set(prev.get("interruptedReleaseIds", []))
            | {interrupted_id, prev.get("fromReleaseId")},
        )
        n = len(keys)
        estimated = n > exact_preview_max_items
        seed = int(audit["previewFingerprint"][:16], 16)
        sample = random.Random(seed).sample(sorted(keys), min(5000, n)) if estimated else keys
        before, after, matched, extra = Counter(), Counter(), Counter(), Counter()
        examples = defaultdict(list)
        changed = 0
        labels = {}
        selected = {(c["targetConceptId"], c["normalizedSurface"]) for c in cands}
        for offset in range(0, len(sample), 400):
            batch = sample[offset : offset + 400]
            for row in conn.execute(
                "SELECT * FROM pi_items WHERE profile_id=? AND item_key IN ("
                + ",".join("?" * len(batch))
                + ") ORDER BY item_key",
                [profile_id, *batch],
            ):
                _, _, old, new, delta = _regroup(row, comp, dest)
                changed += int(delta)
                before.update(old.keys())
                after.update(new.keys())
                for k, g in {**old, **new}.items():
                    labels[k] = g.get("canonicalName")
                for g in new.values():
                    tid = g.get("targetConceptId")
                    if tid not in diff["profileConceptsAdded"]:
                        continue
                    if (tid, g.get("normalizedAlias")) in selected or not str(g.get("ruleId")).startswith(
                        "rule_pconcept_canon_"
                    ):
                        matched[tid] += 1
                    else:
                        extra[tid] += 1
                        if len(examples[tid]) < 5:
                            examples[tid].append(
                                dict(
                                    itemHash=_sha256_json(row["item_key"])[:12],
                                    category=row["routed_category"],
                                    sourceDataset=row["source_dataset"],
                                    isEstimated=estimated,
                                )
                            )
        groups = []
        for k in sorted(before.keys() | after.keys(), key=lambda k: (-abs(after[k] - before[k]), k)):
            delta = after[k] - before[k]
            if not delta:
                continue
            item = dict(attrCode=k[0], scopeKey=k[1], groupCode=k[2], canonicalName=labels[k], isEstimated=estimated)
            if estimated:
                item.update(sampleBeforeCount=before[k], sampleAfterCount=after[k], sampleDelta=delta)
            else:
                r = conn.execute(
                    "SELECT hit_count FROM pi_attr_groups WHERE profile_id=? AND attr_code=? AND scope_key=? AND group_code=?",
                    (profile_id, *k),
                ).fetchone()
                count = int(r[0]) if r else 0
                item.update(beforeCount=count, afterCount=count + delta, delta=delta)
            groups.append(item)
            if len(groups) == 50:
                break
        added = []
        definitions = {pc["conceptId"]: pc for pc in dest.raw_snapshot.get("profileConcepts", [])}
        for tid in sorted(diff["profileConceptsAdded"]):
            pc = dict(
                conceptId=tid,
                attrCode=definitions[tid]["attrCode"],
                brandScope=definitions[tid].get("brandScope", ""),
                canonicalName=dest.resolve_concept(tid).canonical_label,
                isEstimated=estimated,
                extraMatchedSampleItems=examples[tid],
            )
            if estimated:
                pc.update(
                    sampleMatchedFromSelectedCandidatesCount=matched[tid],
                    sampleExtraMatchedByCanonicalRuleCount=extra[tid],
                    estimatedExtraMatchedByCanonicalRuleCount=round(n * extra[tid] / len(sample)),
                )
            else:
                pc.update(matchedFromSelectedCandidatesCount=matched[tid], extraMatchedByCanonicalRuleCount=extra[tid])
            added.append(pc)
        res = dict(
            **audit,
            profileId=profile_id,
            mode=mode,
            baseReleaseId=base_release_id,
            toReleaseId=dest.release_id,
            fromReleaseDigest=prior.release_digest,
            toReleaseDigest=dest.release_digest,
            estimated=estimated,
            affectedUpperBound=n,
            scannedItems=scanned,
            scanBreakdown=breakdown,
            affectedGroupsTop=groups,
            rulesDiff=dict(
                added=len(dest.rules_by_key.keys() - prior.rules_by_key.keys()),
                removed=len(prior.rules_by_key.keys() - dest.rules_by_key.keys()),
                modified=sum(
                    _rule_sig(dest.rules_by_key[k]) != _rule_sig(prior.rules_by_key[k])
                    for k in dest.rules_by_key.keys() & prior.rules_by_key.keys()
                ),
            ),
            approvedCandidateCount=len(cands),
            profileConceptsDiff=dict(
                added=added,
                removed=sorted(diff["profileConceptsRemoved"]),
                modified=sorted(diff["profileConceptsModified"]),
            ),
        )
        if estimated:
            res.update(
                sampleSize=len(sample),
                sampleSeed=seed,
                sampleChangedCount=changed,
                estimatedChangedItems=round(n * changed / len(sample)),
                estimationLimitations="样本估算，不提供误差上限保证。低频分组与新概念可能未被抽中，以全量重算及等价校验为准。",
            )
        else:
            res.update(affectedItems=n, actuallyChangedItems=changed)
        return res


def publish_review_release(
    store,
    *,
    profile_id,
    operator,
    preview_fingerprint,
    idempotency_key,
    base_release_id,
    release_id=None,
    release_snapshot=None,
    candidate_ids=None,
    **kwargs,
):
    return _execute_in_place_recompute(
        store,
        profile_id=profile_id,
        operation="publish",
        operator=operator,
        preview_fingerprint=preview_fingerprint,
        idempotency_key=idempotency_key,
        base_release_id=base_release_id,
        target_release_id=release_id,
        release_snapshot=release_snapshot,
        candidate_ids=candidate_ids,
        **kwargs,
    )


def rollback_review_release(
    store, *, profile_id, operator, preview_fingerprint, idempotency_key, base_release_id, target_release_id, **kwargs
):
    return _execute_in_place_recompute(
        store,
        profile_id=profile_id,
        operation="rollback",
        operator=operator,
        preview_fingerprint=preview_fingerprint,
        idempotency_key=idempotency_key,
        base_release_id=base_release_id,
        target_release_id=target_release_id,
        **kwargs,
    )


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

        aliases = hashlib.sha256()
        for row in conn.execute("""
            SELECT a.attr_code, a.scope_key, a.normalized_alias, g.group_code,
                   a.hit_count, o.item_key, o.source
            FROM pi_attr_aliases a JOIN pi_attr_groups g ON g.id=a.group_id
            JOIN pi_item_observations o ON o.alias_id=a.id AND o.profile_id=a.profile_id
            WHERE a.profile_id=? ORDER BY a.attr_code,a.scope_key,a.normalized_alias,o.item_key
        """, (profile_id,)):
            aliases.update(_canonical_json(tuple(row)).encode())

    return {
        "aliases": aliases.hexdigest(),
        "groupsMeta": groups_meta,
        "membersByGroupKey": {k: sorted(v) for k, v in members_by_gkey.items()},
        "totals": totals,
    }


def _logical_groups(groups):
    return [(g["attrCode"], g.get("scopeKey"), g.get("groupCode"), g.get("normalizedAlias"))
            for g in _iter_group_entries_flat(groups)]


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
    # Stream the effective snapshots in one read transaction. Original input,
    # M1 slots and per-image evidence may be much larger than the group index.
    if not 1 <= max_chunk_size <= DEFAULT_MAX_CHUNK_SIZE:
        raise ValueError("Invalid rebuild chunk size")
    watermark_count = 0
    with (closing(store._open_readonly_conn()) as rconn,
          tempfile.TemporaryDirectory(prefix="v4_m2_equiv_rebuild_") as td):
        rconn.execute("BEGIN")
        item_rows = rconn.execute(
            """
            SELECT item_key, source_dataset, source_record_id, source_revision,
                   input_text, input_images_json, bound_fields_json, oov_evidences_json,
                   routed_category, attributes_json, matched_node_path_json, trace_json,
                   content_hash, status, last_success_release_id, image_triggered, groups_json
            FROM pi_items
            WHERE profile_id = ? AND item_key IS NOT NULL AND item_key != ''
              AND (LOWER(COALESCE(status, 'completed')) IN ('completed', 'ok') OR last_success_release_id IS NOT NULL)
            ORDER BY item_key ASC
            """,
            (profile_id,),
        )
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

        diffs: list[str] = []
        while True:
            batch = item_rows.fetchmany(max_chunk_size)
            if not batch and watermark_count:
                break
            rebuilt_entries = []
            for irow in batch:
                entry = restore_m1_entry(irow, compiled=compiled)
                grouped = apply_v4_m2_grouping(
                    compiled=compiled, m2_release=target_release, item_result=entry["result"],
                    field_texts=entry["fieldTexts"], binding=entry["binding"],
                )
                if compiled.visual_contract:
                    stored_trace = _safe_json_loads(irow["trace_json"], {})
                    calls = grouped["trace"].get("calls", {})
                    used = bool(calls.get("calls4bImage") or calls.get("calls9bVisual"))
                    stored_groups = _safe_json_loads(irow["groups_json"], {})
                    if (grouped["attributes"] != _safe_json_loads(irow["attributes_json"], {})
                            or _logical_groups(grouped["groups"]) != _logical_groups(stored_groups)
                            or grouped["trace"].get("visual") != stored_trace.get("visual")
                            or used != bool(irow["image_triggered"])):
                        diffs.append("projection_diff:" + irow["item_key"])
                rebuilt_entries.append(dict(
                    result=grouped, fieldTexts=entry["fieldTexts"], images=entry["images"],
                    inputText=irow["input_text"] or "", sourceRevision=irow["source_revision"],
                    itemKey=irow["item_key"],
                ))
            commit_v4_chunk(
                fresh_store, profile_id=profile_id, profile_version=compiled.profile_version,
                items=rebuilt_entries, m2_release=target_release, compact_trace=True,
                seed_declared_groups=watermark_count == 0, max_chunk_size=max_chunk_size,
            )
            watermark_count += len(batch)
            if len(batch) < max_chunk_size:
                break
        fresh_store.close_v4_writer(checkpoint_truncate=True)

        inc_state = _extract_canonical_db_state(store.db_path, profile_id)
        full_state = _extract_canonical_db_state(fresh_store.db_path, profile_id)

        a10_inc = score_a10(export_ledger_snapshot_from_sqlite(store.db_path, profile_id=profile_id))
        a10_full = score_a10(export_ledger_snapshot_from_sqlite(fresh_store.db_path, profile_id=profile_id))

    if inc_state["aliases"] != full_state["aliases"]:
        diffs.append("alias_or_observation_diff")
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
                diffs.append(
                    f"group_meta_diff:{k}:inc={inc_state['groupsMeta'][k]} vs full={full_state['groupsMeta'][k]}"
                )
    if inc_state["membersByGroupKey"] != full_state["membersByGroupKey"]:
        for k in sorted(set(inc_state["membersByGroupKey"].keys()) | set(full_state["membersByGroupKey"].keys())):
            mi = inc_state["membersByGroupKey"].get(k, [])
            mf = full_state["membersByGroupKey"].get(k, [])
            if mi != mf:
                diffs.append(f"member_diff:{k}:inc={len(mi)} vs full={len(mf)}")
    if inc_state["totals"] != full_state["totals"]:
        diffs.append(f"totals_diff:inc={inc_state['totals']} vs full={full_state['totals']}")
    a10_inc_ok = (a10_inc.get("status") == "pass" and int(a10_inc.get("drift_groups") or 0) == 0) or (
        watermark_count == 0 and len(inc_state["groupsMeta"]) == 0 and int(a10_inc.get("drift_groups") or 0) == 0
    )
    a10_full_ok = (a10_full.get("status") == "pass" and int(a10_full.get("drift_groups") or 0) == 0) or (
        watermark_count == 0 and len(full_state["groupsMeta"]) == 0 and int(a10_full.get("drift_groups") or 0) == 0
    )
    if not a10_inc_ok:
        diffs.append(f"a10_incremental_failed:{a10_inc}")
    if not a10_full_ok:
        diffs.append(f"a10_full_rebuild_failed:{a10_full}")

    return {
        "equivalent": len(diffs) == 0,
        "itemWatermarkCount": watermark_count,
        "incrementalGroupCount": len(inc_state["groupsMeta"]),
        "fullRebuildGroupCount": len(full_state["groupsMeta"]),
        "diffCount": len(diffs),
        "diffs": diffs[:20],
        "a10Incremental": a10_inc,
        "a10FullRebuild": a10_full,
    }
