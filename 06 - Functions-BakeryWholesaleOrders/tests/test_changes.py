"""Day-4 rules: order changes, cancellation, late orders.

Fixed clocks, same reference week as test_orders.py: Thu
2026-12-24, Fri 25, Sat 26, Sun 27, Mon 28, Tue 29 December.
The point under test is that changes obey the same 14:00
cutoff walk as new orders -- including Monday's order closing
on Saturday -- and that a late cafe can opt in to the earliest
delivery still open instead of losing the order.
"""

from datetime import date, datetime

import pytest

from shared.orders import (
    SYDNEY,
    OrderError,
    amend_order,
    build_bake_sheet,
    cancel_order,
    validate_order,
)

THU_10AM = datetime(2026, 12, 24, 10, 0, tzinfo=SYDNEY)
THU_11AM = datetime(2026, 12, 24, 11, 0, tzinfo=SYDNEY)
THU_2PM = datetime(2026, 12, 24, 14, 0, tzinfo=SYDNEY)


def payload(**overrides):
    base = {
        "cafe_name": "Corner Cup",
        "contact_email": "orders@cornercup.example",
        "suburb": "Newtown",
        "delivery_date": "2026-12-25",
        "items": [{"sku": "SD-800", "quantity": 10},
                  {"sku": "CR-060", "quantity": 12}],
        "idempotency_key": "corner-cup-2026-12-25",
    }
    base.update(overrides)
    return base


def friday_order():
    return validate_order(payload(), now=THU_10AM)


def monday_order():
    sat_10am = datetime(2026, 12, 26, 10, 0, tzinfo=SYDNEY)
    return validate_order(payload(delivery_date="2026-12-28"), now=sat_10am)


# --- amending before cutoff -----------------------------------------

def test_amend_items_reprices_from_scratch():
    order = friday_order()
    assert order["total_cents"] == 13080  # 11880 + $12 delivery
    # Growing past $120 drops the delivery fee...
    bigger, changed = amend_order(
        order, {"items": [{"sku": "SD-800", "quantity": 16}]}, now=THU_11AM)
    assert changed is True
    assert bigger["subtotal_cents"] == 12480
    assert bigger["delivery_fee_cents"] == 0
    assert bigger["version"] == 2
    assert bigger["history"][0]["action"] == "amended"
    assert bigger["history"][0]["previous_total_cents"] == 13080
    # ...and shrinking brings it back.
    smaller, _ = amend_order(
        bigger, {"items": [{"sku": "SD-800", "quantity": 6}]}, now=THU_11AM)
    assert smaller["subtotal_cents"] == 4680
    assert smaller["delivery_fee_cents"] == 1200
    assert smaller["total_cents"] == 5880
    assert smaller["gst_cents"] == 535  # 5880 / 11, half-up
    assert smaller["version"] == 3
    assert len(smaller["history"]) == 2
    # The fingerprint follows the contents, so a retry of the
    # original submission now conflicts instead of silently
    # restoring the old order.
    assert smaller["fingerprint"] != order["fingerprint"]


def test_amend_suburb_moves_the_delivery_run():
    updated, changed = amend_order(
        friday_order(), {"suburb": "bondi", "notes": "Side gate"},
        now=THU_11AM)
    assert changed is True
    assert updated["suburb"] == "Bondi"
    assert updated["delivery_run"] == "Eastern"
    assert updated["notes"] == "Side gate"
    assert updated["history"][0]["fields"] == ["suburb", "notes"]


def test_amend_same_values_is_a_safe_no_op():
    order = friday_order()
    same, changed = amend_order(
        order, {"items": payload()["items"], "suburb": "Newtown"},
        now=THU_11AM)
    assert changed is False
    assert same["version"] == 1
    assert "history" not in same


def test_amend_still_enforces_pack_size_and_minimum():
    with pytest.raises(OrderError) as exc:
        amend_order(friday_order(),
                    {"items": [{"sku": "CR-060", "quantity": 7},
                               {"sku": "SD-800", "quantity": 10}]},
                    now=THU_11AM)
    assert exc.value.code == "pack_size"
    with pytest.raises(OrderError) as exc:
        amend_order(friday_order(),
                    {"items": [{"sku": "SD-800", "quantity": 4}]},
                    now=THU_11AM)
    assert exc.value.code == "below_minimum"


