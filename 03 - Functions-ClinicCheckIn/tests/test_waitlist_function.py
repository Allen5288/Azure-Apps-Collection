"""Tests for JoinWaitlist, Waitlist and ClaimWaitlist — the HTTP
wiring, with faked Cosmos DB — plus the offer a cancellation
makes to the waitlist (CancelCheckIn, day 3, extended on day 4).

The rules themselves are covered in test_waitlist.py. These
tests prove the endpoints read and write the right documents,
return the right status for each case (200 / 201 / 400 / 404 /
422 / 500), never create a second place in line for the same
patient, and re-book a freed slot to the patient who claims it.
Cosmos DB is faked; nothing here touches Azure.

The clock is the real one (datetime.now(SYDNEY) inside main),
so the wiring tests use dates relative to now — tomorrow is
always a joinable day, and an offer made now always has two
hours left to run.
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

JOIN_SPEC = importlib.util.spec_from_file_location(
    "join_waitlist",
    os.path.join(os.path.dirname(__file__), "..", "JoinWaitlist", "__init__.py"),
)
join_fn = importlib.util.module_from_spec(JOIN_SPEC)
JOIN_SPEC.loader.exec_module(join_fn)

LIST_SPEC = importlib.util.spec_from_file_location(
    "waitlist_list",
    os.path.join(os.path.dirname(__file__), "..", "Waitlist", "__init__.py"),
)
list_fn = importlib.util.module_from_spec(LIST_SPEC)
LIST_SPEC.loader.exec_module(list_fn)

CLAIM_SPEC = importlib.util.spec_from_file_location(
    "claim_waitlist",
    os.path.join(os.path.dirname(__file__), "..", "ClaimWaitlist", "__init__.py"),
)
claim_fn = importlib.util.module_from_spec(CLAIM_SPEC)
CLAIM_SPEC.loader.exec_module(claim_fn)

CANCEL_SPEC = importlib.util.spec_from_file_location(
    "cancel_check_in",
    os.path.join(os.path.dirname(__file__), "..", "CancelCheckIn", "__init__.py"),
)
cancel_fn = importlib.util.module_from_spec(CANCEL_SPEC)
CANCEL_SPEC.loader.exec_module(cancel_fn)


def _tomorrow():
    return (datetime.now(SYDNEY) + timedelta(days=1)).date()


def _waitlist_entry(**overrides):
    # A waiting entry for Emma Walsh tomorrow, joined now.
    item = {
        "id": "W-abcdef01",
        "kind": "waitlist",
        "name": "Sam Lee",
        "phone": "+61412345678",
        "practitioner": "Emma Walsh",
        "appointment_date": _tomorrow().isoformat(),
        "session_type": "initial",
        "waitlisted_at": datetime.now(SYDNEY).isoformat(),
        "status": "waiting",
        "offered_booking_id": None,
        "offered_at": None,
        "offer_expires_at": None,
        "claimed_at": None,
    }
    item.update(overrides)
    return item


def _cancelled_booking(**overrides):
    # A booking Emma Walsh had tomorrow, cancelled this morning.
    start = datetime.now(SYDNEY) + timedelta(days=1, hours=2)
    item = {
        "id": "B-1",
        "booking_id": "B-1",
        "name": "Alex Chen",
        "phone": "+61499999999",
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
        "status": "cancelled",
        "cancelled_at": datetime.now(SYDNEY).isoformat(),
        "cancellation_reason": "patient unwell",
    }
    item.update(overrides)
    return item


def _confirmed_booking(**overrides):
    # A confirmed appointment starting in two hours — cancellable
    # (before the slot starts) whenever the test runs.
    start = datetime.now(SYDNEY) + timedelta(hours=2)
    item = {
        "id": "B-1",
        "booking_id": "B-1",
        "name": "Alex Chen",
        "phone": "+61499999999",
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
    """Stands in for the Cosmos DB container: answers the queries
    by id and by kind / practitioner / date, and records the
    writes."""

    _FIELD_FOR_PARAM = {
        "@id": "id",
        "@kind": "kind",
        "@practitioner": "practitioner",
        "@date": "appointment_date",
        "@phone": "phone",
    }

    def __init__(self, items):
        self.items = list(items)
        self.queries = []
        self.created = []
        self.replaced = []

    def query_items(self, query, parameters, enable_cross_partition_query=False):
        self.queries.append((query, parameters, enable_cross_partition_query))
        params = {p["name"]: p["value"] for p in parameters}
        found = list(self.items)
        for name, value in params.items():
            field = self._FIELD_FOR_PARAM.get(name)
            if field is not None:
                found = [i for i in found if i.get(field) == value]
        return found

    def create_item(self, body):
        self.created.append(body)
        self.items.append(body)
        return body

    def replace_item(self, item, body):
        self.replaced.append((item, body))
        for index, stored in enumerate(self.items):
            if stored.get("id") == item:
                self.items[index] = body


def _join_request(body=None, raw=None):
    return func.HttpRequest(
        method="POST",
        url="/api/JoinWaitlist",
        headers={"Content-Type": "application/json"},
        params={},
        route_params={},
        body=raw if raw is not None else (
            json.dumps(body).encode("utf-8") if body is not None else b""
        ),
    )


def _list_request(practitioner=None, date=None):
    params = {}
    if practitioner is not None:
        params["practitioner"] = practitioner
    if date is not None:
        params["date"] = date
    return func.HttpRequest(
        method="GET",
        url="/api/Waitlist",
        headers={},
        params=params,
        route_params={},
        body=b"",
    )


def _claim_request(waitlist_id="W-abcdef01", body=None, raw=None):
    return func.HttpRequest(
        method="POST",
        url=f"/api/ClaimWaitlist/{waitlist_id}" if waitlist_id else "/api/ClaimWaitlist",
        headers={"Content-Type": "application/json"},
        params={},
        route_params={"waitlistId": waitlist_id} if waitlist_id else {},
        body=raw if raw is not None else (
            json.dumps(body).encode("utf-8") if body is not None else b""
        ),
    )


def _cancel_request(booking_id="B-1", body=None):
    return func.HttpRequest(
        method="POST",
        url=f"/api/CancelCheckIn/{booking_id}",
        headers={"Content-Type": "application/json"},
        params={},
        route_params={"bookingId": booking_id},
        body=json.dumps(body).encode("utf-8") if body is not None else b"",
    )


def _status_body(response):
    return response.status_code, json.loads(response.get_body().decode("utf-8"))


@pytest.fixture
def join(monkeypatch):
    def go(items, body=None, raw=None):
        container = FakeContainer(items)
        monkeypatch.setattr(join_fn, "_cosmos_container", lambda: container)
        response = join_fn.main(_join_request(body, raw))
        return container, response

    return go


@pytest.fixture
def list_waitlist(monkeypatch):
    def go(items, practitioner="Emma Walsh", date=None):
        container = FakeContainer(items)
        monkeypatch.setattr(list_fn, "_cosmos_container", lambda: container)
        response = list_fn.main(_list_request(practitioner, date))
        return container, response

    return go


@pytest.fixture
def claim(monkeypatch):
    def go(items, waitlist_id="W-abcdef01", body=None, raw=None):
        container = FakeContainer(items)
        monkeypatch.setattr(claim_fn, "_cosmos_container", lambda: container)
        response = claim_fn.main(_claim_request(waitlist_id, body, raw))
        return container, response

    return go


@pytest.fixture
def cancel(monkeypatch):
    def go(items, body=None):
        container = FakeContainer(items)
        monkeypatch.setattr(cancel_fn, "_cosmos_container", lambda: container)
        response = cancel_fn.main(_cancel_request(body=body))
        return container, response

    return go


def _join_body(**overrides):
    body = {
        "name": "Sam Lee",
        "phone": "+61412345678",
        "practitioner": "Emma Walsh",
        "date": _tomorrow().isoformat(),
        "session_type": "initial",
    }
    body.update(overrides)
    return body


def _offered_entry(**overrides):
    now = datetime.now(SYDNEY)
    item = _waitlist_entry(
        status="offered",
        offered_booking_id="B-1",
        offered_at=now.isoformat(),
        offer_expires_at=(now + timedelta(hours=2)).isoformat(),
    )
    item.update(overrides)
    return item


# --- JoinWaitlist ------------------------------------------------------


def test_join_happy_path_creates_entry_at_position_one(join):
    container, response = join([], body=_join_body())

    status, payload = _status_body(response)

    assert status == 201
    assert payload["kind"] == "waitlist"
    assert payload["id"].startswith("W-")
    assert payload["name"] == "Sam Lee"
    assert payload["phone"] == "+61412345678"
    assert payload["practitioner"] == "Emma Walsh"
    assert payload["appointment_date"] == _tomorrow().isoformat()
    assert payload["status"] == "waiting"
    assert payload["position"] == 1
    assert len(container.created) == 1


def test_join_second_patient_is_position_two(join):
    first = _waitlist_entry()

    container, response = join(
        [first], body=_join_body(name="Jo Park", phone="+61411111111")
    )

    status, payload = _status_body(response)

    assert status == 201
    assert payload["position"] == 2
    assert len(container.created) == 1


def test_join_twice_returns_the_stored_entry_at_the_same_position(join):
    stored = _waitlist_entry()

    container, response = join([stored], body=_join_body())

    status, payload = _status_body(response)

    # A retry after a lost response does not create a second place
    # in line, and the original join time stands.
    assert status == 200
    assert payload["id"] == stored["id"]
    assert payload["waitlisted_at"] == stored["waitlisted_at"]
    assert payload["position"] == 1
    assert container.created == []


def test_join_missing_body_is_400(join):
    container, response = join([], body=None)

    status, payload = _status_body(response)

    assert status == 400
    assert container.created == []


def test_join_bad_json_is_400(join):
    container, response = join([], raw=b"{not json")

    status, payload = _status_body(response)

    assert status == 400
    assert container.created == []


def test_join_bad_phone_is_400(join):
    container, response = join([], body=_join_body(phone="0412345678"))

    status, payload = _status_body(response)

    assert status == 400
    assert "Australian mobile" in payload["error"]
    assert container.created == []


def test_join_past_date_is_400(join):
    yesterday = (datetime.now(SYDNEY) - timedelta(days=1)).date()
    container, response = join([], body=_join_body(date=yesterday.isoformat()))

    status, payload = _status_body(response)

    assert status == 400
    assert "in the past" in payload["error"]
    assert container.created == []


def test_join_missing_cosmos_setting_is_500(join, monkeypatch):
    monkeypatch.delenv("COSMOS_KEY")

    container, response = join([], body=_join_body())

    status, payload = _status_body(response)

    assert status == 500
    assert "COSMOS_KEY" in payload["error"]
    assert container.created == []


# --- Waitlist (list) ---------------------------------------------------


def test_list_happy_path_returns_rows_in_line_order(list_waitlist):
    second = _waitlist_entry(
        id="W-2",
        name="Jo Park",
        phone="+61411111111",
        waitlisted_at=(datetime.now(SYDNEY) + timedelta(minutes=5)).isoformat(),
    )
    first = _waitlist_entry(id="W-1")

    container, response = list_waitlist(
        [second, first], date=_tomorrow().isoformat()
    )

    status, payload = _status_body(response)

    assert status == 200
    assert payload["practitioner"] == "Emma Walsh"
    assert payload["date"] == _tomorrow().isoformat()
    assert [row["waitlist_id"] for row in payload["entries"]] == ["W-1", "W-2"]
    assert [row["position"] for row in payload["entries"]] == [1, 2]
    assert payload["summary"] == {
        "total": 2,
        "waiting": 2,
        "offered": 0,
        "expired": 0,
    }


def test_list_empty_day_returns_an_empty_list(list_waitlist):
    container, response = list_waitlist([], date=_tomorrow().isoformat())

    status, payload = _status_body(response)

    assert status == 200
    assert payload["entries"] == []
    assert payload["summary"] == {
        "total": 0,
        "waiting": 0,
        "offered": 0,
        "expired": 0,
    }


def test_list_missing_practitioner_is_400(list_waitlist):
    container, response = list_waitlist([], practitioner=None)

    status, payload = _status_body(response)

    assert status == 400
    assert "practitioner" in payload["error"]


def test_list_bad_date_is_400(list_waitlist):
    container, response = list_waitlist([], date="12/12/2026")

    status, payload = _status_body(response)

    assert status == 400
    assert "YYYY-MM-DD" in payload["error"]


def test_list_shows_an_expired_offer_as_expired(list_waitlist):
    now = datetime.now(SYDNEY)
    entry = _offered_entry(
        offered_at=(now - timedelta(hours=3)).isoformat(),
        offer_expires_at=(now - timedelta(hours=1)).isoformat(),
    )

    container, response = list_waitlist([entry], date=_tomorrow().isoformat())

    status, payload = _status_body(response)

    assert status == 200
    assert payload["entries"][0]["status"] == "expired"
    assert payload["summary"]["expired"] == 1


def test_list_missing_cosmos_setting_is_500(list_waitlist, monkeypatch):
    monkeypatch.delenv("COSMOS_KEY")

    container, response = list_waitlist([], date=_tomorrow().isoformat())

    status, payload = _status_body(response)

    assert status == 500
    assert "COSMOS_KEY" in payload["error"]


# --- ClaimWaitlist -----------------------------------------------------


def test_claim_happy_path_rebooks_the_slot(claim):
    entry = _offered_entry()
    booking = _cancelled_booking()

    container, response = claim([entry, booking])

    status, payload = _status_body(response)

    assert status == 200
    assert payload["waitlist"]["status"] == "claimed"
    assert payload["waitlist"]["claimed_at"]
    assert payload["booking"]["name"] == "Sam Lee"
    assert payload["booking"]["phone"] == "+61412345678"
    assert payload["booking"]["attended"] is False
    assert "status" not in payload["booking"]
    assert "cancelled_at" not in payload["booking"]
    assert "cancellation_reason" not in payload["booking"]
    # The slot's own details stay — the patient takes the slot as
    # it is.
    assert payload["booking"]["appointment_at"] == booking["appointment_at"]
    assert payload["booking"]["duration_min"] == 60
    assert payload["booking"]["price_aud"] == 120

    assert len(container.replaced) == 2
    replaced_ids = {item for item, _ in container.replaced}
    assert replaced_ids == {"W-abcdef01", "B-1"}


def test_claim_twice_returns_the_stored_entry_with_no_rewrite(claim):
    entry = _offered_entry(
        status="claimed",
        claimed_at=datetime.now(SYDNEY).isoformat(),
    )
    booking = _cancelled_booking(
        name="Sam Lee",
        phone="+61412345678",
        attended=False,
        checked_in_at="",
    )
    booking.pop("status")
    booking.pop("cancelled_at")
    booking.pop("cancellation_reason")

    container, response = claim([entry, booking])

    status, payload = _status_body(response)

    assert status == 200
    assert payload["waitlist"]["claimed_at"] == entry["claimed_at"]
    assert payload["booking"]["name"] == "Sam Lee"
    assert container.replaced == []


def test_claim_waiting_entry_with_no_offer_is_422(claim):
    container, response = claim([_waitlist_entry(), _cancelled_booking()])

    status, payload = _status_body(response)

    assert status == 422
    assert "no live offer" in payload["error"]
    assert container.replaced == []


def test_claim_expired_offer_is_422(claim):
    now = datetime.now(SYDNEY)
    entry = _offered_entry(
        offered_at=(now - timedelta(hours=3)).isoformat(),
        offer_expires_at=(now - timedelta(hours=1)).isoformat(),
    )

    container, response = claim([entry, _cancelled_booking()])

    status, payload = _status_body(response)

    assert status == 422
    assert "expired" in payload["error"]
    assert container.replaced == []


def test_claim_slot_taken_by_someone_else_is_422(claim):
    # The booking is no longer cancelled — someone re-booked it.
    booking = _cancelled_booking()
    booking.pop("status")
    booking.pop("cancelled_at")
    booking.pop("cancellation_reason")

    container, response = claim([_offered_entry(), booking])

    status, payload = _status_body(response)

    assert status == 422
    assert "no longer cancelled" in payload["error"]
    assert container.replaced == []


def test_claim_missing_booking_is_422(claim):
    container, response = claim([_offered_entry()])

    status, payload = _status_body(response)

    assert status == 422
    assert "no longer exists" in payload["error"]
    assert container.replaced == []


def test_claim_unknown_entry_is_404(claim):
    container, response = claim([_cancelled_booking()])

    status, payload = _status_body(response)

    assert status == 404
    assert "W-abcdef01" in payload["error"]
    assert container.replaced == []


def test_claim_booking_document_is_not_a_waitlist_entry(claim):
    container, response = claim(
        [_cancelled_booking()], waitlist_id="B-1"
    )

    status, payload = _status_body(response)

    assert status == 404
    assert container.replaced == []


def test_claim_waitlist_id_can_come_from_the_body(claim):
    container, response = claim(
        [_offered_entry(), _cancelled_booking()],
        waitlist_id="",
        body={"waitlist_id": "W-abcdef01"},
    )

    status, payload = _status_body(response)

    assert status == 200
    assert payload["waitlist"]["status"] == "claimed"


def test_claim_missing_waitlist_id_is_400(claim):
    container, response = claim(
        [_offered_entry(), _cancelled_booking()], waitlist_id=""
    )

    status, payload = _status_body(response)

    assert status == 400
    assert "waitlist_id" in payload["error"]
    assert container.replaced == []


def test_claim_bad_json_is_400(claim):
    container, response = claim(
        [_offered_entry(), _cancelled_booking()], raw=b"{not json"
    )

    status, payload = _status_body(response)

    assert status == 400
    assert container.replaced == []


def test_claim_missing_cosmos_setting_is_500(claim, monkeypatch):
    monkeypatch.delenv("COSMOS_KEY")

    container, response = claim([_offered_entry(), _cancelled_booking()])

    status, payload = _status_body(response)

    assert status == 500
    assert "COSMOS_KEY" in payload["error"]
    assert container.replaced == []


# --- Offer on cancellation (CancelCheckIn, day 4) ----------------------


def test_cancel_offers_the_freed_slot_to_the_first_in_line(cancel):
    booking = _confirmed_booking()
    waiting = _waitlist_entry(
        appointment_date=booking["appointment_date"],
        waitlisted_at=datetime.now(SYDNEY).isoformat(),
    )

    container, response = cancel([booking, waiting], body={"reason": "unwell"})

    status, payload = _status_body(response)

    assert status == 200
    assert payload["status"] == "cancelled"

    # The cancellation wrote the booking, and the offer wrote the
    # waitlist entry — two writes, and the entry now holds the
    # offer with a two-hour expiry.
    assert len(container.replaced) == 2
    offered = next(
        body for _, body in container.replaced if body.get("kind") == "waitlist"
    )
    assert offered["status"] == "offered"
    assert offered["offered_booking_id"] == "B-1"
    assert offered["offered_at"]
    assert offered["offer_expires_at"]


def test_cancel_with_nobody_waiting_writes_only_the_cancellation(cancel):
    container, response = cancel([_confirmed_booking()], body=None)

    status, payload = _status_body(response)

    assert status == 200
    assert payload["status"] == "cancelled"
    assert len(container.replaced) == 1


def test_cancel_does_not_offer_to_another_practitioners_line(cancel):
    booking = _confirmed_booking()
    waiting = _waitlist_entry(
        practitioner="Liam Chen",
        appointment_date=booking["appointment_date"],
    )

    container, response = cancel([booking, waiting], body=None)

    status, payload = _status_body(response)

    assert status == 200
    assert len(container.replaced) == 1


def test_cancel_does_not_offer_to_another_days_line(cancel):
    booking = _confirmed_booking()
    waiting = _waitlist_entry(
        appointment_date=(
            datetime.now(SYDNEY) + timedelta(days=3)
        ).date().isoformat(),
    )

    container, response = cancel([booking, waiting], body=None)

    status, payload = _status_body(response)

    assert status == 200
    assert len(container.replaced) == 1
