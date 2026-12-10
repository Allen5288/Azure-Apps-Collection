"""Cancellation rules for the physio clinic appointment check-in.

Pure Python — no Azure imports, so the rules are testable without
a Cosmos DB account, a function host, or any cloud credentials.
The cancellation endpoint (CancelCheckIn) only does I/O: read the
booking, call these rules, write the cancellation back.

Why the front desk needs it: a patient rings to cancel, and until
the booking is marked cancelled the day sheet keeps expecting them
— the desk works down a sheet that includes a patient who is not
coming — and the reminders case keeps the slot as a confirmed
appointment. Cancelling writes three fields onto the document the
reminders case already stores:

- ``status`` — ``"cancelled"``. This is the field the check-in
  rules (``shared/checkin.py``) and the day sheet
  (``shared/daysheet.py``) already look for: a cancelled booking
  cannot be checked in (422 from day 1, before cancellation
  existed) and never reaches the sheet. One document, one truth —
  the same reason this case writes attendance onto the booking
  instead of a second store.
- ``cancelled_at`` — the moment of cancellation, ISO 8601 with
  offset, so the clinic can see *when* the patient cancelled, not
  just that they did.
- ``cancellation_reason`` — the reason the caller gave, trimmed,
  or None when none was given. The reason is the clinic's record
  of why the slot freed up (patient unwell, running late, double
  booked elsewhere) — the waitlist on day 4 offers the freed slot
  on, so the reason is worth keeping, not dropping.

The appointment itself is kept: ``appointment_at`` stays on the
document, so the record shows *what* was cancelled. Deleting the
slot would lose the history and leave the desk guessing whether
the booking never existed.

Three rules decide whether a booking can be cancelled, in the
order they are checked:

1. **The booking must not already be cancelled.** Checked by the
   caller, not here: the endpoint returns the stored document
   with a 200, the same idempotency as an already-checked-in
   booking — a retry after a lost response changes nothing. The
   guard is repeated here so a direct caller gets the same
   answer.
2. **The booking must not already be checked in** (422). A
   patient who has arrived has had their session — cancelling
   would rewrite history, and the morning report would lose an
   attendance it already counted.
3. **The booking must have a confirmed appointment** (422). An
   unconfirmed booking is a request, not an appointment — there
   is no slot to free, and nothing to cancel. The clinic declines
   the request instead.
4. **Now must be before the slot starts** (422). Once the slot
   has started the patient is late or a no-show, not a
   cancellation — the clinic re-books them instead of pretending
   the appointment was cancelled in time. At exactly the slot
   start the session has begun, so that is too late: "before the
   slot starts" is read literally, and the error names the start
   time so the desk can say when the window closed.

The reason is validated separately (``parse_reason``) because it
is a request problem, not a booking problem: a non-string reason
or one over ``MAX_REASON_LEN`` characters is a 400, while a
booking that cannot be cancelled is a 422. The endpoint calls
``parse_reason`` before reading the booking, so a malformed
request fails before any Cosmos DB call.
"""

from __future__ import annotations

from datetime import datetime

from shared.checkin import SYDNEY, parse_moment

# A reason is a sentence, not an essay — "patient unwell", "car
# broke down", "double-booked at work". Past 500 characters the
# desk is writing a letter, and the field stops being a usable
# note on the booking.
MAX_REASON_LEN = 500


def parse_reason(value: object | None) -> str | None:
    """The cancellation reason from a request body, or None.

    ``value`` is the ``reason`` field of the request body, when the
    body has one at all — a cancellation carries no payload, so
    None (or a blank string) means "no reason given", not a
    malformed request. A reason is trimmed, so "  unwell  " is
    stored as "unwell".

    Raises ``ValueError`` when the reason is not a string, or is
    longer than ``MAX_REASON_LEN`` characters — both are caller
    errors the endpoint turns into a 400.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("reason must be a string")
    reason = value.strip()
    if not reason:
        return None
    if len(reason) > MAX_REASON_LEN:
        raise ValueError(
            f"reason must be {MAX_REASON_LEN} characters or fewer, "
            f"got {len(reason)}"
        )
    return reason


def _is_cancelled(booking: dict) -> bool:
    """True when the booking already carries a cancelled status.

    Case-insensitive with surrounding whitespace ignored, the same
    comparison the check-in rules and the day sheet use — a status
    is a word the clinic typed, not a code the caller must match
    exactly.
    """
    return str(booking.get("status", "")).strip().lower() == "cancelled"


def cancel_booking(booking: dict, reason: str | None, now: datetime) -> dict:
    """The cancellation fields for a booking, or raise.

    ``booking`` is the stored booking document — the slot comes
    from it, not from the request. ``reason`` is the already-parsed
    reason from ``parse_reason`` (a trimmed string, or None when
    none was given). ``now`` is the current moment (aware) the
    before-the-slot check runs against.

    Returns the fields the endpoint writes onto the document:
    ``status`` "cancelled", ``cancelled_at`` (the cancellation
    moment, ISO 8601), and ``cancellation_reason`` (the reason, or
    None).

    Raises ``ValueError`` with a plain message when the booking
    cannot be cancelled: already cancelled, already checked in, no
    confirmed appointment, or the slot has already started.
    """
    if now.tzinfo is None:
        raise ValueError("now must be a timezone-aware datetime")

    if _is_cancelled(booking):
        raise ValueError(
            "booking was already cancelled"
            + (
                f" at {booking.get('cancelled_at', '')}"
                if booking.get("cancelled_at")
                else ""
            )
            + " — the cancellation stands"
        )

    if booking.get("attended"):
        raise ValueError(
            "booking was already checked in — a visit that happened "
            "cannot be cancelled"
        )

    start = parse_moment(booking.get("appointment_at"))
    if start is None:
        raise ValueError(
            "booking has no confirmed appointment yet — there is "
            "no slot to cancel"
        )

    if now >= start:
        raise ValueError(
            "too late to cancel — the appointment started at "
            f"{start.astimezone(SYDNEY).strftime('%H:%M')} Sydney time"
        )

    return {
        "status": "cancelled",
        "cancelled_at": now.isoformat(),
        "cancellation_reason": reason,
    }
