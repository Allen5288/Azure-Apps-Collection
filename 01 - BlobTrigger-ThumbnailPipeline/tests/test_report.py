"""Tests for the poison-blob report (report.py).

The report is two pure functions plus a thin CLI: find_unprocessed
decides which blobs are missing thumbnails, format_report turns the
list into text. Both are tested here with fake blob objects — no
storage account, no SDK. The CLI's listing path (BlobServiceClient)
is not tested here; it is one list call per container, and the
report's value is in the decision, not the listing.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from report import find_unprocessed, format_report

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)


def _blob(name, age_minutes):
    return SimpleNamespace(
        name=name, last_modified=NOW - timedelta(minutes=age_minutes)
    )


def test_covered_blob_is_not_reported():
    images = [_blob("photo.png", 120)]
    thumbnails = {"photo-thumb.jpg"}
    assert find_unprocessed(images, thumbnails, now=NOW) == []


def test_old_blob_with_no_thumbnail_is_reported():
    images = [_blob("broken.bin", 120)]
    records = find_unprocessed(images, set(), now=NOW)
    assert len(records) == 1
    assert records[0]["source_blob"] == "broken.bin"
    assert records[0]["age_minutes"] == 120


def test_recent_blob_is_not_reported_yet():
    # 10 minutes old, grace is 60: still processing, not a failure.
    images = [_blob("fresh.png", 10)]
    assert find_unprocessed(images, set(), now=NOW) == []


def test_grace_period_is_configurable():
    images = [_blob("photo.png", 30)]
    assert find_unprocessed(images, set(), grace_minutes=60, now=NOW) == []
    assert len(find_unprocessed(images, set(), grace_minutes=15, now=NOW)) == 1


def test_folder_prefix_is_kept_when_matching():
    images = [_blob("uploads/2026/photo.webp", 90)]
    thumbnails = {"uploads/2026/photo-thumb.jpg"}
    assert find_unprocessed(images, thumbnails, now=NOW) == []
    # Same blob, thumbnail missing: reported with the full name.
    records = find_unprocessed(images, set(), now=NOW)
    assert records[0]["source_blob"] == "uploads/2026/photo.webp"


def test_oldest_first():
    images = [_blob("a.png", 70), _blob("b.png", 300), _blob("c.png", 120)]
    records = find_unprocessed(images, set(), now=NOW)
    assert [r["source_blob"] for r in records] == ["b.png", "c.png", "a.png"]


def test_empty_report_says_so():
    text = format_report([])
    assert "No unprocessed blobs" in text


def test_report_names_the_blobs_and_the_likely_cause():
    records = find_unprocessed([_blob("broken.bin", 120)], set(), now=NOW)
    text = format_report(records)
    assert "broken.bin" in text
    assert "120 min old" in text
    assert "not a decodable image" in text
