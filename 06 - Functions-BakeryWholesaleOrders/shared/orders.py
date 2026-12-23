"""Order validation, pricing and the bake sheet.

Pure logic, no Azure imports: the HTTP and timer functions are thin
wrappers around this module, so every rule a cafe can trip over --
the 14:00 cutoff, pack sizes, the $40 minimum, no Sunday delivery --
is testable without a function host.

The cutoff rule is the heart of the case. Bread for tomorrow morning
is baked tonight, so orders close at 14:00 on the last baking day
before delivery. The bakery does not bake on Sunday, which makes
Monday the interesting case: Monday's cutoff is Saturday 14:00, not
Sunday. ``cutoff_for`` walks backwards over Sundays to find it, and
the same walk gives the earliest delivery a late cafe can still get.
"""

import hashlib
import json
import re
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from shared.catalogue import (
    CUTOFF_HOUR,
    DELIVERY_FEE_CENTS,
    DELIVERY_RUNS,
    FREE_DELIVERY_FROM_CENTS,
    MAX_DAYS_AHEAD,
    MIN_SUBTOTAL_CENTS,
    PRODUCTS,
)

SYDNEY = ZoneInfo("Australia/Sydney")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class OrderError(Exception):
    """A rejection the cafe can act on: HTTP status, stable code, message."""

    def __init__(self, status, code, message, details=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}


def now_sydney():
    return datetime.now(SYDNEY)


def cutoff_for(delivery):
    """14:00 Sydney on the last baking day before ``delivery``.

    Baking days are Monday to Saturday. For a Monday delivery the
    walk steps back over Sunday, landing on Saturday 14:00.
    """
    day = delivery - timedelta(days=1)
    while day.weekday() == 6:  # Sunday: no bake, keep walking back
        day -= timedelta(days=1)
    return datetime.combine(day, time(CUTOFF_HOUR), tzinfo=SYDNEY)


def earliest_delivery(now):
    """First delivery date whose cutoff has not passed yet."""
    candidate = now.date() + timedelta(days=1)
    while candidate.weekday() == 6 or now >= cutoff_for(candidate):
        candidate += timedelta(days=1)
    return candidate


def _require_text(payload, field, max_len):
    value = payload.get(field)
    if not isinstance(value, str) or not value.strip():
        raise OrderError(422, "missing_field", f"{field} is required.", {"field": field})
    value = value.strip()
    if len(value) > max_len:
        raise OrderError(422, "field_too_long",
                         f"{field} must be at most {max_len} characters.", {"field": field})
    return value


def _parse_delivery_date(payload, now):
    raw = payload.get("delivery_date")
    if not isinstance(raw, str):
        raise OrderError(422, "missing_field", "delivery_date is required (YYYY-MM-DD).",
                         {"field": "delivery_date"})
    try:
        delivery = date.fromisoformat(raw)
    except ValueError:
        raise OrderError(422, "bad_delivery_date",
                         "delivery_date must be a date like 2026-12-29.",
                         {"field": "delivery_date"})
    if delivery.weekday() == 6:
        raise OrderError(422, "no_sunday_delivery",
                         "There is no Sunday delivery; the bakery does not bake on Sunday.",
                         {"earliest_delivery_date": earliest_delivery(now).isoformat()})
    if delivery > now.date() + timedelta(days=MAX_DAYS_AHEAD):
        raise OrderError(422, "too_far_ahead",
                         f"Orders open {MAX_DAYS_AHEAD} days ahead at most.",
                         {"field": "delivery_date"})
    if now >= cutoff_for(delivery):
        raise OrderError(
            422, "cutoff_passed",
            f"Orders for {delivery.isoformat()} closed at "
            f"{cutoff_for(delivery).strftime('%a %d %b %H:%M')} Sydney time.",
            {"earliest_delivery_date": earliest_delivery(now).isoformat()})
    return delivery


def _parse_items(payload):
    items = payload.get("items")
    if not isinstance(items, list) or not items:
        raise OrderError(422, "missing_field", "items must be a non-empty list.",
                         {"field": "items"})
    lines = []
    seen = set()
    for item in items:
        if not isinstance(item, dict):
            raise OrderError(422, "bad_item", "Each item needs a sku and a quantity.")
        sku = item.get("sku")
        quantity = item.get("quantity")
        if sku not in PRODUCTS:
            raise OrderError(422, "unknown_sku", f"Unknown sku: {sku!r}.",
                             {"known_skus": sorted(PRODUCTS)})
        if sku in seen:
            raise OrderError(422, "duplicate_sku",
                             f"{sku} appears twice; combine it into one line.",
                             {"sku": sku})
        seen.add(sku)
        # bool is an int subclass; True is not a quantity of one loaf.
        if not isinstance(quantity, int) or isinstance(quantity, bool) or quantity <= 0:
            raise OrderError(422, "bad_quantity",
                             f"Quantity for {sku} must be a positive whole number.",
                             {"sku": sku})
        pack = PRODUCTS[sku]["pack_size"]
        if quantity % pack:
            raise OrderError(422, "pack_size",
                             f"{PRODUCTS[sku]['name']} is baked in packs of {pack}; "
                             f"order a multiple of {pack}.",
                             {"sku": sku, "pack_size": pack})
        unit = PRODUCTS[sku]["price_cents"]
        lines.append({
            "sku": sku,
            "name": PRODUCTS[sku]["name"],
            "quantity": quantity,
            "unit_price_cents": unit,
            "line_total_cents": unit * quantity,
        })
    return lines


