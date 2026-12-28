"""SubmitIntake — HTTP trigger, queue output binding.

The website form posts here and gets a fast answer: 202 with an
intake id, while the enquiry itself goes onto the Storage Queue
``patient-intake`` for ProcessIntake to triage. The patient
never waits on triage, storage, or clinic hours — the queue is
the buffer between "form submitted" and "clinic acts".

Status taxonomy, kept consistent with the finished cases:
400 = the body is not valid JSON; 422 = the JSON parses but the
form cannot be accepted (missing consent, bad phone, pain score
out of range). A queue write failure is transient, so it
propagates and the runtime returns 500 — the form can retry,
and the idempotency key in the message means a retry that
actually landed twice is recognisable downstream.
"""

import json
import logging
import uuid
from datetime import UTC, datetime, timezone

import azure.functions as func
from shared.intake import build_message, validate_intake

logger = logging.getLogger(__name__)


def _error(message: str, status: int) -> func.HttpResponse:
    return func.HttpResponse(
        json.dumps({"error": message}),
        status_code=status,
        mimetype="application/json",
    )


def main(req: func.HttpRequest, msg: func.Out[str]) -> func.HttpResponse:
    """HTTP trigger: validate the form, enqueue it, return 202."""
    try:
        payload = req.get_json()
    except ValueError:
        return _error("body must be valid JSON", 400)

    try:
        cleaned = validate_intake(payload)
    except ValueError as exc:
        return _error(str(exc), 422)

    intake_id = f"intake-{uuid.uuid4().hex[:12]}"
    envelope = build_message(cleaned, intake_id, datetime.now(UTC))
    msg.set(json.dumps(envelope))
    logger.info("SubmitIntake: %s queued for %s", intake_id, cleaned["phone"])

    return func.HttpResponse(
        json.dumps(
            {
                "intake_id": intake_id,
                "status": "queued",
                "message": (
                    "Thanks — the clinic will call you back. "
                    "If this is an emergency, call 000."
                ),
            }
        ),
        status_code=202,
        mimetype="application/json",
    )
