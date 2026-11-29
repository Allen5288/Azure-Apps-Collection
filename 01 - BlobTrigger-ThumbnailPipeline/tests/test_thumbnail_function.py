"""Tests for CreateThumbnail.main — the trigger wiring, not the resize.

The resize itself is covered in test_images.py. These tests prove
the function reads the blob, writes one thumbnail per size to the
right container under the right names with the right metadata, and
drops an undecodable blob instead of retrying it forever. Azure SDK
calls are faked; nothing here touches a storage account.
"""

import io
import importlib.util
import os

import pytest
from PIL import Image

# CreateThumbnail/__init__.py is a function module, not importable by
# its dunder name — load it from its file path instead.
_spec = importlib.util.spec_from_file_location(
    "create_thumbnail",
    os.path.join(os.path.dirname(__file__), "..", "CreateThumbnail", "__init__.py"),
)
fn = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fn)


class FakeInputStream:
    """Stands in for azure.functions.InputStream: .name + .read()."""

    def __init__(self, name, data):
        self.name = name
        self._data = data

    def read(self):
        return self._data


class FakeBlobClient:
    def __init__(self):
        self.uploads = []

    def upload_blob(self, data, overwrite, content_settings, metadata=None):
        self.uploads.append({
            "data": data,
            "overwrite": overwrite,
            "content_type": content_settings.content_type,
            "metadata": metadata,
        })


class FakeServiceClient:
    def __init__(self):
        self.blob = FakeBlobClient()
        self.calls = []

    def get_blob_client(self, container, blob):
        self.calls.append((container, blob))
        return self.blob


@pytest.fixture
def fake_storage(monkeypatch):
    service = FakeServiceClient()
    monkeypatch.setattr(fn, "_blob_service_client", lambda: service)
    monkeypatch.setenv("STORAGE_CONNECTION", "fake-connection-string")
    monkeypatch.setenv("BLOB_CONTAINER_OUT", "thumbnails")
    monkeypatch.delenv("THUMBNAIL_MAX_PX", raising=False)
    return service


def sample_png(width=800, height=600):
    buf = io.BytesIO()
    Image.new("RGB", (width, height), "blue").save(buf, format="PNG")
    return buf.getvalue()


def test_uploads_three_thumbnails_to_output_container(fake_storage):
    fn.main(FakeInputStream("photo.png", sample_png()))
    assert fake_storage.calls == [
        ("thumbnails", "photo-thumb-small.jpg"),
        ("thumbnails", "photo-thumb.jpg"),
        ("thumbnails", "photo-thumb-large.jpg"),
    ]
    uploads = fake_storage.blob.uploads
    assert len(uploads) == 3
    assert all(u["overwrite"] is True for u in uploads)
    assert all(u["content_type"] == "image/jpeg" for u in uploads)
    sizes = {
        Image.open(io.BytesIO(u["data"])).size: u["metadata"]["size_label"]
        for u in uploads
    }
    assert sizes == {(128, 96): "small", (256, 192): "medium", (512, 384): "large"}


def test_thumbnail_metadata_names_source_and_size(fake_storage):
    fn.main(FakeInputStream("photo.png", sample_png()))
    by_label = {
        u["metadata"]["size_label"]: u["metadata"]
        for u in fake_storage.blob.uploads
    }
    assert by_label["small"] == {
        "source_blob": "photo.png",
        "size_label": "small",
        "max_px": "128",
    }
    assert by_label["medium"]["max_px"] == "256"
    assert by_label["large"]["max_px"] == "512"
    assert all(
        meta["source_blob"] == "photo.png" for meta in by_label.values()
    )


def test_folder_prefix_is_kept_in_thumbnail_names(fake_storage):
    fn.main(FakeInputStream("uploads/2026/photo.png", sample_png()))
    assert fake_storage.calls == [
        ("thumbnails", "uploads/2026/photo-thumb-small.jpg"),
        ("thumbnails", "uploads/2026/photo-thumb.jpg"),
        ("thumbnails", "uploads/2026/photo-thumb-large.jpg"),
    ]


def test_thumbnail_max_px_env_sets_the_medium_size(fake_storage, monkeypatch):
    monkeypatch.setenv("THUMBNAIL_MAX_PX", "200")
    fn.main(FakeInputStream("photo.png", sample_png()))
    by_label = {
        u["metadata"]["size_label"]: u["metadata"]
        for u in fake_storage.blob.uploads
    }
    assert by_label["small"]["max_px"] == "100"
    assert by_label["medium"]["max_px"] == "200"
    assert by_label["large"]["max_px"] == "400"


def test_undecodable_blob_is_dropped_not_uploaded(fake_storage):
    fn.main(FakeInputStream("broken.png", b"not an image"))
    assert fake_storage.calls == []
    assert fake_storage.blob.uploads == []


def test_empty_blob_is_skipped(fake_storage):
    fn.main(FakeInputStream("empty.png", b""))
    assert fake_storage.calls == []
