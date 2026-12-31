"""V4 service resources. Request receipts wrap the existing strict M1 parsers."""
from __future__ import annotations

import asyncio
from collections import deque
from contextlib import asynccontextmanager
import os
from time import monotonic

import httpx

from . import v4_attempts as attempts, v4_jobs as jobs
from .image_prep import acquire_and_prepare_image
from .model_client import ModelClient, ModelTruncationError
from .replay_bundle import current_logical_call, get_active_replay_context
from .replay_errors import ModelClientError, ReplayError
from .v4_profile import scoped_profile
from .v4_engine import _extract_single_v4_m1, v4_input
from .v4_fault_injection import fault_record_scope
from .v4_review_vote import DEFAULT_MODEL_4B, DEFAULT_MODEL_9B


def select_binding(bindings, dataset, rule, *, automatic=False):
    matches = [b for b in bindings if b["datasetName"] == dataset and b["enabled"]
               and (not automatic or b["autoTrigger"])]
    specific = [b for b in matches if b["ruleId"] and b["ruleId"] == rule]
    choices = specific or [b for b in matches if not b["ruleId"]]
    if len(choices) > 1 or (not rule and not choices and matches):
        raise jobs.Conflict("Ambiguous dataset binding")
    return choices[0] if choices else None


def auto_scope(binding, bindings):
    scope = jobs.scope_for(binding["profileId"], binding["datasetName"], binding=binding)
    if not scope["ruleId"]:
        rules = sorted(b["ruleId"] for b in bindings if b["enabled"] and b["autoTrigger"]
                       and b["profileId"] == binding["profileId"]
                       and b["datasetName"] == binding["datasetName"] and b["ruleId"])
        if rules:
            scope["excludeRules"] = rules
    return scope


def model_contract(settings):
    primary, secondary = settings["defaultModel"], settings["advancedModel"]
    disable_cpu = bool(settings.get("disableCpuRules"))
    single_pass = bool(settings.get("singlePassVlm"))
    if disable_cpu or single_pass:
        if not str(primary.get("model") or "").strip() or not str(primary.get("baseUrl") or "").strip():
            raise ValueError("Model-first mode requires defaultModel.model and defaultModel.baseUrl")
        out = {k: {key: settings[k].get(key) for key in
                   ("model", "enabled", "enableThinking", "enablePrefixCacheOrdering", "samplingOverride")}
               for k in ("defaultModel", "advancedModel")}
        out["disableCpuRules"] = True
        if single_pass:
            out["singlePassVlm"] = True
            out["singlePassAuditMode"] = str(settings.get("singlePassAuditMode") or "strict")
            out["imageMaxEdgePx"] = int(settings.get("imageMaxEdgePx") or 1024)
        return out
    for role, name in ((primary, DEFAULT_MODEL_9B), (secondary, DEFAULT_MODEL_4B)):
        if role["model"].split("/")[-1] != name or not role["baseUrl"].strip():
            raise ValueError(f"V4 requires {name}")
    if not secondary["enabled"] or secondary["enableThinking"]:
        raise ValueError("V4 requires the non-thinking secondary model")
    return {k: {key: settings[k].get(key) for key in
                ("model", "enabled", "enableThinking", "enablePrefixCacheOrdering", "samplingOverride")}
            for k in ("defaultModel", "advancedModel")}


class BlockSlots:
    """Bound the global window, rotating between incremental and bulk work."""
    def __init__(self):
        self.waiters = [deque(), deque()]
        self.active = self.peak = self.streak = 0
        self.max_wait = [0., 0.]

    def _grant(self):
        bulk, fast = self.waiters
        while self.active < 4 and (bulk or fast):
            priority = int(bool(fast) and (not bulk or self.streak < 3))
            ready = self.waiters[priority].popleft()
            if ready.cancelled():
                continue
            self.streak = self.streak + 1 if priority else 0
            self.active += 1
            self.peak = max(self.peak, self.active)
            ready.set_result(None)

    @asynccontextmanager
    async def take(self, incremental):
        start = monotonic()
        ready = asyncio.get_running_loop().create_future()
        self.waiters[incremental].append(ready)
        self._grant()
        try:
            await ready
            self.max_wait[incremental] = max(self.max_wait[incremental], monotonic() - start)
            yield
        finally:
            if not ready.cancelled():
                self.active -= 1
            self._grant()


