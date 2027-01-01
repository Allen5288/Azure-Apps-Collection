"""Pre-deploy smoke check -- the whole case, end to end, offline.

Run this before publishing to Azure, and again after any
settings change:

    python scripts/smoke_check.py [--settings local.settings.json]

What it does, in order:

1. Loads the settings file (default ``local.settings.json`` in
   the case folder) -- real environment variables win over the
   file, so CI can inject secrets without writing them to disk.
2. Runs ``shared.config.validate_config`` -- deploy-readiness,
   stricter than the local fallbacks: emulator storage, missing
   or placeholder Cosmos settings, an unknown reminder sender,
   or the wrong time zone all fail here, in plain text, instead
   of in Azure. A settings file copied from the ``.example``
   template and not filled in is *expected* to fail this check.
   Deployable-but-quiet choices (reminders going to the log
   only, the only sender this case has) print as warnings and
   do not fail it.
3. Runs a synthetic loan week through the whole case offline:
   borrow -> idempotent retry -> reservation -> renewal refused
   while queued -> due-soon reminder sent once (re-run quiet)
   -> return on the due date with the hold stamped -> reserved-
   tool-back reminder to the head of the queue -> head borrows
   -> member lookup, plus a damaged return quarantined and
   repaired back into service. The rules under test are the
   same objects the triggers call -- no Cosmos DB, no function
   host, no network, and nothing is stored anywhere real.

Exit code 0 means every check passed; 1 means at least one
failed, and the failing check is named. Stdlib only.
"""

import argparse
import json
import logging
import os
import sys
from datetime import date

CASE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, CASE_ROOT)

from shared.config import config_warnings, validate_config
from shared.loans import LoanDesk, LoanError
from shared.reminders import run_reminders
from shared.store import InMemoryStore

logging.basicConfig(level=logging.WARNING, format="%(message)s")

# Fixed clock: Wednesday 2027-01-06, a power tool out for seven
# days, due Wednesday 2027-01-13. The dry run must not depend
# on the day it happens to be executed, and the dates are open
# days so the due-date and hold arithmetic is exercised as the
# desk would see it, not around a closed Monday.
BORROWED = date(2027, 1, 6)
DUE = date(2027, 1, 13)
HOLD_EXPIRES = date(2027, 1, 15)  # Wed, Thu, Fri -- three open days


class _CapturingSender:
    """A reminder sender that records instead of sending.

    Same shape as the send callable ``run_reminders`` expects
    (``send(to, subject, body)``), so the reminder rules cannot
    tell it apart -- and no email is ever sent.
    """

    def __init__(self):
        self.sent = []

    def __call__(self, to, subject, body):
        self.sent.append({"to": to, "subject": subject, "body": body})


def load_settings(path):
    """Load a local.settings.json file's Values into os.environ.

    Only fills in names that are not already set -- a real
    environment variable always wins over the file. Returns the
    names that were loaded.
    """
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    loaded = []
    for name, value in data.get("Values", {}).items():
        if name not in os.environ:
            os.environ[name] = str(value)
            loaded.append(name)
    return loaded


def check(name, func, results):
    """Run one check, record PASS/FAIL with a detail string."""
    try:
        detail = func()
    except Exception as exc:  # noqa: BLE001 -- a failed check is a result
        results.append((name, False, f"{type(exc).__name__}: {exc}"))
        return
    results.append((name, True, detail or ""))


