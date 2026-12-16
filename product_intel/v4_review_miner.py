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
import base64
import hashlib
import json
import multiprocessing
from pathlib import Path
import re
import sqlite3
import subprocess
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
from product_intel.v4_review_vote import (
    DEFAULT_MAX_TARGET_OPTIONS,
    build_candidate_target_options,
)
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
            ent = m2_release.resolve_concept(cid)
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


def _truncate_snippets(
    field_texts: Mapping[str, str],
    *,
    priority_fields: Iterable[str] = (),
    max_fields: int = 8,
    max_len: int = 180,
) -> dict[str, str]:
    out: dict[str, str] = {}
    ordered_keys: list[str] = []
    seen: set[str] = set()
    for pf in priority_fields:
        pfs = str(pf or "").strip()
        if pfs and pfs in field_texts and pfs not in seen:
            seen.add(pfs)
            ordered_keys.append(pfs)
    for k in field_texts:
        ks = str(k)
        if ks not in seen:
            seen.add(ks)
            ordered_keys.append(ks)
    for k in ordered_keys:
        if len(out) >= max_fields:
            break
        s = str(field_texts.get(k) or "").strip()
        if not s:
            continue
        out[k] = s[:max_len] + ("..." if len(s) > max_len else "")
    return out


_PURE_NUMERIC_RE = re.compile(r"^[\d\s.,/+\-*×x]+$")
_MODEL_CODE_SHAPE_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"^[a-z]{1,5}[-_./]?\d{3,}[a-z0-9\-_./]*$"),
    re.compile(r"^\d{3,}[-_./]?[a-z][a-z0-9\-_./]*$"),
    re.compile(r"^\d{2,}[-_./]\d{2,}[a-z0-9\-_./]*$"),
    re.compile(r"^(?=(?:.*\d){2,})[a-z0-9]{2,}(?:[-_./][a-z0-9]{2,})+$"),
)
_POSSESSIVE_S_RE = re.compile(r"'s\b", re.IGNORECASE)
_ASCII_WORD_SPLIT_RE = re.compile(r"[^a-z0-9]+")


def _extract_rule_param_words(
    rule: Mapping[str, Any] | None,
    lex: Any,
    *,
    attr_code: str | None = None,
    keys: Iterable[str] | None = None,
) -> frozenset[str]:
    if not isinstance(rule, Mapping):
        return frozenset()
    params = rule.get("params")
    if not isinstance(params, Mapping):
        return frozenset()
    selected = list(keys) if keys is not None else list(params.keys())
    out: set[str] = set()
    for k in selected:
        val = params.get(k)
        if isinstance(val, list):
            for x in val:
                nx = lex.normalize(str(x), attr_code=attr_code)
                if nx:
                    out.add(nx)
        elif isinstance(val, str) and val.strip():
            nx = lex.normalize(val, attr_code=attr_code)
            if nx:
                out.add(nx)
    return frozenset(out)


def _stem_en_token(tok: str) -> tuple[str, ...]:
    cands = [tok]
    if tok.endswith("ies") and len(tok) > 4:
        cands.append(tok[:-3] + "y")
    if tok.endswith("es") and len(tok) > 4:
        cands.append(tok[:-2])
    if tok.endswith("s") and len(tok) > 3:
        cands.append(tok[:-1])
    return tuple(cands)


@dataclass(frozen=True, slots=True)
class PrescreenContext:
    """Rule- & lexicon-driven deterministic pre-screening tables (zero hardcoded domain vocabulary)."""

    lex: Any
    m2_release: CompiledM2Release
    other_attr_keys: Mapping[str, frozenset[str]]
    sibling_attrs: Mapping[str, frozenset[str]]
    dual_slot_series_surfaces: frozenset[str]
    placeholders: frozenset[str]
    r61_category_and_generic: frozenset[str]
    r61_attr_reject_exact: Mapping[str, frozenset[str]]
    r61_attr_reject_res: Mapping[str, tuple[re.Pattern[str], ...]]
    series_strip_suffixes: tuple[str, ...]
    series_generic_en_tokens: frozenset[str]
    series_brand_exact_canon_unrestricted: Mapping[str, frozenset[str]]
    r64_generic_restricted: frozenset[str]
    r64_multibrand_owners: Mapping[str, frozenset[str]]
    r65_available: bool
    r65_logo_marks: frozenset[str]
    r65_pattern_words: frozenset[str]
    r65_descriptor_words: frozenset[str]
    a4_open_value_res: tuple[tuple[str, re.Pattern[str]], ...]


