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
from product_intel.replay_bundle import current_logical_call

from .source import save

item = ContextVar("m3_record", default=MappingProxyType({}))
quota = ContextVar("m3_quota", default=MappingProxyType({}))
active_call = ContextVar("m4_active_call", default=MappingProxyType({}))
_slot_frames = ContextVar("m4_slot_frames", default=())


def size(path):
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


def _payload_has_image(payload):
    for msg in payload.get("messages") or ():
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    return True
    return False


def _visual_tokens_from_usage(usage):
    if not isinstance(usage, dict):
        return None
    details = usage.get("prompt_tokens_details")
    if isinstance(details, dict):
        for key in ("image_tokens", "visual_tokens", "vision_tokens"):
            if isinstance(details.get(key), int):
                return details[key]
    for key in ("image_tokens", "visual_tokens", "vision_tokens"):
        if isinstance(usage.get(key), int):
            return usage[key]
    return None


def _compact_visual_trace(visual):
    if not isinstance(visual, dict):
        return None
    image = visual.get("image") if isinstance(visual.get("image"), dict) else {}
    slots_out = {}
    for code, slot in (visual.get("slots") or {}).items():
        if not isinstance(slot, dict):
            continue
        slots_out[code] = dict(
            part=slot.get("part"),
            eligible=bool(slot.get("eligible")),
            reason=slot.get("reason"),
            accepted=slot.get("accepted"),
            visual_reason=slot.get("visualReason"),
            candidate=slot.get("candidate"),
            concept_id=slot.get("conceptId"),
        )
    return dict(
        version=visual.get("version"),
        stage=visual.get("stage"),
        eligible_codes=list(visual.get("eligibleCodes") or ()),
        request_hash=visual.get("requestHash"),
        subject=visual.get("subject"),
        error_type=visual.get("errorType"),
        planning_release_id=visual.get("planningReleaseId"),
        planning_release_digest=visual.get("planningReleaseDigest"),
        image=dict(
            status=image.get("status"),
            first_use=image.get("firstUse"),
            reused=bool(image.get("reused")),
            original_size=image.get("originalSize"),
            processed_size=image.get("processedSize"),
            sharpness=image.get("sharpness"),
            http_status=image.get("httpStatus"),
        ),
        slots=slots_out,
    )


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
        base = dict(id=rid, attempt=attempt)
        for key in ("job", "block", "dataset", "position", "input_digest", "revision", "item_key", "probe", "upper"):
            if key in fields and fields[key] is not None:
                base[key] = fields[key]
        tok_item = item.set(base)
        tok_call = active_call.set(MappingProxyType({}))
        tok_quota = quota.set(MappingProxyType({}))
        self("start", **fields)
        try:
            yield
        except BaseException as exc:
            self("abort", error=type(exc).__name__)
            raise
        finally:
            quota.reset(tok_quota)
            active_call.reset(tok_call)
            item.reset(tok_item)

    def disk(self, store):
        path = store.db_path
        return dict(
            db=size(path),
            wal=size(Path(str(path) + "-wal")),
            rss_kb=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        )

    async def sending(self, request):
        post = request.method == "POST"
        call_meta = dict(active_call.get())
        rec_meta = item.get()
        if post:
            payload = json.loads(request.content)
            model_name = str(payload.get("model") or "")
            role = "9B" if "9B" in model_name else "4B"
            has_img = _payload_has_image(payload)
            schema_name = ((payload.get("response_format") or {}).get("json_schema") or {}).get("name") or ""
            logical_step = current_logical_call().removeprefix("v4.")
            if rec_meta.get("probe"):
                step, kind = "visual", "V"
            elif logical_step == "visual" or schema_name.startswith("v4_visual") or call_meta.get("step") == "visual":
                step, kind = "visual", "V"
            elif (
                logical_step == "text_extract"
                or schema_name == "v4_text_joint_extraction"
                or call_meta.get("step") == "text_extract"
                or role == "9B"
            ):
                step, kind = "text_extract", "T"
            else:
                step = "route"
                kind = "R_image" if has_img else "R_text"
            pixels = rec_meta.get("pixels", 0) if has_img else 0
        else:
            kind = "health" if request.url.path.endswith("/models") else "download"
            role = kind
            step = "health" if kind == "health" else (call_meta.get("step") or "image_fetch")
            payload = {}
            has_img = False
            schema_name = ""
            pixels = 0
        start = time.monotonic()
        fields = dict(
            role=role,
            kind=kind,
            step=step,
            model=payload.get("model"),
            schema_name=schema_name or None,
            payload_has_image=has_img,
            send=start,
            pixels=pixels,
            limit=payload.get("max_tokens", payload.get("max_completion_tokens")),
        )
        if kind != "health":
            for key in ("ordinal", "receipt", "receipt_ref", "request_digest", "position", "input_digest", "job", "block"):
                if key in call_meta and call_meta[key] is not None:
                    fields[key] = call_meta[key]
            fields.update(quota.get())
        request.extensions["m3_timing"] = fields
        self("send", **fields)

    async def headers(self, response):
        meta = response.request.extensions["m3_timing"]
        first = time.monotonic()
        data = await response.aread()
        usage = {}
        finish_reason = None
        if response.request.method == "POST":
            try:
                body = response.json()
                usage = body.get("usage") or {}
                choices = body.get("choices") or []
                if choices and isinstance(choices[0], dict):
                    finish_reason = choices[0].get("finish_reason")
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
            visual_tokens=_visual_tokens_from_usage(usage),
            finish_reason=finish_reason,
            truncated=finish_reason == "length",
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
                        save(
                            folder / name,
                            dict(
                                **item.get(),
                                visual_attempt=ctx.visual_attempt,
                                events=[asdict(ev) for ev in ctx._staged_events],
                            ),
                        )
                        self("unfinished", path=name, visual_attempt=ctx.visual_attempt)
                    raise

        def timed(ctx, **kwargs):
            for e in ctx._staged_events:
                if e.event_kind == "image":
                    self(
                        "image",
                        seq=e.event_seq,
                        logical_call=e.logical_call,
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
        self.capacity = value
        self.active = 0
        self.peak = 0
        self.role, self.log = role, log

    async def __aenter__(self):
        start = time.monotonic()
        self.log("queue", role=self.role, resource=self.role, queued=start, capacity=self.capacity, active=self.active)
        await self.acquire()
        end = time.monotonic()
        self.active += 1
        if self.active > self.peak:
            self.peak = self.active
        info = dict(
            resource=self.role,
            queued=start,
            acquired=end,
            wait=end - start,
            capacity=self.capacity,
            active=self.active,
            peak=self.peak,
        )
        quota.set(info)
        _slot_frames.set((*_slot_frames.get(), (self.role, end)))
        self.log("acquire", role=self.role, **info)

    async def __aexit__(self, exc_type, exc, tb):
        released = time.monotonic()
        frames = list(_slot_frames.get())
        acquired = released
        for idx in range(len(frames) - 1, -1, -1):
            if frames[idx][0] == self.role:
                _, acquired = frames.pop(idx)
                break
        _slot_frames.set(tuple(frames))
        self.active = max(0, self.active - 1)
        self.release()
        self.log(
            "release",
            role=self.role,
            resource=self.role,
            acquired=acquired,
            released=released,
            hold=released - acquired,
            active=self.active,
            capacity=self.capacity,
        )


class WriterLock:
    def __init__(self, lock, log):
        self.lock, self.log = lock, log
        self._local = threading.local()

    def __enter__(self):
        start = time.monotonic()
        self.lock.acquire()
        acquired = time.monotonic()
        stack = getattr(self._local, "stack", None)
        if stack is None:
            stack = []
            self._local.stack = stack
        stack.append(acquired)
        self.log("writer", wait=acquired - start, acquired=acquired)
        return self

    def __exit__(self, *args):
        released = time.monotonic()
        stack = getattr(self._local, "stack", None)
        acquired = stack.pop() if stack else released
        self.lock.release()
        self.log("writer_release", acquired=acquired, released=released, hold=released - acquired)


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
            acquired = time.monotonic()
            log(
                "block_wait",
                incremental=incremental,
                queued=start,
                acquired=acquired,
                wait=acquired - start,
                active=pool.blocks.active,
                peak=pool.blocks.peak,
                capacity=4,
            )
            try:
                yield
            finally:
                released = time.monotonic()
                log(
                    "block_release",
                    incremental=incremental,
                    acquired=acquired,
                    released=released,
                    hold=released - acquired,
                    active=max(0, pool.blocks.active - 1),
                    capacity=4,
                )

    def registered(*args, **kwargs):
        start = time.monotonic()
        receipt = register(*args, **kwargs)
        run = args[1] if len(args) > 1 else kwargs.get("run")
        ref = "/".join(receipt)
        meta = dict(
            receipt=list(receipt),
            receipt_ref=ref,
            job=run.job_id if run else None,
            block=run.block if run else None,
            position=kwargs.get("position"),
            step=kwargs.get("step"),
            ordinal=kwargs.get("ordinal"),
            input_digest=kwargs.get("input_digest"),
            item_key=kwargs.get("item_key"),
            revision=kwargs.get("revision"),
            role=kwargs.get("role"),
            request_digest=kwargs.get("request_digest"),
            origin=kwargs.get("origin"),
            redo_of=kwargs.get("redo_of"),
        )
        active_call.set(meta)
        log("register", elapsed=time.monotonic() - start, digest=kwargs["request_digest"], **meta)
        return receipt

    def finished(*args, **kwargs):
        start = time.monotonic()
        result = finish(*args, **kwargs)
        receipt = list(args[2])
        ref = "/".join(receipt)
        fields = dict(kwargs)
        fields.update(
            elapsed=time.monotonic() - start,
            receipt=receipt,
            receipt_ref=ref,
            step=result.get("step"),
            ordinal=result.get("ordinal"),
            position=result.get("position"),
            input_digest=result.get("inputDigest"),
            request_digest=result.get("requestDigest"),
            role=result.get("role"),
            redo=result.get("redoOf"),
            image_status=result.get("imageStatus"),
            consumer=result.get("consumer"),
        )
        log("receipt", **fields)
        if active_call.get().get("receipt_ref") == ref:
            active_call.set(MappingProxyType({}))
        return result

    async def traced(profile, raw, *args, **kwargs):
        run = kwargs.get("run")
        pos = kwargs.get("pos")
        with log.attempt(
            raw["id"],
            job=run.job_id if run else None,
            block=run.block if run else None,
            dataset=raw["datasetName"],
            position=pos.after if pos else None,
            input_digest=pos.input_digest if pos else None,
            revision=pos.revision if pos else None,
            item_key=pos.key if pos else None,
        ):
            entry = await extract(profile, raw, *args, **kwargs)
            result = entry["result"]
            branch = profile.branches_by_category.get(result["category"])
            slots = list(branch.effective_attrs_by_code) if branch else []
            attrs = result.get("attributes", {})
            calls = result.get("calls") or {}
            visual = _compact_visual_trace((result.get("trace") or {}).get("visual"))
            route_trace = (result.get("trace") or {}).get("route")
            routed_category = route_trace.get("category") if isinstance(route_trace, dict) else None
            fields = dict(
                status=result["status"],
                error=result.get("errorType"),
                failed_step=result.get("failedStep"),
                category=result["category"],
                calls=calls,
                image_triggered=bool(calls.get("calls4bImage") or calls.get("calls9bVisual")),
                slots=slots,
                absent=[s for s in slots if s not in attrs],
                missing=[
                    s
                    for s, v in attrs.items()
                    if v == "MISSING" or (isinstance(v, dict) and v.get("status") == "missing")
                ],
                early_group_cpu_ms=round(entry.get("earlyGroupingCpuNs", 0) / 1_000_000, 3),
            )
            if routed_category is not None:
                fields["routed_category"] = routed_category
            if visual is not None:
                fields["visual"] = visual
            log("complete", **fields)
            return entry

    def committed(**kwargs):
        barrier_start = time.monotonic()
        result, stats = commit(**kwargs)
        barrier_end = time.monotonic()
        cp = kwargs["checkpoint"]
        run = cp.run
        visual_applied = {}
        visual_applied_versions = []
        pos_digests = [p.input_digest for p in cp.positions]
        digest_by_rid = {p.rid: p.input_digest for p in cp.positions}
        for r in result:
            v = (r.get("trace") or {}).get("visual") if isinstance(r, dict) else None
            if isinstance(v, dict) and isinstance(v.get("slots"), dict):
                slot_map = {
                    code: dict(applied=bool(s.get("applied")), projection_reason=s.get("projectionReason"))
                    for code, s in v["slots"].items()
                    if isinstance(s, dict)
                }
                visual_applied[r["recordId"]] = slot_map
                visual_applied_versions.append(
                    dict(id=r["recordId"], input_digest=digest_by_rid.get(r["recordId"]), slots=slot_map)
                )
        extra = {}
        if visual_applied:
            extra["visual_applied"] = visual_applied
            extra["visual_applied_versions"] = visual_applied_versions
        log(
            "commit",
            job=run.job_id,
            root=run.params["rootJobId"],
            kind=run.params["kind"],
            high=run.params.get("high"),
            dataset=run.params["scope"]["datasetName"],
            block=run.block,
            ids=[p.rid for p in cp.positions],
            input_digests=pos_digests,
            barrier_start=barrier_start,
            barrier_end=barrier_end,
            barrier_s=barrier_end - barrier_start,
            stats=stats,
            **extra,
            **log.disk(svc.store),
        )
        return result, stats

    from product_intel import v4_dispatch

    acquire = v4_dispatch.acquire_and_prepare_image

    async def prepared(*args, **kwargs):
        start = time.monotonic()
        result = await acquire(*args, **kwargs)
        pixels = result.prepared.pixelArea if result.prepared else 0
        if result.prepared:
            item.set(dict(item.get(), pixels=pixels))
        log(
            "prepared",
            elapsed=time.monotonic() - start,
            status=result.status,
            branch=result.branch,
            consumer=kwargs.get("logical_call", "").removeprefix("v4."),
            pixels=pixels,
            original_size=list(result.originalSize) if result.originalSize else None,
            processed_size=list(result.prepared.processedSize) if result.prepared else None,
            sharpness=result.sharpness,
            http=result.httpStatus,
        )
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
