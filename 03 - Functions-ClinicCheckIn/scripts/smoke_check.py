"""Pre-deploy smoke check — the whole case, end to end, offline.

Run this before publishing to Azure, and again after any
settings change:

    python scripts/smoke_check.py [--settings local.settings.json]

What it does, in order:

1. Loads the settings file (default ``local.settings.json`` in
   the case folder) into the environment — real environment
   variables win over the file, so CI can inject secrets
   without writing them to disk.
2. Runs ``shared.config.validate_config`` — a bad deploy fails
   here, in plain text, instead of at the front desk when the
   first patient of the day is standing there.
3. Runs synthetic bookings through the whole case: a confirmed
   booking is checked in and read back on the day sheet, then
   a second booking is cancelled, the freed slot is offered to
   the first patient on the waitlist, and the claim re-books
   it to them. The rules under test are the same pure
   functions the triggers call — no Cosmos DB, no function
   host, no network, and this case sends no SMS, so there is
   nothing here that can text a real patient.

Exit code 0 means every check passed; 1 means at least one
failed, and the failing check is named. Stdlib only — no Azure
imports, so it runs anywhere Python runs.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime, time, timedelta

CASE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, CASE_ROOT)

from shared.cancel import cancel_booking, parse_reason  # noqa: E402
from shared.checkin import SYDNEY, check_in  # noqa: E402
from shared.config import validate_config  # noqa: E402
from shared.daysheet import day_sheet  # noqa: E402
from shared.waitlist import (  # noqa: E402
    CANCELLED_FIELDS,
    claim,
    new_entry,
    offer_fields,
    parse_join,
    select_offer,
)


def load_settings(path: str) -> list[str]:
    """Load a local.settings.json file's Values into os.environ.

    Only fills in names that are not already set — a real
    environment variable (CI, a shell export) always wins over
    the file. Returns the names that were loaded.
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


def check(name: str, func, results: list[tuple[str, bool, str]]) -> None:
    """Run one check, record PASS/FAIL with a detail string."""
    try:
        detail = func()
    except Exception as exc:  # noqa: BLE001 — a failed check is a result
        results.append((name, False, f"{type(exc).__name__}: {exc}"))
        return
    results.append((name, True, detail or ""))


def _synthetic_booking(booking_id: str, day: date, slot: time) -> dict:
    """A confirmed booking for ``day``, as the reminders case
    stores it — the document this case writes onto."""
    start = datetime.combine(day, slot, tzinfo=SYDNEY)
    return {
        "id": booking_id,
        "booking_id": booking_id,
        "name": "Alex Chen",
        "phone": "+61412345678",
        "condition_id": "PH-001",
        "condition": "Lower back pain",
        "practitioner": "Emma Walsh",
        "session_type": "initial",
        "duration_min": 60,
        "price_aud": 120,
        "appointment_at": start.isoformat(),
        "appointment_date": day.isoformat(),
        "reminder_sent": True,
        "reminded_at": "",
        "attended": False,
        "checked_in_at": "",
    }


def _dry_run() -> str:
    """Check-in → day sheet, then cancel → offer → claim, offline.

    Everything is anchored to tomorrow in Sydney, so the run
    behaves the same whatever hour it is started at: the
    check-in lands ten minutes before a 10:30 slot (early),
    and the cancellation frees a 14:00 slot the same day.
    """
    day = datetime.now(SYDNEY).date() + timedelta(days=1)

    # Leg 1: the patient arrives, the desk checks them in, and
    # the day sheet reads the attendance back.
    booking = _synthetic_booking("SMOKE-1", day, time(10, 30))
    arrived = datetime.combine(day, time(10, 20), tzinfo=SYDNEY)
    booking.update(check_in(booking, arrived))
    assert booking["attended"] is True, "check-in did not mark attended"
    assert booking["check_in_status"] == "early", (
        f"10:20 for a 10:30 slot should be early, "
        f"got {booking['check_in_status']!r}"
    )
    sheet = day_sheet([booking], day, arrived)
    assert sheet["summary"]["checked_in"] == 1, (
        f"day sheet should show one checked in, got {sheet['summary']}"
    )
    assert sheet["bookings"][0]["status"] == "checked-in", (
        f"day sheet row should be checked-in, got {sheet['bookings'][0]}"
    )

    # Leg 2: a second patient cancels, the freed slot is
    # offered to the first patient in line, and the claim
    # re-books it to them.
    freed = _synthetic_booking("SMOKE-2", day, time(14, 0))
    joined_at = datetime.combine(day, time(7, 30), tzinfo=SYDNEY)
    entry = new_entry(
        parse_join(
            {
                "name": "Sam Lee",
                "phone": "+61498765432",
                "practitioner": "Emma Walsh",
                "date": day.isoformat(),
                "session_type": "initial",
            },
            joined_at,
        ),
        joined_at,
    )
    cancelled_at = datetime.combine(day, time(8, 0), tzinfo=SYDNEY)
    freed.update(
        cancel_booking(freed, parse_reason("patient unwell"), cancelled_at)
    )
    assert freed["status"] == "cancelled", "cancellation did not stick"

    offered = select_offer(freed, [entry])
    assert offered is not None and offered["id"] == entry["id"], (
        "the freed slot was not offered to the first patient in line"
    )
    entry.update(offer_fields(freed["booking_id"], cancelled_at))

    claimed_at = datetime.combine(day, time(8, 30), tzinfo=SYDNEY)
    entry_fields, booking_fields = claim(entry, freed, claimed_at)
    entry.update(entry_fields)
    freed.update(booking_fields)
    for field in CANCELLED_FIELDS:
        freed.pop(field, None)
    assert entry["status"] == "claimed", "waitlist entry was not claimed"
    assert freed["name"] == "Sam Lee" and "status" not in freed, (
        f"freed slot was not re-booked to the waitlisted patient: {freed}"
    )

    return (
        f"{day.isoformat()}: SMOKE-1 checked in early and on the "
        f"day sheet; SMOKE-2 cancelled, offered to Sam Lee, and "
        f"claimed — no Azure touched"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--settings",
        default=os.path.join(CASE_ROOT, "local.settings.json"),
        help="settings file to load (default: local.settings.json)",
    )
    args = parser.parse_args(argv)

    results: list[tuple[str, bool, str]] = []
    loaded = load_settings(args.settings)
    check(
        "settings file",
        lambda: (
            f"loaded {len(loaded)} value(s) from {args.settings}"
            if loaded
            else f"no settings file at {args.settings} — using environment only"
        ),
        results,
    )
    check(
        "configuration valid",
        lambda: validate_config() or "all required settings present",
        results,
    )
    check(
        "dry run: check-in → day sheet, cancel → offer → claim",
        _dry_run,
        results,
    )

    failed = [r for r in results if not r[1]]
    for name, passed, detail in results:
        print(f"{'PASS' if passed else 'FAIL'}  {name}" + (f" — {detail}" if detail else ""))
    if failed:
        print(f"\n{len(failed)} check(s) failed — fix the settings and re-run.")
        return 1
    print("\nAll checks passed — safe to publish (see DEPLOY.md).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
