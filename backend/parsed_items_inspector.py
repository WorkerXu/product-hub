"""Read-only inspector queries and per-attribute decision-path builder for `pi_items`.

Strictly read-only: borrows WAL connections opened with `?mode=ro` and `PRAGMA query_only=ON`,
never acquires `ProductIntelStore._lock`, and never touches extraction or grouping logic.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Mapping

from product_intel.store import ProductIntelStore

VISUAL_PART_LABELS: dict[str, str] = {
    "strap": "表带",
    "dial": "表盘",
    "bag_body": "包身",
    "hardware": "五金",
    "jewelry_body": "首饰主体",
    "garment": "衣身",
    "shoe": "鞋面",
    "accessory_body": "配饰主体",
}

ROUTE_REASON_LABELS: dict[str, str] = {
    "cpu_structural_signature": "CPU 专属字段签名",
    "cpu_structural_signature_with_part_mention": "CPU 专属签名排配件干扰",
    "cpu_unambiguous_sale_object": "CPU 主体词直判",
    "cpu_whole_product_cues": "CPU 整品特征直判",
    "cpu_whole_product_cues_with_part_mention": "CPU 整品特征排配件干扰",
    "cpu_unambiguous_terminal_object": "CPU 非主品类直判",
    "cpu_watch_clock_pattern_override": "CPU 座钟台钟排除",
    "cpu_watch_oversized_diameter_clock": "CPU 超大表径排除",
    "cpu_terminal_field_pattern": "CPU 终止正则排除",
    "cpu_terminal_field_threshold": "CPU 终止阈值排除",
    "4b_whole_product": "4B 判定主品类整品",
    "4b_standalone_part_or_container": "4B 判定单卖配件或容器",
    "4b_standalone_part_or_container_mapped_terminal": "4B 配件容器归非主品类",
    "4b_out_of_scope": "4B 判定范围外商品",
    "4b_out_of_scope_mapped_terminal": "4B 范围外归非主品类",
    "4b_sale_object_reconciled": "4B 售卖物经词表复核纠偏",
    "4b_sale_object_verified_terminal": "4B 售卖物复核归非主品类",
    "4b_missing": "4B 证据不足留空",
    "text_image_conflict": "图文主体冲突留空",
}

VISUAL_REASON_LABELS: dict[str, str] = {
    "supported": "观测与标准概念一致采纳",
    "image": "采用图像判读结果",
    "abstain_token": "模型按规则显式弃权",
    "negative_rule": "命中弃权观测条件",
    "unknown_observation": "图像特征无法辨认",
    "observation_conflict": "观测特征与候选值矛盾",
    "not_visible": "目标部位不可见",
    "confused": "部位遮挡或主体混淆",
    "risk": "存在反光偏色或干扰风险",
    "box_too_small": "目标部位框短边不足",
    "no_box": "未能定位目标部位框",
    "wrong_part": "定位部位与目标不符",
    "subject_ambiguous": "画面存在多件主商品难分",
    "subject_mismatch": "画面主物与品类不符",
    "subject_unclear": "画面主商品无法确认",
    "brand_conflict": "品牌冲突阻断投影",
    "text_present": "文本已有值不走看图",
    "present": "文本已有值不走看图",
    "text_satisfied": "文本已有证据无需看图",
    "other_part": "文本仅提及其他部位，触发看图",
    "other_field": "文本仅提及其他部位，触发看图",
    "missing_text": "文本缺失，触发看图补抽",
    "absent": "文本缺失，触发看图补抽",
}

ABSTAIN_REASON_LABELS: dict[str, str] = {
    "lexicon_oov": "词典未收录，转入待审池",
    "conflict_unverifiable": "多源文本冲突不可核实",
    "m2_r65_logo_or_pattern": "品牌标志或通用花纹不作系列",
    "m2_retired_concept_invalidated": "旧概念已退役留空",
}

RULE_KIND_LABELS: dict[str, str] = {
    "official": "公共词典标准词",
    "synonym": "已审同义词规则",
    "nickname": "已审俗称规则",
    "open": "开放值确定性归一",
    "pending_oov": "词典未命中待审",
}

TITLE_FIELD_CANDIDATES: tuple[str, ...] = (
    "title",
    "sku_name",
    "name",
    "product_name",
    "alias_name",
    "sub_name",
)

CORE_PRIORITY_CODES: tuple[str, ...] = (
    "brand",
    "series",
    "model_code",
    "strap_material",
    "case_material",
    "dial_color",
    "case_diameter_mm",
    "bag_style",
    "jewelry_style",
    "apparel_style",
    "shoe_style",
    "accessory_style",
    "color",
    "material",
    "metal",
    "gemstone",
)


def _json_loads(raw: Any, default: Any) -> Any:
    if raw is None:
        return default
    if not isinstance(raw, str):
        return raw
    text = raw.strip()
    if not text:
        return default
    try:
        return json.loads(text)
    except Exception:
        return default


def _stringify_val(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, list):
        parts = [str(x).strip() for x in val if x is not None and str(x).strip()]
        return "、".join(parts)
    if isinstance(val, dict):
        if "axes" in val and "unit" in val:
            axes = [str(x).strip() for x in (val.get("axes") or []) if str(x).strip()]
            return f"{'*'.join(axes)}{val.get('unit') or ''}" if axes else ""
        if "code" in val:
            return str(val.get("code") or "").strip()
        return json.dumps(val, ensure_ascii=False)
    return str(val).strip()


def _flatten_group_entries(group_slot: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if group_slot is None:
        return out
    if isinstance(group_slot, Mapping):
        if "items" in group_slot or "pending" in group_slot:
            for sub in group_slot.get("items") or []:
                if isinstance(sub, Mapping) and sub.get("groupCode"):
                    out.append(dict(sub))
            for sub in group_slot.get("pending") or []:
                if isinstance(sub, Mapping) and sub.get("groupCode"):
                    out.append(dict(sub))
        elif group_slot.get("groupCode"):
            out.append(dict(group_slot))
    elif isinstance(group_slot, list):
        for sub in group_slot:
            if isinstance(sub, Mapping) and sub.get("groupCode"):
                out.append(dict(sub))
    return out


def _is_meaningful_rewrite(raw_text: str, canon_text: str) -> bool:
    r = (raw_text or "").strip()
    c = (canon_text or "").strip()
    if not r or not c:
        return False
    return r != c


def _extract_title(bound_fields: Mapping[str, Any], input_text: str, source_record_id: str | None, item_key: str | None) -> str:
    for key in TITLE_FIELD_CANDIDATES:
        v = bound_fields.get(key)
        if v is not None and str(v).strip():
            return str(v).strip()
    if input_text and input_text.strip():
        first_line = input_text.strip().splitlines()[0].strip()
        if first_line:
            return first_line[:160]
    return str(source_record_id or item_key or "未命名商品")


def _resolve_profile_id_conn(conn: sqlite3.Connection, profile_id: str | None) -> tuple[str, sqlite3.Row]:
    if profile_id and profile_id.strip():
        row = conn.execute("SELECT * FROM pi_profiles WHERE id = ?", (profile_id.strip(),)).fetchone()
        if row is None:
            raise KeyError(f"Profile not found: {profile_id}")
        return str(row["id"]), row
    row = conn.execute("SELECT * FROM pi_profiles ORDER BY updated_at DESC, created_at DESC LIMIT 1").fetchone()
    if row is None:
        raise KeyError("No attribute profile exists.")
    return str(row["id"]), row


def _load_profile_attr_catalog_conn(conn: sqlite3.Connection, profile_id: str) -> dict[str, Any]:
    """Load tree nodes and attribute definitions for `profile_id` from a read-only connection."""
    nodes = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM pi_tree_nodes WHERE profile_id = ? ORDER BY sort_order ASC, created_at ASC",
            (profile_id,),
        ).fetchall()
    ]
    route_group_ids = [str(n["route_group_id"]) for n in nodes if n.get("route_group_id")]
    route_group_names: dict[str, str] = {}
    if route_group_ids:
        ph = ",".join("?" for _ in route_group_ids)
        for r in conn.execute(
            f"SELECT id, canonical_name FROM pi_attr_groups WHERE id IN ({ph})",
            route_group_ids,
        ).fetchall():
            route_group_names[str(r["id"])] = str(r["canonical_name"] or "")

    attrs_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM pi_attributes WHERE profile_id = ? ORDER BY sort_order ASC, code ASC",
            (profile_id,),
        ).fetchall()
    ]

    root_node = next((n for n in nodes if not n.get("parent_node_id")), None)
    root_nid = str(root_node["id"]) if root_node else ""

    node_by_id: dict[str, dict[str, Any]] = {}
    branch_by_category: dict[str, dict[str, Any]] = {}
    for n in nodes:
        nid = str(n["id"])
        rg_id = str(n.get("route_group_id") or "")
        cat_name = route_group_names.get(rg_id) or str(n.get("name") or "").strip()
        n["categoryName"] = "根层" if nid == root_nid else cat_name
        n["disabledAttrCodes"] = _json_loads(n.get("disabled_attr_codes_json"), [])
        node_by_id[nid] = n
        if nid != root_nid and cat_name:
            branch_by_category[cat_name] = n

    attrs_by_node: dict[str, list[dict[str, Any]]] = {}
    label_by_code: dict[str, str] = {}
    root_route_attr: dict[str, Any] | None = None

    for r in attrs_rows:
        pc = _json_loads(r.get("parse_config_json"), {})
        gc = _json_loads(r.get("grouping_config_json"), {})
        ic = _json_loads(r.get("image_config_json"), {})
        ad = {
            "id": str(r["id"]),
            "nodeId": str(r.get("node_id") or root_nid),
            "code": str(r["code"]),
            "label": str(r.get("label") or r["code"]),
            "description": str(r.get("description") or ""),
            "extractionHint": str(r.get("extraction_hint") or ""),
            "required": bool(r.get("required", 0)),
            "multiValue": bool(r.get("multi_value", 0)),
            "enabled": bool(r.get("enabled", 1)),
            "sortOrder": int(r.get("sort_order") or 0),
            "valueType": str(r.get("value_type") or "text"),
            "parseConfig": pc,
            "imagePolicy": str(r.get("image_policy") or "never"),
            "imageConfig": ic,
            "groupingMode": str(r.get("grouping_mode") or "exact_dict"),
            "groupingConfig": gc,
            "extractionStrategy": str(r.get("extraction_strategy") or "standard_guided"),
            "scopeAttrCodes": _json_loads(r.get("scope_attr_codes_json"), []),
            "sourceFieldHints": _json_loads(r.get("source_field_hints_json"), []),
        }
        attrs_by_node.setdefault(ad["nodeId"], []).append(ad)
        if ad["code"] not in label_by_code:
            label_by_code[ad["code"]] = ad["label"]
        if ad["nodeId"] == root_nid and (
            gc.get("archetype") == "route" or isinstance(pc.get("routeConfig"), dict)
        ):
            root_route_attr = ad

    return {
        "rootNodeId": root_nid,
        "nodeById": node_by_id,
        "branchByCategory": branch_by_category,
        "attrsByNode": attrs_by_node,
        "labelByCode": label_by_code,
        "rootRouteAttr": root_route_attr,
    }


def _classify_attr_mechanism(attr: Mapping[str, Any]) -> str:
    pc = attr.get("parseConfig") or {}
    gc = attr.get("groupingConfig") or {}
    arch = str(gc.get("archetype") or "").lower()
    gran = str(gc.get("granularity") or "").lower()
    if arch == "route" or gran == "route" or isinstance(pc.get("routeConfig"), Mapping):
        return "route"
    if isinstance(pc.get("deriveFromAttr"), str) and pc["deriveFromAttr"].strip():
        return "derived"
    if arch == "measure" or gran == "measure" or attr.get("extractionStrategy") == "raw_only":
        return "measure"
    if arch == "code" or gran == "identifier" or attr.get("valueType") == "identifier" or attr.get("extractionStrategy") == "exact_code":
        return "code"
    return "dict_m2"


def _effective_attrs_for_category(catalog: Mapping[str, Any], category: str | None) -> list[dict[str, Any]]:
    root_nid = str(catalog.get("rootNodeId") or "")
    attrs_by_node: Mapping[str, list[dict[str, Any]]] = catalog.get("attrsByNode") or {}
    root_attrs = list(attrs_by_node.get(root_nid) or [])
    route_code = str((catalog.get("rootRouteAttr") or {}).get("code") or "category")

    branch = (catalog.get("branchByCategory") or {}).get(category or "")
    if not branch:
        return [dict(a, isBranchOwn=True) for a in root_attrs if a.get("enabled", True)]

    disabled = {str(c).strip() for c in (branch.get("disabledAttrCodes") or []) if str(c).strip()}
    merged: dict[str, dict[str, Any]] = {}
    for a in root_attrs:
        code = str(a["code"])
        if code == route_code or code in disabled or not a.get("enabled", True):
            continue
        cloned = dict(a, isBranchOwn=False)
        ic = cloned.get("imageConfig")
        if isinstance(ic, Mapping) and isinstance(ic.get("byCategory"), Mapping):
            cloned["imageConfig"] = dict(ic["byCategory"].get(category) or {})
        merged[code] = cloned

    bnid = str(branch["id"])
    for a in attrs_by_node.get(bnid) or []:
        code = str(a["code"])
        if code in disabled:
            continue
        if not a.get("enabled", True):
            merged.pop(code, None)
            continue
        cloned = dict(a, isBranchOwn=True)
        ic = cloned.get("imageConfig")
        if isinstance(ic, Mapping) and isinstance(ic.get("byCategory"), Mapping):
            cloned["imageConfig"] = dict(ic["byCategory"].get(category) or {})
        merged[code] = cloned

    ordered = sorted(merged.values(), key=lambda x: (int(x.get("sortOrder") or 0), str(x.get("code") or "")))
    if catalog.get("rootRouteAttr"):
        return [dict(catalog["rootRouteAttr"], isBranchOwn=False), *ordered]
    return ordered


def _load_brand_concept_names_conn(conn: sqlite3.Connection, profile_id: str) -> dict[str, str]:
    rows = conn.execute(
        """
        SELECT target_concept_id, canonical_name
        FROM pi_attr_groups
        WHERE profile_id = ? AND attr_code = 'brand' AND target_concept_id IS NOT NULL AND status != 'merged'
        """,
        (profile_id,),
    ).fetchall()
    return {str(r["target_concept_id"]): str(r["canonical_name"]) for r in rows if r["target_concept_id"]}


def _format_scope_display(scope_key: str, brand_names: Mapping[str, str], label_by_code: Mapping[str, str]) -> str:
    sk = (scope_key or "").strip()
    if not sk:
        return "全局"
    parts: list[str] = []
    for seg in sk.split("|"):
        if ":" not in seg:
            parts.append(seg)
            continue
        k, v = seg.split(":", 1)
        k_label = label_by_code.get(k, k)
        if k == "brand":
            v_label = brand_names.get(v, v)
            parts.append(f"{k_label}: {v_label}")
        else:
            parts.append(f"{k_label}: {v}")
    return " · ".join(parts)


def get_parsed_items_facets(store: ProductIntelStore, *, profile_id: str | None = None) -> dict[str, Any]:
    """Return fast profile-level item counts, categories, datasets, and searchable filter attributes."""
    with store._borrow_readonly_conn() as conn:
        pid, prof_row = _resolve_profile_id_conn(conn, profile_id)
        catalog = _load_profile_attr_catalog_conn(conn, pid)

        agg = conn.execute(
            """
            SELECT
                COUNT(*) AS total_cnt,
                SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed_cnt,
                SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed_cnt,
                SUM(CASE WHEN image_triggered = 1 THEN 1 ELSE 0 END) AS visual_cnt,
                SUM(CASE WHEN oov_evidences_json != '[]' AND oov_evidences_json != '' THEN 1 ELSE 0 END) AS oov_cnt
            FROM pi_items
            WHERE profile_id = ?
            """,
            (pid,),
        ).fetchone()

        visual_adopted_row = conn.execute(
            """
            SELECT COUNT(DISTINCT item_key) AS cnt
            FROM pi_item_observations
            WHERE profile_id = ? AND source = 'image'
            """,
            (pid,),
        ).fetchone()

        cat_rows = conn.execute(
            """
            SELECT COALESCE(NULLIF(routed_category, ''), '未分类') AS cat, COUNT(*) AS cnt
            FROM pi_items
            WHERE profile_id = ?
            GROUP BY 1
            ORDER BY cnt DESC, cat ASC
            """,
            (pid,),
        ).fetchall()

        ds_rows = conn.execute(
            """
            SELECT COALESCE(NULLIF(source_dataset, ''), 'manual') AS ds, COUNT(*) AS cnt
            FROM pi_items
            WHERE profile_id = ?
            GROUP BY 1
            ORDER BY cnt DESC, ds ASC
            """,
            (pid,),
        ).fetchall()

        grp_stats_rows = conn.execute(
            """
            SELECT attr_code, COUNT(*) AS grp_cnt, COALESCE(SUM(hit_count), 0) AS hit_sum
            FROM pi_attr_groups
            WHERE profile_id = ? AND status != 'merged' AND hit_count > 0
            GROUP BY attr_code
            """,
            (pid,),
        ).fetchall()
        grp_stats = {str(r["attr_code"]): (int(r["grp_cnt"]), int(r["hit_sum"])) for r in grp_stats_rows}

        categories = [{"value": str(r["cat"]), "count": int(r["cnt"])} for r in cat_rows]
        cat_total_hits = sum(c["count"] for c in categories if c["value"] != "FAILED")

        # Assemble unique searchable attribute descriptors
        node_by_id = catalog["nodeById"]
        root_nid = catalog["rootNodeId"]
        attr_entries_by_code: dict[str, dict[str, Any]] = {}
        ordered_codes: list[str] = []

        all_nodes_order = [root_nid, *[nid for nid in node_by_id if nid != root_nid]]
        for nid in all_nodes_order:
            bname = "共用" if nid == root_nid else str(node_by_id[nid].get("categoryName") or "")
            for a in catalog["attrsByNode"].get(nid) or []:
                if not a.get("enabled", True):
                    continue
                code = str(a["code"])
                mech = _classify_attr_mechanism(a)
                if code not in attr_entries_by_code:
                    g_cnt, h_sum = (
                        (len([c for c in categories if c["value"] != "FAILED"]), cat_total_hits)
                        if mech == "route"
                        else grp_stats.get(code, (0, 0))
                    )
                    attr_entries_by_code[code] = {
                        "code": code,
                        "label": str(a["label"]),
                        "branches": [bname] if bname else [],
                        "mechanism": mech,
                        "valueType": str(a["valueType"]),
                        "groupCount": g_cnt,
                        "hitCount": h_sum,
                        "supportsStandardValues": True,
                    }
                    ordered_codes.append(code)
                else:
                    if bname and bname not in attr_entries_by_code[code]["branches"]:
                        attr_entries_by_code[code]["branches"].append(bname)

        return {
            "profileId": pid,
            "profileName": str(prof_row["name"] or ""),
            "activeReleaseId": prof_row["active_release_id"] if "active_release_id" in prof_row.keys() else None,
            "totals": {
                "total": int(agg["total_cnt"] or 0) if agg else 0,
                "completed": int(agg["completed_cnt"] or 0) if agg else 0,
                "failed": int(agg["failed_cnt"] or 0) if agg else 0,
                "visualTriggered": int(agg["visual_cnt"] or 0) if agg else 0,
                "visualAdopted": int(visual_adopted_row["cnt"] or 0) if visual_adopted_row else 0,
                "hasOov": int(agg["oov_cnt"] or 0) if agg else 0,
            },
            "categories": categories,
            "datasets": [{"value": str(r["ds"]), "count": int(r["cnt"])} for r in ds_rows],
            "attributes": [attr_entries_by_code[c] for c in ordered_codes],
        }


def list_parsed_item_attr_values(
    store: ProductIntelStore,
    *,
    profile_id: str | None,
    attr_code: str,
    query: str = "",
    status: str = "all",
    limit: int = 60,
    offset: int = 0,
) -> dict[str, Any]:
    """Search standard values (and matching raw aliases) for a selected `attr_code`."""
    clean_attr = (attr_code or "").strip()
    if not clean_attr:
        return {"attrCode": "", "attrLabel": "", "values": [], "total": 0}
    q = (query or "").strip()
    eff_limit = max(1, min(int(limit or 60), 200))
    eff_offset = max(0, int(offset or 0))

    with store._borrow_readonly_conn() as conn:
        pid, _ = _resolve_profile_id_conn(conn, profile_id)
        catalog = _load_profile_attr_catalog_conn(conn, pid)
        attr_label = catalog["labelByCode"].get(clean_attr, clean_attr)
        route_code = str((catalog.get("rootRouteAttr") or {}).get("code") or "category")

        if clean_attr == route_code:
            cat_rows = conn.execute(
                """
                SELECT routed_category AS cat, COUNT(*) AS cnt
                FROM pi_items
                WHERE profile_id = ? AND routed_category IS NOT NULL AND routed_category != '' AND routed_category != 'FAILED'
                GROUP BY 1
                ORDER BY cnt DESC, cat ASC
                """,
                (pid,),
            ).fetchall()
            all_vals = [
                {
                    "groupId": f"category:{r['cat']}",
                    "groupCode": str(r["cat"]),
                    "canonicalName": str(r["cat"]),
                    "status": "active",
                    "scopeKey": "",
                    "scopeLabel": "",
                    "hitCount": int(r["cnt"]),
                    "matchedAlias": None,
                }
                for r in cat_rows
                if not q or q.lower() in str(r["cat"]).lower()
            ]
            return {
                "attrCode": clean_attr,
                "attrLabel": attr_label,
                "total": len(all_vals),
                "values": all_vals[eff_offset : eff_offset + eff_limit],
            }

        brand_names = _load_brand_concept_names_conn(conn, pid)
        clauses = ["g.profile_id = ?", "g.attr_code = ?", "g.status != 'merged'", "g.hit_count > 0"]
        params: list[Any] = [pid, clean_attr]

        if status in ("active", "pending"):
            clauses.append("g.status = ?")
            params.append(status)

        if q:
            clauses.append(
                """(
                    instr(lower(g.canonical_name), lower(?)) > 0
                    OR instr(lower(g.group_code), lower(?)) > 0
                    OR EXISTS (
                        SELECT 1 FROM pi_attr_aliases a
                        WHERE a.group_id = g.id
                          AND (instr(lower(a.raw_alias), lower(?)) > 0 OR instr(lower(a.normalized_alias), lower(?)) > 0)
                    )
                )"""
            )
            params.extend([q, q, q, q])

        where_sql = "WHERE " + " AND ".join(clauses)
        total = int(conn.execute(f"SELECT COUNT(*) FROM pi_attr_groups g {where_sql}", params).fetchone()[0])
        rows = conn.execute(
            f"""
            SELECT g.id, g.group_code, g.canonical_name, g.status, g.scope_key, g.hit_count
            FROM pi_attr_groups g
            {where_sql}
            ORDER BY g.hit_count DESC, g.canonical_name ASC, g.id ASC
            LIMIT ? OFFSET ?
            """,
            [*params, eff_limit, eff_offset],
        ).fetchall()

        values: list[dict[str, Any]] = []
        q_low = q.lower()
        for r in rows:
            gid = str(r["id"])
            canon = str(r["canonical_name"] or "")
            matched_alias: str | None = None
            if q and q_low not in canon.lower():
                arow = conn.execute(
                    """
                    SELECT raw_alias FROM pi_attr_aliases
                    WHERE group_id = ?
                      AND (instr(lower(raw_alias), lower(?)) > 0 OR instr(lower(normalized_alias), lower(?)) > 0)
                    ORDER BY hit_count DESC LIMIT 1
                    """,
                    (gid, q, q),
                ).fetchone()
                if arow is not None:
                    matched_alias = str(arow["raw_alias"])
            sk = str(r["scope_key"] or "")
            values.append(
                {
                    "groupId": gid,
                    "groupCode": str(r["group_code"] or ""),
                    "canonicalName": canon,
                    "status": str(r["status"] or "active"),
                    "scopeKey": sk,
                    "scopeLabel": _format_scope_display(sk, brand_names, catalog["labelByCode"]) if sk else "",
                    "hitCount": int(r["hit_count"] or 0),
                    "matchedAlias": matched_alias,
                }
            )

        return {
            "attrCode": clean_attr,
            "attrLabel": attr_label,
            "total": total,
            "values": values,
        }


def _summarize_item_row(
    row: sqlite3.Row,
    *,
    label_by_code: Mapping[str, str],
) -> dict[str, Any]:
    images = [str(u).strip() for u in _json_loads(row["input_images_json"], []) if str(u or "").strip()]
    bound = _json_loads(row["bound_fields_json"], {})
    if not isinstance(bound, Mapping):
        bound = {}
    attrs = _json_loads(row["attributes_json"], {})
    if not isinstance(attrs, Mapping):
        attrs = {}
    groups = _json_loads(row["groups_json"], {})
    if not isinstance(groups, Mapping):
        groups = {}
    oovs = _json_loads(row["oov_evidences_json"], [])
    if not isinstance(oovs, list):
        oovs = []
    trace = _json_loads(row["trace_json"], {})
    if not isinstance(trace, Mapping):
        trace = {}

    title = _extract_title(bound, str(row["input_text"] or ""), row["source_record_id"], row["item_key"])
    calls_raw = trace.get("calls") if isinstance(trace.get("calls"), Mapping) else {}
    calls = {
        "calls9bText": int(calls_raw.get("calls9bText") or 0),
        "calls9bVisual": int(calls_raw.get("calls9bVisual") or 0),
        "calls4b": int(calls_raw.get("calls4b") or 0),
        "calls4bText": int(calls_raw.get("calls4bText") or 0),
        "calls4bImage": int(calls_raw.get("calls4bImage") or 0),
    }

    route_obj = trace.get("route") if isinstance(trace.get("route"), Mapping) else {}
    route_method = str(trace.get("routeMethod") or route_obj.get("method") or "") or None

    vis_obj = trace.get("visual") if isinstance(trace.get("visual"), Mapping) else {}
    vis_slots = vis_obj.get("slots") if isinstance(vis_obj.get("slots"), Mapping) else {}
    accepted_vis: list[str] = []
    abstained_vis: list[str] = []
    box_count = 0
    for scode, sinfo in vis_slots.items():
        if not isinstance(sinfo, Mapping):
            continue
        ans = sinfo.get("answer") if isinstance(sinfo.get("answer"), Mapping) else {}
        if isinstance(ans.get("bbox"), list) and len(ans["bbox"]) == 4:
            box_count += 1
        if sinfo.get("applied") or sinfo.get("accepted"):
            accepted_vis.append(label_by_code.get(str(scode), str(scode)))
        elif sinfo.get("eligible"):
            abstained_vis.append(label_by_code.get(str(scode), str(scode)))

    vis_attempted = bool(row["image_triggered"]) or calls["calls9bVisual"] > 0 or calls["calls4bImage"] > 0 or bool(vis_slots)

    # Compute stats & core attribute chips
    extracted_cnt = 0
    rewritten_cnt = 0
    image_filled_cnt = 0
    m2_filled_set = set(trace.get("m2RuleFilledAttrs") or [])

    resolved_by_code: dict[str, dict[str, Any]] = {}
    all_codes = list(dict.fromkeys([*attrs.keys(), *groups.keys()]))
    for code in all_codes:
        slot = attrs.get(code) if isinstance(attrs.get(code), Mapping) else {}
        g_entries = _flatten_group_entries(groups.get(code))
        slot_ok = str(slot.get("status") or "").lower() == "ok"
        active_g = [g for g in g_entries if not g.get("isPendingOov") and g.get("status") != "pending"]
        pending_g = [g for g in g_entries if g.get("isPendingOov") or g.get("status") == "pending"]

        raw_str = _stringify_val(slot.get("rawValue") if slot.get("rawValue") is not None else slot.get("span"))
        val_str = _stringify_val(slot.get("value"))
        canon_str = "、".join(dict.fromkeys(str(g.get("canonicalName") or "").strip() for g in active_g if g.get("canonicalName")))
        final_str = canon_str or val_str
        src = str(slot.get("source") or "none")
        if code in m2_filled_set or slot.get("m2RuleFilled"):
            src = "m2_rule"

        if slot_ok and final_str:
            extracted_cnt += 1
            if src == "image":
                image_filled_cnt += 1
            eff_raw = raw_str or val_str
            is_rw = _is_meaningful_rewrite(eff_raw, final_str)
            if is_rw:
                rewritten_cnt += 1
            resolved_by_code[code] = {
                "code": code,
                "label": label_by_code.get(code, code),
                "rawValue": eff_raw,
                "canonicalValue": final_str,
                "rewritten": is_rw,
                "source": src,
                "isPendingOov": False,
            }
        elif pending_g:
            p_raw = "、".join(dict.fromkeys(str(g.get("canonicalName") or g.get("rawAlias") or "").strip() for g in pending_g))
            if p_raw:
                resolved_by_code[code] = {
                    "code": code,
                    "label": label_by_code.get(code, code),
                    "rawValue": p_raw,
                    "canonicalValue": p_raw,
                    "rewritten": False,
                    "source": "oov",
                    "isPendingOov": True,
                }

    core_chips: list[dict[str, Any]] = []
    seen_chip_codes: set[str] = set()
    for pcode in (*CORE_PRIORITY_CODES, *resolved_by_code.keys()):
        if pcode in resolved_by_code and pcode not in seen_chip_codes and not resolved_by_code[pcode]["isPendingOov"]:
            core_chips.append(resolved_by_code[pcode])
            seen_chip_codes.add(pcode)
            if len(core_chips) >= 5:
                break

    oov_previews: list[dict[str, Any]] = []
    seen_oov_pairs: set[tuple[str, str]] = set()
    for ev in oovs:
        if not isinstance(ev, Mapping):
            continue
        ac = str(ev.get("attrCode") or "")
        rv = str(ev.get("rawValue") or ev.get("span") or "").strip()
        if not ac or not rv or (ac, rv) in seen_oov_pairs:
            continue
        seen_oov_pairs.add((ac, rv))
        oov_previews.append(
            {
                "attrCode": ac,
                "attrLabel": label_by_code.get(ac, ac),
                "rawValue": rv,
                "missReason": str(ev.get("missReason") or "lexicon_oov"),
            }
        )

    return {
        "id": str(row["id"]),
        "profileId": str(row["profile_id"]),
        "profileVersion": int(row["profile_version"] or 1),
        "itemKey": row["item_key"],
        "sourceDataset": row["source_dataset"],
        "sourceRecordId": row["source_record_id"],
        "title": title,
        "thumbnailUrl": images[0] if images else None,
        "imageCount": len(images),
        "routedCategory": row["routed_category"],
        "routeMethod": route_method,
        "status": str(row["status"] or "completed"),
        "lastAttemptStatus": row["last_attempt_status"],
        "errorMessage": row["error_message"] or row["last_attempt_error"],
        "imageTriggered": bool(row["image_triggered"]),
        "calls": calls,
        "visualSummary": {
            "attempted": vis_attempted,
            "stage": str(vis_obj.get("stage") or "") or None,
            "boxCount": box_count,
            "acceptedSlots": accepted_vis,
            "abstainedSlots": abstained_vis,
        },
        "coreAttributes": core_chips,
        "stats": {
            "extractedCount": extracted_cnt,
            "rewrittenCount": rewritten_cnt,
            "oovCount": len(seen_oov_pairs),
            "imageFilledCount": image_filled_cnt,
        },
        "oovPreviews": oov_previews[:3],
        "m2ReleaseId": row["last_success_release_id"] or trace.get("m2ReleaseId"),
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }


def list_parsed_items(
    store: ProductIntelStore,
    *,
    profile_id: str | None = None,
    dataset_name: str | None = None,
    category: str | None = None,
    status: str = "all",
    visual_filter: str = "all",
    oov_filter: str = "all",
    attr_code: str | None = None,
    group_id: str | None = None,
    attr_value: str | None = None,
    attr_source: str = "all",
    query: str = "",
    limit: int = 30,
    offset: int = 0,
) -> dict[str, Any]:
    """Paginate and filter parsed items with adaptive covering-index plans."""
    eff_limit = max(1, min(int(limit or 30), 100))
    eff_offset = max(0, int(offset or 0))
    clean_ds = (dataset_name or "").strip()
    clean_cat = (category or "").strip()
    clean_attr = (attr_code or "").strip()
    clean_gid = (group_id or "").strip()
    clean_val = (attr_value or "").strip()
    clean_q = (query or "").strip()

    with store._borrow_readonly_conn() as conn:
        pid, _ = _resolve_profile_id_conn(conn, profile_id)
        catalog = _load_profile_attr_catalog_conn(conn, pid)
        route_code = str((catalog.get("rootRouteAttr") or {}).get("code") or "category")

        # Handle category selected through the attribute filter
        if clean_gid.startswith("category:"):
            clean_cat = clean_gid.split(":", 1)[1].strip()
            clean_gid = ""
            if clean_attr == route_code:
                clean_attr = ""
        elif clean_attr == route_code and clean_val:
            clean_cat = clean_val
            clean_val = ""
            clean_attr = ""

        item_clauses: list[str] = ["i.profile_id = ?"]
        item_params: list[Any] = [pid]

        if clean_ds and clean_ds != "all":
            item_clauses.append("i.source_dataset = ?")
            item_params.append(clean_ds)

        if clean_cat and clean_cat != "all":
            if clean_cat == "未分类":
                item_clauses.append("(i.routed_category IS NULL OR i.routed_category = '')")
            else:
                item_clauses.append("i.routed_category = ?")
                item_params.append(clean_cat)

        if status == "completed":
            item_clauses.append("i.status = 'completed'")
        elif status == "failed":
            item_clauses.append("i.status = 'failed'")
        elif status == "last_failed":
            item_clauses.append("(i.status = 'failed' OR i.last_attempt_status = 'failed')")

        if visual_filter == "triggered":
            item_clauses.append("i.image_triggered = 1")
        elif visual_filter == "adopted":
            item_clauses.append(
                """(
                    i.image_triggered = 1
                    AND EXISTS (
                        SELECT 1 FROM pi_item_observations vo
                        WHERE vo.profile_id = i.profile_id AND vo.item_key = i.item_key AND vo.source = 'image'
                    )
                )"""
            )
        elif visual_filter == "abstained":
            item_clauses.append(
                """(
                    i.image_triggered = 1
                    AND NOT EXISTS (
                        SELECT 1 FROM pi_item_observations vo
                        WHERE vo.profile_id = i.profile_id AND vo.item_key = i.item_key AND vo.source = 'image'
                    )
                )"""
            )
        elif visual_filter == "route_image":
            item_clauses.append("(instr(i.trace_json, '\"calls4bImage\":1') > 0 OR instr(i.trace_json, '\"4b_image\"') > 0)")

        if oov_filter == "has_oov":
            item_clauses.append("(i.oov_evidences_json != '[]' AND i.oov_evidences_json != '')")
        elif oov_filter == "no_oov":
            item_clauses.append("(i.oov_evidences_json = '[]' OR i.oov_evidences_json = '')")

        if clean_q:
            item_clauses.append(
                """(
                    instr(lower(COALESCE(i.item_key, '')), lower(?)) > 0
                    OR instr(lower(COALESCE(i.source_record_id, '')), lower(?)) > 0
                    OR instr(lower(i.bound_fields_json), lower(?)) > 0
                    OR instr(lower(i.input_text), lower(?)) > 0
                    OR instr(lower(i.attributes_json), lower(?)) > 0
                    OR instr(lower(i.groups_json), lower(?)) > 0
                    OR instr(lower(i.oov_evidences_json), lower(?)) > 0
                )"""
            )
            item_params.extend([clean_q] * 7)

        # Resolve target group IDs if filtering by standard value
        target_group_ids: list[str] = []
        target_attr_for_group = clean_attr
        est_group_hits = 0
        if clean_gid:
            grow = conn.execute(
                "SELECT id, attr_code, hit_count FROM pi_attr_groups WHERE id = ? AND profile_id = ?",
                (clean_gid, pid),
            ).fetchone()
            if grow is None:
                return {"items": [], "total": 0, "limit": eff_limit, "offset": eff_offset}
            target_group_ids = [str(grow["id"])]
            target_attr_for_group = str(grow["attr_code"])
            est_group_hits = int(grow["hit_count"] or 0)
        elif clean_attr and clean_val:
            grows = conn.execute(
                """
                SELECT id, hit_count FROM pi_attr_groups
                WHERE profile_id = ? AND attr_code = ? AND lower(canonical_name) = lower(?) AND status != 'merged'
                """,
                (pid, clean_attr, clean_val),
            ).fetchall()
            if not grows:
                return {"items": [], "total": 0, "limit": eff_limit, "offset": eff_offset}
            target_group_ids = [str(r["id"]) for r in grows]
            est_group_hits = sum(int(r["hit_count"] or 0) for r in grows)

        page_ids: list[str] = []
        total = 0

        if target_group_ids:
            g_ph = ",".join("?" for _ in target_group_ids)
            alias_rows = conn.execute(
                f"SELECT id FROM pi_attr_aliases WHERE group_id IN ({g_ph})",
                target_group_ids,
            ).fetchall()
            alias_ids = [str(r["id"]) for r in alias_rows]
            if not alias_ids:
                return {"items": [], "total": 0, "limit": eff_limit, "offset": eff_offset}

            src_clause_sub = ""
            src_params_sub: list[Any] = []
            if attr_source == "image":
                src_clause_sub = " AND o.source = 'image'"
            elif attr_source == "oov":
                src_clause_sub = " AND o.source = 'pending_oov'"

            # Adaptive direction: small/medium group hit set drives from `pi_item_observations` covering index
            # into `idx_pi_items_profile_item_key` (with mandatory `i.item_key IS NOT NULL AND i.item_key != ''`!)
            if est_group_hits <= 2500 or len(alias_ids) > 400:
                where_sql = " AND ".join([*item_clauses, "i.item_key IS NOT NULL", "i.item_key != ''"])
                sub_sql = f"""
                    (
                        SELECT DISTINCT o.profile_id, o.item_key
                        FROM pi_attr_aliases a
                        JOIN pi_item_observations o ON o.alias_id = a.id
                        WHERE a.group_id IN ({g_ph}) AND o.profile_id = ? AND o.item_key != ''{src_clause_sub}
                    ) sub
                """
                base_params = [*target_group_ids, pid, *src_params_sub, *item_params]
                total = int(
                    conn.execute(
                        f"""
                        SELECT COUNT(*)
                        FROM {sub_sql}
                        JOIN pi_items i ON i.profile_id = sub.profile_id AND i.item_key = sub.item_key
                        WHERE {where_sql}
                        """,
                        base_params,
                    ).fetchone()[0]
                )
                if total > 0 and eff_offset < total:
                    id_rows = conn.execute(
                        f"""
                        SELECT i.id
                        FROM {sub_sql}
                        JOIN pi_items i ON i.profile_id = sub.profile_id AND i.item_key = sub.item_key
                        WHERE {where_sql}
                        ORDER BY i.updated_at DESC, i.id DESC
                        LIMIT ? OFFSET ?
                        """,
                        [*base_params, eff_limit, eff_offset],
                    ).fetchall()
                    page_ids = [str(r["id"]) for r in id_rows]
            else:
                a_ph = ",".join("?" for _ in alias_ids)
                obs_exists = (
                    f"EXISTS (SELECT 1 FROM pi_item_observations o "
                    f"WHERE o.profile_id = i.profile_id AND o.item_key = i.item_key "
                    f"AND o.attr_code = ? AND o.alias_id IN ({a_ph}){src_clause_sub})"
                )
                full_where = " AND ".join([*item_clauses, "i.item_key IS NOT NULL", "i.item_key != ''", obs_exists])
                full_params = [*item_params, target_attr_for_group, *alias_ids, *src_params_sub]
                if len(item_clauses) == 1 and not src_clause_sub:
                    total = int(
                        conn.execute(
                            f"""
                            SELECT COUNT(DISTINCT o.item_key)
                            FROM pi_attr_aliases a
                            JOIN pi_item_observations o ON o.alias_id = a.id
                            WHERE a.group_id IN ({g_ph}) AND o.profile_id = ? AND o.item_key != ''
                            """,
                            [*target_group_ids, pid],
                        ).fetchone()[0]
                    )
                else:
                    total = int(conn.execute(f"SELECT COUNT(*) FROM pi_items i WHERE {full_where}", full_params).fetchone()[0])

                if total > 0 and eff_offset < total:
                    id_rows = conn.execute(
                        f"""
                        SELECT i.id
                        FROM pi_items i
                        WHERE {full_where}
                        ORDER BY i.updated_at DESC, i.id DESC
                        LIMIT ? OFFSET ?
                        """,
                        [*full_params, eff_limit, eff_offset],
                    ).fetchall()
                    page_ids = [str(r["id"]) for r in id_rows]
        else:
            if clean_attr:
                if clean_attr == route_code:
                    item_clauses.append("(i.routed_category IS NOT NULL AND i.routed_category != '' AND i.routed_category != 'FAILED')")
                elif attr_source == "oov":
                    item_clauses.append("i.oov_evidences_json != '[]'")
                    item_clauses.append("instr(i.oov_evidences_json, ?) > 0")
                    item_params.append(f'"attrCode":"{clean_attr}"')
                elif attr_source in ("structured", "text", "derived"):
                    item_clauses.append("instr(i.attributes_json, ?) > 0")
                    item_params.append(f'"{clean_attr}":')
                    item_clauses.append("instr(i.attributes_json, ?) > 0")
                    item_params.append(f'"source":"{attr_source}"')
                else:
                    src_extra = " AND o.source = 'image'" if attr_source == "image" else ""
                    item_clauses.extend(
                        [
                            "i.item_key IS NOT NULL",
                            "i.item_key != ''",
                            f"EXISTS (SELECT 1 FROM pi_item_observations o WHERE o.profile_id = i.profile_id AND o.item_key = i.item_key AND o.attr_code = ?{src_extra})",
                        ]
                    )
                    item_params.append(clean_attr)

            where_sql = " AND ".join(item_clauses)
            total = int(conn.execute(f"SELECT COUNT(*) FROM pi_items i WHERE {where_sql}", item_params).fetchone()[0])
            if total > 0 and eff_offset < total:
                id_rows = conn.execute(
                    f"""
                    SELECT i.id
                    FROM pi_items i
                    WHERE {where_sql}
                    ORDER BY i.updated_at DESC, i.id DESC
                    LIMIT ? OFFSET ?
                    """,
                    [*item_params, eff_limit, eff_offset],
                ).fetchall()
                page_ids = [str(r["id"]) for r in id_rows]

        if not page_ids:
            return {"items": [], "total": total, "limit": eff_limit, "offset": eff_offset}

        id_ph = ",".join("?" for _ in page_ids)
        hydrated_rows = conn.execute(f"SELECT * FROM pi_items WHERE id IN ({id_ph})", page_ids).fetchall()
        row_by_id = {str(r["id"]): r for r in hydrated_rows}
        items = [
            _summarize_item_row(row_by_id[iid], label_by_code=catalog["labelByCode"])
            for iid in page_ids
            if iid in row_by_id
        ]
        return {
            "items": items,
            "total": total,
            "limit": eff_limit,
            "offset": eff_offset,
        }


def _find_highlight_ranges(field_text: str, span: str) -> list[list[int]]:
    if not field_text or not span:
        return []
    ranges: list[list[int]] = []
    idx = field_text.find(span)
    if idx >= 0:
        return [[idx, idx + len(span)]]
    low_f = field_text.lower()
    low_s = span.lower()
    idx = low_f.find(low_s)
    if idx >= 0:
        return [[idx, idx + len(span)]]
    return ranges


def get_parsed_item_detail(
    store: ProductIntelStore,
    *,
    item_id: str,
) -> dict[str, Any]:
    """Build full single-item workbench payload with visual bboxes, rewrites, and 4-node decision paths."""
    clean_id = (item_id or "").strip()
    if not clean_id:
        raise KeyError("Missing item_id")

    with store._borrow_readonly_conn() as conn:
        row = conn.execute("SELECT * FROM pi_items WHERE id = ?", (clean_id,)).fetchone()
        if row is None:
            row = conn.execute("SELECT * FROM pi_items WHERE item_key = ? ORDER BY updated_at DESC LIMIT 1", (clean_id,)).fetchone()
        if row is None:
            raise KeyError(f"Item not found: {clean_id}")

        pid = str(row["profile_id"])
        catalog = _load_profile_attr_catalog_conn(conn, pid)
        label_by_code = catalog["labelByCode"]
        brand_names = _load_brand_concept_names_conn(conn, pid)

        images = [str(u).strip() for u in _json_loads(row["input_images_json"], []) if str(u or "").strip()]
        bound_raw = _json_loads(row["bound_fields_json"], {})
        bound: dict[str, str] = (
            {str(k): _stringify_val(v) for k, v in bound_raw.items() if _stringify_val(v)}
            if isinstance(bound_raw, Mapping)
            else {}
        )
        attrs = _json_loads(row["attributes_json"], {})
        if not isinstance(attrs, Mapping):
            attrs = {}
        groups = _json_loads(row["groups_json"], {})
        if not isinstance(groups, Mapping):
            groups = {}
        oovs = _json_loads(row["oov_evidences_json"], [])
        if not isinstance(oovs, list):
            oovs = []
        trace = _json_loads(row["trace_json"], {})
        if not isinstance(trace, Mapping):
            trace = {}

        input_text = str(row["input_text"] or "")
        title = _extract_title(bound, input_text, row["source_record_id"], row["item_key"])
        routed_cat = str(row["routed_category"] or trace.get("category") or "").strip() or None
        canon_brand_cid = str(row["canonical_brand"] or "").strip() or None
        canon_brand_name = brand_names.get(canon_brand_cid, canon_brand_cid) if canon_brand_cid else None

        calls_raw = trace.get("calls") if isinstance(trace.get("calls"), Mapping) else {}
        calls = {
            "calls9bText": int(calls_raw.get("calls9bText") or 0),
            "calls9bVisual": int(calls_raw.get("calls9bVisual") or 0),
            "calls4b": int(calls_raw.get("calls4b") or 0),
            "calls4bText": int(calls_raw.get("calls4bText") or 0),
            "calls4bImage": int(calls_raw.get("calls4bImage") or 0),
        }

        route_trace = trace.get("route") if isinstance(trace.get("route"), Mapping) else {}
        route_method = str(trace.get("routeMethod") or route_trace.get("method") or "") or None
        route_reason = str(route_trace.get("reason") or "") or None

        extract_trace = trace.get("extract") if isinstance(trace.get("extract"), Mapping) else {}
        struct_locked_set = set(extract_trace.get("structuredLocked") or [])
        struct_cand_set = set(extract_trace.get("structuredCandidates") or [])
        m2_filled_set = set(trace.get("m2RuleFilledAttrs") or [])

        vis_obj = trace.get("visual") if isinstance(trace.get("visual"), Mapping) else {}
        vis_slots_map = vis_obj.get("slots") if isinstance(vis_obj.get("slots"), Mapping) else {}
        vis_img_obj = vis_obj.get("image") if isinstance(vis_obj.get("image"), Mapping) else {}
        vis_img_index = int(vis_img_obj.get("index") or 0)

        oov_by_attr: dict[str, list[dict[str, Any]]] = {}
        for ev in oovs:
            if isinstance(ev, Mapping) and ev.get("attrCode"):
                oov_by_attr.setdefault(str(ev["attrCode"]), []).append(dict(ev))

        eff_attr_defs = _effective_attrs_for_category(catalog, routed_cat if routed_cat != "FAILED" else None)
        def_by_code = {str(a["code"]): a for a in eff_attr_defs}
        route_code = str((catalog.get("rootRouteAttr") or {}).get("code") or "category")

        # Include any extra keys persisted in `attributes` or `groups` not in current profile defs
        ordered_attr_codes = [str(a["code"]) for a in eff_attr_defs]
        for extra_c in (*attrs.keys(), *groups.keys(), *oov_by_attr.keys()):
            sc = str(extra_c)
            if sc and sc not in def_by_code and sc not in ordered_attr_codes:
                ordered_attr_codes.append(sc)

        # Build Visual Canvas overlay slots (single-product visual overlay!)
        visual_canvas_slots: list[dict[str, Any]] = []
        seen_vis_codes: set[str] = set()
        for scode in ordered_attr_codes:
            if scode == route_code:
                continue
            adef = def_by_code.get(scode) or {}
            sinfo = vis_slots_map.get(scode) if isinstance(vis_slots_map.get(scode), Mapping) else None
            icfg = adef.get("imageConfig") if isinstance(adef.get("imageConfig"), Mapping) else {}
            is_vis_policy = str(adef.get("imagePolicy") or "never") == "on_missing"
            if sinfo is None and not is_vis_policy:
                continue
            seen_vis_codes.add(scode)

            part_code = str((sinfo or {}).get("part") or icfg.get("part") or "")
            part_label = VISUAL_PART_LABELS.get(part_code, part_code or "主体")
            ans = (sinfo or {}).get("answer") if isinstance((sinfo or {}).get("answer"), Mapping) else {}
            raw_bbox = ans.get("bbox")
            bbox = (
                [int(raw_bbox[0]), int(raw_bbox[1]), int(raw_bbox[2]), int(raw_bbox[3])]
                if isinstance(raw_bbox, list) and len(raw_bbox) == 4
                else None
            )
            slot_val = attrs.get(scode) if isinstance(attrs.get(scode), Mapping) else {}
            g_entries = _flatten_group_entries(groups.get(scode))
            active_g = [g for g in g_entries if not g.get("isPendingOov") and g.get("status") != "pending"]
            final_val = (
                "、".join(dict.fromkeys(str(g.get("canonicalName") or "") for g in active_g if g.get("canonicalName")))
                or _stringify_val(slot_val.get("value"))
                or None
            )
            final_src = str(slot_val.get("source") or "none")

            if sinfo is not None:
                eligible = bool(sinfo.get("eligible"))
                accepted = bool(sinfo.get("accepted"))
                applied = bool(sinfo.get("applied"))
                v_reason = str(sinfo.get("visualReason") or sinfo.get("projectionReason") or sinfo.get("reason") or "")
                cand_val = _stringify_val(sinfo.get("supportedValue") or sinfo.get("candidate")) or None
                if not cand_val and ans:
                    vfield = str(icfg.get("valueField") or "")
                    if vfield and ans.get(vfield) is not None:
                        cand_val = str(ans.get(vfield))
                if applied or (accepted and final_src == "image"):
                    outcome = "adopted"
                elif not eligible and final_val:
                    outcome = "text_satisfied"
                else:
                    outcome = "abstained"
                visual_canvas_slots.append(
                    {
                        "attrCode": scode,
                        "attrLabel": label_by_code.get(scode, scode),
                        "part": part_code,
                        "partLabel": part_label,
                        "outcome": outcome,
                        "bbox": bbox,
                        "visible": ans.get("visible") if "visible" in ans else None,
                        "confused": ans.get("confused") if "confused" in ans else None,
                        "risk": str(ans.get("risk") or "") or None,
                        "observation": str(ans.get("observation") or "") or None,
                        "candidateValue": cand_val,
                        "finalValue": final_val,
                        "finalSource": final_src,
                        "reasonCode": v_reason or None,
                        "reasonLabel": VISUAL_REASON_LABELS.get(v_reason, v_reason or ("采用图像判读" if outcome == "adopted" else "看图弃权")),
                    }
                )
            elif is_vis_policy:
                visual_canvas_slots.append(
                    {
                        "attrCode": scode,
                        "attrLabel": label_by_code.get(scode, scode),
                        "part": part_code,
                        "partLabel": part_label,
                        "outcome": "text_satisfied" if final_val else "not_invoked",
                        "bbox": None,
                        "visible": None,
                        "confused": None,
                        "risk": None,
                        "observation": None,
                        "candidateValue": None,
                        "finalValue": final_val,
                        "finalSource": final_src,
                        "reasonCode": "text_satisfied" if final_val else "not_invoked",
                        "reasonLabel": "文本已有值无需看图" if final_val else "未触发看图",
                    }
                )

        # Also catch any extra visual slots in `vis_slots_map` not in `ordered_attr_codes`
        for scode, sinfo in vis_slots_map.items():
            if scode in seen_vis_codes or not isinstance(sinfo, Mapping):
                continue
            part_code = str(sinfo.get("part") or "")
            ans = sinfo.get("answer") if isinstance(sinfo.get("answer"), Mapping) else {}
            raw_bbox = ans.get("bbox")
            bbox = (
                [int(raw_bbox[0]), int(raw_bbox[1]), int(raw_bbox[2]), int(raw_bbox[3])]
                if isinstance(raw_bbox, list) and len(raw_bbox) == 4
                else None
            )
            v_reason = str(sinfo.get("visualReason") or sinfo.get("reason") or "")
            applied = bool(sinfo.get("applied") or sinfo.get("accepted"))
            visual_canvas_slots.append(
                {
                    "attrCode": str(scode),
                    "attrLabel": label_by_code.get(str(scode), str(scode)),
                    "part": part_code,
                    "partLabel": VISUAL_PART_LABELS.get(part_code, part_code or "主体"),
                    "outcome": "adopted" if applied else "abstained",
                    "bbox": bbox,
                    "visible": ans.get("visible") if "visible" in ans else None,
                    "confused": ans.get("confused") if "confused" in ans else None,
                    "risk": str(ans.get("risk") or "") or None,
                    "observation": str(ans.get("observation") or "") or None,
                    "candidateValue": _stringify_val(sinfo.get("supportedValue") or sinfo.get("candidate")) or None,
                    "finalValue": _stringify_val(sinfo.get("supportedValue")) if applied else None,
                    "finalSource": "image" if applied else "none",
                    "reasonCode": v_reason or None,
                    "reasonLabel": VISUAL_REASON_LABELS.get(v_reason, v_reason or "看图判定"),
                }
            )

        vis_box_by_code = {s["attrCode"]: s["bbox"] for s in visual_canvas_slots if s.get("bbox")}

        # Build full Attribute Matrix + 4-Node Decision Paths
        attribute_matrix: list[dict[str, Any]] = []
        extracted_total = 0
        rewritten_total = 0
        active_group_total = 0

        for code in ordered_attr_codes:
            adef = def_by_code.get(code) or {
                "code": code,
                "label": label_by_code.get(code, code),
                "valueType": "text",
                "isBranchOwn": True,
                "sourceFieldHints": [],
                "scopeAttrCodes": [],
                "parseConfig": {},
                "groupingConfig": {},
                "imagePolicy": "never",
                "imageConfig": {},
            }
            mech = _classify_attr_mechanism(adef)
            pcfg = adef.get("parseConfig") or {}
            hints = [str(h) for h in (adef.get("sourceFieldHints") or []) if str(h)]

            if code == route_code:
                # Special clean path for primary category routing anchor
                cat_ok = bool(routed_cat and routed_cat != "FAILED")
                matched_hint = next((h for h in hints if bound.get(h)), "")
                r_method_label = (
                    "4B 看图路由"
                    if route_method == "4b_image"
                    else "4B 文本路由"
                    if route_method == "4b_text"
                    else "CPU 规则直判"
                    if route_method == "cpu"
                    else "路由分流"
                )
                r_reason_label = ROUTE_REASON_LABELS.get(route_reason or "", route_reason or r_method_label)
                raw_src_cat = bound.get(matched_hint, "") if matched_hint else ""
                is_rw = bool(cat_ok and raw_src_cat and raw_src_cat != routed_cat)
                if cat_ok:
                    extracted_total += 1
                    if is_rw:
                        rewritten_total += 1
                attribute_matrix.append(
                    {
                        "code": code,
                        "label": str(adef.get("label") or "品类"),
                        "valueType": str(adef.get("valueType") or "enum"),
                        "mechanism": "route",
                        "isRoute": True,
                        "isBranchOwn": False,
                        "finalStatus": "ok" if cat_ok else ("failed" if routed_cat == "FAILED" else "missing"),
                        "source": "route" if cat_ok else "none",
                        "sourceLabel": "看图路由" if route_method == "4b_image" else "一级路由",
                        "rawValue": raw_src_cat or None,
                        "extractedValue": routed_cat if cat_ok else None,
                        "canonicalValue": routed_cat if cat_ok else None,
                        "displayValue": routed_cat if cat_ok else "",
                        "isRewritten": is_rw,
                        "groups": [],
                        "oovEvidences": [],
                        "visualBox": None,
                        "decisionPath": {
                            "sourceNode": {
                                "configuredHints": hints,
                                "matchedField": matched_hint or None,
                                "fieldRawText": raw_src_cat or None,
                                "span": raw_src_cat or None,
                                "highlightRanges": [[0, len(raw_src_cat)]] if raw_src_cat else [],
                                "usedImageIndex": 0 if route_method == "4b_image" else None,
                                "bbox": None,
                            },
                            "extractNode": {
                                "mode": f"route_{route_method or 'cpu'}",
                                "title": r_method_label,
                                "status": "ok" if cat_ok else "error",
                                "summary": r_reason_label,
                                "details": [
                                    *([{"key": "源表线索", "value": raw_src_cat}] if raw_src_cat else [{"key": "源表线索", "value": "无分类列"}]),
                                    {"key": "4B 调用", "value": f"{calls['calls4b']} 次"},
                                ],
                            },
                            "parseNode": {
                                "title": "分支定位",
                                "status": "ok" if cat_ok else "muted",
                                "rawInput": raw_src_cat or None,
                                "parsedOutput": routed_cat if cat_ok else None,
                                "unitInfo": None,
                                "abstainReason": None,
                                "abstainLabel": None,
                            },
                            "projectionNode": {
                                "outcome": "route_branch" if cat_ok else "empty",
                                "title": f"进入「{routed_cat}」分支" if cat_ok else "未命中分支",
                                "status": "ok" if cat_ok else "muted",
                                "scopeLabel": "全局路由",
                                "ruleKindLabel": "一级路由树分支",
                                "rawSurface": raw_src_cat or None,
                                "canonicalName": routed_cat if cat_ok else None,
                                "conceptId": None,
                                "groupCode": None,
                                "isRewritten": is_rw,
                                "forkReason": None,
                            },
                        },
                    }
                )
                continue

            slot = attrs.get(code) if isinstance(attrs.get(code), Mapping) else {}
            slot_status = str(slot.get("status") or "missing").lower()
            g_entries = _flatten_group_entries(groups.get(code))
            active_g = [g for g in g_entries if not g.get("isPendingOov") and g.get("status") != "pending"]
            pending_g = [g for g in g_entries if g.get("isPendingOov") or g.get("status") == "pending"]
            attr_oovs = oov_by_attr.get(code, [])
            vis_slot_trace = vis_slots_map.get(code) if isinstance(vis_slots_map.get(code), Mapping) else None

            src = str(slot.get("source") or "none")
            if code in m2_filled_set or slot.get("m2RuleFilled"):
                src = "m2_rule"
            elif slot_status != "ok" and (pending_g or attr_oovs):
                src = "oov"

            src_label_map = {
                "structured": "源列直读",
                "text": "文本抽取",
                "image": "看图补全",
                "derived": "属性派生",
                "m2_rule": "规则回填",
                "oov": "待审原词",
                "none": "未提取",
            }
            src_label = src_label_map.get(src, src)

            raw_val_str = _stringify_val(slot.get("rawValue") if slot.get("rawValue") is not None else slot.get("span"))
            ext_val_str = _stringify_val(slot.get("value"))
            canon_val_str = "、".join(
                dict.fromkeys(str(g.get("canonicalName") or "").strip() for g in active_g if g.get("canonicalName"))
            )
            oov_val_str = "、".join(
                dict.fromkeys(
                    str(g.get("canonicalName") or g.get("rawAlias") or "").strip()
                    for g in pending_g
                    if (g.get("canonicalName") or g.get("rawAlias"))
                )
            ) or "、".join(
                dict.fromkeys(str(ev.get("rawValue") or ev.get("span") or "").strip() for ev in attr_oovs if (ev.get("rawValue") or ev.get("span")))
            )

            eff_final_val = canon_val_str or ext_val_str
            eff_raw_for_cmp = raw_val_str or ext_val_str
            is_rw = bool(slot_status == "ok" and eff_final_val and _is_meaningful_rewrite(eff_raw_for_cmp, eff_final_val))

            if slot_status == "ok" and eff_final_val:
                final_status = "ok"
                extracted_total += 1
                if is_rw:
                    rewritten_total += 1
            elif pending_g or attr_oovs:
                final_status = "pending_oov"
            elif slot_status == "unverifiable":
                final_status = "unverifiable"
            else:
                final_status = "missing"

            active_group_total += len(active_g)

            # Enrich group entries with scopeLabel
            enriched_groups: list[dict[str, Any]] = []
            for g in g_entries:
                sk = str(g.get("scopeKey") or "")
                rk = str(g.get("ruleKind") or ("pending_oov" if g.get("isPendingOov") else "official"))
                enriched_groups.append(
                    {
                        "groupId": g.get("groupId"),
                        "groupCode": g.get("groupCode"),
                        "canonicalName": g.get("canonicalName"),
                        "status": g.get("status") or ("pending" if g.get("isPendingOov") else "active"),
                        "isPendingOov": bool(g.get("isPendingOov") or g.get("status") == "pending"),
                        "targetConceptId": g.get("targetConceptId"),
                        "scopeKey": sk,
                        "scopeLabel": _format_scope_display(sk, brand_names, label_by_code),
                        "rawAlias": g.get("rawAlias"),
                        "ruleKind": rk,
                        "ruleKindLabel": RULE_KIND_LABELS.get(rk, rk),
                        "ruleId": g.get("ruleId"),
                    }
                )

            # Node 1: Source Field & Span / BBox Locator
            matched_field = str(slot.get("sourceField") or "")
            span_str = str(slot.get("span") or "")
            if not matched_field and attr_oovs:
                matched_field = str(attr_oovs[0].get("sourceField") or "")
                span_str = str(attr_oovs[0].get("span") or attr_oovs[0].get("rawValue") or "")

            field_raw_text = ""
            if matched_field:
                if matched_field in bound:
                    field_raw_text = bound[matched_field]
                elif "+" in matched_field:
                    parts_f = [f"{fk}: {bound[fk]}" for fk in matched_field.split("+") if fk in bound]
                    field_raw_text = " | ".join(parts_f)
                elif matched_field == "text":
                    field_raw_text = input_text
            if not field_raw_text and hints:
                first_populated = next((h for h in hints if h in bound), "")
                if first_populated and not matched_field:
                    field_raw_text = bound[first_populated]

            hl_ranges = _find_highlight_ranges(field_raw_text, span_str or raw_val_str)
            vbox = vis_box_by_code.get(code)

            # Node 2: Extraction & Gate Decision
            ext_details: list[dict[str, str]] = []
            derive_from = str(pcfg.get("deriveFromAttr") or "").strip()
            if src == "structured" or (src == "oov" and attr_oovs and attr_oovs[0].get("source") == "structured"):
                is_locked = code in struct_locked_set or str(pcfg.get("structuredMode") or "lock") == "lock"
                ext_mode = "structured_locked" if is_locked else "structured_refinable"
                ext_title = "源列锁定直读" if is_locked else "源列直读可细化"
                ext_node_status = "ok"
                ext_summary = f"读取源字段 {matched_field}" if matched_field else "读取结构化字段"
            elif src == "image":
                ext_mode = "llm_9b_visual"
                ext_title = "9B 联合看图采纳"
                ext_node_status = "ok"
                ans_v = (vis_slot_trace or {}).get("answer") if isinstance((vis_slot_trace or {}).get("answer"), Mapping) else {}
                obs_cue = str(ans_v.get("observation") or "")
                ext_summary = obs_cue or "图像部位清晰且命中观测规则"
                if ans_v.get("part"):
                    ext_details.append({"key": "判读部位", "value": VISUAL_PART_LABELS.get(str(ans_v["part"]), str(ans_v["part"]))})
                if ans_v.get("risk"):
                    ext_details.append({"key": "风险检测", "value": str(ans_v["risk"])})
                if bbox_v := vbox:
                    ext_details.append({"key": "定位框", "value": f"[{bbox_v[0]}, {bbox_v[1]}, {bbox_v[2]}, {bbox_v[3]}]"})
            elif src == "derived" or (derive_from and final_status == "ok"):
                ext_mode = "derived"
                ext_title = "属性规则派生"
                ext_node_status = "ok"
                ext_summary = f"派生自 {label_by_code.get(derive_from, derive_from)} ({derive_from})"
            elif src == "m2_rule":
                ext_mode = "m2_rule_scan"
                ext_title = "已发布规则回填"
                ext_node_status = "ok"
                ext_summary = f"命中规则 {slot.get('m2RuleId') or 'approved_rule'}"
            elif src == "text" or (src == "oov" and attr_oovs):
                ext_mode = "llm_9b_text"
                ext_title = "9B 文本抽取"
                ext_node_status = "ok"
                ext_summary = f"从 {matched_field or '描述文本'} 提取原文片段"
            else:
                if vis_slot_trace is not None and vis_slot_trace.get("eligible"):
                    v_r = str(vis_slot_trace.get("visualReason") or vis_slot_trace.get("reason") or "")
                    ans_v = vis_slot_trace.get("answer") if isinstance(vis_slot_trace.get("answer"), Mapping) else {}
                    ext_mode = "llm_9b_visual_abstained"
                    ext_title = "看图门控弃权"
                    ext_node_status = "warn"
                    ext_summary = VISUAL_REASON_LABELS.get(v_r, v_r or "视觉证据不足显式弃权")
                    if ans_v.get("observation"):
                        ext_details.append({"key": "观测结论", "value": str(ans_v["observation"])})
                    if ans_v.get("risk"):
                        ext_details.append({"key": "风险标记", "value": str(ans_v["risk"])})
                elif pcfg.get("textOnly"):
                    ext_mode = "missing_text_only"
                    ext_title = "文本无依据留空"
                    ext_node_status = "muted"
                    ext_summary = "文本专取槽位，严禁看图猜测"
                else:
                    ext_mode = "missing"
                    ext_title = "原文无明确依据"
                    ext_node_status = "muted"
                    ext_summary = "源表与描述文本均未提供有效值"

            # Node 3: Parse & Unit Normalization
            pv = slot.get("parsedValue")
            unit_info: str | None = None
            if isinstance(pv, Mapping) and "axes" in pv and "unit" in pv:
                axes_str = " × ".join(str(a) for a in (pv.get("axes") or []))
                unit_info = f"轴值 {axes_str} · 单位 {pv.get('unit')}"
            elif pcfg.get("targetUnit") and ext_val_str:
                unit_info = f"目标单位 {pcfg['targetUnit']}"

            abstain_code = str(slot.get("abstainReason") or (attr_oovs[0].get("missReason") if attr_oovs else "") or "") or None
            abstain_label = ABSTAIN_REASON_LABELS.get(abstain_code or "", abstain_code) if abstain_code else None
            if final_status == "unverifiable" and not abstain_label:
                abstain_label = "多源冲突标记不可核实"

            parse_status = (
                "ok"
                if final_status == "ok"
                else "warn"
                if (final_status in ("pending_oov", "unverifiable") or abstain_code)
                else "muted"
            )

            # Node 4: M2 Vocabulary Projection & Standard Rewrite
            if active_g:
                g0 = enriched_groups[0]
                rk = str(g0.get("ruleKind") or "official")
                proj_outcome = (
                    "open_normalized"
                    if mech in ("measure", "code") or rk == "open"
                    else "approved_rule"
                    if rk in ("synonym", "nickname") or src == "m2_rule"
                    else "active_concept"
                )
                proj_title = "标准名转写完成" if is_rw else "命中标准属性组"
                proj_status = "ok"
                proj_scope = g0["scopeLabel"]
                proj_rule_label = (
                    "开放编码精确归一"
                    if mech == "code"
                    else "硬参数确定性归一"
                    if mech == "measure"
                    else g0["ruleKindLabel"]
                )
                proj_canon = canon_val_str
                proj_cid = str(g0.get("targetConceptId") or "") or None
                proj_gcode = str(g0.get("groupCode") or "") or None
                fork_reason = None
            elif pending_g or attr_oovs:
                proj_outcome = "pending_oov"
                proj_title = "分叉进入待审池"
                proj_status = "warn"
                scope_codes = [str(s) for s in (adef.get("scopeAttrCodes") or []) if str(s)]
                proj_scope = (
                    f"品牌: {canon_brand_name}"
                    if ("brand" in scope_codes and canon_brand_name)
                    else ("待定品牌作用域" if "brand" in scope_codes else "全局")
                )
                proj_rule_label = "词典未命中 → 待审核"
                proj_canon = None
                proj_cid = None
                proj_gcode = str(pending_g[0].get("groupCode") or "") if pending_g else None
                fork_reason = abstain_label or "公共词典与当前生效发布快照均未收录该词，保留原文证据等待审核"
            elif final_status == "ok" and ext_val_str:
                proj_outcome = "not_grouped"
                proj_title = "直接输出解析值"
                proj_status = "ok"
                proj_scope = "不归组"
                proj_rule_label = "硬参数直出"
                proj_canon = ext_val_str
                proj_cid = None
                proj_gcode = None
                fork_reason = None
            else:
                proj_outcome = "empty"
                proj_title = "无归组输出"
                proj_status = "muted"
                proj_scope = "全局" if not adef.get("scopeAttrCodes") else f"按{'+'.join(label_by_code.get(s, s) for s in adef['scopeAttrCodes'])}"
                proj_rule_label = "未触发投影"
                proj_canon = None
                proj_cid = None
                proj_gcode = None
                fork_reason = abstain_label

            attribute_matrix.append(
                {
                    "code": code,
                    "label": str(adef.get("label") or label_by_code.get(code, code)),
                    "valueType": str(adef.get("valueType") or "text"),
                    "mechanism": mech,
                    "isRoute": False,
                    "isBranchOwn": bool(adef.get("isBranchOwn", True)),
                    "finalStatus": final_status,
                    "source": src,
                    "sourceLabel": src_label,
                    "rawValue": (raw_val_str or oov_val_str) or None,
                    "extractedValue": ext_val_str or None,
                    "canonicalValue": canon_val_str or (ext_val_str if final_status == "ok" else None),
                    "displayValue": eff_final_val or oov_val_str or "",
                    "isRewritten": is_rw,
                    "groups": enriched_groups,
                    "oovEvidences": attr_oovs,
                    "visualBox": vbox,
                    "decisionPath": {
                        "sourceNode": {
                            "configuredHints": hints,
                            "matchedField": matched_field or None,
                            "fieldRawText": field_raw_text or None,
                            "span": (span_str or raw_val_str or oov_val_str) or None,
                            "highlightRanges": hl_ranges,
                            "usedImageIndex": vis_img_index if (src == "image" or vbox) else None,
                            "bbox": vbox,
                        },
                        "extractNode": {
                            "mode": ext_mode,
                            "title": ext_title,
                            "status": ext_node_status,
                            "summary": ext_summary,
                            "details": ext_details,
                        },
                        "parseNode": {
                            "title": "单位与格式归一" if mech in ("measure", "code") else "文本清洗校验",
                            "status": parse_status,
                            "rawInput": (raw_val_str or oov_val_str) or None,
                            "parsedOutput": ext_val_str or None,
                            "unitInfo": unit_info,
                            "abstainReason": abstain_code,
                            "abstainLabel": abstain_label,
                        },
                        "projectionNode": {
                            "outcome": proj_outcome,
                            "title": proj_title,
                            "status": proj_status,
                            "scopeLabel": proj_scope,
                            "ruleKindLabel": proj_rule_label,
                            "rawSurface": (raw_val_str or oov_val_str) or None,
                            "canonicalName": proj_canon,
                            "conceptId": proj_cid,
                            "groupCode": proj_gcode,
                            "isRewritten": is_rw,
                            "forkReason": fork_reason,
                        },
                    },
                }
            )

        # Build 5-stage horizontal Pipeline Strip
        item_failed = str(row["status"] or "") == "failed"
        failed_step = str(trace.get("failedStep") or "")
        vis_adopted_cnt = sum(1 for s in visual_canvas_slots if s["outcome"] == "adopted")
        vis_abstained_cnt = sum(1 for s in visual_canvas_slots if s["outcome"] == "abstained")
        vis_attempted = bool(row["image_triggered"]) or calls["calls9bVisual"] > 0 or bool(vis_slots_map)

        pipeline_stages = [
            {
                "id": "source_input",
                "label": "源表输入",
                "status": "ok",
                "badge": str(row["source_dataset"] or "手动输入"),
                "metric": f"{len(bound)} 字段 · {len(images)} 图",
                "detail": str(row["source_record_id"] or row["item_key"] or ""),
            },
            {
                "id": "route",
                "label": "品类路由",
                "status": "error" if (item_failed and failed_step in ("route", "")) and routed_cat == "FAILED" else ("ok" if routed_cat else "muted"),
                "badge": routed_cat or "未分类",
                "metric": f"4B × {calls['calls4b']}" if calls["calls4b"] > 0 else "CPU 0 调用",
                "detail": ROUTE_REASON_LABELS.get(route_reason or "", route_reason or (route_method or "确定性路由")),
            },
            {
                "id": "text_extract",
                "label": "文本抽取",
                "status": "error" if (item_failed and failed_step == "text_extract") else ("ok" if not item_failed else "muted"),
                "badge": f"9B × {calls['calls9bText']}" if calls["calls9bText"] > 0 else "源列直读 0 调用",
                "metric": f"锁定 {len(struct_locked_set)} · 有效 {extracted_total}",
                "detail": str(trace.get("errorType") or "结构化优先 + 证据片段核验"),
            },
            {
                "id": "visual_completion",
                "label": "视觉补全",
                "status": (
                    "error"
                    if (item_failed and failed_step == "visual_completion")
                    else "ok"
                    if vis_adopted_cnt > 0
                    else "warn"
                    if (vis_attempted and vis_abstained_cnt > 0)
                    else "muted"
                ),
                "badge": (
                    f"采纳 {vis_adopted_cnt} 槽"
                    if vis_adopted_cnt > 0
                    else f"弃权 {vis_abstained_cnt} 槽"
                    if (vis_attempted and vis_abstained_cnt > 0)
                    else "无需看图"
                ),
                "metric": f"9B 看图 × {calls['calls9bVisual']}",
                "detail": (
                    f"原图 {vis_img_obj['originalSize'][0]}×{vis_img_obj['originalSize'][1]} → 送模 {vis_img_obj['processedSize'][0]}×{vis_img_obj['processedSize'][1]}"
                    if isinstance(vis_img_obj.get("originalSize"), list) and isinstance(vis_img_obj.get("processedSize"), list)
                    else ("全部视觉槽已由文本满足或未配置看图" if not vis_attempted else f"主体判定: {vis_obj.get('subject') or 'unique'}")
                ),
            },
            {
                "id": "m2_projection",
                "label": "标准转写",
                "status": "warn" if oov_by_attr else ("ok" if not item_failed else "muted"),
                "badge": f"转写 {rewritten_total} · 待审 {len(oov_by_attr)}",
                "metric": f"{active_group_total} 标准组",
                "detail": str(row["last_success_release_id"] or trace.get("m2ReleaseId") or "基线词表投影"),
            },
        ]

        return {
            "id": str(row["id"]),
            "profileId": pid,
            "profileVersion": int(row["profile_version"] or 1),
            "itemKey": row["item_key"],
            "sourceDataset": row["source_dataset"],
            "sourceRecordId": row["source_record_id"],
            "sourceRevision": row["source_revision"],
            "title": title,
            "images": images,
            "inputText": input_text,
            "boundFields": bound,
            "routedCategory": routed_cat,
            "routeMethod": route_method,
            "canonicalBrand": canon_brand_cid,
            "canonicalBrandName": canon_brand_name,
            "status": str(row["status"] or "completed"),
            "errorMessage": row["error_message"],
            "lastAttemptStatus": row["last_attempt_status"],
            "lastAttemptError": row["last_attempt_error"],
            "lastAttemptAt": row["last_attempt_at"],
            "imageTriggered": bool(row["image_triggered"]),
            "calls": calls,
            "m2ReleaseId": row["last_success_release_id"] or trace.get("m2ReleaseId"),
            "m2ReleaseDigest": trace.get("m2ReleaseDigest"),
            "pipelineStages": pipeline_stages,
            "visualCanvas": {
                "hasVisualEvaluation": bool(vis_slots_map) or route_method == "4b_image",
                "attempted": vis_attempted,
                "imageIndex": vis_img_index if vis_img_index < len(images) else 0,
                "imageUrl": images[vis_img_index] if (images and vis_img_index < len(images)) else (images[0] if images else None),
                "subject": str(vis_obj.get("subject") or "") or None,
                "stage": str(vis_obj.get("stage") or "") or None,
                "originalSize": vis_img_obj.get("originalSize") if isinstance(vis_img_obj.get("originalSize"), list) else None,
                "processedSize": vis_img_obj.get("processedSize") if isinstance(vis_img_obj.get("processedSize"), list) else None,
                "sharpness": vis_img_obj.get("sharpness") if isinstance(vis_img_obj.get("sharpness"), (int, float)) else None,
                "latencyMs": trace.get("visualLatencyMs") if isinstance(trace.get("visualLatencyMs"), (int, float)) else None,
                "slots": visual_canvas_slots,
            },
            "attributeMatrix": attribute_matrix,
            "stats": {
                "extractedCount": extracted_total,
                "rewrittenCount": rewritten_total,
                "activeGroupCount": active_group_total,
                "oovAttrCount": len(oov_by_attr),
                "visualAdoptedCount": vis_adopted_cnt,
                "visualAbstainedCount": vis_abstained_cnt,
            },
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }
