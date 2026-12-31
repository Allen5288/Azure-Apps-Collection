"""Reminder rules for the tool library (day 3).

Three messages, all driven by the daily timer in
``SendLoanReminders``:

- **due soon** -- the day before the due date, so the member can
  plan the trip back. The window also covers the due date itself:
  if yesterday's timer run was missed, a "due today" message this
  morning still beats silence. One message per loan per due date,
  so a renewal (day 4) that moves the due date earns a fresh
  reminder for the new date.
- **overdue** -- a nudge once a tool is late, then at most one
  every ``OVERDUE_NUDGE_EVERY_DAYS`` days. The claim key buckets
  late days (days 1-3, 4-6, ...), so a missed run sends late
  within its bucket instead of skipping to the next one, and a
  re-run inside a bucket sends nothing. The message states the
  late fee reached so far, capped at replacement value, because
  "you owe $6.00 and counting" brings tools back faster than a
  bare "please return".
- **reserved tool back** -- to the head of the queue only, once
  the tool is actually on the shelf for them: no active loan and
  not out of service. A damaged return therefore notifies nobody,
  and the second member in the queue is never told a tool is
  theirs when it is held for someone else. One message per
  reservation. Since day 4 the
  hold has a deadline (three open days from when the tool
  reached the shelf), and the message states it; the run first
  sweeps expired holds, so a promoted head is notified the same
  morning and an expired head is never told a tool is still
  theirs.

Send-once is a claim, not a flag checked then set: before sending,
the run claims the message's key in the store
(``claim_notification``), and only the run that wins the claim
sends. A timer re-run, a duplicate firing, or two instances racing
therefore cannot send twice -- the loser finds the key already
claimed. If the send itself raises, the claim is released so the
next run retries that message; the one case this cannot cover is
a send that succeeded at the provider but raised on the way back,
where the retry would duplicate -- with the log sender that
cannot happen, and a real provider (day 5) is where that trade-off
gets revisited. A store failure while claiming propagates and
stops the run: sending without a claim would break send-once, so
no claim, no send.

Planning is separate from sending (``plan_reminders`` is pure over
the loans and asset states handed to it), and malformed records --
a loan with no usable contact email or due date, a reservation
with no email -- are logged and skipped, never allowed to stop
the rest of the day's reminders.
"""

import logging
from datetime import date, timedelta

from shared.catalogue import ASSETS
from shared.loans import EMAIL_RE, late_fee_cents
from shared.sender import send_message, validate_sender_config

logger = logging.getLogger(__name__)

# Due-soon covers tomorrow and today (catch-up after a missed run).
DUE_SOON_WINDOW_DAYS = 1
# Overdue nudges: at most one per this many late days.
OVERDUE_NUDGE_EVERY_DAYS = 3

DESK_HOURS = ("The desk is open Wednesday to Sunday "
              "(closed Monday and Tuesday).")


def _money(cents):
    return f"${cents / 100:.2f}"


def _day(day):
    """'Wednesday 6 January 2027' -- no leading zero, no locale."""
    return f"{day.strftime('%A')} {day.day} {day.strftime('%B %Y')}"


def _candidate(kind, claim_key, to, subject, body, member_id, asset_id):
    return {
        "kind": kind,
        "claim_key": claim_key,
        "to": to,
        "subject": subject,
        "body": body,
        "member_id": member_id,
        "asset_id": asset_id,
    }


