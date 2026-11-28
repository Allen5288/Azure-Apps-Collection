"""Blob trigger: an uploaded image becomes a thumbnail.

Fires when a blob lands in the input container (``%BLOB_CONTAINER_IN%``,
default ``images``). Reads the blob, resizes it with shared.images,
and writes ``<name>-thumb.jpg`` to the output container
(``%BLOB_CONTAINER_OUT%``, default ``thumbnails``).

The output is written with the storage SDK instead of an output
binding, because the thumbnail name is computed from the input
name (``photo.png`` -> ``photo-thumb.jpg``) and a binding path
cannot express that rename.

Environment variables (local.settings.json locally, app settings in
Azure — never commit the real values):
  STORAGE_CONNECTION, BLOB_CONTAINER_IN, BLOB_CONTAINER_OUT,
  THUMBNAIL_MAX_PX
"""

import logging
import os

import azure.functions as func
from azure.storage.blob import BlobServiceClient, ContentSettings

from shared.images import DEFAULT_MAX_PX, make_thumbnail, thumbnail_name


def _blob_service_client():
    return BlobServiceClient.from_connection_string(
        os.environ["STORAGE_CONNECTION"]
    )


def _upload_thumbnail(client, container, blob_name, data):
    blob = client.get_blob_client(container=container, blob=blob_name)
    blob.upload_blob(
        data,
        overwrite=True,
        content_settings=ContentSettings(content_type="image/jpeg"),
    )


def main(blob: func.InputStream) -> None:
    source_name = blob.name
    data = blob.read()
    if not data:
        logging.warning("Empty blob %s — nothing to thumbnail", source_name)
        return

    try:
        thumb = make_thumbnail(data, max_px=int(os.environ.get("THUMBNAIL_MAX_PX", DEFAULT_MAX_PX)))
    except ValueError:
        # Permanent failure: the bytes are not an image, and retrying
        # them five times will not make them one. Log and drop, the
        # same rule ProcessRegistration uses for a message that can
        # never succeed — a poison blob must not block the trigger.
        logging.error("Blob %s is not a decodable image — skipping", source_name)
        return

    out_name = thumbnail_name(source_name)
    # A storage failure propagates on purpose: the upload is
    # transient, the runtime retries it, and after the retries the
    # blob is dead-lettered to the poison queue instead of being
    # silently lost.
    _upload_thumbnail(
        _blob_service_client(),
        os.environ.get("BLOB_CONTAINER_OUT", "thumbnails"),
        out_name,
        thumb,
    )
    logging.info(
        "Thumbnail written: %s (%d bytes) -> %s (%d bytes)",
        source_name, len(data), out_name, len(thumb),
    )
