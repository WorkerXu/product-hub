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


def decode_rgb_image(raw_bytes: bytes) -> Image.Image:
    """Decode raw image bytes with EXIF transpose and solid white RGB alpha compositing."""
    with Image.open(io.BytesIO(raw_bytes)) as source:
        transposed = ImageOps.exif_transpose(source)
        rgba = transposed.convert("RGBA")
        background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        return Image.alpha_composite(background, rgba).convert("RGB")


def compute_sharpness_score(image: Image.Image) -> float:
    """Fast pure-Pillow edge-variance sharpness metric on a normalized 256px grayscale view."""
    thumb = image.convert("L")
    thumb.thumbnail((256, 256), Image.Resampling.BILINEAR)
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


def _srgb_to_lab(r: int, g: int, b: int) -> tuple[float, float, float]:
    """Pure-Python sRGB (0..255) -> CIE L*a*b* (D65) conversion."""
    def _lin(c: float) -> float:
        c /= 255.0
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    rl, gl, bl = _lin(float(r)), _lin(float(g)), _lin(float(b))
    x = (0.4124564 * rl + 0.3575761 * gl + 0.1804375 * bl) / 0.95047
    y = (0.2126729 * rl + 0.7151522 * gl + 0.0721750 * bl) / 1.00000
    z = (0.0193339 * rl + 0.1191920 * gl + 0.9503041 * bl) / 1.08883

    def _f(t: float) -> float:
        return t ** (1.0 / 3.0) if t > 0.008856 else (7.787 * t) + (16.0 / 116.0)

    fx, fy, fz = _f(x), _f(y), _f(z)
    return 116.0 * fy - 16.0, 500.0 * (fx - fy), 200.0 * (fy - fz)


def analyze_roi_photometry(image: Image.Image) -> dict[str, Any]:
    """Simple, generic CIE L*a*b* photometric check separating specular glare from diffuse bimodal color zones."""
    thumb = image.convert("RGB")
    thumb.thumbnail((80, 80), Image.Resampling.BILINEAR)
    pixels = list(thumb.getdata())
    total_fg = 0
    specular_px = 0
    diffuse_cnt = 0
    achromatic_labs: list[tuple[float, float, float]] = []
    warm_chroma_labs: list[tuple[float, float, float]] = []

    for r, g, b in pixels:
        if r >= 245 and g >= 245 and b >= 245:
            continue
        total_fg += 1
        l_s, a_s, b_s = _srgb_to_lab(r, g, b)
        chroma = math.hypot(a_s, b_s)
        if l_s > 88.0:
            specular_px += 1
            continue
        if 25.0 <= l_s <= 86.0:
            diffuse_cnt += 1
            if chroma < 11.0:
                achromatic_labs.append((l_s, a_s, b_s))
            elif chroma >= 15.0 and b_s >= 7.0:
                warm_chroma_labs.append((l_s, a_s, b_s))

    n_diff = max(1, diffuse_cnt)
    achrom_ratio = len(achromatic_labs) / float(n_diff)
    warm_ratio = len(warm_chroma_labs) / float(n_diff)
    delta_e = 0.0
    if achromatic_labs and warm_chroma_labs:
        al = sum(p[0] for p in achromatic_labs) / len(achromatic_labs)
        aa = sum(p[1] for p in achromatic_labs) / len(achromatic_labs)
        ab = sum(p[2] for p in achromatic_labs) / len(achromatic_labs)
        wl = sum(p[0] for p in warm_chroma_labs) / len(warm_chroma_labs)
        wa = sum(p[1] for p in warm_chroma_labs) / len(warm_chroma_labs)
        wb = sum(p[2] for p in warm_chroma_labs) / len(warm_chroma_labs)
        delta_e = math.sqrt((al - wl) ** 2 + (aa - wa) ** 2 + (ab - wb) ** 2)

    has_bimodal_tone = bool(
        diffuse_cnt >= 80
        and achrom_ratio >= 0.10
        and warm_ratio >= 0.10
        and delta_e >= 15.0
    )
    return {
        "foregroundPixels": total_fg,
        "diffusePixels": diffuse_cnt,
        "specularRatio": round(specular_px / float(max(1, total_fg)), 4),
        "achromaticDiffuseRatio": round(achrom_ratio, 4),
        "warmChromaDiffuseRatio": round(warm_ratio, 4),
        "bimodalDeltaE": round(delta_e, 2),
        "hasBimodalMaterialTone": has_bimodal_tone,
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