def _dry_run():
    """Borrow, queue, remind, return, hold, borrow again -- offline."""
    desk = LoanDesk(InMemoryStore())
    sender = _CapturingSender()

    # Wednesday: M-100 borrows the drill for seven days. The
    # same request retried with the same idempotency key is the
    # same loan, not a second one and not an error.
    payload = {
        "member_id": "M-100",
        "asset_id": "DRILL-01",
        "contact_email": "m100@example.org",
        "idempotency_key": "smoke-drill-2027-01-06",
    }
    loan, created = desk.borrow(payload, BORROWED)
    assert created and loan["due_date"] == DUE.isoformat(), loan
    retry, created_again = desk.borrow(payload, BORROWED)
    assert not created_again and retry["id"] == loan["id"], retry

    # M-200 queues for it, so M-100 cannot renew past them:
    # their wait was priced on the current due date.
    reservation = desk.reserve(
        {"member_id": "M-200", "asset_id": "DRILL-01",
         "contact_email": "m200@example.org"},
        BORROWED)
    assert reservation["queue_position"] == 1, reservation
    view = desk.availability("DRILL-01", BORROWED)
    assert view["status"] == "on_loan", view
    assert view["due_date"] == DUE.isoformat(), view
    assert view["reservation_queue_length"] == 1, view
    assert "M-100" not in json.dumps(view), view  # never who holds it
    try:
        desk.renew({"member_id": "M-100", "asset_id": "DRILL-01"},
                   date(2027, 1, 10))
    except LoanError as exc:
        assert exc.code == "renewal_blocked_by_queue", exc.code
    else:  # pragma: no cover - the assert below is the failure
        raise AssertionError("renewal while queued was not refused")

    # Tuesday 09:00 timer, the day before the due date: one
    # due-soon reminder to M-100, and a re-run sends nothing.
    summary = run_reminders(desk, date(2027, 1, 12), send=sender)
    assert summary["sent"] == 1 and summary["failed"] == 0, summary
    assert sender.sent[0]["to"] == "m100@example.org", sender.sent
    rerun = run_reminders(desk, date(2027, 1, 12), send=sender)
    assert rerun["sent"] == 0 and rerun["already_claimed"] == 1, rerun
    assert len(sender.sent) == 1, sender.sent

    # Returned on the due date, undamaged: no late fee, and the
    # head of the queue is on hold for three open days.
    returned = desk.return_tool({"asset_id": "DRILL-01"}, DUE)
    assert returned["late_fee_cents"] == 0, returned
    assert returned["next_reservation_waiting"] is True, returned
    assert returned["hold_expires_on"] == HOLD_EXPIRES.isoformat(), returned
    view = desk.availability("DRILL-01", DUE)
    assert view["status"] == "reserved", view
    assert view["hold_expires_on"] == HOLD_EXPIRES.isoformat(), view

    # Thursday 09:00: M-200 is told the drill is back and how
    # long it is held for. Once only, however often the timer
    # re-runs.
    summary = run_reminders(desk, date(2027, 1, 14), send=sender)
    assert summary["sent"] == 1 and summary["failed"] == 0, summary
    assert sender.sent[-1]["to"] == "m200@example.org", sender.sent
    assert "15 January 2027" in sender.sent[-1]["body"], sender.sent[-1]
    rerun = run_reminders(desk, date(2027, 1, 14), send=sender)
    assert rerun["sent"] == 0 and len(sender.sent) == 2, rerun

    # The head of the queue borrows it, consuming the
    # reservation; the desk views agree afterwards.
    loan2, created2 = desk.borrow(
        {"member_id": "M-200", "asset_id": "DRILL-01",
         "contact_email": "m200@example.org",
         "idempotency_key": "smoke-drill-2027-01-14"},
        date(2027, 1, 14))
    assert created2 and loan2["due_date"] == "2027-01-21", loan2
    first = desk.member_loans("M-100", date(2027, 1, 14))
    assert first["active_loan_count"] == 0, first
    assert len(first["returned_loans"]) == 1, first
    second = desk.member_loans("M-200", date(2027, 1, 14))
    assert second["active_loan_count"] == 1, second
    assert second["blocked_by_overdue"] is False, second

    # A damaged tool is quarantined, not lent again, until a
    # repair return puts it back on the shelf.
    desk.borrow(
        {"member_id": "M-300", "asset_id": "SANDER-01",
         "contact_email": "m300@example.org",
         "idempotency_key": "smoke-sander-2027-01-06"},
        BORROWED)
    desk.return_tool(
        {"asset_id": "SANDER-01", "condition": "damaged",
         "note": "Smoke check: sanding pad torn."},
        date(2027, 1, 8))
    assert desk.availability("SANDER-01", date(2027, 1, 8))["status"] \
        == "out_of_service"
    repaired = desk.return_to_service(
        {"asset_id": "SANDER-01", "note": "New sanding pad fitted."},
        date(2027, 1, 9))
    assert repaired["status"] == "available", repaired
    assert repaired["previous_out_of_service"] == \
        "Smoke check: sanding pad torn.", repaired

    return (
        "drill borrowed Wed for seven days (retry safe), queued "
        "member blocks renewal, due-soon reminder sent once "
        "(re-run quiet), return on due date stamps a three-"
        "open-day hold, reserved-tool-back reminder names the "
        "deadline, head of queue borrows, member lookups agree, "
        "damaged sander quarantined then repaired back"
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--settings",
        default=os.path.join(CASE_ROOT, "local.settings.json"),
        help="settings file to load (default: local.settings.json)",
    )
    args = parser.parse_args(argv)

    results = []
    loaded = load_settings(args.settings)
    check(
        "settings file",
        lambda: (
            f"loaded {len(loaded)} value(s) from {args.settings}"
            if loaded
            else "no new values loaded -- environment "
            "already set (or no settings file)"
        ),
        results,
    )
    check(
        "configuration deploy-ready",
        lambda: validate_config() or "all required settings present and real",
        results,
    )
    check(
        "dry run: borrow -> queue -> remind -> return -> hold",
        _dry_run,
        results,
    )

    failed = [r for r in results if not r[1]]
    for name, passed, detail in results:
        print(f"{'PASS' if passed else 'FAIL'}  {name}"
              + (f" -- {detail}" if detail else ""))
    for warning in config_warnings():
        print(f"WARN  {warning}")
    if failed:
        print(f"\n{len(failed)} check(s) failed "
              "-- fix the settings and re-run.")
        return 1
    print("\nAll checks passed -- safe to publish (see DEPLOY.md).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
