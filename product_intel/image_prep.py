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
from PIL import Image, ImageOps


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
    with Image.open(io.BytesIO(raw_bytes)) as source:
        transposed = ImageOps.exif_transpose(source)
        original_size = transposed.size
        rgba = transposed.convert("RGBA")
        background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        rgb = Image.alpha_composite(background, rgba).convert("RGB")

    max_pixels = ocr_max_pixels if budget_mode == "ocr" else standard_max_pixels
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
    for idx, ref in enumerate(clean_refs):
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
        except Exception as exc:
            errors.append({"index": idx, "ref": ref[:200], "error": str(exc)})
    return prepared, errors
