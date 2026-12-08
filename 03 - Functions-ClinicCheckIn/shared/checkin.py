"""Check-in rules for the physio clinic appointment check-in.

Pure Python — no Azure imports, so the rules are testable without
a Cosmos DB account, a function host, or any cloud credentials.
The check-in endpoint (CheckIn) only does I/O: read the booking,
call these rules, write the attendance back.

Why this case exists: the finished booking-reminders case
(``02 - Functions-BookingReminders``) sends a reminder the
evening before and reports a no-show rate every morning — but
its own README says the rate is an *upper bound*, not a verified
rate, because the store records no attendance. A patient who
attended but was never marked attended counts as a no-show.
This case records the attendance. The report already reads an
optional ``attended`` flag when it is present, so the day the
clinic starts checking patients in, the same report becomes
exact with no code change there.

The booking shape is the confirmed appointment the reminders
case stores (see ``02 - Functions-BookingReminders``), plus the
two fields this case writes:

- ``attended`` — False until the patient checks in, True after.
  The no-show report (case 02, commit 4) already treats a True
  value as attended.
- ``checked_in_at`` — the moment of check-in, ISO 8601 with
  offset, so the clinic can see *when* the patient arrived.
- ``check_in_status`` — ``early`` | ``on-time`` | ``late``:
  early is before the slot starts, on-time is the first 15
  minutes of the slot, late is after that but before the slot
  ends. The clinic cares because a patient who is 25 minutes
  late into a 30-minute slot has nearly no session left.

Three rules decide whether a booking can be checked in, in the
order they are checked:

1. **The booking must have a confirmed appointment.** A
   booking with no ``appointment_at`` (or one that cannot be
   parsed) is a request, not an appointment — there is nothing
   to check in to. The clinic confirms it first (case 02,
   ConfirmBooking).
2. **The booking must not be cancelled.** Day 3 adds
   cancellation; a cancelled booking checked in would resurrect
   a slot the clinic already gave away. The check is here from
   day 1 so the rule is in place before cancellation exists.
3. **Now must be inside the check-in window.** The window opens
   30 minutes before the slot starts and closes when the slot
   ends (start + duration). Before the window opens the patient
   is too early — the room is still the previous patient's; after
   it closes the appointment is over and the patient is a
   no-show, not a check-in. The clinic re-books them instead of
   pretending the session happened.

A fourth rule is checked by the caller, not here: a booking
already marked attended is a 200 with the stored document, not
an error — a retry after a lost response changes nothing.
Checking in twice does not create a second attendance record.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

SYDNEY = ZoneInfo("Australia/Sydney")

# The check-in window, in minutes. The room turns over between
# patients, so 30 minutes early is the earliest the front desk
# can take someone; the window closes when the slot ends, because
# after that there is no session left to attend.
CHECK_IN_OPENS_MIN = 30

# The first 15 minutes of the slot are on-time. After that the
# patient is late — they still get their session, but the clinic
# knows the session started short.
ON_TIME_GRACE_MIN = 15


def parse_moment(value: str | None) -> datetime | None:
    """Parse an ISO 8601 datetime with offset, or None.

    Same rule as the reminders case: ``datetime.fromisoformat``
    (Python 3.11+) handles offsets and the ``Z`` suffix. A naive
    value (no offset) is rejected, not assumed to be Sydney time
    — a time without a timezone is a time the clinic cannot
    trust, and checking a patient into the wrong slot is worse
    than refusing the check-in.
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


def check_in_window(booking: dict) -> tuple[datetime, datetime] | None:
    """The (opens, closes) check-in window for a booking, or None.

    Returns None when the booking has no confirmed appointment —
    no slot, no window. The window opens
    ``CHECK_IN_OPENS_MIN`` minutes before the slot starts and
    closes when the slot ends (start + duration from the stored
    booking, never from the request — a caller cannot stretch
    their own session by checking in).
    """
    start = parse_moment(booking.get("appointment_at"))
    if start is None:
        return None
    try:
        duration_min = int(booking["duration_min"])
    except (KeyError, TypeError, ValueError):
        return None
    if duration_min <= 0:
        return None
    opens = start - timedelta(minutes=CHECK_IN_OPENS_MIN)
    closes = start + timedelta(minutes=duration_min)
    return opens, closes


def check_in_status(start: datetime, now: datetime) -> str:
    """``early`` | ``on-time`` | ``late`` for a check-in at ``now``.

    Early is before the slot starts, on-time is the first
    ``ON_TIME_GRACE_MIN`` minutes of the slot, late is after
    that. ``now`` is assumed to be inside the check-in window —
    the caller checks the window first.
    """
    if now < start:
        return "early"
    if now <= start + timedelta(minutes=ON_TIME_GRACE_MIN):
        return "on-time"
    return "late"


def check_in(booking: dict, now: datetime) -> dict:
    """The attendance fields for a booking, or raise.

    ``booking`` is the stored booking document — the slot and
    duration come from it, not from the request. ``now`` is the
    current moment (aware) the window check runs against.

    Returns the fields the endpoint writes onto the document:
    ``attended`` True, ``checked_in_at`` (the check-in moment,
    ISO 8601), and ``check_in_status`` (``early`` | ``on-time``
    | ``late``).

    Raises ``ValueError`` with a plain message when the booking
    cannot be checked in: no confirmed appointment, a cancelled
    booking, a booking with no usable duration, too early, or
    too late (the appointment has ended).
    """
    if now.tzinfo is None:
        raise ValueError("now must be a timezone-aware datetime")

    if str(booking.get("status", "")).strip().lower() == "cancelled":
        raise ValueError(
            "booking was cancelled — re-book instead of checking in"
        )

    start = parse_moment(booking.get("appointment_at"))
    if start is None:
        raise ValueError(
            "booking has no confirmed appointment yet — confirm a "
            "time with the clinic first"
        )

    window = check_in_window(booking)
    if window is None:
        raise ValueError(
            "booking has no usable duration_min — confirm the "
            "session type with the clinic first"
        )
    opens, closes = window

    if now < opens:
        raise ValueError(
            "too early to check in — check-in opens "
            f"{opens.astimezone(SYDNEY).strftime('%H:%M')} Sydney time "
            f"({CHECK_IN_OPENS_MIN} minutes before the appointment)"
        )
    if now > closes:
        raise ValueError(
            "too late to check in — the appointment ended at "
            f"{closes.astimezone(SYDNEY).strftime('%H:%M')} Sydney time"
        )

    return {
        "attended": True,
        "checked_in_at": now.isoformat(),
        "check_in_status": check_in_status(start, now),
    }
