"""Day-3 sending: bake sheet to the bakers, cutoff reminders.

No network and no live Azure: a recording sender stands in for
the webhook, the poster is injected for the webhook sender's
own tests, and the store is the in-memory one. Fixed clocks:
Saturday 2026-12-26 12:00 is two hours before Monday 28th's
cutoff, so last week's comparison day is Monday 2026-12-21.
"""

from datetime import date, datetime

import pytest

from shared.notify import (
    LogNotificationSender,
    WebhookNotificationSender,
    build_bake_sheet_message,
    build_reminder_message,
    cafes_to_remind,
    get_sender,
    run_cutoff_reminders,
    send_bake_sheet,
)
from shared.orders import SYDNEY, build_bake_sheet, validate_order
from shared.store import InMemoryStore

# Orders for Monday 21st were placed before Sat 19th 14:00;
# orders for Monday 28th before Sat 26th 14:00.
LAST_WEEK_NOW = datetime(2026, 12, 19, 10, 0, tzinfo=SYDNEY)
THIS_WEEK_NOW = datetime(2026, 12, 26, 10, 0, tzinfo=SYDNEY)
SAT_NOON = datetime(2026, 12, 26, 12, 0, tzinfo=SYDNEY)


class RecordingSender:
    channel = "recording"

    def __init__(self, fail=False):
        self.messages = []
        self.fail = fail

    def send(self, message):
        if self.fail:
            raise RuntimeError("webhook down")
        self.messages.append(message)


def make_order(now, delivery_date, key, **overrides):
    payload = {
        "cafe_name": "Corner Cup",
        "contact_email": "orders@cornercup.example",
        "suburb": "Newtown",
        "delivery_date": delivery_date,
        "items": [{"sku": "SD-800", "quantity": 10}],
        "idempotency_key": key,
    }
    payload.update(overrides)
    return validate_order(payload, now=now)


def seeded_store():
    """Corner Cup ordered last Monday and this Monday (no
    reminder); Aardvark Cafe ordered last Monday only."""
    store = InMemoryStore()
    store.save_if_absent(make_order(LAST_WEEK_NOW, "2026-12-21", "cc-21"))
    store.save_if_absent(make_order(
        LAST_WEEK_NOW, "2026-12-21", "aa-21",
        cafe_name="Aardvark Cafe",
        contact_email="hello@aardvark.example", suburb="Bondi"))
    store.save_if_absent(make_order(THIS_WEEK_NOW, "2026-12-28", "cc-28"))
    return store


# --- who gets reminded ----------------------------------------------

def test_cafes_to_remind_last_week_but_not_this_week():
    store = seeded_store()
    cafes = cafes_to_remind(store.list_for_date("2026-12-21"),
                            store.list_for_date("2026-12-28"))
    assert cafes == [{"cafe_name": "Aardvark Cafe",
                      "contact_email": "hello@aardvark.example"}]


def test_cafes_to_remind_name_case_and_cancelled_orders():
    last_week = [
        {"cafe_name": "Corner Cup", "contact_email": "a@example",
         "status": "confirmed", "created_at": "2026-12-19T10:00:00"},
        {"cafe_name": "Gone Cafe", "contact_email": "g@example",
         "status": "cancelled", "created_at": "2026-12-19T10:00:00"},
    ]
    # Same cafe, typed in lower case this week: already ordered.
    upcoming = [{"cafe_name": "corner cup", "status": "confirmed"}]
    assert cafes_to_remind(last_week, upcoming) == []


def test_reminder_run_saturday_noon_targets_monday():
    store = seeded_store()
    sender = RecordingSender()
    summary = run_cutoff_reminders(store, sender, SAT_NOON)

    assert summary["delivery_date"] == "2026-12-28"
    assert summary["skipped"] is None
    assert [r["cafe_name"] for r in summary["reminded"]] == ["Aardvark Cafe"]
    assert summary["reminded"][0]["sent"] is True
    assert len(sender.messages) == 1
    message = sender.messages[0]
    assert message["kind"] == "cutoff_reminder"
    assert message["to"] == "hello@aardvark.example"
    assert "14:00" in message["subject"]
    assert "Monday 28 December" in message["subject"]


def test_reminder_run_second_time_sends_nothing_twice():
    store = seeded_store()
    sender = RecordingSender()
    run_cutoff_reminders(store, sender, SAT_NOON)
    again = run_cutoff_reminders(store, sender, SAT_NOON)
    assert len(sender.messages) == 1
    assert again["reminded"][0]["sent"] is False
    assert again["reminded"][0]["reason"] == "already sent"


