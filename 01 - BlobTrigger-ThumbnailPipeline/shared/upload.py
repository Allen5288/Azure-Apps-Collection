"""Upload validation for the thumbnail pipeline.

Pure Python + Pillow — no Azure imports, so the rules are testable
without a storage account, a function host, or any cloud
credentials. The HTTP function (UploadImage) only does I/O: read
the request, call validate_upload, write the blob. Every rejection
here is permanent (a bad name, a wrong type, an undecodable file
will not become valid on retry), so the function answers 4xx and
never writes the blob — the pipeline's poison-blob rule, applied
at the door instead of after the upload.
"""

from __future__ import annotations

import io
import re

from PIL import Image, UnidentifiedImageError

# 5 MiB. A phone photo is 2–4 MiB; a thumbnail source never needs
# to be bigger, and the cap stops one upload from filling the
# container (or the function's memory) by accident.
MAX_UPLOAD_BYTES = 5 * 1024 * 1024

# The formats the pipeline can thumbnail. GIF is left out on
# purpose: make_thumbnail converts to a single JPEG frame, so an
# animated GIF would silently lose its animation — reject it and
# say so, instead of returning a still and calling it a thumbnail.
ALLOWED_CONTENT_TYPES = {"image/jpeg", "image/png", "image/webp"}

# Blob names may keep a folder prefix (uploads/2026/photo.png),
# like thumbnail_name does — but a name must never escape the
# container. ".." and backslashes are rejected, not cleaned: a
# name that needs cleaning is a name the caller got wrong.
_UNSAFE_NAME = re.compile(r"(^|/)\.\.(/|$)|\\")


def safe_blob_name(name: str | None) -> str | None:
    """The blob name to store, or None when the name is unusable.

    Returns None for a missing, empty, absolute, or escaping name.
    A leading slash is stripped (a caller pasting a path, not an
    attack); anything else unsafe is rejected outright.
    """
    if not name or not isinstance(name, str):
        return None
    cleaned = name.strip().lstrip("/")
    if not cleaned or _UNSAFE_NAME.search(cleaned):
        return None
    if any(ord(ch) < 32 for ch in cleaned):
        return None
    return cleaned


def is_decodable_image(data: bytes) -> bool:
    """True when Pillow can decode the bytes as an image within pixel limits."""
    Image.MAX_IMAGE_PIXELS = 25_000_000
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.load()
        return True
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        return False


def validate_upload(
    name: str | None, content_type: str | None, data: bytes | None
) -> tuple[str | None, dict | None]:
    """Validate an upload, in the order a caller can fix it.

    Returns (clean_name, None) when the upload is fine, or
    (None, {"status": int, "code": str, "message": str}) when it
    is not. The status is the HTTP status UploadImage answers
    with; the code is the one public error shape the rest of the
    collection uses (see the InventoryApi 2.14 practice).
    """
    clean_name = safe_blob_name(name)
    if clean_name is None:
        return None, {
            "status": 400,
            "code": "VALIDATION_FAILED",
            "message": "a blob name is required (query ?name=photo.png), "
            "without .. or backslashes",
        }
    if not content_type or content_type.split(";")[0].strip().lower() not in ALLOWED_CONTENT_TYPES:
        return None, {
            "status": 415,
            "code": "UNSUPPORTED_MEDIA_TYPE",
            "message": "content type must be image/jpeg, image/png or image/webp",
        }
    if not data:
        return None, {
            "status": 400,
            "code": "VALIDATION_FAILED",
            "message": "the request body is empty — send the image bytes",
        }
    if len(data) > MAX_UPLOAD_BYTES:
        return None, {
            "status": 413,
            "code": "PAYLOAD_TOO_LARGE",
            "message": f"image is {len(data)} bytes — the limit is "
            f"{MAX_UPLOAD_BYTES} bytes (5 MiB)",
        }
    if not is_decodable_image(data):
        return None, {
            "status": 422,
            "code": "UNPROCESSABLE_IMAGE",
            "message": "the bytes are not a decodable image",
        }
    return clean_name, None
