"""Day-1 rules: cutoff walk, pack sizes, minimum, pricing, bake sheet.

Fixed clocks throughout. Reference week: Thu 2026-12-24, Fri 25,
Sat 26, Sun 27, Mon 28, Tue 29 December 2026.
"""

from datetime import date, datetime

import pytest

from shared.orders import (
    SYDNEY,
    OrderError,
    build_bake_sheet,
    cutoff_for,
    earliest_delivery,
    validate_order,
)
from shared.store import IdempotencyConflict, InMemoryStore

THU_10AM = datetime(2026, 12, 24, 10, 0, tzinfo=SYDNEY)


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


def test_happy_path_pricing_and_run():
    order = validate_order(payload(), now=THU_10AM)
    assert order["status"] == "confirmed"
    assert order["delivery_run"] == "Inner West"
    assert order["subtotal_cents"] == 10 * 780 + 12 * 340  # 11880
    assert order["delivery_fee_cents"] == 1200             # under $120
    assert order["total_cents"] == 13080
    assert order["gst_cents"] == 1189                      # 13080 / 11, half-up
    assert order["id"].startswith("ord-")


def test_free_delivery_at_threshold():
    order = validate_order(
        payload(items=[{"sku": "SD-800", "quantity": 16}]), now=THU_10AM)
    assert order["subtotal_cents"] == 12480
    assert order["delivery_fee_cents"] == 0


def test_cutoff_walks_back_over_sunday():
    # Monday delivery closes Saturday 14:00, not Sunday.
    assert cutoff_for(date(2026, 12, 28)) == datetime(2026, 12, 26, 14, 0, tzinfo=SYDNEY)
    assert cutoff_for(date(2026, 12, 29)) == datetime(2026, 12, 28, 14, 0, tzinfo=SYDNEY)


def test_after_cutoff_rejected_with_earliest_alternative():
    thu_1500 = datetime(2026, 12, 24, 15, 0, tzinfo=SYDNEY)
    with pytest.raises(OrderError) as exc:
        validate_order(payload(), now=thu_1500)  # Friday delivery, closed Thu 14:00
    assert exc.value.code == "cutoff_passed"
    assert exc.value.details["earliest_delivery_date"] == "2026-12-26"  # Saturday


def test_saturday_afternoon_monday_is_already_closed():
    sat_1500 = datetime(2026, 12, 26, 15, 0, tzinfo=SYDNEY)
    with pytest.raises(OrderError) as exc:
        validate_order(payload(delivery_date="2026-12-28"), now=sat_1500)
    assert exc.value.code == "cutoff_passed"
    assert exc.value.details["earliest_delivery_date"] == "2026-12-29"  # Tuesday


def test_earliest_delivery_skips_sunday():
    sat_1000 = datetime(2026, 12, 26, 10, 0, tzinfo=SYDNEY)
    assert earliest_delivery(sat_1000) == date(2026, 12, 28)  # Monday, not Sunday


def test_no_sunday_delivery():
    with pytest.raises(OrderError) as exc:
        validate_order(payload(delivery_date="2026-12-27"), now=THU_10AM)
    assert exc.value.code == "no_sunday_delivery"


def test_same_day_and_past_dates_are_closed():
    with pytest.raises(OrderError) as exc:
        validate_order(payload(delivery_date="2026-12-24"), now=THU_10AM)
    assert exc.value.code == "cutoff_passed"


def test_too_far_ahead():
    with pytest.raises(OrderError) as exc:
        validate_order(payload(delivery_date="2027-01-20"), now=THU_10AM)
    assert exc.value.code == "too_far_ahead"


def test_pack_size_enforced():
    with pytest.raises(OrderError) as exc:
        validate_order(payload(items=[{"sku": "CR-060", "quantity": 7},
                                      {"sku": "SD-800", "quantity": 10}]), now=THU_10AM)
    assert exc.value.code == "pack_size"
    assert exc.value.details["pack_size"] == 6


def test_below_minimum():
    with pytest.raises(OrderError) as exc:
        validate_order(payload(items=[{"sku": "GF-700", "quantity": 2}]), now=THU_10AM)
    assert exc.value.code == "below_minimum"
    assert exc.value.details["minimum_cents"] == 4000


def test_unknown_and_duplicate_sku():
    with pytest.raises(OrderError) as exc:
        validate_order(payload(items=[{"sku": "XX-1", "quantity": 2}]), now=THU_10AM)
    assert exc.value.code == "unknown_sku"
    with pytest.raises(OrderError) as exc:
        validate_order(payload(items=[{"sku": "SD-800", "quantity": 2},
                                      {"sku": "SD-800", "quantity": 4}]), now=THU_10AM)
    assert exc.value.code == "duplicate_sku"


@pytest.mark.parametrize("quantity", [0, -2, 2.5, True, "10"])
def test_bad_quantities(quantity):
    with pytest.raises(OrderError) as exc:
        validate_order(payload(items=[{"sku": "SD-800", "quantity": quantity}]),
                       now=THU_10AM)
    assert exc.value.code == "bad_quantity"


def test_outside_delivery_area_lists_suburbs():
    with pytest.raises(OrderError) as exc:
        validate_order(payload(suburb="Parramatta"), now=THU_10AM)
    assert exc.value.code == "outside_delivery_area"
    assert "Newtown" in exc.value.details["delivery_suburbs"]


def test_suburb_case_insensitive_and_normalised():
    order = validate_order(payload(suburb="surry hills"), now=THU_10AM)
    assert order["suburb"] == "Surry Hills"
    assert order["delivery_run"] == "City East"


def test_bad_email_and_missing_fields():
    with pytest.raises(OrderError) as exc:
        validate_order(payload(contact_email="not-an-email"), now=THU_10AM)
    assert exc.value.code == "bad_email"
    with pytest.raises(OrderError) as exc:
        validate_order(payload(cafe_name="  "), now=THU_10AM)
    assert exc.value.code == "missing_field"


def test_store_idempotent_retry_and_conflict():
    store = InMemoryStore()
    order = validate_order(payload(), now=THU_10AM)
    stored, created = store.save_if_absent(order)
    assert created is True
    again, created = store.save_if_absent(validate_order(payload(), now=THU_10AM))
    assert created is False and again["id"] == stored["id"]
    changed = validate_order(
        payload(items=[{"sku": "SD-800", "quantity": 12}]), now=THU_10AM)
    with pytest.raises(IdempotencyConflict):
        store.save_if_absent(changed)


def test_bake_sheet_aggregates_by_product_and_run():
    first = validate_order(payload(), now=THU_10AM)
    second = validate_order(payload(
        cafe_name="Harbour Beans", suburb="Bondi",
        items=[{"sku": "SD-800", "quantity": 6}, {"sku": "MU-120", "quantity": 6}],
        idempotency_key="harbour-2026-12-25"), now=THU_10AM)
    other_day = validate_order(payload(
        delivery_date="2026-12-26", idempotency_key="corner-cup-2026-12-26"), now=THU_10AM)
    sheet = build_bake_sheet([first, second, other_day], date(2026, 12, 25))
    assert sheet["order_count"] == 2
    bake = {line["sku"]: line for line in sheet["bake_list"]}
    assert bake["SD-800"]["quantity"] == 16 and bake["SD-800"]["cafes"] == 2
    assert bake["CR-060"]["quantity"] == 12
    assert [run["run"] for run in sheet["runs"]] == ["Eastern", "Inner West"]
    assert sheet["grand_total_cents"] == first["total_cents"] + second["total_cents"]
