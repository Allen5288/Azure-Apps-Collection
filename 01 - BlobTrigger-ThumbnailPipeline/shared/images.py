"""Image resizing for the thumbnail pipeline.

Pure Python + Pillow — no Azure imports, so the resize rules are
testable without a storage account, a function host, or any cloud
credentials. The function (CreateThumbnail) only does I/O: read
the blob, call make_thumbnails, write the results back.
"""

from __future__ import annotations

import io
import os

from PIL import Image, UnidentifiedImageError

DEFAULT_MAX_PX = 256
DEFAULT_JPEG_QUALITY = 85

# One upload, three sizes: the frontend picks per layout instead of
# stretching one thumbnail. "medium" is the 256 px size from day 1,
# so the old name (photo-thumb.jpg) keeps working for existing
# consumers — it is the medium size, not a fourth size.
SIZES: dict[str, int] = {
    "small": 128,
    "medium": 256,
    "large": 512,
}


def sizes_for(medium_px: int = DEFAULT_MAX_PX) -> dict[str, int]:
    """The three sizes for a given medium size.

    Small is half the medium, large is double it, so the
    THUMBNAIL_MAX_PX setting from day 1 still means something: it
    sets the medium size, and the other two follow. Halving and
    doubling keep the aspect-ratio rules in one place.
    """
    return {
        "small": medium_px // 2,
        "medium": medium_px,
        "large": medium_px * 2,
    }


def thumbnail_name(blob_name: str, size_label: str = "medium") -> str:
    """Name of the thumbnail for an uploaded blob, for one size.

    ``photo.png`` -> ``photo-thumb.jpg`` (medium, the day-1 name);
    ``photo.png`` + ``"small"`` -> ``photo-thumb-small.jpg``. A
    folder prefix is kept, so ``uploads/2026/photo.webp`` ->
    ``uploads/2026/photo-thumb-large.jpg``. The output is always
    JPEG (see make_thumbnail), so the extension changes even when
    the input was a PNG or WebP.
    """
    parts = blob_name.split("/")
    stem, _ext = os.path.splitext(parts[-1])
    suffix = "" if size_label == "medium" else f"-{size_label}"
    parts[-1] = f"{stem}-thumb{suffix}.jpg"
    return "/".join(parts)


def make_thumbnail(
    image_bytes: bytes,
    max_px: int = DEFAULT_MAX_PX,
    quality: int = DEFAULT_JPEG_QUALITY,
) -> bytes:
    """Resize an image to fit inside a max_px x max_px box, as JPEG.

    - Aspect ratio is preserved; a 800x600 image at 256 becomes
      256x192, not 256x256.
    - Small images are never upscaled: a 100x80 input stays 100x80.
      Upscaling invents pixels and makes a blurry thumbnail nobody
      asked for.
    - The output is always JPEG (RGB), whatever the input format
      was — one format for every consumer, and JPEG is smaller than
      PNG for photos.
    - Raises ValueError for bytes that are not a decodable image.
      The caller decides whether that is permanent (drop it) or
      transient (retry); see CreateThumbnail.
    """
    Image.MAX_IMAGE_PIXELS = 25_000_000
    try:
        with Image.open(io.BytesIO(image_bytes)) as image:
            image.load()
            image = image.convert("RGB")
            image.thumbnail((max_px, max_px), Image.LANCZOS)
            out = io.BytesIO()
            image.save(out, format="JPEG", quality=quality)
            return out.getvalue()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ValueError(f"not a decodable image: {exc}") from exc


def make_thumbnails(
    image_bytes: bytes,
    sizes: dict[str, int] = SIZES,
    quality: int = DEFAULT_JPEG_QUALITY,
) -> dict[str, bytes]:
    """Resize one image to every size in ``sizes``.

    Returns ``{label: jpeg_bytes}`` — ``{"small": ..., "medium": ...,
    "large": ...}`` by default. The image is decoded once and each
    size is resized from the decoded original, not from the previous
    size: resizing a 128 px thumbnail up to 512 px would invent
    pixels, the same upscaling mistake make_thumbnail refuses for a
    single size. A small input stays small at every size — a 100x80
    original is 100x80 in all three outputs, because no size
    upscales.

    Raises ValueError for bytes that are not a decodable image,
    exactly like make_thumbnail — the caller handles it the same way.
    """
    Image.MAX_IMAGE_PIXELS = 25_000_000
    try:
        with Image.open(io.BytesIO(image_bytes)) as image:
            image.load()
            image = image.convert("RGB")
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ValueError(f"not a decodable image: {exc}") from exc
    return {
        label: _resize_from(image, max_px, quality)
        for label, max_px in sizes.items()
    }


def _resize_from(image: Image.Image, max_px: int, quality: int) -> bytes:
    """Resize an already-decoded RGB image to one size, as JPEG."""
    resized = image.copy()
    resized.thumbnail((max_px, max_px), Image.LANCZOS)
    out = io.BytesIO()
    resized.save(out, format="JPEG", quality=quality)
    return out.getvalue()
