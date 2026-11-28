"""Image resizing for the thumbnail pipeline.

Pure Python + Pillow — no Azure imports, so the resize rules are
testable without a storage account, a function host, or any cloud
credentials. The function (CreateThumbnail) only does I/O: read
the blob, call make_thumbnail, write the result back.
"""

from __future__ import annotations

import io
import os

from PIL import Image, UnidentifiedImageError

DEFAULT_MAX_PX = 256
DEFAULT_JPEG_QUALITY = 85


def thumbnail_name(blob_name: str) -> str:
    """Name of the thumbnail for an uploaded blob.

    ``photo.png`` -> ``photo-thumb.jpg``; a folder prefix is kept,
    so ``uploads/2026/photo.webp`` -> ``uploads/2026/photo-thumb.jpg``.
    The output is always JPEG (see make_thumbnail), so the extension
    changes even when the input was a PNG or WebP.
    """
    parts = blob_name.split("/")
    stem, _ext = os.path.splitext(parts[-1])
    parts[-1] = f"{stem}-thumb.jpg"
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
    try:
        with Image.open(io.BytesIO(image_bytes)) as image:
            image.load()
            image = image.convert("RGB")
            image.thumbnail((max_px, max_px), Image.LANCZOS)
            out = io.BytesIO()
            image.save(out, format="JPEG", quality=quality)
            return out.getvalue()
    except (UnidentifiedImageError, OSError) as exc:
        raise ValueError(f"not a decodable image: {exc}") from exc
