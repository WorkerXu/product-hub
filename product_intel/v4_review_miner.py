"""V4 M2 Phase C offline review candidate miner (CPU-only, allowlist-isolated).

Implements M2 design §§2 & 6.1:
- Strict development allowlist verification (SHA-256) and ID inner-join fetch.
- Post-fetch subset assertion: aborts immediately if any record ID falls outside the allowlist.
- Never reads or requires any sealed/evaluation exclusion list.
- Mines three candidate classes using pure CPU extraction (zero GPU/network calls, zero hardcoded domain terms):
    1. `oov`: grounded out-of-vocabulary evidences captured by V4 extraction.
    2. `scope_conflict`: matched values invalidated or colliding on brand/attribute scope.
    3. `nickname_clue`: localizable nickname/alias clues in bound fields (including style-matched
       non-canonical surfaces when a brand-scoped attribute is missing, dedicated alias/series
       fields, and colliding/brand-only lexicon surfaces under a verified brand).
- Deduplicates by `(batch_id, attr_code, brand_scope, normalized_surface)` with exact
  cross-source same-product deduplication (`distinct_item_count`) and deterministic 3-5
  representative samples (text snippets + image references for M2.5 human review only).
- Overwrites existing rows for the same `batch_id` cleanly (never accumulates stale counts)
  and records full batch provenance (`sourceVersion`, allowlist SHA-256, stage counts) in `pi_jobs`.
"""

from __future__ import annotations

import asyncio
from collections import Counter, defaultdict, deque
from concurrent.futures import Future, ProcessPoolExecutor
from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
import multiprocessing
from pathlib import Path
import sqlite3
import subprocess
import base64
import time
from typing import Any, Iterable, Iterator, Mapping

from geefox_actuator.models.events import utc_now_iso
from product_intel.model_client import ChatCompletionResult
from product_intel.store import ProductIntelStore
from product_intel.v4_extractor import extract_branch_attributes_v4
from product_intel.v4_grouping import apply_v4_m2_grouping, restore_m1_base_attributes
from product_intel.v4_ledger import build_v4_item_key
from product_intel.v4_m2_release import (
    CompiledM2Release,
    build_base_m2_release_from_lexicon,
    compile_m2_release,
    format_scope_key,
)
from product_intel.v4_parsers import nfkc_clean
from product_intel.v4_profile import CompiledV4Profile, load_v4_profile_from_store
from product_intel.v4_router import extract_record_fields, route_cpu


class AllowlistVerificationError(ValueError):
    """Raised when an allowlist file fails SHA-256 or structural validation."""


class AllowlistViolationError(RuntimeError):
    """Raised if any fetched record ID falls outside the verified development allowlist."""


@dataclass(frozen=True, slots=True)
class AllowlistManifest:
    path: str
    schema_version: str
    record_ids: tuple[str, ...]
    id_set: frozenset[str]
    record_ids_sha256: str
    file_sha256: str
    source_snapshot: Mapping[str, Any]
    source_version: str


def compute_record_ids_sha256(record_ids: Iterable[str]) -> str:
    """Compute canonical SHA-256 of UTF-8 newline-joined sorted unique record IDs."""
    sorted_ids = sorted({str(rid).strip() for rid in record_ids if str(rid or "").strip()})
    joined = "\n".join(sorted_ids).encode("utf-8")
    return hashlib.sha256(joined).hexdigest()


def load_and_verify_allowlist(
    allowlist_path: str | Path,
    *,
    expected_sha256: str | None = None,
) -> AllowlistManifest:
    """Load and cryptographically verify a development allowlist JSON file."""
    p = Path(allowlist_path).expanduser().resolve()
    if not p.is_file():
        raise AllowlistVerificationError(f"Allowlist file not found: {p}")
    raw_bytes = p.read_bytes()
    file_sha = hashlib.sha256(raw_bytes).hexdigest()
    try:
        doc = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        raise AllowlistVerificationError(f"Allowlist JSON parse failed for {p}: {exc}") from exc

    source_snapshot: dict[str, Any] = {}
    schema_version = "allowed-ids-v1"
    declared_sha = ""
    raw_ids: Any = None

    if isinstance(doc, list):
        raw_ids = doc
    elif isinstance(doc, Mapping):
        schema_version = str(doc.get("schema_version") or doc.get("schemaVersion") or "allowed-ids-v1")
        if isinstance(doc.get("source_snapshot"), Mapping):
            source_snapshot = dict(doc["source_snapshot"])
        elif isinstance(doc.get("sourceSnapshot"), Mapping):
            source_snapshot = dict(doc["sourceSnapshot"])
        declared_sha = str(
            doc.get("record_ids_sha256")
            or doc.get("recordIdsSha256")
            or doc.get("sha256")
            or ""
        ).strip()
        for key in ("record_ids", "recordIds", "allowed_ids", "allowedIds", "ids"):
            if key in doc and isinstance(doc[key], list):
                raw_ids = doc[key]
                break
    if not isinstance(raw_ids, list):
        raise AllowlistVerificationError(f"Allowlist file {p} does not contain a valid 'record_ids' list.")

    ordered_ids: list[str] = []
    seen: set[str] = set()
    for entry in raw_ids:
        rid = (
            str(entry.get("id") or entry.get("record_id") or entry.get("recordId") or "").strip()
            if isinstance(entry, Mapping)
            else str(entry or "").strip()
        )
        if rid and rid not in seen:
            seen.add(rid)
            ordered_ids.append(rid)

    if isinstance(doc, Mapping) and doc.get("allowed_count") is not None:
        exp_cnt = int(doc["allowed_count"])
        if exp_cnt != len(ordered_ids):
            raise AllowlistVerificationError(
                f"Allowlist count mismatch in {p}: declared allowed_count={exp_cnt}, actual={len(ordered_ids)}."
            )

    ids_sha = compute_record_ids_sha256(ordered_ids)
    if declared_sha and ids_sha != declared_sha:
        raise AllowlistVerificationError(
            f"Allowlist record_ids SHA-256 mismatch in {p}: declared={declared_sha}, actual={ids_sha}."
        )
    if expected_sha256:
        exp_clean = str(expected_sha256).strip().lower()
        if exp_clean not in (ids_sha.lower(), file_sha.lower()):
            raise AllowlistVerificationError(
                f"Allowlist SHA-256 mismatch for {p}: expected={exp_clean}, "
                f"record_ids_sha256={ids_sha}, file_sha256={file_sha}."
            )

    source_version = str(
        source_snapshot.get("high_watermark_emitted_at")
        or source_snapshot.get("version")
        or source_snapshot.get("database")
        or f"allowlist:{ids_sha[:12]}"
    ).strip()

    return AllowlistManifest(
        path=str(p),
        schema_version=schema_version,
        record_ids=tuple(ordered_ids),
        id_set=frozenset(ordered_ids),
        record_ids_sha256=ids_sha,
        file_sha256=file_sha,
        source_snapshot=source_snapshot,
        source_version=source_version,
    )


def verify_records_subset_of_allowlist(
    record_ids: Iterable[str],
    allowlist: AllowlistManifest,
) -> tuple[int, str]:
    """Assert that every fetched record ID belongs strictly to `allowlist.id_set`."""
    used: set[str] = set()
    disallowed: list[str] = []
    for rid in record_ids:
        s = str(rid or "").strip()
        if not s or s not in allowlist.id_set:
            if len(disallowed) < 10:
                disallowed.append(s)
        else:
            used.add(s)
    if disallowed:
        raise AllowlistViolationError(
            f"Fetched record(s) outside verified allowlist ({len(disallowed)}+ violations): {disallowed}"
        )
    return len(used), compute_record_ids_sha256(used)


def compute_cross_product_key(
    *,
    source_dataset: str,
    source_record_id: str,
    payload: Mapping[str, Any] | None = None,
    item_key: str | None = None,
) -> str:
    """Compute deterministic cross-source product key (falls back to dataset:record_id)."""
    if isinstance(payload, Mapping):
        for k in ("std_sku_id", "mapped_standard_sku_id", "standard_sku_id"):
            val = payload.get(k)
            if val is not None and not isinstance(val, bool):
                s = str(val).strip()
                if s and s != "0":
                    return f"std_sku:{s}"
        ahs_id = payload.get("ahs_sku_id")
        if ahs_id is not None and not isinstance(ahs_id, bool):
            s = str(ahs_id).strip()
            if s and s != "0":
                return f"ahs_sku:{s}"
    if item_key:
        return str(item_key)
    return build_v4_item_key(
        source_dataset=source_dataset,
        source_record_id=source_record_id,
        content_hash="",
    )


