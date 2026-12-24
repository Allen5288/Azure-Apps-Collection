"""GET /api/Order/{id}?delivery_date=YYYY-MM-DD -- check a confirmation.

A cafe that submitted an order (or timed out trying) can read its
confirmation back. The delivery date travels with the id because
orders are partitioned by delivery date in Cosmos DB: id plus
delivery date is a point read, the cheapest read there is, while
the id alone would scan every day. Both values are on the
confirmation the cafe already received.
"""

import json
from datetime import date

import azure.functions as func

from shared.store import get_store


def _json_response(body, status):
    return func.HttpResponse(json.dumps(body), status_code=status,
                             mimetype="application/json")


def _error(code, message, status):
    return _json_response({"error": {"code": code, "message": message}}, status)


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

    order = get_store().get_order(order_id, delivery_date)
    if order is None:
        return _error("order_not_found",
                      "No order with that id for that delivery date.", 404)
    return _json_response(order, 200)