def _loan_candidate(loan, today):
    """The due-soon or overdue candidate for one active loan.

    Returns ``(candidate, None)``, ``(None, None)`` when nothing is
    due for this loan today, or ``(None, reason)`` when the loan
    record is unusable and should be counted as skipped.
    """
    asset = ASSETS.get(loan.get("asset_id"))
    email = loan.get("contact_email")
    if asset is None or not isinstance(email, str) \
            or not EMAIL_RE.match(email.strip()):
        return None, "no catalogue tool or no usable contact email"
    try:
        due = date.fromisoformat(loan["due_date"])
    except (KeyError, TypeError, ValueError):
        return None, "unparseable due_date"
    name = loan.get("asset_name") or asset["name"]
    asset_id = loan["asset_id"]
    member_id = loan.get("member_id")

    if today <= due <= today + timedelta(days=DUE_SOON_WINDOW_DAYS):
        when = "today" if due == today else "tomorrow"
        return _candidate(
            kind="due_soon",
            claim_key=f"due-soon:{loan['id']}:{due.isoformat()}",
            to=email.strip().lower(),
            subject=f"Tool library: {name} ({asset_id}) due {when}",
            body=(
                f"Hi, a reminder from the tool library: the {name} "
                f"({asset_id}) you borrowed is due back {when}, "
                f"{_day(due)}. {DESK_HOURS} Bringing it back on "
                "time avoids a late fee and frees it for the next "
                "member."
            ),
            member_id=member_id, asset_id=asset_id,
        ), None

    if due < today:
        late_days, fee = late_fee_cents(asset, due, today)
        bucket = (late_days - 1) // OVERDUE_NUDGE_EVERY_DAYS
        capped = fee >= asset["replacement_value_cents"]
        fee_text = (
            f"The late fee has reached {_money(fee)}, the tool's "
            "replacement value, so it will not grow further."
            if capped else
            f"The late fee so far is {_money(fee)} and grows each "
            "day until the tool comes back."
        )
        return _candidate(
            kind="overdue",
            claim_key=f"overdue:{loan['id']}:{due.isoformat()}:{bucket}",
            to=email.strip().lower(),
            subject=(f"Tool library: {name} ({asset_id}) is "
                     f"{late_days} day{'s' if late_days != 1 else ''} "
                     "overdue"),
            body=(
                f"Hi, the {name} ({asset_id}) you borrowed from "
                f"the tool library was due back on {_day(due)} and "
                f"is now {late_days} "
                f"day{'s' if late_days != 1 else ''} overdue. "
                f"{fee_text} {DESK_HOURS} Until it comes back you "
                "cannot borrow another tool, so please bring it in "
                "on the next open day."
            ),
            member_id=member_id, asset_id=asset_id,
        ), None

    return None, None


def _reserved_candidate(state, active_loan_ids):
    """The 'your tool is back' candidate for one asset state, or
    ``(None, reason_or_None)`` like ``_loan_candidate``."""
    queue = state.get("queue") or []
    if not queue or state.get("out_of_service"):
        return None, None
    # Held for the head only once nobody holds the tool. The
    # pointer is checked against the active-loan list rather than
    # trusted alone, so a stale pointer left by a failed return
    # cleanup does not suppress the message forever.
    if state.get("active_loan_id") in active_loan_ids:
        return None, None
    head = queue[0]
    email = head.get("contact_email")
    if not isinstance(email, str) or not EMAIL_RE.match(email.strip()):
        return None, "head of queue has no usable contact email"
    asset_id = state["asset_id"]
    asset = ASSETS.get(asset_id)
    name = asset["name"] if asset else asset_id
    # Reservations made from day 3 carry an id; older ones fall
    # back to the details that identify them in the queue.
    reservation_ref = head.get("id") or (
        f"{asset_id}:{head.get('member_id')}:{head.get('reserved_on')}")
    try:
        hold_expires = date.fromisoformat(head["hold_expires_on"])
    except (KeyError, TypeError, ValueError):
        hold_expires = None
    deadline = (
        f"We will hold it until the end of {_day(hold_expires)}; "
        "after that it goes to the next member in the queue. "
        if hold_expires else "")
    return _candidate(
        kind="reserved_ready",
        claim_key=f"reserved-ready:{reservation_ref}",
        to=email.strip().lower(),
        subject=f"Tool library: {name} ({asset_id}) is back for you",
        body=(
            f"Hi, good news from the tool library: the {name} "
            f"({asset_id}) you reserved is back and is being held "
            f"for you at the head of the queue. {deadline}"
            f"{DESK_HOURS} Come "
            "in on an open day to borrow it -- if your plans have "
            "changed, let the desk know so the next member can "
            "have it."
        ),
        member_id=head.get("member_id"), asset_id=asset_id,
    ), None


