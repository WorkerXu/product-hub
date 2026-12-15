"""Offline single-process evaluation & scale benchmark runner for Product Hub (`product_intel`).

Features:
- Loads records from:
  1. Local JSONL export (`--records-jsonl`), optionally filtered by `--record-ids` or `--dataset`/`--limit`.
  2. Local store directory (`--source-store-dir`, read-only SQLite or configured MySQL/PG).
  3. Read-only `ssh india` MySQL query via `/opt/product-hub/.venv/bin/python` using
     `backend.db_adapter.load_storage_config` + a `READ ONLY` transaction (never constructs
     `DesktopStore`, never triggers DB initialization or shared module materialization), with
     remote MySQL `timeout_sec` set to 900.
- Runs the complete v3 pipeline (Extraction -> Normalization -> Grouping -> Ledger)
  in a single process using either:
  - `replay`: offline SQLite cassette replay (zero network/GPU calls)
  - `mock`: deterministic schema-driven CPU mock model (zero network/GPU calls)
- Writes ALL output state strictly into an isolated temporary SQLite directory,
  never touching production databases.
- Emits structured JSON metrics for attr-spec S3, S4, and S5:
  - S3: per-32-item-chunk grouping + ledger CPU & wall latency (p50, p95, max, trend vs total groups)
  - S4: total CPU & wall time across N records
  - S5: single-page group-list pagination latency (`list_groups` + `count_groups`) at final group count
"""

from __future__ import annotations

import argparse
import asyncio
import base64
from contextlib import closing
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any, Iterable, Iterator, Literal

import httpx

from product_intel.llm_replay import ENV_LLM_REPLAY_DB
from product_intel.mock_model import MockModelTransport, synthetic_image_response
from product_intel.model_client import ModelClient
from product_intel.replay_bundle import (
    REPLAY_BUNDLE_FORMAT_VERSION,
    ReplayBundle,
    ReplayIntegrityError,
    ReplayOfflineGuardError,
    is_replay_bundle_v2_path,
    sha256_json,
)
from product_intel.schemas import DEFAULT_MODEL_SETTINGS
from product_intel.service import ProductIntelService, extract_text_and_images_from_record
from product_intel.store import ProductIntelStore
from product_intel.v3_engine import run_batch_v3
from product_intel.v4_engine import _check_visual_run, _compact_v4_semantic_result, run_batch_v4, v4_input
from product_intel.v4_visual_completion import visual_protocol
from product_intel.v4_export import (
    export_v4_group_index_from_sqlite,
    export_v4_predictions_jsonl,
    result_to_prediction_record,
    validate_v4_prediction_record,
)
from product_intel.v4_m2_release import CompiledM2Release, load_m2_release
from product_intel.v4_fault_injection import (
    A11_FAULT_TYPES,
    FaultInjectingImageTransport,
    FaultInjectingModelClient,
    FaultInjectingTransport,
    V4FaultController,
    V4FaultPlan,
    build_a11_fault_plan,
    load_v4_fault_plan,
)
from product_intel.v4_profile import (
    DEFAULT_V4_PROFILE_DIR,
    import_v4_bundle_to_store,
    load_v4_bundle_from_dir,
)
from product_intel.v4_scale_bench import (
    collect_runtime_environment,
    measure_s5_pagination_fastapi,
    run_s3_tier_benchmark_v4,
    seed_v4_scale_groups_db,
    v4_gc_frozen_scope,
)

EvalMode = Literal["replay", "mock", "record"]

_FORBIDDEN_PROD_DIRS = frozenset({
    "/opt/product-hub/data",
    "/root/attr-sealed",
    "/root/attr-eval",
})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(float(ordered[0]), 3)
    k = (len(ordered) - 1) * (float(pct) / 100.0)
    lo = int(math.floor(k))
    hi = min(len(ordered) - 1, int(math.ceil(k)))
    if lo == hi:
        return round(float(ordered[lo]), 3)
    frac = k - lo
    return round(float(ordered[lo] + (ordered[hi] - ordered[lo]) * frac), 3)


def _summarize_ms(values: list[float]) -> dict[str, float]:
    if not values:
        return {"count": 0, "min": 0.0, "mean": 0.0, "p50": 0.0, "p95": 0.0, "p99": 0.0, "max": 0.0}
    return {
        "count": len(values),
        "min": round(float(min(values)), 3),
        "mean": round(float(sum(values) / len(values)), 3),
        "p50": _percentile(values, 50.0),
        "p95": _percentile(values, 95.0),
        "p99": _percentile(values, 99.0),
        "max": round(float(max(values)), 3),
    }


def _ols_slope(xs: list[float], ys: list[float]) -> float:
    """Compute ordinary-least-squares linear slope dy/dx (returns 0.0 if degenerate)."""
    n = len(xs)
    if n < 2 or len(ys) != n:
        return 0.0
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    den = sum((x - mx) ** 2 for x in xs)
    if den <= 1e-12:
        return 0.0
    return float(num / den)


def load_record_ids_json(path: str | Path) -> list[str]:
    """Load record IDs from a JSON file (`["id1", ...]`, `{"recordIds": [...]}`, or `[{"id": ...}]`)."""
    raw = json.loads(Path(path).expanduser().resolve().read_text(encoding="utf-8"))
    items: Any = raw
    if isinstance(raw, dict):
        for key in ("recordIds", "record_ids", "ids", "records"):
            if key in raw and isinstance(raw[key], list):
                items = raw[key]
                break
        else:
            raise ValueError(f"Unsupported record IDs JSON object in {path}; expected a list or 'recordIds' key.")
    if not isinstance(items, list):
        raise ValueError(f"Record IDs file {path} must contain a JSON list.")
    out: list[str] = []
    seen: set[str] = set()
    for entry in items:
        if isinstance(entry, dict):
            rid = str(entry.get("id") or entry.get("recordId") or entry.get("record_id") or "").strip()
        else:
            rid = str(entry or "").strip()
        if rid and rid not in seen:
            seen.add(rid)
            out.append(rid)
    return out


def _extract_record_id(raw: dict[str, Any], *, allow_record_key: bool = False) -> str:
    keys = ("id", "recordId", "record_id", "record_key") if allow_record_key else ("id", "recordId", "record_id")
    for key in keys:
        val = raw.get(key)
        if val is None or isinstance(val, bool):
            continue
        s = str(val).strip()
        if s:
            return s
    return ""


def _extract_dataset_name(raw: dict[str, Any]) -> str:
    for key in ("datasetName", "dataset_name", "sourceDataset", "source_dataset"):
        val = raw.get(key)
        if val is None or isinstance(val, bool):
            continue
        s = str(val).strip()
        if s:
            return s
    return ""


def _normalize_record_entry(
    raw: dict[str, Any],
    idx: int,
    *,
    require_id: bool = False,
) -> dict[str, Any]:
    extra: dict[str, Any] = {}
    for key in ("ruleId", "cacheRefs", "effectiveImages", "effectiveBinding"):
        if key in raw:
            extra[key] = raw[key]
    if isinstance(raw.get("images"), list):
        extra["images"] = [str(x).strip() for x in raw["images"] if str(x or "").strip()]
    raw_exp_shas = raw.get("expectedImageSha256ByIndex")
    if raw_exp_shas is None:
        raw_exp_shas = raw.get("expected_image_sha256_by_index")
    if isinstance(raw_exp_shas, dict):
        extra["expectedImageSha256ByIndex"] = {
            int(k): str(v).strip()
            for k, v in raw_exp_shas.items()
            if v is not None and str(v).strip()
        }
    if isinstance(raw.get("text"), str) and raw.get("text"):
        extra["text"] = str(raw["text"])

    if "payload" in raw and isinstance(raw["payload"], dict):
        rec_id = _extract_record_id(raw, allow_record_key=False)
        if not rec_id:
            if require_id:
                raise ValueError(
                    f"Input record at index {idx} is missing required id (expected 'id', 'recordId', or 'record_id')."
                )
            rec_id = f"rec_{idx}"
        ds = _extract_dataset_name(raw)
        return {"id": rec_id, "datasetName": ds, "payload": raw["payload"], **extra}

    if "payload_json" in raw and isinstance(raw["payload_json"], str):
        rec_id = _extract_record_id(raw, allow_record_key=False)
        if not rec_id:
            if require_id:
                raise ValueError(
                    f"Input record at index {idx} is missing required id (expected 'id', 'recordId', or 'record_id')."
                )
            rec_id = f"rec_{idx}"
        ds = _extract_dataset_name(raw)
        return {"id": rec_id, "datasetName": ds, "payload": json.loads(raw["payload_json"]), **extra}

    rec_id = _extract_record_id(raw, allow_record_key=True)
    if not rec_id:
        if require_id:
            raise ValueError(
                f"Input record at index {idx} is missing required id (expected 'id', 'recordId', or 'record_id')."
            )
        rec_id = f"rec_{idx}"
    ds = _extract_dataset_name(raw)
    return {"id": rec_id, "datasetName": ds, "payload": raw, **extra}


def _normalize_and_validate_records(
    records: list[dict[str, Any]],
    *,
    require_id: bool,
) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, rec in enumerate(records):
        if not isinstance(rec, dict):
            raise ValueError(f"Input record at index {idx} must be a JSON object, got {type(rec).__name__}.")
        norm = _normalize_record_entry(rec, idx, require_id=require_id)
        rid = norm["id"]
        if rid in seen_ids:
            raise ValueError(f"Duplicate record id '{rid}' in input records (index {idx}).")
        seen_ids.add(rid)
        normalized.append(norm)
    return normalized


def load_records_from_jsonl(
    path: str | Path,
    *,
    record_ids: list[str] | None = None,
    dataset: str | None = None,
    limit: int | None = None,
    require_id: bool = False,
) -> list[dict[str, Any]]:
    """Read normalized emitted records from a local JSONL file."""
    src = Path(path).expanduser().resolve()
    if record_ids is not None:
        seen_req: set[str] = set()
        for rid in record_ids:
            if rid in seen_req:
                raise ValueError(f"Duplicate record id '{rid}' in record_ids filter.")
            seen_req.add(rid)
    id_set = set(record_ids) if record_ids is not None else None
    ds_filter = str(dataset or "").strip() or None
    records_by_id: dict[str, dict[str, Any]] = {}
    seen_ids: set[str] = set()
    ordered: list[dict[str, Any]] = []

    with src.open("r", encoding="utf-8") as fh:
        for idx, line in enumerate(fh):
            s = line.strip()
            if not s:
                continue
            obj = json.loads(s)
            if not isinstance(obj, dict):
                continue
            rec = _normalize_record_entry(obj, idx, require_id=require_id)
            if ds_filter and rec["datasetName"] and rec["datasetName"] != ds_filter:
                continue
            rid = rec["id"]
            if rid in seen_ids:
                raise ValueError(f"Duplicate record id '{rid}' in {src} (line {idx + 1}).")
            seen_ids.add(rid)
            if id_set is not None:
                if rid not in id_set:
                    continue
                records_by_id[rid] = rec
            else:
                ordered.append(rec)
                if limit is not None and limit > 0 and len(ordered) >= limit:
                    break

    if id_set is not None and record_ids is not None:
        ordered = [records_by_id[rid] for rid in record_ids if rid in records_by_id]
        if limit is not None and limit > 0:
            ordered = ordered[:limit]
    return ordered


def iter_record_chunks_from_jsonl(
    path: str | Path,
    *,
    record_ids: list[str] | None = None,
    dataset: str | None = None,
    limit: int | None = None,
    chunk_size: int = 32,
    require_id: bool = False,
) -> Iterator[list[dict[str, Any]]]:
    """Stream normalized records from JSONL in chunks of `chunk_size` (O(chunk_size) RAM in order)."""
    src = Path(path).expanduser().resolve()
    cap = max(1, int(chunk_size))
    ds_filter = str(dataset or "").strip() or None
    lim = int(limit) if limit is not None and int(limit) > 0 else None

    if record_ids is not None:
        seen_req: set[str] = set()
        for rid in record_ids:
            if rid in seen_req:
                raise ValueError(f"Duplicate record id '{rid}' in record_ids filter.")
            seen_req.add(rid)
        req_list = list(record_ids[:lim]) if lim is not None else list(record_ids)
        id_set = set(req_list)
        next_idx = 0
        pending: dict[str, dict[str, Any]] = {}
        seen_ids: set[str] = set()
        buf: list[dict[str, Any]] = []

        with src.open("r", encoding="utf-8") as fh:
            for idx, line in enumerate(fh):
                s = line.strip()
                if not s:
                    continue
                obj = json.loads(s)
                if not isinstance(obj, dict):
                    continue
                rec = _normalize_record_entry(obj, idx, require_id=require_id)
                if ds_filter and rec["datasetName"] and rec["datasetName"] != ds_filter:
                    continue
                rid = rec["id"]
                if rid in seen_ids:
                    raise ValueError(f"Duplicate record id '{rid}' in {src} (line {idx + 1}).")
                seen_ids.add(rid)
                if rid not in id_set:
                    continue
                if next_idx < len(req_list) and rid == req_list[next_idx]:
                    buf.append(rec)
                    next_idx += 1
                    while next_idx < len(req_list) and req_list[next_idx] in pending:
                        buf.append(pending.pop(req_list[next_idx]))
                        next_idx += 1
                    while len(buf) >= cap:
                        yield buf[:cap]
                        buf = buf[cap:]
                else:
                    pending[rid] = rec

        # Emit any remaining matched records in exact `record_ids` order (skipping IDs absent from JSONL)
        while next_idx < len(req_list):
            rec_p = pending.pop(req_list[next_idx], None)
            next_idx += 1
            if rec_p is not None:
                buf.append(rec_p)
                if len(buf) >= cap:
                    yield buf[:cap]
                    buf = buf[cap:]
        if buf:
            yield buf
        return

    seen_ids = set()
    buf = []
    emitted = 0
    with src.open("r", encoding="utf-8") as fh:
        for idx, line in enumerate(fh):
            s = line.strip()
            if not s:
                continue
            obj = json.loads(s)
            if not isinstance(obj, dict):
                continue
            rec = _normalize_record_entry(obj, idx, require_id=require_id)
            if ds_filter and rec["datasetName"] and rec["datasetName"] != ds_filter:
                continue
            rid = rec["id"]
            if rid in seen_ids:
                raise ValueError(f"Duplicate record id '{rid}' in {src} (line {idx + 1}).")
            seen_ids.add(rid)
            buf.append(rec)
            emitted += 1
            if len(buf) >= cap:
                yield buf
                buf = []
            if lim is not None and emitted >= lim:
                break
    if buf:
        yield buf


def _iter_normalized_chunks(
    records: Iterable[dict[str, Any]],
    *,
    chunk_size: int = 32,
    require_id: bool = False,
) -> Iterator[list[dict[str, Any]]]:
    cap = max(1, int(chunk_size))
    seen_ids: set[str] = set()
    buf: list[dict[str, Any]] = []
    for idx, rec in enumerate(records):
        if not isinstance(rec, dict):
            raise ValueError(f"Input record at index {idx} must be a JSON object, got {type(rec).__name__}.")
        norm = _normalize_record_entry(rec, idx, require_id=require_id)
        rid = norm["id"]
        if rid in seen_ids:
            raise ValueError(f"Duplicate record id '{rid}' in input records (index {idx}).")
        seen_ids.add(rid)
        buf.append(norm)
        if len(buf) >= cap:
            yield buf
            buf = []
    if buf:
        yield buf


