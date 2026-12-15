"""Versioned SQLite full-fidelity record & replay bundle (replay-bundle-v2).

Captures the complete per-record execution trace from image acquisition through model dispatch:
- Frozen input snapshot per record (`input_snapshots`)
- Content-addressed SHA-256 deduplicated image bytes (`media_blobs`, optional external shared blob dirs):
  both raw fetched bytes AND actual processed bytes sent to the model
- Ordered per-record causal event stream (`record_events`) covering:
  * Image fetch/decode/size-gate/attach/not_attempted outcomes & degradation branches
  * Model HTTP responses (2xx/non-2xx, schema fallback, truncation retry) AND transport timeouts/errors
- Atomic per-record commit marker (`record_commits`): blobs + events are persisted before the commit
  flag is atomically committed; interrupted retries get a new `attempt_id`
- Sealed manifest (`bundle_manifest`) with format version, digests, switches, and overall `bundle_sha256`

Concurrency safety:
- Uses `contextvars.ContextVar` so concurrent `asyncio.gather` tasks each read/write their own
  isolated `(record_id, logical_call, event_seq)` stream without cross-record interference.
- Supports subset / incremental (A8 50+50) and shuffled (A9) replay identically by `record_id`.
- On replay, opens strictly read-only, validates format/manifest/digests/blobs upfront, injects
  recorded image failures or stored processed bytes (zero Pillow re-encoding drift), and raises
  `ReplayIntegrityError` on missing events, hash mismatches, corrupt blobs, or unconsumed events.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterator, Literal

from product_intel.replay_errors import (
    ModelReplayMissError,
    ReplayError,
    ReplayInputConflictError,
    ReplayIntegrityError,
    ReplayOfflineGuardError,
)

REPLAY_BUNDLE_FORMAT_VERSION = "replay-bundle-v2"
OLD_BUNDLE_UNORDERED_SNAPSHOT_ERROR = "旧包冻结输入不保序，请附 --records-jsonl 或重录"

ReplayBundleMode = Literal["record", "replay"]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def canonical_json_dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def preserve_order_json_dumps(obj: Any) -> str:
    """Serialize JSON preserving exact dict key insertion order at every nesting level."""
    return json.dumps(obj, ensure_ascii=False, sort_keys=False, separators=(",", ":"))


def _normalize_expected_image_sha256_map(raw_map: Any) -> dict[int, str]:
    if not isinstance(raw_map, dict):
        return {}
    out: dict[int, str] = {}
    for k, v in raw_map.items():
        if v is None:
            continue
        sv = str(v).strip()
        if sv:
            out[int(k)] = sv
    return out


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_json(obj: Any) -> str:
    return hashlib.sha256(canonical_json_dumps(obj).encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class RecordedEvent:
    event_seq: int
    event_kind: Literal["image", "llm"]
    logical_call: str
    attempt_seq: int
    payload: dict[str, Any]


@dataclass
class _StagedBlob:
    sha256: str
    mime_type: str
    data: bytes


@dataclass
class RecordReplayContext:
    """Per-record isolated ContextVar state for recording or replaying one record's events."""

    bundle: ReplayBundle
    record_id: str
    mode: ReplayBundleMode
    input_record: dict[str, Any] | None = None
    dataset_name: str = ""
    expected_image_sha256_by_index: dict[int, str] = field(default_factory=dict)
    logical_call_stack: list[str] = field(default_factory=list)
    _attempt_counters: dict[tuple[str, str], int] = field(default_factory=dict)

    # Record-mode staging buffers (flushed atomically on commit_record)
    _staged_blobs: dict[str, _StagedBlob] = field(default_factory=dict)
    _staged_events: list[RecordedEvent] = field(default_factory=list)
    committed: bool = False
    visual_attempt: int | None = None

    # Replay-mode cursor
    _replay_events: list[RecordedEvent] = field(default_factory=list)
    _replay_cursor: int = 0

    @property
    def current_logical_call(self) -> str:
        return self.logical_call_stack[-1] if self.logical_call_stack else "default"

    def recorded_frequency_penalty(self) -> float | None:
        """A selected whole attempt may be a redo replayed into an empty store."""
        if self.mode != "replay" or self._replay_cursor >= len(self._replay_events):
            return None
        event = self._replay_events[self._replay_cursor]
        if event.event_kind != "llm":
            return None
        return event.payload.get("frequency_penalty")

    def next_attempt_seq(self, event_kind: str, logical_call: str) -> int:
        key = (event_kind, logical_call)
        val = self._attempt_counters.get(key, 0)
        self._attempt_counters[key] = val + 1
        return val

    def stage_blob(self, data: bytes, *, mime_type: str = "") -> str:
        digest = sha256_bytes(data)
        if digest not in self._staged_blobs:
            self._staged_blobs[digest] = _StagedBlob(sha256=digest, mime_type=mime_type, data=data)
        return digest

    def stage_event(
        self,
        *,
        event_kind: Literal["image", "llm"],
        logical_call: str | None,
        payload: dict[str, Any],
        attempt_seq: int | None = None,
    ) -> RecordedEvent:
        lcall = logical_call or self.current_logical_call
        aseq = self.next_attempt_seq(event_kind, lcall) if attempt_seq is None else int(attempt_seq)
        ev = RecordedEvent(
            event_seq=len(self._staged_events),
            event_kind=event_kind,
            logical_call=lcall,
            attempt_seq=aseq,
            payload=dict(payload),
        )
        if self.visual_attempt is not None:
            self.bundle.save_visual_event(self, ev)
        self._staged_events.append(ev)
        return ev

    def consume_event(
        self,
        *,
        expected_kind: Literal["image", "llm"],
        logical_call: str | None,
    ) -> RecordedEvent:
        if self.mode != "replay":
            raise ReplayIntegrityError("consume_event called outside replay mode.")
        lcall = logical_call or self.current_logical_call
        if self._replay_cursor >= len(self._replay_events):
            raise ReplayIntegrityError(
                f"Replay missing {expected_kind} event for record '{self.record_id}' at seq={self._replay_cursor} "
                f"(logical_call='{lcall}', total_recorded={len(self._replay_events)})."
            )
        ev = self._replay_events[self._replay_cursor]
        if ev.event_kind != expected_kind:
            raise ReplayIntegrityError(
                f"Replay event kind mismatch for record '{self.record_id}' at seq={self._replay_cursor}: "
                f"expected '{expected_kind}' (logical_call='{lcall}'), recorded '{ev.event_kind}' "
                f"(logical_call='{ev.logical_call}')."
            )
        if ev.logical_call != lcall:
            raise ReplayIntegrityError(
                f"Replay logical_call mismatch for record '{self.record_id}' at seq={self._replay_cursor}: "
                f"expected '{lcall}', recorded '{ev.logical_call}'."
            )
        self._replay_cursor += 1
        return ev

    def assert_all_consumed(self) -> None:
        if self.mode != "replay":
            return
        if self._replay_cursor != len(self._replay_events):
            remaining = [
                f"{e.event_seq}:{e.event_kind}:{e.logical_call}"
                for e in self._replay_events[self._replay_cursor :]
            ]
            raise ReplayIntegrityError(
                f"Unconsumed replay events for record '{self.record_id}': "
                f"consumed {self._replay_cursor}/{len(self._replay_events)}, remaining={remaining}."
            )


