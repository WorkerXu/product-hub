#!/usr/bin/env python3
"""Build a frozen M2 candidate release JSON file from 3.0.8 / 3.0.9 vocab, equivalence, brand-only nicknames, and approved decisions.

Example usage:
    .venv/bin/python scripts/build_m2_release.py \
      --release-id rel_m2_309_cand_v1 \
      --lexicon-dir /root/attr-public/v3.0.9 \
      --equivalence /root/attr-public/v3.0.9/equivalence.json \
      --allowed-equivalence-exception shape_rectangular:shape_rectangle \
      --nickname-surfaces /root/attr-public/drafts/nickname_surfaces_3.0.9.json \
      --approved-decisions-json /tmp/approved_decisions.json \
      --out /tmp/m2_release_309_cand_v1.json
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from product_intel.v4_m2_release_builder import (
    _load_approved_decisions_file,
    _load_approved_decisions_from_store,
    build_m2_candidate_release,
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Build a frozen V4 M2 candidate release configuration JSON.")
    p.add_argument("--release-id", required=True, help="Immutable release ID (e.g. rel_m2_309_cand_v1).")
    p.add_argument("--parent-release-id", default=None, help="Optional parent release ID.")
    p.add_argument("--approved-batch-id", default=None, help="Optional approved batch ID for provenance.")
    p.add_argument(
        "--lexicon-dir",
        default="docs/attr-vocab/v3.0.8",
        help="Path to 3.0.8 or 3.0.9 public lexicon directory (default: docs/attr-vocab/v3.0.8).",
    )
    p.add_argument(
        "--lexicon-dir-in-snapshot",
        default=None,
        help="Optional portable lexiconDir path string stored inside the frozen snapshot.",
    )
    p.add_argument(
        "--equivalence",
        default=None,
        help="Path to equivalence.json (defaults to <lexicon-dir>/equivalence.json if present).",
    )
    p.add_argument(
        "--allowed-equivalence-exception",
        action="append",
        default=None,
        help="Repeatable grandfathered equivalence pair 'old_id:rep_id' (default: shape_rectangular:shape_rectangle).",
    )
    p.add_argument(
        "--no-default-equivalence-exception",
        action="store_true",
        help="Do not include default shape_rectangular:shape_rectangle exception.",
    )
    p.add_argument(
        "--nickname-surfaces",
        default=None,
        help="Path to brand-only nickname surfaces manifest JSON (e.g. nickname_surfaces_3.0.9.json or nickname_surfaces_3.0.8_reviewed.json).",
    )
    p.add_argument(
        "--nickname-attr-code",
        default="series",
        help="Target attribute code for brand-only nickname surfaces (default: series).",
    )
    p.add_argument(
        "--approved-decisions-json",
        action="append",
        default=[],
        help="Repeatable JSON/JSONL file(s) of approved alias rules/decisions.",
    )
    p.add_argument(
        "--store-dir",
        default=None,
        help="Optional ProductIntelStore directory to read approved pi_v4_review_candidate rows.",
    )
    p.add_argument("--profile-id", default=None, help="Profile ID when reading approved decisions from --store-dir.")
    p.add_argument("--batch-id", default=None, help="Optional batch ID filter when reading from --store-dir.")
    p.add_argument("--out", required=True, help="Output path for frozen release JSON file.")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    exc_pairs: list[tuple[str, str]] = []
    raw_exc = args.allowed_equivalence_exception
    if raw_exc is None and not args.no_default_equivalence_exception:
        raw_exc = ["shape_rectangular:shape_rectangle"]
    for spec in (raw_exc or []):
        if ":" not in spec:
            raise ValueError(f"Invalid --allowed-equivalence-exception '{spec}'; expected 'id_a:id_b'.")
        a, b = spec.split(":", 1)
        exc_pairs.append((a.strip(), b.strip()))

    decisions = []
    if args.store_dir:
        eff_pid = args.profile_id
        if not eff_pid:
            from product_intel.store import ProductIntelStore

            tmp_store = ProductIntelStore(args.store_dir)
            try:
                profs = tmp_store.list_profiles()
                if not profs:
                    raise ValueError(f"No profiles found in store '{args.store_dir}'; pass --profile-id explicitly.")
                eff_pid = profs[0]["id"]
            finally:
                tmp_store.close()
        decisions.extend(
            _load_approved_decisions_from_store(
                args.store_dir,
                eff_pid,
                batch_id=args.batch_id,
            )
        )
    for dec_path in (args.approved_decisions_json or []):
        decisions.extend(_load_approved_decisions_file(dec_path))

    frozen_doc, _compiled = build_m2_candidate_release(
        release_id=args.release_id,
        parent_release_id=args.parent_release_id,
        approved_batch_id=args.approved_batch_id,
        lexicon_dir=args.lexicon_dir,
        lexicon_dir_in_snapshot=args.lexicon_dir_in_snapshot,
        equivalence_path=args.equivalence,
        allowed_equivalence_exceptions=exc_pairs,
        nickname_surfaces_path=args.nickname_surfaces,
        nickname_attr_code=args.nickname_attr_code,
        approved_decisions=decisions,
        out_path=args.out,
    )
    summary = dict(frozen_doc.get("buildSummary") or {})
    summary["outPath"] = str(Path(args.out).expanduser().resolve())
    summary["fileSha256"] = frozen_doc.get("fileSha256")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
