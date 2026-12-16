"""Build the deterministic M2.5 review queue from public configuration and fictional records."""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import random
import sqlite3
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from product_intel.store import ProductIntelStore
from product_intel.v4_ledger import commit_v4_chunk
from product_intel.v4_m2_release import build_base_m2_release_from_lexicon
from product_intel.v4_profile import compute_bundle_digests, import_v4_bundle_to_store, load_v4_bundle_from_dir

SEED = 20261214
STAMP = "2026-12-14T00:00:00+00:00"
LEX = "docs/attr-vocab/v3.0.9"
SECTIONS = {
    "agree_approve": 307, "agree_reject": 491, "disagree": 253,
    "cross_brand_or_multi": 0, "screened_out": 1007, "abstain": 53,
}
OTHER_ATTRS = (
    "material", "color", "bag_style", "movement_type", "case_material", "dial_color",
    "dial_shape", "sex", "strap_material", "metal", "shoe_style", "apparel_style",
)


def samples(surface, index, length=0):
    colors = ["雾蓝", "焦糖", "米白", "银灰", "松绿"]
    return json.dumps([
        dict(category="箱包", sourceDataset=f"样本库 {n + 1}", sourceField="title",
             itemKey=f"fiction-{index}-{n}", span=surface, rawSurface=surface,
             fieldSnippets={"title": f"星辉 {surface} 手提包 · {color}",
                            "description": ("可拆卸肩带，内置拉链袋与卡位。" * 12)[:length]},
             imageRefs=[f"/test-fixtures/{index}/{n}.svg", f"/test-fixtures/{index}/5.svg"])
        for n, color in enumerate(colors)
    ], ensure_ascii=False)


def vote(surface, target, action):
    return json.dumps(dict(status="ok", vote=dict(
        action=action, target_concept_id=target if action == "approve_alias" else "",
        reason="标题出现同系列写法" if action == "approve_alias" else "缺少明确的系列依据",
        evidence_quotes=[surface],
    )), ensure_ascii=False)


def candidates(profile_id, lex, rng):
    # Pick valid targets from the frozen catalog, never read a product or vote database.
    series = {}
    others = {}
    for concept_id, entry in sorted(lex.concepts.items()):
        if "series" in entry.attributes:
            for brand in sorted(entry.brand_scopes):
                if brand in lex.concepts and "brand" in lex.concepts[brand].attributes:
                    series.setdefault(brand, concept_id)
        for attr in OTHER_ATTRS:
            if attr in entry.attributes and not entry.brand_scopes:
                others.setdefault(attr, concept_id)
    brands = sorted(series)[:99]
    assert len(brands) == 99 and len(others) == len(OTHER_ATTRS)
    sections = [name for name, count in SECTIONS.items() for _ in range(count)]
    rng.shuffle(sections)
    for i, section in enumerate(sections):
        if i < 1368:
            attr, brand = "series", brands[i % 99]
            target = series[brand]
        else:
            attr, brand = OTHER_ATTRS[i % len(OTHER_ATTRS)], ""
            target = others[attr]
        surface = f"虚构月桂{i:04d}"
        first, second = {
            "agree_approve": ("approve_alias", "approve_alias"),
            "agree_reject": ("reject", "reject"),
            "disagree": ("approve_alias", "reject"),
            "screened_out": (None, None),
            "abstain": ("abstain", "abstain"),
        }[section]
        yield (
            f"s{i:04d}", profile_id, attr, brand, surface, surface, len(sections) - i,
            samples(surface, i, rng.randint(91, 156)), target, lex.concepts[target].canonical_label,
            vote(surface, target, first) if first else None, vote(surface, target, second) if second else None,
            "agree" if section.startswith("agree_") else section, json.dumps({"agreedAction": first if first == second else None}),
            section, STAMP, f"2026-12-14T{i // 3600:02d}:{i // 60 % 60:02d}:{i % 60:02d}+00:00",
        )


def build(out: Path, seed: int):
    if Path.cwd() != ROOT:
        raise ValueError("Run from the product-hub repository root")
    out.parent.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)
    with TemporaryDirectory(dir=out.parent) as work:
        bundle = load_v4_bundle_from_dir(lexicon_dir=LEX)
        bundle["globalConfig"]["publicLexiconPath"] = LEX
        bundle["digests"] = compute_bundle_digests(bundle)
        with (
            patch("product_intel.store.utc_now_iso", return_value=STAMP),
            patch("product_intel.v4_ledger.utc_now_iso", return_value=STAMP),
            patch("product_intel.store.uuid.uuid4", side_effect=lambda: UUID(int=rng.getrandbits(128))),
        ):
            with closing(ProductIntelStore(work)) as store:
                profile, compiled = import_v4_bundle_to_store(store, bundle, import_vocab=False)
                release = build_base_m2_release_from_lexicon(compiled.lexicon, profile=compiled)
                commit_v4_chunk(store, profile_id=profile["id"], profile_version=profile["version"],
                                m2_release=release, items=[], seed_declared_groups=True)
                with closing(store._connect()) as db, db:
                    db.executemany("""INSERT INTO pi_v4_review_candidate
                        (id,profile_id,batch_id,attr_code,brand_scope,normalized_surface,raw_surface,
                         distinct_item_count,representative_samples_json,sample_count,suggested_target_concept_id,
                         suggested_target_name,vote_9b_json,vote_4b_json,vote_status,vote_detail_json,
                         queue_section,created_at,updated_at)
                        VALUES (?,?,'fixture',?,?,?,?,?,?,5,?,?,?,?,?,?,?,?,?)""",
                        candidates(profile["id"], compiled.lexicon, rng))
                    stats = db.execute("""SELECT count(*),count(distinct attr_code),count(distinct brand_scope),
                        avg(length(cast(representative_samples_json AS blob))) FROM pi_v4_review_candidate""").fetchone()
                    assert tuple(stats[:3]) == (2111, 13, 100)
        db_path = Path(work) / "product_intel.db"
        with closing(sqlite3.connect(db_path)) as db:
            db.execute("PRAGMA journal_mode=DELETE")
            db.execute("VACUUM")
        db_path.chmod(0o600)
        os.link(db_path, out)  # Never overwrite an existing database.
    print(json.dumps(dict(seed=seed, candidates=stats[0], meanSampleBytes=round(stats[3]),
                          sqlite=sqlite3.sqlite_version, sha256=hashlib.sha256(out.read_bytes()).hexdigest())))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["synthetic"], default="synthetic")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--seed", type=int, default=SEED)
    args = parser.parse_args()
    build(args.out, args.seed)
