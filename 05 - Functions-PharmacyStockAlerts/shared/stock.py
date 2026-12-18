"""Stock rules for the pharmacy low-stock alerts case.

Pure functions, no Azure imports: the triggers stay thin and
every rule below is testable on a bare checkout.

The pharmacy problem is small and concrete. Staff count a shelf,
record how many packs are left, and someone has to notice --
before the shelf is empty -- that the count has reached the
reorder point. This module owns the three decisions in that
loop:

1. Is a stock record well formed? (``validate_stock_record``)
2. Is this line ok, low, or out of stock? (``stock_status``)
3. If it needs ordering, how many, and what does the alert
   record look like? (``suggested_order_quantity``,
   ``build_alert``)

Alert identity is the idempotency story: an alert id is
``alert-<SKU>-<check date>``, so re-running the morning check
on the same day rebuilds the same ids and the store can
refuse the duplicates. One alert per line per day, however
many times the timer fires.
"""

import re
from datetime import date, datetime

# SKUs are the pharmacy's own shelf codes, e.g. "PARA-500-24".
# Keep them boring: letters, digits and hyphens, so a SKU is
# safe in a document id, a URL and an alert id without escaping.
_SKU_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9-]{2,31}$")

MAX_QUANTITY = 100_000


def _require_int(payload: dict, field: str, minimum: int) -> int:
    value = payload.get(field)
    # bool is a subclass of int in Python, and True is not a
    # stock count -- reject it explicitly.
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field} must be a whole number")
    if value < minimum:
        raise ValueError(f"{field} must be at least {minimum}")
    if value > MAX_QUANTITY:
        raise ValueError(f"{field} must be at most {MAX_QUANTITY}")
    return value


def validate_stock_record(payload) -> dict:
    """Validate one stock-count submission, return the cleaned record.

    Unknown fields are dropped, not stored: the record that
    lands in the store is exactly the fields below, whatever
    else the caller sent. Raises ValueError with a
    staff-readable reason on the first problem found.
    """
    if not isinstance(payload, dict):
        raise ValueError("body must be a JSON object")

    sku = payload.get("sku")
    if not isinstance(sku, str) or not _SKU_PATTERN.match(sku.strip().upper()):
        raise ValueError(
            "sku must be 3-32 characters of letters, digits and hyphens"
        )
    sku = sku.strip().upper()

    name = payload.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name is required")
    name = name.strip()
    if len(name) > 120:
        raise ValueError("name must be at most 120 characters")

    quantity = _require_int(payload, "quantity_on_hand", 0)
    reorder_point = _require_int(payload, "reorder_point", 0)

    # reorder_quantity is optional: when staff have not set a
    # usual order size, suggested_order_quantity falls back to
    # topping back up to twice the reorder point.
    reorder_quantity = payload.get("reorder_quantity")
    if reorder_quantity is not None:
        reorder_quantity = _require_int(payload, "reorder_quantity", 1)

    supplier = payload.get("supplier")
    if supplier is not None:
        if not isinstance(supplier, str) or not supplier.strip():
            raise ValueError("supplier must be a non-empty string when given")
        supplier = supplier.strip()
        if len(supplier) > 80:
            raise ValueError("supplier must be at most 80 characters")

    return {
        "sku": sku,
        "name": name,
        "quantity_on_hand": quantity,
        "reorder_point": reorder_point,
        "reorder_quantity": reorder_quantity,
        "supplier": supplier,
    }


def stock_status(record: dict) -> str:
    """Classify one line: "out_of_stock", "low" or "ok".

    At the reorder point counts as low, not ok: the reorder
    point is the level at which ordering should start, given
    supplier lead time, so waiting for one more sale is
    already late. A reorder point of 0 means "only tell me
    when it is gone", which the same rule gives for free.
    """
    quantity = record["quantity_on_hand"]
    if quantity == 0:
        return "out_of_stock"
    if quantity <= record["reorder_point"]:
        return "low"
    return "ok"


def suggested_order_quantity(record: dict) -> int:
    """How many to order for this line; 0 when no order is needed.

    A staff-set reorder_quantity wins -- they know the pack
    sizes and shelf space. Without one, top back up to twice
    the reorder point, with a floor of 1 so an out-of-stock
    line with a reorder point of 0 still suggests ordering
    something.
    """
    if stock_status(record) == "ok":
        return 0
    if record.get("reorder_quantity"):
        return record["reorder_quantity"]
    return max(1, 2 * record["reorder_point"] - record["quantity_on_hand"])


def alert_id(sku: str, check_date: date) -> str:
    """The idempotent identity of one line's alert for one day."""
    return f"alert-{sku}-{check_date.isoformat()}"


def build_alert(record: dict, check_date: date, now: datetime) -> dict:
    """Build the alert record for a low or out-of-stock line.

    The alert snapshots the numbers it was raised on, so the
    morning order list still explains itself after the shelf
    count changes later in the day.
    """
    return {
        "id": alert_id(record["sku"], check_date),
        "sku": record["sku"],
        "name": record["name"],
        "status": stock_status(record),
        "quantity_on_hand": record["quantity_on_hand"],
        "reorder_point": record["reorder_point"],
        "suggested_order_quantity": suggested_order_quantity(record),
        "supplier": record.get("supplier"),
        "check_date": check_date.isoformat(),
        "state": "open",
        "created_at": now.isoformat(),
    }


def low_stock_alerts(records, check_date: date, now: datetime) -> list:
    """Alerts for every line that needs ordering, worst first.

    Out of stock before low (a patient is already being turned
    away), then by SKU so the order is stable between runs --
    a re-run must produce the same list, not a reshuffled one.
    """
    needing_order = [r for r in records if stock_status(r) != "ok"]
    needing_order.sort(
        key=lambda r: (0 if stock_status(r) == "out_of_stock" else 1, r["sku"])
    )
    return [build_alert(r, check_date, now) for r in needing_order]