def _open_readonly_emitted_connection(
    data_dir: str | Path,
    *,
    timeout_sec: int = 900,
    local_only: bool = False,
) -> tuple[Any, str]:
    """Open a strictly read-only DBConnection for `emitted_records` without constructing DesktopStore.

    Never runs DDL/migrations, never commits, never creates files, and never materializes shared modules.
    """
    import backend.db_adapter as dba

    resolved_dir = Path(data_dir).expanduser().resolve()
    cfg = dba.load_storage_config(resolved_dir)
    adapter = dba.DatabaseAdapter(resolved_dir, cfg)
    tbl = adapter.t("emitted_records")
    engine = adapter.engine

    if engine == "sqlite":
        db_path = resolved_dir / "desktop.db"
        if not db_path.is_file():
            raise FileNotFoundError(f"Local desktop.db not found at {db_path}")
        uri = f"{db_path.as_uri()}?mode=ro"
        raw_conn = sqlite3.connect(uri, uri=True, timeout=30.0)
        raw_conn.row_factory = sqlite3.Row
        raw_conn.execute("PRAGMA query_only = ON;")
        return dba.DBConnection(raw_conn, engine="sqlite"), tbl

    if local_only:
        raise ReplayOfflineGuardError("Replay requires a local SQLite source or frozen inputs")
    raw_conn = dba._open_remote_connection(cfg, timeout_sec=max(int(timeout_sec), 15))
    conn = dba.DBConnection(raw_conn, engine=engine)
    try:
        if engine == "mysql":
            conn.execute("SET SESSION TRANSACTION READ ONLY")
            conn.execute("START TRANSACTION READ ONLY")
        elif engine == "postgresql":
            conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
            conn.execute("START TRANSACTION READ ONLY")
    except Exception:
        conn.close()
        raise
    return conn, tbl


