"""Tests for CancelCheckIn.main — the HTTP wiring, with faked Cosmos DB.

The rules themselves are covered in test_cancel.py. These tests
prove the endpoint reads the booking, returns the right status
for each case (200 / 400 / 404 / 422 / 500), writes the
cancellation back, and never rewrites an existing cancellation.
Cosmos DB is faked; nothing here touches Azure.

The cancellation moment is the real clock (datetime.now(SYDNEY)
inside main), so the wiring tests use appointments relative to
now — a slot starting in two hours is cancellable whenever the
test runs, and one that started 10 minutes ago is not.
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
    "cancel_check_in",
    os.path.join(os.path.dirname(__file__), "..", "CancelCheckIn", "__init__.py"),
)

fn = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fn)


def _booking(**overrides):
    # A confirmed appointment starting in two hours, 60 minutes
    # long — cancellable (before the slot starts) whenever the
    # test runs.
    start = datetime.now(SYDNEY) + timedelta(hours=2)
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
        url=f"/api/CancelCheckIn/{booking_id}" if booking_id else "/api/CancelCheckIn",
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


def test_happy_path_cancels_and_writes_cancellation_fields(run):
    booking = _booking()
    container, response = run([booking], body={"reason": "patient unwell"})

    status, payload = _status_body(response)

    assert status == 200
    assert payload["status"] == "cancelled"
    assert payload["cancelled_at"]
    assert payload["cancellation_reason"] == "patient unwell"

    # The appointment itself is kept — the record shows what was
    # cancelled, not just that something was.
    assert payload["appointment_at"] == booking["appointment_at"]

    assert len(container.replaced) == 1

    item, body = container.replaced[0]

    assert item == "B-1"
    assert body["status"] == "cancelled"
    assert body["cancelled_at"]
    assert body["cancellation_reason"] == "patient unwell"


def test_cancel_with_empty_body_works(run):
    # A cancellation carries no payload beyond an optional reason
    # — an empty body is valid, not a malformed request, and the
    # reason is stored as None.
    container, response = run([_booking()], body=None)

    status, payload = _status_body(response)

    assert status == 200
    assert payload["status"] == "cancelled"
    assert payload["cancellation_reason"] is None
    assert len(container.replaced) == 1


def test_cancel_reason_from_body_is_stored_trimmed(run):
    container, response = run([_booking()], body={"reason": "  car broke down  "})

    status, payload = _status_body(response)

    assert status == 200
    assert payload["cancellation_reason"] == "car broke down"


def test_booking_id_can_come_from_the_body(run):
    container, response = run(
        [_booking()], body={"booking_id": "B-1", "reason": "unwell"}, booking_id=""
    )

    status, payload = _status_body(response)

    assert status == 200
    assert payload["status"] == "cancelled"


def test_already_cancelled_returns_the_stored_document(run):
    stored = _booking(
        status="cancelled",
        cancelled_at="2026-12-11T08:00:00+11:00",
        cancellation_reason="patient unwell",
    )

    # The stored document keeps its original cancellation time and
    # reason — a retry does not rewrite it.
    container, response = run([stored], body={"reason": "changed mind"})

    status, payload = _status_body(response)

    assert status == 200
    assert payload["cancelled_at"] == "2026-12-11T08:00:00+11:00"
    assert payload["cancellation_reason"] == "patient unwell"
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


def test_non_string_reason_is_400(run):
    container, response = run([_booking()], body={"reason": 42})

    status, payload = _status_body(response)

    assert status == 400
    assert "reason must be a string" in payload["error"]
    assert container.replaced == []


def test_overlong_reason_is_400(run):
    container, response = run([_booking()], body={"reason": "x" * 501})

    status, payload = _status_body(response)

    assert status == 400
    assert "500 characters or fewer" in payload["error"]
    assert container.replaced == []


def test_unconfirmed_booking_is_422(run):
    container, response = run([_booking(appointment_at="")], body=None)

    status, payload = _status_body(response)

    assert status == 422
    assert "no confirmed appointment" in payload["error"]
    assert container.replaced == []


def test_checked_in_booking_is_422(run):
    checked_in = _booking(
        attended=True,
        checked_in_at="2026-12-11T10:20:00+11:00",
        check_in_status="early",
    )
    container, response = run([checked_in], body=None)

    status, payload = _status_body(response)

    assert status == 422
    assert "already checked in" in payload["error"]
    assert container.replaced == []


def test_started_appointment_is_422(run):
    # A slot that started 10 minutes ago: the patient is late or a
    # no-show, not a cancellation.
    start = datetime.now(SYDNEY) - timedelta(minutes=10)
    container, response = run([_booking(appointment_at=start.isoformat())], body=None)

    status, payload = _status_body(response)

    assert status == 422
    assert "too late" in payload["error"]
    assert container.replaced == []


def test_missing_cosmos_setting_is_500(run, monkeypatch):
    # A bad configuration fails loudly before the booking is
    # read — a 500 the operator can see, not a 400 on a valid
    # cancellation.
    monkeypatch.delenv("COSMOS_KEY")

    container, response = run([_booking()], body=None)

    status, payload = _status_body(response)

    assert status == 500
    assert "COSMOS_KEY" in payload["error"]
    assert container.replaced == []
