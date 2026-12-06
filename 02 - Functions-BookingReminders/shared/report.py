"""No-show report for the physio clinic booking reminders.

Pure Python — no Azure imports, so the report rules are testable
without a Cosmos DB account, a function host, or any cloud
credentials. The timer function (ReportNoShows) only does I/O:
read the bookings, call these rules, log the report.

The report reads only the fields this case already stores (see
shared.reminders): ``id``, ``name``, ``phone``,
``appointment_at`` (ISO 8601 with offset),
``appointment_date`` (the Sydney YYYY-MM-DD of the appointment),
``reminder_sent`` / ``reminded_at``, and the booking facts
(condition, practitioner, session_type, duration_min,
price_aud). It invents no new schema — with one documented
exception, below.

What "no-show" means here
--------------------------
The store records the appointment and whether a reminder was
sent. It does not record whether the patient turned up: there
is no attendance field yet, and no endpoint that sets one. So a
past appointment with no attendance recorded counts as a
no-show, and the report says so. Until the clinic records
attendance, the rate is an upper bound, not a verified no-show
rate: a patient who attended but was never marked attended
counts as a no-show. The functions read an optional
``attended`` flag when it is present (``item.get("attended")``),
so the day the clinic starts recording attendance the same
report becomes exact, with no code change here.

The follow-up list is the actionable half of the report: a
booking needs a call from the clinic when the appointment is
more than two hours in the past and either no reminder was ever
sent (bad phone, unparseable time — the patient was never
warned) or a reminder was sent and no attendance was recorded
(the patient was warned and still did not turn up, as far as
the store knows). Two hours is the grace period: a patient half
an hour late is still coming; a patient two hours late is not.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from shared.reminders import SYDNEY, parse_moment

# How long after the scheduled start a booking waits before it
# counts as needing follow-up: a patient two hours late is not
# coming. Shorter than that, the clinic is still waiting, not
# chasing.
FOLLOW_UP_GRACE = timedelta(hours=2)


def _stored_date(item: dict) -> date | None:
    """The stored Sydney appointment_date, or None when it is
    missing or not a YYYY-MM-DD date."""
    raw = item.get("appointment_date")
    if not raw or not isinstance(raw, str):
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _in_window(item: dict, start: date, end: date) -> bool:
    """True when the booking's stored appointment_date falls in
    [start, end]. A booking with no usable appointment_date
    cannot be placed in a window, so it is excluded — it is an
    unconfirmed request, not an appointment on a date."""
    day = _stored_date(item)
    return day is not None and start <= day <= end


def _attended(item: dict) -> bool:
    """True when the clinic recorded attendance on the document.
    The store has no attendance field yet (see the module
    docstring), so a missing flag reads as not attended."""
    return bool(item.get("attended", False))


def _appointment_moment(item: dict) -> datetime | None:
    """The confirmed slot, or None when the booking has no
    parseable appointment_at — an unconfirmed request."""
    return parse_moment(item.get("appointment_at"))


def _status(item: dict) -> str:
    """``confirmed`` when the booking has a slot, ``unconfirmed``
    when it is still a request with no time."""
    return "confirmed" if _appointment_moment(item) is not None else "unconfirmed"


def _outcome(item: dict, now: datetime) -> str:
    """What happened to this booking, as far as the store knows:
    ``unconfirmed`` (no slot), ``upcoming`` (slot in the future),
    ``attended`` (past, attendance recorded), ``no-show`` (past,
    no attendance recorded)."""
    moment = _appointment_moment(item)
    if moment is None:
        return "unconfirmed"
    if moment >= now:
        return "upcoming"
    return "attended" if _attended(item) else "no-show"


def noShowRate(bookings: list[dict], start: date, end: date,
               now: datetime | None = None) -> dict:
    """The no-show rate for confirmed appointments dated in
    [start, end] (Sydney dates, inclusive).

    Returns ``{"total", "confirmed", "noShow", "noShowRate"}``:

    - ``total`` — every document dated in the window, including
      unconfirmed requests and unparseable ones.
    - ``confirmed`` — the ones with a parseable appointment time.
    - ``noShow`` — confirmed appointments whose time has passed
      with no attendance recorded (see the module docstring: an
      upper bound until attendance is recorded).
    - ``noShowRate`` — ``noShow / confirmed`` as a 0–1 float, or
      0.0 when the window has no confirmed appointments (an
      empty window is a 0 rate, not an error — the clinic had
      nobody booked, not everybody no-show).
    """
    if now is None:
        now = datetime.now(SYDNEY)
    total = 0
    confirmed = 0
    no_show = 0
    for item in bookings:
        if not _in_window(item, start, end):
            continue
        total += 1
        moment = _appointment_moment(item)
        if moment is None:
            continue
        confirmed += 1
        if moment < now and not _attended(item):
            no_show += 1
    rate = (no_show / confirmed) if confirmed else 0.0
    return {
        "total": total,
        "confirmed": confirmed,
        "noShow": no_show,
        "noShowRate": rate,
    }


def _follow_up_reason(item: dict) -> str:
    """Why this booking needs a call, for the report text."""
    if not item.get("reminder_sent"):
        return "no reminder sent"
    return "reminded, no attendance recorded"


def bookingsNeedingFollowUp(bookings: list[dict],
                            now: datetime | None = None) -> list[dict]:
    """The bookings the clinic should call, earliest first.

    A booking needs follow-up when it has a confirmed slot more
    than two hours in the past (see FOLLOW_UP_GRACE) and no
    attendance was recorded — whether or not a reminder went
    out. The two cases the clinic cares about are the same set:

    - confirmed but no reminder sent (bad phone, or the timer
      never picked it up — the patient was never warned), and
    - reminder sent but the patient never confirmed attendance
      (warned, and still did not turn up, as far as the store
      knows).

    Attended bookings, future bookings, and bookings with no
    slot are never listed. A booking with no usable
    appointment_at has no time to be late for, so it is skipped
    — it belongs on the unconfirmed-requests list, not this one.
    """
    if now is None:
        now = datetime.now(SYDNEY)
    follow_up = []
    for item in bookings:
        moment = _appointment_moment(item)
        if moment is None:
            continue
        if now <= moment + FOLLOW_UP_GRACE:
            continue
        if _attended(item):
            continue
        follow_up.append(item)
    follow_up.sort(
        key=lambda item: (
            str(item.get("appointment_at", "")),
            str(item.get("name", "")),
        )
    )
    return follow_up


@dataclass
class Report:
    """The rendered report: ``text`` is the plain-text summary
    for the log, ``csv`` is the per-booking table, ``summary``
    is the noShowRate dict behind both."""

    text: str
    csv: str
    summary: dict


def renderReport(bookings: list[dict], start: date, end: date,
                 now: datetime | None = None) -> Report:
    """The no-show report for [start, end]: a plain-text summary
    plus a CSV string.

    The CSV has one row per booking dated in the window, sorted
    by date then time, with columns ``date, patient, phone,
    status, remindersSent, outcome`` — ``remindersSent`` is 0 or
    1 (the store keeps a flag, not a count), ``status`` is
    confirmed/unconfirmed, ``outcome`` is attended / no-show /
    upcoming / unconfirmed. The text summary carries the counts,
    the rate, the follow-up list with a reason per booking, and
    the attendance caveat when the rate rests on unrecorded
    attendance.
    """
    if now is None:
        now = datetime.now(SYDNEY)
    summary = noShowRate(bookings, start, end, now=now)
    follow_up = bookingsNeedingFollowUp(bookings, now=now)
    in_window = [item for item in bookings if _in_window(item, start, end)]
    in_window.sort(
        key=lambda item: (
            str(item.get("appointment_date", "")),
            str(item.get("appointment_at", "")),
            str(item.get("name", "")),
        )
    )

    # --- CSV ---
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(
        ["date", "patient", "phone", "status", "remindersSent", "outcome"]
    )
    for item in in_window:
        writer.writerow(
            [
                item.get("appointment_date", ""),
                item.get("name", ""),
                item.get("phone", ""),
                _status(item),
                1 if item.get("reminder_sent") else 0,
                _outcome(item, now),
            ]
        )

    # --- plain-text summary ---
    rate_pct = summary["noShowRate"] * 100
    lines = [
        f"No-show report: {start.isoformat()} to {end.isoformat()}",
        (
            f"Appointments in window: {summary['total']} "
            f"(confirmed {summary['confirmed']}, "
            f"unconfirmed {summary['total'] - summary['confirmed']})"
        ),
        (
            f"No-show: {summary['noShow']} of {summary['confirmed']} "
            f"confirmed ({rate_pct:.1f}%)"
        ),
    ]
    if summary["noShow"] > 0 and not any(
        _attended(item) for item in in_window
    ):
        lines.append(
            "Note: attendance is not recorded in the store yet, so "
            "every past appointment with no attendance mark counts "
            "as a no-show — this rate is an upper bound, not a "
            "verified no-show rate."
        )
    if follow_up:
        lines.append(f"Follow-up needed: {len(follow_up)}")
        for item in follow_up:
            moment = _appointment_moment(item)
            when = moment.astimezone(SYDNEY).strftime("%Y-%m-%d %H:%M") \
                if moment is not None else str(item.get("appointment_date", ""))
            lines.append(
                f"  {when} — {item.get('name', '')} "
                f"({item.get('phone', '')}): {_follow_up_reason(item)}"
            )
    else:
        lines.append("Follow-up needed: none")
    if summary["total"] == 0:
        lines.append("No appointments in this window.")

    return Report(text="\n".join(lines), csv=buffer.getvalue(), summary=summary)
