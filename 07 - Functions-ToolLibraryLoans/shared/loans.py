"""Loan desk rules for the tool library.

The library is open Wednesday to Sunday and closed Monday and Tuesday,
so a due date that lands on a closed day rolls forward to Wednesday --
a member is never "late" for a day the desk was shut.

Rules enforced here, in the order a desk volunteer would check them:

- the tool exists and is not out of service (damaged, awaiting repair);
- the member is not blocked by an overdue loan, and holds fewer than
  ``MAX_ACTIVE_LOANS`` tools already;
- the tool is not already out, and if a reservation queue exists only
  the member at the head of it may borrow (their reservation is then
  consumed);
- borrowing is idempotent on ``idempotency_key``: a retried request
  returns the same loan instead of failing as "already on loan", and
  the same key with different details is a conflict;
- a return closes the loan, charges late days at the category rate
  capped at the tool's replacement value, and a damaged return takes
  the tool out of service until it is repaired;
- reservations are a FIFO queue per tool, and only make sense while
  the tool is unavailable -- if it is on the shelf, borrow it.

Day 2 moved the state behind ``shared/store.py``: the desk holds no
loans itself, it reads and writes through the store, so Cosmos DB in
Azure and memory in tests run exactly the same rules. Claiming a
tool, joining its queue and clearing it on return all replace the
tool's asset-state document under an etag condition; losing that
race is a 409 the caller can retry, never one drill promised to two
members. See ``shared/store.py`` for the partition layout.

Day 3 adds the reminder timer (``SendLoanReminders`` over
``shared/reminders.py``): due-soon, overdue and reserved-tool-back
messages, each claimed send-once in the store before it is sent.

Day 4 adds the three ways a loan or a hold ends without a plain
return: a loan may be renewed once, only while nobody is queued
for the tool and it is not overdue; a reservation hold at the head
of the queue expires after ``HOLD_OPEN_DAYS`` open days on the
shelf, so a no-show cannot block a tool forever; and a repaired
tool can be returned to service, which starts the head-of-queue
hold clock. Hold expiry is applied lazily whenever the desk
touches a tool (borrow, reserve, availability) and swept for
every tool by the daily reminder timer, so an expired hold never
depends on which endpoint notices first.
"""

import copy
import logging
import re
import uuid
from datetime import date, timedelta

from shared.catalogue import ASSETS, get_asset, loan_terms
from shared.store import InMemoryStore, StoreConflict, get_store

MAX_ACTIVE_LOANS = 3
# One renewal per loan, and a head-of-queue hold lasts this many
# open days (the day the tool reaches the shelf counts as day one).
MAX_RENEWALS = 1
HOLD_OPEN_DAYS = 3
# Monday=0 ... Sunday=6. Closed Monday and Tuesday.
CLOSED_WEEKDAYS = {0, 1}
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class LoanError(Exception):
    """A rejection the caller can fix, with a stable code and status."""

    def __init__(self, code, message, status=400, **details):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = details


def next_open_day(day):
    """Roll ``day`` forward past closed days (Mon/Tue)."""
    while day.weekday() in CLOSED_WEEKDAYS:
        day += timedelta(days=1)
    return day


def due_date_for(asset, borrowed_on):
    loan_days, _ = loan_terms(asset)
    return next_open_day(borrowed_on + timedelta(days=loan_days))


def late_fee_cents(asset, due, returned_on):
    """Late fee in cents: per-day rate, capped at replacement value."""
    late_days = max(0, (returned_on - due).days)
    _, per_day = loan_terms(asset)
    return late_days, min(late_days * per_day,
                          asset["replacement_value_cents"])


def hold_expiry_for(held_from):
    """Last day of a hold that starts on ``held_from``.

    The hold covers ``HOLD_OPEN_DAYS`` open days counting the
    start day when the desk is open, skipping closed Mondays and
    Tuesdays: a tool returned on Sunday is held Sunday, Wednesday
    and Thursday, never expiring on a day nobody could collect it.
    """
    day = next_open_day(held_from)
    for _ in range(HOLD_OPEN_DAYS - 1):
        day = next_open_day(day + timedelta(days=1))
    return day


