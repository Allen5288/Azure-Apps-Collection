"""Tests for shared.images — the pure resize logic.

No Azure, no storage account, no function host: the sample images
are generated with Pillow itself, so no binary fixture is committed.
Run: python -m pytest tests/ -q
"""

import io

import pytest
from PIL import Image

from shared.images import (
    SIZES,
    make_thumbnail,
    make_thumbnails,
    sizes_for,
    thumbnail_name,
)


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


def test_sizes_for_derives_small_and_large_from_medium():
    assert sizes_for(256) == {"small": 128, "medium": 256, "large": 512}
    assert sizes_for(200) == {"small": 100, "medium": 200, "large": 400}
    assert SIZES == sizes_for(256)


@pytest.mark.parametrize("label,expected", [
    ("small", "photo-thumb-small.jpg"),
    ("medium", "photo-thumb.jpg"),
    ("large", "photo-thumb-large.jpg"),
])
def test_thumbnail_name_per_size(label, expected):
    assert thumbnail_name("photo.png", label) == expected


def test_thumbnail_name_keeps_folder_prefix_per_size():
    assert (
        thumbnail_name("uploads/2026/photo.webp", "small")
        == "uploads/2026/photo-thumb-small.jpg"
    )


def test_make_thumbnails_returns_one_jpeg_per_size():
    thumbs = make_thumbnails(sample_image(1024, 768))
    assert set(thumbs) == {"small", "medium", "large"}
    assert image_size(thumbs["small"])[0] == (128, 96)
    assert image_size(thumbs["medium"])[0] == (256, 192)
    assert image_size(thumbs["large"])[0] == (512, 384)
    assert all(image_size(data)[1] == "JPEG" for data in thumbs.values())


def test_make_thumbnails_resizes_from_the_original_not_each_other():
    # A 1024 px original at "large" is 512 px — if large were
    # resized from the 128 px small, it could never exceed 128 px.
    thumbs = make_thumbnails(sample_image(1024, 768))
    assert image_size(thumbs["large"])[0] == (512, 384)


def test_make_thumbnails_never_upscales_a_small_image():
    thumbs = make_thumbnails(sample_image(100, 80))
    assert all(image_size(data)[0] == (100, 80) for data in thumbs.values())


def test_make_thumbnails_rejects_bad_bytes():
    with pytest.raises(ValueError, match="not a decodable image"):
        make_thumbnails(b"this is not an image at all")
