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
   fail this check. Deployable-but-quiet choices (staff
   notification going to the log only) print as warnings and
   do not fail it.
3. Runs synthetic shelf counts through the whole case offline:
   validate -> in-memory store -> morning check -> order list
   -> staff notification (captured by a fake sender, never
   sent) -> acknowledge/ordered lifecycle -> next-day check
   suppressing the ordered line -> restock auto-resolving it.
   The rules under test are the same functions the triggers
   call -- no Cosmos DB, no function host, no network, and
   nothing is stored anywhere real.

Exit code 0 means every check passed; 1 means at least one
failed, and the failing check is named. Stdlib only.
"""

import argparse
import json
import logging
import os
import sys
from datetime import date, datetime, timezone

CASE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, CASE_ROOT)

from shared.config import config_warnings, validate_config  # noqa: E402
from shared.lifecycle import alert_action_response  # noqa: E402
from shared.notify import notify_after_check  # noqa: E402
from shared.orderlist import build_order_list  # noqa: E402
from shared.stock import validate_stock_record  # noqa: E402
from shared.store import InMemoryStockStore, run_low_stock_check  # noqa: E402

logging.basicConfig(level=logging.WARNING, format="%(message)s")

# Fixed clock: Wednesday 2026-12-23 07:30 Sydney is
# 2026-12-22 20:30 UTC. The dry run must not depend on the day
# it happens to be executed.
CHECK_DATE = date(2026, 12, 23)
NOW = datetime(2026, 12, 22, 20, 30, tzinfo=timezone.utc)


class _CapturingSender:
    """A notification sender that records instead of sending.

    Same shape as the senders in shared/notify.py (a ``channel``
    name and ``send(notification)``), so notify_after_check
    cannot tell it apart -- and no webhook is ever called.
    """

    channel = "smoke-capture"

    def __init__(self):
        self.sent = []

    def send(self, notification):
        self.sent.append(notification)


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


def _record(store, payload):
    """RecordStock, minus HTTP: validate, then upsert."""
    return store.upsert_stock(validate_stock_record(payload), NOW)


def _dry_run():
    """Low + out-of-stock + healthy lines, the morning check,
    the order list, one captured notification, the lifecycle,
    and the next morning -- all offline, fixed clock."""
    store = InMemoryStockStore()
    _record(store, {
        "sku": "PARA-500-24", "name": "Paracetamol 500mg 24 pack",
        "quantity_on_hand": 6, "reorder_point": 10,
        "reorder_quantity": 48, "supplier": "Example Wholesaler",
    })
    _record(store, {
        "sku": "IBU-200-48", "name": "Ibuprofen 200mg 48 pack",
        "quantity_on_hand": 0, "reorder_point": 8,
        "supplier": "Example Wholesaler",
    })
    healthy, _ = _record(store, {
        "sku": "VITD-1000-60", "name": "Vitamin D 1000IU 60 pack",
        "quantity_on_hand": 40, "reorder_point": 10,
        "supplier": "Example Wholesaler",
    })
    assert healthy["status"] == "ok", healthy

    summary = run_low_stock_check(store, CHECK_DATE, NOW)
    assert summary["lines_checked"] == 3, summary
    assert summary["alerts_created"] == 2, summary

    # A duplicate timer firing creates nothing and sends nothing.
    rerun = run_low_stock_check(store, CHECK_DATE, NOW)
    assert rerun["alerts_created"] == 0, rerun
    assert rerun["alerts_suppressed_duplicate"] == 2, rerun

    order_list = build_order_list(store.list_alerts(CHECK_DATE), CHECK_DATE)
    assert order_list["totals"]["lines"] == 2, order_list
    assert order_list["totals"]["out_of_stock"] == 1, order_list
    # Worst first: the empty shelf leads the list.
    assert order_list["items"][0]["sku"] == "IBU-200-48", order_list

    sender = _CapturingSender()
    result = notify_after_check(store, summary, CHECK_DATE, sender)
    assert result["sent"] is True, result
    assert len(sender.sent) == 1, sender.sent
    assert "IBU-200-48" in sender.sent[0]["text"], sender.sent[0]

    # Staff act on the low line: acknowledge, then ordered.
    alert_id = f"alert-PARA-500-24-{CHECK_DATE.isoformat()}"
    status, body = alert_action_response(
        store, {"alert_id": alert_id, "action": "acknowledge",
                "actor": "Smoke Check"}, NOW)
    assert status == 200 and body["alert"]["state"] == "acknowledged", body
    status, body = alert_action_response(
        store, {"alert_id": alert_id, "action": "ordered",
                "actor": "Smoke Check",
                "expected_delivery_date": "2026-12-24"}, NOW)
    assert status == 200 and body["alert"]["state"] == "ordered", body

    # Next morning the ordered line must not ask to be ordered
    # again; the untouched out-of-stock line escalates once.
    next_day = date(2026, 12, 24)
    tomorrow = run_low_stock_check(
        store, next_day,
        datetime(2026, 12, 23, 20, 30, tzinfo=timezone.utc))
    assert tomorrow["alerts_suppressed_active"] >= 1, tomorrow
    assert all(a["sku"] != "PARA-500-24" for a in tomorrow["alerts"]), tomorrow

    # The delivery lands: a count above the reorder point, and
    # the following check auto-resolves the ordered alert.
    _record(store, {
        "sku": "PARA-500-24", "name": "Paracetamol 500mg 24 pack",
        "quantity_on_hand": 54, "reorder_point": 10,
        "reorder_quantity": 48, "supplier": "Example Wholesaler",
    })
    after = run_low_stock_check(
        store, date(2026, 12, 28),
        datetime(2026, 12, 27, 20, 30, tzinfo=timezone.utc))
    assert after["alerts_auto_resolved"] >= 1, after
    assert store.get_alert(alert_id)["state"] == "resolved"

    return (
        "2 alerts from 3 lines (healthy line quiet), duplicate "
        "check suppressed, order list worst-first with totals, "
        "one notification captured (none sent), acknowledge -> "
        "ordered, ordered line suppressed next morning, restock "
        "auto-resolved"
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
            else f"no settings file at {args.settings} "
            "-- using environment only"
        ),
        results,
    )
    check(
        "configuration deploy-ready",
        lambda: validate_config() or "all required settings present and real",
        results,
    )
    check(
        "dry run: count -> check -> order list -> notify -> lifecycle",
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
