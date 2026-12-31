"""v5 Entity-First Standard Product Catalog & Dynamic Multi-Source Attribute Store.

Tables (all idempotently created inside ProductIntelStore's SQLite DB):
  - pi_v5_source_records: raw source items + Step 1 skeleton + Step 2 model recovery + entity FK
  - pi_v5_entities: visually grouped Standard Products under (category, brand, model_code)
  - pi_v5_entity_attr_values: multi-value, multi-source provenance rows per (entity, attr_name, value)
  - pi_v5_attr_registry: per-category dynamic attribute name registry & alias merge table
"""

from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
import json
import re
import sqlite3
from typing import TYPE_CHECKING, Any, Iterable, Mapping
import unicodedata
import uuid

if TYPE_CHECKING:
    from product_intel.store import ProductIntelStore

PENDING_MODEL_CODE = "待定型号"
PENDING_NORM_MODEL = "__PENDING__"

# Authority ranking for automatic recommendation when vision cannot measure an attribute
SOURCE_AUTHORITY: dict[str, int] = {
    "human": 100,
    "official_web": 85,   # A
    "auth_web": 75,       # B
    "vision": 70,         # V (independent vision referee)
    "source_multi": 62,   # >=2 source datasets/records agree
    "derived_web": 52,    # C
    "source_db": 45,      # S single source record
}

