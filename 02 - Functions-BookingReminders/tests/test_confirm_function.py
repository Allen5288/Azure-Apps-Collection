"""Tests for ConfirmBooking.main — the HTTP wiring, with faked Cosmos DB.

The rules themselves are covered in test_confirm.py. These tests
prove the endpoint reads the booking, returns the right status
for each case (200 / 400 / 404 / 409 / 422), writes the confirmed
appointment back, and never confirms a clash. Cosmos DB is
faked; nothing here touches Azure.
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

from shared.reminders import SYDNEY  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "confirm_booking",
    os.path.join(os.path.dirname(__file__), "..", "ConfirmBooking", "__init__.py"),
)
fn = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fn)


def _future_at(hour=10, minute=30, days=1):
    target = datetime.now(SYDNEY).date() + timedelta(days=days)
    return f"{target.isoformat()}T{hour:02d}:{minute:02d}:00+11:00"


def _booking(**overrides):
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
        "appointment_at": "",
        "appointment_date": "",
        "reminder_sent": False,
        "reminded_at": "",
    }
    item.update(overrides)
    return item


class FakeContainer:
    """Stands in for the Cosmos DB container: answers the two
    queries the endpoint makes (by booking id, by practitioner)
    and records the writes."""

    def __init__(self, items):
        self.items = list(items)
        self.queries = []
        self.replaced = []

    def query_items(self, query, parameters, enable_cross_partition_query=False):
        self.queries.append((query, parameters, enable_cross_partition_query))
        params = {p["name"]: p["value"] for p in parameters}
        if "@id" in params:
            return [i for i in self.items if i.get("id") == params["@id"]]
        if "@practitioner" in params:
            return [
                i
                for i in self.items
                if i.get("practitioner") == params["@practitioner"]
                and i.get("appointment_at")
            ]
        return list(self.items)

    def replace_item(self, item, body):
        self.replaced.append((item, body))


def _request(body=None, booking_id="B-1", raw=None):
    """A real HttpRequest, the way the Functions host builds one."""
    return func.HttpRequest(
        method="POST",
        url=f"/api/ConfirmBooking/{booking_id}" if booking_id else "/api/ConfirmBooking",
        headers={"Content-Type": "application/json"},
        params={},
        route_params={"bookingId": booking_id} if booking_id else {},
        body=raw if raw is not None else json.dumps(body).encode("utf-8"),
    )


@pytest.fixture
def run(monkeypatch):
    """Run main() against a fake container.

    Returns a callable: go(items, body, booking_id) -> (container, response).
    """
    def go(items, body=None, booking_id="B-1", raw=None):
        container = FakeContainer(items)
        monkeypatch.setattr(fn, "_cosmos_container", lambda: container)
        response = fn.main(_request(body, booking_id, raw))
        return container, response

    return go


def _status_body(response):
    return response.status_code, json.loads(response.get_body().decode("utf-8"))


def test_happy_path_confirms_and_writes_the_appointment(run):
    container, response = run([_booking()], {"appointment_at": _future_at()})
    status, payload = _status_body(response)
    assert status == 200
    assert payload["appointment_at"] == _future_at()
    assert payload["appointment_date"] == _future_at()[:10]
    assert payload["reminder_sent"] is False
    assert len(container.replaced) == 1
    item_id, body = container.replaced[0]
    assert item_id == "B-1"
    assert body["appointment_at"] == _future_at()
    assert body["appointment_date"] == _future_at()[:10]


def test_booking_id_can_come_from_the_body(run):
    container, response = run(
        [_booking()], {"booking_id": "B-1", "appointment_at": _future_at()}, booking_id=None
    )
    status, _payload = _status_body(response)
    assert status == 200
    assert len(container.replaced) == 1


def test_practitioner_can_be_overridden_in_the_body(run):
    container, response = run(
        [_booking()],
        {"appointment_at": _future_at(), "practitioner": "Liam Chen"},
    )
    status, payload = _status_body(response)
    assert status == 200
    assert payload["practitioner"] == "Liam Chen"
    assert container.replaced[0][1]["practitioner"] == "Liam Chen"


def test_already_confirmed_same_time_is_200_and_writes_nothing(run):
    at = _future_at()
    container, response = run(
        [_booking(appointment_at=at, appointment_date=at[:10])],
        {"appointment_at": at},
    )
    status, payload = _status_body(response)
    assert status == 200
    assert payload["appointment_at"] == at
    assert container.replaced == []


def test_already_confirmed_different_time_is_409(run):
    at = _future_at()
    container, response = run(
        [_booking(appointment_at=at, appointment_date=at[:10])],
        {"appointment_at": _future_at(hour=14)},
    )
    status, payload = _status_body(response)
    assert status == 409
    assert "already confirmed" in payload["error"]
    assert container.replaced == []


def test_missing_booking_is_404(run):
    container, response = run([], {"appointment_at": _future_at()})
    status, payload = _status_body(response)
    assert status == 404
    assert "no booking" in payload["error"]
    assert container.replaced == []


def test_non_json_body_is_400(run):
    container, response = run([_booking()], raw=b"{not json")
    status, payload = _status_body(response)
    assert status == 400
    assert "valid JSON" in payload["error"]
    assert container.replaced == []


def test_missing_appointment_at_is_400(run):
    container, response = run([_booking()], {})
    status, payload = _status_body(response)
    assert status == 400
    assert "appointment_at is required" in payload["error"]
    assert container.replaced == []


def test_naive_appointment_at_is_400(run):
    container, response = run(
        [_booking()], {"appointment_at": "2026-12-08T10:30:00"}
    )
    status, payload = _status_body(response)
    assert status == 400
    assert "timezone offset" in payload["error"]
    assert container.replaced == []


def test_outside_clinic_hours_is_422(run):
    container, response = run([_booking()], {"appointment_at": _future_at(hour=7)})
    status, payload = _status_body(response)
    assert status == 422
    assert "clinic hours" in payload["error"]
    assert container.replaced == []


def test_past_appointment_is_422(run):
    container, response = run(
        [_booking()], {"appointment_at": "2026-12-01T10:30:00+11:00"}
    )
    status, payload = _status_body(response)
    assert status == 422
    assert "in the past" in payload["error"]
    assert container.replaced == []


def test_double_booked_practitioner_is_422(run):
    at = _future_at()
    existing = _booking(
        id="B-2", booking_id="B-2", appointment_at=at, appointment_date=at[:10]
    )
    container, response = run(
        [_booking(), existing], {"appointment_at": _future_at(hour=11, minute=0)}
    )
    status, payload = _status_body(response)
    assert status == 422
    assert "already has an appointment" in payload["error"]
    assert container.replaced == []


def test_back_to_back_with_the_same_practitioner_is_200(run):
    at = _future_at(hour=10, minute=30)
    existing = _booking(
        id="B-2", booking_id="B-2", appointment_at=at, appointment_date=at[:10]
    )
    # Existing 10:30–11:30; new one starts at 11:30.
    container, response = run(
        [_booking(), existing], {"appointment_at": _future_at(hour=11, minute=30)}
    )
    status, _payload = _status_body(response)
    assert status == 200
    assert len(container.replaced) == 1


def test_bad_configuration_is_500_not_400(monkeypatch):
    """A missing Cosmos setting is a server error, not a bad request.

    The endpoint validates its configuration before parsing the
    body: a valid request must not get a confusing 400 when the
    problem is the server's own settings.
    """
    monkeypatch.delenv("COSMOS_KEY", raising=False)
    container = FakeContainer([_booking()])
    monkeypatch.setattr(fn, "_cosmos_container", lambda: container)
    status, payload = _status_body(
        fn.main(_request({"appointment_at": _future_at()}))
    )
    assert status == 500
    assert "COSMOS_KEY" in payload["error"]
    assert container.replaced == []