def test_reminder_run_after_cutoff_and_on_sunday_sends_nothing():
    store = seeded_store()
    sender = RecordingSender()
    late = run_cutoff_reminders(
        store, sender, datetime(2026, 12, 26, 14, 30, tzinfo=SYDNEY))
    assert late["skipped"] is not None and late["reminded"] == []

    sunday = run_cutoff_reminders(
        store, sender, datetime(2026, 12, 27, 12, 0, tzinfo=SYDNEY))
    assert "Sunday" in sunday["skipped"]
    assert sender.messages == []


def test_reminder_message_names_cafe_delivery_and_cutoff():
    message = build_reminder_message(
        {"cafe_name": "Aardvark Cafe",
         "contact_email": "hello@aardvark.example"},
        date(2026, 12, 28),
        datetime(2026, 12, 26, 14, 0, tzinfo=SYDNEY))
    assert "Aardvark Cafe" in message["text"]
    assert "only reminder" in message["text"]


# --- the bake sheet message ------------------------------------------

def test_bake_sheet_message_bake_list_then_packing():
    store = seeded_store()
    sheet = build_bake_sheet(
        store.list_for_date("2026-12-28"), date(2026, 12, 28))
    message = build_bake_sheet_message(sheet)
    assert message["kind"] == "bake_sheet" and message["to"] is None
    assert "1 order(s), 10 item(s)" in message["subject"]
    assert "- SD-800 Sourdough loaf 800g: 10 (1 cafe(s))" in message["text"]
    assert "Inner West" in message["text"]
    assert "Corner Cup (Newtown): SD-800 x10" in message["text"]


def test_bake_sheet_message_empty_day_still_sends():
    sheet = build_bake_sheet([], date(2026, 12, 28))
    message = build_bake_sheet_message(sheet)
    assert "no orders" in message["subject"]
    assert "Nothing to bake" in message["text"]


def test_send_bake_sheet_once_and_failure_is_reported_not_raised():
    store = seeded_store()
    sheet = build_bake_sheet(
        store.list_for_date("2026-12-28"), date(2026, 12, 28))
    sender = RecordingSender()
    assert send_bake_sheet(store, sender, sheet)["sent"] is True
    second = send_bake_sheet(store, sender, sheet)
    assert second["sent"] is False and second["reason"] == "already sent"
    assert len(sender.messages) == 1

    # A failed send keeps its claim: reported, logged, and a
    # re-run does not retry (the documented trade-off).
    fresh = InMemoryStore()
    failed = send_bake_sheet(fresh, RecordingSender(fail=True), sheet)
    assert failed["sent"] is False
    assert "send failed" in failed["reason"]
    retry = send_bake_sheet(fresh, RecordingSender(), sheet)
    assert retry["reason"] == "already sent"


# --- sender configuration: log by default, loud when partial ---------

def test_sender_defaults_to_log():
    assert isinstance(get_sender({}), LogNotificationSender)
    assert isinstance(get_sender({"NOTIFY_CHANNEL": "log"}),
                      LogNotificationSender)
    assert isinstance(get_sender({"NOTIFY_CHANNEL": "",
                                  "NOTIFY_WEBHOOK_URL": ""}),
                      LogNotificationSender)


@pytest.mark.parametrize("env", [
    {"NOTIFY_CHANNEL": "webhook"},                       # no URL
    {"NOTIFY_WEBHOOK_URL": "https://hooks.example/x"},   # no channel
    {"NOTIFY_CHANNEL": "pigeon"},                        # unknown
    {"NOTIFY_CHANNEL": "log",
     "NOTIFY_WEBHOOK_URL": "https://hooks.example/x"},   # contradictory
])
def test_sender_partial_or_unknown_config_fails_loudly(env):
    with pytest.raises(ValueError):
        get_sender(env)


def test_webhook_sender_posts_message_and_checks_status():
    posted = []

    def poster(url, payload):
        posted.append((url, payload))
        return 204

    sender = WebhookNotificationSender(
        "https://hooks.example/bakery", poster=poster)
    sender.send({"kind": "bake_sheet", "to": None,
                 "subject": "Bake sheet", "text": "10 loaves"})
    assert posted == [("https://hooks.example/bakery", {
        "kind": "bake_sheet", "to": None,
        "subject": "Bake sheet", "text": "10 loaves"})]

    with pytest.raises(ValueError, match="https"):
        WebhookNotificationSender("http://hooks.example/bakery")
    failing = WebhookNotificationSender(
        "https://hooks.example/bakery", poster=lambda url, payload: 500)
    with pytest.raises(RuntimeError, match="500"):
        failing.send({"kind": "bake_sheet", "to": None,
                      "subject": "s", "text": "t"})
