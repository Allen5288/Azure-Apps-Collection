"""RecordStock -- HTTP trigger, one shelf count in.

Staff count a shelf (or the dispensing system reports a
level) and post the count here:

    POST /api/RecordStock
    {"sku": "PARA-500-24", "name": "Paracetamol 500mg 24 pack",
     "quantity_on_hand": 6, "reorder_point": 10,
     "reorder_quantity": 48, "supplier": "Example Wholesaler"}

The response carries the stored record including the derived
status, so the caller sees immediately whether this line is
ok, low or out of stock -- no waiting for the morning check
to find out. 201 when the SKU is new, 200 when the count
replaces an earlier one.

Status taxonomy, kept consistent with the finished cases:
400 = the body is not valid JSON; 422 = the JSON parses but
the record cannot be accepted (bad SKU, negative count,
missing name). Function auth, like the desk endpoints in the
finished cases: stock levels are the pharmacy's business,
not a public feed.

Day 4: a count that puts the line back above its reorder
point auto-resolves its active alerts (the delivery landed;
staff should not close alerts by hand for it). The response
lists the resolved alert ids so the caller can see the
lifecycle move it caused.
"""

import json
import logging
from datetime import UTC, datetime, timezone

import azure.functions as func
from shared.lifecycle import auto_resolve_alerts
from shared.stock import validate_stock_record
from shared.store import get_store

logger = logging.getLogger(__name__)


def _error(message: str, status: int) -> func.HttpResponse:
    return func.HttpResponse(
        json.dumps({"error": message}),
        status_code=status,
        mimetype="application/json",
    )


def main(req: func.HttpRequest) -> func.HttpResponse:
    """HTTP trigger: validate the count, store it, report status."""
    try:
        payload = req.get_json()
    except ValueError:
        return _error("body must be valid JSON", 400)

    try:
        cleaned = validate_stock_record(payload)
    except ValueError as exc:
        return _error(str(exc), 422)

    store = get_store()
    now = datetime.now(UTC)
    stored, created = store.upsert_stock(cleaned, now)
    auto_resolved = (
        auto_resolve_alerts(store, stored["sku"], now)
        if stored["status"] == "ok"
        else []
    )
    logger.info(
        "RecordStock: %s %s, %d on hand (reorder at %d)",
        stored["sku"],
        stored["status"],
        stored["quantity_on_hand"],
        stored["reorder_point"],
    )

    return func.HttpResponse(
        json.dumps({
            "record": stored,
            "created": created,
            "auto_resolved_alert_ids": [
                alert["id"] for alert in auto_resolved
            ],
        }),
        status_code=201 if created else 200,
        mimetype="application/json",
    )
