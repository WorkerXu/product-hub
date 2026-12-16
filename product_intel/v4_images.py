"""One lazy, first-image acquisition per V4 extraction attempt."""

from __future__ import annotations

import httpx

from .image_prep import ImageAcquireResult, acquire_and_prepare_image
from .replay_errors import ModelClientError, ReplayOfflineGuardError


class FirstImage:
    def __init__(self, compiled, refs, client, http_client, *, expected_sha=None, strict=False):
        self.ref = refs[0] if refs else None
        self.client = client
        self.http_client = http_client
        self.expected_sha = expected_sha
        self.pixels = compiled.pixel_params
        self.visual = compiled.visual_contract is not None
        self.strict = self.visual or strict
        self.result: ImageAcquireResult | None = None
        self.audit = dict(status="not_attempted", reused=False)

    async def get(self, step: str, *, event_seq=0) -> ImageAcquireResult:
        if self.result is not None:
            self.audit["reused"] = True
            return self.result
        if not self.ref:
            raise ValueError("No first image")
        self.audit.update(index=0, firstUse=step, status="acquiring", eventSeq=event_seq)
        try:
            image = await self._fetch(step)
        except (httpx.HTTPError, OSError) as exc:
            if self.strict:
                self.audit["status"] = "image_fetch_failed"
                raise ModelClientError("Image acquisition failed", error_type="image_fetch_failed") from exc
            image = ImageAcquireResult("download_transport_error", "fallback_text_only", errorMessage=str(exc))
        self.result = image
        self.audit.update(
            status=image.status, rawSha256=image.rawSha256, processedSha256=image.processedSha256,
            originalSize=list(image.originalSize) if image.originalSize else None,
            processedSize=list(image.prepared.processedSize) if image.prepared else None,
            sharpness=image.sharpness, httpStatus=image.httpStatus,
        )
        if self.strict and image.status not in ("attached", "size_gate_skipped"):
            exc = ModelClientError(f"Image fetch failed ({image.status})", error_type="image_fetch_failed")
            exc.status_code = image.httpStatus
            raise exc
        if self.visual and image.status == "attached" and (image.prepared is None or image.sharpness is None):
            raise ModelClientError("Incomplete prepared image", error_type="image_fetch_failed")
        return image

    async def _fetch(self, step):
        from .v4_fault_injection import get_active_fault_controller, get_active_fault_record_id

        faults = get_active_fault_controller()
        rid = get_active_fault_record_id()
        if faults and faults.peek_image_fault(rid):
            self.strict = True
            if self.http_client is None or not self.ref.startswith(("http://", "https://")):
                faults.consume_image_fault(rid, via=f"{step}_image_gate")
                return ImageAcquireResult("download_http_error", "failed", httpStatus=503)
        replaying = getattr(self.client, "replay_mode", "off") == "replay"
        if replaying and not getattr(self.client, "replay_bundle", None):
            raise ReplayOfflineGuardError("Image replay requires a v2 bundle")
        acquire = getattr(self.client, "acquire_image", acquire_and_prepare_image)
        params = dict(
            image_index=0, timeout=15.0,
            budget_mode="standard", max_pixels=int(self.pixels.get("maxModelPixels") or 256 * 28 * 28),
            min_pixels=0, min_short_edge_px=int(self.pixels.get("minOriginalShortEdgePx") or 100),
            output_format="JPEG", jpeg_quality=88,
            failure_branch="failed" if self.strict else "fallback_text_only",
            logical_call=f"v4.{step}", expected_raw_sha256=self.expected_sha,
            sharpness_thumb_px=self.pixels["sharpnessThumbPx"] if self.visual else None,
        )
        transport = getattr(self.client, "image_transport", None)
        if self.http_client is None and transport is not None and not replaying:
            async with httpx.AsyncClient(transport=transport, trust_env=False) as local:
                return await acquire(self.ref, http_client=local, **params)
        return await acquire(self.ref, http_client=self.http_client, **params)
