"""Tests for shared.daysheet — the day sheet rules.

Pure rules, no Azure needed: the date parsing, the ordering,
the status derivation (booked / checked-in / late / no-show-risk,
with the 15-minute boundary), the minutes-until, and the summary
counts. All times are December in Sydney, so the offset is
+11:00 (AEDT).
"""

from datetime import date, datetime, timedelta, timezone

import pytest

from shared.checkin import SYDNEY
from shared.daysheet import day_sheet, parse_day, resolve_day

DAY = date(2026, 12, 10)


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
        "appointment_at": "2026-12-10T10:30:00+11:00",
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


# parse_day

def test_parse_day_accepts_valid_date():
    assert parse_day("2026-12-10") == date(2026, 12, 10)


def test_parse_day_rejects_wrong_format():
    assert parse_day("2026-2-3") is None
    assert parse_day("10/12/2026") is None
    assert parse_day("20261210") is None
    assert parse_day("") is None
    assert parse_day(None) is None


def test_parse_day_rejects_impossible_date():
    assert parse_day("2026-02-30") is None
    assert parse_day("2026-13-01") is None


# resolve_day

def test_resolve_day_defaults_to_today_utc():
    before = datetime.now(timezone.utc).date()
    result = resolve_day(None)
    after = datetime.now(timezone.utc).date()
    assert result in (before, after)
    assert resolve_day("") in (before, after)


def test_resolve_day_rejects_bad_date():
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        resolve_day("10-12-2026")
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        resolve_day("2026-02-30")


# day_sheet — filtering and ordering

def test_day_sheet_sorts_by_appointment_time():
    bookings = [
        _booking(booking_id="B-3", id="B-3", name="Carol",
                 appointment_at="2026-12-10T14:00:00+11:00"),
        _booking(booking_id="B-1", id="B-1", name="Alex",
                 appointment_at="2026-12-10T09:00:00+11:00"),
        _booking(booking_id="B-2", id="B-2", name="Ben",
                 appointment_at="2026-12-10T10:30:00+11:00"),
    ]
    sheet = day_sheet(bookings, DAY, _at(8, 0))
    assert [row["booking_id"] for row in sheet["bookings"]] == [
        "B-1", "B-2", "B-3",
    ]
    assert [row["time"] for row in sheet["bookings"]] == [
        "09:00", "10:30", "14:00",
    ]


def test_day_sheet_only_includes_the_requested_date():
    bookings = [
        _booking(),
        _booking(booking_id="B-9", id="B-9", name="Next Day",
                 appointment_at="2026-12-11T10:30:00+11:00",
                 appointment_date="2026-12-11"),
    ]
    sheet = day_sheet(bookings, DAY, _at(8, 0))
    assert [row["booking_id"] for row in sheet["bookings"]] == ["B-1"]


def test_day_sheet_excludes_cancelled_bookings():
    bookings = [
        _booking(),
        _booking(booking_id="B-2", id="B-2", name="Cancelled",
                 status="cancelled"),
    ]
    sheet = day_sheet(bookings, DAY, _at(8, 0))
    assert [row["booking_id"] for row in sheet["bookings"]] == ["B-1"]
    assert sheet["summary"]["total"] == 1


def test_day_sheet_excludes_unconfirmed_bookings():
    # No appointment_at: a request, not an appointment — there
    # is no slot to put on the sheet.
    bookings = [
        _booking(),
        _booking(booking_id="B-2", id="B-2", name="Unconfirmed",
                 appointment_at=""),
    ]
    sheet = day_sheet(bookings, DAY, _at(8, 0))
    assert [row["booking_id"] for row in sheet["bookings"]] == ["B-1"]


# day_sheet — status derivation

def test_status_booked_before_the_slot():
    sheet = day_sheet([_booking()], DAY, _at(9, 0))
    assert sheet["bookings"] == [
        {
            "booking_id": "B-1",
            "name": "Alex Chen",
            "practitioner": "Emma Walsh",
            "appointment_at": "2026-12-10T10:30:00+11:00",
            "time": "10:30",
            "status": "booked",
            "minutes_until": 90,
            "check_in_status": None,
        }
    ]


def test_status_checked_in_keeps_check_in_status():
    sheet = day_sheet(
        [_booking(attended=True,
                  checked_in_at="2026-12-10T10:20:00+11:00",
                  check_in_status="early")],
        DAY,
        _at(10, 35),
    )
    row = sheet["bookings"][0]
    assert row["status"] == "checked-in"
    assert row["check_in_status"] == "early"
    # An attended patient is not still expected, however late
    # they arrived.
    assert sheet["summary"]["still_expected"] == 0


def test_status_late_within_15_minutes_after_start():
    sheet = day_sheet([_booking()], DAY, _at(10, 40))
    row = sheet["bookings"][0]
    assert row["status"] == "late"
    assert row["minutes_until"] == -10


def test_no_show_risk_boundary_exactly_15_minutes_is_late():
    # Exactly 15 minutes after the slot starts the patient is
    # still "late" — the boundary belongs to the patient, the
    # same as the check-in window edges on day 1.
    sheet = day_sheet([_booking()], DAY, _at(10, 45))
    assert sheet["bookings"][0]["status"] == "late"
    # One minute past the boundary, the desk's follow-up label
    # applies.
    sheet = day_sheet([_booking()], DAY, _at(10, 46))
    assert sheet["bookings"][0]["status"] == "no-show-risk"


def test_no_show_risk_after_15_minutes():
    sheet = day_sheet([_booking()], DAY, _at(11, 0))
    row = sheet["bookings"][0]
    assert row["status"] == "no-show-risk"
    assert row["minutes_until"] == -30


def test_minutes_until_positive_before_and_negative_after():
    sheet = day_sheet([_booking()], DAY, _at(10, 0))
    assert sheet["bookings"][0]["minutes_until"] == 30
    sheet = day_sheet([_booking()], DAY, _at(10, 30))
    assert sheet["bookings"][0]["minutes_until"] == 0


# day_sheet — summary and empty day

def test_summary_counts():
    bookings = [
        _booking(booking_id="B-1", id="B-1",
                 appointment_at="2026-12-10T09:00:00+11:00",
                 attended=True, checked_in_at="2026-12-10T08:55:00+11:00",
                 check_in_status="early"),
        _booking(booking_id="B-2", id="B-2",
                 appointment_at="2026-12-10T10:30:00+11:00"),
        _booking(booking_id="B-3", id="B-3",
                 appointment_at="2026-12-10T11:00:00+11:00"),
        _booking(booking_id="B-4", id="B-4",
                 appointment_at="2026-12-10T13:00:00+11:00"),
    ]
    # At 10:40: B-1 checked in, B-2 late (10 min past its start),
    # B-3 and B-4 still booked.
    sheet = day_sheet(bookings, DAY, _at(10, 40))
    assert sheet["summary"] == {
        "total": 4,
        "checked_in": 1,
        "still_expected": 3,
        "late": 1,
        "no_show_risk": 0,
    }


def test_empty_day_returns_empty_list_and_zero_counts():
    sheet = day_sheet([], DAY, _at(9, 0))
    assert sheet == {
        "date": "2026-12-10",
        "bookings": [],
        "summary": {
            "total": 0,
            "checked_in": 0,
            "still_expected": 0,
            "late": 0,
            "no_show_risk": 0,
        },
    }
