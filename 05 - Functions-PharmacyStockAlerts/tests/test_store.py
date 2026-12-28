"""Tests for the store seam and the morning check.

The behaviour that matters most here is idempotency: the
timer can fire twice, or be re-run by hand, and the second
run must create no duplicate alerts. Everything else is the
seam day 2 will put Cosmos DB behind, so these tests are
written against the interface, not the dicts.
"""

from datetime import UTC, date, datetime, timedelta

from shared.stock import validate_stock_record
from shared.store import InMemoryStockStore, run_low_stock_check

NOW = datetime(2026, 12, 19, 7, 30, tzinfo=UTC)
CHECK_DATE = date(2026, 12, 19)


def _add(store, sku, quantity, reorder_point):
    record = validate_stock_record(
        {
            "sku": sku,
            "name": f"Item {sku}",
            "quantity_on_hand": quantity,
            "reorder_point": reorder_point,
        }
    )
    return store.upsert_stock(record, NOW)


def test_upsert_reports_created_then_updated():
    store = InMemoryStockStore()
    stored, created = _add(store, "PARA-500-24", 40, 10)
    assert created is True
    assert stored["status"] == "ok"

    stored, created = _add(store, "PARA-500-24", 6, 10)
    assert created is False
    assert stored["status"] == "low"
    assert store.get_stock("PARA-500-24")["quantity_on_hand"] == 6


def test_list_stock_is_sorted_by_sku():
    store = InMemoryStockStore()
    _add(store, "ZINC-50", 5, 2)
    _add(store, "PARA-500-24", 5, 2)
    assert [r["sku"] for r in store.list_stock()] == ["PARA-500-24", "ZINC-50"]


def test_morning_check_alerts_only_on_lines_needing_order():
    store = InMemoryStockStore()
    _add(store, "OKAY-1", 40, 10)
    _add(store, "LOW-1", 6, 10)
    _add(store, "OUT-1", 0, 10)

    summary = run_low_stock_check(store, CHECK_DATE, NOW)
    assert summary["lines_checked"] == 3
    assert summary["lines_needing_order"] == 2
    assert summary["alerts_created"] == 2
    assert summary["alerts_suppressed_duplicate"] == 0
    assert [a["sku"] for a in summary["alerts"]] == ["OUT-1", "LOW-1"]


def test_rerunning_the_same_day_check_creates_no_duplicates():
    store = InMemoryStockStore()
    _add(store, "LOW-1", 6, 10)

    first = run_low_stock_check(store, CHECK_DATE, NOW)
    second = run_low_stock_check(store, CHECK_DATE, NOW + timedelta(hours=1))

    assert first["alerts_created"] == 1
    assert second["alerts_created"] == 0
    assert second["alerts_suppressed_duplicate"] == 1
    assert len(store.list_alerts(CHECK_DATE)) == 1


def test_next_day_check_alerts_again_if_still_low():
    from shared.lifecycle import transition

    store = InMemoryStockStore()
    _add(store, "LOW-1", 6, 10)

    first = run_low_stock_check(store, CHECK_DATE, NOW)
    # While the Day 1 alert is still active, the next-day run suppresses
    # duplicates and escalates the open alert instead of double-alerting.
    while_active = run_low_stock_check(
        store, CHECK_DATE + timedelta(days=1), NOW + timedelta(days=1)
    )
    assert while_active["alerts_created"] == 0
    assert while_active["alerts_suppressed_active"] == 1
    assert while_active["alerts_escalated"] == 1
    assert len(store.list_alerts()) == 1

    # Once that alert is resolved, a line that is still low alerts again.
    resolved, changed = transition(
        store.get_alert(first["alerts"][0]["id"]),
        "resolve",
        "pharmacist",
        NOW + timedelta(days=1),
    )
    assert changed is True
    store.update_alert(resolved)

    tomorrow = run_low_stock_check(
        store, CHECK_DATE + timedelta(days=2), NOW + timedelta(days=2)
    )
    assert tomorrow["alerts_created"] == 1
    assert len(store.list_alerts()) == 2


def test_restocked_line_stops_alerting():
    store = InMemoryStockStore()
    _add(store, "LOW-1", 6, 10)
    run_low_stock_check(store, CHECK_DATE, NOW)

    _add(store, "LOW-1", 60, 10)  # delivery arrived
    summary = run_low_stock_check(
        store, CHECK_DATE + timedelta(days=1), NOW + timedelta(days=1)
    )
    assert summary["lines_needing_order"] == 0
    assert summary["alerts_created"] == 0


def test_check_on_an_empty_store_is_a_quiet_no_op():
    summary = run_low_stock_check(InMemoryStockStore(), CHECK_DATE, NOW)
    assert summary["lines_checked"] == 0
    assert summary["alerts_created"] == 0
