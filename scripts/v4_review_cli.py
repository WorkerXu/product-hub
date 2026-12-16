#!/usr/bin/env python3
"""Unified CLI for V4 M2 Phase C review workflow (mine, vote, import, export, decide, publish, rollback).

Subcommands:
- `mine`: allowlist-verified CPU candidate mining into `pi_v4_review_candidate`
- `gen-votes`: generate strict pure-text 9B & 4B vote request JSONLs
- `run-votes`: execute pure-text vote requests against live 9B/4B endpoints (run on india)
- `import-votes`: import 9B & 4B vote JSONLs and adjudicate agree/disagree/missing_vote/failed/abstain
- `export-review`: export pending candidates into JSON & concise Markdown review tables
- `decide`: submit batch review decisions with operator, reason, and idempotency key
- `publish`: publish frozen release & execute 32-item in-place delta recomputation (mandatory equivalence check)
- `rollback`: roll back profile to a historical release (mandatory equivalence check)
"""

from __future__ import annotations

import argparse
import uuid
import asyncio
import json
from pathlib import Path
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from product_intel.store import ProductIntelStore
from product_intel.v4_m2_release import (
    build_base_m2_release_from_lexicon,
    load_m2_release,
)
from product_intel.v4_profile import (
    DEFAULT_V4_PROFILE_DIR,
    import_v4_bundle_to_store,
    load_v4_bundle_from_dir,
    load_v4_profile_from_store,
)
from product_intel.v4_review_miner import (
    iter_allowed_records_from_india_ssh,
    iter_allowed_records_from_jsonl,
    iter_allowed_records_from_local_db,
    load_and_verify_allowlist,
    mine_candidates_from_records,
    mine_candidates_from_store_items,
)
from product_intel.v4_review_release import (
    ReviewEquivalenceError,
    publish_review_release,
    rollback_review_release,
    submit_review_decisions,
    preview_review_release,
)
from product_intel.v4_review_vote import (
    DEFAULT_MAX_TARGET_OPTIONS,
    DEFAULT_MODEL_4B,
    DEFAULT_MODEL_9B,
    execute_vote_requests_jsonl,
    export_review_tables,
    generate_vote_requests,
    import_votes_to_store,
)


def _ensure_profile(
    store: ProductIntelStore,
    *,
    profile_id: str | None,
    profile_dir: str | None,
    lexicon_dir: str | None = None,
) -> tuple[str, Any]:
    if profile_id:
        comp = load_v4_profile_from_store(store, profile_id)
        return profile_id, comp
    existing = store.list_profiles(include_attributes=False)
    if existing:
        pid = existing[0]["id"]
        return pid, load_v4_profile_from_store(store, pid)
    pdir = Path(profile_dir) if profile_dir else DEFAULT_V4_PROFILE_DIR
    bundle = load_v4_bundle_from_dir(pdir, lexicon_dir=lexicon_dir)
    prof, comp = import_v4_bundle_to_store(store, bundle, import_vocab=False)
    return prof["id"], comp


def _load_release_or_base(m2_release_path: str | None, compiled: Any) -> Any:
    if m2_release_path:
        return load_m2_release(m2_release_path, profile=compiled)
    return build_base_m2_release_from_lexicon(compiled.lexicon, profile=compiled)


