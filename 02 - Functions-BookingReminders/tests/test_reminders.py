"""Tests for shared.reminders — the reminder rules, no Azure needed.

The timer function is only I/O around these rules, so this file is
where the behaviour is pinned: which appointments are due, what the
message says, and what never gets sent.
"""

from datetime import date

from shared.reminders import (
    Appointment,
    appointments_due,
    build_message,
    is_sendable_phone,
    parse_appointment,
    parse_moment,
)

TARGET = date(2026, 12, 5)  # a Saturday; reminders sent Fri 4 Dec are for this day


def _item(**overrides):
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
        "appointment_at": "2026-12-05T10:30:00+11:00",
        "reminder_sent": False,
        "reminded_at": "",
    }
    item.update(overrides)
    return item


# --- parsing -----------------------------------------------------------


def test_parse_valid_item():
    appt = parse_appointment(_item())
    assert appt is not None
    assert appt.booking_id == "B-1"
    assert appt.name == "Alex Chen"
    assert appt.practitioner == "Emma Walsh"
    assert appt.appointment_date == TARGET


def test_parse_midnight_edge_uses_sydney_date_not_utc():
    # 00:30 Sydney time is 13:30 UTC the day before — the Sydney
    # date (5 Dec) is the appointment date, not the UTC date.
    appt = parse_appointment(_item(appointment_at="2026-12-05T00:30:00+11:00"))
    assert appt is not None
    assert appt.appointment_date == TARGET


def test_parse_rejects_naive_datetime():
    # No offset means no timezone: never guess, reject.
    assert parse_appointment(_item(appointment_at="2026-12-05T10:30:00")) is None
    assert parse_moment("2026-12-05T10:30:00") is None


def test_parse_rejects_garbage_and_missing_fields():
    assert parse_appointment(_item(appointment_at="tomorrow-ish")) is None
    assert parse_appointment(_item(appointment_at="")) is None
    no_time = _item()
    del no_time["appointment_at"]
    assert parse_appointment(no_time) is None
    no_id = _item()
    del no_id["id"]
    assert parse_appointment(no_id) is None


# --- phone rule --------------------------------------------------------


def test_sendable_phone_only_plus61_mobiles():
    assert is_sendable_phone("+61412345678")
    assert not is_sendable_phone("0412345678")  # not normalised here
    assert not is_sendable_phone("+61212345678")  # landline
    assert not is_sendable_phone("+6141234567")  # too short
    assert not is_sendable_phone("")


# --- due rule ----------------------------------------------------------


def test_due_tomorrow_only():
    assert len(appointments_due([_item()], TARGET)) == 1
    assert appointments_due([_item(appointment_at="2026-12-04T10:30:00+11:00")], TARGET) == []
    assert appointments_due([_item(appointment_at="2026-12-06T10:30:00+11:00")], TARGET) == []


def test_due_skips_already_reminded():
    assert appointments_due([_item(reminder_sent=True)], TARGET) == []


def test_due_skips_bad_phone_and_bad_documents():
    assert appointments_due([_item(phone="0412345678")], TARGET) == []
    assert appointments_due([_item(appointment_at="not-a-date")], TARGET) == []
    mixed = [_item(), _item(booking_id="B-2", id="B-2", reminder_sent=True)]
    due = appointments_due(mixed, TARGET)
    assert [a.booking_id for a in due] == ["B-1"]


def test_due_empty_list():
    assert appointments_due([], TARGET) == []


# --- message -----------------------------------------------------------


def test_message_contains_booking_facts():
    appt = parse_appointment(_item())
    text = build_message(appt)
    assert "Alex Chen" in text
    assert "Lower back pain" in text
    assert "Emma Walsh" in text
    assert "Saturday 5 December" in text
    assert "10:30am" in text
    assert "60 min" in text
    assert "$120" in text
    assert "tomorrow" in text


def test_message_without_contact_has_no_number():
    appt = parse_appointment(_item())
    assert "call the clinic" in build_message(appt)


def test_message_with_contact_names_it():
    appt = parse_appointment(_item())
    assert "02 0000 0000" in build_message(appt, "02 0000 0000")


def test_message_rejects_unparseable_time():
    appt = Appointment(
        booking_id="B-9",
        name="No Time",
        phone="+61412345678",
        condition_id="PH-001",
        condition="Lower back pain",
        practitioner="Emma Walsh",
        session_type="initial",
        duration_min=60,
        price_aud=120,
        appointment_at="not-a-date",
    )
    try:
        build_message(appt)
    except ValueError:
        pass
    else:
        raise AssertionError("build_message should raise on unparseable time")


# --- round trip --------------------------------------------------------


def test_to_cosmos_item_round_trip():
    appt = parse_appointment(_item())
    item = appt.to_cosmos_item()
    assert item["id"] == "B-1"
    assert item["phone"] == "+61412345678"  # partition key present
    assert item["appointment_date"] == "2026-12-05"
    assert item["reminder_sent"] is False
    again = parse_appointment(item)
    assert again is not None
    assert again.appointment_date == TARGET
    assert again.name == appt.name
