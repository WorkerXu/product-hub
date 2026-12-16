"""Frozen development manifest and SELECT-only adapter to DesktopStore's real cursor methods."""

import hashlib
import json
import os
import random
import re
import threading
import time
from bisect import bisect_right
from collections import Counter, defaultdict
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from backend.store import DesktopStore
from product_intel.service import extract_text_and_images_from_record

ALLOWED_PATH = Path("/root/attr-dev/allowed_ids_v2.json")
ALLOWED_SHA = "d2d991c6c435de5b9dc068426204d0c6e650ba5546904d98d6767c242ee6bf32"
ALLOWED_COUNT = 492300
SEED = 20261214
SIZES = dict(
    cold=16,
    warm=64,
    c4=96,
    c8=96,
    c16=96,
    consistency=100,
    stock=3072,
    daily=1000,
    stress=1000,
    burst=256,
    insert=256,
    visual=128,
    interrupt=128,
    cycle=320,
    scan=0,
)
M4_SIZES = {k: v for k, v in SIZES.items() if k != "visual"}
DATASETS = ("std_sku_products", "lxa_market_products", "ahs_unmapped_sku_products", "xbiao_watch_products")


def save(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    tmp.replace(path)


def read(path):
    return json.loads(path.read_bytes())


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def ids_hash(ids):
    return hashlib.sha256("\n".join(ids).encode()).hexdigest()


def allowed(path):
    if path != ALLOWED_PATH or path.resolve() != ALLOWED_PATH:
        raise ValueError(f"Recording requires {ALLOWED_PATH}")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != ALLOWED_SHA:
        raise ValueError("allowed_ids_v2.json SHA-256 mismatch")
    manifest = json.loads(raw)
    ids = manifest["record_ids"] if isinstance(manifest, dict) else manifest
    if (not isinstance(ids, list) or len(ids) != ALLOWED_COUNT
            or not all(isinstance(rid, str) and rid for rid in ids) or len(set(ids)) != len(ids)):
        raise ValueError("Wrong development manifest")
    return sorted(ids)


def mysql():
    import pymysql

    socket = os.getenv("M3_MYSQL_SOCKET")
    db = pymysql.connect(
        host=os.getenv("M3_MYSQL_HOST", "127.0.0.1"),
        unix_socket=socket,
        port=int(os.getenv("M3_MYSQL_PORT", "3306")),
        database="product_hub",
        user=os.getenv("M3_MYSQL_USER", "root"),
        password=os.getenv("M3_MYSQL_PASSWORD", ""),
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=True,
        init_command="SET SESSION TRANSACTION READ ONLY",
    )
    with db.cursor() as cur:
        cur.execute("SELECT @@session.transaction_read_only AS ro")
        if cur.fetchone()["ro"] != 1:
            db.close()
            raise RuntimeError("MySQL session is not read only")
    return db


class Reader:
    """Restrict every DesktopStore SELECT before execution, including final ID rereads."""

    def __init__(self, source):
        self.source = source
        self.db = mysql()

    def close(self):
        self.db.close()

    def execute(self, sql, params):
        if not sql.startswith("SELECT ") or " FROM emitted_records " not in sql:
            raise ValueError("Only emitted_records SELECT is supported")
        ids = self.source.ids
        pk = "FORCE INDEX (PRIMARY)" in sql
        reverse = "ORDER BY id DESC" in sql
        first = 0
        if "WHERE id IN (" in sql:
            if not set(params) <= self.source.permitted:
                raise ValueError("Out-of-scope ID reread")
            ids = list(params)
        elif pk and not reverse and "id > ?" in sql:
            # The allowed manifest uses ASCII IDs. Always carry SQL's own lower/upper bounds.
            first = bisect_right(ids, params[-2])
        if reverse:
            ids = list(reversed(ids))
        width = 4096 if pk else max(1, len(ids))
        # A page may stop at a whitelist boundary. Never signal EOF for an empty slice.
        for off in range(first, len(ids), width):
            group = ids[off : off + width]
            slots = ",".join(["%s"] * len(group))
            if pk:
                guard = f"id >= %s AND id <= %s AND BINARY id IN ({slots})"
                values = [min(group), max(group), *group, *params]
            else:
                guard = f"id IN ({slots}) AND BINARY id IN ({slots})"
                values = [*group, *group, *params]
            query = sql.replace("?", "%s").replace(" WHERE ", f" WHERE {guard} AND ", 1)
            with self.db.cursor() as cur:
                start = time.monotonic()
                plan = None
                examined = None
                if pk:
                    cur.execute("EXPLAIN ANALYZE " + query, values)
                    plan = next(iter(cur.fetchone().values()))
                    # MySQL can echo thousands of allowlisted literal IDs per page.
                    plan = re.sub(r"(?i)\bin \([^()\n]{512,}\)", "IN (allowlist slice)", plan)
                    matches = re.findall(r"actual time=[^)]*?rows=([\d.e+]+) loops=(\d+)", plan)
                    if matches:
                        rows, loops = matches[-1]
                        examined = round(float(rows) * int(loops))
                ran = time.monotonic()
                cur.execute(query, values)
                result = cur.fetchall()
                self.source.log(
                    "sql",
                    sql=sql,
                    lower=min(group),
                    upper=max(group),
                    n=len(result),
                    scope_sha256=ids_hash(group),
                    scope_n=len(group),
                    plan=plan,
                    examined=examined,
                    explain_s=ran - start,
                    select_s=time.monotonic() - ran,
                    bytes=sum(len((r.get("payload_json") or "").encode()) for r in result),
                )
                if result:
                    return Rows(result)
        return Rows([])


class Rows:
    def __init__(self, rows):
        self.rows = rows

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


class LimitedSource(DesktopStore):
    def __init__(self, ids, log):
        # DesktopStore.__init__ runs migrations. Use only its four read methods.
        self._db = SimpleNamespace(engine="mysql", t=lambda table: table)
        self._lock = threading.RLock()
        self.ids = sorted(ids)
        self.permitted = set(ids)
        self.log = log

    def _connect(self):
        return Reader(self)


class TimedSource:
    def __init__(self, source, log):
        self.source = source
        self.log = log

    def __getattr__(self, name):
        method = getattr(self.source, name)

        def timed(*args, **kwargs):
            start = time.monotonic()
            result = method(*args, **kwargs)
            rows = result
            if name == "read_emitted_ids":
                rows = list(result.values())
            elif name == "query_emitted_records_cursor":
                rows = result["records"]
            elif name == "emitted_window":
                rows = []
            self.log(
                "read",
                operation=name,
                elapsed=time.monotonic() - start,
                query=kwargs,
                bound=result if name == "emitted_window" else None,
                ids=[r["id"] for r in rows],
            )
            return result

        return timed


def metadata_rows(ids, fixture):
    # One bounded primary-key range per sorted allowlist slice. An unbounded
    # id IN (...) can fall back to a full scan for *every* slice on MySQL.
    columns = "id, dataset_name, payload_json, emitted_at, record_index"
    table = "emitted_records" if fixture else "emitted_records FORCE INDEX (PRIMARY)"
    guard = "id" if fixture else "BINARY id"
    marker = "?" if fixture else "%s"
    ordered = sorted(ids)
    with closing(DesktopStore(fixture)._connect() if fixture else mysql()) as db:
        for start in range(0, len(ordered), 4096):
            group = ordered[start : start + 4096]
            slots = ",".join([marker] * len(group))
            sql = (
                f"SELECT {columns} FROM {table} WHERE id >= {marker} AND id <= {marker} "
                f"AND {guard} IN ({slots}) ORDER BY id"
            )
            params = [group[0], group[-1], *group]
            if fixture:
                yield from db.execute(sql, params).fetchall()
            else:
                with db.cursor() as cur:
                    cur.execute(sql, params)
                    yield from cur.fetchall()


def metadata(ids, bindings, fixture=None):
    """Preflight fetches only allowed records. Store sampling covariates, never predictions."""
    for row in metadata_rows(ids, fixture):
        ds = row["dataset_name"]
        if ds not in DATASETS:
            continue
        data = json.loads(row["payload_json"])
        item = data if isinstance(data, dict) else {}
        binding = bindings[ds]
        _, images = extract_text_and_images_from_record(
            data, text_fields=["title"], image_fields=binding["imageFields"]
        )
        category = (
            item.get("parent_category_name")
            or item.get("category_name")
            or ("腕表" if ds == "xbiao_watch_products" else "未知")
        )
        nfields = sum(bool(item.get(k)) for k in binding["textFields"])
        title = str(item.get("title") or item.get("sku_name") or "")
        mixed = category in binding["fieldContracts"].get("mixedSourceCategories", [])
        yield dict(
            id=row["id"],
            ds=ds,
            layer=f"{ds}/{category}",
            category=str(category),
            image=bool(images),
            fields=nfields,
            mixed=mixed,
            length=len(title),
            arrival=row["emitted_at"],
            index=row["record_index"],
        )


def sampling(rows, counts):
    # Sort before shuffling, so the seed is independent of SELECT result order.
    rng = random.Random(SEED)
    rows.sort(key=lambda r: r["id"])
    rng.shuffle(rows)
    recent = sorted(rows, key=lambda r: (r["arrival"], r["index"], r["id"]))
    groups = defaultdict(list)
    for r in rows:
        groups[r["layer"]].append(r)
    # Systematic sampling within strata, reserving the first slot for sparse strata.
    proportional = sorted((i / len(group), layer, i) for layer, group in groups.items() for i in range(len(group)))
    stock = [groups[layer][i] for _, layer, i in proportional[: counts.get("stock", 0)]]
    rng.shuffle(stock)
    stress = sorted(rows, key=lambda r: (r["image"], r["mixed"], r["fields"] <= 4, r["length"]), reverse=True)
    balanced = []
    # Preserve a quota of richly structured watches for the many watch-only slots.
    structured = [r for r in rows if r["ds"] == "xbiao_watch_products"]
    watches = sorted(structured, key=lambda r: r["fields"], reverse=True)[:16]
    reserved = {r["id"] for r in watches}
    for layer in groups.values():
        rich = sorted(layer, key=lambda r: (r["fields"], r["length"]), reverse=True)
        balanced.extend(enumerate(rich[:100]))
    diverse = watches + [r for _, r in sorted(balanced, key=lambda p: p[0]) if r["id"] not in reserved]
    selected = {}
    for name, n in counts.items():
        if name == "scan" and not n:
            continue
        pool = rows
        if name == "daily":
            pool = recent[-n:]
        elif name == "stock":
            pool = stock
        elif name == "stress":
            pool = stress
        elif name == "visual":
            pool = [r for r in rows if r["image"]]
        elif name == "consistency":
            pool = sorted(diverse[:50], key=lambda r: r["ds"]) + sorted(diverse[50:100], key=lambda r: r["ds"])
        elif name == "insert":
            pool = sorted(rows[:n], key=lambda r: r["ds"])
        elif name == "cycle":
            pool = sorted(
                max(([r for r in rows if r["ds"] == ds] for ds in DATASETS), key=len), key=lambda r: r["id"]
            )
        elif name in ("c4", "c8", "c16"):
            pool = rows[:n]
        selected[name] = pool[:n]
    return selected


def freeze(root, ids, profile, sizes, identity, fixture=None):
    rows = list(metadata(ids, {b["datasetName"]: b for b in profile["bindings"]}, fixture))
    layers = Counter(r["layer"] for r in rows)
    selected = sampling(rows, sizes)
    plan = dict(
        identity=identity,
        seed=SEED,
        created=time.time(),
        eligible=len(rows),
        layers=layers,
        image_count=sum(r["image"] for r in rows),
        segments={},
    )
    if identity.get("schema_version") == "v4.2":
        by_ds = Counter(r["ds"] for r in rows)
        plan["scope_audit"] = dict(
            allowed_count=len(ids),
            allowed_sha256=ids_hash(ids),
            allowed_file_sha256=identity.get("allowed_file_sha256"),
            eligible_count=len(rows),
            datasets=dict(sorted(by_ds.items())),
            empty_datasets=[ds for ds in DATASETS if not by_ds[ds]],
            sparse_layers=sorted(layer for layer, cnt in layers.items() if cnt < 32),
            fetched_at_utc=datetime.now(UTC).isoformat(),
        )
    for name, n in sizes.items():
        records = selected.get(name, [])
        if name in ("stock", "cold", "warm", "c4", "c8", "c16", "burst"):
            records = sorted(records, key=lambda r: (r["ds"], r["arrival"], r["index"], r["id"]))
        order = [r["id"] for r in records]
        if name == "scan" and not n:
            order = ids
        if n and len(order) != n:
            raise ValueError(f"{name}: requested {n}, available {len(order)}")
        if name == "daily":
            for r in records:
                datetime.fromisoformat(r["arrival"])
        plan["segments"][name] = dict(
            records=records,
            count=len(order),
            order_sha256=ids_hash(order),
            layers=Counter(r["layer"] for r in records),
        )
    save(root / "plan.json", plan)
    return plan