def _normalize_raw_record(raw: Mapping[str, Any]) -> dict[str, Any]:
    rid = str(raw.get("id") or raw.get("recordId") or raw.get("record_id") or "").strip()
    ds = str(
        raw.get("datasetName") or raw.get("dataset_name") or raw.get("sourceDataset") or raw.get("source_dataset") or ""
    ).strip()
    rev = str(raw.get("sourceRevision") or raw.get("source_revision") or raw.get("emitted_at") or "").strip() or None
    payload = raw.get("payload")
    if payload is None and isinstance(raw.get("item"), Mapping):
        payload = raw["item"]
    if payload is None and isinstance(raw.get("payload_json"), str):
        payload = json.loads(raw["payload_json"])
    if not isinstance(payload, Mapping):
        payload = dict(raw)
    out: dict[str, Any] = {
        "id": rid,
        "recordId": rid,
        "datasetName": ds,
        "sourceDataset": ds,
        "item": dict(payload),
        "payload": dict(payload),
    }
    if rev:
        out["sourceRevision"] = rev
    if isinstance(raw.get("images"), list):
        out["images"] = [str(x).strip() for x in raw["images"] if str(x or "").strip()]
    return out


def iter_allowed_records_from_iterable(
    records: Iterable[Mapping[str, Any]],
    allowlist: AllowlistManifest,
    *,
    datasets: frozenset[str] | None = None,
    limit: int | None = None,
    strict_reject_foreign: bool = False,
) -> Iterator[dict[str, Any]]:
    """Inner-join an in-memory/streamed record iterable strictly against `allowlist.id_set`."""
    yielded = 0
    for raw in records:
        rec = _normalize_raw_record(raw)
        rid = rec["id"]
        if rid not in allowlist.id_set:
            if strict_reject_foreign:
                raise AllowlistViolationError(f"Record ID '{rid}' is not in verified allowlist.")
            continue
        if datasets and rec["datasetName"] and rec["datasetName"] not in datasets:
            continue
        # Post-filter subset verification invariant
        if rid not in allowlist.id_set:
            raise AllowlistViolationError(f"Post-fetch subset check failed for '{rid}'.")
        yield rec
        yielded += 1
        if limit is not None and limit > 0 and yielded >= limit:
            return


def iter_allowed_records_from_jsonl(
    jsonl_path: str | Path,
    allowlist: AllowlistManifest,
    *,
    datasets: frozenset[str] | None = None,
    limit: int | None = None,
) -> Iterator[dict[str, Any]]:
    """Stream a JSONL file inner-joined strictly by ID against `allowlist.id_set`."""
    p = Path(jsonl_path).expanduser().resolve()
    if not p.is_file():
        raise FileNotFoundError(f"Records JSONL not found: {p}")

    def _raw_iter() -> Iterator[Mapping[str, Any]]:
        with p.open("r", encoding="utf-8") as fh:
            for line in fh:
                s = line.strip()
                if not s:
                    continue
                obj = json.loads(s)
                if isinstance(obj, Mapping):
                    yield obj

    yield from iter_allowed_records_from_iterable(
        _raw_iter(),
        allowlist,
        datasets=datasets,
        limit=limit,
    )


def iter_allowed_records_from_local_db(
    data_dir: str | Path,
    allowlist: AllowlistManifest,
    *,
    datasets: frozenset[str] | None = None,
    limit: int | None = None,
    id_batch_size: int = 1000,
    timeout_sec: int = 900,
) -> Iterator[dict[str, Any]]:
    """Read-only inner-join fetch of `emitted_records` strictly by allowlist ID batches."""
    import backend.db_adapter as dba

    dd = Path(data_dir).expanduser().resolve()
    cfg = dba.load_storage_config(dd)
    adapter = dba.DatabaseAdapter(dd, cfg)
    tbl = adapter.t("emitted_records")
    engine = adapter.engine

    if engine == "sqlite":
        db_path = dd / "desktop.db"
        if not db_path.is_file():
            raise FileNotFoundError(f"Local desktop.db not found at {db_path}")
        raw_conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=30.0)
        raw_conn.row_factory = sqlite3.Row
        raw_conn.execute("PRAGMA query_only = ON;")
        conn = dba.DBConnection(raw_conn, engine="sqlite")
    else:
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

    yielded = 0
    ds_list = sorted(datasets) if datasets else []
    try:
        ids = allowlist.record_ids
        step = max(50, min(int(id_batch_size), 2000))
        for off in range(0, len(ids), step):
            batch_ids = list(ids[off : off + step])
            ph = ",".join("?" for _ in batch_ids)
            if ds_list:
                ds_ph = ",".join("?" for _ in ds_list)
                sql = (
                    f"SELECT id, dataset_name, emitted_at, payload_json FROM {tbl} "
                    f"WHERE id IN ({ph}) AND dataset_name IN ({ds_ph})"
                )
                params: list[Any] = [*batch_ids, *ds_list]
            else:
                sql = f"SELECT id, dataset_name, emitted_at, payload_json FROM {tbl} WHERE id IN ({ph})"
                params = batch_ids
            rows = conn.execute(sql, params).fetchall()
            # Keep deterministic order matching batch_ids
            by_id = {str(r["id"]): r for r in rows}
            for rid in batch_ids:
                r = by_id.get(rid)
                if r is None:
                    continue
                fetched_id = str(r["id"])
                if fetched_id not in allowlist.id_set:
                    raise AllowlistViolationError(f"DB fetch returned disallowed ID: {fetched_id}")
                payload_obj = json.loads(r["payload_json"]) if isinstance(r["payload_json"], str) else r["payload_json"]
                yield {
                    "id": fetched_id,
                    "recordId": fetched_id,
                    "datasetName": str(r["dataset_name"] or ""),
                    "sourceDataset": str(r["dataset_name"] or ""),
                    "sourceRevision": str(r["emitted_at"] or "") or None,
                    "item": payload_obj if isinstance(payload_obj, dict) else {},
                    "payload": payload_obj if isinstance(payload_obj, dict) else {},
                }
                yielded += 1
                if limit is not None and limit > 0 and yielded >= limit:
                    return
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
        conn.close()


_INDIA_ALLOWLIST_STREAM_SCRIPT = r"""
import hashlib, json, sqlite3, sys
from pathlib import Path
import backend.db_adapter as dba

def _main():
    req = json.loads(sys.stdin.read())
    data_dir = Path(req["data_dir"]).expanduser().resolve()
    t_sec = max(int(req.get("timeout_sec") or 1800), 15)
    cfg = dba.load_storage_config(data_dir)
    adapter = dba.DatabaseAdapter(data_dir, cfg)
    tbl = adapter.t("emitted_records")
    engine = adapter.engine
    datasets = [str(d).strip() for d in (req.get("datasets") or []) if str(d).strip()]
    limit_n = int(req.get("limit") or 0)

    remote_allow_path = req.get("remote_allowlist_path")
    expected_sha = str(req.get("expected_record_ids_sha256") or "").strip()
    if remote_allow_path:
        doc = json.loads(Path(remote_allow_path).expanduser().resolve().read_text(encoding="utf-8"))
        rids = list(doc.get("record_ids") or doc.get("recordIds") or [])
        actual_sha = hashlib.sha256("\n".join(sorted(set(rids))).encode("utf-8")).hexdigest()
        if expected_sha and actual_sha != expected_sha:
            raise RuntimeError(f"Remote allowlist SHA-256 mismatch: {actual_sha} != {expected_sha}")
    else:
        rids = req.get("record_ids") or []
    allowed_set = set(rids)

    if engine == "sqlite":
        db_path = data_dir / "desktop.db"
        raw_conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=30.0)
        raw_conn.row_factory = sqlite3.Row
        raw_conn.execute("PRAGMA query_only = ON;")
        conn = dba.DBConnection(raw_conn, engine="sqlite")
    else:
        raw_conn = dba._open_remote_connection(cfg, timeout_sec=t_sec)
        conn = dba.DBConnection(raw_conn, engine=engine)
        if engine == "mysql":
            conn.execute("SET SESSION TRANSACTION READ ONLY")
            conn.execute("START TRANSACTION READ ONLY")
        elif engine == "postgresql":
            conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
            conn.execute("START TRANSACTION READ ONLY")

    emitted = 0
    out = sys.stdout
    try:
        for off in range(0, len(rids), 1000):
            chunk = rids[off:off+1000]
            ph = ",".join("?" for _ in chunk)
            if datasets:
                ds_ph = ",".join("?" for _ in datasets)
                rows = conn.execute(
                    f"SELECT id, dataset_name, emitted_at, payload_json FROM {tbl} WHERE id IN ({ph}) AND dataset_name IN ({ds_ph})",
                    [*chunk, *datasets],
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT id, dataset_name, emitted_at, payload_json FROM {tbl} WHERE id IN ({ph})",
                    chunk,
                ).fetchall()
            by_id = {str(r["id"]): r for r in rows}
            for rid in chunk:
                r = by_id.get(rid)
                if r is None:
                    continue
                fid = str(r["id"])
                if fid not in allowed_set:
                    raise RuntimeError(f"Disallowed record_id returned: {fid}")
                rec = {
                    "id": fid,
                    "datasetName": str(r["dataset_name"] or ""),
                    "sourceRevision": str(r["emitted_at"] or ""),
                    "payload": json.loads(r["payload_json"]),
                }
                out.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
                emitted += 1
                if limit_n > 0 and emitted >= limit_n:
                    out.flush()
                    return
            out.flush()
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
        conn.close()

_main()
"""


