"""M2 candidate release snapshot builder (3.0.8 / 3.0.9 lexicon + equivalence + brand-only nicknames + approved decisions).

Zero hardcoded domain terms in engine code: all vocabularies, equivalence exceptions,
brand-only nickname manifests, and approved alias decisions are passed explicitly as
inputs and compiled/verified via `compile_m2_release`.
"""

from __future__ import annotations

from contextlib import closing
import hashlib
import json
from pathlib import Path
from typing import Any, Iterable, Mapping

from geefox_actuator.models.events import utc_now_iso
from product_intel.store import ProductIntelStore
from product_intel.v4_lexicon import V4PublicLexicon
from product_intel.v4_m2_release import (
    KEY_ENCODING_VERSION,
    RELEASE_SCHEMA_VERSION,
    CompiledM2Release,
    V4M2ReleaseError,
    compile_m2_release,
    format_scope_key,
    load_m2_release,
)


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_approved_decisions_file(path: str | Path) -> list[dict[str, Any]]:
    p = Path(path).expanduser().resolve()
    if not p.is_file():
        raise FileNotFoundError(f"Approved decisions file not found: {p}")
    text = p.read_text(encoding="utf-8").strip()
    if not text:
        return []
    if text.startswith("{"):
        doc = json.loads(text)
        for key in ("approvedRules", "approved_rules", "decisions", "candidates", "rules"):
            if key in doc and isinstance(doc[key], list):
                return [dict(x) for x in doc[key] if isinstance(x, Mapping)]
        return [dict(doc)]
    if text.startswith("["):
        return [dict(x) for x in json.loads(text) if isinstance(x, Mapping)]
    return [json.loads(ln) for ln in text.splitlines() if ln.strip()]


def _load_approved_decisions_from_store(
    store_dir: str | Path,
    profile_id: str,
    *,
    batch_id: str | None = None,
    include_already_released: bool = True,
) -> list[dict[str, Any]]:
    store = ProductIntelStore(store_dir)
    clauses = ["profile_id = ?", "review_status = 'approved'", "target_concept_id IS NOT NULL"]
    params: list[Any] = [profile_id]
    if batch_id:
        clauses.append("batch_id = ?")
        params.append(batch_id)
    if not include_already_released:
        clauses.append("decided_release_id IS NULL")
    where = "WHERE " + " AND ".join(clauses)
    with closing(store._open_readonly_conn()) as conn:
        rows = conn.execute(
            f"SELECT * FROM pi_v4_review_candidate {where} ORDER BY distinct_item_count DESC, id ASC",
            params,
        ).fetchall()
        cands = [store._row_to_review_candidate(r) for r in rows]
    out: list[dict[str, Any]] = []
    for c in cands:
        out.append(
            {
                "ruleId": f"rule_cand_{c['id']}",
                "attrCode": c["attrCode"],
                "surface": c["rawSurface"],
                "normalizedSurface": c["normalizedSurface"],
                "ruleKind": c.get("ruleKind") or c.get("suggestedRuleKind") or ("nickname" if c["brandScope"] else "synonym"),
                "brandScope": c["brandScope"],
                "targetConceptId": c["targetConceptId"],
                "targetCanonicalName": c.get("targetCanonicalName") or "",
                "applicableCategories": list(c.get("applicableCategories") or []),
                "allowedFields": list(c.get("allowedFields") or []),
                "provenance": f"approved_candidate:{c['id']}|op={c.get('decisionOperator') or ''}",
                "approvedBatchId": c["batchId"],
            }
        )
    return out


