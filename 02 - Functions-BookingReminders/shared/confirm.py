"""Confirm rules for the physio clinic booking reminders.

Pure Python — no Azure imports, so the rules are testable without
a Cosmos DB account, a function host, or any cloud credentials.
The confirm endpoint (ConfirmBooking) only does I/O: read the
booking, call these rules, write the confirmed appointment back.

The booking shape is the AI Apps Physio Clinic Assistant booking
(see AI-Apps-Collection, `04 - RAG/03 - Physio Clinic Assistant`),
plus the confirmed-appointment fields this case stores:

- ``appointment_at`` — the confirmed slot, ISO 8601 with offset,
  set when the clinic confirms the time. A request is not an
  appointment yet, so there is nothing to remind about until
  this is set (see shared.reminders).
- ``appointment_date`` — the Sydney date of ``appointment_at``
  (``YYYY-MM-DD``), stored alongside it so the timer query is a
  plain equality filter instead of a range scan.
- ``reminder_sent`` / ``reminded_at`` — the idempotency flag:
  a confirmed appointment starts un-reminded, so the timer picks
  it up on its next run.

Three rules decide whether a time can be confirmed, in the order
they are checked:

1. **The time must carry a timezone offset.** A naive value is
   rejected, not assumed to be Sydney time — the same rule as
   ``shared.reminders.parse_moment``. A reminder about the wrong
   day is worse than no reminder.
2. **The appointment must be in the future**, against the
   ``now`` the caller passes in (so tests can pin the clock).
3. **The appointment must fit inside clinic hours, 08:00–18:00
   Sydney time.** The start must be at or after 08:00 and the
   end (start + duration) at or before 18:00 — a 60-minute
   appointment at 17:30 ends at 18:30, so it does not fit, even
   though it starts inside hours. The practitioner is not in
   the room after 18:00.

A fourth rule is checked by the caller, not here: the
practitioner must not already have an appointment overlapping
the requested slot (``is_double_booked``). It lives here too so
the overlap logic is testable without Cosmos DB — the endpoint
only fetches the practitioner's existing appointments and asks
this function.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from shared.reminders import SYDNEY, parse_moment

# The clinic's day, Sydney time. A booking that starts before
# 08:00 or ends after 18:00 is not a slot the clinic can offer.
CLINIC_OPEN = time(8, 0)
CLINIC_CLOSE = time(18, 0)


def confirm_booking(
    booking: dict,
    appointment_at: str,
    practitioner: str,
    now: datetime,
) -> dict:
    """The confirmed-appointment fields for a booking, or raise.

    ``booking`` is the stored booking document — the duration and
    price come from it, not from the request, so a caller cannot
    re-price an appointment by confirming it. ``appointment_at``
    is the requested slot (ISO 8601 with offset),
    ``practitioner`` the practitioner for this appointment, and
    ``now`` the current moment (aware) the future check runs
    against.

    Returns the fields the endpoint writes onto the document:
    ``appointment_at`` (normalised to ISO 8601),
    ``appointment_date`` (the Sydney date), ``practitioner``,
    ``duration_min`` and ``price_aud`` from the booking, and
    ``reminder_sent`` False with ``reminded_at`` empty — a fresh
    confirmation has not been reminded yet.

    Raises ``ValueError`` with a plain message when the time
    cannot be confirmed: no offset, in the past, outside clinic
    hours, or a booking with no usable duration or price.
    """
    moment = parse_moment(appointment_at)
    if moment is None:
        raise ValueError(
            "appointment_at must be an ISO 8601 datetime with a "
            "timezone offset, e.g. 2026-12-05T10:30:00+11:00"
        )
    if not practitioner or not str(practitioner).strip():
        raise ValueError("practitioner is required")
    if now.tzinfo is None:
        raise ValueError("now must be a timezone-aware datetime")

    try:
        duration_min = int(booking["duration_min"])
        price_aud = float(booking["price_aud"])
    except (KeyError, TypeError, ValueError):
        raise ValueError(
            "booking has no usable duration_min / price_aud — "
            "confirm the session type with the clinic first"
        ) from None
    if duration_min <= 0:
        raise ValueError("duration_min must be a positive number of minutes")
    if price_aud < 0:
        raise ValueError("price_aud cannot be negative")

    if moment <= now:
        raise ValueError(
            f"appointment_at {moment.isoformat()} is in the past"
        )

    # Clinic hours are judged in Sydney time, not in the offset
    # the caller happened to use — a 10:30 UTC slot is 21:30 in
    # Sydney, and the clinic is closed.
    sydney_start = moment.astimezone(SYDNEY)
    sydney_end = sydney_start + timedelta(minutes=duration_min)
    if sydney_start.time() < CLINIC_OPEN or sydney_end.time() > CLINIC_CLOSE:
        raise ValueError(
            "appointment must fit inside clinic hours 08:00-18:00 "
            f"Sydney time (requested {sydney_start.strftime('%H:%M')}-"
            f"{sydney_end.strftime('%H:%M')} Sydney time)"
        )

    return {
        "appointment_at": moment.isoformat(),
        "appointment_date": sydney_start.date().isoformat(),
        "practitioner": str(practitioner).strip(),
        "duration_min": duration_min,
        "price_aud": price_aud,
        "reminder_sent": False,
        "reminded_at": "",
    }


def is_double_booked(
    existing_appointments: list[dict],
    practitioner: str,
    appointment_at: str,
    duration_min: int,
) -> bool:
    """True when the practitioner already has an overlapping slot.

    ``existing_appointments`` are the practitioner's confirmed
    appointments (Cosmos documents, or dicts with
    ``appointment_at`` and ``duration_min``). Two appointments
    overlap when their half-open windows [start, start+duration)
    intersect — a new appointment starting exactly when the
    previous one ends is fine, so back-to-back bookings are
    allowed. Appointments for another practitioner never clash,
    and a stored appointment with no parseable time or duration
    is skipped, not treated as a clash: a bad record must not
    block every new booking (the timer's no-show report, commit
    4, is where bad records surface).

    Raises ``ValueError`` when the requested time itself cannot
    be parsed — the caller validates it before asking.
    """
    requested = parse_moment(appointment_at)
    if requested is None:
        raise ValueError(
            "appointment_at must be an ISO 8601 datetime with a "
            "timezone offset"
        )
    requested_end = requested + timedelta(minutes=int(duration_min))

    for existing in existing_appointments:
        if str(existing.get("practitioner", "")).strip() != str(practitioner).strip():
            continue
        start = parse_moment(existing.get("appointment_at"))
        if start is None:
            continue
        try:
            existing_duration = int(existing["duration_min"])
        except (KeyError, TypeError, ValueError):
            continue
        end = start + timedelta(minutes=existing_duration)
        # Half-open overlap: [start, end) intersects
        # [requested, requested_end) when each starts before the
        # other ends. Equal boundaries do not overlap.
        if requested < end and start < requested_end:
            return True
    return False
