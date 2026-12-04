"""Tests for shared.confirm — the confirm rules, no Azure needed.

The endpoint is only I/O around these rules, so this file is where
the behaviour is pinned: which times can be confirmed, what the
clinic-hours boundary is, and when two appointments clash.
"""

from datetime import datetime

import pytest

from shared.confirm import confirm_booking, is_double_booked
from shared.reminders import SYDNEY

# A Monday morning, pinned so "in the future" is deterministic.
NOW = datetime(2026, 12, 7, 9, 0, 0, tzinfo=SYDNEY)  # Mon 7 Dec 2026, 09:00 Sydney


def _booking(**overrides):
    booking = {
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
    }
    booking.update(overrides)
    return booking


# --- happy path --------------------------------------------------------


def test_confirm_returns_the_confirmed_fields():
    confirmed = confirm_booking(
        _booking(), "2026-12-08T10:30:00+11:00", "Emma Walsh", NOW
    )
    assert confirmed["appointment_at"] == "2026-12-08T10:30:00+11:00"
    assert confirmed["appointment_date"] == "2026-12-08"
    assert confirmed["practitioner"] == "Emma Walsh"
    assert confirmed["duration_min"] == 60
    assert confirmed["price_aud"] == 120
    assert confirmed["reminder_sent"] is False
    assert confirmed["reminded_at"] == ""


def test_confirm_uses_sydney_date_not_utc_date():
    # 21:30 UTC on 7 Dec is 08:30 Sydney time on 8 Dec — the Sydney
    # date (8 Dec) is the appointment date, not the UTC date.
    confirmed = confirm_booking(
        _booking(), "2026-12-07T21:30:00+00:00", "Emma Walsh", NOW
    )
    assert confirmed["appointment_date"] == "2026-12-08"


def test_confirm_accepts_a_utc_offset_and_stores_the_sydney_date():
    # 23:30 UTC on 7 Dec is 10:30 Sydney time on 8 Dec.
    confirmed = confirm_booking(
        _booking(), "2026-12-07T23:30:00+00:00", "Emma Walsh", NOW
    )
    assert confirmed["appointment_date"] == "2026-12-08"
    assert confirmed["appointment_at"] == "2026-12-07T23:30:00+00:00"


def test_confirm_takes_duration_and_price_from_the_booking():
    confirmed = confirm_booking(
        _booking(duration_min=30, price_aud=75),
        "2026-12-08T10:30:00+11:00",
        "Emma Walsh",
        NOW,
    )
    assert confirmed["duration_min"] == 30
    assert confirmed["price_aud"] == 75


# --- timezone and past -------------------------------------------------


def test_confirm_rejects_naive_time():
    # No offset means no timezone: never guess, reject.
    with pytest.raises(ValueError, match="timezone offset"):
        confirm_booking(_booking(), "2026-12-08T10:30:00", "Emma Walsh", NOW)


def test_confirm_rejects_garbage_time():
    with pytest.raises(ValueError, match="timezone offset"):
        confirm_booking(_booking(), "tomorrow-ish", "Emma Walsh", NOW)


def test_confirm_rejects_a_past_appointment():
    with pytest.raises(ValueError, match="in the past"):
        confirm_booking(
            _booking(), "2026-12-07T08:30:00+11:00", "Emma Walsh", NOW
        )


def test_confirm_rejects_a_missing_practitioner():
    with pytest.raises(ValueError, match="practitioner is required"):
        confirm_booking(_booking(), "2026-12-08T10:30:00+11:00", "", NOW)


def test_confirm_rejects_a_booking_with_no_duration_or_price():
    no_duration = _booking()
    del no_duration["duration_min"]
    with pytest.raises(ValueError, match="duration_min"):
        confirm_booking(no_duration, "2026-12-08T10:30:00+11:00", "Emma Walsh", NOW)
    no_price = _booking()
    del no_price["price_aud"]
    with pytest.raises(ValueError, match="price_aud"):
        confirm_booking(no_price, "2026-12-08T10:30:00+11:00", "Emma Walsh", NOW)


# --- clinic hours ------------------------------------------------------


def test_confirm_rejects_before_opening():
    with pytest.raises(ValueError, match="clinic hours"):
        confirm_booking(
            _booking(), "2026-12-08T07:30:00+11:00", "Emma Walsh", NOW
        )


def test_confirm_rejects_an_appointment_ending_after_close():
    # Starts inside hours (17:30) but ends at 18:30 — the
    # practitioner is not in the room after 18:00.
    with pytest.raises(ValueError, match="clinic hours"):
        confirm_booking(
            _booking(), "2026-12-08T17:30:00+11:00", "Emma Walsh", NOW
        )


def test_confirm_allows_opening_time_and_closing_time_exactly():
    # 08:00 start and an appointment ending exactly at 18:00 both fit.
    assert confirm_booking(
        _booking(), "2026-12-08T08:00:00+11:00", "Emma Walsh", NOW
    )["appointment_at"] == "2026-12-08T08:00:00+11:00"
    assert confirm_booking(
        _booking(), "2026-12-08T17:00:00+11:00", "Emma Walsh", NOW
    )["appointment_at"] == "2026-12-08T17:00:00+11:00"


def test_confirm_judges_hours_in_sydney_time_not_the_given_offset():
    # 10:30 UTC is 21:30 Sydney time — the clinic is closed,
    # even though the hour looks fine in UTC.
    with pytest.raises(ValueError, match="clinic hours"):
        confirm_booking(
            _booking(), "2026-12-08T10:30:00+00:00", "Emma Walsh", NOW
        )


# --- double-booking ----------------------------------------------------


def _existing(practitioner="Emma Walsh", at="2026-12-08T10:30:00+11:00", duration=60, **overrides):
    item = {
        "id": "B-2",
        "practitioner": practitioner,
        "appointment_at": at,
        "duration_min": duration,
    }
    item.update(overrides)
    return item


def test_double_booked_when_the_slot_overlaps():
    existing = [_existing()]
    assert is_double_booked(existing, "Emma Walsh", "2026-12-08T11:00:00+11:00", 60) is True
    assert is_double_booked(existing, "Emma Walsh", "2026-12-08T10:00:00+11:00", 60) is True
    assert is_double_booked(existing, "Emma Walsh", "2026-12-08T10:30:00+11:00", 60) is True


def test_not_double_booked_back_to_back():
    # One ends at 11:30, the next starts at 11:30 — half-open
    # windows [10:30, 11:30) and [11:30, 12:30) do not intersect.
    existing = [_existing()]
    assert is_double_booked(existing, "Emma Walsh", "2026-12-08T11:30:00+11:00", 60) is False
    assert is_double_booked(existing, "Emma Walsh", "2026-12-08T09:30:00+11:00", 60) is False


def test_not_double_booked_for_a_different_practitioner():
    existing = [_existing(practitioner="Liam Chen")]
    assert is_double_booked(existing, "Emma Walsh", "2026-12-08T10:30:00+11:00", 60) is False


def test_double_booked_skips_unparseable_existing_appointments():
    existing = [_existing(appointment_at="not-a-date"), _existing()]
    assert is_double_booked(existing, "Emma Walsh", "2026-12-08T10:30:00+11:00", 60) is True
    assert is_double_booked(
        [_existing(appointment_at="not-a-date")],
        "Emma Walsh",
        "2026-12-08T10:30:00+11:00",
        60,
    ) is False


def test_double_booked_rejects_an_unparseable_requested_time():
    with pytest.raises(ValueError, match="timezone offset"):
        is_double_booked([], "Emma Walsh", "2026-12-08T10:30:00", 60)
