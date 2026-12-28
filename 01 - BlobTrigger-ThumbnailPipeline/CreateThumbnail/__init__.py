"""Blob trigger: an uploaded image becomes three thumbnails.

Fires when a blob lands in the input container (``%BLOB_CONTAINER_IN%``,
default ``images``). Reads the blob, resizes it with shared.images,
and writes one thumbnail per size (small 128, medium 256, large 512)
to the output container (``%BLOB_CONTAINER_OUT%``, default
``thumbnails``).

The output is written with the storage SDK instead of an output
binding, because the thumbnail name is computed from the input
name (``photo.png`` -> ``photo-thumb.jpg``) and a binding path
cannot express that rename. Each thumbnail carries blob metadata
(``source_blob``, ``size_label``, ``max_px``) so the frontend — or
a later cleanup job — can tell which original a thumbnail came
from and which size it is without parsing the name.

Environment variables (local.settings.json locally, app settings in
Azure — never commit the real values):
  STORAGE_CONNECTION, BLOB_CONTAINER_IN, BLOB_CONTAINER_OUT,
  THUMBNAIL_MAX_PX (the medium size; small is half of it and
  large is double it — see shared.images.sizes_for)
"""

import logging
import os

import azure.functions as func
from azure.storage.blob import BlobServiceClient, ContentSettings
from shared.images import (
    DEFAULT_MAX_PX,
    make_thumbnails,
    sizes_for,
    thumbnail_name,
)

logger = logging.getLogger(__name__)

_blob_client_cache = {}


def _blob_service_client():
    conn = os.environ["STORAGE_CONNECTION"]
    client = _blob_client_cache.get(conn)
    if client is None:
        client = BlobServiceClient.from_connection_string(conn)
        _blob_client_cache[conn] = client
    return client


def _upload_thumbnail(client, container, blob_name, data, metadata):
    blob = client.get_blob_client(container=container, blob=blob_name)
    blob.upload_blob(
        data,
        overwrite=True,
        content_settings=ContentSettings(content_type="image/jpeg"),
        metadata=metadata,
    )


def main(blob: func.InputStream) -> None:
    source_name = blob.name
    data = blob.read()
    if not data:
        logger.warning("Empty blob %s — nothing to thumbnail", source_name)
        return

    medium_px = int(os.environ.get("THUMBNAIL_MAX_PX", DEFAULT_MAX_PX))
    sizes = sizes_for(medium_px)
    try:
        thumbs = make_thumbnails(data, sizes)
    except ValueError:
        # Permanent failure: the bytes are not an image, and retrying
        # them five times will not make them one. Log and drop, the
        # same rule ProcessRegistration uses for a message that can
        # never succeed — a poison blob must not block the trigger.
        logger.error("Blob %s is not a decodable image — skipping", source_name)
        return

    # A storage failure propagates on purpose: the upload is
    # transient, the runtime retries it, and after the retries the
    # blob is dead-lettered to the poison queue instead of being
    # silently lost. One size failing does not stop the others from
    # being attempted first — the sizes are independent outputs,
    # and a retry of the whole function re-writes the same bytes
    # to the same names (overwrite=True), so a duplicate delivery
    # still changes nothing.
    client = _blob_service_client()
    out_container = os.environ.get("BLOB_CONTAINER_OUT", "thumbnails")
    for label, max_px in sizes.items():
        out_name = thumbnail_name(source_name, label)
        _upload_thumbnail(
            client,
            out_container,
            out_name,
            thumbs[label],
            metadata={
                "source_blob": source_name,
                "size_label": label,
                "max_px": str(max_px),
            },
        )
    logger.info(
        "Thumbnails written: %s (%d bytes) -> %s (%s)",
        source_name,
        len(data),
        out_container,
        ", ".join(thumbnail_name(source_name, label) for label in sizes),
    )
