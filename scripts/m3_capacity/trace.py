"""Side-band observers for the unmodified service, request bodies and v2 format."""

import asyncio
import json
import resource
import threading
import time
from contextlib import ExitStack, asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import asdict
from pathlib import Path
from types import MappingProxyType
from unittest.mock import patch

import httpx

from product_intel import v4_attempts, v4_scheduler
from product_intel.model_client import ModelClient

from .source import save

item = ContextVar("m3_record", default=MappingProxyType({}))
quota = ContextVar("m3_quota", default=MappingProxyType({}))


def size(path):
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


class Trace:
    def __init__(self, folder):
        self.folder = folder
        self.path = folder / "events.jsonl"
        self.lock = threading.Lock()
        self.attempts = {}
        self.archived = set()
        self.part = 1
        if self.path.exists():
            # Recover a torn trailing write without discarding any complete lines.
            with self.path.open("rb+") as f:
                for line in iter(f.readline, b""):
                    if not line.endswith(b"\n"):
                        f.truncate(f.tell() - len(line))
                        break
                    e = json.loads(line)
                    self.part = e["part"] + 1
                    if e["event"] == "start":
                        self.attempts[e["id"]] = e["attempt"]
                    if e["event"] == "archive":
                        self.archived.add(e["ref"])
        self.file = self.path.open("a", buffering=1)

    def __call__(self, event, **fields):
        with self.lock:
            row = dict(event=event, part=self.part, t=time.time(), m=time.monotonic(), **item.get())
            row.update(fields)
            self.file.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")

    @contextmanager
    def attempt(self, rid, **fields):
        attempt = self.attempts.get(rid, 0) + 1
        self.attempts[rid] = attempt
        token = item.set(dict(id=rid, attempt=attempt))
        self("start", **fields)
        try:
            yield
        except BaseException as exc:
            self("abort", error=type(exc).__name__)
            raise
        finally:
            item.reset(token)

    def disk(self, store):
        path = store.db_path
        return dict(
            db=size(path),
            wal=size(Path(str(path) + "-wal")),
            rss_kb=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        )

    async def sending(self, request):
        post = request.method == "POST"
        if post:
            payload = json.loads(request.content)
            role = "9B" if "9B" in payload["model"] else "4B"
            kind = "V" if item.get().get("probe") else ("T" if role == "9B" else "R")
            if kind == "R":
                kind = "R_image" if item.get().get("pixels") else "R_text"
        else:
            kind = "health" if request.url.path.endswith("/models") else "download"
            role = kind
            payload = {}
        start = time.monotonic()
        fields = dict(
            role=role,
            kind=kind,
            model=payload.get("model"),
            send=start,
            pixels=item.get().get("pixels", 0) if post else 0,
            limit=payload.get("max_tokens", payload.get("max_completion_tokens")),
        )
        if kind != "health":
            fields.update(quota.get())
        request.extensions["m3_timing"] = fields
        self("send", **fields)

    async def headers(self, response):
        meta = response.request.extensions["m3_timing"]
        first = time.monotonic()
        data = await response.aread()
        usage = {}
        if response.request.method == "POST":
            try:
                usage = response.json().get("usage") or {}
            except (ValueError, AttributeError):
                pass
        self(
            "response",
            **meta,
            headers=first,
            end=time.monotonic(),
            http=response.status_code,
            input_tokens=usage.get("prompt_tokens"),
            output_tokens=usage.get("completion_tokens"),
            usage=usage,
            bytes=len(data),
        )

    def client(self, settings, bundle):
        client = ModelClient(settings, replay_bundle=bundle, pool_transport=True)
        factory = client._make_async_client

        def observed(timeout):
            c = factory(timeout)
            c.event_hooks = self.hooks()
            return c

        client._make_async_client = observed
        return client

    def hooks(self):
        return dict(request=[self.sending], response=[self.headers])

    def observe_bundle(self, bundle):
        commit = bundle.commit_record
        scope = bundle.record_scope

        @contextmanager
        def recording(*args, **kwargs):
            with scope(*args, **kwargs) as ctx:
                try:
                    yield ctx
                except BaseException:
                    # A pause after the image arrived but before a complete M1 result
                    # must retain bytes without making this an accepted v2 attempt.
                    if not ctx.committed and ctx._staged_events:
                        folder = self.folder / "unfinished"
                        folder.mkdir(exist_ok=True)
                        for key, blob in ctx._staged_blobs.items():
                            (folder / key).write_bytes(blob.data)
                        name = f"{self.part}-{time.monotonic_ns()}.json"
                        save(folder / name, dict(**item.get(), events=[asdict(ev) for ev in ctx._staged_events]))
                        self("unfinished", path=name)
                    raise

        def timed(ctx, **kwargs):
            for e in ctx._staged_events:
                if e.event_kind == "image":
                    self(
                        "image",
                        seq=e.event_seq,
                        **{k: v for k, v in e.payload.items() if k not in ("source_ref", "error_message")},
                    )
            start = time.monotonic()
            result = commit(ctx, **kwargs)
            self("recorded", elapsed=time.monotonic() - start, **result)
            return result

        bundle.commit_record = timed
        bundle.record_scope = recording