def build_m2_candidate_release(
    *,
    release_id: str,
    lexicon_dir: str | Path,
    equivalence_path: str | Path | None = None,
    allowed_equivalence_exceptions: Iterable[tuple[str, str]] = (),
    nickname_surfaces_path: str | Path | None = None,
    nickname_attr_code: str = "series",
    approved_decisions: Iterable[Mapping[str, Any]] = (),
    declared_groups: Iterable[Mapping[str, Any]] = (),
    protected_feature_patterns: Mapping[str, list[str]] | None = None,
    parent_release_id: str | None = None,
    approved_batch_id: str | None = None,
    lexicon_dir_in_snapshot: str | None = None,
    equivalence_path_in_snapshot: str | None = None,
    out_path: str | Path | None = None,
    profile: Any = None,
    allow_decision_override: bool = True,
) -> tuple[dict[str, Any], CompiledM2Release]:
    """Assemble, validate, compile, and optionally freeze an M2 candidate release JSON file."""
    lex_path = Path(lexicon_dir).expanduser().resolve()
    lex = V4PublicLexicon(lex_path, verify_sha256=True)

    eq_path: Path | None = None
    if equivalence_path is not None:
        eq_path = Path(equivalence_path).expanduser().resolve()
    elif (lex_path / "equivalence.json").is_file():
        eq_path = (lex_path / "equivalence.json").resolve()

    eq_sha: str | None = None
    eq_raw_obj: Any = None
    if eq_path is not None:
        if not eq_path.is_file():
            raise V4M2ReleaseError(f"Equivalence file not found: {eq_path}")
        eq_sha = _file_sha256(eq_path)
        eq_raw_obj = json.loads(eq_path.read_text(encoding="utf-8"))

    # Pre-compile equivalence map via compile_m2_release helper so we can resolve brand/concept IDs cleanly
    exc_list = [[str(a).strip(), str(b).strip()] for a, b in allowed_equivalence_exceptions if str(a).strip() and str(b).strip()]
    base_probe_doc: dict[str, Any] = {
        "schemaVersion": RELEASE_SCHEMA_VERSION,
        "releaseId": f"{release_id}__probe",
        "keyEncodingVersion": KEY_ENCODING_VERSION,
        "lexiconVersion": lex.version,
        "lexiconManifestSha256": lex.manifest_sha256,
        "allowedEquivalenceExceptions": exc_list,
        "approvedRules": [],
        "declaredGroups": [],
    }
    if eq_raw_obj is not None:
        base_probe_doc["equivalenceTable"] = eq_raw_obj
    probe_rel = compile_m2_release(base_probe_doc, lexicon=lex, profile=profile)
    eq_map = probe_rel.equivalence_map

    # 1. Process brand-only nickname surfaces manifest (if provided)
    brand_only_surfaces: list[dict[str, Any]] = []
    cross_attr_collisions: list[dict[str, Any]] = []
    rules_by_ukey: dict[tuple[str, str, str], dict[str, Any]] = {}
    nickname_meta: dict[str, Any] | None = None
    nick_brand_only_count = 0
    nick_global_kept_count = 0
    nick_rules_added = 0

    if nickname_surfaces_path is not None:
        np = Path(nickname_surfaces_path).expanduser().resolve()
        if not np.is_file():
            raise FileNotFoundError(f"Nickname surfaces file not found: {np}")
        nick_sha = _file_sha256(np)
        nick_doc = json.loads(np.read_text(encoding="utf-8"))
        entries = nick_doc.get("entries") or []
        raw_cross = nick_doc.get("cross_attr_non_series_collisions") or []
        cross_attr_collisions = [dict(c) for c in raw_cross if isinstance(c, Mapping)]

        for idx, e in enumerate(entries):
            if not isinstance(e, Mapping):
                continue
            is_brand_only = bool(e.get("brand_only"))
            if not is_brand_only:
                nick_global_kept_count += 1
                continue
            nick_brand_only_count += 1
            surface = str(e.get("surface") or "").strip()
            raw_cid = str(e.get("concept_id") or e.get("targetConceptId") or "").strip()
            if not surface or not raw_cid:
                continue
            if raw_cid in lex.retired_concept_ids:
                raise V4M2ReleaseError(
                    f"nickname_surfaces entry[{idx}] targets retired concept '{raw_cid}' in lexicon {lex.version}."
                )
            rep_cid = eq_map.get(raw_cid, raw_cid)
            ent = lex.concepts.get(rep_cid)
            if ent is None or nickname_attr_code not in ent.attributes:
                raise V4M2ReleaseError(
                    f"nickname_surfaces entry[{idx}] targets unknown or non-{nickname_attr_code} concept '{raw_cid}' (rep='{rep_cid}')."
                )
            norm_surf = lex.normalize(surface, attr_code=nickname_attr_code)
            if not norm_surf:
                continue
            raw_bs = e.get("brand_scope")
            if isinstance(raw_bs, list):
                bs_list = [str(b).strip() for b in raw_bs if str(b).strip()]
            elif isinstance(raw_bs, str) and raw_bs.strip():
                bs_list = [raw_bs.strip()]
            else:
                bs_list = list(ent.brand_scopes)
            rep_brands = sorted({eq_map.get(b, b) for b in bs_list if b})
            if not rep_brands:
                raise V4M2ReleaseError(f"nickname_surfaces entry[{idx}] ({surface}) has brand_only=true but empty brand_scope.")

            r_kind_raw = str(e.get("kind") or "nickname").strip().lower()
            r_kind = r_kind_raw if r_kind_raw in ("official", "synonym", "nickname") else "nickname"

            for b_rep in rep_brands:
                brand_only_surfaces.append(
                    {
                        "attrCode": nickname_attr_code,
                        "surface": surface,
                        "normalizedSurface": norm_surf,
                        "brandScope": b_rep,
                        "targetConceptId": rep_cid,
                    }
                )
                al_scope = format_scope_key((("brand", b_rep),))
                ukey = (nickname_attr_code, al_scope, norm_surf)
                prev = rules_by_ukey.get(ukey)
                if prev is not None and prev["targetConceptId"] != rep_cid:
                    raise V4M2ReleaseError(
                        f"Same-brand nickname collision in {np.name} for {ukey}: "
                        f"'{prev['targetConceptId']}' vs '{rep_cid}'."
                    )
                if prev is None:
                    rid_hash = hashlib.sha256(f"{nickname_attr_code}|{b_rep}|{norm_surf}".encode("utf-8")).hexdigest()[:12]
                    rules_by_ukey[ukey] = {
                        "ruleId": f"rule_nick_{rid_hash}",
                        "attrCode": nickname_attr_code,
                        "surface": surface,
                        "normalizedSurface": norm_surf,
                        "ruleKind": r_kind,
                        "brandScope": b_rep,
                        "targetConceptId": rep_cid,
                        "targetCanonicalName": ent.canonical_label,
                        "applicableCategories": [],
                        "allowedFields": [],
                        "provenance": f"nickname_surfaces:{nick_doc.get('version') or lex.version}",
                        "approvedBatchId": approved_batch_id,
                    }
                    nick_rules_added += 1

        nickname_meta = {
            "sourceFile": str(np.name),
            "sha256": nick_sha,
            "version": str(nick_doc.get("version") or lex.version),
            "totalEntries": len(entries),
            "brandOnlyCount": nick_brand_only_count,
            "globalKeptCount": nick_global_kept_count,
            "brandScopedRulesGenerated": nick_rules_added,
            "crossAttrCollisionCount": len(cross_attr_collisions),
        }

    # 2. Merge approved alias decisions (human / main-chat approved)
    decision_rules_added = 0
    decision_rules_updated = 0
    for idx, dec in enumerate(approved_decisions):
        if not isinstance(dec, Mapping):
            continue
        # Skip rejected records if a full decision dump is passed
        rev_st = str(dec.get("reviewStatus") or dec.get("review_status") or "approved").strip().lower()
        if rev_st == "rejected":
            continue
        ac = str(dec.get("attrCode") or dec.get("attr_code") or "").strip()
        surf = str(dec.get("surface") or dec.get("rawSurface") or dec.get("raw_surface") or "").strip()
        raw_tcid = str(dec.get("targetConceptId") or dec.get("target_concept_id") or "").strip()
        if not ac or not surf or not raw_tcid:
            raise V4M2ReleaseError(f"approved_decisions[{idx}] missing attrCode, surface, or targetConceptId.")
        rep_tcid = eq_map.get(raw_tcid, raw_tcid)
        raw_bs = str(dec.get("brandScope") or dec.get("brand_scope") or "").strip()
        rep_bs = eq_map.get(raw_bs, raw_bs) if raw_bs else ""
        norm_s = lex.normalize(surf, attr_code=ac)
        al_scope = format_scope_key((("brand", rep_bs),)) if rep_bs else ""
        ukey = (ac, al_scope, norm_s)

        rk = str(dec.get("ruleKind") or dec.get("rule_kind") or ("nickname" if rep_bs else "synonym")).strip().lower()
        rid_hash = hashlib.sha256(f"dec|{ac}|{rep_bs}|{norm_s}".encode("utf-8")).hexdigest()[:12]
        rule_obj = {
            "ruleId": str(dec.get("ruleId") or dec.get("rule_id") or f"rule_dec_{rid_hash}").strip(),
            "attrCode": ac,
            "surface": surf,
            "normalizedSurface": norm_s,
            "ruleKind": rk,
            "brandScope": rep_bs,
            "targetConceptId": rep_tcid,
            "targetCanonicalName": str(dec.get("targetCanonicalName") or dec.get("target_canonical_name") or "").strip(),
            "applicableCategories": list(dec.get("applicableCategories") or dec.get("applicable_categories") or []),
            "allowedFields": list(dec.get("allowedFields") or dec.get("allowed_fields") or []),
            "provenance": str(dec.get("provenance") or "approved_decision").strip(),
            "approvedBatchId": str(dec.get("approvedBatchId") or dec.get("approved_batch_id") or approved_batch_id or "").strip() or None,
        }

        prev = rules_by_ukey.get(ukey)
        if prev is not None:
            if prev["targetConceptId"] != rep_tcid and not allow_decision_override:
                raise V4M2ReleaseError(
                    f"Approved decision conflict on {ukey}: existing='{prev['targetConceptId']}' vs decision='{rep_tcid}'."
                )
            rules_by_ukey[ukey] = rule_obj
            decision_rules_updated += 1
        else:
            rules_by_ukey[ukey] = rule_obj
            decision_rules_added += 1

    # 3. Assemble final release snapshot document & compile/verify strictly!
    release_doc: dict[str, Any] = {
        "schemaVersion": RELEASE_SCHEMA_VERSION,
        "releaseId": str(release_id).strip(),
        "parentReleaseId": str(parent_release_id).strip() if parent_release_id else None,
        "keyEncodingVersion": KEY_ENCODING_VERSION,
        "lexiconDir": lexicon_dir_in_snapshot if lexicon_dir_in_snapshot is not None else str(lexicon_dir),
        "lexiconVersion": lex.version,
        "lexiconManifestSha256": lex.manifest_sha256,
        "approvedBatchId": approved_batch_id,
        "allowedEquivalenceExceptions": exc_list,
        "approvedRules": sorted(rules_by_ukey.values(), key=lambda r: (r["attrCode"], r["brandScope"], r["normalizedSurface"], r["ruleId"])),
        "declaredGroups": [dict(g) for g in declared_groups],
    }
    if eq_path is not None and eq_sha is not None:
        release_doc["equivalenceTablePath"] = (
            equivalence_path_in_snapshot if equivalence_path_in_snapshot is not None else str(equivalence_path or eq_path)
        )
        release_doc["equivalenceTableSha256"] = eq_sha
    if lex.r65_rule_sha256:
        release_doc["r65RuleSha256"] = lex.r65_rule_sha256
    if brand_only_surfaces:
        release_doc["brandOnlySurfaces"] = brand_only_surfaces
    if cross_attr_collisions:
        release_doc["crossAttrCollisions"] = cross_attr_collisions
    if protected_feature_patterns:
        release_doc["protectedFeaturePatterns"] = {k: list(v) for k, v in protected_feature_patterns.items()}

    compiled_rel = compile_m2_release(release_doc, lexicon=lex, profile=profile)

    # Embed frozen digest & auditable build metadata (compile_m2_release ignores extra top-level metadata in canonical_snapshot)
    frozen_doc = dict(compiled_rel.raw_snapshot)
    frozen_doc["lexiconDir"] = release_doc["lexiconDir"]
    if "equivalenceTablePath" in release_doc:
        frozen_doc["equivalenceTablePath"] = release_doc["equivalenceTablePath"]
    frozen_doc["releaseDigest"] = compiled_rel.release_digest
    frozen_doc["builtAt"] = utc_now_iso()
    if nickname_meta is not None:
        frozen_doc["nicknameSurfacesMeta"] = nickname_meta
    frozen_doc["buildSummary"] = {
        "releaseId": compiled_rel.release_id,
        "releaseDigest": compiled_rel.release_digest,
        "lexiconVersion": compiled_rel.lexicon_version,
        "lexiconManifestSha256": compiled_rel.lexicon_manifest_sha256,
        "r65RuleSha256": compiled_rel.r65_rule_sha256,
        "retiredConceptCount": len(lex.retired_concept_ids),
        "equivalenceTableSha256": compiled_rel.equivalence_table_sha256,
        "equivalencePairCount": len(compiled_rel.equivalence_map),
        "allowedEquivalenceExceptions": [list(p) for p in compiled_rel.allowed_equivalence_exceptions],
        "brandOnlySurfaceCount": len(compiled_rel.brand_only_allowed_brands or {}),
        "totalApprovedRules": len(compiled_rel.rules_by_key),
        "nicknameRulesGenerated": nick_rules_added,
        "decisionRulesAdded": decision_rules_added,
        "decisionRulesUpdated": decision_rules_updated,
        "crossAttrCollisionCount": len(compiled_rel.cross_attr_collisions),
        "declaredGroupCount": len(compiled_rel.declared_groups),
    }

    if out_path is not None:
        op = Path(out_path).expanduser().resolve()
        op.parent.mkdir(parents=True, exist_ok=True)
        op.write_text(json.dumps(frozen_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        # Round-trip reload verification to guarantee the frozen file compiles cleanly with identical digest
        reloaded = load_m2_release(op, lexicon=lex, profile=profile)
        if reloaded.release_digest != compiled_rel.release_digest:
            raise V4M2ReleaseError(
                f"Frozen release round-trip digest mismatch: {reloaded.release_digest} != {compiled_rel.release_digest}"
            )
        frozen_doc["fileSha256"] = _file_sha256(op)

    return frozen_doc, compiled_rel
