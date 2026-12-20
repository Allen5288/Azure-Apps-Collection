"""Day 3 tests: morning order list + staff notification.

No Azure, no network: alerts are plain dicts in the day 1
shape, the store is the in-memory one, and the webhook
sender is exercised through a fake poster. Nothing here
sends anything anywhere.
"""

from datetime import date, datetime, timezone

import pytest

from shared.notify import (
    LogNotificationSender,
    WebhookNotificationSender,
    build_notification,
    get_sender,
    notify_after_check,
)
from shared.orderlist import (
    build_order_list,
    order_list_response,
    parse_check_date,
)
from shared.store import InMemoryStockStore, run_low_stock_check

TODAY = date(2026, 12, 21)
NOW = datetime(2026, 12, 21, 7, 30, tzinfo=timezone.utc)


def alert(sku, status="low", supplier="Example Wholesaler",
          quantity=2, reorder_point=10, order=18,
          check_date=TODAY, name=None):
    return {
        "id": f"alert-{sku}-{check_date.isoformat()}",
        "sku": sku,
        "name": name or f"Product {sku}",
        "status": status,
        "quantity_on_hand": quantity,
        "reorder_point": reorder_point,
        "suggested_order_quantity": order,
        "supplier": supplier,
        "check_date": check_date.isoformat(),
        "state": "open",
        "created_at": NOW.isoformat(),
    }


def sample_alerts():
    return [
        alert("PARA-500-24", quantity=6, order=48),
        alert("IBU-200-24", status="out_of_stock", quantity=0,
              order=20),
        alert("VITC-1000", supplier="Second Supplier", order=12),
        alert("BAND-ASSORTED", supplier=None, order=5),
        alert("OLD-LINE-1", check_date=date(2026, 12, 20)),
    ]


# --- aggregation -------------------------------------------------


def test_worst_first_then_sku_and_yesterday_excluded():
    result = build_order_list(sample_alerts(), TODAY)
    assert [i["sku"] for i in result["items"]] == [
        "IBU-200-24", "BAND-ASSORTED", "PARA-500-24", "VITC-1000",
    ]
    assert result["check_date"] == "2026-12-21"
    assert result["supplier_filter"] is None


def test_totals_count_lines_units_and_suppliers():
    totals = build_order_list(sample_alerts(), TODAY)["totals"]
    assert totals == {
        "lines": 4, "out_of_stock": 1, "low": 3,
        "units_to_order": 85, "suppliers": 3,
    }


def test_groups_by_supplier_unknown_last():
    groups = build_order_list(sample_alerts(), TODAY)["groups"]
    assert [g["supplier_label"] for g in groups] == [
        "Example Wholesaler", "Second Supplier",
        "No supplier recorded",
    ]
    example = groups[0]
    assert example["lines"] == 2
    assert example["out_of_stock"] == 1
    assert example["units_to_order"] == 68
    # Worst first inside the group too.
    assert [i["sku"] for i in example["items"]] == [
        "IBU-200-24", "PARA-500-24",
    ]
    assert groups[-1]["supplier"] is None


def test_supplier_filter_is_case_insensitive():
    result = build_order_list(
        sample_alerts(), TODAY, supplier="  example wholesaler "
    )
    assert result["totals"]["lines"] == 2
    assert result["supplier_filter"] == "example wholesaler"
    assert [g["supplier"] for g in result["groups"]] == [
        "Example Wholesaler"
    ]


def test_aggregation_is_idempotent_over_duplicate_alerts():
    alerts = sample_alerts()
    once = build_order_list(alerts, TODAY)
    twice = build_order_list(alerts + alerts, TODAY)
    assert twice == once


def test_empty_day_is_an_empty_list_not_an_error():
    result = build_order_list([], TODAY)
    assert result["totals"]["lines"] == 0
    assert result["groups"] == [] and result["items"] == []


# --- notification text -------------------------------------------


def test_notification_subject_and_grouped_text():
    note = build_notification(build_order_list(sample_alerts(), TODAY))
    assert note["subject"] == (
        "Pharmacy order list 2026-12-21: 4 line(s) to order, "
        "1 out of stock"
    )
    assert "Example Wholesaler (2 line(s), 68 unit(s)):" in note["text"]
    assert "- [OUT] IBU-200-24" in note["text"]
    assert "- [LOW] PARA-500-24" in note["text"]
    assert "No supplier recorded" in note["text"]
    assert "OLD-LINE-1" not in note["text"]


def test_notification_for_empty_day_says_nothing_to_order():
    note = build_notification(build_order_list([], TODAY))
    assert "nothing to order" in note["subject"]
    assert "Nothing to order." in note["text"]


# --- sender seam ---------------------------------------------------


def test_default_and_log_channel_use_log_sender():
    assert isinstance(get_sender({}), LogNotificationSender)
    assert isinstance(
        get_sender({"NOTIFY_CHANNEL": "log"}), LogNotificationSender
    )
    # Blank settings (the example file) also mean log only.
    assert isinstance(
        get_sender({"NOTIFY_CHANNEL": "", "NOTIFY_WEBHOOK_URL": ""}),
        LogNotificationSender,
    )


