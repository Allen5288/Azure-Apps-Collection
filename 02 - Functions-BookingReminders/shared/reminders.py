"""Reminder rules for the physio clinic booking reminders.

Pure Python — no Azure imports, so the rules are testable without
a Cosmos DB account, a function host, or any cloud credentials.
The timer function (SendReminders) only does I/O: read the
bookings, call these rules, send, mark sent.

The booking shape is the AI Apps Physio Clinic Assistant booking
(see AI-Apps-Collection, `04 - RAG/03 - Physio Clinic Assistant`),
plus the two fields this case adds:

- ``appointment_at`` — the confirmed slot, ISO 8601 with offset,
  set when the clinic confirms the time. The AI Apps endpoint
  captures the booking *request* (name, phone, condition,
  session, practitioner, duration, price) but no slot — a
  request is not an appointment yet, so there is nothing to
  remind about until the clinic confirms a time. This case
  stores the confirmed appointment; it does not invent a slot.
- ``appointment_date`` — the Sydney date of ``appointment_at``
  (``YYYY-MM-DD``), stored alongside it so the timer query is a
  plain equality filter instead of a range scan.
- ``reminder_sent`` / ``reminded_at`` — the idempotency flag,
  the same shape as the finished case's ``welcome_sent`` flag:
  the timer runs once a day, and a re-run must not text the
  same patient twice.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

SYDNEY = ZoneInfo("Australia/Sydney")

# Same rule as the AI Apps booking endpoint (bookings.py): the
# clinic confirms by text, so only a +61 mobile can be reminded.
# A booking stored with any other phone shape is skipped, not
# "fixed" — the number was recorded wrong and the clinic has to
# correct it.
SENDABLE_PHONE_RE = re.compile(r"^\+614\d{8}$")


@dataclass
class Appointment:
    """A confirmed physio appointment, as stored in Cosmos DB."""

    booking_id: str
    name: str
    phone: str
    condition_id: str
    condition: str
    practitioner: str
    session_type: str  # initial | follow-up
    duration_min: int
    price_aud: float
    appointment_at: str  # ISO 8601 with offset, e.g. 2026-12-05T10:30:00+11:00
    reminder_sent: bool = False
    reminded_at: str = ""

    @property
    def appointment_date(self) -> date | None:
        """The Sydney date of the appointment, or None when the
        stored time cannot be parsed."""
        moment = parse_moment(self.appointment_at)
        if moment is None:
            return None
        return moment.astimezone(SYDNEY).date()

    def to_cosmos_item(self) -> dict:
        """The Cosmos DB document. Partition key: /phone — the
        reminder is sent per patient, and a patient lookup is by
        phone."""
        item = {
            "id": self.booking_id,
            "booking_id": self.booking_id,
            "name": self.name,
            "phone": self.phone,
            "condition_id": self.condition_id,
            "condition": self.condition,
            "practitioner": self.practitioner,
            "session_type": self.session_type,
            "duration_min": self.duration_min,
            "price_aud": self.price_aud,
            "appointment_at": self.appointment_at,
            "appointment_date": (
                self.appointment_date.isoformat()
                if self.appointment_date is not None
                else ""
            ),
            "reminder_sent": self.reminder_sent,
            "reminded_at": self.reminded_at,
        }
        return item


def parse_moment(value: str | None) -> datetime | None:
    """Parse an ISO 8601 datetime with offset, or None.

    ``datetime.fromisoformat`` (Python 3.11+) handles offsets and
    the ``Z`` suffix. A naive value (no offset) is rejected, not
    assumed to be Sydney time — a time without a timezone is a
    time the clinic cannot trust, and guessing wrong texts a
    patient about the wrong day.
    """
    if not value or not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return moment


def parse_appointment(item: dict) -> Appointment | None:
    """The appointment in a Cosmos DB document, or None when the
    document is not a usable appointment (no id, no phone, or no
    parseable appointment time). The caller logs it and moves on —
    one bad document must not stop the day's reminders."""
    try:
        booking_id = str(item["id"])
        name = str(item["name"])
        phone = str(item["phone"])
        condition_id = str(item["condition_id"])
        condition = str(item["condition"])
        practitioner = str(item["practitioner"])
        session_type = str(item["session_type"])
        duration_min = int(item["duration_min"])
        price_aud = float(item["price_aud"])
        appointment_at = str(item["appointment_at"])
    except (KeyError, TypeError, ValueError):
        return None
    if parse_moment(appointment_at) is None:
        return None
    return Appointment(
        booking_id=booking_id,
        name=name,
        phone=phone,
        condition_id=condition_id,
        condition=condition,
        practitioner=practitioner,
        session_type=session_type,
        duration_min=duration_min,
        price_aud=price_aud,
        appointment_at=appointment_at,
        reminder_sent=bool(item.get("reminder_sent", False)),
        reminded_at=str(item.get("reminded_at", "")),
    )


def is_sendable_phone(phone: str) -> bool:
    """True when the number can receive the reminder text."""
    return bool(SENDABLE_PHONE_RE.match(phone or ""))


def appointments_due(items: list[dict], target: date) -> list[Appointment]:
    """The appointments to remind about for ``target`` (a Sydney
    date): confirmed for that date, not yet reminded, with a
    sendable phone. Everything else is skipped, not sent — a
    reminder to the wrong number, or twice, is worse than no
    reminder."""
    due = []
    for item in items:
        appointment = parse_appointment(item)
        if appointment is None:
            continue
        if appointment.appointment_date != target:
            continue
        if appointment.reminder_sent:
            continue
        if not is_sendable_phone(appointment.phone):
            continue
        due.append(appointment)
    return due


def _format_day(moment: datetime) -> str:
    """'Saturday 5 December' — no leading zero, no locale lookup."""
    sydney = moment.astimezone(SYDNEY)
    return (
        f"{sydney.strftime('%A')} {sydney.day} "
        f"{sydney.strftime('%B %Y')}"
    )


def _format_time(moment: datetime) -> str:
    """'10:30am' — 12-hour clock, no leading zero on the hour."""
    sydney = moment.astimezone(SYDNEY)
    hour = sydney.hour % 12 or 12
    suffix = "am" if sydney.hour < 12 else "pm"
    return f"{hour}:{sydney.minute:02d}{suffix}"


def build_message(appointment: Appointment, clinic_contact: str = "") -> str:
    """The reminder text for one appointment.

    Everything in it comes from the booking: name, condition,
    practitioner, day, time, length and price — so the patient
    can check it against what they booked. ``clinic_contact`` is
    only added when it is set (app setting CLINIC_CONTACT); no
    phone number is invented here — a wrong number in a reminder
    sends patients to a stranger.
    """
    moment = parse_moment(appointment.appointment_at)
    # build_message is only called for appointments that parsed
    # (appointments_due guarantees it); the guard is for a direct
    # caller that skipped that check.
    if moment is None:
        raise ValueError("appointment_at is not a parseable datetime")
    text = (
        f"Hi {appointment.name}, a reminder from the physio clinic: "
        f"your {appointment.condition} appointment with "
        f"{appointment.practitioner} is tomorrow, "
        f"{_format_day(moment)} at {_format_time(moment)} "
        f"({appointment.duration_min} min, ${appointment.price_aud:.0f}). "
        f"Please arrive a few minutes early."
    )
    if clinic_contact:
        text += f" To reschedule, call {clinic_contact}."
    else:
        text += " To reschedule, call the clinic."
    return text
