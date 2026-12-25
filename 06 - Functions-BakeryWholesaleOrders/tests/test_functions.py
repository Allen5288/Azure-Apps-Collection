"""The function wrappers, with the clock and store pinned down.

SubmitOrder validates against the real Sydney clock, so these tests
pick a delivery date a few days out from today and skip the Sunday /
cutoff edges that test_orders.py already covers with fixed clocks.
"""

import json
from datetime import datetime, timedelta

import azure.functions as func
import pytest

import BakeSheet
import CutoffReminder
import GetOrder
import SubmitOrder
from shared.notify import LogNotificationSender
from shared.orders import SYDNEY, earliest_delivery
from shared.store import InMemoryStore


@pytest.fixture(autouse=True)
def fresh_store(monkeypatch):
    store = InMemoryStore()
    for module in (SubmitOrder, BakeSheet, GetOrder, CutoffReminder):
        monkeypatch.setattr(module, "get_store", lambda: store)
    # Sends go to the log sender in tests: no network, ever.
    for module in (BakeSheet, CutoffReminder):
        monkeypatch.setattr(module, "get_sender", LogNotificationSender)
    return store


def open_delivery_date():
    # A few days out: safely before its cutoff whatever time tests run.
    return (earliest_delivery(datetime.now(SYDNEY)) + timedelta(days=3)).isoformat()


def request(payload):
    return func.HttpRequest(body=json.dumps(payload))


def valid_payload(**overrides):
    base = {
        "cafe_name": "Corner Cup",
        "contact_email": "orders@cornercup.example",
        "suburb": "Newtown",
        "delivery_date": open_delivery_date(),
        "items": [{"sku": "SD-800", "quantity": 10}],
        "idempotency_key": "test-key-1",
    }
    base.update(overrides)
    return base


def test_submit_order_created_then_duplicate_retry():
    first = SubmitOrder.main(request(valid_payload()))
    assert first.status_code == 201
    body = json.loads(first.get_body())
    assert body["duplicate"] is False and body["status"] == "confirmed"

    retry = SubmitOrder.main(request(valid_payload()))
    assert retry.status_code == 200
    assert json.loads(retry.get_body())["duplicate"] is True


def test_submit_order_conflict_on_changed_retry():
    SubmitOrder.main(request(valid_payload()))
    changed = SubmitOrder.main(request(
        valid_payload(items=[{"sku": "SD-800", "quantity": 12}])))
    assert changed.status_code == 409
    assert json.loads(changed.get_body())["error"]["code"] == "idempotency_conflict"


def test_submit_order_validation_error_shape():
    response = SubmitOrder.main(request(valid_payload(suburb="Parramatta")))
    assert response.status_code == 422
    error = json.loads(response.get_body())["error"]
    assert error["code"] == "outside_delivery_area"
    assert "Newtown" in error["delivery_suburbs"]


def test_submit_order_bad_json():
    response = SubmitOrder.main(func.HttpRequest(body="not json"))
    assert response.status_code == 400


def test_bake_sheet_next_delivery_date():
    # Saturday 15:00 builds Monday's sheet; Friday 15:00 builds Saturday's.
    sat = datetime(2026, 12, 26, 15, 0, tzinfo=SYDNEY)
    fri = datetime(2026, 12, 25, 15, 0, tzinfo=SYDNEY)
    assert BakeSheet.next_delivery_date(sat).isoformat() == "2026-12-28"
    assert BakeSheet.next_delivery_date(fri).isoformat() == "2026-12-26"


def test_bake_sheet_timer_returns_sheet_for_stored_orders(fresh_store):
    SubmitOrder.main(request(valid_payload(
        delivery_date=BakeSheet.next_delivery_date(datetime.now(SYDNEY)).isoformat())))
    sheet = BakeSheet.main(timer=None)
    assert sheet["order_count"] == 1
    assert sheet["bake_list"][0]["sku"] == "SD-800"
    # Day 3: the sheet is sent (to the log sender here), and a
    # timer re-run claims nothing twice.
    assert sheet["notification"]["sent"] is True
    assert sheet["notification"]["channel"] == "log"
    rerun = BakeSheet.main(timer=None)
    assert rerun["notification"]["sent"] is False
    assert rerun["notification"]["reason"] == "already sent"


def test_cutoff_reminder_timer_returns_a_summary(fresh_store):
    # Empty store: nobody to remind, whatever day the tests run.
    # The reminder rules themselves are pinned with fixed clocks
    # in test_notify.py.
    summary = CutoffReminder.main(timer=None)
    assert summary["delivery_date"]
    assert summary["reminded"] == []


def test_get_order_round_trip_and_not_found():
    created = SubmitOrder.main(request(valid_payload()))
    order = json.loads(created.get_body())

    found = GetOrder.main(func.HttpRequest(
        params={"delivery_date": order["delivery_date"]},
        route_params={"id": order["id"]}))
    assert found.status_code == 200
    assert json.loads(found.get_body())["id"] == order["id"]

    # The delivery date is part of the lookup (it is the Cosmos
    # partition value), so a wrong date is a plain not-found.
    wrong_day = GetOrder.main(func.HttpRequest(
        params={"delivery_date": "2027-01-04"},
        route_params={"id": order["id"]}))
    assert wrong_day.status_code == 404
    assert json.loads(wrong_day.get_body())["error"]["code"] == "order_not_found"


def test_get_order_requires_a_valid_delivery_date():
    missing = GetOrder.main(func.HttpRequest(route_params={"id": "ord-x"}))
    assert missing.status_code == 400
    assert json.loads(missing.get_body())["error"]["code"] == "missing_delivery_date"

    bad = GetOrder.main(func.HttpRequest(
        params={"delivery_date": "next Tuesday"},
        route_params={"id": "ord-x"}))
    assert bad.status_code == 400
    assert json.loads(bad.get_body())["error"]["code"] == "bad_delivery_date"
