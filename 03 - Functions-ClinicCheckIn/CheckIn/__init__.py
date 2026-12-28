"""CheckIn — HTTP trigger.

Checks a patient in for a confirmed appointment: the patient
arrives at the front desk, the clinic calls this endpoint with
the booking id, and the booking is marked attended with the
check-in time. Until this endpoint runs, a booking is a
confirmed appointment with no attendance recorded — which is
exactly why the reminders case (02) could only report its
no-show rate as an upper bound. After it runs, the morning
report reads the ``attended`` flag and the rate becomes exact,
with no code change in that case.

Flow, one call:

1. The booking id comes from the route (``/CheckIn/{id}``) or,
   failing that, from ``booking_id`` in the JSON body. The body
   is optional — a check-in carries no payload, so an empty
   body is a valid request, not a malformed one.
2. The booking is read from the Cosmos DB ``bookings``
   container (the same container, same partition key /phone, as
   the reminders case — this case stores nothing new of its
   own, it writes two fields onto the same document). No
   booking with that id → 404.
3. Already attended → 200 with the stored document (idempotent:
   a retry after a lost response does not change anything, and
   does not error — checking in twice does not create a second
   attendance record).
4. ``shared.checkin.check_in`` checks the three rules — a
   confirmed appointment exists, the booking is not cancelled,
   now is inside the check-in window (30 minutes before the
   slot starts until the slot ends) → 422 when the booking
   cannot be checked in.
5. The attendance fields are written onto the document
   (``attended`` True, ``checked_in_at``, ``check_in_status``)
   and the document is returned with 200.

Status taxonomy, kept consistent with the reminders case:
400 = the request itself is malformed (bad JSON, missing
booking id); 404 = no such booking; 422 = the request parses
but the booking cannot be checked in (not confirmed yet,
cancelled, too early, too late). A Cosmos DB failure is
transient, so it propagates and the runtime returns a 500 —
the same rule as the other cases, where a transient failure is
retried instead of silently swallowed.

Environment variables (local.settings.json locally, app settings
in Azure — never commit the real values):
  COSMOS_ENDPOINT, COSMOS_KEY, COSMOS_DATABASE, COSMOS_CONTAINER.
"""

import json
import logging
import os
from datetime import datetime

import azure.functions as func
from azure.cosmos import CosmosClient
from shared.checkin import SYDNEY, check_in
from shared.config import validate_config

logger = logging.getLogger(__name__)

_cosmos_client_cache = {}


def _cosmos_container():
    key = (os.environ["COSMOS_ENDPOINT"], os.environ["COSMOS_KEY"])
    client = _cosmos_client_cache.get(key)
    if client is None:
        client = CosmosClient(*key)
        _cosmos_client_cache[key] = client
    db = client.get_database_client(os.environ["COSMOS_DATABASE"])
    return db.get_container_client(os.environ["COSMOS_CONTAINER"])


def _error(message: str, status: int) -> func.HttpResponse:
    return func.HttpResponse(
        json.dumps({"error": message}),
        status_code=status,
        mimetype="application/json",
    )


def _ok(document: dict) -> func.HttpResponse:
    return func.HttpResponse(
        json.dumps(document),
        status_code=200,
        mimetype="application/json",
    )


def main(req: func.HttpRequest) -> func.HttpResponse:
    """HTTP trigger: check a patient in for an appointment."""
    # Fail fast on a bad configuration, before reading the
    # booking — a missing Cosmos setting is a 500 the operator
    # can see, not a confusing 400 on a valid request.
    try:
        validate_config()
    except ValueError as exc:
        logger.error("CheckIn: %s", exc)
        return _error(f"server configuration error: {exc}", 500)

    booking_id = req.route_params.get("bookingId")
    body: dict = {}
    raw = req.get_body()
    if raw:
        try:
            body = req.get_json()
        except ValueError:
            return _error("body must be valid JSON", 400)
        if not isinstance(body, dict):
            return _error("body must be a JSON object", 400)

    booking_id = booking_id or body.get("booking_id")
    if not booking_id or not str(booking_id).strip():
        return _error("booking_id is required (route or body)", 400)
    booking_id = str(booking_id).strip()

    container = _cosmos_container()
    # Cross-partition read by id: the container is partitioned by
    # /phone, and the caller only knows the booking id. At clinic
    # volume — tens of bookings a day — the scan cost is trivial.
    found = list(
        container.query_items(
            query="SELECT * FROM c WHERE c.id = @id",
            parameters=[{"name": "@id", "value": booking_id}],
            enable_cross_partition_query=True,
        )
    )
    if not found:
        return _error(f"no booking with id {booking_id!r}", 404)
    document = found[0]

    # Already checked in? A retry of the same check-in is a 200
    # with the stored document — the attendance record is not
    # rewritten, and the original check-in time stands.
    if document.get("attended"):
        logger.info(
            "CheckIn: %s already checked in at %s",
            booking_id,
            document.get("checked_in_at", ""),
        )
        return _ok(document)

    try:
        attendance = check_in(document, datetime.now(SYDNEY))
    except ValueError as exc:
        return _error(str(exc), 422)

    document.update(attendance)
    container.replace_item(item=document["id"], body=document)
    logger.info(
        "CheckIn: %s checked in (%s) at %s",
        booking_id,
        attendance["check_in_status"],
        attendance["checked_in_at"],
    )
    return _ok(document)
