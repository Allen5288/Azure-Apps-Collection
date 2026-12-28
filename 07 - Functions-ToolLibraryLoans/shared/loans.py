"""Loan desk rules for the tool library, with an in-memory desk.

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

Persistence arrives on day 2 behind this same shape; today the desk is
in-memory, which is fine for local runs and tests and is stated as a
limit in the README rather than hidden.
"""

import re
import uuid
from datetime import date, timedelta

from shared.catalogue import ASSETS, get_asset, loan_terms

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


class LoanDesk:
    """In-memory loan desk. One instance per process (day 1)."""

    def __init__(self):
        self.loans = {}          # loan_id -> loan dict
        self.reservations = {}   # asset_id -> [reservation dict, FIFO]
        self.out_of_service = {}  # asset_id -> reason
        self._by_idempotency_key = {}

    # -- queries -----------------------------------------------------

    def active_loan_for(self, asset_id):
        for loan in self.loans.values():
            if loan["asset_id"] == asset_id and loan["status"] == "active":
                return loan
        return None

    def active_loans_of(self, member_id):
        return [loan for loan in self.loans.values()
                if loan["member_id"] == member_id
                and loan["status"] == "active"]

    def availability(self, asset_id, today=None):
        asset = get_asset(asset_id)
        if asset is None:
            raise LoanError("unknown_asset",
                            f"No tool with id {asset_id!r} in the catalogue.",
                            status=404)
        asset_id = asset_id.strip().upper()
        queue = self.reservations.get(asset_id, [])
        loan = self.active_loan_for(asset_id)
        if asset_id in self.out_of_service:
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

    def overdue_loans(self, today):
        overdue = []
        for loan in self.loans.values():
            if loan["status"] != "active":
                continue
            due = date.fromisoformat(loan["due_date"])
            if due < today:
                asset = ASSETS[loan["asset_id"]]
                late_days, fee = late_fee_cents(asset, due, today)
                overdue.append({**loan, "late_days": late_days,
                                "late_fee_cents_so_far": fee})
        return sorted(overdue, key=lambda loan: loan["due_date"])

    # -- commands ----------------------------------------------------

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
            seen = self._by_idempotency_key.get(key.strip())
            if seen is not None:
                if (seen["member_id"], seen["asset_id"]) != (member_id, asset_id):
                    raise LoanError(
                        "idempotency_conflict",
                        "This idempotency_key was already used for a "
                        "different loan; use a new key for a new loan.",
                        status=409)
                return seen, False

        if asset_id in self.out_of_service:
            raise LoanError("out_of_service",
                            f"{asset['name']} ({asset_id}) is out of service: "
                            f"{self.out_of_service[asset_id]}",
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
        if self.active_loan_for(asset_id) is not None:
            raise LoanError(
                "already_on_loan",
                f"{asset['name']} ({asset_id}) is already on loan; "
                "reserve it to join the queue.",
                status=409,
                due_date=self.active_loan_for(asset_id)["due_date"])
        queue = self.reservations.get(asset_id, [])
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
        self.loans[loan["id"]] = loan
        if queue and queue[0]["member_id"] == member_id:
            queue.pop(0)  # head of queue borrowed: reservation consumed
        if key is not None:
            self._by_idempotency_key[key.strip()] = loan
        return loan, True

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
        loan = self.active_loan_for(asset_id)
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
        if condition == "damaged":
            self.out_of_service[asset_id] = note.strip()
        queue = self.reservations.get(asset_id, [])
        return {
            **loan,
            # Who is next is the desk's business; the returning member
            # only needs to know the tool is spoken for.
            "next_reservation_waiting": bool(queue)
            and asset_id not in self.out_of_service,
        }

    def reserve(self, payload, today):
        if not isinstance(payload, dict):
            raise LoanError("bad_payload", "Request body must be a JSON object.")
        member_id, email = _require_member(payload)
        asset_id, asset = _require_asset(payload)
        if asset_id in self.out_of_service:
            raise LoanError("out_of_service",
                            f"{asset['name']} ({asset_id}) is out of service: "
                            f"{self.out_of_service[asset_id]}",
                            status=409)
        loan = self.active_loan_for(asset_id)
        queue = self.reservations.setdefault(asset_id, [])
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
            "asset_id": asset_id,
            "member_id": member_id,
            "contact_email": email,
            "reserved_on": today.isoformat(),
            "queue_position": len(queue) + 1,
        }
        queue.append(reservation)
        return reservation


# One desk per process. Day 2 swaps the storage behind this object for
# Cosmos DB; the function wrappers only ever call these methods.
DESK = LoanDesk()