def iter_allowed_records_from_india_ssh(
    allowlist: AllowlistManifest,
    *,
    datasets: frozenset[str] | None = None,
    limit: int | None = None,
    ssh_host: str = "india",
    remote_python: str = "/opt/product-hub/.venv/bin/python",
    remote_app_dir: str = "/opt/product-hub",
    remote_data_dir: str = "/opt/product-hub/data",
    remote_allowlist_path: str | None = None,
    mysql_timeout_sec: int = 1800,
) -> Iterator[dict[str, Any]]:
    """Stream strictly allowlist-inner-joined records read-only from india MySQL via SSH."""
    import threading

    req_cfg: dict[str, Any] = {
        "data_dir": remote_data_dir,
        "timeout_sec": int(mysql_timeout_sec),
        "datasets": sorted(datasets) if datasets else [],
        "limit": int(limit or 0),
        "expected_record_ids_sha256": allowlist.record_ids_sha256,
    }
    if remote_allowlist_path:
        req_cfg["remote_allowlist_path"] = str(remote_allowlist_path)
    else:
        req_cfg["record_ids"] = list(allowlist.record_ids)

    b64 = base64.b64encode(_INDIA_ALLOWLIST_STREAM_SCRIPT.encode("utf-8")).decode("ascii")
    cmd = [
        "ssh",
        ssh_host,
        f"cd {remote_app_dir} && {remote_python} -c \"import base64; exec(base64.b64decode('{b64}').decode('utf-8'))\"",
    ]
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

    payload_text = json.dumps(req_cfg, ensure_ascii=False)

    def _feed() -> None:
        try:
            proc.stdin.write(payload_text)
        except BrokenPipeError:
            pass
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass

    feeder = threading.Thread(target=_feed, daemon=True)
    feeder.start()

    try:
        for line in proc.stdout:
            s = line.strip()
            if not s:
                continue
            obj = json.loads(s)
            rec = _normalize_raw_record(obj)
            if rec["id"] not in allowlist.id_set:
                raise AllowlistViolationError(f"SSH stream returned disallowed record ID: {rec['id']}")
            yield rec
    finally:
        feeder.join(timeout=5.0)
        stderr_txt = proc.stderr.read()
        rc = proc.wait()
        if rc != 0:
            raise RuntimeError(f"SSH allowlist stream failed (exit={rc}): {stderr_txt.strip()}")


class _CpuOnlyNoLlmModelClient:
    """Zero-network, zero-GPU stub passed to V4 extraction when mining strictly on CPU."""

    replay_bundle = None
    replay_mode = "off"

    async def chat_completion(
        self,
        *,
        required_json_keys: list[str] | None = None,
        **kwargs: Any,
    ) -> ChatCompletionResult:
        parsed: dict[str, Any] = {}
        for k in (required_json_keys or []):
            parsed[str(k)] = {
                "status": "missing",
                "value": None,
                "rawValue": None,
                "sourceField": "",
                "span": "",
            }
        return ChatCompletionResult(
            content="{}",
            reasoning="",
            parsedJson=parsed,
            model="cpu-only-miner-stub",
            tier="default",
            thinkingMode=False,
            finishReason="stop",
            retriedForTruncation=False,
            usage={},
            latencyMs=0.0,
            requestPayload={},
        )


def _ascii_boundary_ok(haystack: str, start: int, end: int) -> bool:
    if start > 0 and haystack[start - 1].isascii() and haystack[start - 1].isalnum():
        if haystack[start].isascii() and haystack[start].isalnum():
            return False
    if end < len(haystack) and haystack[end - 1].isascii() and haystack[end - 1].isalnum():
        if haystack[end].isascii() and haystack[end].isalnum():
            return False
    return True


def _build_clue_scan_index(
    m2_release: CompiledM2Release,
    scoped_attrs: frozenset[str],
) -> tuple[dict[str, dict[str, tuple[tuple[str, str], ...]]], frozenset[tuple[str, str]]]:
    """Build category-scoped O(1) first-char scan index over brand-only & cross-attr surfaces (zero hardcoded words)."""
    lex = m2_release.lexicon
    # Map (category_or_star, attr_code) -> set of normalized surfaces
    surfaces_by_cat_attr: dict[tuple[str, str], set[str]] = defaultdict(set)

    # 1. Brand-only surfaces from release, scoped to their concepts' categories
    if m2_release.brand_only_surfaces_by_concept:
        for (ac, cid), norm_sfs in m2_release.brand_only_surfaces_by_concept.items():
            if ac not in scoped_attrs:
                continue
            ent = lex.concepts.get(cid)
            cats = tuple(ent.categories) if (ent is not None and ent.categories) else ("*",)
            for norm_sf in norm_sfs:
                if len(norm_sf) >= 2 and not (norm_sf.isascii() and len(norm_sf) < 3):
                    for cat in cats:
                        surfaces_by_cat_attr[(cat, ac)].add(norm_sf)
    elif m2_release.brand_only_allowed_brands:
        for (ac, norm_sf) in m2_release.brand_only_allowed_brands:
            if ac in scoped_attrs and len(norm_sf) >= 2 and not (norm_sf.isascii() and len(norm_sf) < 3):
                surfaces_by_cat_attr[("*", ac)].add(norm_sf)

    # 2. Cross-attr collision surfaces (e.g. style/color/shape synonyms colliding with brand-scoped attrs)
    cross_attr_surfs: set[tuple[str, str]] = set()
    for item in (m2_release.cross_attr_collisions or ()):
        sf = str(item.get("surface") or "").strip()
        if not sf:
            continue
        app_attrs = item.get("applicable_attrs") or item.get("applicableAttrs") or []
        cats_for_item: set[str] = set()
        for a in app_attrs:
            na = lex.normalize(sf, attr_code=str(a))
            if na:
                cross_attr_surfs.add((str(a), na))
        # Derive categories from matching concepts of this surface across scoped/applicable attrs
        for sc_attr in scoped_attrs:
            ns = lex.normalize(sf, attr_code=sc_attr)
            if not ns or len(ns) < 2 or (ns.isascii() and len(ns) < 3):
                continue
            for cid in (item.get("series_concept_ids") or item.get("seriesConceptIds") or []):
                ent = lex.concepts.get(str(cid))
                if ent is not None and ent.categories:
                    cats_for_item.update(ent.categories)
            if not cats_for_item:
                cats_for_item.add("*")
            for cat in cats_for_item:
                surfaces_by_cat_attr[(cat, sc_attr)].add(ns)

    # Build per-category first-char index (merging "*" into each explicit category + keeping "*" fallback)
    all_cats = {cat for (cat, _ac) in surfaces_by_cat_attr.keys()}
    star_entries: dict[str, set[str]] = defaultdict(set)
    for (cat, ac), nset in surfaces_by_cat_attr.items():
        if cat == "*":
            star_entries[ac].update(nset)

    by_cat_fc: dict[str, dict[str, tuple[tuple[str, str], ...]]] = {}
    for cat in sorted(all_cats | {"*"}):
        merged_by_attr: dict[str, set[str]] = defaultdict(set)
        for ac, nset in star_entries.items():
            merged_by_attr[ac].update(nset)
        if cat != "*":
            for (c2, ac), nset in surfaces_by_cat_attr.items():
                if c2 == cat:
                    merged_by_attr[ac].update(nset)
        fc_index: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for ac, nset in merged_by_attr.items():
            for ns in sorted(nset, key=lambda s: (-len(s), s)):
                fc_index[ns[0]].append((ac, ns))
        by_cat_fc[cat] = {ch: tuple(vals) for ch, vals in fc_index.items()}
    return by_cat_fc, frozenset(cross_attr_surfs)


def _find_brand_spans(norm_text: str, brand_surfs_norm: tuple[str, ...]) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    if not norm_text or not brand_surfs_norm:
        return spans
    for bs in brand_surfs_norm:
        if len(bs) < 2 or bs not in norm_text:
            continue
        pos = norm_text.find(bs)
        while pos >= 0:
            end = pos + len(bs)
            if _ascii_boundary_ok(norm_text, pos, end):
                spans.append((pos, end))
            pos = norm_text.find(bs, pos + 1)
    return spans


def _overlaps(span: tuple[int, int], blocked: list[tuple[int, int]]) -> bool:
    s0, e0 = span
    for s1, e1 in blocked:
        if s0 < e1 and s1 < e0:
            return True
    return False


def _truncate_snippets(field_texts: Mapping[str, str], max_fields: int = 8, max_len: int = 180) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in field_texts.items():
        if len(out) >= max_fields:
            break
        s = str(v or "").strip()
        if not s:
            continue
        out[str(k)] = s[:max_len] + ("..." if len(s) > max_len else "")
    return out


