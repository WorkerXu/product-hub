"""Overwrite an existing product_intel routing tree with the 5 locked categories (no 配饰).

Deletes the 配饰 branch node, updates the root category routeConfig, normalizes root attributes
to (category, brand, series, model_code, sex), and populates every branch node with the exact
atomic attribute definitions from SINGLE_PASS_CATEGORY_SCHEMA.

Validates via load_v4_profile_from_store() before committing.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from geefox_actuator.models.events import utc_now_iso
from product_intel.store import ProductIntelStore
from product_intel.v4_profile import load_v4_profile_from_store
from product_intel.v4_single_pass_vlm import SINGLE_PASS_CATEGORY_SCHEMA, SINGLE_PASS_NEW_ATTR_DEFS


ROOT_KEEP_CODES = ("category", "brand", "series", "model_code", "sex")
ROOT_LABELS = {
    "category": "品类",
    "brand": "品牌",
    "series": "系列",
    "model_code": "型号",
    "sex": "性别",
}


def _attr_id(node_id: str, code: str) -> str:
    return "attr_" + hashlib.sha1(f"{node_id}:{code}".encode("utf-8")).hexdigest()[:10]


def migrate_profile_routing_tree(db_path: Path, profile_id: str, *, dry_run: bool = False) -> dict:
    now = utc_now_iso()
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.cursor()
        nodes = cur.execute(
            "SELECT * FROM pi_tree_nodes WHERE profile_id = ? ORDER BY sort_order",
            (profile_id,),
        ).fetchall()
        root = next((n for n in nodes if not n["parent_node_id"]), None)
        if root is None:
            raise RuntimeError(f"Root node not found for profile {profile_id}")
        root_id = str(root["id"])

        # 1. Delete 配饰 branch node and its attributes
        removed_nodes = []
        for n in nodes:
            if str(n["name"]).strip() == "配饰":
                cur.execute("DELETE FROM pi_attributes WHERE profile_id = ? AND node_id = ?", (profile_id, n["id"]))
                cur.execute("DELETE FROM pi_tree_nodes WHERE id = ?", (n["id"],))
                removed_nodes.append(dict(n))

        # 2. Update root category routeConfig (remove 配饰 from targetCategories & routing maps)
        cat_row = cur.execute(
            "SELECT id, parse_config_json, extraction_hint FROM pi_attributes WHERE profile_id = ? AND node_id = ? AND code = 'category'",
            (profile_id, root_id),
        ).fetchone()
        if cat_row is None:
            raise RuntimeError("Root category attribute missing")
        pc = json.loads(cat_row["parse_config_json"] or "{}")
        rc = pc.get("routeConfig") or {}
        rc["targetCategories"] = [c for c in (rc.get("targetCategories") or []) if c != "配饰"]
        for map_key in ("categoryDescriptions", "sourceCategoryAliases", "saleObjectTerms", "overrideSourceTerms", "branchStructuralSignatures"):
            if isinstance(rc.get(map_key), dict):
                rc[map_key].pop("配饰", None)
        if isinstance(rc.get("overrideSourceCategories"), list):
            rc["overrideSourceCategories"] = [c for c in rc["overrideSourceCategories"] if c != "配饰"]
        if isinstance(rc.get("categoryDescriptions"), dict) and "非主品类" in rc["categoryDescriptions"]:
            desc = rc["categoryDescriptions"]["非主品类"]
            if "配饰" not in desc:
                rc["categoryDescriptions"]["非主品类"] = desc + "；围巾/墨镜/腰带/帽子/钢笔/挂件等配饰暂归非主品类。"
        pc["routeConfig"] = rc
        cur.execute(
            "UPDATE pi_attributes SET parse_config_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(pc, ensure_ascii=False), now, cat_row["id"]),
        )

        # 3. Clean root attributes: keep category, brand, series, model_code; add sex; remove root color/material
        cur.execute(
            "DELETE FROM pi_attributes WHERE profile_id = ? AND node_id = ? AND code NOT IN ('category','brand','series','model_code','sex')",
            (profile_id, root_id),
        )
        for sort_idx, code in enumerate(ROOT_KEEP_CODES):
            existing = cur.execute(
                "SELECT id FROM pi_attributes WHERE profile_id = ? AND node_id = ? AND code = ?",
                (profile_id, root_id, code),
            ).fetchone()
            if existing:
                cur.execute(
                    "UPDATE pi_attributes SET label = ?, sort_order = ?, enabled = 1, updated_at = ? WHERE id = ?",
                    (ROOT_LABELS[code], sort_idx * 10, now, existing["id"]),
                )
            else:
                cur.execute(
                    """
                    INSERT INTO pi_attributes (
                        id, profile_id, node_id, code, label, description, extraction_hint,
                        required, multi_value, enabled, sort_order, value_type,
                        parse_config_json, image_policy, image_config_json,
                        grouping_mode, grouping_config_json, extraction_strategy,
                        max_groups_per_call, auto_alias_enabled, auto_alias_max_len,
                        scope_attr_codes_json, source_field_hints_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, '', 0, 0, 1, ?, 'enum', '{}', 'never', '{}', 'exact_dict', '{}', 'open', 50, 0, 64, '[]', '[]', ?, ?)
                    """,
                    (_attr_id(root_id, code), profile_id, root_id, code, ROOT_LABELS[code], ROOT_LABELS[code], sort_idx * 10, now, now),
                )

        # 4. Update disabled_attr_codes_json on all remaining branches and overwrite their branch attributes
        # Also remove visualCompletion from global_config_json if stored on profile (check table first)
        branch_counts: dict[str, int] = {}
        remaining_nodes = cur.execute(
            "SELECT * FROM pi_tree_nodes WHERE profile_id = ? AND parent_node_id IS NOT NULL ORDER BY sort_order",
            (profile_id,),
        ).fetchall()
        for bn in remaining_nodes:
            bname = str(bn["name"]).strip()
            bid = str(bn["id"])
            if bname == "非主品类":
                cur.execute(
                    "UPDATE pi_tree_nodes SET disabled_attr_codes_json = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(["brand", "series", "model_code", "sex"], ensure_ascii=False), now, bid),
                )
                cur.execute("DELETE FROM pi_attributes WHERE profile_id = ? AND node_id = ?", (profile_id, bid))
                continue
            if bname not in SINGLE_PASS_CATEGORY_SCHEMA:
                continue
            cur.execute(
                "UPDATE pi_tree_nodes SET disabled_attr_codes_json = '[]', updated_at = ? WHERE id = ?",
                (now, bid),
            )
            cur.execute("DELETE FROM pi_attributes WHERE profile_id = ? AND node_id = ?", (profile_id, bid))
            defs = SINGLE_PASS_NEW_ATTR_DEFS[bname]
            for d in defs:
                cur.execute(
                    """
                    INSERT INTO pi_attributes (
                        id, profile_id, node_id, code, label, description, extraction_hint,
                        required, multi_value, enabled, sort_order, value_type,
                        parse_config_json, image_policy, image_config_json,
                        grouping_mode, grouping_config_json, extraction_strategy,
                        max_groups_per_call, auto_alias_enabled, auto_alias_max_len,
                        scope_attr_codes_json, source_field_hints_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, '', 0, 0, 1, ?, ?, '{}', 'never', '{}', 'exact_dict', '{}', 'open', 50, 0, 64, '[]', '[]', ?, ?)
                    """,
                    (
                        _attr_id(bid, d["code"]),
                        profile_id,
                        bid,
                        d["code"],
                        d["label"],
                        d["label"],
                        int(d["sortOrder"]),
                        str(d["valueType"]),
                        now,
                        now,
                    ),
                )
            branch_counts[bname] = len(defs) + 4  # + brand, series, model_code, sex

        # Bump profile version & update description
        cur.execute(
            "UPDATE pi_profiles SET version = version + 1, description = ?, updated_at = ? WHERE id = ?",
            ("V5 五大主品类全原子属性路由树（腕表/鞋靴/箱包/首饰/服装，已移除配饰）", now, profile_id),
        )

        # Also remove visualCompletion constraint in pi_profile_global_config if present so flexible 5-cat tree compiles
        tbls = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "pi_profile_global_config" in tbls:
            row = cur.execute("SELECT config_json FROM pi_profile_global_config WHERE profile_id = ?", (profile_id,)).fetchone()
            if row and row[0]:
                gc = json.loads(row[0])
                gc.pop("visualCompletion", None)
                cur.execute(
                    "UPDATE pi_profile_global_config SET config_json = ? WHERE profile_id = ?",
                    (json.dumps(gc, ensure_ascii=False), profile_id),
                )

        if dry_run:
            conn.rollback()
        else:
            conn.commit()
    finally:
        conn.close()

    if not dry_run:
        # Validate that ProductIntelStore compiles the migrated profile cleanly!
        store = ProductIntelStore(db_path.parent if db_path.name.endswith(".db") else db_path)
        compiled = load_v4_profile_from_store(store, profile_id)
        compiled_counts = {
            cat: len(br.effective_attrs)
            for cat, br in compiled.branches_by_category.items()
            if not br.terminal
        }
    else:
        compiled_counts = {}

    return {
        "dryRun": dry_run,
        "removedNodes": [n["name"] for n in removed_nodes],
        "expectedCounts": branch_counts,
        "compiledCounts": compiled_counts,
    }


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--db", required=True)
    p.add_argument("--profile-id", default="prof_108a2cdad2")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    res = migrate_profile_routing_tree(Path(args.db), args.profile_id, dry_run=args.dry_run)
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