def fingerprint(cafe_name, suburb, delivery, lines):
    """Stable hash of what was ordered, for idempotency conflicts."""
    canonical = json.dumps({
        "cafe_name": cafe_name.lower(),
        "suburb": suburb.lower(),
        "delivery_date": delivery.isoformat(),
        "items": sorted((line["sku"], line["quantity"]) for line in lines),
    }, sort_keys=True)
    return hashlib.sha256(canonical.encode()).hexdigest()


def validate_order(payload, now=None):
    """Validate a cafe order and return the priced, confirmed order dict."""
    if not isinstance(payload, dict):
        raise OrderError(400, "bad_body", "Request body must be a JSON object.")
    now = now or now_sydney()

    cafe_name = _require_text(payload, "cafe_name", 80)
    email = _require_text(payload, "contact_email", 120)
    if not EMAIL_RE.match(email):
        raise OrderError(422, "bad_email", "contact_email does not look like an email address.",
                         {"field": "contact_email"})
    suburb_raw = _require_text(payload, "suburb", 60)
    run = DELIVERY_RUNS.get(suburb_raw.lower())
    if run is None:
        raise OrderError(422, "outside_delivery_area",
                         f"We do not deliver to {suburb_raw} yet.",
                         {"delivery_suburbs": sorted(s.title() for s in DELIVERY_RUNS)})
    suburb = suburb_raw.title()
    idempotency_key = _require_text(payload, "idempotency_key", 80)
    notes = payload.get("notes") or ""
    if not isinstance(notes, str) or len(notes) > 200:
        raise OrderError(422, "bad_notes", "notes must be text of at most 200 characters.",
                         {"field": "notes"})

    delivery = _parse_delivery_date(payload, now)
    lines = _parse_items(payload)

    subtotal = sum(line["line_total_cents"] for line in lines)
    if subtotal < MIN_SUBTOTAL_CENTS:
        raise OrderError(422, "below_minimum",
                         f"Wholesale orders start at ${MIN_SUBTOTAL_CENTS / 100:.2f}; "
                         f"this order is ${subtotal / 100:.2f}.",
                         {"subtotal_cents": subtotal,
                          "minimum_cents": MIN_SUBTOTAL_CENTS})
    delivery_fee = 0 if subtotal >= FREE_DELIVERY_FROM_CENTS else DELIVERY_FEE_CENTS
    total = subtotal + delivery_fee
    # Prices are GST-inclusive, so the GST component is total / 11.
    gst = int((Decimal(total) / Decimal(11)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

    return {
        "id": "ord-" + hashlib.sha256(idempotency_key.encode()).hexdigest()[:12],
        "idempotency_key": idempotency_key,
        "fingerprint": fingerprint(cafe_name, suburb, delivery, lines),
        "cafe_name": cafe_name,
        "contact_email": email,
        "suburb": suburb,
        "delivery_run": run,
        "delivery_date": delivery.isoformat(),
        "items": lines,
        "subtotal_cents": subtotal,
        "delivery_fee_cents": delivery_fee,
        "total_cents": total,
        "gst_cents": gst,
        "notes": notes.strip(),
        "status": "confirmed",
        "created_at": now.isoformat(),
    }


def build_bake_sheet(orders, delivery):
    """Aggregate one delivery day into what the bakers actually bake.

    Two views of the same orders: totals per product (the bake list)
    and orders grouped by delivery run (the packing list).
    """
    day = delivery.isoformat() if isinstance(delivery, date) else delivery
    todays = [o for o in orders if o["delivery_date"] == day and o["status"] == "confirmed"]

    bake = {}
    runs = {}
    for order in todays:
        for line in order["items"]:
            entry = bake.setdefault(line["sku"], {
                "sku": line["sku"], "name": line["name"], "quantity": 0, "cafes": 0})
            entry["quantity"] += line["quantity"]
            entry["cafes"] += 1
        run = runs.setdefault(order["delivery_run"], {"run": order["delivery_run"],
                                                       "orders": [], "total_cents": 0})
        run["orders"].append({
            "id": order["id"], "cafe_name": order["cafe_name"],
            "suburb": order["suburb"], "total_cents": order["total_cents"],
            "items": [{"sku": line["sku"], "quantity": line["quantity"]}
                      for line in order["items"]],
        })
        run["total_cents"] += order["total_cents"]

    return {
        "delivery_date": day,
        "order_count": len(todays),
        "bake_list": [bake[sku] for sku in sorted(bake)],
        "runs": [runs[name] for name in sorted(runs)],
        "grand_total_cents": sum(o["total_cents"] for o in todays),
    }
