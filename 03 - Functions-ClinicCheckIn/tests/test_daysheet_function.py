"""Tests for DaySheet.main — the HTTP wiring, with faked Cosmos DB.

The rules themselves are covered in test_daysheet.py. These tests
prove the endpoint reads the date, returns the right status for
each case (200 / 400 / 500), queries by appointment_date, and
never invents a booking. Cosmos DB is faked; nothing here touches
Azure.

The sheet is built against the real clock (datetime.now(SYDNEY)
inside main), so the wiring tests use appointments relative to
now — a slot starting in 10 minutes is booked whenever the test
runs, and one that started 10 minutes ago is late.
"""

import importlib.util
import json
import os
import sys
from datetime import datetime, timedelta, timezone

import azure.functions as func
import pytest

CASE_ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.abspath(CASE_ROOT))

from shared.checkin import SYDNEY  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "day_sheet_fn",
    os.path.join(os.path.dirname(__file__), "..", "DaySheet", "__init__.py"),
)
fn = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fn)


def _booking(**overrides):
    # A confirmed appointment starting 10 minutes from now,
    # 60 minutes long — booked, inside the day, whenever the
    # test runs.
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
    by appointment_date and records the queries."""

    def __init__(self, items):
        self.items = list(items)
        self.queries = []

    def query_items(self, query, parameters, enable_cross_partition_query=False):
        self.queries.append((query, parameters, enable_cross_partition_query))
        params = {p["name"]: p["value"] for p in parameters}
        if "@date" in params:
            return [
                i for i in self.items
                if i.get("appointment_date") == params["@date"]
            ]
        return list(self.items)


def _request(date=None):
    """A real HttpRequest, the way the Functions host builds one."""
    return func.HttpRequest(
        method="GET",
        url="/api/DaySheet",
        headers={},
        params={"date": date} if date else {},
        route_params={},
        body=b"",
    )


@pytest.fixture
def run(monkeypatch):
    """Run main() against a fake container.

    Returns a callable: go(items, date) -> (container, response).
    """

    def go(items, date=None):
        container = FakeContainer(items)
        monkeypatch.setattr(fn, "_cosmos_container", lambda: container)
        response = fn.main(_request(date))
        return container, response

    return go


def _status_body(response):
    return response.status_code, json.loads(response.get_body().decode("utf-8"))


def test_happy_path_returns_the_day_sheet(run):
    today = datetime.now(SYDNEY).date().isoformat()
    container, response = run([_booking()], date=today)
    status, payload = _status_body(response)
    assert status == 200
    assert payload["date"] == today
    assert len(payload["bookings"]) == 1
    row = payload["bookings"][0]
    assert row["booking_id"] == "B-1"
    assert row["name"] == "Alex Chen"
    assert row["status"] == "booked"
    assert row["minutes_until"] > 0
    assert payload["summary"] == {
        "total": 1,
        "checked_in": 0,
        "still_expected": 1,
        "late": 0,
        "no_show_risk": 0,
    }
    # The query asked Cosmos for this date, and only this date.
    assert len(container.queries) == 1
    _, parameters, cross = container.queries[0]
    assert {"name": "@date", "value": today} in parameters
    assert cross is True


def test_default_date_is_today_utc_when_no_param(run):
    # No ?date= means today in UTC — the sheet is for the UTC
    # date, so the booking is seeded on it.
    today_utc = datetime.now(timezone.utc).date().isoformat()
    container, response = run([_booking(appointment_date=today_utc)], date=None)
    status, payload = _status_body(response)
    assert status == 200
    assert payload["date"] == today_utc
    assert len(payload["bookings"]) == 1


def test_bad_date_is_400(run):
    container, response = run([_booking()], date="10-12-2026")
    status, payload = _status_body(response)
    assert status == 400
    assert "YYYY-MM-DD" in payload["error"]
    assert container.queries == []


def test_empty_day_returns_empty_bookings_and_zero_summary(run):
    today = datetime.now(SYDNEY).date().isoformat()
    container, response = run([], date=today)
    status, payload = _status_body(response)
    assert status == 200
    assert payload["bookings"] == []
    assert payload["summary"] == {
        "total": 0,
        "checked_in": 0,
        "still_expected": 0,
        "late": 0,
        "no_show_risk": 0,
    }


def test_checked_in_and_late_rows_come_from_the_store(run):
    today = datetime.now(SYDNEY).date().isoformat()
    start = datetime.now(SYDNEY)
    checked_in = _booking(
        booking_id="B-1", id="B-1",
        appointment_at=(start - timedelta(minutes=30)).isoformat(),
        attended=True,
        checked_in_at=(start - timedelta(minutes=35)).isoformat(),
        check_in_status="early",
    )
    late = _booking(
        booking_id="B-2", id="B-2", name="Ben",
        appointment_at=(start - timedelta(minutes=10)).isoformat(),
    )
    container, response = run([late, checked_in], date=today)
    status, payload = _status_body(response)
    assert status == 200
    rows = {row["booking_id"]: row for row in payload["bookings"]}
    assert rows["B-1"]["status"] == "checked-in"
    assert rows["B-1"]["check_in_status"] == "early"
    assert rows["B-2"]["status"] == "late"
    assert payload["summary"]["checked_in"] == 1
    assert payload["summary"]["late"] == 1
    assert payload["summary"]["still_expected"] == 1


def test_query_filters_by_appointment_date(run):
    today = datetime.now(SYDNEY).date().isoformat()
    tomorrow = (datetime.now(SYDNEY) + timedelta(days=1)).date().isoformat()
    other_day = _booking(
        booking_id="B-9", id="B-9", name="Tomorrow",
        appointment_at=(datetime.now(SYDNEY) + timedelta(days=1)).isoformat(),
        appointment_date=tomorrow,
    )
    container, response = run([_booking(), other_day], date=today)
    status, payload = _status_body(response)
    assert status == 200
    assert [row["booking_id"] for row in payload["bookings"]] == ["B-1"]


def test_missing_cosmos_setting_is_500(run, monkeypatch):
    # A bad configuration fails loudly before the bookings are
    # read — a 500 the operator can see, not a 400 on a valid
    # request.
    today = datetime.now(SYDNEY).date().isoformat()
    monkeypatch.delenv("COSMOS_KEY")
    container, response = run([_booking()], date=today)
    status, payload = _status_body(response)
    assert status == 500
    assert "COSMOS_KEY" in payload["error"]
    assert container.queries == []