class Resources:
    MODEL_SLOTS = 8

    def __init__(self, service):
        self.service = service
        primary_slots = max(1, int(os.environ.get("PRODUCT_INTEL_V4_PRIMARY_SLOTS") or self.MODEL_SLOTS))
        secondary_slots = max(1, int(os.environ.get("PRODUCT_INTEL_V4_SECONDARY_SLOTS") or self.MODEL_SLOTS))
        self.primary_slots = primary_slots
        self.secondary_slots = secondary_slots
        self.primary = asyncio.Semaphore(primary_slots)
        self.secondary = asyncio.Semaphore(secondary_slots)
        image_slots = max(1, int(os.environ.get("PRODUCT_INTEL_V4_IMAGE_SLOTS") or 32))
        self.image_slots = asyncio.Semaphore(image_slots)
        self.blocks = BlockSlots()
        self.images = None
        self.model = None
        self.retired = []
        self.probing = asyncio.Lock()
        self.gate = asyncio.Event()
        self.gate.set()
        self.outage = None
        self.generation = 0
        self.fault_controller = None
        self.pending_probes = 0
        self.probes = 0
        self.probe_seconds = 0.

    def client(self, settings):
        if self.model is None or self.model.settings != settings:
            bundle = self.model.replay_bundle if self.model else None
            if self.model:
                self.retired.append(self.model)
            self.model = ModelClient(settings, transport=self.service._transport, pool_transport=True,
                                     replay_bundle=bundle)
        if self.images is None:
            self.images = httpx.AsyncClient(
                transport=self.service._transport,
                follow_redirects=True,
                trust_env=False,
                limits=httpx.Limits(max_connections=64, max_keepalive_connections=32),
            )
        return self.model

    async def close(self):
        for client in [*self.retired, self.model, self.images]:
            if client:
                await client.aclose()

    def interrupt(self, reason):
        if not self.outage:
            self.outage = reason
            self.generation += 1

    async def probe(self, client, *, retry=False):
        if retry:
            self.pending_probes += 1
            self.gate.clear()
        async with self.probing:
            try:
                for n in range(3 if retry else 1):
                    if n:
                        await asyncio.sleep(.1 * n)
                    start = monotonic()
                    with fault_record_scope("", None):
                        healthy, _ = await client.check_endpoints_health(verify_models=True)
                    self.probe_seconds += monotonic() - start
                    self.probes += 1
                    if healthy:
                        return True
                self.interrupt("unhealthy_endpoint")
                return False
            finally:
                if retry:
                    self.pending_probes -= 1
                if not self.pending_probes:
                    self.gate.set()

    async def extract(self, profile, raw, client, *, run=None, pos=None, generation=None, planning_release=None,
                      use_images=True, allow_visual_routing=True, allow_visual_completion=True):
        ds = raw.get("datasetName") or ""
        binding = profile.bindings_by_dataset.get(ds, {})
        record = v4_input(raw, binding, use_images=use_images)
        record["sourceDataset"] = ds
        item_client = ItemClient(self, client, run, pos, generation)
        disable_cpu_rules = bool((getattr(client, "settings", None) or {}).get("disableCpuRules"))
        entry = await _extract_single_v4_m1(
            compiled=profile, record=record, model_client=item_client, http_client=self.images,
            planning_release=planning_release, use_images=use_images,
            allow_visual_routing=allow_visual_routing, allow_visual_completion=allow_visual_completion,
            sem_primary=self.primary, sem_secondary=self.secondary, strict_image_faults=True,
            job_id=run.job_id if run else None, fault_controller=self.fault_controller,
            disable_cpu_rules=disable_cpu_rules,
        )
        if pos:
            entry["inputDigest"] = pos.input_digest
        if entry["result"]["status"] == "failed":
            result = entry["result"]
            result["errorMessage"] = result["trace"]["errorMessage"] = result["errorType"]
        return entry


