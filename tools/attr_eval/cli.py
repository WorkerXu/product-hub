"""CLI entry point for attr-eval v3 (concept scoring, lexicon validation, and SQLite/V4 export)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from tools.attr_eval.adapter_product_intel import (
    adapt_v4_results_jsonl,
    export_ledger_snapshot_from_sqlite,
    export_predictions_from_sqlite,
)
from tools.attr_eval.lexicon import load_equivalence_table, load_lexicon
from tools.attr_eval.schema import (
    load_a12_cases,
    load_fault_manifest,
    load_gold_jsonl,
    load_group_index,
    load_ledger_snapshot,
    load_predictions_jsonl,
)
from tools.attr_eval.score import evaluate_suite, render_markdown_report


def _load_id_list(path: str | Path) -> list[str]:
    raw = json.loads(Path(path).expanduser().resolve().read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        for k in ("record_ids", "recordIds", "ids"):
            if k in raw and isinstance(raw[k], list):
                return [str(x) for x in raw[k]]
    if isinstance(raw, list):
        return [str(x) for x in raw]
    raise ValueError(f"Expected JSON list of record IDs in {path}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m tools.attr_eval.cli", description="Attr-Eval v3 CLI")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_val = sub.add_parser("validate-lexicon", help="Validate an official v3 lexicon bundle or synthetic fixture.")
    p_val.add_argument("--lexicon", required=True, help="Path to concepts.json, bundle directory, or fixture JSON.")
    p_val.add_argument("--open-value-rules", help="Optional override path to open_value_rules.json.")
    p_val.add_argument("--normalization-rules", help="Optional override path to normalization_and_rules.json.")
    p_val.add_argument("--manifest", help="Optional override path to manifest.json.")
    p_val.add_argument("--no-verify-sha256", action="store_true")

    p_score = sub.add_parser("score", help="Run A1–A11 concept-based scoring and output JSON/Markdown/pending-review.")
    p_score.add_argument("--lexicon", required=True, help="Path to official concepts.json, bundle directory, or fixture JSON.")
    p_score.add_argument("--open-value-rules", help="Optional override path to open_value_rules.json.")
    p_score.add_argument("--normalization-rules", help="Optional override path to normalization_and_rules.json.")
    p_score.add_argument("--manifest", help="Optional override path to manifest.json.")
    p_score.add_argument("--no-verify-sha256", action="store_true")
    p_score.add_argument("--gold", help="Path to Gold v3 JSONL (truth_schema_v3.json).")
    p_score.add_argument("--predictions", help="Path to predictions JSONL.")
    p_score.add_argument("--a8-run-a", help="Path to A8 50+50 predictions JSONL.")
    p_score.add_argument("--a8-run-b", help="Path to A8 100-batch predictions JSONL.")
    p_score.add_argument("--a8-expected-ids", help="JSON list of expected record IDs for A8.")
    p_score.add_argument("--a9-run-a", help="Path to A9 original-order predictions JSONL.")
    p_score.add_argument("--a9-run-b", help="Path to A9 shuffled-order predictions JSONL.")
    p_score.add_argument("--a9-expected-ids", help="JSON list of expected record IDs for A9.")
    p_score.add_argument("--ledger", help="Path to A10 ledger snapshot JSON.")
    p_score.add_argument("--fault-manifest", help="Path to A11 fault injection manifest JSON.")
    p_score.add_argument("--fault-predictions", help="Optional predictions JSONL specifically for A11.")
    p_score.add_argument("--equivalence", help="Path to 3.0.8+ equivalence.json (applied ONLY inside A6/A7/A12).")
    p_score.add_argument(
        "--a6-baseline",
        help="Path to base release scoring JSON report for A6 release_introduced spillover comparison.",
    )
    p_score.add_argument("--a12-cases", help="Path to sealed A12 cases JSON.")
    p_score.add_argument("--group-index", help="Path to exported group-index JSON for A12 verification.")
    p_score.add_argument("--min-support", type=int, default=10)
    p_score.add_argument("--out-json", help="Write full JSON report to this path.")
    p_score.add_argument("--out-md", help="Write Markdown report to this path.")
    p_score.add_argument("--out-pending", help="Write pending-review OOV list JSON to this path.")

    p_sq = sub.add_parser("export-sqlite", help="Read-only export of predictions and/or A10 ledger from Product Hub SQLite.")
    p_sq.add_argument("--db", required=True, help="Path to product_intel.db.")
    p_sq.add_argument("--profile-id", help="Optional profile_id filter.")
    p_sq.add_argument("--out-predictions", help="Output predictions JSONL path.")
    p_sq.add_argument("--out-ledger", help="Output A10 ledger snapshot JSON path.")

    p_v4 = sub.add_parser("export-v4", help="Convert raw V4 run results JSONL into prediction JSONL.")
    p_v4.add_argument("--input", required=True)
    p_v4.add_argument("--output", required=True)
    p_v4.add_argument("--multi-group-format", choices=["list", "dict"], default="list")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.cmd == "validate-lexicon":
        lex = load_lexicon(
            args.lexicon,
            verify_sha256=not args.no_verify_sha256,
            open_value_rules_path=args.open_value_rules,
            normalization_rules_path=args.normalization_rules,
            manifest_path=args.manifest,
        )
        print(
            json.dumps(
                {
                    "valid": True,
                    "lexicon_format": lex.lexicon_format,
                    "lexicon_version": lex.lexicon_version,
                    "normalization_version": lex.normalization_version,
                    "manifest_verified": lex.manifest_verified,
                    "content_sha256": lex.computed_sha256,
                    "file_sha256s": lex.file_sha256s,
                    "concept_count": len(lex.concepts),
                    "hierarchy_edge_count": len(lex.hierarchy_edges),
                    "open_attribute_count": len(lex.open_value_rules),
                    "rule_count": len(lex.rule_registry),
                    "series_scope": lex.series_scope_counts(),
                    "expression_count": len(lex.expressions),
                    "test_vectors_verified": len(lex.norm_config.test_vectors),
                    "warnings_count": len(lex.warnings),
                    "warnings": list(lex.warnings[:10]),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.cmd == "export-sqlite":
        summary: dict[str, object] = {}
        if args.out_predictions:
            rows = export_predictions_from_sqlite(
                args.db, profile_id=args.profile_id, out_jsonl_path=args.out_predictions
            )
            summary["predictions_exported"] = len(rows)
        if args.out_ledger:
            snap = export_ledger_snapshot_from_sqlite(
                args.db, profile_id=args.profile_id, out_json_path=args.out_ledger
            )
            summary["ledger_groups"] = len(snap.groups)
            summary["recorded_source"] = snap.recorded_source
            summary["actual_source"] = snap.actual_source
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "export-v4":
        rows = adapt_v4_results_jsonl(
            args.input, args.output, multi_group_format=args.multi_group_format
        )
        print(json.dumps({"exported": len(rows), "output": str(Path(args.output).resolve())}, ensure_ascii=False))
        return 0

    if args.cmd == "score":
        lex = load_lexicon(
            args.lexicon,
            verify_sha256=not args.no_verify_sha256,
            open_value_rules_path=args.open_value_rules,
            normalization_rules_path=args.normalization_rules,
            manifest_path=args.manifest,
        )
        gold = load_gold_jsonl(args.gold, lexicon=lex) if args.gold else None
        preds = load_predictions_jsonl(args.predictions, lexicon=lex) if args.predictions else None

        a8_runs = None
        if args.a8_run_a and args.a8_run_b and args.a8_expected_ids:
            a8_runs = (
                load_predictions_jsonl(args.a8_run_a, lexicon=lex),
                load_predictions_jsonl(args.a8_run_b, lexicon=lex),
                _load_id_list(args.a8_expected_ids),
            )
        a9_runs = None
        if args.a9_run_a and args.a9_run_b and args.a9_expected_ids:
            a9_runs = (
                load_predictions_jsonl(args.a9_run_a, lexicon=lex),
                load_predictions_jsonl(args.a9_run_b, lexicon=lex),
                _load_id_list(args.a9_expected_ids),
            )
        ledger = load_ledger_snapshot(args.ledger) if args.ledger else None
        faults = load_fault_manifest(args.fault_manifest) if args.fault_manifest else None
        fault_preds = load_predictions_jsonl(args.fault_predictions, lexicon=lex) if args.fault_predictions else None
        equiv = load_equivalence_table(args.equivalence, lexicon=lex) if args.equivalence else None
        a6_baseline = (
            json.loads(Path(args.a6_baseline).expanduser().resolve().read_text(encoding="utf-8"))
            if args.a6_baseline
            else None
        )
        a12_cases = load_a12_cases(args.a12_cases, lexicon=lex) if args.a12_cases else None
        group_index = load_group_index(args.group_index) if args.group_index else None

        report = evaluate_suite(
            lexicon=lex,
            gold_records=gold,
            predictions=preds,
            a8_runs=a8_runs,
            a9_runs=a9_runs,
            ledger_snapshot=ledger,
            fault_injections=faults,
            fault_predictions=fault_preds,
            min_support=args.min_support,
            equivalence=equiv,
            a12_cases=a12_cases,
            group_index=group_index,
            a6_baseline=a6_baseline,
        )
        md = render_markdown_report(report)

        if args.out_json:
            p = Path(args.out_json).expanduser().resolve()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if args.out_md:
            p = Path(args.out_md).expanduser().resolve()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(md, encoding="utf-8")
        if args.out_pending:
            p = Path(args.out_pending).expanduser().resolve()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(
                json.dumps(report["pending_review"], ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )

        print(json.dumps({"overall_status": report["overall_status"], "gates": report["gates"]}, ensure_ascii=False, indent=2))
        return 0 if report["overall_status"] in ("pass", "no_prediction") else 2

    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