def test_partial_or_unknown_notify_config_fails_loudly():
    with pytest.raises(ValueError, match="NOTIFY_WEBHOOK_URL"):
        get_sender({"NOTIFY_CHANNEL": "webhook"})
    with pytest.raises(ValueError, match="NOTIFY_CHANNEL"):
        get_sender({"NOTIFY_WEBHOOK_URL": "https://example.invalid/x"})
    with pytest.raises(ValueError, match="NOTIFY_CHANNEL"):
        get_sender({"NOTIFY_CHANNEL": "carrier-pigeon"})
    with pytest.raises(ValueError, match="https"):
        get_sender({
            "NOTIFY_CHANNEL": "webhook",
            "NOTIFY_WEBHOOK_URL": "http://example.invalid/x",
        })


def test_webhook_sender_posts_subject_and_text_via_fake():
    calls = []

    def fake_poster(url, payload):
        calls.append((url, payload))
        return 204

    sender = WebhookNotificationSender(
        "https://example.invalid/hook", poster=fake_poster
    )
    sender.send({"subject": "S", "text": "T"})
    assert calls == [
        ("https://example.invalid/hook", {"subject": "S", "text": "T"})
    ]


def test_webhook_sender_raises_on_non_2xx():
    sender = WebhookNotificationSender(
        "https://example.invalid/hook", poster=lambda url, p: 500
    )
    with pytest.raises(RuntimeError, match="500"):
        sender.send({"subject": "S", "text": "T"})


class RecordingSender:
    channel = "recording"

    def __init__(self, fail=False):
        self.sent = []
        self.fail = fail

    def send(self, notification):
        if self.fail:
            raise RuntimeError("channel down")
        self.sent.append(notification)


def stocked_store():
    store = InMemoryStockStore()
    for record in (
        {"sku": "PARA-500-24", "name": "Paracetamol 500mg 24 pack",
         "quantity_on_hand": 6, "reorder_point": 10,
         "reorder_quantity": 48, "supplier": "Example Wholesaler"},
        {"sku": "IBU-200-24", "name": "Ibuprofen 200mg 24 pack",
         "quantity_on_hand": 0, "reorder_point": 10,
         "reorder_quantity": None, "supplier": "Example Wholesaler"},
        {"sku": "SOAP-100G", "name": "Soap 100g",
         "quantity_on_hand": 40, "reorder_point": 10,
         "reorder_quantity": None, "supplier": None},
    ):
        store.upsert_stock(record, NOW)
    return store


def test_notify_sends_once_and_rerun_sends_nothing():
    store = stocked_store()
    sender = RecordingSender()

    first = run_low_stock_check(store, TODAY, NOW)
    result = notify_after_check(store, first, TODAY, sender)
    assert result["sent"] is True and result["lines"] == 2
    assert len(sender.sent) == 1
    assert "2 line(s) to order" in sender.sent[0]["subject"]

    # Same-day re-run: no new alerts, no second notification.
    second = run_low_stock_check(store, TODAY, NOW)
    assert second["alerts_created"] == 0
    result = notify_after_check(store, second, TODAY, sender)
    assert result["sent"] is False
    assert len(sender.sent) == 1


def test_notify_failure_is_reported_not_raised():
    store = stocked_store()
    summary = run_low_stock_check(store, TODAY, NOW)
    result = notify_after_check(
        store, summary, TODAY, RecordingSender(fail=True)
    )
    assert result["sent"] is False
    assert "channel down" in result["reason"]
    # Alerts are still stored for the order list endpoint.
    assert len(store.list_alerts(TODAY)) == 2


def test_no_low_lines_means_no_notification():
    store = InMemoryStockStore()
    store.upsert_stock(
        {"sku": "SOAP-100G", "name": "Soap 100g",
         "quantity_on_hand": 40, "reorder_point": 10,
         "reorder_quantity": None, "supplier": None}, NOW)
    summary = run_low_stock_check(store, TODAY, NOW)
    sender = RecordingSender()
    result = notify_after_check(store, summary, TODAY, sender)
    assert result["sent"] is False and sender.sent == []


# --- endpoint logic ------------------------------------------------


def test_parse_check_date_defaults_and_rejects_bad_values():
    assert parse_check_date(None, TODAY) == TODAY
    assert parse_check_date("2026-12-20", TODAY) == date(2026, 12, 20)
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        parse_check_date("21/12/2026", TODAY)
    with pytest.raises(ValueError, match="future"):
        parse_check_date("2026-12-22", TODAY)


def test_order_list_response_json_and_text():
    store = stocked_store()
    run_low_stock_check(store, TODAY, NOW)

    status, body, mimetype = order_list_response(store, {}, TODAY)
    assert status == 200 and mimetype == "application/json"
    assert body["order_list"]["totals"]["lines"] == 2
    assert body["order_list"]["items"][0]["sku"] == "IBU-200-24"
    assert "order list" in body["notification"]["subject"]

    status, body, mimetype = order_list_response(
        store, {"format": "text"}, TODAY
    )
    assert status == 200 and mimetype == "text/plain"
    assert body.startswith("Morning order list for 2026-12-21:")

    status, body, _ = order_list_response(
        store, {"supplier": "example wholesaler"}, TODAY
    )
    assert status == 200
    assert body["order_list"]["totals"]["lines"] == 2


def test_order_list_response_rejects_bad_params():
    store = stocked_store()
    for params in ({"date": "tomorrow"}, {"date": "2026-12-25"},
                   {"format": "csv"}, {"supplier": "  "}):
        status, body, mimetype = order_list_response(
            store, params, TODAY
        )
        assert status == 422, params
        assert "error" in body and mimetype == "application/json"
