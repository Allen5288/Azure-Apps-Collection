"""Tests for the stock rules in shared/stock.py.

The rules are the product: what counts as a valid shelf
count, when a line is low, and how many the morning alert
suggests ordering. Each test pins one of those decisions.
"""

from datetime import date, datetime, timezone

import pytest

from shared.stock import (
    alert_id,
    build_alert,
    low_stock_alerts,
    stock_status,
    suggested_order_quantity,
    validate_stock_record,
)

NOW = datetime(2026, 12, 19, 7, 30, tzinfo=timezone.utc)
CHECK_DATE = date(2026, 12, 19)

VALID = {
    "sku": "PARA-500-24",
    "name": "Paracetamol 500mg 24 pack",
    "quantity_on_hand": 6,
    "reorder_point": 10,
    "reorder_quantity": 48,
    "supplier": "Example Wholesaler",
}


def test_valid_record_is_cleaned():
    cleaned = validate_stock_record({**VALID, "sku": " para-500-24 "})
    assert cleaned["sku"] == "PARA-500-24"
    assert cleaned["quantity_on_hand"] == 6


def test_unknown_fields_are_dropped_not_stored():
    cleaned = validate_stock_record({**VALID, "cost_price": 3.20})
    assert "cost_price" not in cleaned


def test_optional_fields_default_to_none():
    payload = {k: v for k, v in VALID.items() if k not in ("reorder_quantity", "supplier")}
    cleaned = validate_stock_record(payload)
    assert cleaned["reorder_quantity"] is None
    assert cleaned["supplier"] is None


@pytest.mark.parametrize(
    "payload,reason",
    [
        ("not a dict", "JSON object"),
        ({**VALID, "sku": "x"}, "sku"),
        ({**VALID, "sku": "PARA 500"}, "sku"),
        ({**VALID, "name": "  "}, "name"),
        ({**VALID, "quantity_on_hand": -1}, "quantity_on_hand"),
        ({**VALID, "quantity_on_hand": 6.5}, "quantity_on_hand"),
        ({**VALID, "quantity_on_hand": True}, "quantity_on_hand"),
        ({**VALID, "reorder_point": -2}, "reorder_point"),
        ({**VALID, "reorder_quantity": 0}, "reorder_quantity"),
        ({**VALID, "supplier": ""}, "supplier"),
    ],
)
def test_invalid_records_are_rejected_with_a_reason(payload, reason):
    with pytest.raises(ValueError, match=reason):
        validate_stock_record(payload)


def _record(quantity, reorder_point, reorder_quantity=None, sku="PARA-500-24"):
    return {
        "sku": sku,
        "name": "Paracetamol 500mg 24 pack",
        "quantity_on_hand": quantity,
        "reorder_point": reorder_point,
        "reorder_quantity": reorder_quantity,
        "supplier": None,
    }


@pytest.mark.parametrize(
    "quantity,reorder_point,expected",
    [
        (0, 10, "out_of_stock"),
        (0, 0, "out_of_stock"),
        (10, 10, "low"),  # at the reorder point is already low
        (6, 10, "low"),
        (11, 10, "ok"),
        (1, 0, "ok"),  # reorder point 0: only alert when gone
    ],
)
def test_stock_status(quantity, reorder_point, expected):
    assert stock_status(_record(quantity, reorder_point)) == expected


def test_suggested_quantity_prefers_the_staff_set_order_size():
    assert suggested_order_quantity(_record(6, 10, reorder_quantity=48)) == 48


def test_suggested_quantity_tops_up_to_twice_the_reorder_point():
    assert suggested_order_quantity(_record(6, 10)) == 14


def test_suggested_quantity_is_zero_when_ok():
    assert suggested_order_quantity(_record(40, 10)) == 0


def test_suggested_quantity_never_suggests_ordering_nothing():
    # Out of stock with a reorder point of 0 still orders 1.
    assert suggested_order_quantity(_record(0, 0)) == 1


def test_alert_id_carries_sku_and_check_date():
    assert alert_id("PARA-500-24", CHECK_DATE) == "alert-PARA-500-24-2026-12-19"


def test_build_alert_snapshots_the_numbers():
    alert = build_alert(_record(6, 10, reorder_quantity=48), CHECK_DATE, NOW)
    assert alert["id"] == "alert-PARA-500-24-2026-12-19"
    assert alert["status"] == "low"
    assert alert["quantity_on_hand"] == 6
    assert alert["suggested_order_quantity"] == 48
    assert alert["state"] == "open"
    assert alert["check_date"] == "2026-12-19"


def test_low_stock_alerts_worst_first_then_sku():
    records = [
        _record(40, 10, sku="OKAY-1"),        # ok: no alert
        _record(3, 10, sku="LOW-B"),          # low
        _record(0, 10, sku="OUT-Z"),          # out of stock
        _record(2, 10, sku="LOW-A"),          # low
    ]
    alerts = low_stock_alerts(records, CHECK_DATE, NOW)
    assert [a["sku"] for a in alerts] == ["OUT-Z", "LOW-A", "LOW-B"]