def build_prescreen_context(
    m2_release: CompiledM2Release,
    *,
    compiled: CompiledV4Profile | None = None,
) -> PrescreenContext:
    """Construct deterministic prescreening tables strictly from lexicon, release, and profile config files."""
    lex = m2_release.lexicon

    # 1. Per-attribute normalized surface keys & sibling attribute overlap (>= 50% shared concepts)
    other_attr_keys: dict[str, frozenset[str]] = {
        str(ac): frozenset(keys) for ac, keys in getattr(lex, "_attr_norm_keys", {}).items()
    }
    attr_concept_counts: Counter[str] = Counter()
    pair_shared: Counter[tuple[str, str]] = Counter()
    for ent in lex.concepts.values():
        attrs = sorted(set(ent.attributes))
        for a in attrs:
            attr_concept_counts[a] += 1
        for i in range(len(attrs)):
            for j in range(i + 1, len(attrs)):
                pair_shared[(attrs[i], attrs[j])] += 1
    sib_mut: dict[str, set[str]] = defaultdict(set)
    for (a, b), shared in pair_shared.items():
        min_c = min(attr_concept_counts[a], attr_concept_counts[b])
        if min_c > 0 and (shared / min_c) >= 0.5:
            sib_mut[a].add(b)
            sib_mut[b].add(a)
    sibling_attrs = {a: frozenset(bs) for a, bs in sib_mut.items()}

    # Explicit dual-slot cross-attr collision surfaces (e.g. style + series nicknames from reviewed release)
    dual_slot: set[str] = set()
    for item in m2_release.cross_attr_collisions or ():
        sf = str(item.get("surface") or "").strip()
        if sf:
            ns = lex.normalize(sf, attr_code="series")
            if ns:
                dual_slot.add(ns)

    # 2. Placeholders (R3.2 + profile sentinels + R6.1 params)
    placeholders: set[str] = set(getattr(lex, "placeholders", ()))
    rule_reg = getattr(lex, "rule_registry", {}) or {}
    placeholders.update(_extract_rule_param_words(rule_reg.get("R3.2"), lex))
    if compiled is not None:
        for seq in (
            compiled.unknown_sentinels,
            compiled.default_negative_sentinels,
            compiled.explicit_other_tokens,
        ):
            for x in seq:
                nx = lex.normalize(str(x))
                if nx:
                    placeholders.add(nx)

    # 3. R6.1 category / generic / reject rules (from lexicon R1.1, R1.2, R6.1 + profile routeConfig & attr parseConfig)
    r61_terms: set[str] = set()
    for rid in ("R1.1", "R1.2", "R6.1"):
        r61_terms.update(_extract_rule_param_words(rule_reg.get(rid), lex, attr_code="series"))

    attr_reject_exact: dict[str, set[str]] = defaultdict(set)
    attr_reject_res: dict[str, list[re.Pattern[str]]] = defaultdict(list)
    series_strip_sfxs: set[str] = set()
    series_gen_en: set[str] = set()
    r64_generic: set[str] = set()
    r64_generic.update(_extract_rule_param_words(rule_reg.get("R6.4"), lex, attr_code="series"))

    if compiled is not None:
        rc = compiled.route_config or {}
        for dict_k in ("sourceCategoryAliases", "saleObjectTerms", "overrideSourceTerms"):
            d = rc.get(dict_k)
            if isinstance(d, Mapping):
                for vals in d.values():
                    for x in vals or ():
                        nx = lex.normalize(str(x), attr_code="series")
                        if nx:
                            r61_terms.add(nx)
        for x in rc.get("directTerminalTerms") or ():
            nx = lex.normalize(str(x), attr_code="series")
            if nx:
                r61_terms.add(nx)

        all_attr_defs: list[Mapping[str, Any]] = list(compiled.root_attrs_by_code.values())
        for br in compiled.branches_by_category.values():
            all_attr_defs.extend(br.effective_attrs)

        seen_pat: dict[str, set[str]] = defaultdict(set)
        for adef in all_attr_defs:
            ac = str(adef.get("code") or "").strip()
            pc = adef.get("parseConfig") if isinstance(adef.get("parseConfig"), Mapping) else {}
            if not ac or not pc:
                continue
            for x in pc.get("rejectExactValues") or ():
                nx = lex.normalize(str(x), attr_code=ac)
                if nx:
                    attr_reject_exact[ac].add(nx)
            for pat in pc.get("rejectPatterns") or ():
                ps = str(pat or "").strip()
                if ps and ps not in seen_pat[ac]:
                    seen_pat[ac].add(ps)
                    try:
                        attr_reject_res[ac].append(re.compile(ps, re.IGNORECASE))
                    except re.error:
                        pass
            if ac == "series":
                for x in pc.get("stripSuffixes") or ():
                    nx = lex.normalize(str(x), attr_code="series")
                    if nx:
                        series_strip_sfxs.add(nx)
                fb = pc.get("fallbackScan") if isinstance(pc.get("fallbackScan"), Mapping) else {}
                for x in fb.get("excludeScanSurfaces") or ():
                    nx = lex.normalize(str(x), attr_code="series")
                    if nx:
                        r64_generic.add(nx)
                for x in pc.get("parentStripProtectedRemainders") or ():
                    nx = lex.normalize(str(x), attr_code="series")
                    if nx:
                        r64_generic.add(nx)
                        if nx.isascii():
                            series_gen_en.add(nx)
                for x in pc.get("splitSubSeriesGenericExclude") or ():
                    nx = lex.normalize(str(x), attr_code="series")
                    if nx:
                        r64_generic.add(nx)
                        if nx.isascii():
                            series_gen_en.add(nx)
                lrp = pc.get("lexiconResolvePolicy") if isinstance(pc.get("lexiconResolvePolicy"), Mapping) else {}
                for x in lrp.get("glossSubMatchExclude") or ():
                    nx = lex.normalize(str(x), attr_code="series")
                    if nx:
                        r64_generic.add(nx)
                        if nx.isascii():
                            series_gen_en.add(nx)

    # 4. R6.4 multi-brand colliding generic series surfaces from concepts.json (>= 4 distinct brands with requires_brand_scope)
    #    and per-brand exact unrestricted canonical names (to avoid over-screening e.g. '<BrandSeries> Bag')
    surf_r64_brands: dict[str, set[str]] = defaultdict(set)
    brand_exact_canon_unrestricted: dict[str, set[str]] = defaultdict(set)
    for ent in lex.concepts.values():
        if "series" not in ent.attributes:
            continue
        ent_brands = {m2_release.resolve_representative_concept_id(b) or b for b in ent.brand_scopes}
        if not ent.requires_brand_scope and ent.canonical_label:
            cn = lex.normalize(ent.canonical_label, attr_code="series")
            if cn:
                for b in ent_brands:
                    brand_exact_canon_unrestricted[b].add(cn)
        if ent.requires_brand_scope:
            for sf in ent.surfaces:
                ns = lex.normalize(sf, attr_code="series")
                if ns:
                    surf_r64_brands[ns].update(ent_brands)
    r64_multibrand_owners = {
        ns: frozenset(bs)
        for ns, bs in surf_r64_brands.items()
        if len(bs) >= 4 and ns not in dual_slot
    }

    # 5. R6.5 logo_marks / pattern_words / descriptor_words (3.0.9+ only; skipped cleanly when absent)
    r65_rule = rule_reg.get("R6.5")
    r65_available = isinstance(r65_rule, Mapping) and isinstance(r65_rule.get("params"), Mapping)
    if r65_available:
        r65_logo = _extract_rule_param_words(r65_rule, lex, attr_code="series", keys=("logo_marks",))
        r65_pattern = _extract_rule_param_words(r65_rule, lex, attr_code="series", keys=("pattern_words",))
        r65_desc = _extract_rule_param_words(r65_rule, lex, attr_code="series", keys=("descriptor_words",))
    else:
        r65_logo = frozenset()
        r65_pattern = frozenset()
        r65_desc = frozenset()

    # 6. A4 open-value measure/size/dimension/season regexes from open_value_rules.json
    a4_res: list[tuple[str, re.Pattern[str]]] = []
    for oa_code, oa_rule in sorted((getattr(lex, "open_value_rules", {}) or {}).items()):
        if getattr(oa_rule, "eval_bucket", "") == "A4":
            a4_res.append((str(oa_code), oa_rule.validation_regex))

    return PrescreenContext(
        lex=lex,
        m2_release=m2_release,
        other_attr_keys=other_attr_keys,
        sibling_attrs=sibling_attrs,
        dual_slot_series_surfaces=frozenset(dual_slot),
        placeholders=frozenset(placeholders),
        r61_category_and_generic=frozenset(r61_terms),
        r61_attr_reject_exact={k: frozenset(v) for k, v in attr_reject_exact.items()},
        r61_attr_reject_res={k: tuple(v) for k, v in attr_reject_res.items()},
        series_strip_suffixes=tuple(sorted(series_strip_sfxs, key=lambda s: (-len(s), s))),
        series_generic_en_tokens=frozenset(series_gen_en),
        series_brand_exact_canon_unrestricted={k: frozenset(v) for k, v in brand_exact_canon_unrestricted.items()},
        r64_generic_restricted=frozenset(r64_generic),
        r64_multibrand_owners=r64_multibrand_owners,
        r65_available=r65_available,
        r65_logo_marks=r65_logo,
        r65_pattern_words=r65_pattern,
        r65_descriptor_words=r65_desc,
        a4_open_value_res=tuple(a4_res),
    )


