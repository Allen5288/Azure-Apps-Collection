"""PoisonReport — HTTP trigger, what is stuck and why.

GET /api/PoisonReport peeks at ``patient-intake-poison`` (the
queue the runtime moves a message to after ``ProcessIntake``
has failed it ``maxDequeueCount`` times) and returns each
message with the reason it would fail again today, grouped by
category. An empty report is the healthy state.

Read-only by design: peeking does not dequeue, hide or delete
anything, and there is no replay or delete endpoint here.
Replaying a stuck enquiry is a deliberate manual step — fix
the cause, check ``IntakeStatus`` so the patient is not rung
twice, then requeue — not something a GET should do as a side
effect. ``?limit=`` (1–32, the Azure peek maximum) bounds the
page; the report flags when it may be truncated.

Function-level auth, like ``IntakeStatus``: the report names
patients and phone numbers, so it is for the desk, not the
public website.
"""

import json
import logging

import azure.functions as func
from shared.poison import MAX_PEEK, fetch_poison_report

logger = logging.getLogger(__name__)


def _json(payload: dict, status_code: int) -> func.HttpResponse:
    return func.HttpResponse(
        json.dumps(payload),
        status_code=status_code,
        mimetype="application/json",
    )


def main(req: func.HttpRequest) -> func.HttpResponse:
    """HTTP trigger: poison-queue report for the front desk."""
    raw_limit = (req.params.get("limit") or "").strip()
    if raw_limit:
        try:
            limit = int(raw_limit)
        except ValueError:
            return _json(
                {"error": f"limit must be a whole number from 1 to {MAX_PEEK}"},
                400,
            )
        if not 1 <= limit <= MAX_PEEK:
            return _json(
                {"error": f"limit must be a whole number from 1 to {MAX_PEEK}"},
                400,
            )
    else:
        limit = MAX_PEEK

    try:
        report = fetch_poison_report(limit=limit)
    except ValueError as exc:
        # Configuration, e.g. AzureWebJobsStorage missing. The
        # message names the setting, never its value.
        logger.error("PoisonReport: %s", exc)
        return _json({"error": str(exc)}, 503)
    except Exception:
        # Storage unreachable, auth refused, and so on. Log the
        # detail server-side; return a plain error that cannot
        # leak a connection string or account detail.
        logger.exception("PoisonReport: could not read the poison queue")
        return _json(
            {"error": "could not read the poison queue; check the function logs"},
            502,
        )

    if report["action_required"]:
        logger.warning(
            "PoisonReport: %s message(s) in %s need action: %s",
            report["peeked_count"],
            report["queue"],
            report["by_category"],
        )
    return _json(report, 200)
