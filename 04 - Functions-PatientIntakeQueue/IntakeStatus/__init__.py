"""IntakeStatus — HTTP trigger, look one intake up by id.

GET /api/IntakeStatus/{intake_id} returns the triaged record's
desk view: who, which callback list, and by when. A 404 does
not mean the enquiry was lost — it usually means the queue
message has not been processed yet, and the response says so,
because "not found" with no explanation sends the desk hunting
for a problem that is just a few seconds of queue lag.
"""

import json
import logging

import azure.functions as func
from shared.store import get_store, public_status

logger = logging.getLogger(__name__)


def main(req: func.HttpRequest) -> func.HttpResponse:
    """HTTP trigger: status for one intake id."""
    intake_id = (req.route_params.get("intake_id") or "").strip()
    if not intake_id:
        return func.HttpResponse(
            json.dumps({"error": "intake_id is required"}),
            status_code=400,
            mimetype="application/json",
        )

    record = get_store().get_by_id(intake_id)
    if record is None:
        logger.info("IntakeStatus: %s not stored yet", intake_id)
        return func.HttpResponse(
            json.dumps(
                {
                    "intake_id": intake_id,
                    "status": "not_processed_yet",
                    "message": (
                        "No triaged record for this id yet. It may "
                        "still be in the queue; if it stays missing, "
                        "check the poison queue report."
                    ),
                }
            ),
            status_code=404,
            mimetype="application/json",
        )

    return func.HttpResponse(
        json.dumps(public_status(record)),
        status_code=200,
        mimetype="application/json",
    )
