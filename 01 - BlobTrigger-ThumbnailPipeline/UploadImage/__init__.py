"""HTTP upload in front of the thumbnail pipeline.

POST /api/upload?name=photo.png with the image bytes as the body
and Content-Type image/jpeg, image/png or image/webp. The upload
is validated (see shared.upload) and written to the input container
(``%BLOB_CONTAINER_IN%``, default ``images``); CreateThumbnail
then makes the three sizes, as before. The response names the
thumbnails that will appear — the names are deterministic
(shared.images.thumbnail_name), so the frontend can show them
before the trigger has run.

Why an HTTP endpoint instead of a SAS token: a SAS token hands the
caller a key to the container, and anyone with the token can list
and overwrite blobs until it expires. The endpoint keeps the key
server-side, validates every upload, and returns a plain answer —
the browser never sees a storage key. A SAS flow is still the
right call for a trusted uploader moving gigabytes; for a browser
form uploading one photo at a time, this endpoint is the smaller
attack surface.

Environment variables (local.settings.json locally, app settings in
Azure — never commit the real values):
  STORAGE_CONNECTION, BLOB_CONTAINER_IN,
  MAX_UPLOAD_BYTES is fixed at 5 MiB in shared.upload (a photo
  never needs more; raise it there, with a reason, not here).
"""

import json
import logging
import os

import azure.functions as func
from azure.storage.blob import BlobServiceClient, ContentSettings
from shared.images import SIZES, thumbnail_name
from shared.upload import validate_upload

logger = logging.getLogger(__name__)

_blob_client_cache = {}


def _blob_service_client():
    conn = os.environ["STORAGE_CONNECTION"]
    client = _blob_client_cache.get(conn)
    if client is None:
        client = BlobServiceClient.from_connection_string(conn)
        _blob_client_cache[conn] = client
    return client


def _error(status: int, code: str, message: str) -> func.HttpResponse:
    return func.HttpResponse(
        json.dumps({"code": code, "message": message}),
        status_code=status,
        mimetype="application/json",
    )


def main(req: func.HttpRequest) -> func.HttpResponse:
    name = req.params.get("name") or req.headers.get("X-Blob-Name")
    content_type = req.headers.get("Content-Type")
    try:
        data = req.get_body()
    except ValueError:
        return _error(400, "VALIDATION_FAILED", "the request body could not be read")

    clean_name, error = validate_upload(name, content_type, data)
    if error is not None:
        return _error(error["status"], error["code"], error["message"])

    # The upload is the one write that must not silently fail: a
    # storage failure propagates, the runtime retries it, and after
    # the retries the request is a 500 the caller can retry — the
    # same transient/permanent split CreateThumbnail uses for bad
    # bytes, applied at the door instead of after the upload.
    client = _blob_service_client()
    container = os.environ.get("BLOB_CONTAINER_IN", "images")
    blob = client.get_blob_client(container=container, blob=clean_name)
    blob.upload_blob(
        data,
        overwrite=True,
        content_settings=ContentSettings(content_type=content_type.split(";")[0].strip().lower()),
    )
    logger.info("Upload received: %s (%d bytes) -> %s", clean_name, len(data), container)
    return func.HttpResponse(
        json.dumps(
            {
                "blob": clean_name,
                "container": container,
                "status": "queued",
                "thumbnails": [
                    thumbnail_name(clean_name, label) for label in SIZES
                ],
            }
        ),
        status_code=201,
        mimetype="application/json",
    )
