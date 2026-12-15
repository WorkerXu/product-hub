"""Image preprocessing pipeline aligned with official WeMM-Ecom recommendations.

Applies EXIF camera orientation correction, alpha compositing onto a solid white
RGB background for transparent PNGs, and dual pixel-area budgets (standard vs OCR)
before encoding as base64 data URLs.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import io
import math
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlparse

import httpx
from PIL import Image, ImageFilter, ImageOps, ImageStat

from product_intel.replay_bundle import (
    ReplayError,
    ReplayInputConflictError,
    ReplayIntegrityError,
    ReplayOfflineGuardError,
    get_active_replay_context,
    sha256_bytes,
    sha256_json,
)


MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024  # 20 MB per image guard


@dataclass(slots=True)
class PreparedImage:
    index: int
    sourceRef: str
    dataUrl: str
    sha256: str
    originalSize: tuple[int, int]
    processedSize: tuple[int, int]
    pixelArea: int
    budgetMode: Literal["standard", "ocr"]
    mimeType: str


@dataclass(slots=True)
class ImageAcquireResult:
    """Outcome of acquiring + decoding + size-gating + encoding one candidate image."""

    status: str  # "attached" | "size_gate_skipped" | "decode_error" | "download_timeout" | "download_http_error" | "download_transport_error" | "download_empty" | "download_too_large" | "file_not_found" | "not_attempted"
    branch: str  # "attached" | "fallback_text_only" | "next_image" | "abstain" | "failed" | "skipped"
    prepared: PreparedImage | None = None
    rawSha256: str | None = None
    processedSha256: str | None = None
    originalSize: tuple[int, int] | None = None
    httpStatus: int | None = None
    errorMessage: str | None = None
    sharpness: float | None = None


def _resize_to_pixel_budget(
    image: Image.Image,
    *,
    max_pixels: int,
    min_pixels: int = 0,
) -> Image.Image:
    width, height = image.size
    area = width * height
    if width <= 0 or height <= 0:
        return image

    if max_pixels > 0 and area > max_pixels:
        scale = math.sqrt(max_pixels / float(area))
        new_w = max(1, int(math.floor(width * scale)))
        new_h = max(1, int(math.floor(height * scale)))
        while new_w * new_h > max_pixels and (new_w > 1 or new_h > 1):
            if new_w >= new_h and new_w > 1:
                new_w -= 1
            elif new_h > 1:
                new_h -= 1
            else:
                break
        return image.resize((new_w, new_h), Image.Resampling.LANCZOS)

    if min_pixels > 0 and area < min_pixels and max_pixels >= min_pixels:
        scale = math.sqrt(min_pixels / float(area))
        # Avoid excessive upscaling on tiny icons (cap at 2x)
        scale = min(scale, 2.0)
        new_w = max(1, int(round(width * scale)))
        new_h = max(1, int(round(height * scale)))
        if max_pixels > 0 and new_w * new_h > max_pixels:
            return image
        if (new_w, new_h) != (width, height):
            return image.resize((new_w, new_h), Image.Resampling.LANCZOS)

    return image


def decode_rgb_image(raw_bytes: bytes) -> Image.Image:
    """Decode raw image bytes with EXIF transpose and solid white RGB alpha compositing."""
    with Image.open(io.BytesIO(raw_bytes)) as source:
        transposed = ImageOps.exif_transpose(source)
        rgba = transposed.convert("RGBA")
        background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        return Image.alpha_composite(background, rgba).convert("RGB")


def compute_sharpness_score(image: Image.Image, thumb_px: int = 256) -> float:
    """Edge variance of the oriented original, before model resizing or encoding."""
    thumb = image.convert("L")
    thumb.thumbnail((thumb_px, thumb_px), Image.Resampling.BILINEAR)
    edges = thumb.filter(ImageFilter.FIND_EDGES)
    stat = ImageStat.Stat(edges)
    return round(float(stat.var[0] if stat.var else 0.0), 2)


def crop_normalized_bbox(
    image: Image.Image,
    bbox: list[float] | tuple[float, ...] | None,
    *,
    pad_ratio: float = 0.06,
    min_px: int = 32,
) -> tuple[Image.Image | None, dict[str, Any]]:
    """Crop an ROI from native-res RGB image given [x1, y1, x2, y2] in [0..1000] or [0..1]."""
    w, h = image.size
    if not bbox or len(bbox) != 4 or w <= 0 or h <= 0:
        return None, {"valid": False, "reason": "invalid_bbox"}
    try:
        x1, y1, x2, y2 = [float(v) for v in bbox]
    except (TypeError, ValueError):
        return None, {"valid": False, "reason": "non_numeric_bbox"}
    if x2 <= x1 or y2 <= y1:
        return None, {"valid": False, "reason": "degenerate_bbox"}

    # Normalize coordinates: <= 1.01 means [0..1], <= 1005 means Qwen [0..1000], else native px
    max_coord = max(x1, y1, x2, y2)
    if max_coord <= 1.01:
        px1, py1, px2, py2 = x1 * w, y1 * h, x2 * w, y2 * h
    elif max_coord <= 1005.0 and (max(w, h) > 1005 or max_coord <= 1000.0):
        px1, py1, px2, py2 = (x1 / 1000.0) * w, (y1 / 1000.0) * h, (x2 / 1000.0) * w, (y2 / 1000.0) * h
    else:
        px1, py1, px2, py2 = x1, y1, x2, y2

    bw = max(0.0, px2 - px1)
    bh = max(0.0, py2 - py1)
    raw_w = int(round(bw))
    raw_h = int(round(bh))
    if raw_w < min_px or raw_h < min_px:
        return None, {
            "valid": False,
            "reason": "roi_too_small",
            "nativeWidth": raw_w,
            "nativeHeight": raw_h,
            "minPx": min_px,
        }

    pad_x = bw * pad_ratio
    pad_y = bh * pad_ratio
    ix1 = max(0, int(math.floor(px1 - pad_x)))
    iy1 = max(0, int(math.floor(py1 - pad_y)))
    ix2 = min(w, int(math.ceil(px2 + pad_x)))
    iy2 = min(h, int(math.ceil(py2 + pad_y)))
    if ix2 <= ix1 or iy2 <= iy1:
        return None, {"valid": False, "reason": "empty_crop"}

    cropped = image.crop((ix1, iy1, ix2, iy2))
    return cropped, {
        "valid": True,
        "boxPx": [ix1, iy1, ix2, iy2],
        "nativeWidth": raw_w,
        "nativeHeight": raw_h,
        "cropWidth": cropped.size[0],
        "cropHeight": cropped.size[1],
        "imageSize": [w, h],
    }


def apply_gray_world_white_balance(image: Image.Image) -> tuple[Image.Image, dict[str, Any]]:
    """Fast pure-Pillow Gray-World illuminant normalization with clamped gains."""
    rgb = image.convert("RGB")
    stat = ImageStat.Stat(rgb)
    means = stat.mean[:3]
    r_mean, g_mean, b_mean = [max(1.0, float(m)) for m in means]
    avg_gray = (r_mean + g_mean + b_mean) / 3.0
    r_gain = max(0.65, min(1.55, avg_gray / r_mean))
    g_gain = max(0.65, min(1.55, avg_gray / g_mean))
    b_gain = max(0.65, min(1.55, avg_gray / b_mean))
    wb_shift = round(math.sqrt((r_gain - 1.0) ** 2 + (g_gain - 1.0) ** 2 + (b_gain - 1.0) ** 2), 4)

    r_lut = [min(255, max(0, int(round(i * r_gain)))) for i in range(256)]
    g_lut = [min(255, max(0, int(round(i * g_gain)))) for i in range(256)]
    b_lut = [min(255, max(0, int(round(i * b_gain)))) for i in range(256)]
    balanced = rgb.point(r_lut + g_lut + b_lut)
    return balanced, {
        "means": [round(r_mean, 1), round(g_mean, 1), round(b_mean, 1)],
        "gains": [round(r_gain, 3), round(g_gain, 3), round(b_gain, 3)],
        "wbShift": wb_shift,
    }


def encode_pil_image(
    image: Image.Image,
    *,
    index: int = 0,
    source_ref: str = "",
    budget_mode: Literal["standard", "ocr"] = "standard",
    max_pixels: int = 256 * 28 * 28,
    min_pixels: int = 0,
    output_format: Literal["PNG", "JPEG"] = "JPEG",
    jpeg_quality: int = 90,
) -> PreparedImage:
    """Resize a PIL RGB image to pixel budget and encode as a PreparedImage data URL."""
    rgb = image.convert("RGB")
    original_size = rgb.size
    resized = _resize_to_pixel_budget(
        rgb,
        max_pixels=max_pixels,
        min_pixels=min_pixels if budget_mode == "ocr" else 0,
    )
    fmt = "JPEG" if str(output_format).upper() == "JPEG" else "PNG"
    mime_type = "image/jpeg" if fmt == "JPEG" else "image/png"
    buf = io.BytesIO()
    if fmt == "JPEG":
        resized.save(buf, format="JPEG", quality=max(50, min(100, int(jpeg_quality))), optimize=True)
    else:
        resized.save(buf, format="PNG")
    out_bytes = buf.getvalue()
    digest = hashlib.sha256(out_bytes).hexdigest()
    encoded = base64.b64encode(out_bytes).decode("ascii")
    w, h = resized.size
    return PreparedImage(
        index=index,
        sourceRef=source_ref,
        dataUrl=f"data:{mime_type};base64,{encoded}",
        sha256=digest,
        originalSize=original_size,
        processedSize=(w, h),
        pixelArea=w * h,
        budgetMode=budget_mode,
        mimeType=mime_type,
    )


def preprocess_image_bytes(
    raw_bytes: bytes,
    *,
    index: int = 0,
    source_ref: str = "",
    budget_mode: Literal["standard", "ocr"] = "standard",
    standard_max_pixels: int = 256 * 28 * 28,
    ocr_max_pixels: int = 1280 * 28 * 28,
    min_pixels: int = 0,
    output_format: Literal["PNG", "JPEG"] = "PNG",
    jpeg_quality: int = 90,
) -> PreparedImage:
    """Apply EXIF transpose, RGBA->white RGB composite, pixel budget resize, and base64 encode."""
    rgb = decode_rgb_image(raw_bytes)
    max_pixels = ocr_max_pixels if budget_mode == "ocr" else standard_max_pixels
    return encode_pil_image(
        rgb,
        index=index,
        source_ref=source_ref,
        budget_mode=budget_mode,
        max_pixels=max_pixels,
        min_pixels=min_pixels,
        output_format=output_format,
        jpeg_quality=jpeg_quality,
    )


def _decode_data_url(ref: str) -> bytes:
    header, sep, body = ref.partition(",")
    if not sep:
        raise ValueError("Invalid data URL image input.")
    if ";base64" in header.lower():
        return base64.b64decode(body)
    return unquote(body).encode("utf-8")


async def load_image_bytes(
    ref: str,
    *,
    http_client: httpx.AsyncClient | None = None,
    timeout: float = 20.0,
) -> bytes:
    active_ctx = get_active_replay_context()
    if active_ctx is not None and active_ctx.mode == "replay":
        raise ReplayOfflineGuardError(
            f"Refusing live image fetch for '{str(ref or '')[:120]}' during offline replay "
            f"(record='{active_ctx.record_id}')."
        )
    clean = str(ref or "").strip()
    if not clean:
        raise ValueError("Empty image reference.")
    if clean.startswith("data:"):
        return _decode_data_url(clean)
    if clean.startswith("file://"):
        parsed = urlparse(clean)
        path = Path(unquote(parsed.path))
        if not path.is_file():
            raise FileNotFoundError(f"Image file not found: {path}")
        return path.read_bytes()
    if clean.startswith(("http://", "https://")):
        if http_client is not None:
            resp = await http_client.get(clean, timeout=timeout, follow_redirects=True)
            resp.raise_for_status()
            if len(resp.content) > MAX_DOWNLOAD_BYTES:
                raise ValueError(f"Image exceeds max size ({MAX_DOWNLOAD_BYTES} bytes): {clean}")
            return resp.content
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            resp = await client.get(clean)
            resp.raise_for_status()
            if len(resp.content) > MAX_DOWNLOAD_BYTES:
                raise ValueError(f"Image exceeds max size ({MAX_DOWNLOAD_BYTES} bytes): {clean}")
            return resp.content
    path = Path(clean).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"Image file not found: {path}")
    return path.read_bytes()


def _detect_raw_mime(ref: str, raw_bytes: bytes) -> str:
    clean = str(ref or "").strip().lower()
    if clean.startswith("data:"):
        header = clean.partition(",")[0]
        mime = header[5:].split(";")[0].strip()
        if mime:
            return mime
    if raw_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw_bytes.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP":
        return "image/webp"
    return "application/octet-stream"


def record_image_not_attempted(
    *,
    image_index: int = 0,
    reason: str = "no_image",
    branch: str = "fallback_text_only",
    logical_call: str | None = None,
) -> ImageAcquireResult:
    """Record or verify an explicit `not_attempted` image event when an active replay bundle is bound."""
    ctx = get_active_replay_context()
    if ctx is None:
        return ImageAcquireResult(status="not_attempted", branch=branch, errorMessage=reason)

    if ctx.mode == "replay":
        ev = ctx.consume_event(expected_kind="image", logical_call=logical_call)
        p = ev.payload
        if p.get("status") != "not_attempted" or int(p.get("image_index", -1)) != int(image_index):
            raise ReplayIntegrityError(
                f"Replay expected image not_attempted (idx={image_index}) for record '{ctx.record_id}', "
                f"got status={p.get('status')!r}, idx={p.get('image_index')!r}."
            )
        return ImageAcquireResult(
            status="not_attempted",
            branch=str(p.get("branch") or branch),
            errorMessage=p.get("error_message"),
        )

    ctx.stage_event(
        event_kind="image",
        logical_call=logical_call,
        payload={
            "image_index": int(image_index),
            "source_ref": "",
            "status": "not_attempted",
            "branch": branch,
            "http_status": None,
            "error_type": reason,
            "error_message": reason,
            "raw_sha256": None,
            "raw_mime": None,
            "raw_len": 0,
            "processed_sha256": None,
            "processed_mime": None,
            "processed_len": 0,
            "original_size": None,
            "processed_size": None,
            "prep_params_hash": "",
        },
    )
    return ImageAcquireResult(status="not_attempted", branch=branch, errorMessage=reason)


async def acquire_and_prepare_image(
    ref: str,
    *,
    image_index: int = 0,
    http_client: httpx.AsyncClient | None = None,
    timeout: float = 15.0,
    budget_mode: Literal["standard", "ocr"] = "standard",
    max_pixels: int = 256 * 28 * 28,
    min_pixels: int = 0,
    min_short_edge_px: int = 0,
    output_format: Literal["PNG", "JPEG"] = "JPEG",
    jpeg_quality: int = 88,
    failure_branch: str = "fallback_text_only",
    logical_call: str | None = None,
    expected_raw_sha256: str | None = None,
    sharpness_thumb_px: int | None = None,
) -> ImageAcquireResult:
    """Unified image fetch + decode + size-gate + encode with full v2 record/replay support.

    - Default (`off`, no active replay context): identical to direct `load_image_bytes` ->
      `decode_rgb_image` -> size check -> `encode_pil_image`.
    - `record`: stores raw downloaded bytes (even on decode/size-gate failures) and actual
      processed model-input bytes deduplicated by SHA-256, plus structured outcome & branch.
    - `replay`: injects recorded failure/skip branch or stored processed bytes directly
      without network I/O or cross-machine Pillow re-encoding drift.
    """
    fmt: Literal["PNG", "JPEG"] = "JPEG" if str(output_format).upper() == "JPEG" else "PNG"
    prep_params = {
        "budget_mode": budget_mode,
        "max_pixels": int(max_pixels),
        "min_pixels": int(min_pixels),
        "min_short_edge_px": int(min_short_edge_px),
        "output_format": fmt,
        "jpeg_quality": int(jpeg_quality),
    }
    if sharpness_thumb_px is not None:
        prep_params["sharpness_thumb_px"] = sharpness_thumb_px
    prep_params_hash = sha256_json(prep_params)
    ctx = get_active_replay_context()
    sealed_sha = ctx.expected_image_sha256_by_index.get(image_index) if ctx else None
    if sealed_sha and expected_raw_sha256 and sealed_sha != expected_raw_sha256:
        raise ReplayInputConflictError("Inconsistent expected image SHA-256")
    expected_sha = expected_raw_sha256 or sealed_sha

    # Replay path: strictly offline, consumes recorded event, verifies blobs, never re-encodes!
    if ctx is not None and ctx.mode == "replay":
        ev = ctx.consume_event(expected_kind="image", logical_call=logical_call)
        p = ev.payload
        if sharpness_thumb_px is not None and p.get("ref_sha256") != sha256_json(str(ref).strip()):
            raise ReplayInputConflictError("Visual image reference differs from the recorded source")
        if int(p.get("image_index", -1)) != int(image_index):
            raise ReplayIntegrityError(
                f"Replay image_index mismatch for record '{ctx.record_id}': "
                f"expected {image_index}, recorded {p.get('image_index')}."
            )
        if str(p.get("prep_params_hash") or "") != prep_params_hash:
            raise ReplayIntegrityError(
                f"Replay image prep_params mismatch for record '{ctx.record_id}' idx={image_index}: "
                f"expected {prep_params_hash}, recorded {p.get('prep_params_hash')}."
            )

        rec_status = str(p.get("status") or "")
        rec_branch = str(p.get("branch") or failure_branch)
        raw_sha = p.get("raw_sha256")
        proc_sha = p.get("processed_sha256")
        orig_sz_raw = p.get("original_size")
        orig_sz = (int(orig_sz_raw[0]), int(orig_sz_raw[1])) if isinstance(orig_sz_raw, list) and len(orig_sz_raw) == 2 else None

        # Always verify stored raw blob when present (catches corrupted blob even on decode_error / size_gate_skipped!)
        if raw_sha:
            raw_bytes, _ = ctx.bundle.read_blob_verified(str(raw_sha))
            if expected_sha and str(raw_sha) != str(expected_sha):
                raise ReplayInputConflictError(
                    f"Replayed image raw SHA-256 conflicts with expected input SHA-256 for record '{ctx.record_id}' "
                    f"idx={image_index}: expected={expected_sha}, recorded={raw_sha}."
                )

        sharpness = p.get("sharpness")
        if sharpness_thumb_px is not None and rec_status in ("attached", "size_gate_skipped"):
            if not raw_sha or not orig_sz:
                raise ReplayIntegrityError("Incomplete visual image evidence")
            try:
                original = decode_rgb_image(raw_bytes)
            except Exception as exc:
                raise ReplayIntegrityError("Recorded visual original is undecodable") from exc
            if original.size != orig_sz or (min(orig_sz) < min_short_edge_px) != (rec_status == "size_gate_skipped"):
                raise ReplayIntegrityError("Inconsistent original image size or gate")
            if type(sharpness) not in (float, int) or sharpness != compute_sharpness_score(original, sharpness_thumb_px):
                raise ReplayIntegrityError("Inconsistent original image sharpness")
        if rec_status != "attached":
            return ImageAcquireResult(
                status=rec_status,
                branch=rec_branch,
                prepared=None,
                rawSha256=str(raw_sha) if raw_sha else None,
                processedSha256=None,
                originalSize=orig_sz,
                httpStatus=int(p["http_status"]) if p.get("http_status") is not None else None,
                errorMessage=str(p.get("error_message") or rec_status),
                sharpness=sharpness,
            )

        if not proc_sha:
            raise ReplayIntegrityError(
                f"Replay attached image event missing processed_sha256 for record '{ctx.record_id}' idx={image_index}."
            )
        proc_bytes, blob_mime = ctx.bundle.read_blob_verified(str(proc_sha))
        proc_mime = str(p.get("processed_mime") or blob_mime or ("image/jpeg" if fmt == "JPEG" else "image/png"))
        proc_sz_raw = p.get("processed_size")
        if not (isinstance(proc_sz_raw, list) and len(proc_sz_raw) == 2):
            raise ReplayIntegrityError(
                f"Replay attached image event missing processed_size for record '{ctx.record_id}' idx={image_index}."
            )
        proc_w, proc_h = int(proc_sz_raw[0]), int(proc_sz_raw[1])
        if sharpness_thumb_px is not None:
            try:
                with Image.open(io.BytesIO(proc_bytes)) as sent:
                    if (sent.size != (proc_w, proc_h) or sent.format != fmt or proc_w * proc_h > max_pixels
                            or proc_mime != Image.MIME[fmt]):
                        raise ReplayIntegrityError("Inconsistent processed visual image")
            except (OSError, ValueError) as exc:
                raise ReplayIntegrityError("Recorded processed image is undecodable") from exc
        encoded_b64 = base64.b64encode(proc_bytes).decode("ascii")
        reconstructed = PreparedImage(
            index=int(image_index),
            sourceRef=str(p.get("source_ref") or ref)[:200],
            dataUrl=f"data:{proc_mime};base64,{encoded_b64}",
            sha256=str(proc_sha),
            originalSize=orig_sz or (proc_w, proc_h),
            processedSize=(proc_w, proc_h),
            pixelArea=proc_w * proc_h,
            budgetMode=budget_mode,
            mimeType=proc_mime,
        )
        return ImageAcquireResult(
            status="attached",
            branch=rec_branch,
            prepared=reconstructed,
            rawSha256=str(raw_sha) if raw_sha else None,
            processedSha256=str(proc_sha),
            originalSize=orig_sz or (proc_w, proc_h),
            sharpness=sharpness,
        )

    # Live / Record path
    clean_ref = str(ref or "").strip()

    def _finish(
        *,
        status: str,
        branch: str,
        prepared: PreparedImage | None = None,
        raw_sha: str | None = None,
        raw_mime: str | None = None,
        raw_len: int = 0,
        proc_sha: str | None = None,
        proc_mime: str | None = None,
        proc_len: int = 0,
        orig_size: tuple[int, int] | None = None,
        proc_size: tuple[int, int] | None = None,
        http_status: int | None = None,
        error_type: str | None = None,
        error_message: str | None = None,
        sharpness: float | None = None,
    ) -> ImageAcquireResult:
        if ctx is not None and ctx.mode == "record":
            ctx.stage_event(
                event_kind="image",
                logical_call=logical_call,
                payload={
                    "image_index": int(image_index),
                    "source_ref": clean_ref[:500],
                    "status": status,
                    "branch": branch,
                    "http_status": http_status,
                    "error_type": error_type,
                    "error_message": error_message,
                    "raw_sha256": raw_sha,
                    "raw_mime": raw_mime,
                    "raw_len": int(raw_len),
                    "processed_sha256": proc_sha,
                    "processed_mime": proc_mime,
                    "processed_len": int(proc_len),
                    "original_size": [int(orig_size[0]), int(orig_size[1])] if orig_size else None,
                    "processed_size": [int(proc_size[0]), int(proc_size[1])] if proc_size else None,
                    "prep_params_hash": prep_params_hash,
                    "prep_params": prep_params,
                    **({"sharpness": sharpness, "ref_sha256": sha256_json(clean_ref)}
                       if sharpness_thumb_px is not None else {}),
                },
            )
        return ImageAcquireResult(
            status=status,
            branch=branch,
            prepared=prepared,
            rawSha256=raw_sha,
            processedSha256=proc_sha,
            originalSize=orig_size,
            httpStatus=http_status,
            errorMessage=error_message,
            sharpness=sharpness,
        )

    # 1. Fetch raw bytes
    try:
        raw_bytes = await load_image_bytes(clean_ref, http_client=http_client, timeout=timeout)
    except ReplayError:
        raise
    except (httpx.TimeoutException, TimeoutError) as exc:
        return _finish(
            status="download_timeout",
            branch=failure_branch,
            error_type="download_timeout",
            error_message=str(exc),
        )
    except httpx.HTTPStatusError as exc:
        sc = int(exc.response.status_code) if exc.response is not None else None
        return _finish(
            status="download_http_error",
            branch=failure_branch,
            http_status=sc,
            error_type="download_http_error",
            error_message=str(exc),
        )
    except httpx.HTTPError as exc:
        return _finish(
            status="download_transport_error",
            branch=failure_branch,
            error_type="download_transport_error",
            error_message=str(exc),
        )
    except FileNotFoundError as exc:
        return _finish(
            status="file_not_found",
            branch=failure_branch,
            error_type="file_not_found",
            error_message=str(exc),
        )
    except ValueError as exc:
        msg = str(exc)
        st = "download_too_large" if "exceeds max size" in msg else "download_transport_error"
        return _finish(status=st, branch=failure_branch, error_type=st, error_message=msg)
    except Exception as exc:
        return _finish(
            status="download_transport_error",
            branch=failure_branch,
            error_type=type(exc).__name__,
            error_message=str(exc),
        )

    if sharpness_thumb_px is not None and len(raw_bytes) > MAX_DOWNLOAD_BYTES:
        return _finish(status="download_too_large", branch=failure_branch, error_type="download_too_large")
    if not raw_bytes:
        return _finish(
            status="download_empty",
            branch=failure_branch,
            error_type="download_empty",
            error_message="Downloaded image response was empty (0 bytes).",
        )

    raw_mime = _detect_raw_mime(clean_ref, raw_bytes)
    raw_sha = sha256_bytes(raw_bytes)

    # Signed-input conflict guard (redesign Section 6 line 113)
    if expected_sha and raw_sha != expected_sha:
        raise ReplayInputConflictError(
            f"Fetched image bytes conflict with sealed input SHA-256 for ref '{clean_ref[:120]}': "
            f"expected={expected_sha}, fetched={raw_sha}."
        )

    if ctx is not None and ctx.mode == "record":
        ctx.stage_blob(raw_bytes, mime_type=raw_mime)

    # 2. Decode raw bytes (keep raw bytes recorded even if decoding fails!)
    try:
        rgb = decode_rgb_image(raw_bytes)
        sharpness = compute_sharpness_score(rgb, sharpness_thumb_px) if sharpness_thumb_px is not None else None
    except Exception as exc:
        return _finish(
            status="decode_error",
            branch=failure_branch,
            raw_sha=raw_sha,
            raw_mime=raw_mime,
            raw_len=len(raw_bytes),
            error_type="decode_error",
            error_message=str(exc),
        )

    orig_size = rgb.size
    # 3. Size gate check
    if min_short_edge_px > 0 and min(orig_size) < int(min_short_edge_px):
        return _finish(
            status="size_gate_skipped",
            branch="skipped" if sharpness_thumb_px is not None else failure_branch,
            sharpness=sharpness,
            raw_sha=raw_sha,
            raw_mime=raw_mime,
            raw_len=len(raw_bytes),
            orig_size=orig_size,
            error_type="size_gate_skipped",
            error_message=f"skipped_small_image({orig_size[0]}x{orig_size[1]})",
        )

    # 4. Encode processed bytes sent to model
    try:
        prep = encode_pil_image(
            rgb,
            index=image_index,
            source_ref=clean_ref[:200],
            budget_mode=budget_mode,
            max_pixels=max_pixels,
            min_pixels=min_pixels,
            output_format=fmt,
            jpeg_quality=jpeg_quality,
        )
    except (OSError, ValueError) as exc:
        return _finish(
            status="encode_error", branch=failure_branch, raw_sha=raw_sha, raw_mime=raw_mime,
            raw_len=len(raw_bytes), orig_size=orig_size, error_type="encode_error",
            error_message=str(exc), sharpness=sharpness,
        )
    proc_bytes = _decode_data_url(prep.dataUrl)
    proc_sha = prep.sha256
    if ctx is not None and ctx.mode == "record":
        ctx.stage_blob(proc_bytes, mime_type=prep.mimeType)

    return _finish(
        status="attached",
        branch="attached",
        prepared=prep,
        raw_sha=raw_sha,
        raw_mime=raw_mime,
        raw_len=len(raw_bytes),
        proc_sha=proc_sha,
        proc_mime=prep.mimeType,
        proc_len=len(proc_bytes),
        orig_size=prep.originalSize,
        proc_size=prep.processedSize,
        sharpness=sharpness,
    )


def compute_image_ref_fingerprint(ref: str) -> str:
    """Fast deterministic fingerprint for content-hash caching before full download."""
    clean = str(ref or "").strip()
    if clean.startswith("data:"):
        return hashlib.sha256(clean.encode("utf-8")).hexdigest()[:24]
    if clean.startswith("file://"):
        path = Path(unquote(urlparse(clean).path))
        if path.is_file():
            return hashlib.sha256(path.read_bytes()).hexdigest()[:24]
    elif not clean.startswith(("http://", "https://")):
        path = Path(clean).expanduser()
        if path.is_file():
            return hashlib.sha256(path.read_bytes()).hexdigest()[:24]
    return hashlib.sha256(clean.encode("utf-8")).hexdigest()[:24]


async def prepare_images(
    image_refs: list[str],
    *,
    budget_mode: Literal["standard", "ocr"] = "standard",
    image_budget: dict[str, Any] | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> tuple[list[PreparedImage], list[dict[str, Any]]]:
    """Load and preprocess up to maxImages images; returns (prepared, errors)."""
    cfg = image_budget or {}
    max_images = max(1, int(cfg.get("maxImages", 4)))
    standard_max = int(cfg.get("standardMaxPixels", 256 * 28 * 28))
    ocr_max = int(cfg.get("ocrMaxPixels", 1280 * 28 * 28))
    min_pixels = int(cfg.get("minPixels", 64 * 28 * 28))
    out_fmt = "JPEG" if str(cfg.get("format", "PNG")).upper() == "JPEG" else "PNG"
    jpeg_quality = int(cfg.get("jpegQuality", 90))

    prepared: list[PreparedImage] = []
    errors: list[dict[str, Any]] = []

    clean_refs = [str(r).strip() for r in image_refs if str(r or "").strip()][:max_images]
    max_px = ocr_max if budget_mode == "ocr" else standard_max
    active_ctx = get_active_replay_context()

    for idx, ref in enumerate(clean_refs):
        if active_ctx is not None:
            res = await acquire_and_prepare_image(
                ref,
                image_index=idx,
                http_client=http_client,
                budget_mode=budget_mode,
                max_pixels=max_px,
                min_pixels=min_pixels,
                min_short_edge_px=0,
                output_format=out_fmt,
                jpeg_quality=jpeg_quality,
                failure_branch="next_image",
            )
            if res.status == "attached" and res.prepared is not None:
                prepared.append(res.prepared)
            else:
                errors.append({"index": idx, "ref": ref[:200], "error": res.errorMessage or res.status})
            continue
        try:
            raw = await load_image_bytes(ref, http_client=http_client)
            item = preprocess_image_bytes(
                raw,
                index=idx,
                source_ref=ref[:200],
                budget_mode=budget_mode,
                standard_max_pixels=standard_max,
                ocr_max_pixels=ocr_max,
                min_pixels=min_pixels,
                output_format=out_fmt,
                jpeg_quality=jpeg_quality,
            )
            prepared.append(item)
        except ReplayError:
            raise
        except Exception as exc:
            errors.append({"index": idx, "ref": ref[:200], "error": str(exc)})
    return prepared, errors
