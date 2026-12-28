"""POST /api/SubmitOrder -- a cafe places tomorrow's wholesale order.

Thin wrapper: parse JSON, hand the payload to shared.orders for every
business rule, store it idempotently, answer 201 (or 200 for a safe
retry of the same order). Rejections carry a stable ``code`` plus the
details a cafe needs to fix the order, such as the earliest delivery
date still open after a missed cutoff.

Storage comes from ``shared.store.get_store``: Cosmos DB when the
COSMOS_* settings are present, in-memory for local runs, and a loud
startup error when the settings are partial -- never a silent
fallback that would lose orders on restart.
"""

import json
import logging

import azure.functions as func
from shared.orders import OrderError, validate_order
from shared.store import IdempotencyConflict, get_store

logger = logging.getLogger(__name__)


def _json_response(body, status):
    return func.HttpResponse(json.dumps(body), status_code=status,
                             mimetype="application/json")


def main(req):
    try:
        payload = req.get_json()
    except ValueError:
        return _json_response(
            {"error": {"code": "bad_json", "message": "Request body must be JSON."}}, 400)

    try:
        order = validate_order(payload)
        stored, created = get_store().save_if_absent(order)
    except OrderError as err:
        return _json_response(
            {"error": {"code": err.code, "message": err.message, **err.details}}, err.status)
    except IdempotencyConflict:
        return _json_response(
            {"error": {"code": "idempotency_conflict",
                       "message": "This idempotency_key was already used for a "
                                  "different order; use a new key for a new order."}}, 409)

    logger.info("Order %s for %s on %s (%s)", stored["id"], stored["cafe_name"],
                 stored["delivery_date"], "created" if created else "duplicate retry")
    return _json_response({**stored, "duplicate": not created}, 201 if created else 200)
