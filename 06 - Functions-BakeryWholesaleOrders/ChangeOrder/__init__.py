"""PATCH / DELETE /api/Order/{id}?delivery_date=YYYY-MM-DD.

A cafe changes or cancels its order while the cutoff is still
ahead. PATCH replaces items, suburb or notes and reprices from
scratch; DELETE cancels. Both need the delivery date (the
Cosmos partition value, as with GetOrder) and the contact
email from the confirmation, so knowing an order id alone is
not enough to change someone else's bread. That email check
is a guard against accidents, not real authentication --
function auth is still the outer gate, and per-cafe accounts
are a deployment decision, not something to fake here.

The rules live in shared.orders (``amend_order`` /
``cancel_order``): confirmed orders only, the same 14:00
cutoff walk that closes new orders, no moving the delivery
day (cancel and re-order instead). The store update carries
the version just read, so two racing changes cannot silently
overwrite each other -- the loser gets a 409 and re-reads.

No notification is sent for a change: changes only land
before cutoff, and the bake sheet goes to the bakers at
15:00, after cutoff, so the sheet always shows the final
order. The cafe gets the updated confirmation as the
response.
"""

import json
import logging
from datetime import date

import azure.functions as func
from shared.orders import OrderError, amend_order, cancel_order
from shared.store import OrderVersionConflict, get_store

logger = logging.getLogger(__name__)


def _json_response(body, status):
    return func.HttpResponse(json.dumps(body), status_code=status,
                             mimetype="application/json")


def _error(code, message, status, details=None):
    return _json_response(
        {"error": {"code": code, "message": message, **(details or {})}}, status)


def main(req):
    order_id = (req.route_params or {}).get("id", "")
    delivery_date = (req.params or {}).get("delivery_date", "")
    if not delivery_date:
        return _error(
            "missing_delivery_date",
            "Pass delivery_date (YYYY-MM-DD) from your confirmation; "
            "orders are looked up by id and delivery date together.",
            400)
    try:
        date.fromisoformat(delivery_date)
    except ValueError:
        return _error("bad_delivery_date",
                      "delivery_date must be a date like 2026-12-29.", 400)
    try:
        payload = req.get_json()
    except ValueError:
        return _error("bad_json", "Request body must be JSON.", 400)
    if not isinstance(payload, dict):
        return _error("bad_body", "Request body must be a JSON object.", 400)

    store = get_store()
    order = store.get_order(order_id, delivery_date)
    if order is None:
        return _error("order_not_found",
                      "No order with that id for that delivery date.", 404)
    email = payload.get("contact_email")
    if not isinstance(email, str) or email.strip().lower() != order["contact_email"].lower():
        return _error(
            "email_mismatch",
            "contact_email must match the email on the order "
            "confirmation to change or cancel it.", 403)

    try:
        if (req.method or "").upper() == "DELETE":
            updated, changed = cancel_order(order)
        else:
            updated, changed = amend_order(order, payload)
        if changed:
            stored = store.update_order(updated, order.get("version", 1))
            if stored is None:  # deleted between read and update
                return _error("order_not_found",
                              "No order with that id for that delivery date.", 404)
            updated = stored
    except OrderError as err:
        return _error(err.code, err.message, err.status, err.details)
    except OrderVersionConflict:
        return _error(
            "version_conflict",
            "This order changed while you were editing it. "
            "Read it again and retry your change.", 409)

    logger.info("Order %s for %s on %s (%s)", updated["id"],
                 updated["cafe_name"], updated["delivery_date"],
                 updated["status"] if changed else "unchanged")
    return _json_response({**updated, "changed": changed}, 200)