class ItemClient:
    """One record's attempt identity, sharing the service's physical pools."""
    def __init__(self, resources, client, run, pos, generation):
        self.pool = resources
        self.client = client
        self.run, self.pos = run, pos
        self.generation = resources.generation if generation is None else generation
        self.store = resources.service.store
        self.replay_bundle = client.replay_bundle
        self.replay_mode = client.replay_mode
        self.dispatched = set()
        self.settings = getattr(client, "settings", None)

    def has_secondary_model(self):
        return self.client.has_secondary_model()

    def register(self, step, role, request_digest, origin="model"):
        if step in self.dispatched:
            raise jobs.Conflict("Duplicate request step")
        if self.pool.outage or self.generation != self.pool.generation:
            raise jobs.Conflict("Endpoint interrupted")
        self.dispatched.add(step)
        if self.run:
            p = self.pos
            redo = None
            if p.prior_failure and p.prior_failure["inputDigest"] == p.input_digest:
                redo = p.prior_failure["references"].get(step)
            receipt = attempts.register(
                self.store, self.run, position=p.after, step=step, ordinal=1, item_key=p.key,
                revision=p.revision, input_digest=p.input_digest, role=role, request_digest=request_digest,
                origin=origin, record_id=p.rid, redo_of=redo,
            )
            ctx = get_active_replay_context()
            if ctx and ctx.visual_attempt:
                ctx.bundle.save_visual_receipt(ctx, step, dict(
                    receipt=receipt, job=self.run.job_id, block=self.run.block,
                    requestDigest=request_digest, status="in_flight",
                ))
            return receipt

    def finish(self, receipt, tier, *, code=None, error=None, reason=None, whitespace_run=0,
               image_status=None, consumer=None, unsent=False):
        if receipt:
            status = "unsent" if unsent else ("failed" if error else "ok")
            call = attempts.finish(
                self.store, self.run, receipt, status=status,
                http_status=code, tier=tier, error_type=error,
                transport=self.client.replay_mode if self.client.replay_mode != "off" else "http",
                pause_reason=reason, whitespace_run=whitespace_run, image_status=image_status, consumer=consumer,
            )
            ctx = get_active_replay_context()
            if ctx and ctx.visual_attempt:
                ctx.bundle.save_visual_receipt(ctx, call["step"], dict(
                    call, receipt=receipt, job=self.run.job_id, block=self.run.block,
                ))

    async def chat_completion(self, **kwargs):
        await self.pool.gate.wait()
        tier = kwargs["tier"]
        step = current_logical_call().removeprefix("v4.") or ("route" if tier == "advanced" else "text_extract")
        on_send = kwargs.pop("before_send", None)
        receipt = None
        prior = self.pos.prior_failure if self.run else None
        if (step == "text_extract" and prior and prior["inputDigest"] == self.pos.input_digest
                and prior.get("whitespaceRun") and prior["references"].get(step)):
            kwargs["frequency_penalty"] = attempts.WHITESPACE_PENALTY[prior["failureCount"]]

        def before_send(request_digest):
            nonlocal receipt
            receipt = self.register(step, "4B" if tier == "advanced" else "9B", request_digest)
            if on_send:
                try:
                    on_send(request_digest)
                except Exception:
                    self.finish(receipt, tier, unsent=True)
                    raise

        try:
            result = await self.client.chat_completion(**kwargs, before_send=before_send)
        except ReplayError:
            if self.replay_mode == "replay":
                self.finish(receipt, tier, unsent=True)
            raise
        except ModelClientError as exc:
            code = getattr(exc, "status_code", None)
            probe = exc.error_type in ("timeout", "transport_error") or (code or 0) >= 500
            if code == 503:
                self.pool.interrupt("model_503")
            run_length = exc.whitespace_run if step == "text_extract" and isinstance(exc, ModelTruncationError) else 0
            self.finish(receipt, tier, code=code, error=exc.error_type, whitespace_run=run_length)
            if probe and not self.pool.outage:
                await self.pool.probe(self.client, retry=True)
            raise
        self.finish(receipt, tier, code=getattr(result, "httpStatus", 200))
        return result

    async def acquire_image(self, ref, **kwargs):
        async with self.pool.image_slots:
            await self.pool.gate.wait()
            receipt = self.register("image_fetch", "image", jobs.digest(ref), "image")
            try:
                result = await acquire_and_prepare_image(ref, **kwargs)
            except ReplayError:
                self.finish(receipt, "image", error="image_integrity", unsent=self.replay_mode == "replay")
                raise
            except Exception:
                self.finish(receipt, "image", error="image_fetch_failed")
                raise
            error = "image_fetch_failed" if result.branch == "failed" and result.status != "size_gate_skipped" else None
            self.finish(receipt, "image", code=result.httpStatus, error=error, image_status=result.status,
                        consumer=kwargs.get("logical_call", "").removeprefix("v4."))
            return result
