"""Tests for UploadImage.main and shared.upload — the door, not the resize.

The resize itself is covered in test_images.py and the trigger in
test_thumbnail_function.py. These tests prove the HTTP endpoint
validates before it writes (name, type, size, decodable bytes),
writes a valid upload to the right container with the right content
type, and names the thumbnails that will appear. Azure SDK calls
are faked; nothing here touches a storage account.
"""

import io
import importlib.util
import json
import os
import sys

import pytest
from PIL import Image

# The function lives in UploadImage/__init__.py and imports
# `shared.*` — put the pipeline root on the path first, the way
# the function host does.
PIPELINE_ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.abspath(PIPELINE_ROOT))

import azure.functions as func  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "upload_image",
    os.path.join(os.path.dirname(__file__), "..", "UploadImage", "__init__.py"),
)
fn = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fn)

from shared.upload import MAX_UPLOAD_BYTES  # noqa: E402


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
    monkeypatch.setenv("BLOB_CONTAINER_IN", "images")
    return service


def sample_png(width=800, height=600):
    buf = io.BytesIO()
    Image.new("RGB", (width, height), "blue").save(buf, format="PNG")
    return buf.getvalue()


def make_request(name="photo.png", content_type="image/png", body=None):
    return func.HttpRequest(
        method="POST",
        url=f"/api/upload?name={name}" if name else "/api/upload",
        headers={"Content-Type": content_type} if content_type else {},
        params={"name": name} if name else {},
        body=body if body is not None else sample_png(),
    )


def test_valid_upload_returns_201_with_thumbnail_names(fake_storage):
    response = fn.main(make_request())
    assert response.status_code == 201
    payload = json.loads(response.get_body())
    assert payload["blob"] == "photo.png"
    assert payload["container"] == "images"
    assert payload["status"] == "queued"
    assert payload["thumbnails"] == [
        "photo-thumb-small.jpg",
        "photo-thumb.jpg",
        "photo-thumb-large.jpg",
    ]
    assert fake_storage.calls == [("images", "photo.png")]
    assert fake_storage.blob.uploads[0]["content_type"] == "image/png"


def test_folder_prefix_is_kept(fake_storage):
    response = fn.main(make_request(name="uploads/2026/photo.png"))
    assert response.status_code == 201
    assert json.loads(response.get_body())["blob"] == "uploads/2026/photo.png"
    assert fake_storage.calls == [("images", "uploads/2026/photo.png")]


def test_missing_name_is_400_and_writes_nothing(fake_storage):
    response = fn.main(make_request(name=None))
    assert response.status_code == 400
    assert json.loads(response.get_body())["code"] == "VALIDATION_FAILED"
    assert fake_storage.calls == []


def test_escaping_name_is_400(fake_storage):
    response = fn.main(make_request(name="../secret.png"))
    assert response.status_code == 400
    assert fake_storage.calls == []


def test_unsupported_type_is_415(fake_storage):
    response = fn.main(make_request(content_type="application/pdf"))
    assert response.status_code == 415
    assert json.loads(response.get_body())["code"] == "UNSUPPORTED_MEDIA_TYPE"
    assert fake_storage.calls == []


def test_oversize_upload_is_413(fake_storage):
    response = fn.main(make_request(body=b"x" * (MAX_UPLOAD_BYTES + 1)))
    assert response.status_code == 413
    assert json.loads(response.get_body())["code"] == "PAYLOAD_TOO_LARGE"
    assert fake_storage.calls == []


def test_undecodable_bytes_are_422(fake_storage):
    response = fn.main(make_request(body=b"not an image"))
    assert response.status_code == 422
    assert json.loads(response.get_body())["code"] == "UNPROCESSABLE_IMAGE"
    assert fake_storage.calls == []