def load_records_from_local_store(
    store_dir: str | Path,
    *,
    record_ids: list[str] | None = None,
    dataset: str | None = None,
    limit: int | None = None,
    timeout_sec: int = 900,
    local_only: bool = False,
) -> list[dict[str, Any]]:
    """Read emitted records read-only from a local store directory without constructing DesktopStore."""
    from backend.store import DesktopStore

    conn, tbl = _open_readonly_emitted_connection(store_dir, timeout_sec=timeout_sec, local_only=local_only)
    out: list[dict[str, Any]] = []
    try:
        # Old read-only snapshots may only have the original five columns.
        cols = {c[0] for c in conn.execute(f"SELECT * FROM {tbl} WHERE 1=0")._cur.description}
        fields = ", ".join(k for k in ("id", "dataset_name", "payload_json", "rule_id", "cache_refs_json") if k in cols)

        def unpack(row):
            result = dict(id=str(row["id"]), datasetName=str(row["dataset_name"] or ""),
                          payload=json.loads(row["payload_json"]))
            if "rule_id" in cols:
                result["ruleId"] = row["rule_id"]
            if "cache_refs_json" in cols:
                result["cacheRefs"] = DesktopStore._parse_cache_refs(row["cache_refs_json"])
            return result

        if record_ids is not None:
            found: dict[str, dict[str, Any]] = {}
            for start in range(0, len(record_ids), 400):
                chunk = record_ids[start : start + 400]
                ph = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT {fields} FROM {tbl} WHERE id IN ({ph})",
                    chunk,
                ).fetchall()
                for row in rows:
                    found[str(row["id"])] = unpack(row)
            out = [found[rid] for rid in record_ids if rid in found]
            if limit is not None and limit > 0:
                out = out[:limit]
            return out

        clauses: list[str] = []
        params: list[Any] = []
        if dataset:
            clauses.append("dataset_name = ?")
            params.append(dataset.strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        lim_sql = ""
        if limit is not None and limit > 0:
            lim_sql = " LIMIT ?"
            params.append(int(limit))
        rows = conn.execute(
            f"SELECT {fields} FROM {tbl} {where} ORDER BY emitted_at ASC, record_index ASC, id ASC{lim_sql}",
            params,
        ).fetchall()
        for row in rows:
            out.append(unpack(row))
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
        conn.close()
    return out


def parse_dataset_specs(
    *,
    dataset: str | None = None,
    limit: int | None = None,
    dataset_spec: str | None = None,
) -> list[tuple[str, int]]:
    """Parse `--dataset NAME --limit N` or `--dataset-spec ds1:n1,ds2:n2` into `[(dataset, limit), ...]`."""
    specs: list[tuple[str, int]] = []
    if dataset_spec:
        for part in dataset_spec.split(","):
            s = part.strip()
            if not s:
                continue
            if ":" not in s:
                raise ValueError(f"Invalid dataset spec '{s}'; expected format 'dataset_name:count'.")
            ds_name, raw_n = s.rsplit(":", 1)
            n = int(raw_n.strip())
            if n <= 0:
                raise ValueError(f"Dataset count must be > 0 in '{s}'.")
            specs.append((ds_name.strip(), n))
    elif dataset:
        n = int(limit or 0)
        if n <= 0:
            raise ValueError("--limit must be > 0 when using --dataset.")
        specs.append((dataset.strip(), n))
    return specs


_INDIA_READONLY_FETCH_SCRIPT = r"""
import json, sqlite3, sys
from pathlib import Path
import backend.db_adapter as dba

req = json.loads(sys.stdin.read())
data_dir = Path(req["data_dir"]).expanduser().resolve()
t_sec = max(int(req.get("timeout_sec") or 900), 15)
cfg = dba.load_storage_config(data_dir)
adapter = dba.DatabaseAdapter(data_dir, cfg)
tbl = adapter.t("emitted_records")
engine = adapter.engine
out = sys.stdout
cat_filter = set(req.get("category_filter") or [])

def _matches_cat(payload_obj):
    if not cat_filter:
        return True
    if not isinstance(payload_obj, dict):
        return False
    c1 = str(payload_obj.get("category_name") or "").strip()
    c2 = str(payload_obj.get("parent_category_name") or "").strip()
    return (c1 in cat_filter) or (c2 in cat_filter)

if engine == "sqlite":
    db_path = data_dir / "desktop.db"
    if not db_path.is_file():
        raise FileNotFoundError(f"Local desktop.db not found at {db_path}")
    raw_conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=30.0)
    raw_conn.row_factory = sqlite3.Row
    raw_conn.execute("PRAGMA query_only = ON;")
    conn = dba.DBConnection(raw_conn, engine="sqlite")
else:
    raw_conn = dba._open_remote_connection(cfg, timeout_sec=t_sec)
    conn = dba.DBConnection(raw_conn, engine=engine)
    try:
        if engine == "mysql":
            conn.execute("SET SESSION TRANSACTION READ ONLY")
            conn.execute("START TRANSACTION READ ONLY")
        elif engine == "postgresql":
            conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
            conn.execute("START TRANSACTION READ ONLY")
    except Exception:
        conn.close()
        raise

try:
    cols = {c[0] for c in conn.execute(f"SELECT * FROM {tbl} WHERE 1=0")._cur.description}
    fields = ", ".join(k for k in ("id","dataset_name","payload_json","rule_id","cache_refs_json") if k in cols)

    def unpack(row, payload):
        result = dict(id=str(row["id"]), datasetName=str(row["dataset_name"] or ""), payload=payload)
        if "rule_id" in cols:
            result["ruleId"] = row["rule_id"]
        if "cache_refs_json" in cols:
            try:
                refs = json.loads(row["cache_refs_json"] or "[]")
            except (TypeError, ValueError):
                refs = []
            result["cacheRefs"] = [v for v in refs if isinstance(v, dict) and v.get("key")] if isinstance(refs, list) else []
        return result

    rids = req.get("record_ids") or []
    if rids:
        found = {}
        for i in range(0, len(rids), 400):
            chunk = rids[i:i+400]
            ph = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"SELECT {fields} FROM {tbl} WHERE id IN ({ph})",
                chunk,
            ).fetchall()
            for r in rows:
                found[str(r["id"])] = unpack(r, json.loads(r["payload_json"]))
        for rid in rids:
            rec = found.get(rid)
            if rec is not None:
                out.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
        out.flush()
    else:
        for ds_name, limit_n in (req.get("dataset_specs") or []):
            emitted = 0
            cur_ts = None
            cur_ridx = None
            cur_id = None
            page_sz = 2000
            cat_like_sql = ""
            cat_like_params = []
            if cat_filter:
                like_clauses = ["payload_json LIKE ?" for _ in cat_filter]
                cat_like_sql = " AND (" + " OR ".join(like_clauses) + ")"
                cat_like_params = [f"%{c}%" for c in sorted(cat_filter)]
            while emitted < limit_n:
                fetch_n = min(page_sz, limit_n - emitted) if not cat_filter else page_sz
                if cur_ts is None:
                    rows = conn.execute(
                        f"SELECT {fields}, emitted_at, record_index "
                        f"FROM {tbl} WHERE dataset_name = ?{cat_like_sql} "
                        f"ORDER BY emitted_at ASC, record_index ASC, id ASC LIMIT ?",
                        (ds_name, *cat_like_params, fetch_n),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        f"SELECT {fields}, emitted_at, record_index "
                        f"FROM {tbl} WHERE dataset_name = ? AND emitted_at >= ? "
                        f"AND (emitted_at > ? OR (emitted_at = ? AND (record_index > ? OR (record_index = ? AND id > ?))))"
                        f"{cat_like_sql} "
                        f"ORDER BY emitted_at ASC, record_index ASC, id ASC LIMIT ?",
                        (ds_name, cur_ts, cur_ts, cur_ts, cur_ridx, cur_ridx, cur_id, *cat_like_params, fetch_n),
                    ).fetchall()
                if not rows:
                    break
                for r in rows:
                    cur_ts = str(r["emitted_at"])
                    cur_ridx = int(r["record_index"] or 0)
                    cur_id = str(r["id"])
                    payload_obj = json.loads(r["payload_json"])
                    if not _matches_cat(payload_obj):
                        continue
                    rec = unpack(r, payload_obj)
                    out.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
                    emitted += 1
                    if emitted >= limit_n:
                        break
                out.flush()
                if len(rows) < fetch_n:
                    break
finally:
    try:
        conn.rollback()
    except Exception:
        pass
    conn.close()
"""


def fetch_records_from_india_ssh(
    *,
    record_ids: list[str] | None = None,
    dataset_specs: list[tuple[str, int]] | None = None,
    export_jsonl_path: str | Path | None = None,
    ssh_host: str = "india",
    remote_python: str = "/opt/product-hub/.venv/bin/python",
    remote_app_dir: str = "/opt/product-hub",
    remote_data_dir: str = "/opt/product-hub/data",
    mysql_timeout_sec: int = 900,
    category_filter: list[str] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Read-only fetch of emitted records from `india` MySQL via SSH into local JSONL or memory.

    Strictly read-only: loads `storage-config.json` via `backend.db_adapter` and opens a direct
    read-only DB connection (`SET SESSION TRANSACTION READ ONLY` + `START TRANSACTION READ ONLY`
    for MySQL/PostgreSQL, or `?mode=ro` + `PRAGMA query_only = ON` for SQLite) without ever
    instantiating `DesktopStore`, initializing tables, writing files, or materializing shared modules.
    """
    if not record_ids and not dataset_specs:
        raise ValueError("Either record_ids or dataset_specs must be provided to fetch from india.")

    req_cfg = {
        "data_dir": remote_data_dir,
        "timeout_sec": int(mysql_timeout_sec),
        "record_ids": list(record_ids or []),
        "dataset_specs": [[ds, int(n)] for ds, n in (dataset_specs or [])],
        "category_filter": [str(c).strip() for c in (category_filter or []) if str(c).strip()],
    }

    b64_script = base64.b64encode(_INDIA_READONLY_FETCH_SCRIPT.encode("utf-8")).decode("ascii")
    cmd = [
        "ssh",
        ssh_host,
        f"cd {remote_app_dir} && {remote_python} -c \"import base64; exec(base64.b64decode('{b64_script}').decode('utf-8'))\"",
    ]

    export_path = Path(export_jsonl_path).expanduser().resolve() if export_jsonl_path else None
    if export_path is not None:
        export_path.parent.mkdir(parents=True, exist_ok=True)

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    proc.stdin.write(json.dumps(req_cfg, ensure_ascii=False))
    proc.stdin.close()

    records: list[dict[str, Any]] = []
    count = 0
    fh = export_path.open("w", encoding="utf-8") if export_path is not None else None
    try:
        for line in proc.stdout:
            s = line.strip()
            if not s:
                continue
            if fh is not None:
                fh.write(s + "\n")
            else:
                records.append(json.loads(s))
            count += 1
    finally:
        if fh is not None:
            fh.close()

    stderr_txt = proc.stderr.read()
    rc = proc.wait()
    if rc != 0:
        raise RuntimeError(f"SSH fetch from '{ssh_host}' failed (exit={rc}): {stderr_txt.strip()}")

    return records, count


def export_profile_snapshot_from_sqlite(
    sqlite_db_path: str | Path,
    profile_id: str,
) -> dict[str, Any]:
    """Read-only export of profile schema (profile, tree nodes, route anchor groups, attributes, bindings)."""
    db = Path(sqlite_db_path).expanduser().resolve()
    if not db.is_file():
        raise FileNotFoundError(f"Profile SQLite DB not found: {db}")
    uri = f"{db.as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=30.0)) as conn:
        conn.row_factory = sqlite3.Row
        prof = conn.execute("SELECT * FROM pi_profiles WHERE id = ?", (profile_id,)).fetchone()
        if prof is None:
            raise KeyError(f"Profile '{profile_id}' not found in {db}")
        nodes = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM pi_tree_nodes WHERE profile_id = ? ORDER BY sort_order ASC, created_at ASC",
                (profile_id,),
            ).fetchall()
        ]
        route_group_ids = [str(n["route_group_id"]) for n in nodes if n.get("route_group_id")]
        route_groups: dict[str, dict[str, Any]] = {}
        if route_group_ids:
            ph = ",".join("?" for _ in route_group_ids)
            for gr in conn.execute(
                f"SELECT id, attr_code, scope_key, group_code, canonical_name, status FROM pi_attr_groups WHERE id IN ({ph})",
                route_group_ids,
            ).fetchall():
                route_groups[str(gr["id"])] = dict(gr)
        attrs = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM pi_attributes WHERE profile_id = ? AND enabled = 1 ORDER BY node_id ASC, sort_order ASC, code ASC",
                (profile_id,),
            ).fetchall()
        ]
        bindings = [
            dict(r)
            for r in conn.execute(
                "SELECT dataset_name, rule_id, text_fields_json, image_fields_json FROM pi_dataset_bindings WHERE profile_id = ? AND enabled = 1",
                (profile_id,),
            ).fetchall()
        ]
    return {
        "profile": {
            "id": str(prof["id"]),
            "name": str(prof["name"]),
            "description": str(prof["description"] or ""),
            "discoverUndiscovered": bool(prof["discover_undiscovered"]),
        },
        "nodes": nodes,
        "routeGroups": route_groups,
        "attributes": attrs,
        "bindings": [
            {
                "datasetName": str(b["dataset_name"]),
                "ruleId": b["rule_id"],
                "textFields": json.loads(b["text_fields_json"] or "[]"),
                "imageFields": json.loads(b["image_fields_json"] or "[]"),
            }
            for b in bindings
        ],
    }


def export_profile_snapshot_from_india_ssh(
    profile_id: str,
    *,
    ssh_host: str = "india",
    remote_python: str = "/opt/product-hub/.venv/bin/python",
    remote_pi_db: str = "/opt/product-hub/data/product_intel.db",
) -> dict[str, Any]:
    """Read-only export of a profile schema snapshot from `india`'s `product_intel.db` via SSH."""
    remote_script = r"""
import json, sqlite3, sys
from pathlib import Path

req = json.loads(sys.stdin.read())
db = Path(req["db_path"]).resolve()
pid = req["profile_id"]
uri = f"{db.as_uri()}?mode=ro"
conn = sqlite3.connect(uri, uri=True, timeout=30.0)
conn.row_factory = sqlite3.Row
try:
    prof = conn.execute("SELECT * FROM pi_profiles WHERE id = ?", (pid,)).fetchone()
    if prof is None:
        raise SystemExit(f"Profile '{pid}' not found in {db}")
    nodes = [dict(r) for r in conn.execute("SELECT * FROM pi_tree_nodes WHERE profile_id = ? ORDER BY sort_order ASC, created_at ASC", (pid,)).fetchall()]
    rgids = [str(n["route_group_id"]) for n in nodes if n.get("route_group_id")]
    route_groups = {}
    if rgids:
        ph = ",".join("?" for _ in rgids)
        for gr in conn.execute(f"SELECT id, attr_code, scope_key, group_code, canonical_name, status FROM pi_attr_groups WHERE id IN ({ph})", rgids).fetchall():
            route_groups[str(gr["id"])] = dict(gr)
    attrs = [dict(r) for r in conn.execute("SELECT * FROM pi_attributes WHERE profile_id = ? AND enabled = 1 ORDER BY node_id ASC, sort_order ASC, code ASC", (pid,)).fetchall()]
    bindings = [dict(r) for r in conn.execute("SELECT dataset_name, rule_id, text_fields_json, image_fields_json FROM pi_dataset_bindings WHERE profile_id = ? AND enabled = 1", (pid,)).fetchall()]
    out = {
        "profile": {
            "id": str(prof["id"]),
            "name": str(prof["name"]),
            "description": str(prof["description"] or ""),
            "discoverUndiscovered": bool(prof["discover_undiscovered"]),
        },
        "nodes": nodes,
        "routeGroups": route_groups,
        "attributes": attrs,
        "bindings": [
            {
                "datasetName": str(b["dataset_name"]),
                "ruleId": b["rule_id"],
                "textFields": json.loads(b["text_fields_json"] or "[]"),
                "imageFields": json.loads(b["image_fields_json"] or "[]"),
            }
            for b in bindings
        ],
    }
    sys.stdout.write(json.dumps(out, ensure_ascii=False))
finally:
    conn.close()
"""
    b64_script = base64.b64encode(remote_script.encode("utf-8")).decode("ascii")
    proc = subprocess.run(
        [
            "ssh",
            ssh_host,
            f"{remote_python} -c \"import base64; exec(base64.b64decode('{b64_script}').decode('utf-8'))\"",
        ],
        input=json.dumps({"db_path": remote_pi_db, "profile_id": profile_id}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Failed to export profile '{profile_id}' from {ssh_host}: {proc.stderr.strip()}")
    return json.loads(proc.stdout)


def import_profile_snapshot(
    store: ProductIntelStore,
    snapshot: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, dict[str, list[str]]]]:
    """Materialize a profile schema snapshot into a fresh temporary `ProductIntelStore`.

    Returns `(created_profile, bindings_by_dataset)`.
    """
    p_meta = snapshot.get("profile") or {}
    created = store.create_profile(
        name=str(p_meta.get("name") or "Offline Eval Profile"),
        description=str(p_meta.get("description") or ""),
        discover_undiscovered=bool(p_meta.get("discoverUndiscovered", False)),
    )
    pid = created["id"]
    root_node_id = str(created["rootNodeId"])

    raw_nodes = list(snapshot.get("nodes") or [])
    route_groups = snapshot.get("routeGroups") or {}
    raw_attrs = list(snapshot.get("attributes") or [])

    old_to_new_node: dict[str, str] = {}
    root_old = next((n for n in raw_nodes if not n.get("parent_node_id")), None)
    if root_old is not None:
        old_to_new_node[str(root_old["id"])] = root_node_id

    # Upsert root-level attributes first so route_attr_code exists before creating child nodes
    def _upsert_node_attrs(old_nid: str, new_nid: str) -> None:
        for a in raw_attrs:
            if str(a.get("node_id") or "") != old_nid:
                continue
            store.upsert_attribute(
                pid,
                {
                    "nodeId": new_nid,
                    "code": str(a["code"]),
                    "label": str(a.get("label") or a["code"]),
                    "description": str(a.get("description") or ""),
                    "extractionHint": str(a.get("extraction_hint") or ""),
                    "required": bool(a.get("required", False)),
                    "multiValue": bool(a.get("multi_value", False)),
                    "enabled": bool(a.get("enabled", True)),
                    "sortOrder": int(a.get("sort_order") or 0),
                    "valueType": str(a.get("value_type") or "text"),
                    "parseConfig": json.loads(a["parse_config_json"] or "{}") if isinstance(a.get("parse_config_json"), str) else (a.get("parseConfig") or {}),
                    "imagePolicy": str(a.get("image_policy") or "never"),
                    "imageConfig": json.loads(a["image_config_json"] or "{}") if isinstance(a.get("image_config_json"), str) else (a.get("imageConfig") or {}),
                    "extractionStrategy": a.get("extraction_strategy"),
                    "maxGroupsPerCall": int(a.get("max_groups_per_call") or 40),
                    "autoAliasEnabled": bool(a.get("auto_alias_enabled", True)),
                    "autoAliasMaxLen": int(a.get("auto_alias_max_len") or 20),
                    "scopeAttrCodes": json.loads(a["scope_attr_codes_json"] or "[]") if isinstance(a.get("scope_attr_codes_json"), str) else (a.get("scopeAttrCodes") or []),
                    "sourceFieldHints": json.loads(a["source_field_hints_json"] or "[]") if isinstance(a.get("source_field_hints_json"), str) else (a.get("sourceFieldHints") or []),
                    "groupingConfig": json.loads(a["grouping_config_json"] or "{}") if isinstance(a.get("grouping_config_json"), str) else (a.get("groupingConfig") or {}),
                },
            )

    if root_old is not None:
        _upsert_node_attrs(str(root_old["id"]), root_node_id)

    # Create child tree nodes in BFS parent-first order
    pending = [n for n in raw_nodes if n.get("parent_node_id")]
    progressed = True
    while pending and progressed:
        progressed = False
        still_pending = []
        for n in pending:
            old_parent = str(n.get("parent_node_id") or "")
            if old_parent not in old_to_new_node:
                still_pending.append(n)
                continue
            new_parent = old_to_new_node[old_parent]
            rg = route_groups.get(str(n.get("route_group_id") or "")) or {}
            canon_name = str(rg.get("canonical_name") or n.get("name") or "").strip()
            created_node = store.create_tree_node(
                pid,
                parent_node_id=new_parent,
                name=str(n.get("name") or canon_name),
                route_attr_code=str(n.get("route_attr_code") or "category"),
                new_group_canonical_name=canon_name,
                route_scope_key=str(rg.get("scope_key") or n.get("route_scope_key") or ""),
                disabled_attr_codes=json.loads(n["disabled_attr_codes_json"] or "[]") if isinstance(n.get("disabled_attr_codes_json"), str) else [],
                sort_order=int(n.get("sort_order") or 0),
                enabled=bool(n.get("enabled", True)),
            )
            old_to_new_node[str(n["id"])] = created_node["id"]
            _upsert_node_attrs(str(n["id"]), created_node["id"])
            progressed = True
        pending = still_pending

    bindings_by_ds: dict[str, dict[str, list[str]]] = {}
    for b in snapshot.get("bindings") or []:
        ds = str(b.get("datasetName") or "").strip()
        if ds:
            bindings_by_ds[ds] = {
                "textFields": [str(x) for x in (b.get("textFields") or []) if str(x).strip()],
                "imageFields": [str(x) for x in (b.get("imageFields") or []) if str(x).strip()],
            }

    return store.get_profile(pid), bindings_by_ds


def _guard_temp_work_dir(work_dir: Path, *, allow_existing: bool = False) -> None:
    resolved = work_dir.resolve()
    for forbidden in _FORBIDDEN_PROD_DIRS:
        f_path = Path(forbidden).resolve()
        if resolved == f_path or f_path in resolved.parents:
            raise ValueError(f"Refusing to write offline eval output into protected path: {resolved}")
    if (resolved / "storage-config.json").exists() or (resolved / "desktop.db").exists():
        raise ValueError(f"Refusing to use existing Product Hub data directory as offline work_dir: {resolved}")
    if not allow_existing and (resolved / "product_intel.db").exists():
        raise ValueError(
            f"work_dir already contains product_intel.db: {resolved}. "
            "Pass a fresh directory or --allow-existing-work-dir."
        )


def _measure_s5_pagination(
    store: ProductIntelStore,
    profile_id: str,
    *,
    final_group_count: int,
    group_counts_by_attr: dict[str, int],
    page_size: int = 50,
    trials: int = 10,
) -> dict[str, Any]:
    """Measure single-page `/groups` pagination latency (`list_groups` + `count_groups`) at final group count."""

    def _bench_case(*, attr_code: str | None, offset: int) -> dict[str, Any]:
        list_ms_all: list[float] = []
        count_ms_all: list[float] = []
        total_ms_all: list[float] = []
        returned_n = 0
        reported_total = 0

        for _ in range(max(1, trials)):
            t0 = time.perf_counter()
            groups = store.list_groups(
                profile_id=profile_id,
                attr_code=attr_code,
                exclude_merged=True,
                include_aliases=True,
                limit=page_size,
                offset=offset,
            )
            t1 = time.perf_counter()
            total = store.count_groups(
                profile_id=profile_id,
                attr_code=attr_code,
                exclude_merged=True,
            )
            t2 = time.perf_counter()
            list_ms_all.append((t1 - t0) * 1000.0)
            count_ms_all.append((t2 - t1) * 1000.0)
            total_ms_all.append((t2 - t0) * 1000.0)
            returned_n = len(groups)
            reported_total = total

        warm_list = list_ms_all[1:] if len(list_ms_all) > 1 else list_ms_all
        warm_count = count_ms_all[1:] if len(count_ms_all) > 1 else count_ms_all
        warm_total = total_ms_all[1:] if len(total_ms_all) > 1 else total_ms_all

        return {
            "attrCode": attr_code,
            "limit": page_size,
            "offset": offset,
            "trials": len(total_ms_all),
            "returnedGroups": returned_n,
            "reportedTotal": reported_total,
            "coldTotalMs": round(total_ms_all[0], 3),
            "listGroupsMs": _summarize_ms(warm_list),
            "countGroupsMs": _summarize_ms(warm_count),
            "totalPageMs": _summarize_ms(warm_total),
        }

    mid_offset = max(0, (final_group_count // 2) - (page_size // 2))
    tail_offset = max(0, final_group_count - page_size)

    cases: dict[str, Any] = {
        "firstPage": _bench_case(attr_code=None, offset=0),
        "middlePage": _bench_case(attr_code=None, offset=mid_offset),
        "tailPage": _bench_case(attr_code=None, offset=tail_offset),
    }

    if group_counts_by_attr:
        top_attr, top_cnt = max(group_counts_by_attr.items(), key=lambda kv: (kv[1], kv[0]))
        cases["largestAttrFirstPage"] = _bench_case(attr_code=top_attr, offset=0)
        cases["largestAttrMiddlePage"] = _bench_case(
            attr_code=top_attr,
            offset=max(0, (top_cnt // 2) - (page_size // 2)),
        )

    return {
        "finalGroupCount": final_group_count,
        "pageSize": page_size,
        "budgetMsAt200kGroups": 50.0,
        "cases": cases,
    }


def _build_s3_summary(
    chunk_records: list[dict[str, Any]],
    *,
    configured_chunk_size: int,
) -> dict[str, Any]:
    full_chunks = [c for c in chunk_records if c["chunkSize"] == configured_chunk_size]
    target = full_chunks if full_chunks else chunk_records

    cpu_vals = [float(c["groupingAndLedgerCpuMs"]) for c in target]
    wall_vals = [float(c["groupingAndLedgerWallMs"]) for c in target]
    canon_cpu_vals = [float(c["canonicalizeCpuMs"]) for c in target]
    phase4_cpu_vals = [float(c["phase4CpuMs"]) for c in target]
    ledger_wall_vals = [float(c["ledgerCommitWallMs"]) for c in target]

    # Build progression trend buckets (up to 10 buckets) showing latency as total group count grows
    n = len(target)
    num_buckets = min(10, n) if n > 0 else 0
    trend_buckets: list[dict[str, Any]] = []
    if num_buckets > 0:
        for b in range(num_buckets):
            start = (b * n) // num_buckets
            end = ((b + 1) * n) // num_buckets
            sl = target[start:end]
            if not sl:
                continue
            b_cpu = [float(c["groupingAndLedgerCpuMs"]) for c in sl]
            b_wall = [float(c["groupingAndLedgerWallMs"]) for c in sl]
            trend_buckets.append({
                "bucketIndex": b,
                "chunkStart": int(sl[0]["chunkIndex"]),
                "chunkEnd": int(sl[-1]["chunkIndex"]),
                "chunksInBucket": len(sl),
                "recordsProcessedEnd": int(sl[-1]["processedSoFar"]),
                "totalGroupsStart": int(sl[0]["totalGroupsAfterChunk"]),
                "totalGroupsEnd": int(sl[-1]["totalGroupsAfterChunk"]),
                "medianCpuMs": _percentile(b_cpu, 50.0),
                "p95CpuMs": _percentile(b_cpu, 95.0),
                "maxCpuMs": round(max(b_cpu), 3),
                "medianWallMs": _percentile(b_wall, 50.0),
                "p95WallMs": _percentile(b_wall, 95.0),
                "maxWallMs": round(max(b_wall), 3),
            })

    xs = [float(c["totalGroupsAfterChunk"]) for c in target]
    slope_cpu_per_10k = round(_ols_slope(xs, cpu_vals) * 10_000.0, 3)
    slope_wall_per_10k = round(_ols_slope(xs, wall_vals) * 10_000.0, 3)

    first_b = trend_buckets[0] if trend_buckets else None
    last_b = trend_buckets[-1] if trend_buckets else None
    cpu_growth_ratio = (
        round(last_b["medianCpuMs"] / max(0.001, first_b["medianCpuMs"]), 3)
        if first_b and last_b
        else 1.0
    )
    wall_growth_ratio = (
        round(last_b["medianWallMs"] / max(0.001, first_b["medianWallMs"]), 3)
        if first_b and last_b
        else 1.0
    )

    cpu_stats = _summarize_ms(cpu_vals)
    wall_stats = _summarize_ms(wall_vals)
    over_budget_chunks = [c for c in target if float(c["groupingAndLedgerCpuMs"]) > 200.0]
    slowest_chunk = max(target, key=lambda c: float(c["groupingAndLedgerCpuMs"])) if target else None

    return {
        "chunkSize": configured_chunk_size,
        "allChunksCount": len(chunk_records),
        "measuredFullChunksCount": len(target),
        "budgetMs": 200.0,
        "overBudgetChunksCount": len(over_budget_chunks),
        "groupingAndLedgerCpuMs": cpu_stats,
        "groupingAndLedgerWallMs": wall_stats,
        "canonicalizeCpuMs": _summarize_ms(canon_cpu_vals),
        "phase4CpuMs": _summarize_ms(phase4_cpu_vals),
        "ledgerCommitWallMs": _summarize_ms(ledger_wall_vals),
        "slowestChunk": (
            {
                "chunkIndex": int(slowest_chunk["chunkIndex"]),
                "chunkSize": int(slowest_chunk["chunkSize"]),
                "totalGroupsAfterChunk": int(slowest_chunk["totalGroupsAfterChunk"]),
                "groupingAndLedgerCpuMs": float(slowest_chunk["groupingAndLedgerCpuMs"]),
                "groupingAndLedgerWallMs": float(slowest_chunk["groupingAndLedgerWallMs"]),
                "hadWalCheckpoint": bool(slowest_chunk.get("hadWalCheckpoint", False)),
            }
            if slowest_chunk is not None
            else None
        ),
        "trendByGroupCount": trend_buckets,
        "growthSummary": {
            "firstBucketMedianCpuMs": first_b["medianCpuMs"] if first_b else 0.0,
            "lastBucketMedianCpuMs": last_b["medianCpuMs"] if last_b else 0.0,
            "cpuGrowthRatio": cpu_growth_ratio,
            "firstBucketMedianWallMs": first_b["medianWallMs"] if first_b else 0.0,
            "lastBucketMedianWallMs": last_b["medianWallMs"] if last_b else 0.0,
            "wallGrowthRatio": wall_growth_ratio,
            "linearSlopeCpuMsPer10kGroups": slope_cpu_per_10k,
            "linearSlopeWallMsPer10kGroups": slope_wall_per_10k,
        },
        "withinBudgetMaxCpu": cpu_stats["max"] <= 200.0,
        "withinBudgetP95Cpu": cpu_stats["p95"] <= 200.0,
        "withinBudgetP95Wall": wall_stats["p95"] <= 200.0,
    }


def _collect_store_totals(store: ProductIntelStore, profile_id: str) -> dict[str, Any]:
    with store._lock, closing(store._connect()) as conn:
        grp_rows = conn.execute(
            "SELECT attr_code, COUNT(*) AS cnt FROM pi_attr_groups WHERE profile_id = ? AND status != 'merged' GROUP BY attr_code ORDER BY attr_code ASC",
            (profile_id,),
        ).fetchall()
        by_attr = {str(r["attr_code"]): int(r["cnt"]) for r in grp_rows}
        total_groups = sum(by_attr.values())
        alias_cnt = int(
            conn.execute(
                "SELECT COUNT(*) AS cnt FROM pi_attr_aliases WHERE profile_id = ?",
                (profile_id,),
            ).fetchone()["cnt"]
        )
        obs_cnt = int(
            conn.execute(
                "SELECT COUNT(*) AS cnt FROM pi_item_observations WHERE profile_id = ?",
                (profile_id,),
            ).fetchone()["cnt"]
        )
        item_cnt = int(
            conn.execute(
                "SELECT COUNT(*) AS cnt FROM pi_items WHERE profile_id = ?",
                (profile_id,),
            ).fetchone()["cnt"]
        )
    return {
        "finalGroupCount": total_groups,
        "finalAliasCount": alias_cnt,
        "finalObservationCount": obs_cnt,
        "finalItemCount": item_cnt,
        "groupCountsByAttr": by_attr,
    }


async def run_offline_eval_v4(
    *,
    records: list[dict[str, Any]] | Iterable[dict[str, Any]] | None = None,
    records_jsonl: str | Path | None = None,
    record_ids: list[str] | None = None,
    dataset: str | None = None,
    limit: int | None = None,
    mode: EvalMode,
    v4_profile_dir: str | Path | None = None,
    profile_bundle: dict[str, Any] | None = None,
    m2_release_path: str | Path | dict[str, Any] | CompiledM2Release | None = None,
    visual_plan_release: str | Path | dict[str, Any] | CompiledM2Release | None = None,
    replay_db_path: str | Path | None = None,
    record_db_path: str | Path | None = None,
    replay_format: Literal["auto", "v1", "v2"] = "v2",
    shared_blob_dirs: list[str | Path] | None = None,
    strict_manifest_records: bool = False,
    work_dir: str | Path | None = None,
    keep_work_dir: bool = False,
    allow_existing_work_dir: bool = False,
    chunk_size: int = 32,
    concurrency: int = 8,
    use_secondary: bool = True,
    include_images: bool | None = None,
    default_model_name: str = "tencent/WeMM-Ecom-9B-FP8",
    advanced_model_name: str = "Qwen/Qwen3-VL-4B-Instruct-FP8",
    primary_url: str = "http://127.0.0.1:18100/v1",
    secondary_url: str = "http://127.0.0.1:18101/v1",
    export_predictions_path: str | Path | None = None,
    export_group_index_path: str | Path | None = None,
    persist_result: bool = True,
    multi_group_format: str = "list",
    transport: httpx.AsyncBaseTransport | None = None,
    image_transport: httpx.AsyncBaseTransport | None = None,
    fault_inject_preset: str | None = None,
    fault_manifest_in: str | Path | None = None,
    export_fault_manifest_path: str | Path | None = None,
    fault_types: list[str] | tuple[str, ...] | None = None,
    fault_count_per_type: int = 1,
    fault_seed: int = 42,
    strict_image_faults: bool = False,
    include_chunk_series: bool = False,
    progress_interval_chunks: int = 0,
    preseeded_work_dir: str | Path | None = None,
    preseed_target_groups: int = 0,
    preseed_seed: int = 20261213,
    s5_page_size: int = 50,
    s5_trials: int = 0,
    wal_synchronous: str = "FULL",
    wal_checkpoint_interval: int = 6,
) -> dict[str, Any]:
    """Run V4 offline evaluation (mock, record, or strict replay) streaming in 32-record chunks."""
    if mode not in ("replay", "mock", "record"):
        raise ValueError(f"Unsupported V4 eval mode: {mode!r}. Expected 'replay', 'mock', or 'record'.")
    if fault_inject_preset and fault_manifest_in:
        raise ValueError("Specify either fault_inject_preset or fault_manifest_in, not both.")
    if fault_inject_preset and fault_inject_preset != "a11":
        raise ValueError(f"Unsupported fault_inject_preset: {fault_inject_preset!r}. Expected 'a11'.")
    if (fault_inject_preset or fault_manifest_in) and mode == "record":
        raise ValueError("Offline fault injection is only supported in 'mock' or 'replay' mode, not 'record'.")

    preloaded_fault_plan: V4FaultPlan | None = (
        load_v4_fault_plan(fault_manifest_in) if fault_manifest_in is not None else None
    )
    requested_fault_types: list[str] = (
        [str(t).strip() for t in fault_types if str(t).strip()]
        if fault_types
        else list(A11_FAULT_TYPES)
    )
    needs_image_fault = bool(
        (preloaded_fault_plan is not None and any(e.fault_type == "image_fetch_failed" for e in preloaded_fault_plan.entries))
        or (fault_inject_preset == "a11" and "image_fetch_failed" in requested_fault_types)
    )

    resolved_replay_db: Path | None = None
    if mode == "replay":
        resolved_replay_db = (
            Path(replay_db_path).expanduser().resolve()
            if replay_db_path is not None
            else (
                Path(os.environ[ENV_LLM_REPLAY_DB]).expanduser().resolve()
                if os.environ.get(ENV_LLM_REPLAY_DB, "").strip()
                else None
            )
        )
        if resolved_replay_db is None:
            raise ValueError("Replay mode requires --replay-db or PRODUCT_INTEL_LLM_REPLAY_DB.")
    elif mode == "record":
        target_rec = record_db_path or replay_db_path or os.environ.get(ENV_LLM_REPLAY_DB, "").strip() or None
        if target_rec is None:
            raise ValueError("Record mode requires --record-db, --replay-db, or PRODUCT_INTEL_LLM_REPLAY_DB.")
        resolved_replay_db = Path(target_rec).expanduser().resolve()
    elif mode == "mock" and record_db_path is not None:
        resolved_replay_db = Path(record_db_path).expanduser().resolve()

    # In replay mode, open & verify the v2 ReplayBundle FIRST before touching any store/client/network!
    active_bundle: ReplayBundle | None = None
    bundle_format_label: str = "off"
    bundle_integrity: dict[str, Any] | None = None
    bundle_seal: dict[str, Any] | None = None
    require_id = mode in ("record", "replay") or record_db_path is not None
    if require_id and records is not None and not isinstance(records, list):
        records = list(records)
    prevalidated_records: list[dict[str, Any]] | None = (
        _normalize_and_validate_records(records, require_id=require_id)
        if isinstance(records, list)
        else None
    )
    if records_jsonl is not None and require_id:
        # Validate required/unique IDs in streaming pass BEFORE opening or creating any replay/record DB
        src_p = Path(records_jsonl).expanduser().resolve()
        seen_pre: set[str] = set()
        with src_p.open("r", encoding="utf-8") as fh_pre:
            for idx_pre, line_pre in enumerate(fh_pre):
                s_pre = line_pre.strip()
                if not s_pre:
                    continue
                obj_pre = json.loads(s_pre)
                if not isinstance(obj_pre, dict):
                    continue
                norm_pre = _normalize_record_entry(obj_pre, idx_pre, require_id=True)
                rid_pre = norm_pre["id"]
                if rid_pre in seen_pre:
                    raise ValueError(f"Duplicate record id '{rid_pre}' in {src_p} (line {idx_pre + 1}).")
                seen_pre.add(rid_pre)
    frozen_replay_records: list[dict[str, Any]] | None = None

    if mode == "replay" and resolved_replay_db is not None:
        if replay_format == "v2" or (replay_format == "auto" and is_replay_bundle_v2_path(resolved_replay_db)):
            if is_replay_bundle_v2_path(resolved_replay_db):
                active_bundle = ReplayBundle.open_readonly(
                    resolved_replay_db, shared_blob_dirs=shared_blob_dirs, verify=True
                )
                try:
                    bundle_integrity = active_bundle.verify_integrity()
                    bundle_format_label = REPLAY_BUNDLE_FORMAT_VERSION
                    if records is None and records_jsonl is None:
                        frozen_replay_records = active_bundle.load_frozen_input_records(record_ids=record_ids)
                        if limit is not None and limit > 0:
                            frozen_replay_records = frozen_replay_records[:limit]
                except Exception:
                    active_bundle.close()
                    raise
            elif replay_format == "v2" and not resolved_replay_db.is_file():
                active_bundle = ReplayBundle.open_readonly(
                    resolved_replay_db, shared_blob_dirs=shared_blob_dirs, verify=True
                )
            else:
                bundle_format_label = "v1_legacy"
        else:
            bundle_format_label = "v1_legacy"

    auto_temp = work_dir is None
    target_dir = (
        Path(tempfile.mkdtemp(prefix="pi_v4_eval_"))
        if auto_temp
        else Path(work_dir).expanduser().resolve()
    )
    if not auto_temp:
        _guard_temp_work_dir(target_dir, allow_existing=(allow_existing_work_dir or preseeded_work_dir is not None))
        target_dir.mkdir(parents=True, exist_ok=True)

    # Optional pre-seeded scale DB preparation (excluded from cold S4 run clock per M2 design §7.2)
    if preseeded_work_dir is not None:
        src_pre = Path(preseeded_work_dir).expanduser().resolve()
        if not (src_pre / "product_intel.db").is_file():
            raise FileNotFoundError(f"Pre-seeded product_intel.db not found in: {src_pre}")
        if src_pre != target_dir:
            for suffix in ("", "-wal", "-shm"):
                src_f = src_pre / f"product_intel.db{suffix}"
                if src_f.is_file():
                    shutil.copy2(src_f, target_dir / f"product_intel.db{suffix}")

    use_images = (mode != "mock" or needs_image_fault) if include_images is None else bool(include_images)
    chunk_sz = max(1, int(chunk_size))

    store: ProductIntelStore | None = None
    try:
        # Cold S4 clock starts BEFORE store init, profile/lexicon compile, and M2 release compile (per §7.2)
        t_s4_wall0 = time.perf_counter()
        t_s4_cpu0 = time.process_time()

        settings = {
            **DEFAULT_MODEL_SETTINGS,
            "engineMode": "v4",
            "defaultModel": {
                **DEFAULT_MODEL_SETTINGS["defaultModel"],
                "baseUrl": "http://mock.offline.local/v1" if mode == "mock" else primary_url,
                "model": default_model_name,
            },
            "advancedModel": {
                **DEFAULT_MODEL_SETTINGS["advancedModel"],
                "enabled": bool(use_secondary),
                "baseUrl": ("http://mock.offline.local/v1" if mode == "mock" else secondary_url) if use_secondary else "",
                "model": advanced_model_name if use_secondary else "",
                "enableThinking": False,
            },
        }

        bundle = profile_bundle if profile_bundle is not None else load_v4_bundle_from_dir(v4_profile_dir or DEFAULT_V4_PROFILE_DIR)
        if mode == "replay" and (bundle.get("schemaVersion") == "v4.2" or
                                 (active_bundle and "visualCompletion" in active_bundle.manifest.get("switches", {}))):
            from .v4_profile import compile_v4_bundle
            from .v4_engine import bind_visual_bundle, visual_binding
            from .v4_router import extract_record_fields
            if not active_bundle or bundle.get("schemaVersion") != "v4.2":
                raise ReplayIntegrityError("Visual replay requires a v2 bundle and v4.2 profile")
            checked_profile = compile_v4_bundle(bundle)
            plan_source = visual_plan_release or m2_release_path
            checked_plan = plan_source
            if plan_source is not None and not isinstance(plan_source, CompiledM2Release):
                checked_plan = load_m2_release(plan_source, profile=checked_profile)
            _check_visual_run(checked_profile, checked_plan, False)
            bind_visual_bundle(active_bundle, checked_profile, checked_plan, settings, images=use_images)
            if records_jsonl:
                validation_rows = (row for chunk in iter_record_chunks_from_jsonl(
                    records_jsonl, record_ids=record_ids, dataset=dataset, limit=limit,
                    chunk_size=chunk_sz, require_id=True) for row in chunk)
            else:
                validation_rows = frozen_replay_records if frozen_replay_records is not None else prevalidated_records
            if validation_rows is None:
                raise ReplayIntegrityError("Visual replay requires frozen inputs")
            checked_ids = []
            for row in validation_rows:
                ds = row["datasetName"]
                binding = checked_profile.binding_for(ds, row.get("ruleId")) or row.get("effectiveBinding") or {}
                item = v4_input(row, binding, use_images=use_images)
                images = extract_record_fields(item, binding)[2]
                active_bundle.check_visual_input(row["id"], dict(
                    row, effectiveImages=images, effectiveBinding=visual_binding(ds, binding),
                ))
                checked_ids.append(row["id"])
            if strict_manifest_records and checked_ids != active_bundle.manifest["expected_record_ids"]:
                raise ReplayIntegrityError("Visual inputs differ from the sealed order")
        store = ProductIntelStore(target_dir)
        store.configure_v4_writer(
            synchronous=wal_synchronous,
            checkpoint_interval_chunks=wal_checkpoint_interval,
        )
        store.update_settings(settings)
        existing_profs = store.list_profiles(include_attributes=False) if preseeded_work_dir is not None else []
        if preseeded_work_dir is not None and existing_profs:
            from product_intel.v4_profile import compile_v4_bundle
            profile = existing_profs[0]
            compiled = compile_v4_bundle(
                bundle,
                profile_id=profile["id"],
                profile_version=int(profile.get("version") or 1),
                root_node_id=str(profile.get("rootNodeId") or "root"),
            )
        else:
            profile, compiled = import_v4_bundle_to_store(
                store,
                bundle,
                import_vocab=(m2_release_path is None),
            )

        compiled_m2: CompiledM2Release | None = None
        if isinstance(m2_release_path, CompiledM2Release):
            compiled_m2 = m2_release_path
        elif m2_release_path is not None:
            compiled_m2 = load_m2_release(m2_release_path, profile=compiled)

        _check_visual_run(compiled, compiled_m2, persist_result, store=store)
        planning = compiled_m2
        switches = dict(useSecondary=bool(use_secondary), includeImages=bool(use_images), engine="v4")
        if visual_plan_release is not None:
            if not compiled.visual_contract:
                raise ValueError("--visual-plan-release requires v4.2")
            planning = (visual_plan_release if isinstance(visual_plan_release, CompiledM2Release)
                        else load_m2_release(visual_plan_release, profile=compiled))
            _check_visual_run(compiled, planning, persist_result, store=store)
        if compiled.visual_contract:
            switches.update(
                visualCompletion=visual_protocol(compiled), visualContractDigest=compiled.visual_contract.digest,
                planningReleaseId=planning.release_id, planningReleaseDigest=planning.release_digest,
            )
        if active_bundle is not None and mode == "replay":
            recorded = active_bundle.manifest.get("switches") or {}
            if (compiled.visual_contract or "visualCompletion" in recorded) and switches != recorded:
                raise ReplayIntegrityError("Visual replay protocol, switches or planning release mismatch")

        setup_compile_wall_sec = time.perf_counter() - t_s4_wall0
        setup_compile_cpu_sec = time.process_time() - t_s4_cpu0

        # Optional synthetic top-up to target group count (separate from cold S4 clock!)
        preseed_info: dict[str, Any] | None = None
        preseed_wall_offset = 0.0
        preseed_cpu_offset = 0.0
        if preseed_target_groups and int(preseed_target_groups) > 0:
            t_ps_w0 = time.perf_counter()
            t_ps_c0 = time.process_time()
            preseed_info = seed_v4_scale_groups_db(
                store,
                profile_id=profile["id"],
                target_groups=int(preseed_target_groups),
                seed=int(preseed_seed),
                release_id=compiled_m2.release_id if compiled_m2 is not None else None,
            )
            preseed_wall_offset = time.perf_counter() - t_ps_w0
            preseed_cpu_offset = time.process_time() - t_ps_c0

        def _norm_to_v4_input(norm: dict[str, Any]) -> dict[str, Any]:
            binding = compiled.binding_for(norm["datasetName"], norm.get("ruleId"))
            frozen_binding = norm.get("effectiveBinding") if compiled.visual_contract and mode == "replay" else None
            record = v4_input(norm, binding or frozen_binding or {}, use_images=use_images)
            if compiled.visual_contract and mode == "replay":
                record["sourceDataset"] = norm["datasetName"]
                if frozen_binding and not binding:
                    record["recordedBinding"] = frozen_binding
            if compiled.visual_contract and mode == "replay" and "effectiveImages" in norm:
                record["expectedImages"] = norm["effectiveImages"]
            return record

        def _make_chunk_iterator() -> Iterator[list[dict[str, Any]]]:
            if records_jsonl is not None:
                return iter_record_chunks_from_jsonl(
                    records_jsonl,
                    record_ids=record_ids,
                    dataset=dataset,
                    limit=limit,
                    chunk_size=chunk_sz,
                    require_id=require_id,
                )
            if frozen_replay_records is not None:
                return _iter_normalized_chunks(frozen_replay_records, chunk_size=chunk_sz, require_id=True)
            if prevalidated_records is not None:
                return (
                    prevalidated_records[i : i + chunk_sz]
                    for i in range(0, len(prevalidated_records), chunk_sz)
                )
            if records is not None:
                return _iter_normalized_chunks(records, chunk_size=chunk_sz, require_id=require_id)
            return iter(())

        fault_plan: V4FaultPlan | None = preloaded_fault_plan
        buffered_chunks_for_a11: list[list[dict[str, Any]]] | None = None
        if fault_inject_preset == "a11":
            # A11 preset needs candidate records upfront to build deterministic fault selection plan
            buffered_chunks_for_a11 = []
            all_a11_inputs: list[dict[str, Any]] = []
            for n_chunk in _make_chunk_iterator():
                v4_c = [_norm_to_v4_input(n) for n in n_chunk]
                buffered_chunks_for_a11.append(v4_c)
                all_a11_inputs.extend(v4_c)
            fault_plan = build_a11_fault_plan(
                compiled,
                all_a11_inputs,
                use_images=use_images,
                fault_types=requested_fault_types,
                count_per_type=fault_count_per_type,
                seed=fault_seed,
                preset="a11",
            )
        fault_controller: V4FaultController | None = V4FaultController(fault_plan) if fault_plan is not None else None
        effective_image_transport = image_transport

        if mode == "mock":
            mock_transport: httpx.AsyncBaseTransport = (
                transport if transport is not None else MockModelTransport(record_requests=False)
            )
            if image_transport is None:
                effective_image_transport = httpx.MockTransport(synthetic_image_response)
            if fault_controller is not None:
                mock_transport = FaultInjectingTransport(mock_transport, fault_controller)
                effective_image_transport = FaultInjectingImageTransport(image_transport, fault_controller)
            if resolved_replay_db is not None and replay_format in ("v2", "auto"):
                active_bundle = ReplayBundle.open_for_record(
                    resolved_replay_db, shared_blob_dirs=shared_blob_dirs
                )
                bundle_format_label = REPLAY_BUNDLE_FORMAT_VERSION
                model_client: Any = ModelClient(
                    settings=settings,
                    transport=mock_transport,
                    replay_bundle=active_bundle,
                    pool_transport=True,
                )
            else:
                mc_mode = "record" if record_db_path else "off"
                if record_db_path:
                    bundle_format_label = "v1_legacy"
                model_client = ModelClient(
                    settings=settings,
                    transport=mock_transport,
                    replay_mode=mc_mode,
                    replay_db_path=record_db_path,
                    replay_format="v1",
                    pool_transport=True,
                )
        elif mode == "record":
            assert resolved_replay_db is not None
            if replay_format in ("v2", "auto"):
                active_bundle = ReplayBundle.open_for_record(
                    resolved_replay_db, shared_blob_dirs=shared_blob_dirs
                )
                bundle_format_label = REPLAY_BUNDLE_FORMAT_VERSION
                model_client = ModelClient(
                    settings=settings,
                    transport=transport,
                    replay_bundle=active_bundle,
                )
            else:
                bundle_format_label = "v1_legacy"
                model_client = ModelClient(
                    settings=settings,
                    transport=transport,
                    replay_mode="record",
                    replay_db_path=resolved_replay_db,
                    replay_format="v1",
                )
        else:
            if active_bundle is not None:
                model_client = ModelClient(
                    settings=settings,
                    replay_bundle=active_bundle,
                )
            else:
                model_client = ModelClient(
                    settings=settings,
                    replay_mode="replay",
                    replay_db_path=resolved_replay_db,
                    replay_format="v1",
                )
            if fault_controller is not None:
                model_client = FaultInjectingModelClient(model_client, fault_controller)

        # Streaming state (zero O(N) result list accumulation in memory!)
        expected_ids: list[str] = []
        pred_seen_ids: set[str] = set()
        pred_fh: Any = None
        pred_out_path: Path | None = None
        if export_predictions_path:
            pred_out_path = Path(export_predictions_path).expanduser().resolve()
            pred_out_path.parent.mkdir(parents=True, exist_ok=True)
            pred_fh = pred_out_path.open("w", encoding="utf-8")

        check_replay_parity = bool(
            mode == "replay"
            and bundle_format_label == REPLAY_BUNDLE_FORMAT_VERSION
            and resolved_replay_db is not None
        )
        ro_parity_check: ReplayBundle | None = (
            ReplayBundle.open_readonly(resolved_replay_db, shared_blob_dirs=shared_blob_dirs, verify=False)
            if check_replay_parity and resolved_replay_db is not None
            else None
        )
        injected_ids = fault_controller.injected_record_ids if fault_controller is not None else set()
        parity_checked = 0
        parity_matched = 0
        parity_skipped_injected = 0
        parity_mismatched_ids: list[str] = []

        total = 0
        succeeded = 0
        failed = 0
        calls_9b_text = 0
        calls_9b_visual = 0
        image_triggered_count = 0
        image_fetch_count = 0
        calls_4b = 0
        calls_4b_text = 0
        calls_4b_image = 0
        cpu_routed = 0
        span_checked = 0
        span_direct = 0
        span_fallback = 0
        span_rejected = 0
        chunk_records: list[dict[str, Any]] = []
        running_groups_approx = int(preseed_info["groupsAfter"]) if preseed_info is not None else 0
        if preseeded_work_dir is not None and preseed_info is None:
            running_groups_approx = store.count_groups(profile_id=profile["id"], exclude_merged=True)

        input_prep_wall_sec = 0.0
        input_prep_cpu_sec = 0.0
        export_stream_wall_sec = 0.0
        export_stream_cpu_sec = 0.0
        periodic_checkpoints: list[dict[str, Any]] = []

        t_wall0 = time.perf_counter()
        t_cpu0 = time.process_time()

        try:
            with v4_gc_frozen_scope():
                raw_chunk_iter = (
                    iter(buffered_chunks_for_a11)
                    if buffered_chunks_for_a11 is not None
                    else _make_chunk_iterator()
                )
                chunk_idx = 0
                while True:
                    t_in_w0 = time.perf_counter()
                    t_in_c0 = time.process_time()
                    try:
                        raw_nc = next(raw_chunk_iter)
                    except StopIteration:
                        input_prep_wall_sec += time.perf_counter() - t_in_w0
                        input_prep_cpu_sec += time.process_time() - t_in_c0
                        break
                    v4_inputs = (
                        raw_nc
                        if buffered_chunks_for_a11 is not None
                        else [_norm_to_v4_input(n) for n in raw_nc]
                    )
                    input_prep_wall_sec += time.perf_counter() - t_in_w0
                    input_prep_cpu_sec += time.process_time() - t_in_c0

                    if not v4_inputs:
                        continue
                    for vin in v4_inputs:
                        expected_ids.append(str(vin["recordId"]))

                    batch_out = await run_batch_v4(
                        compiled=compiled,
                        records=v4_inputs,
                        model_client=model_client,
                        concurrency=concurrency,
                        allow_visual_routing=use_images,
                        allow_visual_completion=use_images,
                        use_images=use_images,
                        store=store if persist_result else None,
                        persist_result=persist_result,
                        image_transport=effective_image_transport,
                        fault_controller=fault_controller,
                        strict_image_faults=strict_image_faults,
                        m2_release=compiled_m2,
                        planning_release=planning,
                        compact_trace=True,
                        seed_declared_groups=(chunk_idx == 0 and compiled_m2 is not None and preseeded_work_dir is None),
                        max_chunk_size=chunk_sz,
                        capture_m1_semantic_digest=check_replay_parity,
                        defer_wal_checkpoint=True,
                    )

                    items_chunk = batch_out["items"]
                    c_tot = len(items_chunk)
                    c_ok = int(batch_out["succeededItems"])
                    c_fail = int(batch_out["failedItems"])
                    total += c_tot
                    succeeded += c_ok
                    failed += c_fail

                    cs = batch_out["callStats"]
                    calls_9b_text += int(cs["calls9bText"])
                    calls_9b_visual += int(cs["calls9bVisual"])
                    image_triggered_count += cs["imageTriggeredCount"]
                    image_fetch_count += cs["imageFetchCount"]
                    calls_4b += int(cs["calls4bTotal"])
                    calls_4b_text += int(cs["calls4bText"])
                    calls_4b_image += int(cs["calls4bImage"])
                    cpu_routed += int(cs["cpuRoutedCount"])

                    ss = batch_out["spanStats"]
                    span_checked += int(ss["checked"])
                    span_direct += int(ss["directHit"])
                    span_fallback += int(ss["fallbackHit"])
                    span_rejected += int(ss["rejected"])

                    # Streaming prediction export & validation
                    t_exp_w0 = time.perf_counter()
                    t_exp_c0 = time.process_time()
                    if pred_fh is not None:
                        for res in items_chunk:
                            pred = result_to_prediction_record(res, multi_group_format=multi_group_format)
                            errs = validate_v4_prediction_record(pred)
                            if errs:
                                raise ValueError(
                                    f"Invalid exported prediction ({pred.get('record_id')}): {'; '.join(errs)}"
                                )
                            rid = pred["record_id"]
                            if rid in pred_seen_ids:
                                raise ValueError(f"Duplicate record_id in V4 prediction export: {rid}")
                            pred_seen_ids.add(rid)
                            pred_fh.write(json.dumps(pred, ensure_ascii=False, separators=(",", ":")) + "\n")

                    # Streaming replay parity verification (strictly pre-M2 M1 semantic digest!)
                    if ro_parity_check is not None:
                        for res in items_chunk:
                            rid = str(res.get("recordId") or "")
                            if rid in injected_ids:
                                parity_skipped_injected += 1
                                continue
                            parity_checked += 1
                            rec_sem = ro_parity_check.get_recorded_semantic_result(rid)
                            cur_digest = res.get("_m1SemanticDigest") or sha256_json(_compact_v4_semantic_result(res))
                            if rec_sem is not None and rec_sem["result_digest"] == cur_digest:
                                parity_matched += 1
                            else:
                                parity_mismatched_ids.append(rid)

                    # Track per-chunk S3 metrics
                    lstats = batch_out.get("ledgerStats") or {}
                    t_ms = batch_out.get("timingMs") or {}
                    cp_list = lstats.get("walCheckpoints") or []
                    if cp_list:
                        periodic_checkpoints.extend(cp_list)
                    running_groups_approx += int(lstats.get("newGroupsCreated") or 0) - int(lstats.get("cleanedDynamicGroups") or 0)
                    chunk_entry = {
                        "chunkIndex": chunk_idx,
                        "chunkSize": c_tot,
                        "processedSoFar": total,
                        "succeededInChunk": c_ok,
                        "failedInChunk": c_fail,
                        "totalGroupsAfterChunk": max(0, running_groups_approx),
                        "extractWallMs": float(t_ms.get("extractWallMs") or 0.0),
                        "extractCpuMs": float(t_ms.get("extractCpuMs") or 0.0),
                        "canonicalizeCpuMs": float(t_ms.get("groupingCpuMs") or 0.0),
                        "phase4CpuMs": float(t_ms.get("ledgerCommitCpuMs") or 0.0),
                        "ledgerCommitWallMs": float(t_ms.get("ledgerCommitWallMs") or 0.0),
                        "groupingAndLedgerWallMs": float(t_ms.get("groupingAndLedgerWallMs") or 0.0),
                        "groupingAndLedgerCpuMs": float(t_ms.get("groupingAndLedgerCpuMs") or 0.0),
                        "totalChunkWallMs": float(t_ms.get("wallMs") or 0.0),
                        "totalChunkCpuMs": float(t_ms.get("cpuMs") or 0.0),
                        "newGroupsCreated": int(lstats.get("newGroupsCreated") or 0),
                        "hadWalCheckpoint": bool(cp_list),
                    }
                    chunk_records.append(chunk_entry)
                    export_stream_wall_sec += time.perf_counter() - t_exp_w0
                    export_stream_cpu_sec += time.process_time() - t_exp_c0

                    # Run periodic PASSIVE WAL checkpoints strictly BETWEEN chunks (outside chunk timers,
                    # while still counted honestly inside S4 total CPU/wall).
                    if persist_result:
                        cp_between = store.maybe_checkpoint_wal(mode="PASSIVE", advance_counter=False)
                        if cp_between is not None:
                            periodic_checkpoints.append(cp_between)
                            chunk_entry["hadBetweenChunkWalCheckpoint"] = True

                    if progress_interval_chunks > 0 and (chunk_idx + 1) % progress_interval_chunks == 0:
                        elapsed_w = time.perf_counter() - t_wall0
                        elapsed_c = time.process_time() - t_cpu0
                        print(
                            f"[offline_eval_v4] chunks={chunk_idx + 1} processed={total} "
                            f"groups~={running_groups_approx} wall={elapsed_w:.1f}s cpu={elapsed_c:.1f}s "
                            f"chunk_gl_cpu={chunk_entry['groupingAndLedgerCpuMs']:.2f}ms",
                            file=sys.stderr,
                            flush=True,
                        )
                    chunk_idx += 1

            if active_bundle is not None and active_bundle.mode == "record":
                bundle_seal = active_bundle.seal_manifest(
                    expected_record_ids=expected_ids,
                    config_digest=sha256_json(compiled.digests),
                    prompt_digest=sha256_json(switches.get("visualCompletion", compiled.digests)),
                    models={
                        "defaultModel": default_model_name,
                        "advancedModel": advanced_model_name if use_secondary else None,
                    },
                    switches=switches,
                    prep_params=dict(compiled.pixel_params or {}),
                )
            elif active_bundle is not None and active_bundle.mode == "replay" and strict_manifest_records:
                manifest_ids = [str(x) for x in (active_bundle.manifest.get("expected_record_ids") or [])]
                if set(expected_ids) != set(manifest_ids):
                    missing_m = sorted(set(manifest_ids) - set(expected_ids))[:10]
                    extra_m = sorted(set(expected_ids) - set(manifest_ids))[:10]
                    raise ReplayIntegrityError(
                        f"Strict replay record set mismatch against sealed manifest: "
                        f"missing={missing_m}, extra={extra_m}."
                    )
        finally:
            if pred_fh is not None:
                pred_fh.close()
            if ro_parity_check is not None:
                ro_parity_check.close()
            await model_client.aclose()
            if active_bundle is not None:
                active_bundle.close()
                active_bundle = None

        if pred_out_path is not None:
            exp_set = {str(x) for x in expected_ids}
            if pred_seen_ids != exp_set:
                missing_p = sorted(exp_set - pred_seen_ids)[:10]
                extra_p = sorted(pred_seen_ids - exp_set)[:10]
                raise ValueError(f"Exported record_id set mismatch: missing={missing_p}, extra={extra_p}")

        replay_parity: dict[str, Any] | None = None
        if check_replay_parity:
            replay_parity = {
                "checkedRecords": parity_checked,
                "matchedRecords": parity_matched,
                "mismatchedRecords": len(parity_mismatched_ids),
                "mismatchedRecordIds": parity_mismatched_ids,
                **({"skippedInjectedRecords": parity_skipped_injected} if parity_skipped_injected else {}),
            }

        fault_injection_report: dict[str, Any] | None = None
        written_fault_manifest: Path | None = None
        if fault_controller is not None and fault_plan is not None:
            fi_summary = fault_controller.summary()
            if export_fault_manifest_path:
                written_fault_manifest = fault_plan.write_manifest(export_fault_manifest_path)
            if not fi_summary["allFired"]:
                raise RuntimeError(
                    "A11 fault injection did not fire on all planned record(s): "
                    f"unfired={fi_summary['unfiredRecordIds']}. Ensure injected records reach an LLM or visual-routing call."
                )
            fault_injection_report = {
                **fi_summary,
                "manifestPath": str(written_fault_manifest) if written_fault_manifest else None,
            }

        group_index_meta: dict[str, Any] | None = None
        t_gi_w0 = time.perf_counter()
        t_gi_c0 = time.process_time()
        if export_group_index_path is not None:
            if not persist_result:
                raise ValueError("--export-group-index requires persist_result=True.")
            gi_obj = export_v4_group_index_from_sqlite(
                store.db_path,
                profile_id=profile["id"],
                out_json_path=export_group_index_path,
                lexicon=compiled_m2.lexicon if compiled_m2 is not None else compiled.lexicon,
            )
            group_index_meta = {
                "path": str(Path(export_group_index_path).expanduser().resolve()),
                "groupCount": gi_obj["group_count"],
                "itemCount": gi_obj["item_count"],
                "releaseDigest": (gi_obj.get("release") or {}).get("release_digest"),
            }
        gi_export_wall_sec = time.perf_counter() - t_gi_w0
        gi_export_cpu_sec = time.process_time() - t_gi_c0

        # Collect WAL config before closing writer, then run final TRUNCATE checkpoint INSIDE S4 timer (per §7.2)!
        wal_config_snap = store.get_sqlite_wal_config()
        final_wal_cp: dict[str, Any] | None = None
        if persist_result:
            final_wal_cp = store.close_v4_writer(checkpoint_truncate=True)
        else:
            store.close_v4_writer(checkpoint_truncate=False)

        # S4 total CPU & wall from cold start through final commit, export, and final WAL checkpoint (excluding synthetic pre-seed)
        s4_total_wall_sec = round((time.perf_counter() - t_s4_wall0) - preseed_wall_offset, 3)
        s4_total_cpu_sec = round((time.process_time() - t_s4_cpu0) - preseed_cpu_offset, 3)
        wall_sec = round(time.perf_counter() - t_wall0, 3)
        cpu_sec = round(time.process_time() - t_cpu0, 3)

        m1_extract_cpu_sec = round(sum(float(c["extractCpuMs"]) for c in chunk_records) / 1000.0, 3)
        m1_extract_wall_sec = round(sum(float(c["extractWallMs"]) for c in chunk_records) / 1000.0, 3)
        m2_group_cpu_sec = round(sum(float(c["canonicalizeCpuMs"]) for c in chunk_records) / 1000.0, 3)
        m2_ledger_cpu_sec = round(sum(float(c["phase4CpuMs"]) for c in chunk_records) / 1000.0, 3)
        m2_ledger_wall_sec = round(sum(float(c["ledgerCommitWallMs"]) for c in chunk_records) / 1000.0, 3)
        final_cp_cpu_sec = round(float((final_wal_cp or {}).get("cpuMs") or 0.0) / 1000.0, 3)
        final_cp_wall_sec = round(float((final_wal_cp or {}).get("wallMs") or 0.0) / 1000.0, 3)
        periodic_cp_cpu_sec = round(sum(float(cp.get("cpuMs") or 0.0) for cp in periodic_checkpoints) / 1000.0, 3)
        periodic_cp_wall_sec = round(sum(float(cp.get("wallMs") or 0.0) for cp in periodic_checkpoints) / 1000.0, 3)
        setup_cpu_r = round(setup_compile_cpu_sec, 3)
        input_prep_cpu_r = round(input_prep_cpu_sec, 3)
        accounted_cpu = (
            setup_cpu_r
            + input_prep_cpu_r
            + m1_extract_cpu_sec
            + m2_group_cpu_sec
            + m2_ledger_cpu_sec
            + periodic_cp_cpu_sec
            + final_cp_cpu_sec
        )
        driver_export_cpu_sec = round(max(0.0, s4_total_cpu_sec - accounted_cpu), 3)

        denom = max(1, total)
        s3_summary = _build_s3_summary(chunk_records, configured_chunk_size=chunk_sz) if chunk_records else None
        store_totals = _collect_store_totals(store, profile["id"]) if persist_result else None

        # Optional S5 real FastAPI serialized pagination benchmark AFTER S4 timer ends (per §7.3 & §8.3)
        s5_report: dict[str, Any] | None = None
        if persist_result and int(s5_trials) > 0 and store_totals and int(store_totals["finalGroupCount"]) > 0:
            s5_report = await measure_s5_pagination_fastapi(
                store,
                profile["id"],
                page_size=int(s5_page_size),
                trials=int(s5_trials),
            )

        env_info = collect_runtime_environment(store=None, path_hint=target_dir)
        env_info["sqliteWal"] = wal_config_snap

        s4_report: dict[str, Any] = {
            "processedRecords": total,
            "succeededRecords": succeeded,
            "failedRecords": failed,
            "totalCpuSec": s4_total_cpu_sec,
            "totalWallSec": s4_total_wall_sec,
            "loopOnlyCpuSec": cpu_sec,
            "loopOnlyWallSec": wall_sec,
            "avgCpuMsPerRecord": round((s4_total_cpu_sec * 1000.0) / denom, 3),
            "avgM1CpuMsPerRecord": round((m1_extract_cpu_sec * 1000.0) / denom, 3),
            "throughputRecordsPerSecCpu": round(total / max(0.001, s4_total_cpu_sec), 2),
            "throughputRecordsPerSecWall": round(total / max(0.001, s4_total_wall_sec), 2),
            "budget100kCpuSec": 900.0,
            "withinBudget900CpuSec": s4_total_cpu_sec <= 900.0,
            "overBudgetDeltaCpuSec": round(max(0.0, s4_total_cpu_sec - 900.0), 3),
            "stageBreakdownCpuSec": {
                "setupAndCompile": setup_cpu_r,
                "inputReadAndPrep": input_prep_cpu_r,
                "m1Extract": m1_extract_cpu_sec,
                "m2Grouping": m2_group_cpu_sec,
                "m2LedgerCommit": m2_ledger_cpu_sec,
                "m2LedgerPeriodicCheckpointsBetweenChunks": periodic_cp_cpu_sec,
                "m2LedgerPeriodicCheckpointsIncluded": 0.0,
                "driverAndExport": driver_export_cpu_sec,
                "exportStreamExplicit": round(export_stream_cpu_sec + gi_export_cpu_sec, 3),
                "finalWalCheckpoint": final_cp_cpu_sec,
            },
            "stageBreakdownWallSec": {
                "setupAndCompile": round(setup_compile_wall_sec, 3),
                "inputReadAndPrep": round(input_prep_wall_sec, 3),
                "m1Extract": m1_extract_wall_sec,
                "m2LedgerCommit": m2_ledger_wall_sec,
                "m2LedgerPeriodicCheckpointsBetweenChunks": periodic_cp_wall_sec,
                "m2LedgerPeriodicCheckpointsIncluded": 0.0,
                "exportStreamExplicit": round(export_stream_wall_sec + gi_export_wall_sec, 3),
                "finalWalCheckpoint": final_cp_wall_sec,
            },
            "walCheckpoints": {
                "periodicCount": len(periodic_checkpoints),
                "periodicCpuSec": periodic_cp_cpu_sec,
                "periodicWallSec": periodic_cp_wall_sec,
                "maxPeriodicCpuMs": round(
                    max((float(cp.get("cpuMs") or 0.0) for cp in periodic_checkpoints), default=0.0),
                    3,
                ),
                "finalCheckpoint": final_wal_cp,
            },
        }

        report: dict[str, Any] = {
            "meta": {
                "timestampUtc": _utc_now_iso(),
                "engine": "v4",
                "mode": mode,
                "profileName": profile["name"],
                "profileId": profile["id"],
                "profileDigests": compiled.digests,
                "m2ReleaseId": compiled_m2.release_id if compiled_m2 is not None else None,
                "m2ReleaseDigest": compiled_m2.release_digest if compiled_m2 is not None else None,
                "chunkSize": chunk_sz,
                "concurrency": int(concurrency),
                "useSecondary": bool(use_secondary),
                "includeImages": bool(use_images),
                "defaultModel": default_model_name,
                "advancedModel": advanced_model_name if use_secondary else None,
                "replayDb": str(resolved_replay_db) if resolved_replay_db else None,
                "bundleFormat": bundle_format_label,
                "v2IntegrityCertified": bundle_format_label == REPLAY_BUNDLE_FORMAT_VERSION,
                "bundleIntegrity": bundle_integrity,
                "bundleSeal": bundle_seal,
                "exportPredictionsPath": str(pred_out_path) if pred_out_path else None,
                "exportGroupIndex": group_index_meta,
                "exportFaultManifestPath": str(written_fault_manifest) if written_fault_manifest else None,
                "preseededWorkDir": str(Path(preseeded_work_dir).expanduser().resolve()) if preseeded_work_dir else None,
                "preseedInfo": preseed_info,
                "workDir": str(target_dir),
                "workDirRetained": bool(keep_work_dir or not auto_temp),
            },
            "environment": env_info,
            "replayParity": replay_parity,
            **({"faultInjection": fault_injection_report} if fault_injection_report is not None else {}),
            "summary": {
                "totalRecords": total,
                "succeededRecords": succeeded,
                "failedRecords": failed,
                "wallSec": s4_total_wall_sec,
                "cpuSec": s4_total_cpu_sec,
            },
            "callStats": {
                "calls9bText": calls_9b_text,
                "calls9bVisual": calls_9b_visual,
                "imageTriggeredCount": image_triggered_count,
                "imageFetchCount": image_fetch_count,
                "calls9bTotal": calls_9b_text + calls_9b_visual,
                "avg9bPerItem": round((calls_9b_text + calls_9b_visual) / denom, 4),
                "calls4bTotal": calls_4b,
                "calls4bText": calls_4b_text,
                "calls4bImage": calls_4b_image,
                "avg4bPerItem": round(calls_4b / denom, 4),
                "cpuRoutedCount": cpu_routed,
                "cpuRoutedRate": round(cpu_routed / denom, 4),
            },
            "spanStats": {
                "checked": span_checked,
                "directHit": span_direct,
                "fallbackHit": span_fallback,
                "rejected": span_rejected,
                "rejectedRate": round(span_rejected / max(1, span_checked), 4) if span_checked else 0.0,
            },
            **({"s3": s3_summary} if s3_summary is not None else {}),
            "s4": s4_report,
            **({"s5": s5_report} if s5_report is not None else {}),
            **({"storeTotals": store_totals} if store_totals is not None else {}),
        }
        if include_chunk_series:
            report["chunks"] = chunk_records
        return report
    finally:
        if active_bundle is not None:
            active_bundle.close()
        if store is not None:
            store.close()
        if auto_temp and not keep_work_dir:
            shutil.rmtree(target_dir, ignore_errors=True)


async def run_offline_eval(
    *,
    records: list[dict[str, Any]],
    mode: EvalMode,
    replay_db_path: str | Path | None = None,
    record_db_path: str | Path | None = None,
    profile_snapshot: dict[str, Any] | None = None,
    work_dir: str | Path | None = None,
    keep_work_dir: bool = False,
    allow_existing_work_dir: bool = False,
    chunk_size: int = 32,
    concurrency: int = 16,
    use_secondary: bool = False,
    include_images: bool | None = None,
    default_model_name: str = "WeMM-Ecom-9B-FP8",
    advanced_model_name: str = "Qwen3-VL-4B-Instruct-FP8",
    max_duration_sec: float | None = None,
    s5_page_size: int = 50,
    s5_trials: int = 10,
    progress_interval_chunks: int = 0,
    include_chunk_series: bool = False,
) -> dict[str, Any]:
    """Run full single-process offline eval (Extract -> Normalize -> Group -> Ledger) into a temp SQLite dir."""
    if mode not in ("replay", "mock"):
        raise ValueError(f"Unsupported offline eval mode: {mode!r}. Expected 'replay' or 'mock'.")

    normalized_records = _normalize_and_validate_records(
        list(records),
        require_id=(mode in ("record", "replay")),
    )

    if mode == "replay":
        resolved_replay_db = (
            Path(replay_db_path).expanduser().resolve()
            if replay_db_path is not None
            else (
                Path(os.environ[ENV_LLM_REPLAY_DB]).expanduser().resolve()
                if os.environ.get(ENV_LLM_REPLAY_DB, "").strip()
                else None
            )
        )
        if resolved_replay_db is None:
            raise ValueError("Replay mode requires --replay-db or PRODUCT_INTEL_LLM_REPLAY_DB.")
    else:
        resolved_replay_db = None

    auto_temp = work_dir is None
    target_dir = (
        Path(tempfile.mkdtemp(prefix="pi_offline_eval_"))
        if auto_temp
        else Path(work_dir).expanduser().resolve()
    )
    if not auto_temp:
        _guard_temp_work_dir(target_dir, allow_existing=allow_existing_work_dir)
        target_dir.mkdir(parents=True, exist_ok=True)

    use_images = (mode == "replay") if include_images is None else bool(include_images)
    chunk_sz = max(1, int(chunk_size))

    try:
        store = ProductIntelStore(target_dir)
        settings = {
            **DEFAULT_MODEL_SETTINGS,
            "engineMode": "v3",
            "defaultModel": {
                **DEFAULT_MODEL_SETTINGS["defaultModel"],
                "baseUrl": "http://mock.offline.local/v1",
                "model": default_model_name,
            },
            "advancedModel": {
                **DEFAULT_MODEL_SETTINGS["advancedModel"],
                "enabled": bool(use_secondary),
                "baseUrl": "http://mock.offline.local/v1" if use_secondary else "",
                "model": advanced_model_name if use_secondary else "",
            },
        }
        store.update_settings(settings)

        if profile_snapshot is not None:
            profile, bindings_by_ds = import_profile_snapshot(store, profile_snapshot)
        else:
            svc = ProductIntelService(target_dir)
            profile = svc.create_example_template_profile("Offline Eval Default Profile")
            bindings_by_ds = {}

        profile_id = profile["id"]

        mock_transport: MockModelTransport | None = None
        if mode == "mock":
            mock_transport = MockModelTransport()
            mc_mode = "record" if record_db_path else "off"
            model_client = ModelClient(
                settings=settings,
                transport=mock_transport,
                replay_mode=mc_mode,
                replay_db_path=record_db_path,
                pool_transport=True,
            )
        else:
            model_client = ModelClient(
                settings=settings,
                replay_mode="replay",
                replay_db_path=resolved_replay_db,
            )

        profile_lock = asyncio.Lock()
        chunk_records: list[dict[str, Any]] = []
        processed = 0
        succeeded = 0
        failed = 0
        total_extract_calls = 0
        total_canon_calls = 0
        total_dict_hits = 0
        total_new_groups = 0
        stopped_early = False
        stop_reason: str | None = None

        run_wall_start = time.perf_counter()
        run_cpu_start = time.process_time()

        try:
            for chunk_idx, offset in enumerate(range(0, len(normalized_records), chunk_sz)):
                if max_duration_sec is not None and max_duration_sec > 0:
                    elapsed_now = time.perf_counter() - run_wall_start
                    if elapsed_now >= max_duration_sec:
                        stopped_early = True
                        stop_reason = f"max_duration_exceeded({elapsed_now:.1f}s >= {max_duration_sec:.1f}s)"
                        break

                norm_chunk = normalized_records[offset : offset + chunk_sz]
                v3_inputs: list[dict[str, Any]] = []
                for norm in norm_chunk:
                    ds = norm["datasetName"]
                    payload = norm["payload"]
                    binding = bindings_by_ds.get(ds) or {}
                    txt, imgs = extract_text_and_images_from_record(
                        payload,
                        text_fields=binding.get("textFields") or None,
                        image_fields=binding.get("imageFields") or None,
                    )
                    v3_inputs.append({
                        "recordId": norm["id"],
                        "sourceDataset": ds or "offline",
                        "text": txt,
                        "item": payload if isinstance(payload, dict) else None,
                        "images": imgs if use_images else [],
                    })

                v3_out = await run_batch_v3(
                    store=store,
                    model_client=model_client,
                    profile=profile,
                    records=v3_inputs,
                    concurrency=concurrency,
                    persist_result=True,
                    use_secondary=use_secondary,
                    profile_lock=profile_lock,
                    include_timing_ms=True,
                )

                t_ms = v3_out.get("timingMs") or {}
                c_ok = int(v3_out.get("succeededItems") or 0)
                c_fail = int(v3_out.get("failedItems") or 0)
                processed += len(v3_inputs)
                succeeded += c_ok
                failed += c_fail
                total_extract_calls += int(v3_out.get("extractLlmCalls") or 0)
                total_canon_calls += int(v3_out.get("canonicalizeLlmCalls") or 0)
                total_dict_hits += int(v3_out.get("dictHitCount") or 0)
                total_new_groups += int(v3_out.get("newGroupsCreated") or 0)

                total_groups_now = store.count_groups(profile_id=profile_id, exclude_merged=True)
                chunk_entry = {
                    "chunkIndex": chunk_idx,
                    "chunkSize": len(v3_inputs),
                    "processedSoFar": processed,
                    "succeededInChunk": c_ok,
                    "failedInChunk": c_fail,
                    "totalGroupsAfterChunk": total_groups_now,
                    "extractWallMs": float(t_ms.get("extractWallMs") or 0.0),
                    "extractCpuMs": float(t_ms.get("extractCpuMs") or 0.0),
                    "canonicalizeWallMs": float(t_ms.get("canonicalizeWallMs") or 0.0),
                    "canonicalizeCpuMs": float(t_ms.get("canonicalizeCpuMs") or 0.0),
                    "phase4WallMs": float(t_ms.get("phase4WallMs") or 0.0),
                    "phase4CpuMs": float(t_ms.get("phase4CpuMs") or 0.0),
                    "ledgerCommitWallMs": float(t_ms.get("ledgerCommitWallMs") or 0.0),
                    "groupingAndLedgerWallMs": float(t_ms.get("groupingAndLedgerWallMs") or 0.0),
                    "groupingAndLedgerCpuMs": float(t_ms.get("groupingAndLedgerCpuMs") or 0.0),
                    "totalChunkWallMs": float(t_ms.get("totalWallMs") or 0.0),
                    "totalChunkCpuMs": float(t_ms.get("totalCpuMs") or 0.0),
                    "extractLlmCalls": int(v3_out.get("extractLlmCalls") or 0),
                    "canonicalizeLlmCalls": int(v3_out.get("canonicalizeLlmCalls") or 0),
                    "newGroupsCreated": int(v3_out.get("newGroupsCreated") or 0),
                    "dictHitCount": int(v3_out.get("dictHitCount") or 0),
                }
                chunk_records.append(chunk_entry)

                if progress_interval_chunks > 0 and (chunk_idx + 1) % progress_interval_chunks == 0:
                    elapsed_w = time.perf_counter() - run_wall_start
                    elapsed_c = time.process_time() - run_cpu_start
                    print(
                        f"[offline_eval] processed={processed}/{len(records)} "
                        f"groups={total_groups_now} wall={elapsed_w:.1f}s cpu={elapsed_c:.1f}s "
                        f"chunk_gl_cpu={chunk_entry['groupingAndLedgerCpuMs']:.1f}ms "
                        f"chunk_gl_wall={chunk_entry['groupingAndLedgerWallMs']:.1f}ms",
                        file=sys.stderr,
                        flush=True,
                    )
        finally:
            await model_client.aclose()

        run_wall_sec = time.perf_counter() - run_wall_start
        run_cpu_sec = time.process_time() - run_cpu_start

        totals = _collect_store_totals(store, profile_id)
        s3 = _build_s3_summary(chunk_records, configured_chunk_size=chunk_sz)

        extract_cpu_sec = sum(c["extractCpuMs"] for c in chunk_records) / 1000.0
        extract_wall_sec = sum(c["extractWallMs"] for c in chunk_records) / 1000.0
        gl_cpu_sec = sum(c["groupingAndLedgerCpuMs"] for c in chunk_records) / 1000.0
        gl_wall_sec = sum(c["groupingAndLedgerWallMs"] for c in chunk_records) / 1000.0

        s4 = {
            "totalRecordsInput": len(records),
            "processedRecords": processed,
            "succeededRecords": succeeded,
            "failedRecords": failed,
            "stoppedEarly": stopped_early,
            "stopReason": stop_reason,
            "totalCpuSec": round(run_cpu_sec, 3),
            "totalWallSec": round(run_wall_sec, 3),
            "extractCpuSec": round(extract_cpu_sec, 3),
            "extractWallSec": round(extract_wall_sec, 3),
            "groupingAndLedgerCpuSec": round(gl_cpu_sec, 3),
            "groupingAndLedgerWallSec": round(gl_wall_sec, 3),
            "avgCpuMsPerRecord": round((run_cpu_sec * 1000.0) / max(1, processed), 3),
            "avgWallMsPerRecord": round((run_wall_sec * 1000.0) / max(1, processed), 3),
            "throughputRecordsPerSecWall": round(processed / max(0.001, run_wall_sec), 2),
            "throughputRecordsPerSecCpu": round(processed / max(0.001, run_cpu_sec), 2),
            "extractLlmCalls": total_extract_calls,
            "canonicalizeLlmCalls": total_canon_calls,
            "totalLlmCalls": total_extract_calls + total_canon_calls,
            "dictHitCount": total_dict_hits,
            "newGroupsCreated": total_new_groups,
            "budget100kCpuSec": 900.0,
            **totals,
        }

        s5 = _measure_s5_pagination(
            store,
            profile_id,
            final_group_count=totals["finalGroupCount"],
            group_counts_by_attr=totals["groupCountsByAttr"],
            page_size=s5_page_size,
            trials=s5_trials,
        )

        report: dict[str, Any] = {
            "meta": {
                "timestampUtc": _utc_now_iso(),
                "mode": mode,
                "profileName": profile["name"],
                "profileId": profile_id,
                "chunkSize": chunk_sz,
                "concurrency": int(concurrency),
                "useSecondary": bool(use_secondary),
                "includeImages": bool(use_images),
                "defaultModel": default_model_name,
                "advancedModel": advanced_model_name if use_secondary else None,
                "replayDb": str(resolved_replay_db) if resolved_replay_db else None,
                "workDir": str(target_dir),
                "workDirRetained": bool(keep_work_dir or not auto_temp),
                "maxDurationSec": max_duration_sec,
            },
            "s3": s3,
            "s4": s4,
            "s5": s5,
        }
        if include_chunk_series:
            report["chunks"] = chunk_records
        return report
    finally:
        if auto_temp and not keep_work_dir:
            shutil.rmtree(target_dir, ignore_errors=True)


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Offline single-process Product Hub attribute eval & scale benchmark runner (S3/S4/S5)."
    )
    # Input selection
    p.add_argument("--records-jsonl", help="Local JSONL file containing exported emitted records.")
    p.add_argument("--source-store-dir", help="Local DesktopStore SQLite directory (read-only).")
    p.add_argument("--record-ids", help="JSON file of record IDs to run (list or {'recordIds': [...]}).")
    p.add_argument("--dataset", help="Dataset name in emitted_records (used with --limit).")
    p.add_argument("--limit", type=int, default=0, help="Maximum number of records to fetch/run.")
    p.add_argument(
        "--dataset-spec",
        help="Multi-dataset spec 'ds1:n1,ds2:n2' (e.g. xbiao_watch_products:5000,std_sku_products:5000).",
    )
    p.add_argument(
        "--category-filter",
        help="Optional comma-separated category_name/parent_category_name filter when fetching from india.",
    )
    p.add_argument("--ssh-host", default="india", help="SSH host for read-only MySQL fetch (default: india).")
    p.add_argument("--mysql-timeout-sec", type=int, default=900, help="Remote MySQL timeout in seconds (default: 900).")
    p.add_argument("--export-jsonl", help="Optionally save fetched records to a local JSONL file.")
    p.add_argument("--export-only", action="store_true", help="Only export records to --export-jsonl and exit.")

    # Profile selection
    p.add_argument("--profile-json", help="Path to exported profile schema JSON file.")
    p.add_argument("--clone-profile-from-sqlite", help="Path to a local product_intel.db to clone profile schema (read-only).")
    p.add_argument("--clone-profile-from-india", help="Profile ID to read-only clone from india:/opt/product-hub/data/product_intel.db.")
    p.add_argument("--profile-id", help="Profile ID when using --clone-profile-from-sqlite.")
    p.add_argument("--export-profile-json", help="Optionally save cloned profile schema to a JSON file.")

    # Execution mode
    p.add_argument("--engine", choices=["v3", "v4"], default="v3", help="Engine version to run (default: v3).")
    p.add_argument("--v4-profile-dir", help="V4 profile config directory (default: product_intel/profiles/v4).")
    p.add_argument("--m2-release", help="Path to frozen V4 M2 release JSON snapshot (rules, equivalence table, lexicon binding).")
    p.add_argument("--visual-plan-release", help="V4.2 planning release for reproducing the original visual request.")
    p.add_argument("--dry-run", action="store_true", help="V4 trial with logical groups and no item or ledger writes.")
    p.add_argument("--export-predictions", help="Optional output path for attr-eval v2/v3 prediction JSONL (v4).")
    p.add_argument("--export-group-index", help="Optional output path for V4 group catalog & per-item memberships JSON (v4).")
    p.add_argument("--mode", choices=["replay", "mock", "record"], default="mock", help="Model mode: replay, mock, or record.")
    p.add_argument("--replay-db", help="SQLite cassette/v2 bundle path for replay/record mode (defaults to PRODUCT_INTEL_LLM_REPLAY_DB).")
    p.add_argument("--record-db", help="Optional SQLite cassette/v2 bundle path to record model & image events.")
    p.add_argument(
        "--replay-format",
        choices=["auto", "v1", "v2"],
        default="v2",
        help="Replay/record bundle format for v4 (default: v2).",
    )
    p.add_argument(
        "--shared-blob-dir",
        action="append",
        default=[],
        help="Optional external SHA-256 content-addressed image blob directory (repeatable).",
    )
    p.add_argument(
        "--strict-manifest-records",
        action="store_true",
        help="Require exact record_id set match against sealed replay bundle manifest.",
    )
    p.add_argument("--primary-url", default="http://127.0.0.1:18100/v1", help="Primary 9B endpoint base URL (record mode).")
    p.add_argument("--secondary-url", default="http://127.0.0.1:18101/v1", help="Secondary 4B endpoint base URL (record mode).")
    p.add_argument("--default-model", default="WeMM-Ecom-9B-FP8", help="Primary model name in request payloads.")
    p.add_argument("--advanced-model", default="Qwen3-VL-4B-Instruct-FP8", help="Secondary model name in request payloads.")
    p.add_argument("--use-secondary", action="store_true", help="Enable secondary model calls (4B).")
    p.add_argument("--images", dest="include_images", action="store_true", default=None, help="Include record images.")
    p.add_argument("--no-images", dest="include_images", action="store_false", help="Strip record images (default in mock mode).")

    # A11 deterministic offline fault injection (v4 mock/replay)
    p.add_argument(
        "--fault-inject-preset",
        choices=["a11"],
        default=None,
        help="Deterministic offline fault-injection preset for v4 (a11: timeout, http_5xx, empty_response, bad_json, schema_reject, image_fetch_failed).",
    )
    p.add_argument(
        "--fault-manifest-in",
        help="Optional existing attr-eval fault manifest JSON specifying record_id -> fault_type injections (v4).",
    )
    p.add_argument(
        "--export-fault-manifest",
        help="Output path to write the attr-eval --fault-manifest JSON for A11 scoring (v4).",
    )
    p.add_argument(
        "--fault-types",
        help="Optional comma-separated fault types for --fault-inject-preset a11 (default: all 6 A11 types).",
    )
    p.add_argument(
        "--fault-count-per-type",
        type=int,
        default=1,
        help="Number of records injected per fault type for --fault-inject-preset a11 (default: 1).",
    )
    p.add_argument(
        "--fault-seed",
        type=int,
        default=42,
        help="Deterministic RNG seed for selecting injected records under --fault-inject-preset a11 (default: 42).",
    )
    p.add_argument(
        "--strict-image-faults",
        action="store_true",
        help="Treat any image fetch/decode error as explicit FAILED instead of text-only fallback (v4).",
    )

    # Runtime & output
    p.add_argument("--chunk-size", type=int, default=32, help="Records per chunk (default: 32 for S3).")
    p.add_argument("--concurrency", type=int, default=16, help="Intra-chunk async concurrency (default: 16).")
    p.add_argument("--max-duration-sec", type=float, default=None, help="Stop cleanly after this many wall seconds.")
    p.add_argument("--work-dir", help="Isolated temporary SQLite output directory (auto-created if omitted).")
    p.add_argument("--keep-work-dir", action="store_true", help="Keep auto-created temporary directory after run.")
    p.add_argument("--allow-existing-work-dir", action="store_true", help="Allow reusing an existing work-dir.")
    p.add_argument("--preseeded-work-dir", help="Existing pre-seeded scale SQLite work-dir to benchmark/extend (v4).")
    p.add_argument("--preseed-target-groups", type=int, default=0, help="Top up independent benchmark DB to N actual groups before S3/S5 (v4).")
    p.add_argument("--preseed-seed", type=int, default=20261213, help="Fixed deterministic RNG seed for pre-seeded scale DB top-up (default: 20261213).")
    p.add_argument("--s3-tier-benchmark", action="store_true", help="Run §7.3 S3 4-tier (10k/50k/100k/200k) x 4-workload benchmark (+ 200k S5) and exit (v4).")
    p.add_argument("--s3-m3-checkpoints", action="store_true", help="Use conditional M3 commits in the S3 tier benchmark.")
    p.add_argument("--s3-tiers", default="10000,50000,100000,200000", help="Comma-separated target group tiers for --s3-tier-benchmark.")
    p.add_argument("--s3-chunks-per-workload", type=int, default=20, help="Full 32-item chunks per workload per tier in --s3-tier-benchmark (default: 20).")
    p.add_argument("--s5-benchmark-only", action="store_true", help="Run S5 real FastAPI serialized pagination benchmark against --preseeded-work-dir / --work-dir (optionally topping up with --preseed-target-groups) and exit (v4).")
    p.add_argument("--wal-synchronous", choices=["NORMAL", "FULL", "EXTRA"], default="FULL", help="SQLite WAL synchronous mode for V4 writer (default: FULL).")
    p.add_argument("--wal-checkpoint-interval", type=int, default=6, help="Controlled PASSIVE WAL checkpoint interval in chunks for V4 writer (default: 6).")
    p.add_argument("--s5-page-size", type=int, default=50, help="Page size for S5 pagination benchmark (default: 50).")
    p.add_argument("--s5-trials", type=int, default=10, help="Trials per S5 pagination scenario (default: 10).")
    p.add_argument("--progress-interval", type=int, default=25, help="Log progress to stderr every N chunks (0 disables).")
    p.add_argument("--include-chunks", action="store_true", help="Include raw per-chunk array in output JSON.")
    p.add_argument("--output", help="Write JSON report to this file path (also prints summary JSON to stdout).")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    args = parser.parse_args(argv)

    # Dedicated V4 S3 4-tier × 4-workload benchmark mode (plus optional 200k S5)
    if args.s3_tier_benchmark:
        tier_vals = [int(x.strip()) for x in str(args.s3_tiers).split(",") if x.strip()]
        prof_snap = json.loads(Path(args.profile_json).expanduser().resolve().read_text(encoding="utf-8")) if args.profile_json else None
        report = asyncio.run(
            run_s3_tier_benchmark_v4(
                work_dir=args.work_dir,
                keep_work_dir=args.keep_work_dir,
                v4_profile_dir=args.v4_profile_dir,
                profile_bundle=prof_snap,
                m2_release_path=args.m2_release,
                tiers=tier_vals,
                m3_checkpoints=args.s3_m3_checkpoints,
                chunks_per_workload=args.s3_chunks_per_workload,
                chunk_size=args.chunk_size,
                seed=args.preseed_seed,
                wal_synchronous=args.wal_synchronous,
                checkpoint_interval_chunks=args.wal_checkpoint_interval,
                run_s5_at_final_tier=(int(args.s5_trials) > 0),
                s5_page_size=args.s5_page_size,
                s5_trials=args.s5_trials,
                include_chunks=args.include_chunks,
            )
        )
        rendered = json.dumps(report, ensure_ascii=False, indent=2)
        if args.output:
            out_file = Path(args.output).expanduser().resolve()
            out_file.parent.mkdir(parents=True, exist_ok=True)
            out_file.write_text(rendered + "\n", encoding="utf-8")
        print(rendered)
        return 0

    # Dedicated V4 S5 real FastAPI pagination benchmark mode (against preseeded or topped-up DB)
    if args.s5_benchmark_only:
        src_dir = args.preseeded_work_dir or args.work_dir
        auto_tmp = src_dir is None
        target_d = Path(tempfile.mkdtemp(prefix="pi_v4_s5_bench_")) if auto_tmp else Path(src_dir).expanduser().resolve()
        if not auto_tmp:
            _guard_temp_work_dir(target_d, allow_existing=True)
            target_d.mkdir(parents=True, exist_ok=True)
        store_s5 = ProductIntelStore(target_d)
        try:
            profs = store_s5.list_profiles(include_attributes=False)
            if profs:
                pid_s5 = profs[0]["id"]
            else:
                prof_snap = json.loads(Path(args.profile_json).expanduser().resolve().read_text(encoding="utf-8")) if args.profile_json else None
                b_s5 = prof_snap if prof_snap is not None else load_v4_bundle_from_dir(args.v4_profile_dir or DEFAULT_V4_PROFILE_DIR)
                p_obj, _ = import_v4_bundle_to_store(store_s5, b_s5, import_vocab=False)
                pid_s5 = p_obj["id"]
            seed_meta = None
            if args.preseed_target_groups and int(args.preseed_target_groups) > 0:
                seed_meta = seed_v4_scale_groups_db(
                    store_s5,
                    profile_id=pid_s5,
                    target_groups=int(args.preseed_target_groups),
                    seed=int(args.preseed_seed),
                )
            store_s5.close_v4_writer(checkpoint_truncate=True)
            s5_rep = asyncio.run(
                measure_s5_pagination_fastapi(
                    store_s5,
                    pid_s5,
                    page_size=args.s5_page_size,
                    trials=max(1, int(args.s5_trials)),
                )
            )
            env_s5 = collect_runtime_environment(store_s5)
            report = {
                "meta": {
                    "timestampUtc": _utc_now_iso(),
                    "benchmark": "v4_m2_s5_fastapi_pagination",
                    "profileId": pid_s5,
                    "workDir": str(target_d),
                    "preseedInfo": seed_meta,
                },
                "environment": env_s5,
                "s5": s5_rep,
            }
        finally:
            store_s5.close()
            if auto_tmp and not args.keep_work_dir:
                shutil.rmtree(target_d, ignore_errors=True)
        rendered = json.dumps(report, ensure_ascii=False, indent=2)
        if args.output:
            out_file = Path(args.output).expanduser().resolve()
            out_file.parent.mkdir(parents=True, exist_ok=True)
            out_file.write_text(rendered + "\n", encoding="utf-8")
        print(rendered)
        return 0

    record_ids = load_record_ids_json(args.record_ids) if args.record_ids else None
    dataset_specs = parse_dataset_specs(
        dataset=args.dataset,
        limit=args.limit,
        dataset_spec=args.dataset_spec,
    )
    cat_filter = (
        [c.strip() for c in args.category_filter.split(",") if c.strip()]
        if args.category_filter
        else None
    )

    # Stream JSONL directly in 32-record chunks for V4 (never materialize a 100k list in memory!)
    stream_v4_jsonl_path: str | None = None
    records: list[dict[str, Any]] | None = None

    # Offline-first guard in replay mode: select local/bundle path BEFORE any SSH/MySQL/network clients!
    if args.mode == "replay":
        if args.clone_profile_from_india:
            raise ReplayOfflineGuardError(
                "Refusing --clone-profile-from-india in --mode replay; supply local --v4-profile-dir or --profile-json."
            )
        if not args.records_jsonl and not args.source_store_dir:
            bundle_arg = args.replay_db or os.environ.get(ENV_LLM_REPLAY_DB, "").strip()
            if bundle_arg and is_replay_bundle_v2_path(bundle_arg):
                ro_b = ReplayBundle.open_readonly(
                    bundle_arg, shared_blob_dirs=args.shared_blob_dir or None, verify=True
                )
                try:
                    records = ro_b.load_frozen_input_records(record_ids=record_ids)
                finally:
                    ro_b.close()
                if args.limit and args.limit > 0:
                    records = records[: args.limit]
            else:
                raise ReplayOfflineGuardError(
                    "Replay mode forbids SSH/MySQL remote fetch; supply --records-jsonl, --source-store-dir, "
                    "or a v2 replay bundle containing frozen input snapshots."
                )
        elif args.records_jsonl:
            if args.engine == "v4" and not args.export_only:
                stream_v4_jsonl_path = args.records_jsonl
            else:
                records = load_records_from_jsonl(
                    args.records_jsonl,
                    record_ids=record_ids,
                    dataset=args.dataset,
                    limit=args.limit if args.limit > 0 else None,
                    require_id=True,
                )
        else:
            records = load_records_from_local_store(
                args.source_store_dir, local_only=True,
                record_ids=record_ids,
                dataset=args.dataset,
                limit=args.limit if args.limit > 0 else None,
            )
    elif args.records_jsonl:
        if args.engine == "v4" and not args.export_only:
            stream_v4_jsonl_path = args.records_jsonl
        else:
            records = load_records_from_jsonl(
                args.records_jsonl,
                record_ids=record_ids,
                dataset=args.dataset,
                limit=args.limit if args.limit > 0 else None,
                require_id=(args.mode in ("record", "replay")),
            )
    elif args.source_store_dir:
        records = load_records_from_local_store(
            args.source_store_dir,
            record_ids=record_ids,
            dataset=args.dataset,
            limit=args.limit if args.limit > 0 else None,
        )
        if args.export_jsonl:
            out_p = Path(args.export_jsonl).expanduser().resolve()
            out_p.parent.mkdir(parents=True, exist_ok=True)
            with out_p.open("w", encoding="utf-8") as fh:
                for rec in records:
                    fh.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
    else:
        if not record_ids and not dataset_specs:
            parser.error("Provide --records-jsonl, --source-store-dir, --record-ids, --dataset + --limit, or --dataset-spec.")
        if args.export_jsonl:
            _, exported_cnt = fetch_records_from_india_ssh(
                record_ids=record_ids,
                dataset_specs=dataset_specs,
                export_jsonl_path=args.export_jsonl,
                ssh_host=args.ssh_host,
                mysql_timeout_sec=args.mysql_timeout_sec,
                category_filter=cat_filter,
            )
            if args.export_only:
                print(json.dumps({"exported": exported_cnt, "path": str(Path(args.export_jsonl).resolve())}, ensure_ascii=False, indent=2))
                return 0
            records = load_records_from_jsonl(
                args.export_jsonl,
                require_id=(args.mode in ("record", "replay")),
            )
        else:
            if args.export_only:
                parser.error("--export-only requires --export-jsonl.")
            records, _ = fetch_records_from_india_ssh(
                record_ids=record_ids,
                dataset_specs=dataset_specs,
                ssh_host=args.ssh_host,
                mysql_timeout_sec=args.mysql_timeout_sec,
                category_filter=cat_filter,
            )

    if args.export_only:
        print(json.dumps({"exported": len(records), "path": args.export_jsonl}, ensure_ascii=False, indent=2))
        return 0

    profile_snapshot: dict[str, Any] | None = None
    if args.profile_json:
        profile_snapshot = json.loads(Path(args.profile_json).expanduser().resolve().read_text(encoding="utf-8"))
    elif args.clone_profile_from_sqlite:
        if not args.profile_id:
            parser.error("--clone-profile-from-sqlite requires --profile-id.")
        profile_snapshot = export_profile_snapshot_from_sqlite(args.clone_profile_from_sqlite, args.profile_id)
    elif args.clone_profile_from_india:
        profile_snapshot = export_profile_snapshot_from_india_ssh(
            args.clone_profile_from_india,
            ssh_host=args.ssh_host,
        )

    if profile_snapshot is not None and args.export_profile_json:
        ep = Path(args.export_profile_json).expanduser().resolve()
        ep.parent.mkdir(parents=True, exist_ok=True)
        ep.write_text(json.dumps(profile_snapshot, ensure_ascii=False, indent=2), encoding="utf-8")

    if args.engine == "v4":
        explicit_s5 = any(tok == "--s5-trials" or tok.startswith("--s5-trials=") for tok in raw_argv)
        eff_s5_trials = int(args.s5_trials) if (args.mode == "mock" or explicit_s5) else 0
        report = asyncio.run(
            run_offline_eval_v4(
                records=records,
                records_jsonl=stream_v4_jsonl_path,
                record_ids=record_ids if stream_v4_jsonl_path else None,
                dataset=args.dataset if stream_v4_jsonl_path else None,
                limit=(args.limit if args.limit > 0 else None) if stream_v4_jsonl_path else None,
                mode=args.mode,
                v4_profile_dir=args.v4_profile_dir,
                profile_bundle=profile_snapshot,
                m2_release_path=args.m2_release,
                visual_plan_release=args.visual_plan_release,
                persist_result=not args.dry_run,
                replay_db_path=args.replay_db,
                record_db_path=args.record_db,
                replay_format=args.replay_format,
                shared_blob_dirs=args.shared_blob_dir or None,
                strict_manifest_records=args.strict_manifest_records,
                work_dir=args.work_dir,
                keep_work_dir=args.keep_work_dir,
                allow_existing_work_dir=args.allow_existing_work_dir,
                chunk_size=args.chunk_size,
                concurrency=args.concurrency,
                use_secondary=True if args.use_secondary or args.mode in ("record", "replay") else False,
                include_images=args.include_images,
                default_model_name=args.default_model,
                advanced_model_name=args.advanced_model,
                primary_url=args.primary_url,
                secondary_url=args.secondary_url,
                export_predictions_path=args.export_predictions,
                export_group_index_path=args.export_group_index,
                fault_inject_preset=args.fault_inject_preset,
                fault_manifest_in=args.fault_manifest_in,
                export_fault_manifest_path=args.export_fault_manifest,
                fault_types=(
                    [t.strip() for t in args.fault_types.split(",") if t.strip()]
                    if args.fault_types
                    else None
                ),
                fault_count_per_type=args.fault_count_per_type,
                fault_seed=args.fault_seed,
                strict_image_faults=args.strict_image_faults,
                include_chunk_series=args.include_chunks,
                progress_interval_chunks=args.progress_interval,
                preseeded_work_dir=args.preseeded_work_dir,
                preseed_target_groups=args.preseed_target_groups,
                preseed_seed=args.preseed_seed,
                s5_page_size=args.s5_page_size,
                s5_trials=eff_s5_trials,
                wal_synchronous=args.wal_synchronous,
                wal_checkpoint_interval=args.wal_checkpoint_interval,
            )
        )
    else:
        report = asyncio.run(
            run_offline_eval(
                records=records,
                mode=args.mode,
                replay_db_path=args.replay_db,
                record_db_path=args.record_db,
                profile_snapshot=profile_snapshot,
                work_dir=args.work_dir,
                keep_work_dir=args.keep_work_dir,
                allow_existing_work_dir=args.allow_existing_work_dir,
                chunk_size=args.chunk_size,
                concurrency=args.concurrency,
                use_secondary=args.use_secondary,
                include_images=args.include_images,
                default_model_name=args.default_model,
                advanced_model_name=args.advanced_model,
                max_duration_sec=args.max_duration_sec,
                s5_page_size=args.s5_page_size,
                s5_trials=args.s5_trials,
                progress_interval_chunks=args.progress_interval,
                include_chunk_series=args.include_chunks,
            )
        )

    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        out_file = Path(args.output).expanduser().resolve()
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
