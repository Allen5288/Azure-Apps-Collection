"""CancelCheckIn — HTTP trigger.

Cancels a confirmed appointment before the slot starts: the
patient rings, the clinic calls this endpoint with the booking id
and an optional reason, and the booking is marked cancelled with
the cancellation time and the reason. Until this endpoint runs, a
cancelled booking is indistinguishable from a confirmed one — the
day sheet keeps expecting a patient who is not coming, and the
slot looks taken. After it runs, the day sheet leaves the booking
off (it already filters on ``status`` == "cancelled") and the
check-in endpoint refuses it (422, a rule in place since day 1).

Flow, one call:

1. The booking id comes from the route (``/CancelCheckIn/{id}``)
   or, failing that, from ``booking_id`` in the JSON body. The
   body is optional — a cancellation carries no payload beyond an
   optional reason, so an empty body is a valid request, not a
   malformed one.
2. The ``reason`` in the body, when present, must be a string of
   500 characters or fewer (``shared.cancel.parse_reason``) → 400
   when it is not. A blank reason is no reason, not an error.
3. The booking is read from the Cosmos DB ``bookings``
   container (the same container, same partition key /phone, as
   the reminders case — this case stores nothing new of its own,
   it writes three fields onto the same document). No booking
   with that id → 404.
4. Already cancelled → 200 with the stored document (idempotent:
   a retry after a lost response does not change anything, and
   does not error — cancelling twice does not create a second
   cancellation record, and the original cancellation time and
   reason stand).
5. ``shared.cancel.cancel_booking`` checks the three rules — the
   booking is not already checked in, it has a confirmed
   appointment, now is before the slot starts → 422 when the
   booking cannot be cancelled.
6. The cancellation fields are written onto the document
   (``status`` "cancelled", ``cancelled_at``,
   ``cancellation_reason``) and the document is returned with
   200. The appointment itself (``appointment_at``) is kept, so
   the record shows what was cancelled.
7. The freed slot is offered to the waitlist (day 4): the first
   patient in line for the same practitioner on the same day is
   marked ``"offered"`` with the booking id and a two-hour
   expiry, and the offer is logged — not texted, this case sends
   no SMS at all. Nobody waiting means nothing happens, and the
   cancellation still succeeds. The offer is best-effort: it runs
   after the cancellation is already written, so if it fails the
   cancellation stands and the failure is logged, not returned
   as an error on a cancellation that already happened.

Status taxonomy, kept consistent with the reminders case and the
CheckIn endpoint: 400 = the request itself is malformed (bad
JSON, missing booking id, a reason that is not a string or is too
long); 404 = no such booking; 422 = the request parses but the
booking cannot be cancelled (already checked in, not confirmed
yet, the slot has already started). A Cosmos DB failure is
transient, so it propagates and the runtime returns a 500 — the
same rule as the other cases, where a transient failure is
retried instead of silently swallowed.

This endpoint sends no SMS to the patient: this case sends no
SMS at all, and a cancellation text is a new sender, not a
cancellation. The patient is told on the phone, at the time they
ring.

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
from shared.cancel import cancel_booking, parse_reason
from shared.checkin import SYDNEY
from shared.config import validate_config
from shared.waitlist import offer_fields, select_offer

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


def _offer_freed_slot(container, booking: dict, now: datetime) -> None:
    """Offer the freed slot to the first patient in line, if any.

    Reads the waitlist entries for the cancelled booking's
    practitioner and day and offers the slot to the first one
    still waiting (``shared.waitlist.select_offer``). The offer
    is written onto the waitlist entry and logged — not texted,
    this case sends no SMS at all. Nobody waiting means nothing
    happens. The entries are filtered again in Python, so a
    document that is not a waitlist entry — the booking itself,
    for instance — is never offered a slot.
    """
    entries = list(
        container.query_items(
            query=(
                "SELECT * FROM c WHERE c.kind = @kind "
                "AND c.practitioner = @practitioner "
                "AND c.appointment_date = @date"
            ),
            parameters=[
                {"name": "@kind", "value": "waitlist"},
                {
                    "name": "@practitioner",
                    "value": booking.get("practitioner"),
                },
                {
                    "name": "@date",
                    "value": booking.get("appointment_date"),
                },
            ],
            enable_cross_partition_query=True,
        )
    )

    first = select_offer(booking, entries)
    if first is None:
        return

    first.update(offer_fields(booking["id"], now))
    container.replace_item(item=first["id"], body=first)

    logger.info(
        "CancelCheckIn: freed slot %s offered to %s (%s), "
        "expires %s",
        booking["id"],
        first.get("name", ""),
        first.get("phone", ""),
        first["offer_expires_at"],
    )


def main(req: func.HttpRequest) -> func.HttpResponse:
    """HTTP trigger: cancel a confirmed appointment."""

    # Fail fast on a bad configuration, before reading the
    # booking — a missing Cosmos setting is a 500 the operator
    # can see, not a confusing 400 on a valid request.
    try:
        validate_config()
    except ValueError as exc:
        logger.error("CancelCheckIn: %s", exc)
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

    # The reason is a request problem, not a booking problem, so
    # it is validated before the booking is read — a malformed
    # request fails before any Cosmos DB call.
    try:
        reason = parse_reason(body.get("reason"))
    except ValueError as exc:
        return _error(str(exc), 400)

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

    # Already cancelled? A retry of the same cancellation is a 200
    # with the stored document — the cancellation record is not
    # rewritten, and the original cancellation time and reason
    # stand.
    if str(document.get("status", "")).strip().lower() == "cancelled":
        logger.info(
            "CancelCheckIn: %s already cancelled at %s",
            booking_id,
            document.get("cancelled_at", ""),
        )
        return _ok(document)

    try:
        cancelled = cancel_booking(document, reason, datetime.now(SYDNEY))
    except ValueError as exc:
        return _error(str(exc), 422)

    document.update(cancelled)
    container.replace_item(item=document["id"], body=document)

    logger.info(
        "CancelCheckIn: %s cancelled at %s (reason: %s)",
        booking_id,
        cancelled["cancelled_at"],
        cancelled["cancellation_reason"] or "none given",
    )

    # The cancellation is written; the offer is best-effort after
    # it. If offering fails, the cancellation still stands — the
    # desk can see the freed slot on the day sheet and offer it
    # by hand — so the failure is logged, not returned as an
    # error on a cancellation that already happened.
    try:
        _offer_freed_slot(container, document, datetime.now(SYDNEY))
    except Exception:
        logger.exception(
            "CancelCheckIn: %s cancelled, but offering the freed "
            "slot to the waitlist failed",
            booking_id,
        )

    return _ok(document)
