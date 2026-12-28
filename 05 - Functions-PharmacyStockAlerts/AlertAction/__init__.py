"""AlertAction -- HTTP trigger, the alert lifecycle endpoint.

    POST /api/AlertAction
    {"alert_id": "alert-PARA-500-24-2026-12-22",
     "action": "acknowledge", "actor": "Sam"}
    {"alert_id": "...", "action": "ordered", "actor": "Sam",
     "expected_delivery_date": "2026-12-24"}
    {"alert_id": "...", "action": "snooze", "actor": "Sam",
     "snooze_until": "2026-12-28", "note": "supplier closed"}
    {"alert_id": "...", "action": "resolve", "actor": "Sam"}

Actions: acknowledge / ordered / snooze / resolve / reopen
(reopen is un-acknowledge or wake a snooze early). The
state machine, audit fields and every guard live in
``shared/lifecycle.py``; this trigger only translates HTTP.

Status taxonomy, consistent with the earlier days:
400 = body is not valid JSON; 422 = well-formed JSON the
lifecycle cannot accept (unknown action, no actor, bad
snooze date); 404 = no such alert; 409 = the state machine
refuses that jump from the alert's current state, with the
allowed actions in the body. Repeating the action that
already set the current state is a 200 no-op
(``changed: false``), so a double-tap or a retried request
is safe. Function auth, like RecordStock: who ordered what
for the pharmacy is the pharmacy's business.
"""

import json
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

import azure.functions as func
from shared.lifecycle import alert_action_response
from shared.store import get_store

logger = logging.getLogger(__name__)

SYDNEY = ZoneInfo("Australia/Sydney")


def main(req: func.HttpRequest) -> func.HttpResponse:
    """HTTP trigger: apply one lifecycle action to one alert."""
    try:
        payload = req.get_json()
    except ValueError:
        return func.HttpResponse(
            json.dumps({"error": "body must be valid JSON"}),
            status_code=400,
            mimetype="application/json",
        )

    status, body = alert_action_response(
        get_store(), payload, datetime.now(SYDNEY)
    )
    if status == 200:
        alert = body["alert"]
        logger.info(
            "AlertAction: %s -> %s (changed=%s)",
            alert["id"], alert["state"], body["changed"],
        )
    return func.HttpResponse(
        json.dumps(body),
        status_code=status,
        mimetype="application/json",
    )