_ACTIVE_REPLAY_CONTEXT: ContextVar[RecordReplayContext | None] = ContextVar(
    "product_intel_active_replay_context",
    default=None,
)
_LOGICAL_CALL: ContextVar[str] = ContextVar("product_intel_logical_call", default="")


def current_logical_call() -> str:
    """Also identify the step when dispatching without a replay bundle."""
    return _LOGICAL_CALL.get()


def get_active_replay_context() -> RecordReplayContext | None:
    return _ACTIVE_REPLAY_CONTEXT.get()


@contextmanager
def logical_call_scope(name: str) -> Iterator[None]:
    """Share the same logical step with live dispatch, fault injection and replay."""
    ctx = _ACTIVE_REPLAY_CONTEXT.get()
    token = _LOGICAL_CALL.set(name)
    if ctx is not None:
        ctx.logical_call_stack.append(str(name))
    try:
        yield
    finally:
        _LOGICAL_CALL.reset(token)
        if ctx is not None:
            ctx.logical_call_stack.pop()


def is_replay_bundle_v2_path(path: str | Path) -> bool:
    """Return True iff `path` is an existing v2 replay bundle (SQLite file or directory with bundle.sqlite)."""
    p = Path(path).expanduser().resolve()
    db_file = (p / "bundle.sqlite") if p.is_dir() else p
    if not db_file.is_file():
        return False
    try:
        uri = f"{db_file.as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=10.0)
        try:
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='bundle_manifest'"
            ).fetchone()
            return row is not None
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def resolve_bundle_db_path(path: str | Path) -> tuple[Path, list[Path]]:
    """Resolve either a single `.sqlite` file path or a bundle directory into `(db_path, auto_blob_dirs)`."""
    p = Path(path).expanduser().resolve()
    if p.is_dir() or (not p.exists() and p.suffix == ""):
        return p / "bundle.sqlite", [p / "blobs"]
    return p, []