def _strip_series_suffixes_iter(norm_surf: str, suffixes: tuple[str, ...]) -> tuple[str, bool]:
    """Iteratively strip known trailing series/category suffixes from `norm_surf`."""
    cur = norm_surf
    changed = False
    for _ in range(3):
        hit = False
        for sfx in suffixes:
            if cur == sfx:
                return "", True
            if len(cur) > len(sfx) and cur.endswith(sfx):
                rem = cur[: -len(sfx)].strip()
                cur = rem
                changed = True
                hit = True
                break
        if not hit or not cur:
            break
    return cur, changed


def _is_numeric_size_or_model_shape(
    norm_surf: str,
    stripped_surf: str,
    a4_open_value_res: tuple[tuple[str, re.Pattern[str]], ...],
) -> str | None:
    if not norm_surf:
        return None
    if _PURE_NUMERIC_RE.fullmatch(norm_surf):
        return "numeric_size_or_model_shape:pure_numeric"
    for cand_s in (norm_surf, stripped_surf) if stripped_surf and stripped_surf != norm_surf else (norm_surf,):
        for oa_code, rx in a4_open_value_res:
            if rx.fullmatch(cand_s):
                return f"numeric_size_or_model_shape:{oa_code}"
    if norm_surf.isascii():
        for rx in _MODEL_CODE_SHAPE_RES:
            if rx.fullmatch(norm_surf):
                return "numeric_size_or_model_shape:model_code_shape"
    return None


