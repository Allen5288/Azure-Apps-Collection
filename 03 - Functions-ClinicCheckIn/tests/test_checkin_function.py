"""Tests for CheckIn.main — the HTTP wiring, with faked Cosmos DB.

The rules themselves are covered in test_checkin.py. These tests
prove the endpoint reads the booking, returns the right status
for each case (200 / 400 / 404 / 422 / 500), writes the
attendance back, and never rewrites an existing check-in.
Cosmos DB is faked; nothing here touches Azure.

The check-in moment is the real clock (datetime.now(SYDNEY)
inside main), so the wiring tests use appointments relative to
now — a slot starting 10 minutes from now is inside the window
whenever the test runs.
"""

import importlib.util
import json
import os
import sys
from datetime import datetime, timedelta

import azure.functions as func
import pytest

CASE_ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.abspath(CASE_ROOT))

from shared.checkin import SYDNEY  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "check_in",
    os.path.join(os.path.dirname(__file__), "..", "CheckIn", "__init__.py"),
)
fn = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fn)


def _booking(**overrides):
    # A confirmed appointment starting 10 minutes from now,
    # 60 minutes long — inside the check-in window (opens 30
    # minutes before the slot) whenever the test runs.
    start = datetime.now(SYDNEY) + timedelta(minutes=10)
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
        "appointment_at": start.isoformat(),
        "appointment_date": start.astimezone(SYDNEY).date().isoformat(),
        "reminder_sent": True,
        "reminded_at": "",
        "attended": False,
        "checked_in_at": "",
    }
    item.update(overrides)
    return item


class FakeContainer:
    """Stands in for the Cosmos DB container: answers the query
    by booking id and records the writes."""

    def __init__(self, items):
        self.items = list(items)
        self.queries = []
        self.replaced = []

    def query_items(self, query, parameters, enable_cross_partition_query=False):
        self.queries.append((query, parameters, enable_cross_partition_query))
        params = {p["name"]: p["value"] for p in parameters}
        if "@id" in params:
            return [i for i in self.items if i.get("id") == params["@id"]]
        return list(self.items)

    def replace_item(self, item, body):
        self.replaced.append((item, body))


def _request(body=None, booking_id="B-1", raw=None):
    """A real HttpRequest, the way the Functions host builds one."""
    return func.HttpRequest(
        method="POST",
        url=f"/api/CheckIn/{booking_id}" if booking_id else "/api/CheckIn",
        headers={"Content-Type": "application/json"},
        params={},
        route_params={"bookingId": booking_id} if booking_id else {},
        body=raw if raw is not None else (
            json.dumps(body).encode("utf-8") if body is not None else b""
        ),
    )


@pytest.fixture
def run(monkeypatch):
    """Run main() against a fake container.

    Returns a callable: go(items, body, booking_id, raw) ->
    (container, response).
    """
    def go(items, body=None, booking_id="B-1", raw=None):
        container = FakeContainer(items)
        monkeypatch.setattr(fn, "_cosmos_container", lambda: container)
        response = fn.main(_request(body, booking_id, raw))
        return container, response

    return go


def _status_body(response):
    return response.status_code, json.loads(response.get_body().decode("utf-8"))


def test_happy_path_checks_in_and_writes_attendance(run):
    container, response = run([_booking()])
    status, payload = _status_body(response)
    assert status == 200
    assert payload["attended"] is True
    assert payload["checked_in_at"]
    # Ten minutes before a 10:30-style slot is early.
    assert payload["check_in_status"] == "early"
    assert len(container.replaced) == 1
    item, body = container.replaced[0]
    assert item == "B-1"
    assert body["attended"] is True


def test_check_in_with_empty_body_works(run):
    # A check-in carries no payload — an empty body is valid,
    # not a malformed request.
    container, response = run([_booking()], body=None)
    status, payload = _status_body(response)
    assert status == 200
    assert payload["attended"] is True


def test_booking_id_can_come_from_the_body(run):
    container, response = run(
        [_booking()], body={"booking_id": "B-1"}, booking_id=""
    )
    status, payload = _status_body(response)
    assert status == 200
    assert payload["attended"] is True


def test_already_checked_in_returns_the_stored_document(run):
    stored = _booking(
        attended=True,
        checked_in_at="2026-12-10T10:20:00+11:00",
        check_in_status="early",
    )
    # The stored document keeps its original check-in time —
    # a retry does not rewrite it.
    container, response = run([stored])
    status, payload = _status_body(response)
    assert status == 200
    assert payload["checked_in_at"] == "2026-12-10T10:20:00+11:00"
    assert payload["check_in_status"] == "early"
    assert container.replaced == []


def test_unknown_booking_is_404(run):
    container, response = run([], body=None)
    status, payload = _status_body(response)
    assert status == 404
    assert "B-1" in payload["error"]
    assert container.replaced == []


def test_missing_booking_id_is_400(run):
    container, response = run([_booking()], body=None, booking_id="")
    status, payload = _status_body(response)
    assert status == 400
    assert "booking_id" in payload["error"]


def test_bad_json_body_is_400(run):
    container, response = run([_booking()], raw=b"{not json")
    status, payload = _status_body(response)
    assert status == 400


def test_unconfirmed_booking_is_422(run):
    container, response = run([_booking(appointment_at="")])
    status, payload = _status_body(response)
    assert status == 422
    assert "no confirmed appointment" in payload["error"]
    assert container.replaced == []


def test_too_early_booking_is_422(run):
    # A slot starting in two hours: the window opens in 90
    # minutes, so now is too early.
    start = datetime.now(SYDNEY) + timedelta(hours=2)
    container, response = run([_booking(appointment_at=start.isoformat())])
    status, payload = _status_body(response)
    assert status == 422
    assert "too early" in payload["error"]
    assert container.replaced == []


def test_ended_appointment_is_422(run):
    # A slot that ended an hour ago: the patient is a no-show,
    # not a check-in.
    start = datetime.now(SYDNEY) - timedelta(hours=2)
    container, response = run([_booking(appointment_at=start.isoformat())])
    status, payload = _status_body(response)
    assert status == 422
    assert "too late" in payload["error"]
    assert container.replaced == []


def test_cancelled_booking_is_422(run):
    container, response = run([_booking(status="cancelled")])
    status, payload = _status_body(response)
    assert status == 422
    assert "cancelled" in payload["error"]
    assert container.replaced == []


def test_missing_cosmos_setting_is_500(run, monkeypatch):
    # A bad configuration fails loudly before the booking is
    # read — a 500 the operator can see, not a 400 on a valid
    # check-in.
    monkeypatch.delenv("COSMOS_KEY")
    container, response = run([_booking()])
    status, payload = _status_body(response)
    assert status == 500
    assert "COSMOS_KEY" in payload["error"]
    assert container.replaced == []