def _write_optional_json(out_path: str | None, obj: Any) -> None:
    if out_path:
        p = Path(out_path).expanduser().resolve()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _cmd_mine(args: argparse.Namespace) -> int:
    store = ProductIntelStore(args.store_dir)
    inferred_lex_dir = args.lexicon_dir
    if not inferred_lex_dir and args.m2_release:
        try:
            rel_raw = json.loads(Path(args.m2_release).expanduser().resolve().read_text(encoding="utf-8"))
            if isinstance(rel_raw, dict) and rel_raw.get("lexiconDir"):
                inferred_lex_dir = str(rel_raw["lexiconDir"])
        except Exception:
            pass
    pid, compiled = _ensure_profile(
        store,
        profile_id=args.profile_id,
        profile_dir=args.profile_dir,
        lexicon_dir=inferred_lex_dir,
    )
    allowlist = load_and_verify_allowlist(
        args.allowlist,
        expected_sha256=args.expected_allowlist_sha256,
    )
    rel = _load_release_or_base(args.m2_release, compiled)
    ds_set = (
        frozenset(s.strip() for s in args.datasets.split(",") if s.strip())
        if args.datasets
        else frozenset(compiled.bindings_by_dataset.keys()) or None
    )

    if args.from_store:
        report = mine_candidates_from_store_items(
            store,
            compiled=compiled,
            allowlist=allowlist,
            batch_id=args.batch_id,
            m2_release=rel,
            min_distinct_items=args.min_distinct_items,
            max_candidates=args.max_candidates,
        )
    else:
        if args.records_jsonl:
            rec_iter = iter_allowed_records_from_jsonl(
                args.records_jsonl,
                allowlist,
                datasets=ds_set,
                limit=args.limit,
            )
        elif args.source_db_dir:
            rec_iter = iter_allowed_records_from_local_db(
                args.source_db_dir,
                allowlist,
                datasets=ds_set,
                limit=args.limit,
            )
        elif args.from_india_ssh:
            rec_iter = iter_allowed_records_from_india_ssh(
                allowlist,
                datasets=ds_set,
                limit=args.limit,
                ssh_host=args.ssh_host,
                remote_data_dir=args.remote_data_dir,
                remote_allowlist_path=args.remote_allowlist,
            )
        else:
            raise ValueError("Provide one of --records-jsonl, --source-db-dir, --from-india-ssh, or --from-store.")
        report = mine_candidates_from_records(
            store,
            compiled=compiled,
            allowlist=allowlist,
            records=rec_iter,
            batch_id=args.batch_id,
            m2_release=rel,
            min_distinct_items=args.min_distinct_items,
            max_candidates=args.max_candidates,
            workers=args.workers,
            chunk_size=args.chunk_size,
        )

    report["profileId"] = pid
    _write_optional_json(args.out_report, report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    store.close()
    return 0


def _cmd_gen_votes(args: argparse.Namespace) -> int:
    store = ProductIntelStore(args.store_dir)
    pid, compiled = _ensure_profile(store, profile_id=args.profile_id, profile_dir=args.profile_dir)
    rel = _load_release_or_base(args.m2_release, compiled)
    rep = generate_vote_requests(
        store,
        profile_id=pid,
        m2_release=rel,
        compiled=compiled,
        batch_id=args.batch_id,
        out_9b_path=args.out_9b,
        out_4b_path=args.out_4b,
        model_9b=args.model_9b,
        model_4b=args.model_4b,
        min_distinct_items=args.min_distinct_items,
        limit=args.limit,
        max_options=args.max_options,
        only_pending_votes=not args.include_voted,
    )
    _write_optional_json(args.out_report, rep)
    print(json.dumps({k: v for k, v in rep.items() if k not in ("requests9b", "requests4b")}, ensure_ascii=False, indent=2))
    store.close()
    return 0


def _cmd_run_votes(args: argparse.Namespace) -> int:
    rep = asyncio.run(
        execute_vote_requests_jsonl(
            requests_path=args.requests,
            out_votes_path=args.out_votes,
            base_url=args.base_url,
            api_key=args.api_key or "",
            concurrency=args.concurrency,
            timeout_seconds=args.timeout,
        )
    )
    _write_optional_json(args.out_report, rep)
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    return 0


def _cmd_import_votes(args: argparse.Namespace) -> int:
    store = ProductIntelStore(args.store_dir)
    pid, compiled = _ensure_profile(store, profile_id=args.profile_id, profile_dir=args.profile_dir)
    rel = _load_release_or_base(args.m2_release, compiled)
    rep = import_votes_to_store(
        store,
        profile_id=pid,
        m2_release=rel,
        compiled=compiled,
        votes_9b=args.votes_9b,
        votes_4b=args.votes_4b,
        batch_id=args.batch_id,
    )
    _write_optional_json(args.out_report, rep)
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    store.close()
    return 0


def _cmd_export_review(args: argparse.Namespace) -> int:
    store = ProductIntelStore(args.store_dir)
    pid, _compiled = _ensure_profile(store, profile_id=args.profile_id, profile_dir=args.profile_dir)
    out_decisions = args.out_decisions_json
    if not out_decisions and args.out_json:
        jp = Path(args.out_json)
        out_decisions = str(jp.with_name(f"{jp.stem}_decisions.json"))
    rep = export_review_tables(
        store,
        profile_id=pid,
        batch_id=args.batch_id,
        out_json_path=args.out_json,
        out_md_path=args.out_md,
        out_decisions_json_path=out_decisions,
        review_status=args.review_status,
        limit=args.limit,
    )
    print(
        json.dumps(
            {
                "profileId": rep["profileId"],
                "batchId": rep["batchId"],
                "total": rep["total"],
                "exportedCount": rep["exportedCount"],
                "agreeCount": rep["agreeCount"],
                "agreeApproveCount": rep["agreeApproveCount"],
                "agreeRejectCount": rep["agreeRejectCount"],
                "disagreeCount": rep["disagreeCount"],
                "disagreeCoreCount": rep["disagreeCoreCount"],
                "crossBrandOrMultiTargetCount": rep["crossBrandOrMultiTargetCount"],
                "screenedOutCount": rep["screenedOutCount"],
                "otherCount": rep["otherCount"],
                "batchDecisionsCount": rep["batchDecisionsCount"],
                "outJson": args.out_json,
                "outMd": args.out_md,
                "outDecisionsJson": rep["outDecisionsJson"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    store.close()
    return 0


def _cmd_decide(args: argparse.Namespace) -> int:
    store = ProductIntelStore(args.store_dir)
    pid, compiled = _ensure_profile(store, profile_id=args.profile_id, profile_dir=args.profile_dir)
    rel = load_m2_release(args.m2_release, profile=compiled) if args.m2_release else None
    results = []
    if args.decisions_json:
        raw = json.loads(Path(args.decisions_json).expanduser().resolve().read_text(encoding="utf-8"))
        batches = raw if isinstance(raw, list) else [raw]
        for idx, b in enumerate(batches):
            if "operatorType" in b or "operator_type" in b:
                raise ValueError("operatorType is not a supported parameter")
            res = submit_review_decisions(
                store,
                profile_id=pid,
                candidate_ids=list(b.get("candidateIds") or []),
                expected_row_versions=b.get("expectedRowVersions"),
                action=str(b.get("action") or args.action or "approve"),
                target_concept_id=b.get("targetConceptId"),
                rule_kind=b.get("ruleKind"),
                applicable_categories=b.get("applicableCategories"),
                allowed_fields=b.get("allowedFields"),
                base_release_id=b.get("baseReleaseId") or args.base_release_id,
                operator=str(b.get("operator") or args.operator),
                reason=str(b.get("reason") or args.reason),
                idempotency_key=str(b.get("idempotencyKey") or f"{args.idempotency_key}_{idx}"),
                compiled=compiled,
                m2_release=rel,
            )
            results.append(res)
    else:
        cids = [c.strip() for c in (args.candidate_ids or "").split(",") if c.strip()]
        res = submit_review_decisions(
            store,
            profile_id=pid,
            candidate_ids=cids,
            action=args.action,
            target_concept_id=args.target_concept_id,
            rule_kind=args.rule_kind,
            base_release_id=args.base_release_id,
            operator=args.operator,
            reason=args.reason,
            idempotency_key=args.idempotency_key,
            compiled=compiled,
            m2_release=rel,
        )
        results.append(res)
    out = results[0] if len(results) == 1 else {"batches": results}
    _write_optional_json(args.out_report, out)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    store.close()
    return 0


def _cmd_publish(args: argparse.Namespace) -> int:
    store = ProductIntelStore(args.store_dir)
    try:
        pid, compiled = _ensure_profile(store, profile_id=args.profile_id, profile_dir=args.profile_dir)
        snap = None
        if args.release_json:
            snap = json.loads(Path(args.release_json).expanduser().resolve().read_text(encoding="utf-8"))
        cids = [c.strip() for c in args.candidate_ids.split(",") if c.strip()] if args.candidate_ids else None
        try:
            base = args.base_release_id or store.get_profile_maintenance_state(pid)["activeReleaseId"]
            fp = (
                args.preview_fingerprint
                or preview_review_release(
                    store,
                    profile_id=pid,
                    base_release_id=base,
                    target_release_id=args.release_id,
                    candidate_ids=cids,
                    release_snapshot=snap,
                )["previewFingerprint"]
            )
            rep = publish_review_release(
                store,
                profile_id=pid,
                base_release_id=base,
                release_id=args.release_id,
                candidate_ids=cids,
                release_snapshot=snap,
                operator=args.operator,
                reason=args.reason,
                max_chunk_size=args.chunk_size,
                preview_fingerprint=fp,
                idempotency_key=args.idempotency_key or uuid.uuid4().hex,
            )
        except ReviewEquivalenceError as exc:
            _write_optional_json(args.out_report, exc.report)
            print(json.dumps(exc.report, ensure_ascii=False, indent=2))
            return 1
        _write_optional_json(args.out_report, rep)
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0
    finally:
        store.close()


def _cmd_rollback(args: argparse.Namespace) -> int:
    store = ProductIntelStore(args.store_dir)
    try:
        pid, compiled = _ensure_profile(store, profile_id=args.profile_id, profile_dir=args.profile_dir)
        try:
            base = store.get_profile_maintenance_state(pid)["activeReleaseId"]
            fp = (
                args.preview_fingerprint
                or preview_review_release(
                    store, profile_id=pid, mode="rollback", base_release_id=base, target_release_id=args.release_id
                )["previewFingerprint"]
            )
            rep = rollback_review_release(
                store,
                base_release_id=base,
                profile_id=pid,
                target_release_id=args.release_id,
                operator=args.operator,
                reason=args.reason,
                max_chunk_size=args.chunk_size,
                preview_fingerprint=fp,
                idempotency_key=args.idempotency_key or uuid.uuid4().hex,
            )
        except ReviewEquivalenceError as exc:
            _write_optional_json(args.out_report, exc.report)
            print(json.dumps(exc.report, ensure_ascii=False, indent=2))
            return 1
        _write_optional_json(args.out_report, rep)
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0
    finally:
        store.close()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="V4 M2 Phase C offline review, voting, release, and rollback CLI.")
    sub = p.add_subparsers(dest="cmd", required=True)

    # mine
    pm = sub.add_parser("mine", help="Mine review candidates strictly from allowlist IDs (CPU-only).")
    pm.add_argument("--store-dir", required=True)
    pm.add_argument("--profile-id", default=None)
    pm.add_argument("--profile-dir", default=None)
    pm.add_argument("--lexicon-dir", default=None)
    pm.add_argument("--m2-release", default=None)
    pm.add_argument("--allowlist", required=True)
    pm.add_argument("--expected-allowlist-sha256", default=None)
    pm.add_argument("--batch-id", required=True)
    pm.add_argument("--records-jsonl", default=None)
    pm.add_argument("--source-db-dir", default=None)
    pm.add_argument("--from-india-ssh", action="store_true")
    pm.add_argument("--ssh-host", default="india")
    pm.add_argument("--remote-data-dir", default="/opt/product-hub/data")
    pm.add_argument("--remote-allowlist", default=None)
    pm.add_argument("--from-store", action="store_true")
    pm.add_argument("--datasets", default=None, help="Comma-separated dataset names filter.")
    pm.add_argument("--limit", type=int, default=None)
    pm.add_argument("--min-distinct-items", type=int, default=1)
    pm.add_argument("--max-candidates", type=int, default=None)
    pm.add_argument("--workers", type=int, default=1, help="Parallel CPU worker processes (>1 enables multiprocessing).")
    pm.add_argument("--chunk-size", type=int, default=500, help="Records per worker chunk when --workers > 1.")
    pm.add_argument("--out-report", default=None)
    pm.set_defaults(func=_cmd_mine)

    # gen-votes
    pg = sub.add_parser("gen-votes", help="Generate pure-text 9B & 4B vote request JSONLs.")
    pg.add_argument("--store-dir", required=True)
    pg.add_argument("--profile-id", default=None)
    pg.add_argument("--profile-dir", default=None)
    pg.add_argument("--batch-id", default=None)
    pg.add_argument("--m2-release", default=None)
    pg.add_argument("--out-9b", required=True)
    pg.add_argument("--out-4b", required=True)
    pg.add_argument("--model-9b", default=DEFAULT_MODEL_9B)
    pg.add_argument("--model-4b", default=DEFAULT_MODEL_4B)
    pg.add_argument("--min-distinct-items", type=int, default=1)
    pg.add_argument("--limit", type=int, default=500)
    pg.add_argument("--max-options", type=int, default=DEFAULT_MAX_TARGET_OPTIONS)
    pg.add_argument("--include-voted", action="store_true")
    pg.add_argument("--out-report", default=None)
    pg.set_defaults(func=_cmd_gen_votes)

    # run-votes
    pr = sub.add_parser("run-votes", help="Execute pure-text vote requests against a live OpenAI-compatible 9B/4B endpoint.")
    pr.add_argument("--requests", required=True)
    pr.add_argument("--out-votes", required=True)
    pr.add_argument("--base-url", required=True)
    pr.add_argument("--api-key", default="")
    pr.add_argument("--concurrency", type=int, default=8)
    pr.add_argument("--timeout", type=float, default=90.0)
    pr.add_argument("--out-report", default=None)
    pr.set_defaults(func=_cmd_run_votes)

    # import-votes
    pi = sub.add_parser("import-votes", help="Import 9B & 4B vote JSONLs and adjudicate vote_status.")
    pi.add_argument("--store-dir", required=True)
    pi.add_argument("--profile-id", default=None)
    pi.add_argument("--profile-dir", default=None)
    pi.add_argument("--batch-id", default=None)
    pi.add_argument("--m2-release", default=None)
    pi.add_argument("--votes-9b", default=None)
    pi.add_argument("--votes-4b", default=None)
    pi.add_argument("--out-report", default=None)
    pi.set_defaults(func=_cmd_import_votes)

    # export-review
    pe = sub.add_parser("export-review", help="Export pending review tables (sectioned MD, full JSON, and batch decisions JSON).")
    pe.add_argument("--store-dir", required=True)
    pe.add_argument("--profile-id", default=None)
    pe.add_argument("--profile-dir", default=None)
    pe.add_argument("--batch-id", default=None)
    pe.add_argument("--review-status", default="pending")
    pe.add_argument("--limit", type=int, default=10000)
    pe.add_argument("--out-json", required=True)
    pe.add_argument("--out-md", required=True)
    pe.add_argument("--out-decisions-json", default=None)
    pe.set_defaults(func=_cmd_export_review)

    # decide
    pd = sub.add_parser("decide", help="Submit batch review decisions with operator, reason, and idempotency key.")
    pd.add_argument("--store-dir", required=True)
    pd.add_argument("--profile-id", default=None)
    pd.add_argument("--profile-dir", default=None)
    pd.add_argument("--m2-release", default=None)
    pd.add_argument("--decisions-json", default=None, help="JSON batch decision file.")
    pd.add_argument("--candidate-ids", default=None, help="Comma-separated candidate IDs.")
    pd.add_argument("--action", default="approve", choices=["approve", "reject", "assign"])
    pd.add_argument("--target-concept-id", default=None)
    pd.add_argument("--rule-kind", default=None)
    pd.add_argument("--base-release-id", default=None)
    pd.add_argument("--operator", required=True)
    pd.add_argument("--reason", default="")
    pd.add_argument("--idempotency-key", required=True)
    pd.add_argument("--out-report", default=None)
    pd.set_defaults(func=_cmd_decide)

    # publish
    pp = sub.add_parser("publish", help="Freeze approved decisions or release JSON and delta-recompute in place.")
    pp.add_argument("--store-dir", required=True)
    pp.add_argument("--profile-id", default=None)
    pp.add_argument("--profile-dir", default=None)
    pp.add_argument("--release-id", default=None)
    pp.add_argument("--base-release-id", default=None)
    pp.add_argument("--release-json", default=None)
    pp.add_argument("--candidate-ids", default=None)
    pp.add_argument("--operator", required=True)
    pp.add_argument("--reason", default="")
    pp.add_argument("--chunk-size", type=int, default=32)
    pp.add_argument("--preview-fingerprint")
    pp.add_argument("--idempotency-key")
    pp.add_argument("--out-report", default=None)
    pp.set_defaults(func=_cmd_publish)

    # rollback
    prb = sub.add_parser("rollback", help="Roll back profile to a historical release via reverse delta recomputation.")
    prb.add_argument("--store-dir", required=True)
    prb.add_argument("--profile-id", default=None)
    prb.add_argument("--profile-dir", default=None)
    prb.add_argument("--release-id", required=True)
    prb.add_argument("--operator", required=True)
    prb.add_argument("--reason", default="")
    prb.add_argument("--chunk-size", type=int, default=32)
    prb.add_argument("--preview-fingerprint")
    prb.add_argument("--idempotency-key")
    prb.add_argument("--out-report", default=None)
    prb.set_defaults(func=_cmd_rollback)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
