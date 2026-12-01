"""Poison-blob report: find uploads the thumbnail pipeline skipped.

The CreateThumbnail function logs a bad blob and drops it — a blob
that is not a decodable image is a permanent failure, and retrying
it five times will not make it an image. Dropping it is the right
call, but a dropped blob is invisible: nobody knows the upload
failed, and the customer who uploaded it hears nothing. This report
makes the invisible visible.

It scans the `images` container and lists every blob that has no
medium thumbnail in the `thumbnails` container after a grace period
(default 60 minutes — a fresh upload may still be processing). A
blob on this list is one of two things: a bad upload the function
dropped (check the function logs for "not a decodable image"), or a
blob the pipeline never saw (the trigger missed it, or the function
is down). Either way it is a blob a human needs to look at.

The report never deletes or reprocesses anything — it lists, and
the operator decides. Reprocessing a bad blob by hand is a waste
of time; the fix is telling the uploader, not retrying the bytes.

Usage:
    python report.py                                  # defaults: Azurite/local settings
    python report.py --grace-minutes 30
    python report.py --connection-string "<conn>" --json

The connection string comes from --connection-string, or the
STORAGE_CONNECTION environment variable (the same one the function
uses — see local.settings.json.example). No Azure SDK is needed to
import this module: the storage import lives inside main(), so the
pure functions below are testable with no account at all.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone

from shared.images import thumbnail_name

DEFAULT_GRACE_MINUTES = 60


def find_unprocessed(image_blobs, thumbnail_names, grace_minutes=DEFAULT_GRACE_MINUTES, now=None):
    """Blobs with no medium thumbnail after the grace period.

    image_blobs: objects with .name and .last_modified (a datetime).
    thumbnail_names: the names already in the thumbnails container.
    Returns a list of dicts, oldest first: each one is a blob the
    pipeline skipped or never saw. A blob younger than the grace
    period is still processing and is not reported — the report is
    for blobs the pipeline has had time to handle and has not.
    """
    now = now or datetime.now(timezone.utc)
    unprocessed = []
    for blob in image_blobs:
        age_minutes = (now - blob.last_modified).total_seconds() / 60
        if age_minutes < grace_minutes:
            continue
        if thumbnail_name(blob.name, "medium") in thumbnail_names:
            continue
        unprocessed.append(
            {
                "source_blob": blob.name,
                "age_minutes": round(age_minutes),
                "reason": "no thumbnail after grace period",
            }
        )
    unprocessed.sort(key=lambda record: record["age_minutes"], reverse=True)
    return unprocessed


def format_report(records, grace_minutes=DEFAULT_GRACE_MINUTES):
    """One human-readable report. Empty list, one honest line."""
    if not records:
        return (
            "No unprocessed blobs: every upload older than "
            f"{grace_minutes} minutes has a thumbnail."
        )
    lines = [
        f"{len(records)} blob(s) with no thumbnail "
        f"after {grace_minutes} minutes — check the function logs:",
    ]
    for record in records:
        lines.append(
            f"  - {record['source_blob']} "
            f"({record['age_minutes']} min old): {record['reason']}"
        )
    lines.append(
        "Most likely cause: the blob is not a decodable image "
        "(the function logs it and drops it). Tell the uploader; "
        "do not re-upload the same bytes and expect a thumbnail."
    )
    return "\n".join(lines)


def main(argv=None):
    """List the blobs, print the report. Exit 0 even when blobs are
    found — a report that finds problems is working, not failing.
    Exit 2 only when the report itself cannot run (no connection
    string, container missing)."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--connection-string",
        default=os.environ.get("STORAGE_CONNECTION"),
        help="defaults to $STORAGE_CONNECTION",
    )
    parser.add_argument("--in-container", default="images")
    parser.add_argument("--out-container", default="thumbnails")
    parser.add_argument("--grace-minutes", type=int, default=DEFAULT_GRACE_MINUTES)
    parser.add_argument("--json", action="store_true", help="print records as JSON")
    args = parser.parse_args(argv)

    if not args.connection_string:
        print(
            "No connection string: pass --connection-string or set "
            "STORAGE_CONNECTION (see local.settings.json.example).",
            file=sys.stderr,
        )
        return 2

    # Imported here, not at the top: the pure functions above (and
    # their tests) need no Azure SDK and no account.
    from azure.storage.blob import BlobServiceClient

    client = BlobServiceClient.from_connection_string(args.connection_string)
    try:
        images = list(
            client.get_container_client(args.in_container).list_blobs()
        )
    except Exception as exc:
        print(f"Cannot list container {args.in_container!r}: {exc}", file=sys.stderr)
        return 2
    thumbnails = {
        blob.name
        for blob in client.get_container_client(args.out_container).list_blobs()
    }
    records = find_unprocessed(images, thumbnails, args.grace_minutes)
    if args.json:
        print(json.dumps(records, indent=2))
    else:
        print(format_report(records, args.grace_minutes))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