@dataclass(slots=True)
class _CandidateBucket:
    attr_code: str
    brand_scope: str
    normalized_surface: str
    raw_surface_counts: Counter[str]
    kind_counts: Counter[str]
    product_keys: set[str]
    samples: list[dict[str, Any]]
    sample_product_keys: set[str]
    suggested_action: str | None = None
    suggested_target_concept_id: str | None = None
    suggested_target_name: str | None = None
    suggested_rule_kind: str = "nickname"

    def add_observation(
        self,
        *,
        cross_product_key: str,
        raw_surface: str,
        candidate_kind: str,
        sample: dict[str, Any],
        max_samples: int = 5,
    ) -> None:
        self.raw_surface_counts[raw_surface] += 1
        self.kind_counts[candidate_kind] += 1
        is_new_product = cross_product_key not in self.product_keys
        if is_new_product:
            self.product_keys.add(cross_product_key)

        if cross_product_key in self.sample_product_keys:
            return
        if len(self.samples) < max_samples:
            self.samples.append(sample)
            self.sample_product_keys.add(cross_product_key)
            return

        # Deterministic diversity replacement: prefer unseen dataset / candidate_kind / sourceField / rawSurface
        seen_ds = {s["sourceDataset"] for s in self.samples}
        seen_kinds = {s["candidateKind"] for s in self.samples}
        seen_fields = {s["sourceField"] for s in self.samples}
        seen_raw = {s["rawSurface"] for s in self.samples}

        improves_diversity = (
            (sample["sourceDataset"] not in seen_ds)
            or (sample["candidateKind"] not in seen_kinds)
            or (sample["sourceField"] not in seen_fields)
            or (sample["rawSurface"] not in seen_raw)
        )
        if not improves_diversity:
            return

        # Replace the lexicographically largest sample that shares a duplicate dataset/kind with another sample
        ds_counts = Counter(s["sourceDataset"] for s in self.samples)
        replace_idx: int | None = None
        for i in range(len(self.samples) - 1, -1, -1):
            cand_s = self.samples[i]
            if ds_counts[cand_s["sourceDataset"]] > 1:
                if replace_idx is None or cand_s["itemKey"] > self.samples[replace_idx]["itemKey"]:
                    replace_idx = i
        if replace_idx is not None:
            old_pk = self.samples[replace_idx]["crossProductKey"]
            self.sample_product_keys.discard(old_pk)
            self.samples[replace_idx] = sample
            self.sample_product_keys.add(cross_product_key)


def _compute_candidate_suggestion(
    *,
    attr_code: str,
    brand_scope: str,
    normalized_surface: str,
    dominant_kind: str,
    m2_release: CompiledM2Release,
    is_brand_scoped_attr: bool,
) -> tuple[str, str | None, str | None, str]:
    lex = m2_release.lexicon
    if is_brand_scoped_attr and not brand_scope:
        return "scope_fix", None, None, "nickname"

    lk = lex.lookup(
        attr_code,
        normalized_surface,
        category=None,
        brand_concept_id=brand_scope or None,
    )
    if lk.matched and lk.concept_id:
        rep_cid = m2_release.resolve_representative_concept_id(lk.concept_id)
        ent = lex.concepts.get(rep_cid) if rep_cid else None
        if rep_cid and ent is not None:
            if ent.brand_scopes:
                rep_brands = {m2_release.resolve_representative_concept_id(b) or b for b in ent.brand_scopes}
                if brand_scope and brand_scope in rep_brands:
                    return (
                        "brand_scoped_nickname" if dominant_kind == "nickname_clue" else "map_to_concept",
                        rep_cid,
                        ent.canonical_label,
                        "nickname" if dominant_kind == "nickname_clue" else "synonym",
                    )
                return "scope_fix", None, None, "nickname"
            return "map_to_concept", rep_cid, ent.canonical_label, "synonym"

    if dominant_kind == "scope_conflict":
        return "scope_fix", None, None, "nickname"
    if dominant_kind == "nickname_clue":
        return "brand_scoped_nickname" if brand_scope else "review_clue", None, None, "nickname"
    return "review_oov", None, None, "synonym"