class ReplayBundle:
    """Thread-safe SQLite v2 record & replay bundle with SHA-256 media store and atomic commits."""

    def __init__(
        self,
        path: str | Path,
        *,
        mode: ReplayBundleMode,
        shared_blob_dirs: list[str | Path] | None = None,
        verify_on_open: bool = True,
    ) -> None:
        if mode not in ("record", "replay"):
            raise ValueError(f"Invalid ReplayBundle mode={mode!r}; expected 'record' or 'replay'.")
        db_file, auto_dirs = resolve_bundle_db_path(path)
        self.db_path: Path = db_file
        self.mode: ReplayBundleMode = mode
        self.read_only: bool = mode == "replay"
        self.shared_blob_dirs: list[Path] = [
            *auto_dirs,
            *(Path(d).expanduser().resolve() for d in (shared_blob_dirs or [])),
        ]
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self.manifest: dict[str, Any] = {}
        self.visual_run: dict[str, Any] | None = None
        self.visual_run_key = None
        self.visual_run_digest = None
        self.sealed = False
        self.format_version: str = REPLAY_BUNDLE_FORMAT_VERSION

        if self.read_only:
            if not self.db_path.is_file():
                raise ReplayIntegrityError(f"Replay bundle file does not exist: {self.db_path}")
            self._open_ro()
            if verify_on_open:
                try:
                    self.verify_integrity()
                except Exception:
                    self.close()
                    raise
        else:
            self._ensure_initialized_rw()
            pending = self._read_manifest_dict(self._open_rw()).get("visual_run")
            if pending:
                self.sealed = bool(self._open_rw().execute("SELECT sealed FROM bundle_manifest WHERE id=1").fetchone()[0])
                self.visual_run = pending
                self.visual_run_digest = sha256_json(pending)

    @classmethod
    def open_readonly(
        cls,
        path: str | Path,
        *,
        shared_blob_dirs: list[str | Path] | None = None,
        verify: bool = True,
    ) -> ReplayBundle:
        return cls(path, mode="replay", shared_blob_dirs=shared_blob_dirs, verify_on_open=verify)

    @classmethod
    def open_for_record(
        cls,
        path: str | Path,
        *,
        shared_blob_dirs: list[str | Path] | None = None,
    ) -> ReplayBundle:
        return cls(path, mode="record", shared_blob_dirs=shared_blob_dirs, verify_on_open=False)

    def resume_visual_recording(self, destination: str | Path) -> ReplayBundle:
        """Fork a verified partial recording without changing its original seal."""
        if not self.read_only:
            raise ReplayIntegrityError("Resume requires a read-only source")
        self.verify_integrity()
        if "visual_run" not in self.manifest or not self.manifest.get("extra", {}).get("partial"):
            raise ReplayIntegrityError("Expected a partial visual recording")
        db, _ = resolve_bundle_db_path(destination)
        db.parent.mkdir(parents=True, exist_ok=True)
        db.touch(exist_ok=False)
        target = sqlite3.connect(db)
        try:
            with self._lock, target:
                self._open_ro().backup(target)
                target.execute("UPDATE bundle_manifest SET sealed=0,bundle_sha256='' WHERE id=1")
        finally:
            target.close()
        return ReplayBundle.open_for_record(destination, shared_blob_dirs=self.shared_blob_dirs)

    def _open_rw(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=FULL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=15000;")
        self._conn = conn
        return conn

    def _open_ro(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        try:
            uri = f"{self.db_path.as_uri()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=30.0, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON;")
            conn.execute("PRAGMA busy_timeout = 15000;")
        except sqlite3.Error:
            # Fallback for strictly read-only filesystems / chmod 0444 files
            uri = f"{self.db_path.as_uri()}?mode=ro&immutable=1"
            conn = sqlite3.connect(uri, uri=True, timeout=30.0, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON;")
        self._conn = conn
        return conn

    def _ensure_initialized_rw(self) -> None:
        with self._lock:
            conn = self._open_rw()
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS bundle_manifest (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    format_version TEXT NOT NULL,
                    manifest_json TEXT NOT NULL,
                    manifest_sha256 TEXT NOT NULL,
                    bundle_sha256 TEXT NOT NULL DEFAULT '',
                    sealed INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS input_snapshots (
                    record_id TEXT PRIMARY KEY,
                    dataset_name TEXT NOT NULL DEFAULT '',
                    record_json TEXT NOT NULL,
                    record_sha256 TEXT NOT NULL,
                    order_preserved INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS media_blobs (
                    sha256 TEXT PRIMARY KEY,
                    byte_len INTEGER NOT NULL,
                    mime_type TEXT NOT NULL DEFAULT '',
                    data BLOB NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS record_commits (
                    record_id TEXT PRIMARY KEY,
                    attempt_id INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    event_count INTEGER NOT NULL,
                    image_event_count INTEGER NOT NULL,
                    llm_event_count INTEGER NOT NULL,
                    semantic_result_json TEXT NOT NULL DEFAULT '{}',
                    result_digest TEXT NOT NULL DEFAULT '',
                    committed_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS record_events (
                    record_id TEXT NOT NULL,
                    attempt_id INTEGER NOT NULL,
                    event_seq INTEGER NOT NULL,
                    event_kind TEXT NOT NULL,
                    logical_call TEXT NOT NULL,
                    attempt_seq INTEGER NOT NULL DEFAULT 0,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (record_id, attempt_id, event_seq)
                );
                CREATE INDEX IF NOT EXISTS idx_record_events_lookup
                    ON record_events (record_id, attempt_id, event_seq);
                """
            )
            snap_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(input_snapshots)").fetchall()}
            if "order_preserved" not in snap_cols:
                conn.execute("ALTER TABLE input_snapshots ADD COLUMN order_preserved INTEGER NOT NULL DEFAULT 0")
            now = _utc_now_iso()
            existing = conn.execute("SELECT 1 FROM bundle_manifest WHERE id = 1").fetchone()
            if existing is None:
                init_manifest = {
                    "format_version": REPLAY_BUNDLE_FORMAT_VERSION,
                    "expected_record_ids": [],
                    "input_snapshot_order_preserved": True,
                }
                mjson = canonical_json_dumps(init_manifest)
                msha = hashlib.sha256(mjson.encode("utf-8")).hexdigest()
                conn.execute(
                    """
                    INSERT INTO bundle_manifest (
                        id, format_version, manifest_json, manifest_sha256,
                        bundle_sha256, sealed, created_at, updated_at
                    ) VALUES (1, ?, ?, ?, '', 0, ?, ?)
                    """,
                    (REPLAY_BUNDLE_FORMAT_VERSION, mjson, msha, now, now),
                )
            conn.commit()

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    if not self.read_only:
                        # Checkpoint WAL and switch back to DELETE journal so bundle is a clean single file
                        try:
                            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                            self._conn.execute("PRAGMA journal_mode=DELETE;")
                        except sqlite3.Error:
                            pass
                    self._conn.close()
                finally:
                    self._conn = None

    def _find_external_blob(self, digest: str) -> bytes | None:
        for base in self.shared_blob_dirs:
            for cand in (base / digest[:2] / digest, base / digest):
                if cand.is_file():
                    return cand.read_bytes()
        return None

    def read_blob_verified(self, expected_sha256: str) -> tuple[bytes, str]:
        """Read media blob bytes and verify SHA-256 matches `expected_sha256`."""
        with self._lock:
            conn = self._open_ro() if self.read_only else self._open_rw()
            row = conn.execute(
                "SELECT byte_len, mime_type, data FROM media_blobs WHERE sha256 = ?",
                (expected_sha256,),
            ).fetchone()
            if row is not None:
                data = bytes(row["data"])
                actual_sha = sha256_bytes(data)
                if actual_sha != expected_sha256 or len(data) != int(row["byte_len"]):
                    raise ReplayIntegrityError(
                        f"Corrupted media blob in bundle: expected sha256={expected_sha256} "
                        f"(len={row['byte_len']}), got sha256={actual_sha} (len={len(data)})."
                    )
                return data, str(row["mime_type"] or "")

        ext_data = self._find_external_blob(expected_sha256)
        if ext_data is not None:
            actual_sha = sha256_bytes(ext_data)
            if actual_sha != expected_sha256:
                raise ReplayIntegrityError(
                    f"Corrupted external shared blob: expected sha256={expected_sha256}, got {actual_sha}."
                )
            return ext_data, ""

        raise ReplayIntegrityError(f"Missing media blob for sha256={expected_sha256}.")

    def _input_snapshots_has_order_preserved_col(self, conn: sqlite3.Connection) -> bool:
        cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(input_snapshots)").fetchall()}
        return "order_preserved" in cols

    def _read_manifest_dict(self, conn: sqlite3.Connection) -> dict[str, Any]:
        mrow = conn.execute("SELECT manifest_json FROM bundle_manifest WHERE id = 1").fetchone()
        if mrow is None:
            raise ReplayIntegrityError("Replay bundle missing manifest row.")
        try:
            obj = json.loads(str(mrow["manifest_json"] or ""))
        except json.JSONDecodeError as exc:
            raise ReplayIntegrityError(f"Corrupt manifest_json in replay bundle: {exc}") from exc
        if not isinstance(obj, dict):
            raise ReplayIntegrityError("Corrupt manifest_json in replay bundle: expected JSON object.")
        return obj

    def bind_visual_run(self, contract):
        """Bind the v2 writer or check a frozen v4.2 protocol before the first request."""
        with self._lock:
            if self.visual_run is not None:
                if self.visual_run != contract:
                    raise ReplayIntegrityError("Visual recording contract changed")
                return
            if self.read_only:
                frozen = self.manifest.get("visual_run")
                if (not self.sealed or self.manifest.get("extra", {}).get("partial")
                        or (frozen is not None and frozen != contract)):
                    raise ReplayIntegrityError("Unsealed or incompatible visual replay")
                for key in ("config_digest", "prompt_digest", "models", "switches", "prep_params"):
                    if contract[key] != self.manifest.get(key):
                        raise ReplayIntegrityError(f"Visual replay mismatch: {key}")
            else:
                conn = self._open_rw()
                if conn.execute("SELECT sealed FROM bundle_manifest WHERE id=1").fetchone()[0]:
                    raise ReplayIntegrityError("Cannot append to a sealed visual bundle")
                with conn:
                    conn.execute("""CREATE TABLE IF NOT EXISTS visual_attempts(
                        record_id TEXT, attempt_id INTEGER, input_json TEXT, protocol_sha256 TEXT,
                        started_at TEXT, receipts_json TEXT DEFAULT '{}', semantic_json TEXT, finished_at TEXT,
                        PRIMARY KEY(record_id,attempt_id))""")
                    prior = conn.execute("SELECT protocol_sha256 FROM visual_attempts LIMIT 1").fetchone()
                    if prior and prior[0] != sha256_json(contract):
                        raise ReplayIntegrityError("Cannot mix visual recording protocols")
                    if not prior and conn.execute("SELECT 1 FROM record_commits LIMIT 1").fetchone():
                        raise ReplayIntegrityError("Cannot mix old and new recordings")
                    pending = self._read_manifest_dict(conn)
                    pending["visual_run"] = contract
                    conn.execute("UPDATE bundle_manifest SET manifest_json=?,manifest_sha256=? WHERE id=1",
                                 (canonical_json_dumps(pending), sha256_json(pending)))
            self.visual_run = contract
            self.visual_run_digest = sha256_json(contract)

    def _begin_visual_attempt(self, ctx):
        with self._lock, self._open_rw() as conn:
            attempt = conn.execute("SELECT COALESCE(MAX(attempt_id),0)+1 FROM visual_attempts WHERE record_id=?",
                                   (ctx.record_id,)).fetchone()[0]
            conn.execute("""INSERT INTO visual_attempts
                (record_id,attempt_id,input_json,protocol_sha256,started_at) VALUES(?,?,?,?,?)""",
                (ctx.record_id, attempt, preserve_order_json_dumps(ctx.input_record),
                 self.visual_run_digest, _utc_now_iso()))
            ctx.visual_attempt = attempt

    def save_visual_receipt(self, ctx, step, receipt):
        if ctx.visual_attempt is None:
            return
        with self._lock, self._open_rw() as conn:
            conn.execute("""UPDATE visual_attempts SET receipts_json=json_set(receipts_json,?,json(?))
                WHERE record_id=? AND attempt_id=?""",
                ("$." + step, canonical_json_dumps(receipt), ctx.record_id, ctx.visual_attempt))

    @staticmethod
    def _save_blobs(conn, ctx, now):
        for blob in ctx._staged_blobs.values():
            if sha256_bytes(blob.data) != blob.sha256:
                raise ReplayIntegrityError("Staged blob SHA-256 mismatch")
            conn.execute("""INSERT OR IGNORE INTO media_blobs
                (sha256, byte_len, mime_type, data, created_at) VALUES(?,?,?,?,?)""",
                (blob.sha256, len(blob.data), blob.mime_type, sqlite3.Binary(blob.data), now))

    def save_visual_event(self, ctx, event):
        # A process kill between steps must leave an unselected prefix and its media.
        now = _utc_now_iso()
        with self._lock, self._open_rw() as conn:
            if event.event_kind == "image":
                self._save_blobs(conn, ctx, now)
            conn.execute("""INSERT INTO record_events
                (record_id,attempt_id,event_seq,event_kind,logical_call,attempt_seq,payload_json,created_at)
                VALUES(?,?,?,?,?,?,?,?)""",
                (ctx.record_id, ctx.visual_attempt, event.event_seq, event.event_kind, event.logical_call,
                 event.attempt_seq, canonical_json_dumps(event.payload), now))

    @staticmethod
    def _visual_history_digest(conn):
        history = hashlib.sha256()
        for table in ("visual_attempts", "record_events"):
            for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid"):
                history.update(canonical_json_dumps(list(row)).encode())
        return history.hexdigest()

    def check_visual_input(self, rid, actual):
        with self._lock:
            row = self._open_ro().execute("SELECT record_json FROM input_snapshots WHERE record_id=?", (rid,)).fetchone()
        if not row:
            raise ReplayIntegrityError("Missing visual input")

        def canonical(record):
            # Source field order is semantic. Cache reference object order is not.
            return (record.get("id"), record.get("datasetName"), record.get("ruleId") or None,
                    preserve_order_json_dumps(record.get("payload")), record.get("text") or "",
                    record.get("images") or [], record.get("effectiveImages"), record.get("cacheRefs") or [],
                    _normalize_expected_image_sha256_map(record.get("expectedImageSha256ByIndex")))
        original = json.loads(row[0])
        if original.get("effectiveBinding") and original["effectiveBinding"] != actual.get("effectiveBinding"):
            raise ReplayInputConflictError(f"Visual binding mismatch for {rid}")
        if canonical(original) != canonical(actual):
            raise ReplayInputConflictError(f"Visual input mismatch for {rid}")

    def _compute_bundle_digest(
        self,
        conn: sqlite3.Connection,
        manifest_sha256: str,
        *,
        digest_version: int = 1,
    ) -> str:
        commits = conn.execute(
            """
            SELECT record_id, attempt_id, event_count, image_event_count, llm_event_count, result_digest
            FROM record_commits
            ORDER BY record_id ASC
            """
        ).fetchall()
        events_digest_rows: list[dict[str, Any]] = []
        for c in commits:
            evs = conn.execute(
                """
                SELECT event_seq, event_kind, logical_call, attempt_seq, payload_json
                FROM record_events
                WHERE record_id = ? AND attempt_id = ?
                ORDER BY event_seq ASC
                """,
                (c["record_id"], int(c["attempt_id"])),
            ).fetchall()
            ev_hash = sha256_json(
                [
                    [int(e["event_seq"]), str(e["event_kind"]), str(e["logical_call"]), int(e["attempt_seq"]), str(e["payload_json"])]
                    for e in evs
                ]
            )
            events_digest_rows.append(
                {
                    "record_id": str(c["record_id"]),
                    "attempt_id": int(c["attempt_id"]),
                    "event_count": int(c["event_count"]),
                    "image_event_count": int(c["image_event_count"]),
                    "llm_event_count": int(c["llm_event_count"]),
                    "result_digest": str(c["result_digest"]),
                    "events_sha256": ev_hash,
                }
            )
        blob_shas = [
            str(r["sha256"])
            for r in conn.execute("SELECT sha256 FROM media_blobs ORDER BY sha256 ASC").fetchall()
        ]
        digest_payload: dict[str, Any] = {
            "format_version": REPLAY_BUNDLE_FORMAT_VERSION,
            "manifest_sha256": manifest_sha256,
            "commits": events_digest_rows,
            "blobs": blob_shas,
        }
        if digest_version >= 2:
            has_op = self._input_snapshots_has_order_preserved_col(conn)
            if has_op:
                snap_rows = [
                    [str(r["record_id"]), str(r["record_sha256"]), int(r["order_preserved"] or 0)]
                    for r in conn.execute(
                        "SELECT record_id, record_sha256, order_preserved FROM input_snapshots ORDER BY record_id ASC"
                    ).fetchall()
                ]
            else:
                snap_rows = [
                    [str(r["record_id"]), str(r["record_sha256"]), 0]
                    for r in conn.execute(
                        "SELECT record_id, record_sha256 FROM input_snapshots ORDER BY record_id ASC"
                    ).fetchall()
                ]
            digest_payload["input_snapshots"] = snap_rows
        return sha256_json(digest_payload)

    def verify_integrity(self) -> dict[str, Any]:
        """Verify format version, manifest SHA-256, committed record event sequences, blobs, and bundle seal."""
        with self._lock:
            conn = self._open_ro() if self.read_only else self._open_rw()
            try:
                mrow = conn.execute("SELECT * FROM bundle_manifest WHERE id = 1").fetchone()
            except sqlite3.Error as exc:
                raise ReplayIntegrityError(f"Invalid replay bundle SQLite schema: {exc}") from exc
            if mrow is None:
                raise ReplayIntegrityError("Replay bundle missing manifest row.")
            fver = str(mrow["format_version"] or "")
            if fver != REPLAY_BUNDLE_FORMAT_VERSION:
                raise ReplayIntegrityError(
                    f"Unsupported replay bundle format_version={fver!r}; expected {REPLAY_BUNDLE_FORMAT_VERSION!r}."
                )
            mjson = str(mrow["manifest_json"] or "")
            declared_msha = str(mrow["manifest_sha256"] or "")
            actual_msha = hashlib.sha256(mjson.encode("utf-8")).hexdigest()
            if actual_msha != declared_msha:
                raise ReplayIntegrityError(
                    f"Replay bundle manifest SHA-256 mismatch: declared={declared_msha}, actual={actual_msha}."
                )
            try:
                manifest = json.loads(mjson)
            except json.JSONDecodeError as exc:
                raise ReplayIntegrityError(f"Corrupt manifest_json in replay bundle: {exc}") from exc
            self.manifest = manifest
            visual = "visualCompletion" in (manifest.get("switches") or {}) or "visual_run" in manifest

            commits = conn.execute("SELECT * FROM record_commits ORDER BY record_id ASC")
            committed_ids: set[str] = set()
            referenced_blobs: set[str] = set()

            for c in commits:
                rid = str(c["record_id"])
                aid = int(c["attempt_id"])
                if str(c["status"]) != "committed":
                    raise ReplayIntegrityError(f"Record '{rid}' is not committed (status={c['status']!r}).")
                if visual and sha256_bytes(c["semantic_result_json"].encode()) != c["result_digest"]:
                    raise ReplayIntegrityError(f"Semantic result digest mismatch for {rid}")
                committed_ids.add(rid)
                ev_rows = conn.execute(
                    """
                    SELECT event_seq, event_kind, logical_call, attempt_seq, payload_json
                    FROM record_events
                    WHERE record_id = ? AND attempt_id = ?
                    ORDER BY event_seq ASC
                    """,
                    (rid, aid),
                ).fetchall()
                exp_cnt = int(c["event_count"])
                if len(ev_rows) != exp_cnt:
                    raise ReplayIntegrityError(
                        f"Event count mismatch for record '{rid}': committed={exp_cnt}, actual={len(ev_rows)}."
                    )
                img_cnt = 0
                llm_cnt = 0
                for idx, er in enumerate(ev_rows):
                    if int(er["event_seq"]) != idx:
                        raise ReplayIntegrityError(
                            f"Non-contiguous event_seq for record '{rid}': expected {idx}, got {er['event_seq']}."
                        )
                    kind = str(er["event_kind"])
                    try:
                        payload = json.loads(str(er["payload_json"]))
                    except json.JSONDecodeError as exc:
                        raise ReplayIntegrityError(f"Corrupt event payload for '{rid}' seq={idx}: {exc}") from exc
                    if kind == "image":
                        img_cnt += 1
                        for bkey in ("raw_sha256", "processed_sha256"):
                            bsha = payload.get(bkey)
                            if bsha:
                                referenced_blobs.add(str(bsha))
                    elif kind == "llm":
                        llm_cnt += 1
                    else:
                        raise ReplayIntegrityError(f"Unknown event_kind={kind!r} in record '{rid}'.")
                if img_cnt != int(c["image_event_count"]) or llm_cnt != int(c["llm_event_count"]):
                    raise ReplayIntegrityError(
                        f"Event kind count mismatch for record '{rid}': "
                        f"image {img_cnt}!={c['image_event_count']} or llm {llm_cnt}!={c['llm_event_count']}."
                    )

            # Verify every referenced blob exists and matches SHA-256!
            for bsha in sorted(referenced_blobs):
                self.read_blob_verified(bsha)

            # Verify all media_blobs rows stored in DB aren't corrupted
            for brow in conn.execute("SELECT sha256, byte_len, data FROM media_blobs"):
                bdata = bytes(brow["data"])
                b_actual = sha256_bytes(bdata)
                if b_actual != str(brow["sha256"]) or len(bdata) != int(brow["byte_len"]):
                    raise ReplayIntegrityError(
                        f"Corrupted media_blobs row: key={brow['sha256']}, actual={b_actual}."
                    )

            # Verify all input_snapshots rows match stored record_sha256 on exact stored UTF-8 bytes
            for srow in conn.execute("SELECT record_id, record_json, record_sha256 FROM input_snapshots").fetchall():
                raw_json = str(srow["record_json"])
                actual_rsha = sha256_bytes(raw_json.encode("utf-8"))
                if actual_rsha != str(srow["record_sha256"]):
                    raise ReplayIntegrityError(
                        f"Corrupted input_snapshot for record '{srow['record_id']}': "
                        f"declared={srow['record_sha256']}, actual={actual_rsha}."
                    )

            # Verify expected_record_ids if sealed
            sealed = bool(mrow["sealed"])
            self.sealed = sealed
            if visual:
                expected = manifest.get("expected_record_ids") or []
                inputs = {row[0] for row in conn.execute("SELECT record_id FROM input_snapshots")}
                if (not sealed or len(expected) != len(set(expected)) or set(expected) != committed_ids
                        or inputs != committed_ids or manifest.get("expected_record_count") != len(expected)):
                    raise ReplayIntegrityError("Visual replay requires a complete sealed input and commit set")
                if "visual_run" in manifest:
                    if self._visual_history_digest(conn) != manifest.get("visual_history_sha256"):
                        raise ReplayIntegrityError("Visual attempt history mismatch")
                elif conn.execute("""SELECT 1 FROM record_events e LEFT JOIN record_commits c
                        USING(record_id,attempt_id) WHERE c.record_id IS NULL LIMIT 1""").fetchone():
                    raise ReplayIntegrityError("Unsealed extra attempts in legacy visual recording")
            if sealed:
                exp_ids = [str(x) for x in (manifest.get("expected_record_ids") or [])]
                missing_commits = [rid for rid in exp_ids if rid not in committed_ids]
                if missing_commits:
                    raise ReplayIntegrityError(
                        f"Sealed replay bundle missing committed records: {missing_commits[:10]}."
                    )
                digest_version = int(manifest.get("bundle_digest_version") or 1)
                declared_bsha = str(mrow["bundle_sha256"] or "")
                actual_bsha = self._compute_bundle_digest(conn, declared_msha, digest_version=digest_version)
                if actual_bsha != declared_bsha:
                    raise ReplayIntegrityError(
                        f"Replay bundle overall SHA-256 mismatch: declared={declared_bsha}, actual={actual_bsha}."
                    )

            return {
                "format_version": fver,
                "sealed": sealed,
                "manifest_sha256": declared_msha,
                "bundle_sha256": str(mrow["bundle_sha256"] or ""),
                "committed_records": len(committed_ids),
                "verified_blobs": len(referenced_blobs),
                "input_snapshot_order_preserved": bool(manifest.get("input_snapshot_order_preserved") is True),
            }

    def load_frozen_input_records(self, *, record_ids: list[str] | None = None) -> list[dict[str, Any]]:
        """Load frozen input records stored inside the bundle (strictly offline, zero DB/SSH)."""
        with self._lock:
            conn = self._open_ro() if self.read_only else self._open_rw()
            manifest = self._read_manifest_dict(conn)
            has_op = self._input_snapshots_has_order_preserved_col(conn)
            if manifest.get("input_snapshot_order_preserved") is not True or not has_op:
                raise ReplayIntegrityError(OLD_BUNDLE_UNORDERED_SNAPSHOT_ERROR)
            rows = conn.execute(
                "SELECT record_id, dataset_name, record_json, record_sha256, order_preserved "
                "FROM input_snapshots ORDER BY rowid ASC"
            ).fetchall()
        by_id: dict[str, dict[str, Any]] = {}
        ordered: list[dict[str, Any]] = []
        for r in rows:
            raw_json = str(r["record_json"])
            if sha256_bytes(raw_json.encode("utf-8")) != str(r["record_sha256"]):
                raise ReplayIntegrityError(f"Corrupted input_snapshot for record '{r['record_id']}'.")
            if int(r["order_preserved"] or 0) != 1:
                raise ReplayIntegrityError(OLD_BUNDLE_UNORDERED_SNAPSHOT_ERROR)
            obj = json.loads(raw_json)
            if isinstance(obj, dict) and isinstance(obj.get("expectedImageSha256ByIndex"), dict):
                obj["expectedImageSha256ByIndex"] = _normalize_expected_image_sha256_map(
                    obj["expectedImageSha256ByIndex"]
                )
            by_id[str(r["record_id"])] = obj
            ordered.append(obj)
        if record_ids is not None:
            seen_req: set[str] = set()
            for rid in record_ids:
                if rid in seen_req:
                    raise ValueError(f"Duplicate record id '{rid}' in requested record_ids.")
                seen_req.add(rid)
            missing = [rid for rid in record_ids if rid not in by_id]
            if missing:
                raise ReplayIntegrityError(f"Frozen input_snapshots missing records: {missing[:10]}.")
            return [by_id[rid] for rid in record_ids]
        exp_ids = manifest.get("expected_record_ids") or []
        if exp_ids:
            missing = [str(rid) for rid in exp_ids if str(rid) not in by_id]
            if missing:
                raise ReplayIntegrityError(f"Frozen input_snapshots missing manifest records: {missing[:10]}.")
            return [by_id[str(rid)] for rid in exp_ids]
        return ordered

    def get_recorded_semantic_result(self, record_id: str) -> dict[str, Any] | None:
        with self._lock:
            conn = self._open_ro() if self.read_only else self._open_rw()
            row = conn.execute(
                "SELECT semantic_result_json, result_digest FROM record_commits WHERE record_id = ?",
                (record_id,),
            ).fetchone()
            if row is None:
                return None
            return {
                "semantic_result": json.loads(str(row["semantic_result_json"] or "{}")),
                "result_digest": str(row["result_digest"] or ""),
            }

    def get_committed_record_events(self, record_id: str) -> list[RecordedEvent]:
        with self._lock:
            conn = self._open_ro() if self.read_only else self._open_rw()
            crow = conn.execute(
                "SELECT attempt_id, status, event_count FROM record_commits WHERE record_id = ?",
                (record_id,),
            ).fetchone()
            if crow is None or str(crow["status"]) != "committed":
                raise ReplayIntegrityError(
                    f"Record '{record_id}' has no committed recording in replay bundle '{self.db_path}'."
                )
            aid = int(crow["attempt_id"])
            rows = conn.execute(
                """
                SELECT event_seq, event_kind, logical_call, attempt_seq, payload_json
                FROM record_events
                WHERE record_id = ? AND attempt_id = ?
                ORDER BY event_seq ASC
                """,
                (record_id, aid),
            ).fetchall()
            if len(rows) != int(crow["event_count"]):
                raise ReplayIntegrityError(
                    f"Record '{record_id}' committed event_count={crow['event_count']} != stored {len(rows)}."
                )
            out: list[RecordedEvent] = []
            for idx, r in enumerate(rows):
                if int(r["event_seq"]) != idx:
                    raise ReplayIntegrityError(
                        f"Record '{record_id}' non-contiguous event_seq: expected {idx}, got {r['event_seq']}."
                    )
                out.append(
                    RecordedEvent(
                        event_seq=idx,
                        event_kind=str(r["event_kind"]),  # type: ignore[arg-type]
                        logical_call=str(r["logical_call"]),
                        attempt_seq=int(r["attempt_seq"]),
                        payload=json.loads(str(r["payload_json"])),
                    )
                )
            return out

    def commit_record(
        self,
        ctx: RecordReplayContext,
        *,
        semantic_result: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Persist media blobs and events FIRST, then atomically commit the record completion marker."""
        if self.read_only:
            raise ReplayIntegrityError("Cannot commit record into a read-only replay bundle.")
        if ctx.committed:
            return {"record_id": ctx.record_id, "already_committed": True}

        now = _utc_now_iso()
        sem_obj = semantic_result if semantic_result is not None else {}
        sem_json = canonical_json_dumps(sem_obj)
        res_digest = hashlib.sha256(sem_json.encode("utf-8")).hexdigest()

        with self._lock:
            conn = self._open_rw()
            conn.execute("BEGIN IMMEDIATE")
            try:
                # 1. Persist all staged media blobs FIRST (SHA-256 deduplicated)
                if ctx.visual_attempt is None:
                    self._save_blobs(conn, ctx, now)

                # 2. Persist frozen input snapshot preserving exact original field order
                if ctx.input_record is not None:
                    snapshot_obj = dict(ctx.input_record)
                    if ctx.expected_image_sha256_by_index and "expectedImageSha256ByIndex" not in snapshot_obj:
                        snapshot_obj["expectedImageSha256ByIndex"] = {
                            str(k): v for k, v in ctx.expected_image_sha256_by_index.items()
                        }
                    rec_json = preserve_order_json_dumps(snapshot_obj)
                    rec_sha = sha256_bytes(rec_json.encode("utf-8"))
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO input_snapshots (
                            record_id, dataset_name, record_json, record_sha256, order_preserved, created_at
                        ) VALUES (?, ?, ?, ?, 1, ?)
                        """,
                        (ctx.record_id, ctx.dataset_name, rec_json, rec_sha, now),
                    )

                # 3. Allocate a new attempt_id (clean retry isolation) and write all staged events
                prev = conn.execute(
                    "SELECT MAX(attempt_id) AS max_aid FROM record_events WHERE record_id = ?",
                    (ctx.record_id,),
                ).fetchone()
                prev_commit = conn.execute(
                    "SELECT attempt_id FROM record_commits WHERE record_id = ?",
                    (ctx.record_id,),
                ).fetchone()
                max_prev = max(
                    int(prev["max_aid"]) if (prev is not None and prev["max_aid"] is not None) else 0,
                    int(prev_commit["attempt_id"]) if prev_commit is not None else 0,
                )
                attempt_id = ctx.visual_attempt or max_prev + 1

                img_cnt = 0
                llm_cnt = 0
                for seq, ev in enumerate(ctx._staged_events):
                    if ev.event_kind == "image":
                        img_cnt += 1
                    elif ev.event_kind == "llm":
                        llm_cnt += 1
                    if ctx.visual_attempt is not None:
                        continue
                    conn.execute(
                        """
                        INSERT INTO record_events (
                            record_id, attempt_id, event_seq, event_kind, logical_call,
                            attempt_seq, payload_json, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            ctx.record_id,
                            attempt_id,
                            seq,
                            ev.event_kind,
                            ev.logical_call,
                            ev.attempt_seq,
                            canonical_json_dumps(ev.payload),
                            now,
                        ),
                    )

                if ctx.visual_attempt is not None:
                    conn.execute("""UPDATE visual_attempts SET semantic_json=?,finished_at=?
                        WHERE record_id=? AND attempt_id=?""", (sem_json, now, ctx.record_id, attempt_id))

                # 4. Atomically commit completion marker LAST
                conn.execute(
                    """
                    INSERT OR REPLACE INTO record_commits (
                        record_id, attempt_id, status, event_count, image_event_count,
                        llm_event_count, semantic_result_json, result_digest, committed_at
                    ) VALUES (?, ?, 'committed', ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ctx.record_id,
                        attempt_id,
                        len(ctx._staged_events),
                        img_cnt,
                        llm_cnt,
                        sem_json,
                        res_digest,
                        now,
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

        ctx.committed = True
        return {
            "record_id": ctx.record_id,
            "attempt_id": attempt_id,
            "event_count": len(ctx._staged_events),
            "image_event_count": img_cnt,
            "llm_event_count": llm_cnt,
            "result_digest": res_digest,
        }

    def seal_manifest(
        self,
        *,
        expected_record_ids: list[str],
        config_digest: str = "",
        prompt_digest: str = "",
        models: dict[str, Any] | None = None,
        switches: dict[str, Any] | None = None,
        prep_params: dict[str, Any] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Verify all expected records are committed and atomically seal the bundle manifest."""
        if self.read_only:
            raise ReplayIntegrityError("Cannot seal a read-only replay bundle.")
        now = _utc_now_iso()
        exp_list = [str(x) for x in expected_record_ids]
        if self.visual_run and self.sealed:
            raise ReplayIntegrityError("Cannot reseal an existing visual bundle")
        if self.visual_run and len(exp_list) != len(set(exp_list)):
            raise ReplayIntegrityError("Duplicate visual record IDs")
        exp_list = list(dict.fromkeys(exp_list))
        with self._lock:
            conn = self._open_rw()
            committed_set = {
                str(r["record_id"])
                for r in conn.execute("SELECT record_id FROM record_commits WHERE status = 'committed'").fetchall()
            }
            missing = [rid for rid in exp_list if rid not in committed_set]
            if missing:
                raise ReplayIntegrityError(
                    f"Cannot seal replay bundle: missing committed records {missing[:10]}."
                )

            has_op = self._input_snapshots_has_order_preserved_col(conn)
            if has_op:
                non_preserved = conn.execute(
                    "SELECT record_id FROM input_snapshots WHERE order_preserved != 1 LIMIT 1"
                ).fetchone()
                all_order_preserved = non_preserved is None
            else:
                any_snap = conn.execute("SELECT 1 FROM input_snapshots LIMIT 1").fetchone()
                all_order_preserved = any_snap is None

            manifest_obj: dict[str, Any] = {
                "format_version": REPLAY_BUNDLE_FORMAT_VERSION,
                "expected_record_ids": exp_list,
                "expected_record_count": len(exp_list),
                "config_digest": str(config_digest),
                "prompt_digest": str(prompt_digest),
                "models": models or {},
                "switches": switches or {},
                "prep_params": prep_params or {},
                "input_snapshot_order_preserved": bool(all_order_preserved),
                "bundle_digest_version": 2,
                "sealed_at": now,
            }
            if self.visual_run:
                if set(exp_list) != committed_set:
                    raise ReplayIntegrityError("Unexpected visual records")
                for key in ("config_digest", "prompt_digest", "models", "switches", "prep_params"):
                    if manifest_obj[key] and manifest_obj[key] != self.visual_run[key]:
                        raise ReplayIntegrityError(f"Inconsistent visual manifest: {key}")
                    manifest_obj[key] = self.visual_run[key]
                manifest_obj["visual_run"] = self.visual_run
                manifest_obj["visual_history_sha256"] = self._visual_history_digest(conn)
            if extra:
                manifest_obj["extra"] = extra

            mjson = canonical_json_dumps(manifest_obj)
            msha = hashlib.sha256(mjson.encode("utf-8")).hexdigest()
            bsha = self._compute_bundle_digest(conn, msha, digest_version=2)

            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    UPDATE bundle_manifest
                    SET format_version = ?, manifest_json = ?, manifest_sha256 = ?,
                        bundle_sha256 = ?, sealed = 1, updated_at = ?
                    WHERE id = 1
                    """,
                    (REPLAY_BUNDLE_FORMAT_VERSION, mjson, msha, bsha, now),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

            # Switch journal mode cleanly so the sealed file is immediately read-only safe
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                conn.execute("PRAGMA journal_mode=DELETE;")
            except sqlite3.Error:
                pass

            self.manifest = manifest_obj
            self.sealed = True
            return {
                "format_version": REPLAY_BUNDLE_FORMAT_VERSION,
                "manifest_sha256": msha,
                "bundle_sha256": bsha,
                "expected_record_count": len(exp_list),
            }

    @contextmanager
    def record_scope(
        self,
        record_id: str,
        *,
        input_record: dict[str, Any] | None = None,
        dataset_name: str = "",
        expected_image_sha256_by_index: dict[int, str] | None = None,
        auto_commit: bool = True,
        commit_on_transport_error: bool = True,
    ) -> Iterator[RecordReplayContext]:
        """Bind an isolated per-record replay/record context via ContextVar."""
        rid = str(record_id or "").strip()
        if not rid:
            raise ReplayIntegrityError("Replay record_scope requires a non-empty record_id.")

        exp_img_shas = _normalize_expected_image_sha256_map(expected_image_sha256_by_index)
        if self.mode == "replay":
            events = self.get_committed_record_events(rid)
            ctx = RecordReplayContext(
                bundle=self,
                record_id=rid,
                mode="replay",
                expected_image_sha256_by_index=exp_img_shas,
                _replay_events=events,
                _replay_cursor=0,
            )
        else:
            ctx = RecordReplayContext(
                bundle=self,
                record_id=rid,
                mode="record",
                input_record=input_record,
                dataset_name=dataset_name,
                expected_image_sha256_by_index=exp_img_shas,
            )

        if self.visual_run:
            if self.read_only:
                self.check_visual_input(rid, input_record)
            elif self.sealed:
                raise ReplayIntegrityError("Cannot append to a sealed visual bundle")
            else:
                self._begin_visual_attempt(ctx)
        token = _ACTIVE_REPLAY_CONTEXT.set(ctx)
        try:
            yield ctx
        except BaseException as exc:
            if self.mode == "record" and auto_commit and not ctx.committed:
                # Commit cleanly on recorded upstream model transport errors (e.g. timeout),
                # never commit on ReplayError or unexpected interruptions.
                err_type = getattr(exc, "error_type", "")
                if commit_on_transport_error and not isinstance(exc, ReplayError) and err_type in (
                    "timeout",
                    "transport_error",
                    "http_error",
                    "json_parse_error",
                    "schema_error",
                    "truncation",
                ):
                    self.commit_record(ctx, semantic_result={"status": "failed", "errorType": err_type})
            elif self.mode == "replay" and not isinstance(exc, ReplayError):
                # Even if a recorded transport error propagated, verify all recorded events were consumed!
                err_type = getattr(exc, "error_type", "")
                if err_type in ("timeout", "transport_error", "http_error", "json_parse_error", "schema_error", "truncation"):
                    ctx.assert_all_consumed()
            raise
        else:
            if self.mode == "replay":
                ctx.assert_all_consumed()
            elif self.mode == "record" and auto_commit and not ctx.committed:
                self.commit_record(ctx)
        finally:
            _ACTIVE_REPLAY_CONTEXT.reset(token)
