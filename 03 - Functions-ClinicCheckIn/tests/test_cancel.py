"""Tests for shared.cancel — the cancellation rules.

Pure rules, no Azure needed: the reason parsing, the cancellation
fields, and every rejection (already cancelled, already checked
in, not confirmed, the slot already started). All times are
December in Sydney, so the offset is +11:00 (AEDT).
"""

from datetime import datetime

import pytest

from shared.cancel import MAX_REASON_LEN, cancel_booking, parse_reason
from shared.checkin import SYDNEY

# A 10:30 appointment, 60 minutes, with Emma Walsh — the same
# shape the reminders case stores.
APPOINTMENT_AT = "2026-12-10T10:30:00+11:00"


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
        "appointment_at": APPOINTMENT_AT,
        "appointment_date": "2026-12-10",
        "reminder_sent": True,
        "reminded_at": "2026-12-09T17:00:00+11:00",
        "attended": False,
        "checked_in_at": "",
    }

    item.update(overrides)
    return item


def _at(hour, minute=0):
    return datetime(2026, 12, 10, hour, minute, tzinfo=SYDNEY)


# parse_reason


def test_parse_reason_trims_and_keeps_a_reason():
    assert parse_reason("  patient unwell  ") == "patient unwell"


def test_parse_reason_none_and_blank_are_no_reason():
    assert parse_reason(None) is None
    assert parse_reason("") is None
    assert parse_reason("   ") is None


def test_parse_reason_rejects_a_non_string_reason():
    with pytest.raises(ValueError, match="reason must be a string"):
        parse_reason(42)


def test_parse_reason_rejects_an_overlong_reason():
    with pytest.raises(ValueError, match="500 characters or fewer"):
        parse_reason("x" * (MAX_REASON_LEN + 1))


def test_parse_reason_accepts_exactly_the_limit():
    assert parse_reason("x" * MAX_REASON_LEN) == "x" * MAX_REASON_LEN


# cancel_booking — happy paths


def test_cancel_writes_status_time_and_reason():
    result = cancel_booking(_booking(), "patient unwell", _at(9, 0))
    assert result == {
        "status": "cancelled",
        "cancelled_at": "2026-12-10T09:00:00+11:00",
        "cancellation_reason": "patient unwell",
    }


def test_cancel_without_a_reason_stores_none():
    result = cancel_booking(_booking(), None, _at(9, 0))
    assert result["status"] == "cancelled"
    assert result["cancelled_at"] == "2026-12-10T09:00:00+11:00"
    assert result["cancellation_reason"] is None


def test_cancel_one_minute_before_the_slot_is_allowed():
    # The slot has not started yet, so the patient can still
    # cancel — the boundary is the slot start, not an hour before.
    result = cancel_booking(_booking(), None, _at(10, 29))
    assert result["status"] == "cancelled"


# cancel_booking — rejections


def test_cancel_rejects_an_already_cancelled_booking():
    cancelled = _booking(
        status="cancelled",
        cancelled_at="2026-12-10T08:00:00+11:00",
        cancellation_reason="patient unwell",
    )
    with pytest.raises(ValueError, match="already cancelled"):
        cancel_booking(cancelled, "changed mind", _at(9, 0))


def test_cancel_rejects_cancelled_regardless_of_case():
    # The status is a word the clinic typed — "Cancelled" is a
    # cancellation, not a different status.
    with pytest.raises(ValueError, match="already cancelled"):
        cancel_booking(_booking(status="Cancelled"), None, _at(9, 0))


def test_cancel_rejects_an_already_checked_in_booking():
    checked_in = _booking(
        attended=True,
        checked_in_at="2026-12-10T10:20:00+11:00",
        check_in_status="early",
    )
    with pytest.raises(ValueError, match="already checked in"):
        cancel_booking(checked_in, None, _at(10, 25))


def test_cancel_rejects_an_unconfirmed_booking():
    with pytest.raises(ValueError, match="no confirmed appointment"):
        cancel_booking(_booking(appointment_at=""), None, _at(9, 0))


def test_cancel_rejects_an_unparseable_appointment():
    with pytest.raises(ValueError, match="no confirmed appointment"):
        cancel_booking(
            _booking(appointment_at="2026-12-10T10:30:00"), None, _at(9, 0)
        )


def test_cancel_rejects_a_slot_that_has_started():
    # At exactly the slot start the session has begun — "before
    # the slot starts" is read literally, so that is too late.
    with pytest.raises(ValueError, match="too late.*10:30"):
        cancel_booking(_booking(), None, _at(10, 30))


def test_cancel_rejects_a_slot_in_progress_and_names_the_start():
    with pytest.raises(ValueError, match="too late.*10:30"):
        cancel_booking(_booking(), None, _at(10, 45))


def test_cancel_rejects_naive_now():
    with pytest.raises(ValueError, match="timezone-aware"):
        cancel_booking(_booking(), None, datetime(2026, 12, 10, 9, 0))