def test_amend_rejects_moving_the_delivery_day_and_empty_changes():
    # The delivery date is the partition key: moving days means
    # cancel + a new order, and the error says so.
    with pytest.raises(OrderError) as exc:
        amend_order(friday_order(), {"delivery_date": "2026-12-26"},
                    now=THU_11AM)
    assert exc.value.code == "unknown_field"
    assert "cancel" in exc.value.message
    with pytest.raises(OrderError) as exc:
        amend_order(friday_order(), {"contact_email": "orders@cornercup.example"},
                    now=THU_11AM)
    assert exc.value.code == "no_change"


# --- the cutoff closes changes too -----------------------------------

def test_change_and_cancel_close_at_the_cutoff():
    order = friday_order()  # Friday delivery, cutoff Thu 14:00
    with pytest.raises(OrderError) as exc:
        amend_order(order, {"notes": "Late change"}, now=THU_2PM)
    assert exc.value.code == "cutoff_passed"
    assert exc.value.details["earliest_delivery_date"] == "2026-12-26"
    with pytest.raises(OrderError) as exc:
        cancel_order(order, now=THU_2PM)
    assert exc.value.code == "cutoff_passed"


def test_monday_order_changeable_until_saturday_1400():
    order = monday_order()
    sat_1359 = datetime(2026, 12, 26, 13, 59, tzinfo=SYDNEY)
    _, changed = amend_order(order, {"notes": "Extra trays"}, now=sat_1359)
    assert changed is True
    # Sunday is not a second chance: Monday closed Saturday.
    sun_10am = datetime(2026, 12, 27, 10, 0, tzinfo=SYDNEY)
    with pytest.raises(OrderError) as exc:
        cancel_order(order, now=sun_10am)
    assert exc.value.code == "cutoff_passed"


# --- cancellation -----------------------------------------------------

def test_cancel_before_cutoff_and_bake_sheet_excludes_it():
    order = friday_order()
    cancelled, changed = cancel_order(order, now=THU_11AM)
    assert changed is True
    assert cancelled["status"] == "cancelled"
    assert cancelled["cancelled_at"] == THU_11AM.isoformat()
    assert cancelled["version"] == 2
    sheet = build_bake_sheet([cancelled], date(2026, 12, 25))
    assert sheet["order_count"] == 0
    assert sheet["bake_list"] == []


def test_cancel_twice_is_a_no_op_even_after_cutoff():
    cancelled, _ = cancel_order(friday_order(), now=THU_11AM)
    again, changed = cancel_order(cancelled, now=THU_2PM)
    assert changed is False
    assert again["version"] == 2


def test_cancelled_order_cannot_be_amended():
    cancelled, _ = cancel_order(friday_order(), now=THU_11AM)
    with pytest.raises(OrderError) as exc:
        amend_order(cancelled, {"notes": "Un-cancel"}, now=THU_11AM)
    assert exc.value.status == 409
    assert exc.value.code == "order_cancelled"


# --- late orders -------------------------------------------------------

def test_late_order_rolls_to_earliest_delivery_when_cafe_opts_in():
    thu_1500 = datetime(2026, 12, 24, 15, 0, tzinfo=SYDNEY)
    order = validate_order(
        payload(accept_earliest_delivery=True), now=thu_1500)
    # Friday closed at 14:00; Saturday is the earliest still open.
    assert order["delivery_date"] == "2026-12-26"
    assert order["requested_delivery_date"] == "2026-12-25"
    assert order["delivery_rolled"] is True


def test_late_monday_order_rolls_over_the_weekend_to_tuesday():
    sat_1500 = datetime(2026, 12, 26, 15, 0, tzinfo=SYDNEY)
    order = validate_order(
        payload(delivery_date="2026-12-28", accept_earliest_delivery=True),
        now=sat_1500)
    assert order["delivery_date"] == "2026-12-29"  # Tuesday
    assert order["requested_delivery_date"] == "2026-12-28"


def test_roll_opt_in_does_not_excuse_a_sunday_or_a_bad_flag():
    # Only a missed cutoff rolls. Sunday is a different mistake.
    with pytest.raises(OrderError) as exc:
        validate_order(
            payload(delivery_date="2026-12-27",
                    accept_earliest_delivery=True), now=THU_10AM)
    assert exc.value.code == "no_sunday_delivery"
    thu_1500 = datetime(2026, 12, 24, 15, 0, tzinfo=SYDNEY)
    with pytest.raises(OrderError) as exc:
        validate_order(payload(accept_earliest_delivery="yes"), now=thu_1500)
    assert exc.value.code == "bad_field"


def test_on_time_order_carries_no_roll_fields():
    order = friday_order()
    assert "delivery_rolled" not in order
    assert order["version"] == 1
