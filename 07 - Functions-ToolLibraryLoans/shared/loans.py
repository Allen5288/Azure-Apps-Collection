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
"""

import copy
import logging
import re
import uuid
from datetime import date, timedelta

from shared.catalogue import ASSETS, get_asset, loan_terms
from shared.store import InMemoryStore, StoreConflict, get_store

MAX_ACTIVE_LOANS = 3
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

    def availability(self, asset_id, today=None):
        asset = get_asset(asset_id)
        if asset is None:
            raise LoanError("unknown_asset",
                            f"No tool with id {asset_id!r} in the catalogue.",
                            status=404)
        asset_id = asset_id.strip().upper()
        state = self.store.get_asset_state(asset_id)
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
            "queue": [{**reservation, "queue_position": position}
                      for position, reservation in enumerate(remaining, 1)],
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
                cleared = {
                    **state,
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
