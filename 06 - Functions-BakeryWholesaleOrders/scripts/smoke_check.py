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
   or placeholder Cosmos settings, a half-configured notify
   channel, or the wrong time zone all fail here, in plain
   text, instead of in Azure. A settings file copied from the
   ``.example`` template and not filled in is *expected* to
   fail this check. Deployable-but-quiet choices (the bake
   sheet going to the log only) print as warnings and do not
   fail it.
3. Runs synthetic cafe orders through the whole case offline:
   last week's order -> 12:00 cutoff reminder (captured, never
   sent) -> today's orders -> a duplicate retry -> an amend
   before cutoff -> 15:00 bake sheet sent once, and not again
   on a timer re-run -> order lookup. The rules under test are
   the same functions the triggers call -- no Cosmos DB, no
   function host, no network, and nothing is stored anywhere
   real.

Exit code 0 means every check passed; 1 means at least one
failed, and the failing check is named. Stdlib only.
"""

import argparse
import json
import logging
import os
import sys
from datetime import date, datetime

CASE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, CASE_ROOT)

from shared.config import config_warnings, validate_config  # noqa: E402
from shared.notify import run_cutoff_reminders, send_bake_sheet  # noqa: E402
from shared.orders import SYDNEY, amend_order, build_bake_sheet  # noqa: E402
from shared.orders import validate_order  # noqa: E402
from shared.store import InMemoryStore  # noqa: E402

logging.basicConfig(level=logging.WARNING, format="%(message)s")

# Fixed clock: Wednesday 2026-12-23, ordering for Thursday
# 2026-12-24 delivery, with last Thursday (2026-12-17) as the
# reminder comparison. The dry run must not depend on the day
# it happens to be executed.
DELIVERY = date(2026, 12, 24)
LAST_WEEK_ORDER_TIME = datetime(2026, 12, 16, 10, 0, tzinfo=SYDNEY)
REMINDER_TIME = datetime(2026, 12, 23, 12, 0, tzinfo=SYDNEY)
ORDER_TIME = datetime(2026, 12, 23, 13, 0, tzinfo=SYDNEY)


class _CapturingSender:
    """A notification sender that records instead of sending.

    Same shape as the senders in shared/notify.py (a ``channel``
    name and ``send(message)``), so the notify functions cannot
    tell it apart -- and no webhook is ever called.
    """

    channel = "smoke-capture"

    def __init__(self):
        self.sent = []

    def send(self, message):
        self.sent.append(message)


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


def _payload(cafe, email, suburb, delivery, items, key):
    return {
        "cafe_name": cafe,
        "contact_email": email,
        "suburb": suburb,
        "delivery_date": delivery.isoformat(),
        "items": items,
        "idempotency_key": key,
    }


def _dry_run():
    """Reminder, orders, amend, bake sheet -- all offline."""
    store = InMemoryStore()
    sender = _CapturingSender()

    # Last Thursday, Corner Cup ordered. This Thursday it has
    # not -- yet -- so the 12:00 reminder must name it, once.
    last_week = validate_order(
        _payload("Corner Cup", "orders@cornercup.example",
                 "Newtown", date(2026, 12, 17),
                 [{"sku": "SD-800", "quantity": 10},
                  {"sku": "CR-060", "quantity": 12}],
                 "smoke-corner-cup-2026-12-17"),
        now=LAST_WEEK_ORDER_TIME)
    store.save_if_absent(last_week)

    summary = run_cutoff_reminders(store, sender, REMINDER_TIME)
    assert summary["skipped"] is None, summary
    assert [r["cafe_name"] for r in summary["reminded"]] == ["Corner Cup"], summary
    assert len(sender.sent) == 1, sender.sent
    # A timer re-run claims nothing new and sends nothing twice.
    rerun = run_cutoff_reminders(store, sender, REMINDER_TIME)
    assert all(not r["sent"] for r in rerun["reminded"]), rerun
    assert len(sender.sent) == 1, sender.sent

    # The reminder works: Corner Cup orders before the 14:00
    # cutoff, and a second cafe joins it.
    order = validate_order(
        _payload("Corner Cup", "orders@cornercup.example",
                 "Newtown", DELIVERY,
                 [{"sku": "SD-800", "quantity": 10},
                  {"sku": "CR-060", "quantity": 12}],
                 "smoke-corner-cup-2026-12-24"),
        now=ORDER_TIME)
    stored, created = store.save_if_absent(order)
    assert created, stored
    # Same key, same contents: a safe retry, not a second order.
    _, created_again = store.save_if_absent(order)
    assert not created_again

    other = validate_order(
        _payload("Harbour Espresso", "hello@harbour.example",
                 "Bondi", DELIVERY,
                 [{"sku": "WH-700", "quantity": 8},
                  {"sku": "MU-120", "quantity": 12}],
                 "smoke-harbour-2026-12-24"),
        now=ORDER_TIME)
    store.save_if_absent(other)

    # Before cutoff, Corner Cup grows the croissant count; the
    # version-checked update lands and reprices.
    amended, changed = amend_order(
        stored,
        {"items": [{"sku": "SD-800", "quantity": 10},
                   {"sku": "CR-060", "quantity": 18}]},
        now=ORDER_TIME)
    assert changed and amended["version"] == stored["version"] + 1, amended
    saved = store.update_order(amended, stored["version"])
    assert saved is not None and saved["total_cents"] > stored["total_cents"]

    # 15:00: the sheet aggregates the amended order, goes to
    # the bakers once, and a re-run sends nothing.
    sheet = build_bake_sheet(
        store.list_for_date(DELIVERY.isoformat()), DELIVERY)
    assert sheet["order_count"] == 2, sheet
    bake = {line["sku"]: line["quantity"] for line in sheet["bake_list"]}
    assert bake["CR-060"] == 18, bake
    result = send_bake_sheet(store, sender, sheet)
    assert result["sent"] is True, result
    assert len(sender.sent) == 2, sender.sent
    assert "Corner Cup" in sender.sent[-1]["text"]
    again = send_bake_sheet(store, sender, sheet)
    assert again["sent"] is False and len(sender.sent) == 2, again

    # The cafe can read its confirmation back by id + date;
    # the wrong date is a plain not-found.
    found = store.get_order(saved["id"], DELIVERY.isoformat())
    assert found is not None and found["version"] == saved["version"]
    assert store.get_order(saved["id"], "2026-12-25") is None

    return (
        "last week's cafe reminded once at 12:00 (re-run quiet), "
        "two orders priced and stored, duplicate retry safe, "
        "amend before cutoff repriced with a version bump, "
        "bake sheet sent once at 15:00 with the amended "
        "quantities (re-run quiet), lookup by id + date"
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
        "dry run: reminder -> orders -> amend -> bake sheet",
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