def _mine_signals_from_grouped_item(
    *,
    compiled: CompiledV4Profile,
    m2_release: CompiledM2Release,
    grouped_res: Mapping[str, Any],
    field_texts: Mapping[str, str],
    images: list[str],
    binding: Mapping[str, Any] | None,
    payload: Mapping[str, Any] | None,
    source_revision: str | None,
    scoped_attrs: frozenset[str],
    clue_fc_index: Mapping[str, Mapping[str, tuple[tuple[str, str], ...]]],
    cross_attr_surfs: frozenset[tuple[str, str]],
    buckets: dict[tuple[str, str, str], _CandidateBucket],
    stage_counts: dict[str, Any],
    max_samples: int = 5,
) -> None:
    """Extract all 3 candidate signal classes from ONE grouped V4 item result."""
    lex = m2_release.lexicon
    category = str(grouped_res.get("category") or "").strip()
    branch = compiled.branches_by_category.get(category)
    if branch is None or branch.terminal:
        return

    rid = str(grouped_res.get("recordId") or "").strip()
    ds = str(grouped_res.get("sourceDataset") or "").strip()
    ikey = build_v4_item_key(
        source_dataset=ds,
        source_record_id=rid,
        content_hash=str(grouped_res.get("contentHash") or ""),
    )
    cpk = compute_cross_product_key(
        source_dataset=ds,
        source_record_id=rid,
        payload=payload,
        item_key=ikey,
    )
    canon_brand = str(grouped_res.get("canonicalBrand") or "").strip()
    attrs_map = grouped_res.get("attributes") or {}
    oov_evs = grouped_res.get("oovEvidences") or []
    contracts = (binding or {}).get("fieldContracts") or {}

    eff_attrs_by_code = branch.effective_attrs_by_code
    snippets_cache: dict[str, str] | None = None

    def _emit(
        *,
        attr_code: str,
        brand_scope: str,
        raw_surface: str,
        norm_surface: str,
        kind: str,
        source_field: str,
        span: str,
        span_cp: list[int] | None = None,
    ) -> None:
        nonlocal snippets_cache
        if not attr_code or not norm_surface or norm_surface in lex.placeholders:
            return
        if len(norm_surface) > 48:
            return
        # Skip if already actively mapped by an approved rule for this exact key
        alias_sk = format_scope_key((("brand", brand_scope),)) if brand_scope else ""
        if kind != "scope_conflict" and m2_release.lookup_approved_rule(attr_code, alias_sk, norm_surface) is not None:
            return
        if snippets_cache is None:
            snippets_cache = _truncate_snippets(field_texts)
        bkey = (attr_code, brand_scope, norm_surface)
        bucket = buckets.get(bkey)
        if bucket is None:
            bucket = _CandidateBucket(
                attr_code=attr_code,
                brand_scope=brand_scope,
                normalized_surface=norm_surface,
                raw_surface_counts=Counter(),
                kind_counts=Counter(),
                product_keys=set(),
                samples=[],
                sample_product_keys=set(),
            )
            buckets[bkey] = bucket
        sample = {
            "itemKey": ikey,
            "crossProductKey": cpk,
            "sourceDataset": ds,
            "sourceRecordId": rid,
            "sourceRevision": source_revision,
            "category": category,
            "brandScope": brand_scope,
            "attrCode": attr_code,
            "candidateKind": kind,
            "rawSurface": raw_surface,
            "sourceField": source_field,
            "span": span,
            "spanCodepoints": span_cp,
            "fieldSnippets": snippets_cache,
            "imageRefs": list(images[:4]),
        }
        bucket.add_observation(
            cross_product_key=cpk,
            raw_surface=raw_surface,
            candidate_kind=kind,
            sample=sample,
            max_samples=max_samples,
        )
        stage_counts["rawSignalCount"] += 1
        stage_counts["signalsByKind"][kind] = stage_counts["signalsByKind"].get(kind, 0) + 1

    # ------------------------------------------------------------------
    # Class 1: Grounded OOV evidences (`oov`)
    # ------------------------------------------------------------------
    for ev in oov_evs:
        if not isinstance(ev, Mapping):
            continue
        if ev.get("revertedToStructured"):
            continue
        ac = str(ev.get("attrCode") or "").strip()
        if not ac or ac not in eff_attrs_by_code:
            continue
        if lex.is_open_value_attr(ac):
            continue
        ns = str(ev.get("normalizedSurface") or "").strip()
        rs = str(ev.get("rawValue") or ev.get("span") or "").strip()
        sf = str(ev.get("sourceField") or "").strip()
        if not ns or not rs or not sf:
            continue
        is_scoped = ac in scoped_attrs
        b_scope = canon_brand if is_scoped else ""
        miss_reason = str(ev.get("missReason") or "").strip().lower()
        kind = "scope_conflict" if "brand" in miss_reason or "scope" in miss_reason or "collision" in miss_reason else "oov"
        _emit(
            attr_code=ac,
            brand_scope=b_scope,
            raw_surface=rs,
            norm_surface=ns,
            kind=kind,
            source_field=sf,
            span=str(ev.get("span") or rs),
            span_cp=ev.get("spanCodepoints") if isinstance(ev.get("spanCodepoints"), list) else None,
        )

    # ------------------------------------------------------------------
    # Class 2: Matched-but-scope-conflicted slots (`scope_conflict`)
    # ------------------------------------------------------------------
    for ac, slot in attrs_map.items():
        if not isinstance(slot, Mapping):
            continue
        ab_reason = str(slot.get("abstainReason") or "").strip()
        if ab_reason in (
            "m2_cross_brand_scope_invalidated",
            "m2_missing_brand_scope_invalidated",
            "m2_brand_conflict_scope_invalidated",
            "m2_brand_only_surface_without_verified_brand",
        ):
            orig = slot.get("_m1OriginalSlot") if isinstance(slot.get("_m1OriginalSlot"), Mapping) else {}
            raw_s = str(orig.get("rawValue") or orig.get("span") or orig.get("value") or "").strip()
            if raw_s:
                ns = lex.normalize(raw_s, attr_code=str(ac))
                if ns:
                    b_scope = canon_brand if str(ac) in scoped_attrs else ""
                    _emit(
                        attr_code=str(ac),
                        brand_scope=b_scope,
                        raw_surface=raw_s,
                        norm_surface=ns,
                        kind="scope_conflict",
                        source_field=str(orig.get("sourceField") or ""),
                        span=str(orig.get("span") or raw_s),
                    )

    # Also check structured brand-scoped fields (e.g. series_name / series_other_name) for scope conflict or nickname clue
    brand_surfs_norm = lex.brand_surfaces_norm_for(canon_brand) if canon_brand else ()
    brand_surfs_set = set(brand_surfs_norm)
    series_contract_fields = [str(f) for f in (contracts.get("seriesFields") or []) if str(f)]
    alias_clue_fields = list(
        dict.fromkeys([*series_contract_fields, "series_name", "series_other_name", "alias_name"])
    )

    for sc_attr in scoped_attrs:
        if sc_attr not in eff_attrs_by_code:
            continue
        sc_slot = attrs_map.get(sc_attr)
        sc_ok = isinstance(sc_slot, Mapping) and str(sc_slot.get("status") or "").lower() == "ok"
        if sc_ok:
            continue

        # 2b / 3b: Dedicated series / alias fields when scoped attr is missing
        for fk in alias_clue_fields:
            raw_val = nfkc_clean(field_texts.get(fk, ""))
            if not raw_val or len(raw_val) > 36:
                continue
            ns = lex.normalize(raw_val, attr_code=sc_attr)
            if not ns or len(ns) < 2 or ns in lex.placeholders or ns in brand_surfs_set:
                continue
            # Skip "<verified_brand><placeholder>" composite placeholders (zero hardcoded words)
            if any(
                bs and ns.startswith(bs) and len(ns) > len(bs) and ns[len(bs) :] in lex.placeholders
                for bs in brand_surfs_norm
            ):
                continue
            # Skip pure gender terms (matched in lexicon `sex` attribute) leaking into series fields
            if lex.lookup("sex", raw_val, category=category).matched:
                continue
            # If verified brand ALREADY resolves this surface in the lexicon, it is NOT a scope conflict or OOV clue
            if canon_brand:
                lk_b = lex.lookup(sc_attr, raw_val, category=category, brand_concept_id=canon_brand)
                if lk_b.matched:
                    continue
            # Check if this value collides across brands or hits another brand's concept
            lk_any = lex.lookup(sc_attr, raw_val, category=category, brand_concept_id=None)
            is_collision = (sc_attr, category, ns) in getattr(lex, "_colliding_brand_keys", ()) or (
                sc_attr,
                "*",
                ns,
            ) in getattr(lex, "_colliding_brand_keys", ())
            if lk_any.matched and lk_any.concept_id:
                ent = lex.concepts.get(m2_release.resolve_representative_concept_id(lk_any.concept_id) or lk_any.concept_id)
                ent_brands = {
                    m2_release.resolve_representative_concept_id(b) or b for b in (ent.brand_scopes if ent else ())
                }
                if ent_brands and (not canon_brand or canon_brand not in ent_brands):
                    _emit(
                        attr_code=sc_attr,
                        brand_scope=canon_brand,
                        raw_surface=raw_val,
                        norm_surface=ns,
                        kind="scope_conflict",
                        source_field=fk,
                        span=raw_val,
                        span_cp=[0, len(raw_val)],
                    )
                    continue
            if is_collision:
                _emit(
                    attr_code=sc_attr,
                    brand_scope=canon_brand,
                    raw_surface=raw_val,
                    norm_surface=ns,
                    kind="scope_conflict",
                    source_field=fk,
                    span=raw_val,
                    span_cp=[0, len(raw_val)],
                )
            elif canon_brand:
                # Unmatched concise value in dedicated alias/series field under a verified brand
                _emit(
                    attr_code=sc_attr,
                    brand_scope=canon_brand,
                    raw_surface=raw_val,
                    norm_surface=ns,
                    kind="nickname_clue",
                    source_field=fk,
                    span=raw_val,
                    span_cp=[0, len(raw_val)],
                )

        # 3a: Non-canonical surface matched on another attribute (e.g. style/color/shape synonym) while scoped attr missing
        if canon_brand:
            for other_ac, other_slot in attrs_map.items():
                if other_ac == sc_attr or other_ac == "brand" or not isinstance(other_slot, Mapping):
                    continue
                if str(other_slot.get("status") or "").lower() != "ok":
                    continue
                other_raw = str(other_slot.get("rawValue") or other_slot.get("span") or "").strip()
                other_val = str(other_slot.get("value") or "").strip()
                if not other_raw or not other_val or len(other_raw) > 24:
                    continue
                norm_other_raw = lex.normalize(other_raw, attr_code=str(other_ac))
                norm_other_val = lex.normalize(other_val, attr_code=str(other_ac))
                if not norm_other_raw or len(norm_other_raw) < 2:
                    continue
                is_cross_collision = (str(other_ac), norm_other_raw) in cross_attr_surfs
                # Style / shape / color non-canonical synonym surface can also be a brand-specific series nickname
                # Skip simple stem substrings (e.g. "手提" inside "手提包") unless explicitly flagged as cross-attr collision
                is_style_like = str(other_ac).endswith("_style") or is_cross_collision
                is_simple_stem = (norm_other_raw in norm_other_val) or (norm_other_val in norm_other_raw)
                if is_style_like and (is_cross_collision or (norm_other_raw != norm_other_val and not is_simple_stem)):
                    ns_sc = lex.normalize(other_raw, attr_code=sc_attr)
                    if ns_sc and len(ns_sc) >= 2 and ns_sc not in brand_surfs_set:
                        lk_b = lex.lookup(sc_attr, other_raw, category=category, brand_concept_id=canon_brand)
                        if not lk_b.matched:
                            _emit(
                                attr_code=sc_attr,
                                brand_scope=canon_brand,
                                raw_surface=other_raw,
                                norm_surface=ns_sc,
                                kind="nickname_clue",
                                source_field=str(other_slot.get("sourceField") or ""),
                                span=str(other_slot.get("span") or other_raw),
                            )

        # 3c: Category-scoped first-char scan of brand-only & cross-attr surfaces in primary descriptive fields
        cat_fc_index = clue_fc_index.get(category) or clue_fc_index.get("*")
        if canon_brand and cat_fc_index:
            desc_fields = [str(f) for f in (contracts.get("descriptiveTextFields") or []) if str(f)]
            scan_fields = list(dict.fromkeys([*desc_fields, "title", "sku_name", "name", "alias_name"]))
            for fk in scan_fields:
                raw_ft = field_texts.get(fk, "")
                if not raw_ft:
                    continue
                norm_ft = lex.normalize(raw_ft, attr_code=sc_attr)
                if not norm_ft:
                    continue
                hits: list[str] = []
                seen_h: set[str] = set()
                for ch in set(norm_ft):
                    entries = cat_fc_index.get(ch)
                    if not entries:
                        continue
                    for e_attr, e_ns in entries:
                        if e_attr == sc_attr and e_ns not in seen_h and e_ns in norm_ft:
                            seen_h.add(e_ns)
                            hits.append(e_ns)
                if not hits:
                    continue
                hits.sort(key=lambda s: (-len(s), s))
                norm_ft_sp, span_map = lex.normalize_with_spans(raw_ft, attr_code=sc_attr)
                b_spans = _find_brand_spans(norm_ft_sp, brand_surfs_norm)
                occupied: list[tuple[int, int]] = []
                for ns in hits:
                    pos = norm_ft_sp.find(ns)
                    while pos >= 0:
                        end = pos + len(ns)
                        if (
                            _ascii_boundary_ok(norm_ft_sp, pos, end)
                            and not _overlaps((pos, end), b_spans)
                            and not _overlaps((pos, end), occupied)
                        ):
                            lk_b = lex.lookup(sc_attr, ns, category=category, brand_concept_id=canon_brand)
                            if not lk_b.matched:
                                if end <= len(span_map):
                                    o_st, o_en = span_map[pos][0], span_map[end - 1][1]
                                    verb = raw_ft[o_st:o_en]
                                else:
                                    o_st, o_en = 0, len(raw_ft)
                                    verb = ns
                                occupied.append((pos, end))
                                _emit(
                                    attr_code=sc_attr,
                                    brand_scope=canon_brand,
                                    raw_surface=verb,
                                    norm_surface=ns,
                                    kind="nickname_clue",
                                    source_field=fk,
                                    span=verb,
                                    span_cp=[o_st, o_en],
                                )
                                break
                        pos = norm_ft_sp.find(ns, pos + 1)