def _renumber_queue(queue):
    """Queue with positions renumbered and hold stamps cleared.

    Only the head of the queue can be on hold, and only while the
    tool is on the shelf for them; everyone behind them is simply
    waiting, so a stale stamp must never survive a promotion.
    """
    renumbered = []
    for position, reservation in enumerate(queue, 1):
        entry = {key: value for key, value in reservation.items()
                 if key not in ("hold_started_on", "hold_expires_on")}
        entry["queue_position"] = position
        renumbered.append(entry)
    return renumbered


def _stamp_hold(queue, today):
    """Renumbered queue whose head is on hold from ``today``."""
    queue = _renumber_queue(queue)
    if queue:
        queue[0]["hold_started_on"] = today.isoformat()
        queue[0]["hold_expires_on"] = hold_expiry_for(today).isoformat()
    return queue


def _require_member(payload):
    member_id = payload.get("member_id")
    if not isinstance(member_id, str) or not member_id.strip():
        raise LoanError("missing_member_id", "member_id is required.")
    email = payload.get("contact_email")
    if not isinstance(email, str) or not EMAIL_RE.match(email.strip()):
        raise LoanError("bad_contact_email",
                        "contact_email must be a valid email address; "
                        "it is how due-date reminders reach the member.")
    return member_id.strip(), email.strip().lower()


def _require_asset(payload):
    asset_id = payload.get("asset_id")
    asset = get_asset(asset_id)
    if asset is None:
        raise LoanError("unknown_asset",
                        f"No tool with id {asset_id!r} in the catalogue.",
                        status=404)
    return asset_id.strip().upper(), asset


def _public(loan):
    """A loan as the desk hands it out.

    The idempotency key is stored on the loan document so a retry
    can find it, but it is request bookkeeping, not part of the
    loan, so it never leaves in a response.
    """
    return {key: copy.deepcopy(value) for key, value in loan.items()
            if key != "idempotency_key"}


def _concurrent(asset):
    return LoanError(
        "concurrent_update",
        f"{asset['name']} was just updated by another desk request; "
        "check availability and try again.",
        status=409)


