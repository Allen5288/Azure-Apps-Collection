"""Tests for shared.images — the pure resize logic.

No Azure, no storage account, no function host: the sample images
are generated with Pillow itself, so no binary fixture is committed.
Run: python -m pytest tests/ -q
"""

import io

import pytest
from PIL import Image

from shared.images import make_thumbnail, thumbnail_name


def sample_image(width, height, fmt="PNG", colour="red"):
    buf = io.BytesIO()
    Image.new("RGB", (width, height), colour).save(buf, format=fmt)
    return buf.getvalue()


def image_size(data):
    with Image.open(io.BytesIO(data)) as img:
        return img.size, img.format


def test_large_photo_is_resized_and_keeps_aspect_ratio():
    thumb = make_thumbnail(sample_image(800, 600), max_px=256)
    (width, height), fmt = image_size(thumb)
    assert (width, height) == (256, 192)
    assert fmt == "JPEG"


def test_small_image_is_never_upscaled():
    thumb = make_thumbnail(sample_image(100, 80), max_px=256)
    (width, height), _fmt = image_size(thumb)
    assert (width, height) == (100, 80)


def test_png_input_becomes_jpeg_output():
    thumb = make_thumbnail(sample_image(400, 400, fmt="PNG"), max_px=256)
    _size, fmt = image_size(thumb)
    assert fmt == "JPEG"


def test_transparent_png_becomes_rgb_jpeg():
    buf = io.BytesIO()
    Image.new("RGBA", (400, 400), (255, 0, 0, 128)).save(buf, format="PNG")
    thumb = make_thumbnail(buf.getvalue(), max_px=256)
    with Image.open(io.BytesIO(thumb)) as img:
        assert img.mode == "RGB"


def test_non_image_bytes_raise_value_error():
    with pytest.raises(ValueError, match="not a decodable image"):
        make_thumbnail(b"this is not an image at all")


def test_truncated_image_raises_value_error():
    good = sample_image(400, 400, fmt="JPEG")
    with pytest.raises(ValueError, match="not a decodable image"):
        make_thumbnail(good[:20])


@pytest.mark.parametrize("blob_name,expected", [
    ("photo.png", "photo-thumb.jpg"),
    ("photo.jpg", "photo-thumb.jpg"),
    ("uploads/2026/photo.webp", "uploads/2026/photo-thumb.jpg"),
    ("noext", "noext-thumb.jpg"),
])
def test_thumbnail_name(blob_name, expected):
    assert thumbnail_name(blob_name) == expected