# Built-in lightweight Chinese attribute-name synonym seeds (merged automatically on ingest)
SEED_ATTR_NAME_ALIASES: dict[str, str] = {
    "表壳直径": "表径",
    "直径": "表径",
    "表盘直径": "表径",
    "表壳尺寸": "表径",
    "防水深度": "防水",
    "防水性能": "防水",
    "防水等级": "防水",
    "机芯": "机芯类型",
    "上链方式": "机芯类型",
    "动力储存": "动力储备",
    "表镜材质": "表镜",
    "镜面材质": "表镜",
    "镜面": "表镜",
    "表背": "表底",
    "底盖": "表底",
    "表底盖": "表底",
    "颜色": "主颜色",
    "主色调": "主颜色",
    "适用性别": "性别",
    "人群": "性别",
    "适用人群": "性别",
    "原产地": "产地",
    "制造地": "产地",
    "生产地": "产地",
    "内部衬里": "内衬",
    "衬里材质": "内衬",
    "里料": "内衬",
    "闭合方式": "开合方式",
    "外部面料": "外部材质",
    "鞋面": "鞋面材质",
    "鞋底材质": "外底材质",
    "鞋底": "外底材质",
    "跟高": "鞋跟高度",
    "主材质": "主体材质",
    "贵金属材质": "主体材质",
    "金属材质": "主体材质",
    "五金件颜色": "五金颜色",
    "五金": "五金颜色",
    "链条长度": "链长",
    "材质": "主面料",
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _jdump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


def _jload(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _strip_accents(text: str) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFKD", text) if not unicodedata.combining(ch))


def norm_attr_name_key(name: str) -> str:
    s = _strip_accents((name or "").strip()).lower()
    s = re.sub(r"[\s\-_/·・•（）()【】\[\]:：,，.。]", "", s)
    return s


def norm_attr_value_key(attr_name: str, value: str) -> str:
    """Normalize an attribute value solely to merge identical/formatting-equivalent values across sources.

    Preserves genuine substantive differences (e.g. 33mm vs 34mm, 蓝盘 vs 黑盘, 精钢 vs 精钢与18K玫瑰金).
    """
    s = _strip_accents((value or "").strip()).lower()
    s = re.sub(r"[\s™®©·・•,，。;；:：]", "", s)
    an = norm_attr_name_key(attr_name)
    # Standardize watch movement wording
    if an in ("机芯类型", "机芯"):
        if s in ("自动机械", "自动机械机芯", "自动上链", "自动上链机芯", "自动上链机械", "自动上链机械机芯", "automatic"):
            return "自动机械"
        if s in ("手动机械", "手动机械机芯", "手动上链", "手动上链机芯", "manual"):
            return "手动机械"
        if s in ("石英", "石英机芯", "quartz"):
            return "石英"
    # Standardize watch steel & 18ct/18k wording
    if any(k in an for k in ("材质", "表壳", "表圈", "表扣", "表冠")):
        s = s.replace("精钢", "不锈钢").replace("316l不锈钢", "不锈钢").replace("18ct", "18k")
    # Standardize numeric mm / cm spacing & trailing .0
    m_unit = re.fullmatch(r"(\d+(?:\.\d+)?)(mm|毫米|cm|厘米|m|米|atm|小时|h|颗|钻|g|克)", s)
    if m_unit:
        num = float(m_unit.group(1))
        num_str = str(int(num)) if num.is_integer() else f"{num:g}"
        unit_map = {"毫米": "mm", "厘米": "cm", "米": "m", "小时": "h", "克": "g", "钻": "颗"}
        unit = unit_map.get(m_unit.group(2), m_unit.group(2))
        return f"{num_str}{unit}"
    if an == "性别":
        if any(k in s for k in ("中性", "男女", "通用")):
            return "中性"
        if "女" in s:
            return "女"
        if "男" in s:
            return "男"
    return s


def norm_model_key(model_code: str) -> str:
    mc = (model_code or "").strip()
    if not mc or mc == PENDING_MODEL_CODE or mc == PENDING_NORM_MODEL:
        return PENDING_NORM_MODEL
    cleaned = re.sub(r"[^A-Za-z0-9]", "", mc).upper()
    return cleaned if cleaned else PENDING_NORM_MODEL


def _source_dedup_key(src: Mapping[str, Any]) -> tuple[str, str, str]:
    stype = str(src.get("type") or "source_db").strip()
    label = str(src.get("label") or "").strip().lower()
    url = str(src.get("url") or "").strip().lower()
    return (stype, label, url)


def merge_source_lists(existing: list[dict[str, Any]], incoming: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Merge provenance entries cleanly: deduplicate identical (type, label, url) and sum source_db counts."""
    by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    order: list[tuple[str, str, str]] = []

    def _add(item: Mapping[str, Any]) -> None:
        stype = str(item.get("type") or "source_db").strip()
        label = str(item.get("label") or stype).strip()
        url = str(item.get("url") or "").strip()
        grade = str(item.get("grade") or "").strip()
        cnt = int(item.get("count") or 1)
        note = str(item.get("note") or "").strip()
        key = _source_dedup_key({"type": stype, "label": label, "url": url})
        if key in by_key:
            cur = by_key[key]
            if stype == "source_db":
                cur["count"] = max(int(cur.get("count") or 1), cnt)
            if not cur.get("grade") and grade:
                cur["grade"] = grade
            if not cur.get("note") and note:
                cur["note"] = note
        else:
            entry: dict[str, Any] = {"type": stype, "label": label}
            if grade:
                entry["grade"] = grade
            if url:
                entry["url"] = url
            if cnt > 1 or stype == "source_db":
                entry["count"] = cnt
            if note:
                entry["note"] = note
            by_key[key] = entry
            order.append(key)

    for e in existing:
        if isinstance(e, Mapping):
            _add(e)
    for n in incoming:
        if isinstance(n, Mapping):
            _add(n)

    def _rank(entry: dict[str, Any]) -> int:
        t = entry.get("type", "")
        if t == "source_db" and int(entry.get("count") or 1) >= 2:
            return SOURCE_AUTHORITY["source_multi"]
        return SOURCE_AUTHORITY.get(t, 30)

    merged = [by_key[k] for k in order]
    merged.sort(key=_rank, reverse=True)
    return merged


def compute_max_authority(sources: list[dict[str, Any]]) -> tuple[int, int]:
    """Return (max_authority_score, distinct_source_count)."""
    if not sources:
        return 0, 0
    best = 0
    source_db_total = 0
    for s in sources:
        t = str(s.get("type") or "")
        if t == "source_db":
            source_db_total += int(s.get("count") or 1)
        best = max(best, SOURCE_AUTHORITY.get(t, 30))
    if source_db_total >= 2:
        best = max(best, SOURCE_AUTHORITY["source_multi"])
    return best, len(sources)


class V5CatalogStore:
    """Dedicated v5 Entity-First catalog & dynamic attribute library storage layer."""

    def __init__(self, parent: ProductIntelStore) -> None:
        self._parent = parent
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        return self._parent._connect()

    @property
    def _lock(self):
        return self._parent._lock

    def _init_schema(self) -> None:
        with self._lock, closing(self._connect()) as conn, conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS pi_v5_entities (
                    id TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL,
                    category TEXT NOT NULL,
                    brand TEXT NOT NULL,
                    norm_brand TEXT NOT NULL,
                    model_code TEXT NOT NULL,
                    norm_model TEXT NOT NULL,
                    variant_label TEXT NOT NULL DEFAULT '',
                    rep_record_id TEXT NOT NULL DEFAULT '',
                    rep_image_url TEXT NOT NULL DEFAULT '',
                    ref_images_json TEXT NOT NULL DEFAULT '[]',
                    source_record_count INTEGER NOT NULL DEFAULT 0,
                    evidence_grade TEXT NOT NULL DEFAULT 'D',
                    status TEXT NOT NULL DEFAULT 'active',
                    vision_summary TEXT NOT NULL DEFAULT '',
                    search_sources_json TEXT NOT NULL DEFAULT '[]',
                    search_note TEXT NOT NULL DEFAULT '',
                    vision_audit_note TEXT NOT NULL DEFAULT '',
                    has_multi_value_conflict INTEGER NOT NULL DEFAULT 0,
                    has_vision_alert INTEGER NOT NULL DEFAULT 0,
                    session_batch_id TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_pi_v5_ent_nav
                    ON pi_v5_entities (profile_id, category, norm_brand, norm_model);
                CREATE INDEX IF NOT EXISTS idx_pi_v5_ent_status
                    ON pi_v5_entities (profile_id, status, has_vision_alert, has_multi_value_conflict);

                CREATE TABLE IF NOT EXISTS pi_v5_source_records (
                    id TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL,
                    source_dataset TEXT NOT NULL,
                    source_record_id TEXT NOT NULL,
                    item_key TEXT NOT NULL,
                    raw_title TEXT NOT NULL DEFAULT '',
                    image_url TEXT NOT NULL DEFAULT '',
                    image_hash TEXT NOT NULL DEFAULT '',
                    bound_fields_json TEXT NOT NULL DEFAULT '{}',
                    category TEXT NOT NULL DEFAULT '',
                    brand TEXT NOT NULL DEFAULT '',
                    norm_brand TEXT NOT NULL DEFAULT '',
                    raw_model_code TEXT NOT NULL DEFAULT '',
                    resolved_model_code TEXT NOT NULL DEFAULT '',
                    norm_model TEXT NOT NULL DEFAULT '__PENDING__',
                    model_resolution_source TEXT NOT NULL DEFAULT 'pending_model',
                    model_recovery_note TEXT NOT NULL DEFAULT '',
                    candidate_models_json TEXT NOT NULL DEFAULT '[]',
                    source_clues_json TEXT NOT NULL DEFAULT '{}',
                    sku_fields_json TEXT NOT NULL DEFAULT '{}',
                    entity_id TEXT REFERENCES pi_v5_entities(id) ON DELETE SET NULL,
                    visual_group_reason TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (profile_id, source_dataset, source_record_id)
                );
                CREATE INDEX IF NOT EXISTS idx_pi_v5_src_ent
                    ON pi_v5_source_records (entity_id);
                CREATE INDEX IF NOT EXISTS idx_pi_v5_src_bucket
                    ON pi_v5_source_records (profile_id, norm_brand, norm_model);

                CREATE TABLE IF NOT EXISTS pi_v5_entity_attr_values (
                    id TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL,
                    entity_id TEXT NOT NULL REFERENCES pi_v5_entities(id) ON DELETE CASCADE,
                    attr_name TEXT NOT NULL,
                    norm_attr_name TEXT NOT NULL,
                    value TEXT NOT NULL,
                    norm_value TEXT NOT NULL,
                    sources_json TEXT NOT NULL DEFAULT '[]',
                    source_count INTEGER NOT NULL DEFAULT 1,
                    max_authority INTEGER NOT NULL DEFAULT 40,
                    is_recommended INTEGER NOT NULL DEFAULT 0,
                    recommended_by TEXT NOT NULL DEFAULT 'authority',
                    recommend_reason TEXT NOT NULL DEFAULT '',
                    is_vision_new INTEGER NOT NULL DEFAULT 0,
                    is_vision_supplement INTEGER NOT NULL DEFAULT 0,
                    is_human_locked INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (entity_id, norm_attr_name, norm_value)
                );
                CREATE INDEX IF NOT EXISTS idx_pi_v5_eav_ent
                    ON pi_v5_entity_attr_values (entity_id, norm_attr_name);
                CREATE INDEX IF NOT EXISTS idx_pi_v5_eav_attr
                    ON pi_v5_entity_attr_values (profile_id, norm_attr_name);

                CREATE TABLE IF NOT EXISTS pi_v5_attr_registry (
                    id TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL,
                    category TEXT NOT NULL,
                    canonical_name TEXT NOT NULL,
                    norm_canonical TEXT NOT NULL,
                    aliases_json TEXT NOT NULL DEFAULT '[]',
                    disabled INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (profile_id, category, norm_canonical)
                );
                CREATE INDEX IF NOT EXISTS idx_pi_v5_reg_cat
                    ON pi_v5_attr_registry (profile_id, category, disabled);
                """
            )

    # ------------------------------------------------------------------
    # Dynamic Attribute Name Registry
    # ------------------------------------------------------------------

    def resolve_canonical_attr_name(
        self,
        profile_id: str,
        category: str,
        raw_name: str,
        *,
        auto_register: bool = True,
        conn: sqlite3.Connection | None = None,
    ) -> tuple[str, str, bool]:
        """Resolve raw attribute name through seed aliases + category registry.

        Returns (canonical_name, norm_canonical, is_disabled).
        """
        clean = str(raw_name or "").strip()
        if not clean:
            return "", "", True
        seed_mapped = SEED_ATTR_NAME_ALIASES.get(clean, clean)
        nkey = norm_attr_name_key(seed_mapped)
        if not nkey:
            return "", "", True

        def _run(c: sqlite3.Connection) -> tuple[str, str, bool]:
            rows = c.execute(
                "SELECT canonical_name, norm_canonical, aliases_json, disabled FROM pi_v5_attr_registry WHERE profile_id = ? AND category = ?",
                (profile_id, category),
            ).fetchall()
            raw_norm = norm_attr_name_key(clean)
            for r in rows:
                if str(r["norm_canonical"]) in (nkey, raw_norm):
                    return str(r["canonical_name"]), str(r["norm_canonical"]), bool(r["disabled"])
                aliases = _jload(r["aliases_json"], [])
                alias_norms = {norm_attr_name_key(a) for a in aliases}
                if nkey in alias_norms or raw_norm in alias_norms:
                    return str(r["canonical_name"]), str(r["norm_canonical"]), bool(r["disabled"])

            if auto_register:
                now = _utc_now()
                aliases = [clean] if clean != seed_mapped else []
                c.execute(
                    """
                    INSERT OR IGNORE INTO pi_v5_attr_registry
                        (id, profile_id, category, canonical_name, norm_canonical, aliases_json, disabled, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)
                    """,
                    (f"areg_{uuid.uuid4().hex[:10]}", profile_id, category, seed_mapped, nkey, _jdump(aliases), now, now),
                )
            return seed_mapped, nkey, False

        if conn is not None:
            return _run(conn)
        with self._lock, closing(self._connect()) as c, c:
            return _run(c)

    def list_category_canonical_attr_names(self, profile_id: str, category: str) -> list[str]:
        """Return active canonical attribute names grown so far for a category (used as fixed prefix for session reuse!)."""
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT r.canonical_name, COUNT(DISTINCT v.entity_id) AS cnt
                FROM pi_v5_attr_registry r
                LEFT JOIN pi_v5_entity_attr_values v
                    ON v.profile_id = r.profile_id AND v.norm_attr_name = r.norm_canonical
                WHERE r.profile_id = ? AND r.category = ? AND r.disabled = 0
                GROUP BY r.canonical_name
                ORDER BY cnt DESC, r.canonical_name ASC
                """,
                (profile_id, category),
            ).fetchall()
        return [str(r["canonical_name"]) for r in rows]

    # ------------------------------------------------------------------
    # Source Records & Standard Products (Entities) Writes
    # ------------------------------------------------------------------

    def upsert_source_record(
        self,
        *,
        profile_id: str,
        source_dataset: str,
        source_record_id: str,
        raw_title: str,
        image_url: str = "",
        image_hash: str = "",
        bound_fields: Mapping[str, Any] | None = None,
        category: str = "",
        brand: str = "",
        norm_brand: str = "",
        raw_model_code: str = "",
        resolved_model_code: str = "",
        model_resolution_source: str = "pending_model",
        model_recovery_note: str = "",
        candidate_models: list[str] | None = None,
        source_clues: Mapping[str, Any] | None = None,
        sku_fields: Mapping[str, Any] | None = None,
        entity_id: str | None = None,
        visual_group_reason: str = "",
    ) -> str:
        now = _utc_now()
        item_key = f"{source_dataset}::{source_record_id}"
        eff_model = (resolved_model_code or raw_model_code or PENDING_MODEL_CODE).strip()
        nmodel = norm_model_key(eff_model)
        if nmodel == PENDING_NORM_MODEL:
            eff_model = PENDING_MODEL_CODE

        with self._lock, closing(self._connect()) as conn, conn:
            existing = conn.execute(
                "SELECT id FROM pi_v5_source_records WHERE profile_id = ? AND source_dataset = ? AND source_record_id = ?",
                (profile_id, source_dataset, source_record_id),
            ).fetchone()
            if existing:
                rid = str(existing["id"])
                conn.execute(
                    """
                    UPDATE pi_v5_source_records SET
                        raw_title = ?, image_url = ?, image_hash = ?, bound_fields_json = ?,
                        category = ?, brand = ?, norm_brand = ?,
                        raw_model_code = ?, resolved_model_code = ?, norm_model = ?,
                        model_resolution_source = ?, model_recovery_note = ?,
                        candidate_models_json = ?, source_clues_json = ?, sku_fields_json = ?,
                        entity_id = COALESCE(?, entity_id),
                        visual_group_reason = CASE WHEN ? != '' THEN ? ELSE visual_group_reason END,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        raw_title, image_url, image_hash, _jdump(dict(bound_fields or {})),
                        category, brand, norm_brand,
                        raw_model_code, eff_model, nmodel,
                        model_resolution_source, model_recovery_note,
                        _jdump(list(candidate_models or [])), _jdump(dict(source_clues or {})), _jdump(dict(sku_fields or {})),
                        entity_id, visual_group_reason, visual_group_reason,
                        now, rid,
                    ),
                )
                return rid

            rid = f"src_{uuid.uuid4().hex[:12]}"
            conn.execute(
                """
                INSERT INTO pi_v5_source_records (
                    id, profile_id, source_dataset, source_record_id, item_key,
                    raw_title, image_url, image_hash, bound_fields_json,
                    category, brand, norm_brand,
                    raw_model_code, resolved_model_code, norm_model,
                    model_resolution_source, model_recovery_note,
                    candidate_models_json, source_clues_json, sku_fields_json,
                    entity_id, visual_group_reason, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rid, profile_id, source_dataset, source_record_id, item_key,
                    raw_title, image_url, image_hash, _jdump(dict(bound_fields or {})),
                    category, brand, norm_brand,
                    raw_model_code, eff_model, nmodel,
                    model_resolution_source, model_recovery_note,
                    _jdump(list(candidate_models or [])), _jdump(dict(source_clues or {})), _jdump(dict(sku_fields or {})),
                    entity_id, visual_group_reason, now, now,
                ),
            )
            return rid

    def create_entity(
        self,
        *,
        profile_id: str,
        category: str,
        brand: str,
        norm_brand: str,
        model_code: str,
        variant_label: str = "",
        rep_record_id: str = "",
        rep_image_url: str = "",
        source_record_ids: list[str] | None = None,
        visual_group_reason: str = "",
        entity_id: str | None = None,
    ) -> str:
        now = _utc_now()
        eff_model = (model_code or PENDING_MODEL_CODE).strip()
        nmodel = norm_model_key(eff_model)
        if nmodel == PENDING_NORM_MODEL:
            eff_model = PENDING_MODEL_CODE
        eid = entity_id or f"ent_{uuid.uuid4().hex[:12]}"
        rec_ids = list(source_record_ids or [])

        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO pi_v5_entities (
                    id, profile_id, category, brand, norm_brand, model_code, norm_model,
                    variant_label, rep_record_id, rep_image_url, ref_images_json,
                    source_record_count, evidence_grade, status,
                    vision_summary, search_sources_json, search_note, vision_audit_note,
                    has_multi_value_conflict, has_vision_alert, session_batch_id,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', ?, 'S', 'active', '', '[]', '', '', 0, 0, '', ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    category = excluded.category,
                    brand = excluded.brand,
                    norm_brand = excluded.norm_brand,
                    model_code = excluded.model_code,
                    norm_model = excluded.norm_model,
                    variant_label = CASE WHEN excluded.variant_label != '' THEN excluded.variant_label ELSE pi_v5_entities.variant_label END,
                    rep_record_id = CASE WHEN excluded.rep_record_id != '' THEN excluded.rep_record_id ELSE pi_v5_entities.rep_record_id END,
                    rep_image_url = CASE WHEN excluded.rep_image_url != '' THEN excluded.rep_image_url ELSE pi_v5_entities.rep_image_url END,
                    updated_at = excluded.updated_at
                """,
                (eid, profile_id, category, brand, norm_brand, eff_model, nmodel, variant_label, rep_record_id, rep_image_url, len(rec_ids), now, now),
            )
            if rec_ids:
                for rid in rec_ids:
                    conn.execute(
                        "UPDATE pi_v5_source_records SET entity_id = ?, visual_group_reason = COALESCE(NULLIF(?, ''), visual_group_reason), updated_at = ? WHERE id = ?",
                        (eid, visual_group_reason, now, rid),
                    )
                cnt = conn.execute("SELECT COUNT(*) FROM pi_v5_source_records WHERE entity_id = ?", (eid,)).fetchone()[0]
                conn.execute("UPDATE pi_v5_entities SET source_record_count = ? WHERE id = ?", (int(cnt), eid))
        return eid

    def update_entity_enrichment_meta(
        self,
        entity_id: str,
        *,
        category: str | None = None,
        brand: str | None = None,
        norm_brand: str | None = None,
        model_code: str | None = None,
        variant_label: str | None = None,
        evidence_grade: str | None = None,
        ref_images: list[dict[str, Any]] | None = None,
        search_sources: list[dict[str, Any]] | None = None,
        search_note: str | None = None,
        vision_summary: str | None = None,
        vision_audit_note: str | None = None,
        session_batch_id: str | None = None,
        status: str | None = None,
    ) -> None:
        now = _utc_now()
        sets: list[str] = ["updated_at = ?"]
        vals: list[Any] = [now]
        if category is not None and category.strip():
            sets.append("category = ?")
            vals.append(category.strip())
        if brand is not None and brand.strip():
            sets.append("brand = ?")
            vals.append(brand.strip())
        if norm_brand is not None and norm_brand.strip():
            sets.append("norm_brand = ?")
            vals.append(norm_brand.strip())
        if model_code is not None and model_code.strip():
            eff = model_code.strip()
            nm = norm_model_key(eff)
            sets.extend(["model_code = ?", "norm_model = ?"])
            vals.extend([PENDING_MODEL_CODE if nm == PENDING_NORM_MODEL else eff, nm])
        if variant_label is not None:
            sets.append("variant_label = ?")
            vals.append(variant_label.strip())
        if evidence_grade is not None:
            sets.append("evidence_grade = ?")
            vals.append(evidence_grade.strip().upper())
        if ref_images is not None:
            portable = [
                {
                    "filename": str(r.get("filename") or ""),
                    "domain": str(r.get("domain") or ""),
                    "pageUrl": str(r.get("page_url") or r.get("pageUrl") or ""),
                    "sourceUrl": str(r.get("url") or r.get("sourceUrl") or ""),
                    "origDim": str(r.get("origDim") or ""),
                    "alt": str(r.get("alt") or ""),
                }
                for r in ref_images
                if r.get("filename") or r.get("url") or r.get("sourceUrl")
            ]
            sets.append("ref_images_json = ?")
            vals.append(_jdump(portable))
        if search_sources is not None:
            sets.append("search_sources_json = ?")
            vals.append(_jdump(search_sources))
        if search_note is not None:
            sets.append("search_note = ?")
            vals.append(search_note)
        if vision_summary is not None:
            sets.append("vision_summary = ?")
            vals.append(vision_summary)
        if vision_audit_note is not None:
            sets.append("vision_audit_note = ?")
            vals.append(vision_audit_note)
        if session_batch_id is not None:
            sets.append("session_batch_id = ?")
            vals.append(session_batch_id)
        if status is not None:
            sets.append("status = ?")
            vals.append(status)

        vals.append(entity_id)
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(f"UPDATE pi_v5_entities SET {', '.join(sets)} WHERE id = ?", vals)

    def _recompute_attr_recommendations_conn(
        self,
        conn: sqlite3.Connection,
        entity_id: str,
        norm_attr_name: str | None = None,
    ) -> None:
        """Ensure each attribute on entity_id has exactly 1 recommended value (respecting human locks and vision recs)."""
        if norm_attr_name:
            rows = conn.execute(
                "SELECT * FROM pi_v5_entity_attr_values WHERE entity_id = ? AND norm_attr_name = ?",
                (entity_id, norm_attr_name),
            ).fetchall()
            groups = {norm_attr_name: list(rows)}
        else:
            rows = conn.execute(
                "SELECT * FROM pi_v5_entity_attr_values WHERE entity_id = ?",
                (entity_id,),
            ).fetchall()
            groups_dd: dict[str, list[sqlite3.Row]] = defaultdict(list)
            for r in rows:
                groups_dd[str(r["norm_attr_name"])].append(r)
            groups = dict(groups_dd)

        for _, vals in groups.items():
            if not vals:
                continue
            # If any row is human-locked & recommended, keep it untouched
            human_locked = [v for v in vals if int(v["is_human_locked"]) == 1 and int(v["is_recommended"]) == 1]
            if human_locked:
                win_id = str(human_locked[0]["id"])
                for v in vals:
                    is_w = 1 if str(v["id"]) == win_id else 0
                    if int(v["is_recommended"]) != is_w:
                        conn.execute("UPDATE pi_v5_entity_attr_values SET is_recommended = ? WHERE id = ?", (is_w, v["id"]))
                continue

            # If a vision referee explicitly picked a winner, honor it unless single value
            vision_picked = [v for v in vals if str(v["recommended_by"]) == "vision" and int(v["is_recommended"]) == 1]
            if len(vals) == 1:
                v0 = vals[0]
                rec_by = str(v0["recommended_by"] or "single_value")
                if rec_by == "authority":
                    rec_by = "single_value"
                conn.execute(
                    "UPDATE pi_v5_entity_attr_values SET is_recommended = 1, recommended_by = ? WHERE id = ?",
                    (rec_by, v0["id"]),
                )
            elif vision_picked:
                win_id = str(vision_picked[0]["id"])
                for v in vals:
                    conn.execute(
                        "UPDATE pi_v5_entity_attr_values SET is_recommended = ? WHERE id = ?",
                        (1 if str(v["id"]) == win_id else 0, v["id"]),
                    )
            else:
                # Pick by (max_authority DESC, source_count DESC, updated_at DESC)
                best = sorted(
                    vals,
                    key=lambda v: (int(v["max_authority"]), int(v["source_count"]), str(v["updated_at"])),
                    reverse=True,
                )[0]
                win_id = str(best["id"])
                for v in vals:
                    is_w = 1 if str(v["id"]) == win_id else 0
                    conn.execute(
                        "UPDATE pi_v5_entity_attr_values SET is_recommended = ?, recommended_by = CASE WHEN ? = 1 AND recommended_by = '' THEN 'authority' ELSE recommended_by END WHERE id = ?",
                        (is_w, is_w, v["id"]),
                    )

        # Refresh entity-level conflict & vision alert summary flags
        all_rows = conn.execute(
            "SELECT norm_attr_name, is_vision_new FROM pi_v5_entity_attr_values WHERE entity_id = ?",
            (entity_id,),
        ).fetchall()
        cnt_by_attr: dict[str, int] = defaultdict(int)
        has_v_alert = 0
        for r in all_rows:
            cnt_by_attr[str(r["norm_attr_name"])] += 1
            if int(r["is_vision_new"]) == 1:
                has_v_alert = 1
        has_mv = 1 if any(c >= 2 for c in cnt_by_attr.values()) else 0
        cur_status = conn.execute("SELECT status FROM pi_v5_entities WHERE id = ?", (entity_id,)).fetchone()
        new_status = str(cur_status["status"]) if cur_status else "active"
        if new_status == "active" and (has_mv or has_v_alert):
            new_status = "needs_review"
        conn.execute(
            "UPDATE pi_v5_entities SET has_multi_value_conflict = ?, has_vision_alert = ?, status = ? WHERE id = ?",
            (has_mv, has_v_alert, new_status, entity_id),
        )

    def upsert_entity_attr_value(
        self,
        *,
        profile_id: str,
        entity_id: str,
        category: str,
        attr_name: str,
        value: str,
        sources: list[dict[str, Any]],
        is_vision_new: bool = False,
        is_vision_supplement: bool = False,
        recommended_by: str = "",
        recommend_reason: str = "",
        force_recommend: bool = False,
        human_lock: bool = False,
        conn: sqlite3.Connection | None = None,
    ) -> str | None:
        """Add or merge a (value, sources[]) entry under (entity_id, attr_name).

        Same normalized value merges provenance arrays (1 value -> N sources); distinct values coexist!
        """
        val_clean = str(value or "").strip()
        if not val_clean:
            return None

        def _exec(c: sqlite3.Connection) -> str | None:
            canon_name, norm_an, disabled = self.resolve_canonical_attr_name(
                profile_id, category, attr_name, auto_register=True, conn=c
            )
            if not canon_name or disabled:
                return None
            norm_val = norm_attr_value_key(canon_name, val_clean)
            if not norm_val:
                return None
            now = _utc_now()
            existing = c.execute(
                "SELECT * FROM pi_v5_entity_attr_values WHERE entity_id = ? AND norm_attr_name = ? AND norm_value = ?",
                (entity_id, norm_an, norm_val),
            ).fetchone()
            if existing:
                vid = str(existing["id"])
                merged_srcs = merge_source_lists(_jload(existing["sources_json"], []), sources)
                max_auth, src_cnt = compute_max_authority(merged_srcs)
                # Prefer higher-authority display text if incoming source is stronger
                old_auth = int(existing["max_authority"])
                disp_val = val_clean if max_auth > old_auth else str(existing["value"])
                new_rec = 1 if force_recommend else int(existing["is_recommended"])
                new_rec_by = recommended_by if (force_recommend and recommended_by) else str(existing["recommended_by"] or "authority")
                new_reason = recommend_reason if recommend_reason else str(existing["recommend_reason"] or "")
                new_lock = 1 if human_lock else int(existing["is_human_locked"])
                new_vn = 1 if (is_vision_new or int(existing["is_vision_new"])) else 0
                new_vs = 1 if (is_vision_supplement or int(existing["is_vision_supplement"])) else 0
                if force_recommend:
                    c.execute(
                        "UPDATE pi_v5_entity_attr_values SET is_recommended = 0 WHERE entity_id = ? AND norm_attr_name = ? AND id != ?",
                        (entity_id, norm_an, vid),
                    )
                c.execute(
                    """
                    UPDATE pi_v5_entity_attr_values SET
                        attr_name = ?, value = ?, sources_json = ?, source_count = ?, max_authority = ?,
                        is_recommended = ?, recommended_by = ?, recommend_reason = ?,
                        is_vision_new = ?, is_vision_supplement = ?, is_human_locked = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        canon_name, disp_val, _jdump(merged_srcs), src_cnt, max_auth,
                        new_rec, new_rec_by, new_reason,
                        new_vn, new_vs, new_lock, now, vid,
                    ),
                )
            else:
                vid = f"eav_{uuid.uuid4().hex[:12]}"
                merged_srcs = merge_source_lists([], sources)
                max_auth, src_cnt = compute_max_authority(merged_srcs)
                if force_recommend:
                    c.execute(
                        "UPDATE pi_v5_entity_attr_values SET is_recommended = 0 WHERE entity_id = ? AND norm_attr_name = ?",
                        (entity_id, norm_an),
                    )
                c.execute(
                    """
                    INSERT INTO pi_v5_entity_attr_values (
                        id, profile_id, entity_id, attr_name, norm_attr_name, value, norm_value,
                        sources_json, source_count, max_authority,
                        is_recommended, recommended_by, recommend_reason,
                        is_vision_new, is_vision_supplement, is_human_locked,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        vid, profile_id, entity_id, canon_name, norm_an, val_clean, norm_val,
                        _jdump(merged_srcs), src_cnt, max_auth,
                        1 if force_recommend else 0,
                        recommended_by or ("human" if human_lock else "authority"),
                        recommend_reason,
                        1 if is_vision_new else 0,
                        1 if is_vision_supplement else 0,
                        1 if human_lock else 0,
                        now, now,
                    ),
                )
            self._recompute_attr_recommendations_conn(c, entity_id, norm_an)
            return vid

        if conn is not None:
            return _exec(conn)
        with self._lock, closing(self._connect()) as c, c:
            return _exec(c)

    def apply_vision_referee(
        self,
        *,
        profile_id: str,
        entity_id: str,
        category: str,
        vision_summary: str,
        vision_audit_note: str,
        multi_value_recommendations: list[dict[str, Any]],
        contradiction_additions: list[dict[str, Any]],
        missing_supplements: list[dict[str, Any]],
    ) -> None:
        """Persist Step 5 Independent Vision Referee outputs onto a Standard Product."""
        with self._lock, closing(self._connect()) as conn, conn:
            # 1. Multi-value visual recommendations (ONLY for attributes with >=2 candidate values)
            for rec in multi_value_recommendations:
                an = str(rec.get("attr_name") or "").strip()
                chosen = str(rec.get("recommended_value") or "").strip()
                observable = bool(rec.get("visually_observable", True))
                reason = str(rec.get("reason") or "").strip()
                if not an:
                    continue
                canon_name, norm_an, disabled = self.resolve_canonical_attr_name(
                    profile_id, category, an, auto_register=False, conn=conn
                )
                if not norm_an or disabled:
                    continue
                rows = conn.execute(
                    "SELECT * FROM pi_v5_entity_attr_values WHERE entity_id = ? AND norm_attr_name = ?",
                    (entity_id, norm_an),
                ).fetchall()
                if len(rows) < 2:
                    continue
                # Respect any existing human lock
                if any(int(r["is_human_locked"]) == 1 for r in rows):
                    continue
                if observable and chosen:
                    nv = norm_attr_value_key(canon_name, chosen)
                    matched = [r for r in rows if str(r["norm_value"]) == nv or str(r["value"]).strip() == chosen]
                    if matched:
                        target = matched[0]
                        merged_srcs = merge_source_lists(
                            _jload(target["sources_json"], []),
                            [{"type": "vision", "label": "看图", "grade": "V", "note": reason[:120]}],
                        )
                        max_auth, src_cnt = compute_max_authority(merged_srcs)
                        conn.execute(
                            "UPDATE pi_v5_entity_attr_values SET is_recommended = 0 WHERE entity_id = ? AND norm_attr_name = ?",
                            (entity_id, norm_an),
                        )
                        conn.execute(
                            """
                            UPDATE pi_v5_entity_attr_values SET
                                sources_json = ?, source_count = ?, max_authority = ?,
                                is_recommended = 1, recommended_by = 'vision', recommend_reason = ?, updated_at = ?
                            WHERE id = ?
                            """,
                            (_jdump(merged_srcs), src_cnt, max_auth, reason, _utc_now(), target["id"]),
                        )
                elif reason:
                    # Unobservable spec -> attach explanation to the highest-authority winner
                    best = [r for r in rows if int(r["is_recommended"]) == 1] or [rows[0]]
                    conn.execute(
                        "UPDATE pi_v5_entity_attr_values SET recommend_reason = ?, recommended_by = 'authority', updated_at = ? WHERE id = ?",
                        (reason, _utc_now(), best[0]["id"]),
                    )

            # 2. Contradiction additions (photo clearly disagrees with existing value(s) -> add new value with source=看图!)
            for contra in contradiction_additions:
                an = str(contra.get("attr_name") or "").strip()
                new_val = str(contra.get("vision_value") or contra.get("value") or "").strip()
                reason = str(contra.get("reason") or "实拍图与现有属性值不一致").strip()
                if not an or not new_val:
                    continue
                self.upsert_entity_attr_value(
                    profile_id=profile_id,
                    entity_id=entity_id,
                    category=category,
                    attr_name=an,
                    value=new_val,
                    sources=[{"type": "vision", "label": "看图", "grade": "V", "note": reason[:140]}],
                    is_vision_new=True,
                    recommended_by="vision",
                    recommend_reason=reason,
                    force_recommend=True,
                    conn=conn,
                )

            # 3. Missing visible attribute supplements (source=看图)
            for sup in missing_supplements:
                an = str(sup.get("attr_name") or "").strip()
                val = str(sup.get("value") or "").strip()
                reason = str(sup.get("reason") or "看图补充明显外观属性").strip()
                if not an or not val:
                    continue
                canon_name, norm_an, disabled = self.resolve_canonical_attr_name(
                    profile_id, category, an, auto_register=True, conn=conn
                )
                if not norm_an or disabled:
                    continue
                # Only supplement if genuinely missing on this entity
                cnt = conn.execute(
                    "SELECT COUNT(*) FROM pi_v5_entity_attr_values WHERE entity_id = ? AND norm_attr_name = ?",
                    (entity_id, norm_an),
                ).fetchone()[0]
                if int(cnt) == 0:
                    self.upsert_entity_attr_value(
                        profile_id=profile_id,
                        entity_id=entity_id,
                        category=category,
                        attr_name=canon_name,
                        value=val,
                        sources=[{"type": "vision", "label": "看图", "grade": "V", "note": reason[:140]}],
                        is_vision_supplement=True,
                        recommended_by="vision",
                        recommend_reason=reason,
                        force_recommend=True,
                        conn=conn,
                    )

            self._recompute_attr_recommendations_conn(conn, entity_id)
            conn.execute(
                "UPDATE pi_v5_entities SET vision_summary = ?, vision_audit_note = ?, updated_at = ? WHERE id = ?",
                (vision_summary, vision_audit_note, _utc_now(), entity_id),
            )

    # ------------------------------------------------------------------
    # Human Interactive Mutations (Select/Lock, Merge, Split, Alias Merge)
    # ------------------------------------------------------------------

    def human_select_or_add_value(
        self,
        entity_id: str,
        *,
        attr_name: str,
        value_id: str | None = None,
        custom_value: str | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        with self._lock, closing(self._connect()) as conn, conn:
            ent = conn.execute("SELECT profile_id, category FROM pi_v5_entities WHERE id = ?", (entity_id,)).fetchone()
            if not ent:
                raise KeyError(entity_id)
            pid = str(ent["profile_id"])
            cat = str(ent["category"])
            now = _utc_now()

            if value_id:
                row = conn.execute(
                    "SELECT * FROM pi_v5_entity_attr_values WHERE id = ? AND entity_id = ?",
                    (value_id, entity_id),
                ).fetchone()
                if not row:
                    raise KeyError(value_id)
                norm_an = str(row["norm_attr_name"])
                conn.execute(
                    "UPDATE pi_v5_entity_attr_values SET is_recommended = 0, is_human_locked = 0 WHERE entity_id = ? AND norm_attr_name = ?",
                    (entity_id, norm_an),
                )
                merged_srcs = merge_source_lists(
                    _jload(row["sources_json"], []),
                    [{"type": "human", "label": "人工定稿", "grade": "H", "note": note[:120]}],
                )
                max_auth, src_cnt = compute_max_authority(merged_srcs)
                conn.execute(
                    """
                    UPDATE pi_v5_entity_attr_values SET
                        sources_json = ?, source_count = ?, max_authority = ?,
                        is_recommended = 1, recommended_by = 'human',
                        recommend_reason = CASE WHEN ? != '' THEN ? ELSE recommend_reason END,
                        is_human_locked = 1, is_vision_new = 0, updated_at = ?
                    WHERE id = ?
                    """,
                    (_jdump(merged_srcs), src_cnt, max_auth, note, note, now, value_id),
                )
                self._recompute_attr_recommendations_conn(conn, entity_id, norm_an)
                return {"entityId": entity_id, "valueId": value_id, "status": "ok"}

            if not custom_value or not custom_value.strip():
                raise ValueError("Either valueId or customValue must be provided")
            vid = self.upsert_entity_attr_value(
                profile_id=pid,
                entity_id=entity_id,
                category=cat,
                attr_name=attr_name,
                value=custom_value.strip(),
                sources=[{"type": "human", "label": "人工定稿", "grade": "H", "note": note[:120]}],
                recommended_by="human",
                recommend_reason=note or "人工手改定稿",
                force_recommend=True,
                human_lock=True,
                conn=conn,
            )
            return {"entityId": entity_id, "valueId": vid, "status": "ok"}

    def merge_entities(self, target_entity_id: str, source_entity_ids: list[str]) -> dict[str, Any]:
        """Merge one or more sibling Standard Products into target_entity_id."""
        src_ids = [s for s in source_entity_ids if s and s != target_entity_id]
        if not src_ids:
            return {"targetEntityId": target_entity_id, "mergedCount": 0}
        now = _utc_now()
        with self._lock, closing(self._connect()) as conn, conn:
            tgt = conn.execute("SELECT * FROM pi_v5_entities WHERE id = ?", (target_entity_id,)).fetchone()
            if not tgt:
                raise KeyError(target_entity_id)
            pid = str(tgt["profile_id"])
            cat = str(tgt["category"])
            for sid in src_ids:
                # 1. Re-point all source records
                conn.execute(
                    "UPDATE pi_v5_source_records SET entity_id = ?, updated_at = ? WHERE entity_id = ?",
                    (target_entity_id, now, sid),
                )
                # 2. Merge all attribute values & provenance
                rows = conn.execute("SELECT * FROM pi_v5_entity_attr_values WHERE entity_id = ?", (sid,)).fetchall()
                for r in rows:
                    self.upsert_entity_attr_value(
                        profile_id=pid,
                        entity_id=target_entity_id,
                        category=cat,
                        attr_name=str(r["attr_name"]),
                        value=str(r["value"]),
                        sources=_jload(r["sources_json"], []),
                        is_vision_new=bool(r["is_vision_new"]),
                        is_vision_supplement=bool(r["is_vision_supplement"]),
                        conn=conn,
                    )
                # 3. Delete merged entity
                conn.execute("DELETE FROM pi_v5_entities WHERE id = ?", (sid,))
            cnt = conn.execute("SELECT COUNT(*) FROM pi_v5_source_records WHERE entity_id = ?", (target_entity_id,)).fetchone()[0]
            conn.execute(
                "UPDATE pi_v5_entities SET source_record_count = ?, updated_at = ? WHERE id = ?",
                (int(cnt), now, target_entity_id),
            )
            self._recompute_attr_recommendations_conn(conn, target_entity_id)
        return {"targetEntityId": target_entity_id, "mergedCount": len(src_ids), "sourceRecordCount": int(cnt)}

    def split_entity(self, entity_id: str, record_ids: list[str], variant_label: str = "人工拆分新商品") -> dict[str, Any]:
        """Split selected source records out of entity_id into a new sibling Standard Product."""
        clean_rids = [r for r in record_ids if r]
        if not clean_rids:
            raise ValueError("record_ids cannot be empty")
        now = _utc_now()
        with self._lock, closing(self._connect()) as conn, conn:
            ent = conn.execute("SELECT * FROM pi_v5_entities WHERE id = ?", (entity_id,)).fetchone()
            if not ent:
                raise KeyError(entity_id)
            placeholders = ",".join("?" for _ in clean_rids)
            moving = conn.execute(
                f"SELECT * FROM pi_v5_source_records WHERE entity_id = ? AND id IN ({placeholders})",
                [entity_id, *clean_rids],
            ).fetchall()
            if not moving:
                raise ValueError("No matching source records belong to this entity")
            new_eid = f"ent_{uuid.uuid4().hex[:12]}"
            rep = moving[0]
            conn.execute(
                """
                INSERT INTO pi_v5_entities (
                    id, profile_id, category, brand, norm_brand, model_code, norm_model,
                    variant_label, rep_record_id, rep_image_url, ref_images_json,
                    source_record_count, evidence_grade, status,
                    vision_summary, search_sources_json, search_note, vision_audit_note,
                    has_multi_value_conflict, has_vision_alert, session_batch_id,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', ?, 'S', 'needs_review', '', '[]', '', '', 0, 0, '', ?, ?)
                """,
                (
                    new_eid, ent["profile_id"], ent["category"], ent["brand"], ent["norm_brand"],
                    ent["model_code"], ent["norm_model"], variant_label,
                    str(rep["id"]), str(rep["image_url"] or ""), len(moving), now, now,
                ),
            )
            conn.execute(
                f"UPDATE pi_v5_source_records SET entity_id = ?, updated_at = ? WHERE id IN ({placeholders})",
                [new_eid, now, *clean_rids],
            )
            rem = conn.execute("SELECT id, image_url FROM pi_v5_source_records WHERE entity_id = ?", (entity_id,)).fetchall()
            if rem:
                conn.execute(
                    "UPDATE pi_v5_entities SET source_record_count = ?, rep_record_id = ?, rep_image_url = ?, updated_at = ? WHERE id = ?",
                    (len(rem), str(rem[0]["id"]), str(rem[0]["image_url"] or ""), now, entity_id),
                )
            else:
                conn.execute("UPDATE pi_v5_entities SET source_record_count = 0, updated_at = ? WHERE id = ?", (now, entity_id))
        return {"sourceEntityId": entity_id, "newEntityId": new_eid, "movedRecords": len(moving)}

    def merge_attr_names(self, profile_id: str, category: str, source_name: str, target_name: str) -> dict[str, Any]:
        """Merge source_name into target_name across all entities in category and persist alias."""
        src_n = norm_attr_name_key(source_name)
        tgt_n = norm_attr_name_key(target_name)
        if not src_n or not tgt_n or src_n == tgt_n:
            raise ValueError("Source and target attribute names must be non-empty and distinct")
        now = _utc_now()
        with self._lock, closing(self._connect()) as conn, conn:
            # Ensure target registry exists and add source_name as alias
            tgt_canon, tgt_norm, _ = self.resolve_canonical_attr_name(
                profile_id, category, target_name, auto_register=True, conn=conn
            )
            src_reg = conn.execute(
                "SELECT aliases_json FROM pi_v5_attr_registry WHERE profile_id = ? AND category = ? AND norm_canonical = ?",
                (profile_id, category, src_n),
            ).fetchone()
            tgt_reg = conn.execute(
                "SELECT id, aliases_json FROM pi_v5_attr_registry WHERE profile_id = ? AND category = ? AND norm_canonical = ?",
                (profile_id, category, tgt_norm),
            ).fetchone()
            aliases = list(_jload(tgt_reg["aliases_json"], [])) if tgt_reg else []
            if source_name.strip() not in aliases:
                aliases.append(source_name.strip())
            if src_reg:
                for a in _jload(src_reg["aliases_json"], []):
                    if a not in aliases:
                        aliases.append(a)
                conn.execute(
                    "DELETE FROM pi_v5_attr_registry WHERE profile_id = ? AND category = ? AND norm_canonical = ?",
                    (profile_id, category, src_n),
                )
            if tgt_reg:
                conn.execute(
                    "UPDATE pi_v5_attr_registry SET aliases_json = ?, updated_at = ? WHERE id = ?",
                    (_jdump(aliases), now, tgt_reg["id"]),
                )

            # Rewrite all values belonging to entities in this category
            rows = conn.execute(
                """
                SELECT v.* FROM pi_v5_entity_attr_values v
                JOIN pi_v5_entities e ON e.id = v.entity_id
                WHERE v.profile_id = ? AND e.category = ? AND v.norm_attr_name = ?
                """,
                (profile_id, category, src_n),
            ).fetchall()
            affected_entities: set[str] = set()
            for r in rows:
                eid = str(r["entity_id"])
                affected_entities.add(eid)
                conn.execute("DELETE FROM pi_v5_entity_attr_values WHERE id = ?", (r["id"],))
                self.upsert_entity_attr_value(
                    profile_id=profile_id,
                    entity_id=eid,
                    category=category,
                    attr_name=tgt_canon,
                    value=str(r["value"]),
                    sources=_jload(r["sources_json"], []),
                    is_vision_new=bool(r["is_vision_new"]),
                    is_vision_supplement=bool(r["is_vision_supplement"]),
                    conn=conn,
                )
        return {"mergedInto": tgt_canon, "rewrittenValues": len(rows), "affectedEntities": len(affected_entities)}

    def toggle_attr_disabled(self, profile_id: str, category: str, attr_name: str, disabled: bool) -> dict[str, Any]:
        canon, norm_an, _ = self.resolve_canonical_attr_name(profile_id, category, attr_name, auto_register=True)
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE pi_v5_attr_registry SET disabled = ?, updated_at = ? WHERE profile_id = ? AND category = ? AND norm_canonical = ?",
                (1 if disabled else 0, _utc_now(), profile_id, category, norm_an),
            )
        return {"category": category, "attrName": canon, "disabled": bool(disabled)}

    # ------------------------------------------------------------------
    # Read Queries: View 1 (Catalog Tree & Entities) + View 2 (Dynamic Attr Library)
    # ------------------------------------------------------------------

    def get_catalog_tree(self, profile_id: str) -> dict[str, Any]:
        """Build 3-level hierarchy: Category -> Brand -> Model Code with entity & alert counts."""
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT category, brand, norm_brand, model_code, norm_model,
                       COUNT(*) AS entity_count,
                       SUM(source_record_count) AS record_count,
                       SUM(has_multi_value_conflict) AS multi_value_count,
                       SUM(has_vision_alert) AS vision_alert_count,
                       SUM(CASE WHEN status = 'confirmed' THEN 1 ELSE 0 END) AS confirmed_count
                FROM pi_v5_entities
                WHERE profile_id = ?
                GROUP BY category, norm_brand, norm_model
                ORDER BY category ASC, entity_count DESC, brand ASC, model_code ASC
                """,
                (profile_id,),
            ).fetchall()
            tot_src = conn.execute(
                "SELECT COUNT(*) FROM pi_v5_source_records WHERE profile_id = ?", (profile_id,)
            ).fetchone()[0]
            recovered_cnt = conn.execute(
                "SELECT COUNT(*) FROM pi_v5_source_records WHERE profile_id = ? AND model_resolution_source = 'vision_search_recovered'",
                (profile_id,),
            ).fetchone()[0]
            attr_names_cnt = conn.execute(
                "SELECT COUNT(*) FROM pi_v5_attr_registry WHERE profile_id = ? AND disabled = 0",
                (profile_id,),
            ).fetchone()[0]

        cats: dict[str, dict[str, Any]] = {}
        total_entities = 0
        total_models = 0
        total_multi_entity_models = 0
        total_conflicts = 0
        total_vision_alerts = 0
        total_pending_entities = 0

        for r in rows:
            cat = str(r["category"] or "未分类")
            brand = str(r["brand"] or "未知品牌")
            nb = str(r["norm_brand"] or brand)
            mc = str(r["model_code"] or PENDING_MODEL_CODE)
            nm = str(r["norm_model"] or PENDING_NORM_MODEL)
            ec = int(r["entity_count"] or 0)
            rc = int(r["record_count"] or 0)
            mvc = int(r["multi_value_count"] or 0)
            vac = int(r["vision_alert_count"] or 0)
            cc = int(r["confirmed_count"] or 0)

            total_entities += ec
            total_models += 1
            if ec >= 2 and nm != PENDING_NORM_MODEL:
                total_multi_entity_models += 1
            total_conflicts += mvc
            total_vision_alerts += vac
            if nm == PENDING_NORM_MODEL:
                total_pending_entities += ec

            c_node = cats.setdefault(cat, {
                "category": cat,
                "entityCount": 0,
                "recordCount": 0,
                "modelCount": 0,
                "conflictCount": 0,
                "visionAlertCount": 0,
                "brands": {},
            })
            c_node["entityCount"] += ec
            c_node["recordCount"] += rc
            c_node["modelCount"] += 1
            c_node["conflictCount"] += mvc
            c_node["visionAlertCount"] += vac

            b_node = c_node["brands"].setdefault(nb, {
                "brand": brand,
                "normBrand": nb,
                "entityCount": 0,
                "recordCount": 0,
                "modelCount": 0,
                "conflictCount": 0,
                "visionAlertCount": 0,
                "models": [],
            })
            b_node["entityCount"] += ec
            b_node["recordCount"] += rc
            b_node["modelCount"] += 1
            b_node["conflictCount"] += mvc
            b_node["visionAlertCount"] += vac
            b_node["models"].append({
                "modelCode": mc,
                "normModel": nm,
                "isPendingModel": nm == PENDING_NORM_MODEL,
                "entityCount": ec,
                "recordCount": rc,
                "conflictCount": mvc,
                "visionAlertCount": vac,
                "confirmedCount": cc,
            })

        cat_list = []
        for c_node in cats.values():
            brand_list = sorted(c_node["brands"].values(), key=lambda x: (-x["entityCount"], x["brand"]))
            for b in brand_list:
                b["models"].sort(key=lambda m: (1 if m["isPendingModel"] else 0, -m["entityCount"], m["modelCode"]))
            cat_list.append({**c_node, "brands": brand_list})
        cat_list.sort(key=lambda x: (-x["entityCount"], x["category"]))

        return {
            "summary": {
                "totalEntities": total_entities,
                "totalSourceRecords": int(tot_src),
                "totalModels": total_models,
                "multiEntityModels": total_multi_entity_models,
                "recoveredModelRecords": int(recovered_cnt),
                "pendingModelEntities": total_pending_entities,
                "conflictEntities": total_conflicts,
                "visionAlertEntities": total_vision_alerts,
                "dynamicAttrNames": int(attr_names_cnt),
            },
            "categories": cat_list,
        }

    def list_entities(
        self,
        profile_id: str,
        *,
        category: str = "",
        norm_brand: str = "",
        norm_model: str = "",
        status: str = "",
        only_conflicts: bool = False,
        only_vision_alerts: bool = False,
        only_pending_model: bool = False,
        q: str = "",
        limit: int = 60,
        offset: int = 0,
    ) -> dict[str, Any]:
        where = ["profile_id = ?"]
        params: list[Any] = [profile_id]
        if category and category != "all":
            where.append("category = ?")
            params.append(category)
        if norm_brand and norm_brand != "all":
            where.append("(norm_brand = ? OR brand = ?)")
            params.extend([norm_brand, norm_brand])
        if norm_model and norm_model != "all":
            where.append("(norm_model = ? OR model_code = ?)")
            params.extend([norm_model, norm_model])
        if status and status != "all":
            where.append("status = ?")
            params.append(status)
        if only_conflicts:
            where.append("has_multi_value_conflict = 1")
        if only_vision_alerts:
            where.append("has_vision_alert = 1")
        if only_pending_model:
            where.append("norm_model = ?")
            params.append(PENDING_NORM_MODEL)
        if q.strip():
            like = f"%{q.strip()}%"
            where.append("(brand LIKE ? OR model_code LIKE ? OR variant_label LIKE ? OR vision_summary LIKE ?)")
            params.extend([like, like, like, like])

        wsql = " AND ".join(where)
        with self._lock, closing(self._connect()) as conn:
            total = conn.execute(f"SELECT COUNT(*) FROM pi_v5_entities WHERE {wsql}", params).fetchone()[0]
            rows = conn.execute(
                f"""
                SELECT * FROM pi_v5_entities
                WHERE {wsql}
                ORDER BY has_vision_alert DESC, has_multi_value_conflict DESC, source_record_count DESC, updated_at DESC
                LIMIT ? OFFSET ?
                """,
                [*params, max(1, min(200, int(limit))), max(0, int(offset))],
            ).fetchall()

            eids = [str(r["id"]) for r in rows]
            attr_stats: dict[str, dict[str, Any]] = defaultdict(lambda: {"attrCount": 0, "multiValueAttrs": 0, "visionAlerts": 0, "previewAttrs": []})
            if eids:
                ph = ",".join("?" for _ in eids)
                av_rows = conn.execute(
                    f"""
                    SELECT entity_id, attr_name, norm_attr_name, value, is_recommended, is_vision_new, source_count
                    FROM pi_v5_entity_attr_values
                    WHERE entity_id IN ({ph})
                    ORDER BY is_recommended DESC, max_authority DESC
                    """,
                    eids,
                ).fetchall()
                by_ent_attr: dict[tuple[str, str], list[sqlite3.Row]] = defaultdict(list)
                for av in av_rows:
                    by_ent_attr[(str(av["entity_id"]), str(av["norm_attr_name"]))].append(av)
                for (eid, _), vals in by_ent_attr.items():
                    st = attr_stats[eid]
                    st["attrCount"] += 1
                    if len(vals) >= 2:
                        st["multiValueAttrs"] += 1
                    if any(int(v["is_vision_new"]) == 1 for v in vals):
                        st["visionAlerts"] += 1
                    rec = next((v for v in vals if int(v["is_recommended"]) == 1), vals[0])
                    if len(st["previewAttrs"]) < 6:
                        st["previewAttrs"].append({
                            "attrName": str(rec["attr_name"]),
                            "value": str(rec["value"]),
                            "valueCount": len(vals),
                            "hasVisionAlert": any(int(v["is_vision_new"]) == 1 for v in vals),
                        })

        items = []
        for r in rows:
            eid = str(r["id"])
            refs = _jload(r["ref_images_json"], [])
            enriched_refs = [
                {
                    **rf,
                    "imageUrl": f"/desktop/product-intel/ref-images/{rf['filename']}" if rf.get("filename") else str(rf.get("sourceUrl") or ""),
                }
                for rf in refs
                if isinstance(rf, Mapping)
            ]
            st = attr_stats[eid]
            items.append({
                "id": eid,
                "category": str(r["category"]),
                "brand": str(r["brand"]),
                "normBrand": str(r["norm_brand"]),
                "modelCode": str(r["model_code"]),
                "normModel": str(r["norm_model"]),
                "isPendingModel": str(r["norm_model"]) == PENDING_NORM_MODEL,
                "variantLabel": str(r["variant_label"]),
                "repRecordId": str(r["rep_record_id"]),
                "repImageUrl": str(r["rep_image_url"]),
                "refImages": enriched_refs,
                "sourceRecordCount": int(r["source_record_count"] or 0),
                "evidenceGrade": str(r["evidence_grade"] or "D"),
                "status": str(r["status"] or "active"),
                "visionSummary": str(r["vision_summary"] or ""),
                "hasMultiValueConflict": bool(r["has_multi_value_conflict"]),
                "hasVisionAlert": bool(r["has_vision_alert"]),
                "attrCount": st["attrCount"],
                "multiValueAttrs": st["multiValueAttrs"],
                "visionAlerts": st["visionAlerts"],
                "previewAttrs": st["previewAttrs"],
                "updatedAt": str(r["updated_at"]),
            })

        return {"total": int(total), "items": items}

    def get_entity_detail(self, entity_id: str) -> dict[str, Any] | None:
        with self._lock, closing(self._connect()) as conn:
            ent = conn.execute("SELECT * FROM pi_v5_entities WHERE id = ?", (entity_id,)).fetchone()
            if not ent:
                return None
            src_rows = conn.execute(
                "SELECT * FROM pi_v5_source_records WHERE entity_id = ? ORDER BY (id = ?) DESC, created_at ASC",
                (entity_id, str(ent["rep_record_id"])),
            ).fetchall()
            av_rows = conn.execute(
                """
                SELECT * FROM pi_v5_entity_attr_values
                WHERE entity_id = ?
                ORDER BY norm_attr_name ASC, is_recommended DESC, max_authority DESC, source_count DESC
                """,
                (entity_id,),
            ).fetchall()
            # Sibling Standard Products under the exact same (category, norm_brand, norm_model)
            sib_rows = conn.execute(
                """
                SELECT id, variant_label, rep_image_url, source_record_count, evidence_grade, has_multi_value_conflict, has_vision_alert, status
                FROM pi_v5_entities
                WHERE profile_id = ? AND norm_brand = ? AND norm_model = ? AND id != ?
                ORDER BY source_record_count DESC
                """,
                (ent["profile_id"], ent["norm_brand"], ent["norm_model"], entity_id),
            ).fetchall()

        refs = _jload(ent["ref_images_json"], [])
        enriched_refs = [
            {
                **rf,
                "imageUrl": f"/desktop/product-intel/ref-images/{rf['filename']}" if rf.get("filename") else str(rf.get("sourceUrl") or ""),
            }
            for rf in refs
            if isinstance(rf, Mapping)
        ]

        # Group values by attr_name
        grouped: dict[str, dict[str, Any]] = {}
        for r in av_rows:
            nan = str(r["norm_attr_name"])
            g = grouped.setdefault(nan, {
                "attrName": str(r["attr_name"]),
                "normAttrName": nan,
                "hasConflict": False,
                "hasVisionAlert": False,
                "hasVisionSupplement": False,
                "isHumanLocked": False,
                "recommendedValue": "",
                "recommendedBy": "",
                "recommendReason": "",
                "values": [],
            })
            val_obj = {
                "id": str(r["id"]),
                "value": str(r["value"]),
                "sources": _jload(r["sources_json"], []),
                "sourceCount": int(r["source_count"] or 1),
                "maxAuthority": int(r["max_authority"] or 40),
                "isRecommended": bool(r["is_recommended"]),
                "recommendedBy": str(r["recommended_by"] or ""),
                "recommendReason": str(r["recommend_reason"] or ""),
                "isVisionNew": bool(r["is_vision_new"]),
                "isVisionSupplement": bool(r["is_vision_supplement"]),
                "isHumanLocked": bool(r["is_human_locked"]),
            }
            g["values"].append(val_obj)
            if val_obj["isRecommended"]:
                g["recommendedValue"] = val_obj["value"]
                g["recommendedBy"] = val_obj["recommendedBy"]
                g["recommendReason"] = val_obj["recommendReason"]
            if val_obj["isVisionNew"]:
                g["hasVisionAlert"] = True
            if val_obj["isVisionSupplement"]:
                g["hasVisionSupplement"] = True
            if val_obj["isHumanLocked"]:
                g["isHumanLocked"] = True

        attr_list = []
        for g in grouped.values():
            g["hasConflict"] = len(g["values"]) >= 2
            g["valueCount"] = len(g["values"])
            attr_list.append(g)
        # Sort: vision alerts first -> multi-value conflicts -> normal single-value attributes
        attr_list.sort(key=lambda a: (0 if a["hasVisionAlert"] else (1 if a["hasConflict"] else 2), a["attrName"]))

        return {
            "id": str(ent["id"]),
            "profileId": str(ent["profile_id"]),
            "category": str(ent["category"]),
            "brand": str(ent["brand"]),
            "normBrand": str(ent["norm_brand"]),
            "modelCode": str(ent["model_code"]),
            "normModel": str(ent["norm_model"]),
            "isPendingModel": str(ent["norm_model"]) == PENDING_NORM_MODEL,
            "variantLabel": str(ent["variant_label"]),
            "repRecordId": str(ent["rep_record_id"]),
            "repImageUrl": str(ent["rep_image_url"]),
            "refImages": enriched_refs,
            "sourceRecordCount": int(ent["source_record_count"] or 0),
            "evidenceGrade": str(ent["evidence_grade"] or "D"),
            "status": str(ent["status"] or "active"),
            "visionSummary": str(ent["vision_summary"] or ""),
            "searchSources": _jload(ent["search_sources_json"], []),
            "searchNote": str(ent["search_note"] or ""),
            "visionAuditNote": str(ent["vision_audit_note"] or ""),
            "hasMultiValueConflict": bool(ent["has_multi_value_conflict"]),
            "hasVisionAlert": bool(ent["has_vision_alert"]),
            "attributes": attr_list,
            "sourceRecords": [
                {
                    "id": str(s["id"]),
                    "sourceDataset": str(s["source_dataset"]),
                    "sourceRecordId": str(s["source_record_id"]),
                    "rawTitle": str(s["raw_title"]),
                    "imageUrl": str(s["image_url"]),
                    "rawModelCode": str(s["raw_model_code"]),
                    "resolvedModelCode": str(s["resolved_model_code"]),
                    "modelResolutionSource": str(s["model_resolution_source"]),
                    "modelRecoveryNote": str(s["model_recovery_note"]),
                    "candidateModels": _jload(s["candidate_models_json"], []),
                    "sourceClues": _jload(s["source_clues_json"], {}),
                    "skuFields": _jload(s["sku_fields_json"], {}),
                    "visualGroupReason": str(s["visual_group_reason"]),
                    "isRep": str(s["id"]) == str(ent["rep_record_id"]),
                }
                for s in src_rows
            ],
            "siblingEntities": [
                {
                    "id": str(sb["id"]),
                    "variantLabel": str(sb["variant_label"]),
                    "repImageUrl": str(sb["rep_image_url"]),
                    "sourceRecordCount": int(sb["source_record_count"] or 0),
                    "evidenceGrade": str(sb["evidence_grade"] or "D"),
                    "hasMultiValueConflict": bool(sb["has_multi_value_conflict"]),
                    "hasVisionAlert": bool(sb["has_vision_alert"]),
                    "status": str(sb["status"] or "active"),
                }
                for sb in sib_rows
            ],
            "updatedAt": str(ent["updated_at"]),
        }

    def get_attr_library(
        self,
        profile_id: str,
        *,
        category: str = "",
        norm_brand: str = "",
        norm_model: str = "",
        include_disabled: bool = False,
        q: str = "",
    ) -> dict[str, Any]:
        """Dynamic Attribute Library drill-down across Category / Brand / Model Code!

        When norm_model is provided, automatically splits attributes into:
          - sharedSpecs: attributes where all Standard Products under this model share the same recommended value
          - variantDiffs: attributes where Standard Products under this model diverge (explaining why the model has multiple visual products!)
        """
        where = ["e.profile_id = ?"]
        params: list[Any] = [profile_id]
        if category and category != "all":
            where.append("e.category = ?")
            params.append(category)
        if norm_brand and norm_brand != "all":
            where.append("(e.norm_brand = ? OR e.brand = ?)")
            params.extend([norm_brand, norm_brand])
        if norm_model and norm_model != "all":
            where.append("(e.norm_model = ? OR e.model_code = ?)")
            params.extend([norm_model, norm_model])
        wsql = " AND ".join(where)

        with self._lock, closing(self._connect()) as conn:
            ents = conn.execute(
                f"SELECT id, category, brand, model_code, variant_label, rep_image_url, source_record_count FROM pi_v5_entities e WHERE {wsql}",
                params,
            ).fetchall()
            ent_map = {str(e["id"]): dict(e) for e in ents}
            entity_total = len(ent_map)

            disabled_set: set[tuple[str, str]] = set()
            aliases_map: dict[tuple[str, str], list[str]] = {}
            reg_rows = conn.execute(
                "SELECT category, norm_canonical, aliases_json, disabled FROM pi_v5_attr_registry WHERE profile_id = ?",
                (profile_id,),
            ).fetchall()
            for rr in reg_rows:
                k = (str(rr["category"]), str(rr["norm_canonical"]))
                aliases_map[k] = _jload(rr["aliases_json"], [])
                if int(rr["disabled"]) == 1:
                    disabled_set.add(k)

            av_rows: list[sqlite3.Row] = []
            if ent_map:
                ph = ",".join("?" for _ in ent_map)
                av_rows = conn.execute(
                    f"""
                    SELECT v.*, e.category AS ent_category, e.variant_label AS ent_variant_label
                    FROM pi_v5_entity_attr_values v
                    JOIN pi_v5_entities e ON e.id = v.entity_id
                    WHERE v.entity_id IN ({ph})
                    """,
                    list(ent_map.keys()),
                ).fetchall()

        # Aggregate per attribute name
        agg: dict[str, dict[str, Any]] = {}
        per_attr_ent_vals: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
        q_low = q.strip().lower()

        for r in av_rows:
            ecat = str(r["ent_category"])
            nan = str(r["norm_attr_name"])
            is_dis = (ecat, nan) in disabled_set
            if is_dis and not include_disabled:
                continue
            an = str(r["attr_name"])
            val = str(r["value"])
            if q_low and q_low not in an.lower() and q_low not in val.lower():
                continue

            entry = agg.setdefault(nan, {
                "attrName": an,
                "normAttrName": nan,
                "disabled": is_dis,
                "aliases": aliases_map.get((ecat, nan), []),
                "entities": set(),
                "multiValueEntities": set(),
                "visionAlertEntities": set(),
                "sourceTypes": defaultdict(int),
                "values": defaultdict(lambda: {"value": "", "entityIds": set(), "recommendedEntityIds": set(), "sourceTypes": defaultdict(int)}),
            })
            eid = str(r["entity_id"])
            entry["entities"].add(eid)
            if int(r["is_vision_new"]) == 1:
                entry["visionAlertEntities"].add(eid)
            srcs = _jload(r["sources_json"], [])
            for s in srcs:
                entry["sourceTypes"][str(s.get("type") or "source_db")] += 1

            nv = str(r["norm_value"])
            vo = entry["values"][nv]
            if not vo["value"]:
                vo["value"] = val
            vo["entityIds"].add(eid)
            if int(r["is_recommended"]) == 1:
                vo["recommendedEntityIds"].add(eid)
            for s in srcs:
                vo["sourceTypes"][str(s.get("type") or "source_db")] += 1

            per_attr_ent_vals[nan][eid].append({
                "value": val,
                "normValue": nv,
                "isRecommended": bool(r["is_recommended"]),
                "variantLabel": str(r["ent_variant_label"] or ""),
            })

        attributes_out = []
        shared_specs = []
        variant_diffs = []
        is_model_scope = bool(norm_model and norm_model != "all")

        for nan, entry in agg.items():
            ent_vals = per_attr_ent_vals[nan]
            for eid, vlist in ent_vals.items():
                if len(vlist) >= 2:
                    entry["multiValueEntities"].add(eid)

            val_list = sorted(
                (
                    {
                        "value": v["value"],
                        "entityCount": len(v["entityIds"]),
                        "recommendedCount": len(v["recommendedEntityIds"]),
                        "sourceTypes": dict(v["sourceTypes"]),
                        "entityIds": sorted(v["entityIds"]),
                    }
                    for v in entry["values"].values()
                ),
                key=lambda x: (-x["recommendedCount"], -x["entityCount"], x["value"]),
            )
            ecnt = len(entry["entities"])
            attr_card = {
                "attrName": entry["attrName"],
                "normAttrName": nan,
                "disabled": entry["disabled"],
                "aliases": entry["aliases"],
                "entityCount": ecnt,
                "coveragePct": round((ecnt / entity_total) * 100.0, 1) if entity_total else 0.0,
                "distinctValueCount": len(val_list),
                "multiValueEntityCount": len(entry["multiValueEntities"]),
                "visionAlertCount": len(entry["visionAlertEntities"]),
                "sourceTypes": dict(entry["sourceTypes"]),
                "values": val_list[:40],
            }
            attributes_out.append(attr_card)

            if is_model_scope and entity_total >= 1:
                rec_vals_by_ent = {}
                for eid, vlist in ent_vals.items():
                    rec = next((x for x in vlist if x["isRecommended"]), vlist[0])
                    rec_vals_by_ent[eid] = rec
                distinct_recs = {x["normValue"] for x in rec_vals_by_ent.values()}
                if entity_total >= 2 and len(distinct_recs) >= 2:
                    variant_diffs.append({
                        **attr_card,
                        "byEntity": [
                            {
                                "entityId": eid,
                                "variantLabel": ent_map[eid]["variant_label"],
                                "repImageUrl": ent_map[eid]["rep_image_url"],
                                "value": rec["value"],
                            }
                            for eid, rec in rec_vals_by_ent.items()
                        ],
                    })
                elif len(distinct_recs) == 1:
                    shared_val = next(iter(rec_vals_by_ent.values()))["value"]
                    shared_specs.append({
                        **attr_card,
                        "sharedValue": shared_val,
                    })

        attributes_out.sort(key=lambda a: (-a["entityCount"], -a["multiValueEntityCount"], a["attrName"]))
        shared_specs.sort(key=lambda a: (-a["entityCount"], a["attrName"]))
        variant_diffs.sort(key=lambda a: (-a["distinctValueCount"], a["attrName"]))

        return {
            "scope": {
                "category": category or "all",
                "normBrand": norm_brand or "all",
                "normModel": norm_model or "all",
                "entityCount": entity_total,
                "isModelScope": is_model_scope,
            },
            "totalAttributes": len(attributes_out),
            "attributes": attributes_out,
            "sharedSpecs": shared_specs,
            "variantDiffs": variant_diffs,
            "entitiesInScope": [
                {
                    "id": e["id"],
                    "brand": e["brand"],
                    "modelCode": e["model_code"],
                    "variantLabel": e["variant_label"],
                    "repImageUrl": e["rep_image_url"],
                    "sourceRecordCount": e["source_record_count"],
                }
                for e in ent_map.values()
            ] if is_model_scope else [],
        }