def prescreen_review_candidate(
    *,
    attr_code: str,
    brand_scope: str,
    normalized_surface: str,
    raw_surface: str,
    ctx: PrescreenContext,
) -> tuple[bool, list[str], str | None]:
    """Deterministically screen out obvious non-alias candidates using lexicon & rule tables only.

    Returns `(is_screened_out, detailed_reasons, primary_reason_category)`.
    """
    lex = ctx.lex
    ns = lex.normalize(normalized_surface or raw_surface, attr_code=attr_code)
    rs = str(raw_surface or normalized_surface or "").strip()
    rep_brand = ctx.m2_release.resolve_representative_concept_id(brand_scope) if brand_scope else ""
    is_series = attr_code == "series"
    is_dual_slot = is_series and (ns in ctx.dual_slot_series_surfaces)

    reasons: list[str] = []
    primary: str | None = None

    def _add(cat: str, detail: str) -> None:
        nonlocal primary
        reasons.append(detail)
        if primary is None:
            primary = cat

    # Derive brand-prefix-stripped and suffix-stripped variants for series
    brand_stripped = ns
    if is_series and rep_brand:
        for bs in lex.brand_surfaces_norm_for(rep_brand):
            if bs and ns.startswith(bs) and len(ns) > len(bs):
                rem = ns[len(bs) :].strip(" -_/")
                if rem:
                    brand_stripped = rem
                    break
    suffix_stripped, stripped_changed = (
        _strip_series_suffixes_iter(brand_stripped, ctx.series_strip_suffixes)
        if is_series and ctx.series_strip_suffixes
        else (brand_stripped, False)
    )

    # 1. Placeholders (R3.2 / R6.1 / profile sentinels)
    if not ns or ns in ctx.placeholders or (is_series and brand_stripped in ctx.placeholders):
        _add("r6_1_placeholder", "r6_1_placeholder")

    # 2. Pure numeric / pure size / dimension / season / pure model-code shape
    num_reason = _is_numeric_size_or_model_shape(
        ns,
        suffix_stripped if is_series else "",
        ctx.a4_open_value_res,
    )
    if num_reason is not None:
        _add("numeric_size_or_model_shape", num_reason)

    # 3. R6.5 logo_marks / pattern_words / descriptor_words (only when R6.5 is present in lexicon!)
    if is_series and ctx.r65_available:
        r65_check_forms = [x for x in dict.fromkeys([ns, brand_stripped, suffix_stripped]) if x]
        r65_hit = False
        for form in r65_check_forms:
            if form in ctx.r65_logo_marks:
                _add("r6_5_logo_or_pattern", f"r6_5_logo_or_pattern:logo_marks:{form}")
                r65_hit = True
                break
            if form in ctx.r65_pattern_words:
                _add("r6_5_logo_or_pattern", f"r6_5_logo_or_pattern:pattern_words:{form}")
                r65_hit = True
                break
            if form in ctx.r65_descriptor_words:
                _add("r6_5_logo_or_pattern", f"r6_5_logo_or_pattern:descriptor_words:{form}")
                r65_hit = True
                break
        if not r65_hit and ns.isascii():
            r65_union = ctx.r65_logo_marks | ctx.r65_pattern_words | ctx.r65_descriptor_words
            toks = [t for t in _ASCII_WORD_SPLIT_RE.split(_POSSESSIVE_S_RE.sub("", ns)) if t and t != "s"]
            if len(toks) >= 2 and any(any(st in r65_union for st in _stem_en_token(t)) for t in toks):
                allowed_combo = r65_union | ctx.series_generic_en_tokens | ctx.placeholders
                if all(any(st in allowed_combo for st in _stem_en_token(t)) for t in toks):
                    _add("r6_5_logo_or_pattern", "r6_5_logo_or_pattern:composite")

    # 4. Whole-word match against another attribute's known concept (exempting sibling attrs & dual-slot collisions)
    if not is_dual_slot:
        sibs = ctx.sibling_attrs.get(attr_code, frozenset())
        check_forms = [ns]
        if is_series and brand_stripped and brand_stripped != ns:
            check_forms.append(brand_stripped)
        if is_series and stripped_changed and suffix_stripped and suffix_stripped not in check_forms:
            check_forms.append(suffix_stripped)
        matched_other: str | None = None
        for oac, okeys in sorted(ctx.other_attr_keys.items()):
            if oac == attr_code or oac in sibs:
                continue
            if not is_series and oac == "series":
                continue
            if any(f in okeys for f in check_forms):
                matched_other = oac
                break
        if matched_other is not None:
            _add("other_attr_concept", f"other_attr_concept:{matched_other}")

    # 5. R6.1 category / generic / attr-specific rejectExactValues & rejectPatterns
    if not is_dual_slot:
        own_reject_exact = ctx.r61_attr_reject_exact.get(attr_code, frozenset())
        own_reject_res = ctx.r61_attr_reject_res.get(attr_code, ())
        if ns in own_reject_exact or (is_series and brand_stripped in own_reject_exact):
            _add("r6_1_category_or_generic", "r6_1_category_or_generic:reject_exact")
        elif is_series and (
            ns in ctx.r61_category_and_generic
            or brand_stripped in ctx.r61_category_and_generic
            or (stripped_changed and (not suffix_stripped or suffix_stripped in ctx.r61_category_and_generic or suffix_stripped in own_reject_exact))
        ):
            _add("r6_1_category_or_generic", "r6_1_category_or_generic:category_or_suffix")
        elif any(rx.search(rs) or rx.search(ns) or (is_series and rx.search(brand_stripped)) for rx in own_reject_res):
            _add("r6_1_category_or_generic", "r6_1_category_or_generic:reject_pattern")
        elif is_series and ns.isascii() and re.search(r"[\s'\-_]", ns):
            toks = [t for t in _ASCII_WORD_SPLIT_RE.split(_POSSESSIVE_S_RE.sub("", ns)) if t and t != "s"]
            if len(toks) >= 2:
                # Protect '<BrandUnrestrictedSeries> <GenericType>' (e.g., an official brand series + 'Bag')
                brand_canons = ctx.series_brand_exact_canon_unrestricted.get(rep_brand, frozenset())
                has_brand_canon_head = bool(
                    brand_canons
                    and (
                        toks[0] in brand_canons
                        or " ".join(toks[:-1]) in brand_canons
                    )
                )
                if not has_brand_canon_head:
                    brand_toks = set()
                    if rep_brand:
                        for bs in lex.brand_surfaces_norm_for(rep_brand):
                            if bs.isascii():
                                brand_toks.update(_ASCII_WORD_SPLIT_RE.split(bs))
                    en_pool = ctx.series_generic_en_tokens | ctx.placeholders | ctx.r61_category_and_generic | brand_toks
                    non_series_attrs = [a for a in ctx.other_attr_keys if a != "series"]

                    def _is_generic_en_tok(t: str) -> bool:
                        for st in _stem_en_token(t):
                            if st in en_pool:
                                return True
                            if any(st in ctx.other_attr_keys[a] for a in non_series_attrs):
                                return True
                        return False

                    if all(_is_generic_en_tok(t) for t in toks):
                        _add("r6_1_category_or_generic", "r6_1_category_or_generic:en_generic_phrase")
        elif is_series and ("/" in ns or " " in ns):
            seg_parts = [p.strip() for p in re.split(r"[/\s]+", ns) if p.strip()]
            if len(seg_parts) >= 2:
                non_series_attrs = [a for a in ctx.other_attr_keys if a != "series"]
                seg_pool = ctx.placeholders | ctx.r61_category_and_generic | own_reject_exact

                def _is_r61_seg(seg: str) -> bool:
                    if seg in seg_pool:
                        return True
                    if any(seg in ctx.other_attr_keys[a] for a in non_series_attrs):
                        return True
                    return False

                if all(_is_r61_seg(p) for p in seg_parts):
                    _add("r6_1_category_or_generic", "r6_1_category_or_generic:composite_parts")

    # 6. R6.4 generic restricted words (rule params + profile scan exclusions + >=4-brand colliding generic series)
    if is_series and not is_dual_slot:
        r64_forms = [x for x in dict.fromkeys([ns, brand_stripped, suffix_stripped]) if x]
        if any(f in ctx.r64_generic_restricted for f in r64_forms):
            _add("r6_4_generic_restricted", "r6_4_generic_restricted:rule_or_profile")
        else:
            for f in r64_forms:
                owners = ctx.r64_multibrand_owners.get(f)
                if owners and (not rep_brand or rep_brand not in owners):
                    _add("r6_4_generic_restricted", f"r6_4_generic_restricted:multibrand_colliding:{f}")
                    break

    return bool(reasons), reasons, primary


