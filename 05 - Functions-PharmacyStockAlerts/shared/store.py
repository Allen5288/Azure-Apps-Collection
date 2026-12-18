"""Storage seam for stock records and alert records.

Day 1 keeps both in process memory behind a small interface:
``upsert_stock`` / ``list_stock`` for the shelf counts, and
``save_alert`` / ``list_alerts`` for the morning check. The
triggers only ever talk to this interface, so day 2 can put
Cosmos DB behind the same methods (partitioned by ``/sku``)
without touching the triggers or the rules.

The in-memory store is honest about what it is: records
vanish on restart, and two function instances would each see
only their own copy. That is fine for local runs and tests,
and it is exactly why the Cosmos swap is day 2, not an
afterthought.

Idempotency lives in ``save_alert``: it returns True only
when the alert id was new. The timer can fire twice, or be
re-run by hand after a fix, and the second run creates no
duplicate alerts -- it reports them as suppressed instead.
"""

import logging
from datetime import date, datetime

from shared.stock import low_stock_alerts, stock_status


class InMemoryStockStore:
    """Dict-backed store: stock by SKU, alerts by alert id."""

    def __init__(self):
        self._stock = {}
        self._alerts = {}

    def upsert_stock(self, record: dict, now: datetime) -> tuple:
        """Insert or replace one line. Returns (stored, created).

        A fresh count replaces the old one wholesale -- the
        shelf count is the truth, not a delta to reconcile --
        and the stored copy carries the derived status and
        the count time, so a reader never recomputes them
        differently.
        """
        created = record["sku"] not in self._stock
        stored = {
            **record,
            "status": stock_status(record),
            "updated_at": now.isoformat(),
        }
        self._stock[record["sku"]] = stored
        return dict(stored), created

    def get_stock(self, sku: str):
        record = self._stock.get(sku)
        return dict(record) if record else None

    def list_stock(self) -> list:
        return [dict(self._stock[sku]) for sku in sorted(self._stock)]

    def save_alert(self, alert: dict) -> bool:
        """Store an alert unless its id already exists.

        Returns True when the alert is new. This single check
        is what makes the daily check safe to re-run.
        """
        if alert["id"] in self._alerts:
            return False
        self._alerts[alert["id"]] = dict(alert)
        return True

    def list_alerts(self, check_date: date = None) -> list:
        alerts = [dict(a) for a in self._alerts.values()]
        if check_date is not None:
            alerts = [a for a in alerts if a["check_date"] == check_date.isoformat()]
        alerts.sort(key=lambda a: (a["check_date"], a["sku"]))
        return alerts


_store = None


def get_store() -> InMemoryStockStore:
    """The process-wide store the triggers share.

    One instance per process, created on first use, with a
    loud warning: if this log line ever appears in Azure, the
    Cosmos settings are missing and counts are being held in
    memory. (Day 2 makes that a hard failure at startup
    instead of a warning.)
    """
    global _store
    if _store is None:
        logging.warning(
            "Using the in-memory stock store: records vanish on "
            "restart and are not shared between instances. "
            "Local runs and tests only."
        )
        _store = InMemoryStockStore()
    return _store


def reset_store() -> None:
    """Drop the shared store. For tests, so cases stay isolated."""
    global _store
    _store = None


def run_low_stock_check(store, check_date: date, now: datetime) -> dict:
    """One morning check: alert on every line that needs ordering.

    Returns a summary the timer logs and a later endpoint can
    show: how many lines were checked, how many needed
    ordering, and -- the idempotency proof -- how many alerts
    were newly created versus suppressed as same-day
    duplicates.
    """
    records = store.list_stock()
    alerts = low_stock_alerts(records, check_date, now)
    created = []
    suppressed = 0
    for alert in alerts:
        if store.save_alert(alert):
            created.append(alert)
        else:
            suppressed += 1
    return {
        "check_date": check_date.isoformat(),
        "lines_checked": len(records),
        "lines_needing_order": len(alerts),
        "alerts_created": len(created),
        "alerts_suppressed_duplicate": suppressed,
        "alerts": created,
    }
