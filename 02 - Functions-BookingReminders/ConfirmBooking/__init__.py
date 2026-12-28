"""ConfirmBooking — HTTP trigger.

Confirms a booking's time: the clinic rings the patient, agrees a
slot, and calls this endpoint with the booking id and the agreed
time. Until this endpoint runs, a booking is a request with no
slot — nothing to remind about. After it runs, the timer function
(SendReminders) picks the appointment up on its next run.

Flow, one call:

1. The booking id comes from the route (``/ConfirmBooking/{id}``)
   or, failing that, from ``booking_id`` in the JSON body.
2. The booking is read from the Cosmos DB ``bookings``
   container (same container, same partition key /phone, as the
   timer). No booking with that id → 404.
3. The requested ``appointment_at`` must parse with a timezone
   offset → 400 when it does not (same rule as the reminder
   parsing: a time without a timezone is rejected, not assumed
   to be Sydney time).
4. If the booking is already confirmed:
   - same instant as the requested time → 200 with the stored
     document (idempotent: a retry after a lost response does
     not change anything, and does not error);
   - a different time → 409 (the clinic has to un-confirm or
     re-book explicitly; silently moving an appointment would
     text the patient about a time they never agreed to).
5. ``shared.confirm.confirm_booking`` checks the three rules —
   in the future, inside clinic hours 08:00–18:00 Sydney time,
   duration and price from the stored booking → 422 when the
   time cannot be confirmed.
6. ``shared.confirm.is_double_booked`` checks the
   practitioner's confirmed appointments for an overlapping
   slot → 422 when the practitioner is already booked.
7. The confirmed fields are written onto the document
   (``appointment_at``, ``appointment_date``, ``reminder_sent``
   False — a fresh confirmation has not been reminded yet) and
   the document is returned with 200.

Status taxonomy, kept consistent with the rest of the case:
400 = the request itself is malformed (bad JSON, missing id or
time, a time with no offset); 404 = no such booking; 409 = the
booking is already confirmed for a different time; 422 = the
request parses but the booking cannot be confirmed (past,
outside clinic hours, double-booked, or a stored booking with
no usable duration/price). A Cosmos DB failure is transient, so
it propagates and the runtime returns a 500 — the same rule as
the timer function, where a transient failure is retried instead
of silently swallowed.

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
from shared.config import validate_config
from shared.confirm import confirm_booking, is_double_booked
from shared.reminders import SYDNEY, parse_moment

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
    """HTTP trigger: confirm a booking's appointment time."""
    # Fail fast on a bad configuration, before parsing the
    # request — a missing Cosmos setting is a 500 the operator
    # can see, not a confusing 400 on a valid request.
    try:
        validate_config()
    except ValueError as exc:
        logger.error("ConfirmBooking: %s", exc)
        return _error(f"server configuration error: {exc}", 500)

    try:
        body = req.get_json()
    except ValueError:
        return _error("body must be valid JSON", 400)
    if not isinstance(body, dict):
        return _error("body must be a JSON object", 400)

    booking_id = req.route_params.get("bookingId") or body.get("booking_id")
    if not booking_id or not str(booking_id).strip():
        return _error("booking_id is required (route or body)", 400)
    booking_id = str(booking_id).strip()

    appointment_at = body.get("appointment_at")
    if not appointment_at or not isinstance(appointment_at, str):
        return _error("appointment_at is required", 400)
    requested = parse_moment(appointment_at)
    if requested is None:
        return _error(
            "appointment_at must be an ISO 8601 datetime with a "
            "timezone offset, e.g. 2026-12-05T10:30:00+11:00",
            400,
        )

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

    practitioner = body.get("practitioner") or document.get("practitioner") or ""
    if not str(practitioner).strip():
        return _error("practitioner is required", 400)

    # Already confirmed? A retry of the same confirmation is a
    # 200 with the stored document; a different time is a 409 —
    # moving an appointment is a deliberate act, not a side
    # effect of retrying a request.
    stored_at = parse_moment(document.get("appointment_at") or "")
    if stored_at is not None:
        if stored_at == requested:
            logger.info("ConfirmBooking: %s already confirmed for %s", booking_id, requested.isoformat())
            return _ok(document)
        return _error(
            f"booking {booking_id!r} is already confirmed for "
            f"{stored_at.isoformat()} — re-book instead of confirming again",
            409,
        )

    try:
        confirmed = confirm_booking(
            document, appointment_at, practitioner, datetime.now(SYDNEY)
        )
    except ValueError as exc:
        return _error(str(exc), 422)

    # The practitioner's confirmed appointments, for the
    # double-booking check. Only documents with a time set are
    # confirmed appointments; unconfirmed requests have no slot
    # and cannot clash.
    existing = list(
        container.query_items(
            query=(
                "SELECT * FROM c WHERE c.practitioner = @practitioner "
                "AND c.appointment_at != ''"
            ),
            parameters=[{"name": "@practitioner", "value": confirmed["practitioner"]}],
            enable_cross_partition_query=True,
        )
    )
    if is_double_booked(
        existing,
        confirmed["practitioner"],
        confirmed["appointment_at"],
        confirmed["duration_min"],
    ):
        return _error(
            f"{confirmed['practitioner']} already has an appointment "
            f"overlapping {confirmed['appointment_at']}",
            422,
        )

    document.update(confirmed)
    container.replace_item(item=document["id"], body=document)
    logger.info(
        "ConfirmBooking: %s confirmed for %s with %s",
        booking_id,
        confirmed["appointment_at"],
        confirmed["practitioner"],
    )
    return _ok(document)
