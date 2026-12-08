"""Tests for shared.checkin — the check-in rules.

Pure rules, no Azure needed: the window, the early / on-time /
late status, and every rejection (not confirmed, cancelled,
too early, too late). All times are December in Sydney, so the
offset is +11:00 (AEDT).
"""

from datetime import datetime, timedelta

import pytest

from shared.checkin import (
    SYDNEY,
    check_in,
    check_in_status,
    check_in_window,
    parse_moment,
)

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


# parse_moment


def test_parse_moment_accepts_offset_and_z():
    assert parse_moment("2026-12-10T10:30:00+11:00") is not None
    assert parse_moment("2026-12-09T23:30:00Z") is not None


def test_parse_moment_rejects_naive_and_garbage():
    assert parse_moment("2026-12-10T10:30:00") is None
    assert parse_moment("tomorrow at half past ten") is None
    assert parse_moment("") is None
    assert parse_moment(None) is None


# check_in_window


def test_window_opens_30_minutes_before_and_closes_at_end():
    opens, closes = check_in_window(_booking())
    assert opens == datetime(2026, 12, 10, 10, 0, tzinfo=SYDNEY)
    assert closes == datetime(2026, 12, 10, 11, 30, tzinfo=SYDNEY)


def test_window_none_without_a_confirmed_appointment():
    assert check_in_window(_booking(appointment_at="")) is None
    assert check_in_window(_booking(appointment_at="2026-12-10T10:30:00")) is None


def test_window_none_without_a_usable_duration():
    assert check_in_window(_booking(duration_min=0)) is None
    assert check_in_window(_booking(duration_min="sixty")) is None


# check_in_status


def test_status_early_on_time_late():
    start = datetime(2026, 12, 10, 10, 30, tzinfo=SYDNEY)
    assert check_in_status(start, _at(10, 15)) == "early"
    assert check_in_status(start, _at(10, 30)) == "on-time"
    assert check_in_status(start, _at(10, 45)) == "on-time"
    assert check_in_status(start, _at(10, 46)) == "late"
    assert check_in_status(start, _at(11, 30)) == "late"


# check_in — happy paths


def test_check_in_on_time_marks_attended():
    result = check_in(_booking(), _at(10, 35))
    assert result == {
        "attended": True,
        "checked_in_at": "2026-12-10T10:35:00+11:00",
        "check_in_status": "on-time",
    }


def test_check_in_early_is_allowed_and_marked_early():
    result = check_in(_booking(), _at(10, 5))
    assert result["attended"] is True
    assert result["check_in_status"] == "early"


def test_check_in_late_is_allowed_and_marked_late():
    result = check_in(_booking(), _at(11, 0))
    assert result["attended"] is True
    assert result["check_in_status"] == "late"


def test_check_in_at_window_edges():
    # Exactly when the window opens, and exactly when the slot
    # ends, are both inside the window — the boundaries belong
    # to the patient, not to the rejection.
    assert check_in(_booking(), _at(10, 0))["check_in_status"] == "early"
    assert check_in(_booking(), _at(11, 30))["check_in_status"] == "late"


def test_check_in_uses_the_stored_duration_not_the_request():
    # A 30-minute appointment ends at 11:00; 11:15 is too late
    # for it, even though a 60-minute slot would still be open.
    short = _booking(duration_min=30)
    with pytest.raises(ValueError, match="too late"):
        check_in(short, _at(11, 15))


# check_in — rejections


def test_check_in_rejects_unconfirmed_booking():
    with pytest.raises(ValueError, match="no confirmed appointment"):
        check_in(_booking(appointment_at=""), _at(10, 30))


def test_check_in_rejects_cancelled_booking():
    with pytest.raises(ValueError, match="cancelled"):
        check_in(_booking(status="cancelled"), _at(10, 30))


def test_check_in_rejects_too_early_and_names_the_opening_time():
    with pytest.raises(ValueError, match="too early.*10:00"):
        check_in(_booking(), _at(9, 29))


def test_check_in_rejects_too_late_and_names_the_end_time():
    with pytest.raises(ValueError, match="too late.*11:30"):
        check_in(_booking(), _at(11, 31))


def test_check_in_rejects_naive_now():
    with pytest.raises(ValueError, match="timezone-aware"):
        check_in(_booking(), datetime(2026, 12, 10, 10, 30))


def test_check_in_rejects_bad_duration():
    with pytest.raises(ValueError, match="duration_min"):
        check_in(_booking(duration_min=0), _at(10, 30))
