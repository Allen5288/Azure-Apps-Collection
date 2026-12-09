"""Day sheet for the physio clinic — who is due, who arrived, who is late.

Pure Python — no Azure imports, so the sheet is testable without
a Cosmos DB account, a function host, or any cloud credentials.
The DaySheet endpoint only does I/O: read the day's bookings,
call these rules, return the sheet.

Why the front desk needs it: the CheckIn endpoint (day 1) records
attendance one patient at a time, but at 09:00 the desk wants one
view of the whole day — who is due, who has arrived, and who is
late — without opening every booking. This module builds that
view from the same documents the reminders case stores, plus the
attendance fields the CheckIn endpoint writes.

The sheet is built from the stored booking documents (see
``02 - Functions-BookingReminders`` for the shape), filtered to
one date:

- cancelled bookings are left off the sheet — the slot was given
  away, so the patient is not expected;
- a booking with no confirmed appointment (no ``appointment_at``
  that parses) is a request, not an appointment, and has no slot
  to put on the sheet;
- a booking whose ``appointment_date`` is a different day is not
  that day's business.

Status, for a booking on the sheet, is the desk's question — is
this patient still expected? — answered from the stored
attendance and the clock:

- ``checked-in`` — ``attended`` is True. The ``check_in_status``
  the CheckIn endpoint stored (early / on-time / late) rides
  along in the row, so the desk can see a late arrival that
  still arrived.
- ``booked`` — not attended, and the slot has not started yet.
- ``late`` — not attended, and the slot started within the last
  ``NO_SHOW_RISK_MIN`` minutes. The patient is late but the
  session is still running — the check-in window closes when the
  slot ends, so they can still be checked in.
- ``no-show-risk`` — not attended, and the slot started more
  than ``NO_SHOW_RISK_MIN`` minutes ago. This is a working label
  for the desk's follow-up list, not a clinic policy and not a
  record that the patient did not come — a patient who arrives
  20 minutes late can still be checked in while the slot runs,
  and the label only says nobody has marked them attended yet.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

from shared.checkin import SYDNEY, parse_moment

# A date is exactly YYYY-MM-DD — "2026-2-3" and "10/12/2026" are
# not dates the endpoint accepts, even though a human could read
# them. One format, no guessing, so a bad query string is a 400
# the caller can fix instead of a silently wrong day.
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# No-show risk starts 15 minutes after the slot starts: the same
# grace the check-in rules use for on-time. At exactly 15 minutes
# the patient is still "late" — the boundary belongs to the
# patient, the same as the check-in window edges on day 1.
NO_SHOW_RISK_MIN = 15


def parse_day(value: str | None) -> date | None:
    """Strict YYYY-MM-DD to a date, or None.

    The regex rejects anything that is not four-two-two digits,
    and ``strptime`` rejects the impossible ones (30 February,
    month 13) — so "2026-02-30" is None, not a silent rollover
    to 2 March.
    """
    if not value or not isinstance(value, str):
        return None
    if not DATE_RE.match(value):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        return None


def resolve_day(value: str | None) -> date:
    """The day for a ``?date=`` value, or today (UTC) when none.

    No value (or an empty one) means today in UTC — the caller
    who wants the clinic's day passes ``?date=`` explicitly, in
    Sydney terms. A value that does not parse raises ValueError,
    which the endpoint turns into a 400.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return datetime.now(timezone.utc).date()
    day = parse_day(value.strip()) if isinstance(value, str) else None
    if day is None:
        raise ValueError(f"date must be YYYY-MM-DD, got {value!r}")
    return day


def _booking_day(booking: dict, start: datetime) -> date | None:
    """The Sydney date a booking belongs to, or None.

    The stored ``appointment_date`` is the clinic's own record of
    the day, so it wins when present. Without it, the day is
    derived from the appointment's Sydney date — the same
    derivation the reminders case uses when it seeds a booking.
    """
    stored = booking.get("appointment_date")
    if stored and isinstance(stored, str) and stored.strip():
        return parse_day(stored.strip())
    return start.astimezone(SYDNEY).date()


def _status(booking: dict, start: datetime, now: datetime) -> str:
    """``checked-in`` | ``booked`` | ``late`` | ``no-show-risk``.

    ``now`` is the current moment (aware) the sheet is built
    against. Attended is checked first: a patient who arrived
    late is "checked-in", not "late" — the desk cares whether
    they are still expected, and they are not.
    """
    if booking.get("attended"):
        return "checked-in"
    if now < start:
        return "booked"
    if now - start <= timedelta(minutes=NO_SHOW_RISK_MIN):
        return "late"
    return "no-show-risk"


def day_sheet(bookings: list[dict], day: date, now: datetime) -> dict:
    """The day sheet for ``day``: rows sorted by time, plus counts.

    ``bookings`` is the day's documents from the store — the
    endpoint queries by ``appointment_date`` and passes what came
    back; this function still filters, so a document from another
    day (or one that was cancelled, or never confirmed) never
    lands on the sheet. ``now`` is the current moment (aware).

    Each row carries the booking id, the patient name, the
    practitioner, the appointment time (``time``, HH:MM Sydney,
    and the full ``appointment_at``), the status, and
    ``minutes_until`` — the signed minutes from now to the slot
    start, positive while the patient is still due, negative
    once the slot has started (so -20 means 20 minutes overdue).
    A checked-in row also carries the ``check_in_status`` the
    CheckIn endpoint stored; other rows carry None.

    The summary counts what the desk asks first: how many
    appointments, how many have checked in, how many are still
    expected, and how many of those are late or at no-show risk.
    """
    if now.tzinfo is None:
        raise ValueError("now must be a timezone-aware datetime")

    dated: list[tuple[datetime, dict]] = []
    for booking in bookings:
        if str(booking.get("status", "")).strip().lower() == "cancelled":
            continue
        start = parse_moment(booking.get("appointment_at"))
        if start is None:
            continue
        if _booking_day(booking, start) != day:
            continue
        status = _status(booking, start, now)
        dated.append(
            (
                start,
                {
                    "booking_id": booking.get("booking_id")
                    or booking.get("id"),
                    "name": booking.get("name"),
                    "practitioner": booking.get("practitioner"),
                    "appointment_at": booking.get("appointment_at"),
                    "time": start.astimezone(SYDNEY).strftime("%H:%M"),
                    "status": status,
                    "minutes_until": int(
                        (start - now).total_seconds() // 60
                    ),
                    "check_in_status": booking.get("check_in_status")
                    if booking.get("attended")
                    else None,
                },
            )
        )

    # The sheet reads top to bottom in time order — the desk
    # works down the day, not across a shuffled list.
    dated.sort(key=lambda pair: pair[0])
    rows = [row for _, row in dated]

    summary = {
        "total": len(rows),
        "checked_in": sum(
            1 for row in rows if row["status"] == "checked-in"
        ),
        "still_expected": sum(
            1 for row in rows if row["status"] != "checked-in"
        ),
        "late": sum(1 for row in rows if row["status"] == "late"),
        "no_show_risk": sum(
            1 for row in rows if row["status"] == "no-show-risk"
        ),
    }
    return {"date": day.isoformat(), "bookings": rows, "summary": summary}