class Slot(asyncio.Semaphore):
    def __init__(self, value, role, log):
        super().__init__(value)
        self.role, self.log = role, log

    async def __aenter__(self):
        start = time.monotonic()
        self.log("queue", role=self.role, queued=start)
        await self.acquire()
        end = time.monotonic()
        quota.set(dict(queued=start, acquired=end, wait=end - start))
        self.log("acquire", role=self.role, **quota.get())


class WriterLock:
    def __init__(self, lock, log):
        self.lock, self.log = lock, log

    def __enter__(self):
        start = time.monotonic()
        self.lock.acquire()
        self.log("writer", wait=time.monotonic() - start)
        return self

    def __exit__(self, *args):
        self.lock.release()


@contextmanager
def observe(svc, bundle, log, concurrency, on_commit):
    pool = svc.v4.pool
    settings = svc.store.get_settings(include_secrets=True)
    pool.model = log.client(settings, bundle)
    pool.images = httpx.AsyncClient(event_hooks=log.hooks(), follow_redirects=True, trust_env=False)
    pool.primary = Slot(concurrency, "9B", log)
    pool.secondary = Slot(concurrency, "4B", log)
    pool.image_slots = Slot(16, "image", log)
    extract = pool.extract
    commit = v4_scheduler.finalize_and_persist_v4_chunk
    register, finish = v4_attempts.register, v4_attempts.finish
    take = pool.blocks.take

    @asynccontextmanager
    async def take_block(incremental):
        start = time.monotonic()
        async with take(incremental):
            log(
                "block_wait",
                incremental=incremental,
                wait=time.monotonic() - start,
                active=pool.blocks.active,
                peak=pool.blocks.peak,
            )
            yield

    def registered(*args, **kwargs):
        start = time.monotonic()
        receipt = register(*args, **kwargs)
        log(
            "register",
            elapsed=time.monotonic() - start,
            receipt=receipt,
            role=kwargs["role"],
            digest=kwargs["request_digest"],
        )
        return receipt

    def finished(*args, **kwargs):
        start = time.monotonic()
        result = finish(*args, **kwargs)
        log("receipt", elapsed=time.monotonic() - start, receipt=args[2], redo=result.get("redoOf"), **kwargs)
        return result

    async def traced(profile, raw, *args, **kwargs):
        run = kwargs["run"]
        with log.attempt(raw["id"], job=run.job_id, block=run.block, dataset=raw["datasetName"]):
            entry = await extract(profile, raw, *args, **kwargs)
            result = entry["result"]
            branch = profile.branches_by_category.get(result["category"])
            slots = list(branch.effective_attrs_by_code) if branch else []
            attrs = result.get("attributes", {})
            log(
                "complete",
                status=result["status"],
                error=result.get("errorType"),
                category=result["category"],
                calls=result["calls"],
                slots=slots,
                absent=[s for s in slots if s not in attrs],
                missing=[
                    s
                    for s, v in attrs.items()
                    if v == "MISSING" or (isinstance(v, dict) and v.get("status") == "missing")
                ],
            )
            return entry

    def committed(**kwargs):
        result, stats = commit(**kwargs)
        cp = kwargs["checkpoint"]
        run = cp.run
        log(
            "commit",
            job=run.job_id,
            root=run.params["rootJobId"],
            kind=run.params["kind"],
            high=run.params.get("high"),
            dataset=run.params["scope"]["datasetName"],
            block=run.block,
            ids=[p.rid for p in cp.positions],
            stats=stats,
            **log.disk(svc.store),
        )
        return result, stats

    from product_intel import v4_dispatch

    acquire = v4_dispatch.acquire_and_prepare_image

    async def prepared(*args, **kwargs):
        start = time.monotonic()
        result = await acquire(*args, **kwargs)
        if result.prepared:
            item.set(dict(item.get(), pixels=result.prepared.pixelArea))
        log("prepared", elapsed=time.monotonic() - start, status=result.status)
        return result

    with ExitStack() as stack:
        for obj, attr, method in [
            (v4_dispatch, "acquire_and_prepare_image", prepared),
            (v4_attempts, "register", registered),
            (v4_attempts, "finish", finished),
            (v4_scheduler, "finalize_and_persist_v4_chunk", committed),
            (svc.store, "_lock", WriterLock(svc.store._lock, log)),
            (pool.blocks, "take", take_block),
            (pool, "extract", traced),
            (svc.v4, "_commit", on_commit),
        ]:
            stack.enter_context(patch.object(obj, attr, method))
        yield