async def _run_cpu_only_extraction_for_record(
    *,
    compiled: CompiledV4Profile,
    m2_release: CompiledM2Release,
    record: Mapping[str, Any],
    stub_client: _CpuOnlyNoLlmModelClient,
) -> tuple[dict[str, Any], dict[str, str], list[str], dict[str, Any] | None]:
    """Run pure-CPU V4 route + structured/lexicon extraction + M2 grouping on a single record."""
    rid = str(record.get("recordId") or record.get("id") or "").strip()
    ds = str(record.get("sourceDataset") or record.get("datasetName") or "").strip()
    binding = compiled.bindings_by_dataset.get(ds) if ds else None
    bmeta = compiled.compiled_route.bindings_meta.get(ds) if (compiled.compiled_route is not None and ds) else None
    field_texts, nested_kv, images = extract_record_fields(dict(record), binding, binding_meta=bmeta)

    cpu_route = route_cpu(
        compiled,
        dict(record),
        field_texts,
        nested_kv,
        binding,
    )
    category = str(cpu_route.get("category") or "").strip() if cpu_route.get("resolved") else ""
    if not category:
        # Pure CPU fallback when ambiguous: use non-mixed sourceClue from route trace if valid target category
        rtrace = cpu_route.get("trace") if isinstance(cpu_route.get("trace"), Mapping) else {}
        src_clue = str(rtrace.get("sourceClue") or "").strip()
        if src_clue and not rtrace.get("sourceIsMixed") and src_clue in compiled.branches_by_category:
            category = src_clue

    branch = compiled.branches_by_category.get(category) if category else None
    if branch is None or branch.terminal:
        return (
            {
                "recordId": rid,
                "sourceDataset": ds,
                "status": "ok" if branch is not None else "unrouted_cpu",
                "category": category or "UNROUTED_CPU",
                "attributes": {},
                "groups": {},
                "oovEvidences": [],
            },
            field_texts,
            images,
            binding,
        )

    ext = await extract_branch_attributes_v4(
        compiled=compiled,
        branch=branch,
        record=dict(record),
        field_texts=field_texts,
        nested_kv=nested_kv,
        binding=binding,
        model_client=stub_client,  # type: ignore[arg-type]
        skip_llm=True,
    )
    base_res = {
        "recordId": rid,
        "sourceDataset": ds,
        "status": "ok",
        "category": category,
        "attributes": ext["attributes"],
        "groups": {},
        "oovEvidences": ext.get("oovEvidences") or [],
    }
    grouped = apply_v4_m2_grouping(
        compiled=compiled,
        m2_release=m2_release,
        item_result=base_res,
        field_texts=field_texts,
        binding=binding,
    )
    return grouped, field_texts, images, binding


def _get_scoped_attrs(compiled: CompiledV4Profile) -> frozenset[str]:
    scoped: set[str] = set()
    for br in compiled.branches_by_category.values():
        for a in br.effective_attrs:
            if "brand" in (a.get("scopeAttrCodes") or []):
                scoped.add(str(a["code"]))
    return frozenset(scoped)


def _persist_mined_candidates(
    store: ProductIntelStore,
    *,
    profile_id: str,
    batch_id: str,
    m2_release: CompiledM2Release,
    scoped_attrs: frozenset[str],
    buckets: Mapping[tuple[str, str, str], _CandidateBucket],
    allowlist: AllowlistManifest,
    stage_counts: dict[str, Any],
    min_distinct_items: int = 1,
    max_candidates: int | None = None,
) -> dict[str, Any]:
    """Persist mined candidates to `pi_v4_review_candidate` (overwrite same batch_id) and log audit job in `pi_jobs`."""
    now = utc_now_iso()
    rows_to_insert: list[tuple[Any, ...]] = []

    ranked: list[tuple[int, str, _CandidateBucket]] = []
    for (ac, b_scope, ns), bucket in buckets.items():
        cnt = len(bucket.product_keys)
        if cnt < max(1, int(min_distinct_items)):
            continue
        cid = f"cand_{hashlib.sha256(f'{batch_id}|{ac}|{b_scope}|{ns}'.encode('utf-8')).hexdigest()[:16]}"
        ranked.append((cnt, cid, bucket))

    ranked.sort(key=lambda x: (-x[0], x[1]))
    stage_counts["afterDedupCandidates"] = len(buckets)
    stage_counts["afterMinSupportCandidates"] = len(ranked)
    if max_candidates is not None and max_candidates > 0:
        ranked = ranked[: int(max_candidates)]

    by_attr: Counter[str] = Counter()
    by_brand: Counter[str] = Counter()
    by_kind: Counter[str] = Counter()
    dist_buckets: Counter[str] = Counter()

    for cnt, cid, bucket in ranked:
        raw_surface = sorted(bucket.raw_surface_counts.items(), key=lambda x: (-x[1], x[0]))[0][0]
        # Priority among kinds if mixed: scope_conflict > nickname_clue > oov
        kind_prio = {"scope_conflict": 0, "nickname_clue": 1, "oov": 2}
        dominant_kind = sorted(
            bucket.kind_counts.items(),
            key=lambda x: (-x[1], kind_prio.get(x[0], 9), x[0]),
        )[0][0]
        sugg_act, sugg_cid, sugg_name, sugg_rk = _compute_candidate_suggestion(
            attr_code=bucket.attr_code,
            brand_scope=bucket.brand_scope,
            normalized_surface=bucket.normalized_surface,
            dominant_kind=dominant_kind,
            m2_release=m2_release,
            is_brand_scoped_attr=(bucket.attr_code in scoped_attrs),
        )
        # Sort representative samples deterministically
        samples_sorted = sorted(bucket.samples, key=lambda s: (s["sourceDataset"], s["itemKey"]))
        rows_to_insert.append(
            (
                cid,
                profile_id,
                batch_id,
                bucket.attr_code,
                bucket.brand_scope,
                bucket.normalized_surface,
                raw_surface,
                dominant_kind,
                cnt,
                json.dumps(samples_sorted, ensure_ascii=False, separators=(",", ":")),
                sugg_act,
                sugg_cid,
                sugg_name,
                sugg_rk,
                now,
                now,
            )
        )
        by_attr[bucket.attr_code] += 1
        by_brand[bucket.brand_scope or "(unscoped)"] += 1
        by_kind[dominant_kind] += 1
        if cnt == 1:
            dist_buckets["1"] += 1
        elif cnt <= 4:
            dist_buckets["2-4"] += 1
        elif cnt <= 9:
            dist_buckets["5-9"] += 1
        elif cnt <= 49:
            dist_buckets["10-49"] += 1
        elif cnt <= 199:
            dist_buckets["50-199"] += 1
        else:
            dist_buckets["200+"] += 1

    stage_counts["persistedCandidates"] = len(rows_to_insert)

    distribution = {
        "byAttr": dict(by_attr.most_common()),
        "byKind": dict(by_kind.most_common()),
        "byBrandTop30": dict(by_brand.most_common(30)),
        "distinctBrands": len(by_brand),
        "distinctItemCountHistogram": {
            k: dist_buckets.get(k, 0) for k in ("1", "2-4", "5-9", "10-49", "50-199", "200+")
        },
        "topCandidates": [
            {
                "candidateId": r[0],
                "attrCode": r[3],
                "brandScope": r[4],
                "normalizedSurface": r[5],
                "rawSurface": r[6],
                "candidateKind": r[7],
                "distinctItemCount": r[8],
                "suggestedAction": r[10],
                "suggestedTargetConceptId": r[11],
            }
            for r in rows_to_insert[:20]
        ],
    }

    job_meta = {
        "operation": "review_mine",
        "batchId": batch_id,
        "sourceVersion": allowlist.source_version,
        "allowlistPath": allowlist.path,
        "allowlistSha256": allowlist.record_ids_sha256,
        "allowlistFileSha256": allowlist.file_sha256,
        "allowlistCount": len(allowlist.record_ids),
        "releaseId": m2_release.release_id,
        "releaseDigest": m2_release.release_digest,
        "lexiconVersion": m2_release.lexicon_version,
        "minDistinctItems": int(min_distinct_items),
        "stageCounts": stage_counts,
        "distribution": distribution,
    }

    with store._lock, closing(store._connect()) as conn, conn:
        store._check_profile_maintenance_conn(conn, profile_id)
        # Overwrite same batch_id cleanly (design §6.1: never accumulate old counts!)
        conn.execute(
            "DELETE FROM pi_v4_review_candidate WHERE profile_id = ? AND batch_id = ?",
            (profile_id, batch_id),
        )
        if rows_to_insert:
            conn.executemany(
                """
                INSERT INTO pi_v4_review_candidate (
                    id, profile_id, batch_id, attr_code, brand_scope, normalized_surface,
                    raw_surface, candidate_kind, distinct_item_count, representative_samples_json,
                    suggested_action, suggested_target_concept_id, suggested_target_name,
                    suggested_rule_kind, vote_status, review_status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 'pending', ?, ?)
                """,
                rows_to_insert,
            )

    job = store.create_job(
        profile_id=profile_id,
        dataset_name="v4_review_mine",
        rule_id=batch_id,
        total=int(stage_counts.get("fetchedRecords") or 0),
        trigger_source="review_miner",
        job_params=job_meta,
    )
    job = store.update_job(
        job["id"],
        status="completed",
        processed=int(stage_counts.get("fetchedRecords") or 0),
        succeeded=int(stage_counts.get("persistedCandidates") or 0),
        startedAt=stage_counts.get("startedAt") or now,
        finishedAt=utc_now_iso(),
    )
    return {
        "jobId": job["id"],
        **job_meta,
    }