def plan_reminders(active_loans, asset_states, today):
    """Every message due on ``today``, in send order.

    Returns ``(candidates, skipped)`` where ``skipped`` lists why
    each unusable record was passed over. Pure: no store, no
    sender, so the windows and wording are testable on their own.
    """
    candidates, skipped = [], []
    for loan in sorted(active_loans,
                       key=lambda loan: (loan.get("due_date") or "",
                                         loan.get("asset_id") or "")):
        candidate, reason = _loan_candidate(loan, today)
        if candidate:
            candidates.append(candidate)
        elif reason:
            skipped.append(
                f"loan {loan.get('id')} ({loan.get('asset_id')}): {reason}")
    active_loan_ids = {loan.get("id") for loan in active_loans}
    for state in sorted(asset_states, key=lambda s: s.get("asset_id") or ""):
        candidate, reason = _reserved_candidate(state, active_loan_ids)
        if candidate:
            candidates.append(candidate)
        elif reason:
            skipped.append(f"asset {state.get('asset_id')}: {reason}")
    return candidates, skipped


def run_reminders(desk, today, send=None):
    """Plan, claim and send today's reminders; return a summary.

    ``send`` is injectable for tests; the default is the configured
    sender (``shared.sender``), validated before anything is
    claimed. One message failing never stops the rest: its claim
    is released for the next run and the failure is counted in the
    summary for the timer to surface.
    """
    if send is None:
        validate_sender_config()
        send = send_message
    # Expire holds before planning: an expired head must not be
    # told the tool is theirs, and the member promoted in their
    # place should hear about it in this same run.
    expired_holds = desk.expire_holds(today)
    for expired in expired_holds:
        logger.info(
            "Reservation hold for %s expired on %s; member %s "
            "removed from the head of the queue.",
            expired["asset_id"], expired["hold_expires_on"],
            expired["member_id"])
    candidates, skipped = plan_reminders(
        desk.store.active_loans(),
        [desk.store.get_asset_state(asset_id)
         for asset_id in sorted(ASSETS)],
        today,
    )
    for reason in skipped:
        logger.warning("Skipping reminder record: %s", reason)
    summary = {
        "date": today.isoformat(),
        "planned": len(candidates),
        "sent": 0,
        "already_claimed": 0,
        "failed": 0,
        "skipped": len(skipped),
        "holds_expired": len(expired_holds),
        "expired_holds": expired_holds,
        "failures": [],
    }
    for candidate in candidates:
        claim = {
            "kind": candidate["kind"],
            "member_id": candidate["member_id"],
            "asset_id": candidate["asset_id"],
            "claimed_on": today.isoformat(),
        }
        # No claim, no send: a store error here propagates and
        # stops the run rather than risking a duplicate.
        if not desk.store.claim_notification(candidate["claim_key"], claim):
            summary["already_claimed"] += 1
            continue
        try:
            send(candidate["to"], candidate["subject"], candidate["body"])
        except Exception:
            logger.exception(
                "Reminder %s for %s to member %s failed to send; "
                "releasing its claim so the next run retries.",
                candidate["kind"], candidate["asset_id"],
                candidate["member_id"])
            try:
                desk.store.release_notification_claim(candidate["claim_key"])
            except Exception:
                logger.exception(
                    "Releasing the claim for %s also failed; that "
                    "reminder will not be retried automatically.",
                    candidate["claim_key"])
            summary["failed"] += 1
            summary["failures"].append({
                "kind": candidate["kind"],
                "asset_id": candidate["asset_id"],
                "member_id": candidate["member_id"],
            })
        else:
            summary["sent"] += 1
            logger.info(
                "Reminder %s sent for %s to member %s.",
                candidate["kind"], candidate["asset_id"],
                candidate["member_id"])
    return summary
