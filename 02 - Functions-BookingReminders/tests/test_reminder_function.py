"""Tests for SendReminders.main — the timer wiring, with faked Cosmos DB.

The rules themselves are covered in test_reminders.py. These tests
prove the trigger queries for tomorrow, sends once per due booking,
marks it sent, and never sends (or crashes) for a bad document.
Cosmos DB and the sender are faked; nothing here touches Azure.
"""

import importlib.util
import os
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

CASE_ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.abspath(CASE_ROOT))

from shared.reminders import SYDNEY  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "send_reminders",
    os.path.join(os.path.dirname(__file__), "..", "SendReminders", "__init__.py"),
)
fn = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fn)


def _tomorrow_at(hour=10, minute=30):
    target = datetime.now(SYDNEY).date() + timedelta(days=1)
    return target, f"{target.isoformat()}T{hour:02d}:{minute:02d}:00+11:00"


def _item(**overrides):
    target, at = _tomorrow_at()
    item = {
        "id": "B-1",
        "booking_id": "B-1",
        "name": "Alex Chen",
        "phone": "+61412345678",
        "condition_id": "PH-001",
        "condition": "Lower back pain",
        "practitioner": "Emma Walsh",
        "session_type": "initial",
        "duration_min": 60,
        "price_aud": 120,
        "appointment_at": at,
        "appointment_date": target.isoformat(),
        "reminder_sent": False,
        "reminded_at": "",
    }
    item.update(overrides)
    return item


class FakeContainer:
    """Stands in for the Cosmos DB container: records the query and
    the writes, returns the preset documents."""

    def __init__(self, items):
        self.items = items
        self.queries = []
        self.replaced = []

    def query_items(self, query, parameters, enable_cross_partition_query=False):
        self.queries.append((query, parameters, enable_cross_partition_query))
        return list(self.items)

    def replace_item(self, item, body):
        self.replaced.append((item, body))


@pytest.fixture
def run(monkeypatch):
    """Run main() against a fake container and a recording sender.

    Returns (container, sent) — sent is a list of (phone, message).
    """
    sent = []

    def go(items):
        container = FakeContainer(items)
        monkeypatch.setattr(fn, "_cosmos_container", lambda: container)
        monkeypatch.setattr(fn, "send_reminder", lambda p, m: sent.append((p, m)))
        fn.main(SimpleNamespace(past_due=False))
        return container, sent

    return go


def test_one_due_booking_sent_and_marked(run):
    container, sent = run([_item()])
    assert len(sent) == 1
    phone, message = sent[0]
    assert phone == "+61412345678"
    assert "Alex Chen" in message and "Lower back pain" in message
    assert len(container.replaced) == 1
    item_id, body = container.replaced[0]
    assert item_id == "B-1"
    assert body["reminder_sent"] is True
    assert body["reminded_at"]  # timestamp recorded


def test_query_asks_for_tomorrow_unsent(run):
    target, _ = _tomorrow_at()
    container, _ = run([_item()])
    assert len(container.queries) == 1
    query, parameters, cross = container.queries[0]
    assert "appointment_date" in query
    assert "reminder_sent = false" in query
    assert parameters == [{"name": "@date", "value": target.isoformat()}]
    assert cross is True


def test_already_reminded_booking_not_sent(run):
    container, sent = run([_item(reminder_sent=True)])
    assert sent == []
    assert container.replaced == []


def test_bad_phone_not_sent(run):
    container, sent = run([_item(phone="0412345678")])
    assert sent == []
    assert container.replaced == []


def test_unparseable_document_skipped_not_crashed(run):
    container, sent = run([_item(appointment_at="not-a-date")])
    assert sent == []
    assert container.replaced == []


def test_empty_result_sends_nothing(run):
    container, sent = run([])
    assert sent == []
    assert container.replaced == []


def test_unknown_sender_raises(monkeypatch):
    monkeypatch.setenv("REMINDER_SENDER", "smoke-signal")
    with pytest.raises(ValueError, match="Unknown REMINDER_SENDER"):
        fn.send_reminder("+61412345678", "hello")
