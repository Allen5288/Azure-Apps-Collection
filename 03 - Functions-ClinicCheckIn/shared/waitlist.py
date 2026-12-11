"""Waitlist rules for the physio clinic appointment check-in.

Pure Python — no Azure imports, so the rules are testable without
a Cosmos DB account, a function host, or any cloud credentials.
The waitlist endpoints (JoinWaitlist, Waitlist, ClaimWaitlist)
only do I/O: read documents, call these rules, write back.

Why the front desk needs it: a cancellation frees a slot (day 3),
and until today that slot just sat empty — the clinic had no list
of patients who wanted it. The waitlist is that list: a patient
joins for a practitioner and a day, and when a cancellation frees
a slot for that practitioner on that day, the first patient in
line is offered it. The offer is logged, not texted — this case
sends no SMS at all, and an offer text is a new sender, not a
waitlist. The desk rings the patient; the patient has two hours
to claim the slot, and if they do, the freed booking is re-booked
to them.

The waitlist lives in the same ``bookings`` container as
everything else in this case — one container, one truth, the same
reason the case writes attendance onto the booking instead of a
second store. A waitlist entry is a document with ``kind``
``"waitlist"`` (so it is never mistaken for a booking: it has no
``appointment_at``, so the day sheet already leaves it off, and
the check-in and cancellation rules never see it), plus the day
it waits for, the practitioner, and the offer state:

- ``status`` ``"waiting"`` — joined, no offer yet.
- ``status`` ``"offered"`` — a freed slot was offered, with
  ``offered_booking_id``, ``offered_at`` and ``offer_expires_at``.
  The offer is a state on the entry, not a separate document, so
  there is one place to look for who holds which slot.
- ``status`` ``"claimed"`` — the patient took the slot, with
  ``claimed_at``. The freed booking is re-booked to them at the
  same time (see ``claim``).

An offer expires two hours after it is made
(``OFFER_WINDOW_MIN``). Expiry is derived from the stored
``offer_expires_at`` and the clock, not written by a sweeper —
there is no timer in this case, and a background job that rewrote
entries would be a second writer racing the desk. A list read
shows an unclaimed offer past its expiry as ``"expired"``, and
claiming it is refused; the next cancellation offers the slot to
the next patient in line.

The queue is first-come, first-served for one practitioner and
one day, ordered by ``waitlisted_at`` (then id, so two entries
in the same instant still have a stable order). Position is
1-based: position 1 is the next patient to be offered a slot.
The offer does not check the session length fits the freed slot
— a patient waiting for a 60-minute initial cannot use a
30-minute follow-up slot, and the desk checks that when they
ring. The entry records the session type so the desk can see it.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta

from shared.checkin import SYDNEY, parse_moment
from shared.config import CONTACT_RE
from shared.daysheet import parse_day

# The offer window, in minutes. Two hours is long enough for the
# desk to ring the patient and for the patient to ring back, and
# short enough that a slot freed in the morning is not still held
# at lunchtime while the next patient in line waits. A clinic
# policy, stated here so it can be argued with — not a law of
# nature.
OFFER_WINDOW_MIN = 120

MAX_NAME_LEN = 100
MAX_PRACTITIONER_LEN = 100
MAX_SESSION_TYPE_LEN = 50

# The fields a cancellation writes onto a booking. Claiming a
# slot removes them, so the booking is a confirmed appointment
# again — not a cancelled one with a new name on it.
CANCELLED_FIELDS = ("status", "cancelled_at", "cancellation_reason")


def _clean_text(value: object, field: str, max_len: int) -> str:
    """A required trimmed string, or raise.

    Blank is missing, not empty — a waitlist entry with no name
    is a row the desk cannot ring.
    """
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} is required")
    text = value.strip()
    if len(text) > max_len:
        raise ValueError(
            f"{field} must be {max_len} characters or fewer, "
            f"got {len(text)}"
        )
    return text


def parse_join(body: dict, now: datetime) -> dict:
    """The validated join fields from a request body, or raise.

    ``body`` is the JSON object the caller posted. ``now`` is the
    current moment (aware) the not-in-the-past check runs
    against. Returns the cleaned fields: ``name``, ``phone``,
    ``practitioner``, ``date`` (a ``date``), and ``session_type``
    (a trimmed string, or None when none was given).

    Raises ``ValueError`` with a plain message when the request
    cannot be joined: a missing or blank name, practitioner or
    date, a phone that is not an Australian mobile, a date that
    does not parse as YYYY-MM-DD, or a date in the past — joining
    a waitlist for yesterday is a caller error, not a queue.
    """
    if now.tzinfo is None:
        raise ValueError("now must be a timezone-aware datetime")

    name = _clean_text(body.get("name"), "name", MAX_NAME_LEN)

    phone = body.get("phone")
    if not isinstance(phone, str) or not CONTACT_RE.match(phone.strip()):
        raise ValueError(
            "phone must be an Australian mobile (+614xxxxxxxx)"
        )
    phone = phone.strip()

    practitioner = _clean_text(
        body.get("practitioner"), "practitioner", MAX_PRACTITIONER_LEN
    )

    raw_date = body.get("date")
    day = parse_day(raw_date.strip()) if isinstance(raw_date, str) else None
    if day is None:
        raise ValueError(f"date must be YYYY-MM-DD, got {raw_date!r}")
    if day < now.astimezone(SYDNEY).date():
        raise ValueError(
            f"date {day.isoformat()} is in the past — the waitlist "
            "is for a day that has not happened yet"
        )

    session_type = body.get("session_type")
    if session_type is None or (
        isinstance(session_type, str) and not session_type.strip()
    ):
        session_type = None
    elif isinstance(session_type, str):
        session_type = session_type.strip()
        if len(session_type) > MAX_SESSION_TYPE_LEN:
            raise ValueError(
                "session_type must be "
                f"{MAX_SESSION_TYPE_LEN} characters or fewer, "
                f"got {len(session_type)}"
            )
    else:
        raise ValueError("session_type must be a string")

    return {
        "name": name,
        "phone": phone,
        "practitioner": practitioner,
        "date": day,
        "session_type": session_type,
    }


def new_entry(fields: dict, now: datetime) -> dict:
    """A new waitlist document from validated join fields.

    The id is ``W-`` plus eight hex characters from a uuid — a
    waitlist has no counter to hand out numbers from, and two
    joins in the same instant still need different ids. The
    entry starts ``"waiting"`` with no offer: joining a list is
    not being offered a slot.
    """
    if now.tzinfo is None:
        raise ValueError("now must be a timezone-aware datetime")
    return {
        "id": "W-" + uuid.uuid4().hex[:8],
        "kind": "waitlist",
        "name": fields["name"],
        "phone": fields["phone"],
        "practitioner": fields["practitioner"],
        "appointment_date": fields["date"].isoformat(),
        "session_type": fields["session_type"],
        "waitlisted_at": now.isoformat(),
        "status": "waiting",
        "offered_booking_id": None,
        "offered_at": None,
        "offer_expires_at": None,
        "claimed_at": None,
    }


def _is_waitlist(entry: dict) -> bool:
    """True when the document is a waitlist entry, not a booking."""
    return entry.get("kind") == "waitlist"


def _same_queue(entry: dict, practitioner: str, day: date) -> bool:
    """True when the entry waits for this practitioner and day.

    The practitioner is a name the clinic typed, not a code the
    caller must match exactly — the comparison is
    case-insensitive with surrounding whitespace ignored, the
    same comparison the other rules use for a status.
    """
    if not _is_waitlist(entry):
        return False
    if entry.get("status") not in ("waiting", "offered"):
        return False
    if str(entry.get("practitioner", "")).strip().lower() != (
        practitioner.strip().lower()
    ):
        return False
    return parse_day(entry.get("appointment_date")) == day


def queue(entries: list[dict], practitioner: str, day: date) -> list[dict]:
    """The live queue for a practitioner and day, in order.

    Only entries still in line — ``"waiting"`` or ``"offered"``
    — are in the queue. A claimed entry is booked now (it shows
    on the day sheet instead), and an expired offer has dropped
    out of line. Ordered by when the patient joined, then by id,
    so the order is stable even when two patients join in the
    same instant.
    """
    lined_up = [
        entry for entry in entries if _same_queue(entry, practitioner, day)
    ]
    lined_up.sort(
        key=lambda entry: (
            entry.get("waitlisted_at") or "",
            entry.get("id") or "",
        )
    )
    return lined_up


def position(entry: dict, entries: list[dict]) -> int | None:
    """The 1-based position of ``entry`` in its queue, or None.

    None when the entry is not in line any more — claimed, or
    never a waitlist entry at all. Position 1 is the next patient
    to be offered a slot.
    """
    day = parse_day(entry.get("appointment_date"))
    if day is None:
        return None
    lined_up = queue(entries, str(entry.get("practitioner", "")), day)
    for index, queued in enumerate(lined_up, start=1):
        if queued.get("id") == entry.get("id"):
            return index
    return None


def offer_status(entry: dict, now: datetime) -> str:
    """The entry's status as the desk sees it right now.

    An offer past its expiry reads ``"expired"`` without any
    write — there is no sweeper in this case, so expiry has to be
    a derivation, not a stored state. Every other status is the
    stored one. A naive ``now`` is a caller bug, not a status.
    """
    if now.tzinfo is None:
        raise ValueError("now must be a timezone-aware datetime")
    status = entry.get("status")
    if status == "offered":
        expires = parse_moment(entry.get("offer_expires_at"))
        if expires is not None and now > expires:
            return "expired"
    return status


def _booking_day(booking: dict) -> date | None:
    """The Sydney date of the freed slot, or None.

    The stored ``appointment_date`` is the clinic's own record
    of the day, so it wins when present; without it, the day is
    derived from the appointment's Sydney date — the same
    derivation the day sheet uses.
    """
    stored = booking.get("appointment_date")
    if stored and isinstance(stored, str) and stored.strip():
        return parse_day(stored.strip())
    start = parse_moment(booking.get("appointment_at"))
    if start is None:
        return None
    return start.astimezone(SYDNEY).date()


def select_offer(booking: dict, entries: list[dict]) -> dict | None:
    """The first waitlisted patient for the freed slot, or None.

    ``booking`` is the just-cancelled booking — the slot comes
    from it, not from the request. The offer goes to the first
    patient in line for the same practitioner on the same day.
    None when nobody is waiting for that practitioner and day —
    the slot simply stays free, and the desk offers it to the
    next caller.
    """
    day = _booking_day(booking)
    if day is None:
        return None
    practitioner = str(booking.get("practitioner", ""))
    if not practitioner.strip():
        return None
    lined_up = queue(entries, practitioner, day)
    waiting = [
        entry for entry in lined_up if entry.get("status") == "waiting"
    ]
    return waiting[0] if waiting else None


def offer_fields(booking_id: str, now: datetime) -> dict:
    """The offer fields for a waitlist entry, or raise.

    The entry becomes ``"offered"`` for the freed booking, with
    the offer moment and the expiry — ``now`` plus
    ``OFFER_WINDOW_MIN`` minutes. At exactly the expiry the
    offer still stands: the boundary belongs to the patient, the
    same as the check-in window edges on day 1.
    """
    if now.tzinfo is None:
        raise ValueError("now must be a timezone-aware datetime")
    return {
        "status": "offered",
        "offered_booking_id": booking_id,
        "offered_at": now.isoformat(),
        "offer_expires_at": (
            now + timedelta(minutes=OFFER_WINDOW_MIN)
        ).isoformat(),
    }


def claim(entry: dict, booking: dict | None, now: datetime) -> tuple[dict, dict]:
    """The fields a claim writes, or raise.

    ``entry`` is the waitlist entry holding the offer;
    ``booking`` is the freed booking document it points at
    (None when it no longer exists). ``now`` is the current
    moment (aware).

    Returns ``(entry_fields, booking_fields)``: the entry
    becomes ``"claimed"`` with ``claimed_at``, and the booking
    is re-booked to the waitlisted patient — their name and
    phone, attendance reset, and the cancellation fields removed
    by the caller (see ``CANCELLED_FIELDS``). The slot's own
    details stay: the session type, duration and price are the
    slot's, not the patient's — the patient takes the slot that
    freed up, as it is.

    Raises ``ValueError`` with a plain message when the slot
    cannot be claimed: the entry is not a waitlist entry, it was
    never offered, the offer has expired, or the booking is gone
    or no longer cancelled (someone else took the slot first).
    """
    if now.tzinfo is None:
        raise ValueError("now must be a timezone-aware datetime")

    if not _is_waitlist(entry):
        raise ValueError("not a waitlist entry")

    if entry.get("status") == "claimed":
        raise ValueError(
            "this waitlist entry already claimed a slot"
            + (
                f" at {entry.get('claimed_at', '')}"
                if entry.get("claimed_at")
                else ""
            )
            + " — the claim stands"
        )
    if entry.get("status") != "offered":
        raise ValueError(
            "this waitlist entry has no live offer to claim — "
            "it has not been offered a slot yet"
        )

    expires = parse_moment(entry.get("offer_expires_at"))
    if expires is not None and now > expires:
        raise ValueError(
            "the offer expired at "
            f"{expires.astimezone(SYDNEY).strftime('%H:%M')} Sydney time "
            "— the slot goes to the next patient in line"
        )

    if booking is None:
        raise ValueError(
            "the offered slot no longer exists — it cannot be claimed"
        )
    if str(booking.get("status", "")).strip().lower() != "cancelled":
        raise ValueError(
            "the offered slot is no longer cancelled — someone else "
            "took it first, or it was re-booked"
        )

    entry_fields = {
        "status": "claimed",
        "claimed_at": now.isoformat(),
    }
    booking_fields = {
        "name": entry.get("name"),
        "phone": entry.get("phone"),
        "attended": False,
        "checked_in_at": "",
        "check_in_status": None,
    }
    return entry_fields, booking_fields


def waitlist_view(
    entries: list[dict], practitioner: str, day: date, now: datetime
) -> dict:
    """The waitlist for a practitioner and day: rows plus counts.

    ``entries`` is the day's waitlist documents from the store —
    the endpoint queries by practitioner and appointment date and
    passes what came back; this function still filters, so a
    booking, or an entry for another practitioner or day, never
    lands on the list. Each row carries the waitlist id, the
    position in line, the patient, the session type they wait
    for, when they joined, and the offer state as the desk sees
    it right now (an unclaimed offer past its expiry reads
    ``"expired"``). Claimed entries are not rows — the patient is
    booked now, and shows on the day sheet instead.

    The summary counts what the desk asks first: how many are in
    line, how many of those hold a live offer, and how many
    offers have expired unclaimed.
    """
    if now.tzinfo is None:
        raise ValueError("now must be a timezone-aware datetime")

    lined_up = queue(entries, practitioner, day)
    rows = []
    for index, entry in enumerate(lined_up, start=1):
        status = offer_status(entry, now)
        rows.append(
            {
                "waitlist_id": entry.get("id"),
                "position": index,
                "name": entry.get("name"),
                "phone": entry.get("phone"),
                "session_type": entry.get("session_type"),
                "waitlisted_at": entry.get("waitlisted_at"),
                "status": status,
                "offered_booking_id": entry.get("offered_booking_id"),
                "offer_expires_at": entry.get("offer_expires_at"),
            }
        )

    summary = {
        "total": len(rows),
        "waiting": sum(1 for row in rows if row["status"] == "waiting"),
        "offered": sum(1 for row in rows if row["status"] == "offered"),
        "expired": sum(1 for row in rows if row["status"] == "expired"),
    }
    return {
        "practitioner": practitioner,
        "date": day.isoformat(),
        "entries": rows,
        "summary": summary,
    }