_WORKER_STATE: dict[str, Any] = {}


def _init_miner_worker(
    store_dir_str: str,
    profile_id: str,
    release_snapshot_json: str | None,
    max_samples: int,
) -> None:
    store = ProductIntelStore(Path(store_dir_str))
    compiled = load_v4_profile_from_store(store, profile_id)
    if release_snapshot_json:
        snap = json.loads(release_snapshot_json)
        snap_lex_dir = snap.get("lexiconDir")
        use_lex = None if (snap_lex_dir and Path(str(snap_lex_dir)).is_dir()) else compiled.lexicon
        rel = compile_m2_release(
            snap,
            lexicon=use_lex,
            profile=compiled,
        )
    else:
        rel = build_base_m2_release_from_lexicon(compiled.lexicon, profile=compiled)
    scoped_attrs = _get_scoped_attrs(compiled)
    clue_fc_index, cross_attr_surfs = _build_clue_scan_index(rel, scoped_attrs)
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    _WORKER_STATE.clear()
    _WORKER_STATE.update(
        {
            "compiled": compiled,
            "rel": rel,
            "scoped_attrs": scoped_attrs,
            "clue_fc_index": clue_fc_index,
            "cross_attr_surfs": cross_attr_surfs,
            "stub": _CpuOnlyNoLlmModelClient(),
            "max_samples": int(max_samples),
            "loop": loop,
        }
    )


def _mine_worker_chunk(chunk_records: list[dict[str, Any]]) -> tuple[dict[str, Any], list[tuple[Any, ...]]]:
    st = _WORKER_STATE
    compiled: CompiledV4Profile = st["compiled"]
    rel: CompiledM2Release = st["rel"]
    scoped_attrs: frozenset[str] = st["scoped_attrs"]
    clue_fc_index = st["clue_fc_index"]
    cross_attr_surfs = st["cross_attr_surfs"]
    stub: _CpuOnlyNoLlmModelClient = st["stub"]
    max_samples: int = st["max_samples"]
    loop: asyncio.AbstractEventLoop = st["loop"]

    local_counts: dict[str, Any] = {
        "routedOk": 0,
        "routedTerminal": 0,
        "routedUnroutedCpu": 0,
        "rawSignalCount": 0,
        "signalsByKind": {"oov": 0, "scope_conflict": 0, "nickname_clue": 0},
    }
    local_buckets: dict[tuple[str, str, str], _CandidateBucket] = {}

    async def _proc() -> None:
        for rec in chunk_records:
            grouped, field_texts, images, binding = await _run_cpu_only_extraction_for_record(
                compiled=compiled,
                m2_release=rel,
                record=rec,
                stub_client=stub,
            )
            cat = str(grouped.get("category") or "")
            br = compiled.branches_by_category.get(cat)
            if br is None:
                local_counts["routedUnroutedCpu"] += 1
                continue
            if br.terminal:
                local_counts["routedTerminal"] += 1
                continue
            local_counts["routedOk"] += 1
            _mine_signals_from_grouped_item(
                compiled=compiled,
                m2_release=rel,
                grouped_res=grouped,
                field_texts=field_texts,
                images=images,
                binding=binding,
                payload=rec.get("payload"),
                source_revision=rec.get("sourceRevision"),
                scoped_attrs=scoped_attrs,
                clue_fc_index=clue_fc_index,
                cross_attr_surfs=cross_attr_surfs,
                buckets=local_buckets,
                stage_counts=local_counts,
                max_samples=max_samples,
            )

    loop.run_until_complete(_proc())

    compact: list[tuple[Any, ...]] = []
    for (ac, b_scope, ns), b in local_buckets.items():
        compact.append(
            (
                ac,
                b_scope,
                ns,
                dict(b.raw_surface_counts),
                dict(b.kind_counts),
                list(b.product_keys),
                b.samples,
            )
        )
    return local_counts, compact


def _merge_worker_chunk_result(
    stage_counts: dict[str, Any],
    buckets: dict[tuple[str, str, str], _CandidateBucket],
    result: tuple[dict[str, Any], list[tuple[Any, ...]]],
    *,
    max_samples: int,
) -> None:
    local_counts, compact = result
    stage_counts["routedOk"] += int(local_counts["routedOk"])
    stage_counts["routedTerminal"] += int(local_counts["routedTerminal"])
    stage_counts["routedUnroutedCpu"] += int(local_counts["routedUnroutedCpu"])
    stage_counts["rawSignalCount"] += int(local_counts["rawSignalCount"])
    for k, v in (local_counts.get("signalsByKind") or {}).items():
        stage_counts["signalsByKind"][k] = stage_counts["signalsByKind"].get(k, 0) + int(v)

    for ac, b_scope, ns, raw_cnts, kind_cnts, pkeys, samples in compact:
        bkey = (ac, b_scope, ns)
        bucket = buckets.get(bkey)
        if bucket is None:
            bucket = _CandidateBucket(
                attr_code=ac,
                brand_scope=b_scope,
                normalized_surface=ns,
                raw_surface_counts=Counter(),
                kind_counts=Counter(),
                product_keys=set(),
                samples=[],
                sample_product_keys=set(),
            )
            buckets[bkey] = bucket
        bucket.raw_surface_counts.update(raw_cnts)
        bucket.kind_counts.update(kind_cnts)
        bucket.product_keys.update(pkeys)
        for sample in samples:
            cpk = str(sample.get("crossProductKey") or "")
            if not cpk or cpk in bucket.sample_product_keys:
                continue
            if len(bucket.samples) < max_samples:
                bucket.samples.append(sample)
                bucket.sample_product_keys.add(cpk)
                continue
            seen_ds = {s["sourceDataset"] for s in bucket.samples}
            seen_kinds = {s["candidateKind"] for s in bucket.samples}
            seen_fields = {s["sourceField"] for s in bucket.samples}
            seen_raw = {s["rawSurface"] for s in bucket.samples}
            if (
                (sample["sourceDataset"] not in seen_ds)
                or (sample["candidateKind"] not in seen_kinds)
                or (sample["sourceField"] not in seen_fields)
                or (sample["rawSurface"] not in seen_raw)
            ):
                ds_counts = Counter(s["sourceDataset"] for s in bucket.samples)
                replace_idx: int | None = None
                for i in range(len(bucket.samples) - 1, -1, -1):
                    cand_s = bucket.samples[i]
                    if ds_counts[cand_s["sourceDataset"]] > 1:
                        if replace_idx is None or cand_s["itemKey"] > bucket.samples[replace_idx]["itemKey"]:
                            replace_idx = i
                if replace_idx is not None:
                    old_pk = bucket.samples[replace_idx]["crossProductKey"]
                    bucket.sample_product_keys.discard(old_pk)
                    bucket.samples[replace_idx] = sample
                    bucket.sample_product_keys.add(cpk)