def prescreen_candidates_batch(
    candidates: Iterable[Mapping[str, Any]],
    *,
    m2_release: CompiledM2Release,
    compiled: CompiledV4Profile | None = None,
) -> dict[str, Any]:
    """Run CPU prescreening over a sequence of candidate dicts and return counts, reason distribution, and partition."""
    ctx = build_prescreen_context(m2_release, compiled=compiled)
    screened_out: list[dict[str, Any]] = []
    remaining: list[dict[str, Any]] = []
    by_reason: Counter[str] = Counter()
    by_attr_screened: Counter[str] = Counter()
    by_attr_remaining: Counter[str] = Counter()

    for cand in candidates:
        ac = str(cand.get("attrCode") or cand.get("attr_code") or "").strip()
        bs = str(cand.get("brandScope") or cand.get("brand_scope") or "").strip()
        ns = str(cand.get("normalizedSurface") or cand.get("normalized_surface") or "").strip()
        rs = str(cand.get("rawSurface") or cand.get("raw_surface") or ns).strip()
        is_out, reasons, primary = prescreen_review_candidate(
            attr_code=ac,
            brand_scope=bs,
            normalized_surface=ns,
            raw_surface=rs,
            ctx=ctx,
        )
        if is_out:
            screened_out.append({**dict(cand), "screenOutPrimaryReason": primary, "screenOutReasons": reasons})
            by_reason[primary or "unknown"] += 1
            by_attr_screened[ac] += 1
        else:
            remaining.append(dict(cand))
            by_attr_remaining[ac] += 1

    total = len(screened_out) + len(remaining)
    return {
        "beforePrescreen": total,
        "screenedOutCount": len(screened_out),
        "remainingForVoteCount": len(remaining),
        "r65RulePresent": ctx.r65_available,
        "byReason": dict(by_reason.most_common()),
        "screenedOutByAttr": dict(by_attr_screened.most_common()),
        "remainingByAttr": dict(by_attr_remaining.most_common()),
        "screenedOut": screened_out,
        "remaining": remaining,
    }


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
    categories: set[str]
    source_fields: set[str]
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
        cat = str(sample.get("category") or "").strip()
        if cat:
            self.categories.add(cat)
        sf = str(sample.get("sourceField") or "").strip()
        if sf:
            self.source_fields.add(sf)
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
    raw_surface: str,
    dominant_kind: str,
    representative_samples: list[dict[str, Any]],
    m2_release: CompiledM2Release,
    compiled: CompiledV4Profile | None,
    is_brand_scoped_attr: bool,
) -> tuple[str, str | None, str | None, str]:
    """Compute top-1 deterministic suggested target concept (same attr & brand scope, <= 8 ranked options)."""
    if is_brand_scoped_attr and not brand_scope:
        return "scope_fix", None, None, "nickname"

    options = build_candidate_target_options(
        m2_release=m2_release,
        attr_code=attr_code,
        brand_scope=brand_scope,
        normalized_surface=normalized_surface,
        raw_surface=raw_surface,
        representative_samples=representative_samples,
        compiled=compiled,
        max_options=DEFAULT_MAX_TARGET_OPTIONS,
    )
    top_cid = str(options[0]["conceptId"]) if options else None
    top_name = str(options[0]["canonicalName"]) if options else None

    if dominant_kind == "scope_conflict":
        return "scope_fix", top_cid, top_name, "nickname"
    if dominant_kind == "nickname_clue":
        return ("brand_scoped_nickname" if brand_scope else "review_clue"), top_cid, top_name, "nickname"
    return ("map_to_concept" if top_cid else "review_oov"), top_cid, top_name, ("nickname" if brand_scope else "synonym")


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
    # Record any already-matched series concept on this product to help co-occurrence target ranking
    matched_series_slot = attrs_map.get("series") if isinstance(attrs_map.get("series"), Mapping) else None
    matched_series_cid: str | None = None
    if matched_series_slot and str(matched_series_slot.get("status") or "").lower() == "ok":
        mc = str(matched_series_slot.get("conceptId") or "").strip()
        if mc:
            matched_series_cid = m2_release.resolve_representative_concept_id(mc) or mc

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
        if not attr_code or not norm_surface or norm_surface in lex.placeholders:
            return
        if len(norm_surface) > 48:
            return
        # Skip if already actively mapped by an approved rule for this exact key
        alias_sk = format_scope_key((("brand", brand_scope),)) if brand_scope else ""
        if kind != "scope_conflict" and m2_release.lookup_approved_rule(attr_code, alias_sk, norm_surface) is not None:
            return
        snippets = _truncate_snippets(
            field_texts,
            priority_fields=(
                source_field,
                "title",
                "sku_name",
                "brand_name",
                "series_name",
                "series_other_name",
                "alias_name",
            ),
        )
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
                categories=set(),
                source_fields=set(),
            )
            buckets[bkey] = bucket
        sample: dict[str, Any] = {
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
            "fieldSnippets": snippets,
            "imageRefs": list(images[:4]),
        }
        if matched_series_cid and attr_code == "series":
            sample["matchedSeriesConceptId"] = matched_series_cid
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
    compiled: CompiledV4Profile | None,
    scoped_attrs: frozenset[str],
    buckets: Mapping[tuple[str, str, str], _CandidateBucket],
    allowlist: AllowlistManifest,
    stage_counts: dict[str, Any],
    min_distinct_items: int = 1,
    max_candidates: int | None = None,
) -> dict[str, Any]:
    """Prescreen, rank target suggestions, persist to `pi_v4_review_candidate` (overwrite batch_id), and log `pi_jobs`."""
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

    prescreen_ctx = build_prescreen_context(m2_release, compiled=compiled)
    screened_out_count = 0
    remaining_for_vote_count = 0
    screened_by_reason: Counter[str] = Counter()
    screened_by_attr: Counter[str] = Counter()
    remaining_by_attr: Counter[str] = Counter()
    suggested_non_null_count = 0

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
        # Sort representative samples deterministically
        samples_sorted = sorted(bucket.samples, key=lambda s: (s["sourceDataset"], s["itemKey"]))
        mined_cats = sorted(
            bucket.categories
            | {str(s.get("category") or "").strip() for s in samples_sorted if str(s.get("category") or "").strip()}
        )
        mined_fields = sorted(
            bucket.source_fields
            | {str(s.get("sourceField") or "").strip() for s in samples_sorted if str(s.get("sourceField") or "").strip()}
        )

        is_screened_out, screen_reasons, primary_reason = prescreen_review_candidate(
            attr_code=bucket.attr_code,
            brand_scope=bucket.brand_scope,
            normalized_surface=bucket.normalized_surface,
            raw_surface=raw_surface,
            ctx=prescreen_ctx,
        )

        if is_screened_out:
            screened_out_count += 1
            screened_by_reason[primary_reason or "unknown"] += 1
            screened_by_attr[bucket.attr_code] += 1
            vote_status = "screened_out"
            vote_detail = {
                "screenedOut": True,
                "primaryReason": primary_reason,
                "reasons": screen_reasons,
                "r65RulePresent": prescreen_ctx.r65_available,
            }
            sugg_act = "screened_out"
            sugg_cid = None
            sugg_name = None
            sugg_rk = "nickname" if bucket.brand_scope else "synonym"
        else:
            remaining_for_vote_count += 1
            remaining_by_attr[bucket.attr_code] += 1
            vote_status = "pending"
            vote_detail = {}
            sugg_act, sugg_cid, sugg_name, sugg_rk = _compute_candidate_suggestion(
                attr_code=bucket.attr_code,
                brand_scope=bucket.brand_scope,
                normalized_surface=bucket.normalized_surface,
                raw_surface=raw_surface,
                dominant_kind=dominant_kind,
                representative_samples=samples_sorted,
                m2_release=m2_release,
                compiled=compiled,
                is_brand_scoped_attr=(bucket.attr_code in scoped_attrs),
            )
            if sugg_cid:
                suggested_non_null_count += 1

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
                vote_status,
                json.dumps(vote_detail, ensure_ascii=False, separators=(",", ":")),
                json.dumps(mined_cats, ensure_ascii=False, separators=(",", ":")),
                json.dumps(mined_fields, ensure_ascii=False, separators=(",", ":")),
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
    stage_counts["beforePrescreenCandidates"] = len(rows_to_insert)
    stage_counts["screenedOutCandidates"] = screened_out_count
    stage_counts["remainingForVoteCandidates"] = remaining_for_vote_count
    stage_counts["screenedOutByReason"] = dict(screened_by_reason.most_common())
    stage_counts["suggestedTargetNonNullCandidates"] = suggested_non_null_count
    stage_counts["r65RulePresent"] = prescreen_ctx.r65_available

    prescreen_summary = {
        "beforePrescreen": len(rows_to_insert),
        "screenedOutCount": screened_out_count,
        "remainingForVoteCount": remaining_for_vote_count,
        "r65RulePresent": prescreen_ctx.r65_available,
        "byReason": dict(screened_by_reason.most_common()),
        "screenedOutByAttr": dict(screened_by_attr.most_common()),
        "remainingByAttr": dict(remaining_by_attr.most_common()),
    }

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
                "voteStatus": r[14],
                "suggestedAction": r[10],
                "suggestedTargetConceptId": r[11],
                "suggestedTargetName": r[12],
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
        "prescreen": prescreen_summary,
        "distribution": distribution,
    }

    with store._lock, closing(store._connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        store._check_profile_maintenance_conn(conn, profile_id)
        # Candidate IDs are deterministic. An open browser must not accept a stale
        # version after re-mining the same batch, even when the surface survives.
        prior_versions = dict(
            conn.execute(
                "SELECT id,row_version FROM pi_v4_review_candidate WHERE profile_id=? AND batch_id=?",
                (profile_id, batch_id),
            )
        )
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
                    suggested_rule_kind, vote_status, vote_detail_json,
                    applicable_categories_json, allowed_fields_json,
                    review_status, created_at, updated_at, row_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
                """,
                ((*r, prior_versions.get(r[0], 0) + 1) for r in rows_to_insert),
            )
            store.refresh_candidate_sections(conn, profile_id, batch_id)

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
                list(b.categories),
                list(b.source_fields),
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

    for ac, b_scope, ns, raw_cnts, kind_cnts, pkeys, samples, cats, sfields in compact:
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
                categories=set(),
                source_fields=set(),
            )
            buckets[bkey] = bucket
        bucket.raw_surface_counts.update(raw_cnts)
        bucket.kind_counts.update(kind_cnts)
        bucket.product_keys.update(pkeys)
        bucket.categories.update(cats)
        bucket.source_fields.update(sfields)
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
        compiled=compiled,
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
                           bound_fields_json, input_images_json, content_hash, trace_json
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
                    trace = json.loads(row["trace_json"] or "{}")
                    binding = compiled.binding_for(ds, trace.get("bindingRuleId"))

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
        compiled=compiled,
        scoped_attrs=scoped_attrs,
        buckets=buckets,
        allowlist=allowlist,
        stage_counts=stage_counts,
        min_distinct_items=min_distinct_items,
        max_candidates=max_candidates,
    )
