"""CallbackList — HTTP trigger, who the desk rings, in order.

GET /api/CallbackList returns every triaged enquiry still
waiting for a call, urgent first, then by callback-by time —
the order the front desk should work down. Filters narrow it
without changing the order:

- ``?priority=urgent|soon|routine``
- ``?route=practitioner-review|front-desk-callback``
- ``?due=all|overdue|today`` (today is Sydney time and
  includes anything already overdue)
- ``?limit=`` 1–100, default 50; ``truncated`` and
  ``total_matching`` say when the page is not the whole list.

Duplicates never appear: they are stored with status
``duplicate``, and the store read behind this endpoint only
returns ``triaged`` records. Items name the patient and phone
number — enough to ring them — but not the health reason or
email, the same line the status and poison endpoints draw.

Function-level auth, like ``IntakeStatus`` and
``PoisonReport``: this is the desk's list, not the public
website's.
"""

import json
import logging
from datetime import UTC, datetime, timezone

import azure.functions as func
from shared.callbacks import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    build_callback_list,
    validate_filters,
)
from shared.store import get_store

logger = logging.getLogger(__name__)


def _json(payload: dict, status_code: int) -> func.HttpResponse:
    return func.HttpResponse(
        json.dumps(payload),
        status_code=status_code,
        mimetype="application/json",
    )


def main(req: func.HttpRequest) -> func.HttpResponse:
    """HTTP trigger: the callback list for the front desk."""
    raw_limit = (req.params.get("limit") or "").strip()
    if raw_limit:
        try:
            limit = int(raw_limit)
        except ValueError:
            return _json(
                {"error": f"limit must be a whole number from 1 to {MAX_LIMIT}"},
                400,
            )
    else:
        limit = DEFAULT_LIMIT

    priority = (req.params.get("priority") or "").strip().lower() or None
    route = (req.params.get("route") or "").strip().lower() or None
    due = (req.params.get("due") or "").strip().lower() or "all"

    try:
        # Validate the filters before touching the store, so a
        # mistyped filter is a 400 even if the store is down —
        # and never a silently unfiltered list.
        validate_filters(priority=priority, route=route, due=due, limit=limit)
        records = get_store().list_triaged()
    except ValueError as exc:
        message = str(exc)
        if message.startswith("Partial Cosmos configuration"):
            # Configuration, not the caller's fault. The message
            # names the missing settings, never their values.
            logger.error("CallbackList: %s", exc)
            return _json({"error": message}, 503)
        return _json({"error": message}, 400)
    except Exception:
        # Store unreachable, auth refused, and so on. Log the
        # detail server-side; return a plain error that cannot
        # leak a connection string or account detail.
        logger.exception("CallbackList: could not read the intake store")
        return _json(
            {"error": "could not read the callback list; check the function logs"},
            502,
        )

    report = build_callback_list(
        records,
        now=datetime.now(UTC),
        priority=priority,
        route=route,
        due=due,
        limit=limit,
    )
    if report["overdue_count"]:
        logger.warning(
            "CallbackList: %s callback(s) overdue of %s matching",
            report["overdue_count"],
            report["total_matching"],
        )
    return _json(report, 200)