def mine_candidates_from_records(
    store: ProductIntelStore,
    *,
    compiled: CompiledV4Profile,
    allowlist: AllowlistManifest,
    records: Iterable[Mapping[str, Any]],
    batch_id: str,
    m2_release: CompiledM2Release | None = None,
    min_distinct_items: int = 1,
    max_candidates: int | None = None,
    max_samples: int = 5,
    strict_reject_foreign: bool = False,
    workers: int = 1,
    chunk_size: int = 500,
) -> dict[str, Any]:
    """Mine review candidates strictly from allowlist-filtered raw records (pure CPU, zero GPU)."""
    t0 = time.perf_counter()
    started_at = utc_now_iso()
    rel = m2_release or build_base_m2_release_from_lexicon(compiled.lexicon, profile=compiled)
    scoped_attrs = _get_scoped_attrs(compiled)
    clue_fc_index, cross_attr_surfs = _build_clue_scan_index(rel, scoped_attrs)
    stub = _CpuOnlyNoLlmModelClient()

    stage_counts: dict[str, Any] = {
        "startedAt": started_at,
        "allowlistTotal": len(allowlist.record_ids),
        "inputSeen": 0,
        "skippedOutsideAllowlist": 0,
        "fetchedRecords": 0,
        "subsetVerified": False,
        "routedOk": 0,
        "routedTerminal": 0,
        "routedUnroutedCpu": 0,
        "rawSignalCount": 0,
        "signalsByKind": {"oov": 0, "scope_conflict": 0, "nickname_clue": 0},
    }
    used_ids: set[str] = set()
    buckets: dict[tuple[str, str, str], _CandidateBucket] = {}

    eff_workers = max(1, int(workers))
    eff_chunk = max(50, int(chunk_size))

    if eff_workers <= 1:
        async def _run_loop() -> None:
            for raw in records:
                stage_counts["inputSeen"] += 1
                rec = _normalize_raw_record(raw)
                rid = rec["id"]
                if rid not in allowlist.id_set:
                    if strict_reject_foreign:
                        raise AllowlistViolationError(f"Input record '{rid}' is outside verified allowlist.")
                    stage_counts["skippedOutsideAllowlist"] += 1
                    continue
                stage_counts["fetchedRecords"] += 1
                used_ids.add(rid)

                grouped, field_texts, images, binding = await _run_cpu_only_extraction_for_record(
                    compiled=compiled,
                    m2_release=rel,
                    record=rec,
                    stub_client=stub,
                )
                cat = str(grouped.get("category") or "")
                br = compiled.branches_by_category.get(cat)
                if br is None:
                    stage_counts["routedUnroutedCpu"] += 1
                    continue
                if br.terminal:
                    stage_counts["routedTerminal"] += 1
                    continue
                stage_counts["routedOk"] += 1
                _mine_signals_from_grouped_item(
                    compiled=compiled,
                    m2_release=rel,
                    grouped_res=grouped,
                    field_texts=field_texts,
                    images=images,
                    binding=binding,
                    payload=rec.get("payload"),
                    source_revision=rec.get("sourceRevision"),
                    scoped_attrs=scoped_attrs,
                    clue_fc_index=clue_fc_index,
                    cross_attr_surfs=cross_attr_surfs,
                    buckets=buckets,
                    stage_counts=stage_counts,
                    max_samples=max_samples,
                )

        asyncio.run(_run_loop())
    else:
        rel_snap_json = json.dumps(dict(rel.raw_snapshot), ensure_ascii=False)
        mp_ctx = multiprocessing.get_context("spawn")
        pending: deque[Future[tuple[dict[str, Any], list[tuple[Any, ...]]]]] = deque()
        max_in_flight = eff_workers * 2
        buf: list[dict[str, Any]] = []
        with ProcessPoolExecutor(
            max_workers=eff_workers,
            mp_context=mp_ctx,
            initializer=_init_miner_worker,
            initargs=(str(store.data_dir), compiled.profile_id, rel_snap_json, max_samples),
        ) as ex:
            for raw in records:
                stage_counts["inputSeen"] += 1
                rec = _normalize_raw_record(raw)
                rid = rec["id"]
                if rid not in allowlist.id_set:
                    if strict_reject_foreign:
                        raise AllowlistViolationError(f"Input record '{rid}' is outside verified allowlist.")
                    stage_counts["skippedOutsideAllowlist"] += 1
                    continue
                stage_counts["fetchedRecords"] += 1
                used_ids.add(rid)
                buf.append(rec)
                if len(buf) >= eff_chunk:
                    pending.append(ex.submit(_mine_worker_chunk, buf))
                    buf = []
                    while len(pending) >= max_in_flight:
                        _merge_worker_chunk_result(
                            stage_counts,
                            buckets,
                            pending.popleft().result(),
                            max_samples=max_samples,
                        )
            if buf:
                pending.append(ex.submit(_mine_worker_chunk, buf))
                buf = []
            while pending:
                _merge_worker_chunk_result(
                    stage_counts,
                    buckets,
                    pending.popleft().result(),
                    max_samples=max_samples,
                )

    # Post-fetch strict subset check
    used_cnt, used_sha = verify_records_subset_of_allowlist(used_ids, allowlist)
    stage_counts["subsetVerified"] = True
    stage_counts["usedIdsCount"] = used_cnt
    stage_counts["usedIdsSha256"] = used_sha
    stage_counts["workers"] = eff_workers
    stage_counts["durationMs"] = round((time.perf_counter() - t0) * 1000.0, 2)

    return _persist_mined_candidates(
        store,
        profile_id=compiled.profile_id,
        batch_id=batch_id,
        m2_release=rel,
        scoped_attrs=scoped_attrs,
        buckets=buckets,
        allowlist=allowlist,
        stage_counts=stage_counts,
        min_distinct_items=min_distinct_items,
        max_candidates=max_candidates,
    )


def mine_candidates_from_store_items(
    store: ProductIntelStore,
    *,
    compiled: CompiledV4Profile,
    allowlist: AllowlistManifest,
    batch_id: str,
    m2_release: CompiledM2Release | None = None,
    min_distinct_items: int = 1,
    max_candidates: int | None = None,
    max_samples: int = 5,
) -> dict[str, Any]:
    """Mine review candidates strictly by SQL ID inner-join over `pi_items` in `store`."""
    t0 = time.perf_counter()
    started_at = utc_now_iso()
    rel = m2_release or build_base_m2_release_from_lexicon(compiled.lexicon, profile=compiled)
    scoped_attrs = _get_scoped_attrs(compiled)
    clue_fc_index, cross_attr_surfs = _build_clue_scan_index(rel, scoped_attrs)

    stage_counts: dict[str, Any] = {
        "startedAt": started_at,
        "allowlistTotal": len(allowlist.record_ids),
        "fetchedRecords": 0,
        "subsetVerified": False,
        "routedOk": 0,
        "routedTerminal": 0,
        "routedUnroutedCpu": 0,
        "rawSignalCount": 0,
        "signalsByKind": {"oov": 0, "scope_conflict": 0, "nickname_clue": 0},
    }
    used_ids: set[str] = set()
    buckets: dict[tuple[str, str, str], _CandidateBucket] = {}

    ids = allowlist.record_ids
    with closing(store._open_readonly_conn()) as conn:
        conn.execute("BEGIN")
        try:
            for off in range(0, len(ids), 500):
                chunk = list(ids[off : off + 500])
                ph = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""
                    SELECT source_dataset, source_record_id, source_revision, routed_category,
                           canonical_brand, attributes_json, groups_json, oov_evidences_json,
                           bound_fields_json, input_images_json, content_hash
                    FROM pi_items
                    WHERE profile_id = ?
                      AND (LOWER(COALESCE(status, 'completed')) IN ('completed', 'ok') OR last_success_release_id IS NOT NULL)
                      AND source_record_id IN ({ph})
                    ORDER BY item_key ASC
                    """,
                    [compiled.profile_id, *chunk],
                ).fetchall()
                for row in rows:
                    rid = str(row["source_record_id"] or "").strip()
                    if rid not in allowlist.id_set:
                        raise AllowlistViolationError(f"SQLite pi_items inner-join returned disallowed ID: {rid}")
                    used_ids.add(rid)
                    stage_counts["fetchedRecords"] += 1
                    ds = str(row["source_dataset"] or "").strip()
                    cat = str(row["routed_category"] or "").strip()
                    br = compiled.branches_by_category.get(cat)
                    if br is None:
                        stage_counts["routedUnroutedCpu"] += 1
                        continue
                    if br.terminal:
                        stage_counts["routedTerminal"] += 1
                        continue
                    stage_counts["routedOk"] += 1
                    field_texts = json.loads(row["bound_fields_json"] or "{}")
                    images = json.loads(row["input_images_json"] or "[]")
                    attrs = json.loads(row["attributes_json"] or "{}")
                    oov_evs = json.loads(row["oov_evidences_json"] or "[]")
                    binding = compiled.bindings_by_dataset.get(ds) if ds else None

                    # Re-apply current release grouping over lossless M1 base attributes if release differs
                    base_res = {
                        "recordId": rid,
                        "sourceDataset": ds,
                        "status": "ok",
                        "category": cat,
                        "attributes": restore_m1_base_attributes(attrs),
                        "groups": {},
                        "oovEvidences": oov_evs,
                        "contentHash": str(row["content_hash"] or ""),
                    }
                    grouped = apply_v4_m2_grouping(
                        compiled=compiled,
                        m2_release=rel,
                        item_result=base_res,
                        field_texts=field_texts if isinstance(field_texts, dict) else {},
                        binding=binding,
                    )
                    _mine_signals_from_grouped_item(
                        compiled=compiled,
                        m2_release=rel,
                        grouped_res=grouped,
                        field_texts=field_texts if isinstance(field_texts, dict) else {},
                        images=images if isinstance(images, list) else [],
                        binding=binding,
                        payload=field_texts if isinstance(field_texts, dict) else None,
                        source_revision=row["source_revision"],
                        scoped_attrs=scoped_attrs,
                        clue_fc_index=clue_fc_index,
                        cross_attr_surfs=cross_attr_surfs,
                        buckets=buckets,
                        stage_counts=stage_counts,
                        max_samples=max_samples,
                    )
        finally:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass

    used_cnt, used_sha = verify_records_subset_of_allowlist(used_ids, allowlist)
    stage_counts["subsetVerified"] = True
    stage_counts["usedIdsCount"] = used_cnt
    stage_counts["usedIdsSha256"] = used_sha
    stage_counts["durationMs"] = round((time.perf_counter() - t0) * 1000.0, 2)

    return _persist_mined_candidates(
        store,
        profile_id=compiled.profile_id,
        batch_id=batch_id,
        m2_release=rel,
        scoped_attrs=scoped_attrs,
        buckets=buckets,
        allowlist=allowlist,
        stage_counts=stage_counts,
        min_distinct_items=min_distinct_items,
        max_candidates=max_candidates,
    )
