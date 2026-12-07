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
   here, in plain text, instead of at 17:00 when the first
   reminder is due.
3. Runs a synthetic booking through the whole case with the
   log sender: confirm a slot for tomorrow, check it is due,
   build the reminder text, "send" it, mark it sent, and
   render the no-show report for the last seven days. The
   rules under test are the same pure functions the triggers
   call — no Cosmos DB, no function host, no network.

The dry run always uses the ``log`` sender, even when the
settings say ``acs``: this script never sends a real text.
Exit code 0 means every check passed; 1 means at least one
failed, and the failing check is named. Stdlib only — no Azure
imports, so it runs anywhere Python runs.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import datetime, timedelta

CASE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, CASE_ROOT)

from shared.config import validate_config  # noqa: E402
from shared.confirm import confirm_booking, is_double_booked  # noqa: E402
from shared.reminders import SYDNEY, appointments_due, build_message  # noqa: E402
from shared.report import renderReport  # noqa: E402
from shared.sender import send_reminder  # noqa: E402

logging.basicConfig(level=logging.WARNING, format="%(message)s")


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


def _synthetic_booking(tomorrow):
    """A booking for tomorrow, as the AI Apps case stores it."""
    return {
        "id": "SMOKE-1",
        "booking_id": "SMOKE-1",
        "name": "Alex Chen",
        "phone": "+61412345678",
        "condition_id": "PH-001",
        "condition": "Lower back pain",
        "practitioner": "Emma Walsh",
        "session_type": "initial",
        "duration_min": 60,
        "price_aud": 120,
        "appointment_at": "",
        "appointment_date": "",
        "reminder_sent": False,
        "reminded_at": "",
    }


def _dry_run() -> str:
    """Confirm → due → message → send (log) → report, offline."""
    tomorrow = datetime.now(SYDNEY).date() + timedelta(days=1)
    slot = f"{tomorrow.isoformat()}T10:30:00+11:00"
    booking = _synthetic_booking(tomorrow)

    confirmed = confirm_booking(
        booking, slot, "Emma Walsh", datetime.now(SYDNEY)
    )
    assert confirmed["appointment_date"] == tomorrow.isoformat(), (
        f"confirmed date {confirmed['appointment_date']} != {tomorrow}"
    )
    assert not is_double_booked([], "Emma Walsh", slot, 60)
    booking.update(confirmed)

    due = appointments_due([booking], tomorrow)
    assert len(due) == 1, f"expected 1 due booking, got {len(due)}"
    message = build_message(due[0], "")
    assert "Alex Chen" in message and "10:30am" in message, (
        f"reminder text is missing booking facts: {message!r}"
    )

    # The dry run always logs, never texts — even when the
    # settings say acs. A smoke check must not send a real SMS.
    os.environ["REMINDER_SENDER"] = "log"
    send_reminder(due[0].phone, message)
    booking["reminder_sent"] = True

    start = tomorrow - timedelta(days=7)
    report = renderReport([booking], start, tomorrow)
    assert "Alex Chen" in report.csv, "report CSV is missing the booking"
    return (
        f"confirmed {slot}, reminder text built, logged (not sent), "
        f"report covers {start} to {tomorrow}"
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
    check("configuration valid", lambda: validate_config() or "all required settings present", results)
    check("dry run: confirm → remind → report", _dry_run, results)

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