class LoanDesk:
    """The desk rules over a store (Cosmos DB, or memory locally)."""

    def __init__(self, store=None):
        self.store = store if store is not None else InMemoryStore()

    # -- queries -----------------------------------------------------

    def _active_loan(self, state):
        if not state["active_loan_id"]:
            return None
        return self.store.get_loan(state["active_loan_id"],
                                   state["active_member_id"])

    def active_loan_for(self, asset_id):
        loan = self._active_loan(self.store.get_asset_state(asset_id))
        return _public(loan) if loan else None

    def active_loans_of(self, member_id):
        return [_public(loan) for loan in self.store.loans_of(member_id)
                if loan["status"] == "active"]

    def _expire_queue(self, state, loan, today):
        """Apply hold expiry to one asset state.

        Returns ``(state, expired, changed)``. The clock only runs
        while the tool is on the shelf for the head of the queue:
        not on loan, not out of service. A head with no expiry
        stamp (a hold that predates day 4, or one whose stamp is
        unreadable) is stamped from today rather than dropped --
        the member gets the full window from when the desk first
        notices the hold, never a surprise expiry. An expired head
        is removed and the next member is promoted with a fresh
        window starting today, so a missed sweep does not eat
        into the next member's hold.
        """
        queue = state["queue"]
        if not queue or state["out_of_service"] or loan is not None:
            return state, [], False
        expires_raw = queue[0].get("hold_expires_on")
        try:
            expires = date.fromisoformat(expires_raw) if expires_raw else None
        except (TypeError, ValueError):
            logging.warning(
                "Reservation %s for %s has unreadable hold_expires_on "
                "%r; restarting its hold window.",
                queue[0].get("id"), state["asset_id"], expires_raw)
            expires = None
        if expires is None:
            return {**state, "queue": _stamp_hold(queue, today)}, [], True
        if today <= expires:
            return state, [], False
        expired = [{
            "asset_id": state["asset_id"],
            "member_id": queue[0].get("member_id"),
            "reservation_id": queue[0].get("id"),
            "hold_expires_on": expires.isoformat(),
        }]
        return ({**state, "queue": _stamp_hold(queue[1:], today)},
                expired, True)

    def _apply_hold_expiry(self, asset, state, today):
        """Expire/stamp the hold on ``state``, etag-checked.

        Retries against fresh state on a lost race (the other
        request may have borrowed, reserved or already expired
        the hold), then answers 409 like every other desk race.
        Returns ``(state, expired)`` with the state as saved.
        """
        for _attempt in range(3):
            loan = self._active_loan(state)
            new_state, expired, changed = self._expire_queue(
                state, loan, today)
            if not changed:
                return state, []
            try:
                return self.store.save_asset_state(new_state), expired
            except StoreConflict:
                state = self.store.get_asset_state(state["asset_id"])
        raise _concurrent(asset)

    def expire_holds(self, today):
        """Sweep every tool for expired holds; return what expired.

        The daily timer calls this before planning reminders, so a
        promoted head gets their "tool is back" message the same
        morning. Desk endpoints also expire lazily per tool, so
        this sweep is about notifying promptly, not correctness.
        """
        expired = []
        for asset_id in sorted(ASSETS):
            state = self.store.get_asset_state(asset_id)
            _, just_expired = self._apply_hold_expiry(
                ASSETS[asset_id], state, today)
            expired.extend(just_expired)
        return expired

    def availability(self, asset_id, today=None):
        asset = get_asset(asset_id)
        if asset is None:
            raise LoanError("unknown_asset",
                            f"No tool with id {asset_id!r} in the catalogue.",
                            status=404)
        asset_id = asset_id.strip().upper()
        state = self.store.get_asset_state(asset_id)
        if today is not None:
            # Lazy expiry: a public availability check after the
            # hold window must not keep promising a held tool.
            state, _ = self._apply_hold_expiry(asset, state, today)
        queue = state["queue"]
        loan = self._active_loan(state)
        if state["out_of_service"]:
            status = "out_of_service"
        elif loan is not None:
            status = "on_loan"
        elif queue:
            status = "reserved"
        else:
            status = "available"
        return {
            "asset_id": asset_id,
            "name": asset["name"],
            "category": asset["category"],
            "status": status,
            # The due date is public (it sets expectations); who holds
            # the tool is not.
            "due_date": loan["due_date"] if loan else None,
            "reservation_queue_length": len(queue),
            # The hold deadline is public like the due date -- it
            # tells the next member when to check back -- but who
            # the hold is for never is.
            "hold_expires_on": (queue[0].get("hold_expires_on")
                                if status == "reserved" and queue
                                else None),
        }

    def member_loans(self, member_id, today):
        """Everything the desk knows about one member's borrowing.

        Active loans first (soonest due first), each flagged if it
        is already overdue and what the late fee has reached so far,
        then returned loans newest first. There is no member
        registry yet -- a member is a bare id the desk types in -- so
        an unknown member is an empty history, not a 404: the desk
        cannot tell a new member from a mistyped id, and pretending
        otherwise would invent a registry this case does not have.
        """
        if not isinstance(member_id, str) or not member_id.strip():
            raise LoanError("missing_member_id", "member_id is required.")
        member_id = member_id.strip()
        active, returned = [], []
        for loan in self.store.loans_of(member_id):
            view = _public(loan)
            # Loans borrowed before day 4 carry no renewal fields.
            view.setdefault("renewal_count", 0)
            view.setdefault("renewed_on", None)
            if loan["status"] == "active":
                due = date.fromisoformat(loan["due_date"])
                late_days, fee = late_fee_cents(
                    ASSETS[loan["asset_id"]], due, today)
                view["overdue"] = due < today
                view["late_days_so_far"] = late_days
                view["late_fee_cents_so_far"] = fee
                active.append(view)
            else:
                returned.append(view)
        active.sort(key=lambda loan: (loan["due_date"], loan["asset_id"]))
        returned.sort(key=lambda loan: (loan["returned_on"] or "",
                                        loan["borrowed_on"]),
                      reverse=True)
        return {
            "member_id": member_id,
            "active_loans": active,
            "returned_loans": returned,
            "active_loan_count": len(active),
            "loan_limit": MAX_ACTIVE_LOANS,
            "blocked_by_overdue": any(loan["overdue"] for loan in active),
        }

    def overdue_loans(self, today):
        overdue = []
        for loan in self.store.active_loans():
            due = date.fromisoformat(loan["due_date"])
            if due < today:
                asset = ASSETS[loan["asset_id"]]
                late_days, fee = late_fee_cents(asset, due, today)
                overdue.append({**_public(loan), "late_days": late_days,
                                "late_fee_cents_so_far": fee})
        return sorted(overdue, key=lambda loan: loan["due_date"])

    # -- commands ------------------------------------------------------

    def borrow(self, payload, today):
        if not isinstance(payload, dict):
            raise LoanError("bad_payload", "Request body must be a JSON object.")
        member_id, email = _require_member(payload)
        asset_id, asset = _require_asset(payload)

        key = payload.get("idempotency_key")
        if key is not None:
            if not isinstance(key, str) or not key.strip():
                raise LoanError("bad_idempotency_key",
                                "idempotency_key must be a non-empty string.")
            seen = self.store.find_by_idempotency_key(key.strip())
            if seen is not None:
                if (seen["member_id"], seen["asset_id"]) != (member_id, asset_id):
                    raise LoanError(
                        "idempotency_conflict",
                        "This idempotency_key was already used for a "
                        "different loan; use a new key for a new loan.",
                        status=409)
                return _public(seen), False

        state = self.store.get_asset_state(asset_id)
        if state["out_of_service"]:
            raise LoanError("out_of_service",
                            f"{asset['name']} ({asset_id}) is out of service: "
                            f"{state['out_of_service']}",
                            status=409)
        state, _ = self._apply_hold_expiry(asset, state, today)
        mine = self.active_loans_of(member_id)
        overdue = [loan for loan in mine
                   if date.fromisoformat(loan["due_date"]) < today]
        if overdue:
            raise LoanError(
                "member_blocked_overdue",
                "This member has an overdue tool and cannot borrow "
                "until it comes back.",
                status=409,
                overdue_asset_ids=[loan["asset_id"] for loan in overdue])
        if len(mine) >= MAX_ACTIVE_LOANS:
            raise LoanError(
                "loan_limit_reached",
                f"A member may hold at most {MAX_ACTIVE_LOANS} tools at once.",
                status=409)
        current = self._active_loan(state)
        if current is not None:
            raise LoanError(
                "already_on_loan",
                f"{asset['name']} ({asset_id}) is already on loan; "
                "reserve it to join the queue.",
                status=409,
                due_date=current["due_date"])
        queue = state["queue"]
        if queue and queue[0]["member_id"] != member_id:
            raise LoanError(
                "reserved_for_another_member",
                f"{asset['name']} ({asset_id}) is held for the member at "
                "the head of the reservation queue.",
                status=409,
                reservation_queue_length=len(queue))

        loan = {
            "id": uuid.uuid4().hex,
            "asset_id": asset_id,
            "asset_name": asset["name"],
            "member_id": member_id,
            "contact_email": email,
            "borrowed_on": today.isoformat(),
            "due_date": due_date_for(asset, today).isoformat(),
            "status": "active",
            "returned_on": None,
            "late_days": None,
            "late_fee_cents": None,
            "renewal_count": 0,
            "renewed_on": None,
            "previous_due_date": None,
        }
        if key is not None:
            loan["idempotency_key"] = key.strip()

        # Claim the tool first, under the asset state's etag: this
        # is the write two racing borrows cannot both win. The head
        # of the queue borrowing consumes their reservation in the
        # same replace, and the rest of the queue renumbers.
        remaining = queue[1:] if queue else []
        claimed = {
            **state,
            # The next member is only waiting now, not on hold:
            # their clock starts when this loan comes back.
            "queue": _renumber_queue(remaining),
            "active_loan_id": loan["id"],
            "active_member_id": member_id,
        }
        try:
            self.store.save_asset_state(claimed)
        except StoreConflict:
            raise _concurrent(asset)
        try:
            saved = self.store.create_loan(loan)
        except Exception:
            # The claim landed but the loan did not: hand the tool
            # back rather than leaving it pointing at a loan that
            # does not exist. Best effort -- if this also fails, the
            # pointer is stale and availability reads no loan, which
            # the log lines below make findable.
            logging.exception(
                "Loan create failed after claiming %s; rolling the "
                "claim back.", asset_id)
            try:
                current_state = self.store.get_asset_state(asset_id)
                if current_state["active_loan_id"] == loan["id"]:
                    current_state["active_loan_id"] = None
                    current_state["active_member_id"] = None
                    self.store.save_asset_state(current_state)
            except Exception:
                logging.exception(
                    "Claim rollback for %s also failed; asset state "
                    "points at missing loan %s.", asset_id, loan["id"])
            raise LoanError(
                "store_unavailable",
                "The loan could not be recorded; nothing was borrowed. "
                "Try again.",
                status=503)
        return _public(saved), True

    def return_tool(self, payload, today):
        if not isinstance(payload, dict):
            raise LoanError("bad_payload", "Request body must be a JSON object.")
        asset_id, asset = _require_asset(payload)
        condition = payload.get("condition", "ok")
        if condition not in ("ok", "damaged"):
            raise LoanError("bad_condition",
                            "condition must be 'ok' or 'damaged'.")
        note = payload.get("note")
        if condition == "damaged" and not (isinstance(note, str)
                                           and note.strip()):
            raise LoanError("damage_note_required",
                            "A damaged return needs a note saying what "
                            "is wrong, so the repair volunteer can act.")
        state = self.store.get_asset_state(asset_id)
        loan = self._active_loan(state)
        if loan is None:
            raise LoanError("not_on_loan",
                            f"{asset['name']} ({asset_id}) has no active "
                            "loan to return.",
                            status=409)
        late_days, fee = late_fee_cents(
            asset, date.fromisoformat(loan["due_date"]), today)
        loan.update(status="returned", returned_on=today.isoformat(),
                    late_days=late_days, late_fee_cents=fee,
                    condition=condition)
        saved = self.store.update_loan(loan)

        # Clear the tool's pointer (and quarantine it if damaged).
        # The loan is already closed, so a lost etag race here is
        # retried against fresh state instead of failing the return
        # the member is standing at the desk for.
        queue = state["queue"]
        for _attempt in range(3):
            try:
                # An undamaged return starts the head-of-queue hold
                # clock today; a damaged one clears any stamp, so
                # the queue waits out the repair without the hold
                # expiring on a tool nobody could borrow.
                queue = (_renumber_queue(state["queue"])
                         if condition == "damaged"
                         else _stamp_hold(state["queue"], today))
                cleared = {
                    **state,
                    "queue": queue,
                    "active_loan_id": None,
                    "active_member_id": None,
                    "out_of_service": (note.strip()
                                       if condition == "damaged"
                                       else state["out_of_service"]),
                }
                self.store.save_asset_state(cleared)
                queue = cleared["queue"]
                break
            except StoreConflict:
                state = self.store.get_asset_state(asset_id)
                queue = state["queue"]
        else:  # pragma: no cover - three lost races in a row
            logging.error(
                "Return of %s closed loan %s but the asset state "
                "could not be cleared after retries.",
                asset_id, loan["id"])
        return {
            **_public(saved),
            # Who is next is the desk's business; the returning member
            # only needs to know the tool is spoken for.
            "next_reservation_waiting": bool(queue)
            and condition != "damaged",
            "hold_expires_on": (queue[0].get("hold_expires_on")
                                if queue and condition != "damaged"
                                else None),
        }

    def reserve(self, payload, today):
        if not isinstance(payload, dict):
            raise LoanError("bad_payload", "Request body must be a JSON object.")
        member_id, email = _require_member(payload)
        asset_id, asset = _require_asset(payload)
        state = self.store.get_asset_state(asset_id)
        if state["out_of_service"]:
            raise LoanError("out_of_service",
                            f"{asset['name']} ({asset_id}) is out of service: "
                            f"{state['out_of_service']}",
                            status=409)
        state, _ = self._apply_hold_expiry(asset, state, today)
        loan = self._active_loan(state)
        queue = state["queue"]
        if loan is None and not queue:
            raise LoanError("available_now",
                            f"{asset['name']} ({asset_id}) is on the shelf "
                            "now; borrow it instead of reserving.",
                            status=409)
        if loan is not None and loan["member_id"] == member_id:
            raise LoanError("already_borrowed_by_member",
                            "This member already holds this tool.",
                            status=409)
        if any(r["member_id"] == member_id for r in queue):
            raise LoanError("already_reserved",
                            "This member is already in the queue for "
                            "this tool.",
                            status=409)
        reservation = {
            # Day 3: a stable id per reservation, so the "your tool
            # is back" reminder can claim send-once against this
            # reservation rather than against member + date.
            "id": uuid.uuid4().hex,
            "asset_id": asset_id,
            "member_id": member_id,
            "contact_email": email,
            "reserved_on": today.isoformat(),
            "queue_position": len(queue) + 1,
        }
        try:
            self.store.save_asset_state(
                {**state, "queue": [*queue, reservation]})
        except StoreConflict:
            raise _concurrent(asset)
        return reservation

    def renew(self, payload, today):
        """Renew the active loan on a tool, once, queue permitting.

        The new due date extends from the current due date by the
        category loan length -- renewing early never shortens the
        loan -- and rolls past closed days like a fresh borrow.
        Renewal is refused while anyone is queued (their wait was
        priced on the current due date), once the loan is overdue
        (a renewal must not erase a late fee already running), and
        after the one renewal is used. Only the member holding the
        tool may renew it; the holder is never named to anyone else.
        """
        if not isinstance(payload, dict):
            raise LoanError("bad_payload", "Request body must be a JSON object.")
        member_id = payload.get("member_id")
        if not isinstance(member_id, str) or not member_id.strip():
            raise LoanError("missing_member_id", "member_id is required.")
        member_id = member_id.strip()
        asset_id, asset = _require_asset(payload)
        state = self.store.get_asset_state(asset_id)
        loan = self._active_loan(state)
        if loan is None:
            raise LoanError("not_on_loan",
                            f"{asset['name']} ({asset_id}) has no active "
                            "loan to renew.",
                            status=409)
        if loan["member_id"] != member_id:
            raise LoanError("not_held_by_member",
                            "Only the member holding this tool may "
                            "renew its loan.",
                            status=409)
        due = date.fromisoformat(loan["due_date"])
        if due < today:
            late_days, fee = late_fee_cents(asset, due, today)
            raise LoanError(
                "renewal_blocked_overdue",
                "This loan is already overdue and cannot be renewed; "
                "bring the tool back and borrow it again if it is "
                "still free.",
                status=409, due_date=loan["due_date"],
                late_days=late_days, late_fee_cents_so_far=fee)
        if loan.get("renewal_count", 0) >= MAX_RENEWALS:
            raise LoanError(
                "already_renewed",
                "This loan has already been renewed once; the tool "
                "must come back by its due date.",
                status=409, due_date=loan["due_date"],
                renewed_on=loan.get("renewed_on"))
        if state["queue"]:
            raise LoanError(
                "renewal_blocked_by_queue",
                f"{asset['name']} ({asset_id}) cannot be renewed: "
                "another member is queued for it.",
                status=409, due_date=loan["due_date"],
                reservation_queue_length=len(state["queue"]))
        # Claim the asset state before moving the due date, under
        # its etag, so a reservation racing this renewal cannot
        # slip in between the queue check and the loan update:
        # whichever write lands first decides, and the loser gets
        # a 409 to retry against the new reality.
        try:
            self.store.save_asset_state(state)
        except StoreConflict:
            raise _concurrent(asset)
        loan_days, _ = loan_terms(asset)
        previous_due = loan["due_date"]
        loan.update(
            due_date=next_open_day(
                due + timedelta(days=loan_days)).isoformat(),
            renewal_count=loan.get("renewal_count", 0) + 1,
            renewed_on=today.isoformat(),
            previous_due_date=previous_due,
        )
        return _public(self.store.update_loan(loan))

    def return_to_service(self, payload, today):
        """Put a repaired tool back on the shelf.

        Clears the out-of-service note a damaged return left,
        records the repair on the asset state (when, what was
        done, what the fault was), and starts the head-of-queue
        hold clock today -- the queue waited out the repair, so
        its window starts when the tool can actually be borrowed.
        """
        if not isinstance(payload, dict):
            raise LoanError("bad_payload", "Request body must be a JSON object.")
        asset_id, asset = _require_asset(payload)
        note = payload.get("note")
        if note is not None and not (isinstance(note, str) and note.strip()):
            raise LoanError("bad_repair_note",
                            "note, when given, must say what was repaired.")
        state = self.store.get_asset_state(asset_id)
        if not state["out_of_service"]:
            raise LoanError("not_out_of_service",
                            f"{asset['name']} ({asset_id}) is not out "
                            "of service.",
                            status=409)
        if self._active_loan(state) is not None:
            raise LoanError("already_on_loan",
                            f"{asset['name']} ({asset_id}) is on loan "
                            "and cannot be returned to service.",
                            status=409)
        queue = _stamp_hold(state["queue"], today)
        repaired = {
            **state,
            "queue": queue,
            "out_of_service": None,
            "last_repair": {
                "repaired_on": today.isoformat(),
                "note": note.strip() if note else None,
                "previous_out_of_service": state["out_of_service"],
            },
        }
        try:
            self.store.save_asset_state(repaired)
        except StoreConflict:
            raise _concurrent(asset)
        return {
            "asset_id": asset_id,
            "name": asset["name"],
            "status": "reserved" if queue else "available",
            "out_of_service": None,
            "previous_out_of_service": state["out_of_service"],
            "repaired_on": today.isoformat(),
            "repair_note": note.strip() if note else None,
            "next_reservation_waiting": bool(queue),
            "reservation_queue_length": len(queue),
            "hold_expires_on": (queue[0].get("hold_expires_on")
                                if queue else None),
        }


_desk = None


def get_desk():
    """The process-wide desk the triggers share.

    Built once per process over ``get_store()`` -- Cosmos DB when
    configured, memory (with a warning) when no Cosmos settings
    exist at all, and a loud failure on partial configuration. A
    failed build is not cached.
    """
    global _desk
    if _desk is None:
        _desk = LoanDesk(get_store())
    return _desk


def reset_desk():
    """Drop the shared desk. For tests, so cases stay isolated."""
    global _desk
    _desk = None
