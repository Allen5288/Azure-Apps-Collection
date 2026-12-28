"""ClaimWaitlist — HTTP trigger.

Claims an offered slot: the desk rang the first patient in line,
the patient said yes, and the clinic calls this endpoint with the
waitlist id. The freed booking is re-booked to that patient — the
slot that freed up is filled, by the patient who waited for it.

Flow, one call:

1. The waitlist id comes from the route
   (``/ClaimWaitlist/{waitlistId}``) or, failing that, from
   ``waitlist_id`` in the JSON body. The body is optional — a
   claim carries no payload, so an empty body is a valid request,
   not a malformed one.
2. The waitlist entry is read from the Cosmos DB ``bookings``
   container (the same container as the rest of this case — a
   waitlist entry is a document with ``kind`` ``"waitlist"``).
   No entry with that id, or a document that is not a waitlist
   entry → 404.
3. Already claimed → 200 with the stored entry and the booking
   (idempotent: a retry after a lost response does not change
   anything, and does not error — claiming twice does not create
   a second booking, and the original claim time stands).
4. ``shared.waitlist.claim`` checks the rules — the entry holds
   a live offer, the offer has not expired, the freed booking
   still exists and is still cancelled → 422 when the slot
   cannot be claimed.
5. The entry is written ``"claimed"`` with ``claimed_at``, and
   the booking is re-booked to the waitlisted patient — their
   name and phone, attendance reset, and the cancellation fields
   removed — and both documents are returned with 200. The
   slot's own details stay: the session type, duration and price
   are the slot's, not the patient's — the patient takes the slot
   that freed up, as it is.

Status taxonomy, kept consistent with the rest of this case:
400 = the request itself is malformed (bad JSON, missing
waitlist id); 404 = no waitlist entry with that id; 422 = the
request parses but the slot cannot be claimed (never offered,
offer expired, slot taken already). A Cosmos DB failure is
transient, so it propagates and the runtime returns a 500 — the
same rule as the other cases, where a transient failure is
retried instead of silently swallowed.

This endpoint sends no SMS to the patient: this case sends no
SMS at all, and a confirmation text is a new sender, not a
claim. The patient is told on the phone, at the time they say
yes.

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
from shared.checkin import SYDNEY
from shared.config import validate_config
from shared.waitlist import CANCELLED_FIELDS, claim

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


def _ok(entry: dict, booking: dict | None) -> func.HttpResponse:
    return func.HttpResponse(
        json.dumps({"waitlist": entry, "booking": booking}),
        status_code=200,
        mimetype="application/json",
    )


def _read_by_id(container, doc_id: str) -> dict | None:
    # Cross-partition read by id: the container is partitioned by
    # /phone, and the caller only knows the waitlist id. At clinic
    # volume — tens of bookings a day — the scan cost is trivial.
    found = list(
        container.query_items(
            query="SELECT * FROM c WHERE c.id = @id",
            parameters=[{"name": "@id", "value": doc_id}],
            enable_cross_partition_query=True,
        )
    )
    return found[0] if found else None


def main(req: func.HttpRequest) -> func.HttpResponse:
    """HTTP trigger: claim an offered slot for a waitlisted patient."""

    # Fail fast on a bad configuration, before reading the store
    # — a missing Cosmos setting is a 500 the operator can see,
    # not a confusing 400 on a valid request.
    try:
        validate_config()
    except ValueError as exc:
        logger.error("ClaimWaitlist: %s", exc)
        return _error(f"server configuration error: {exc}", 500)

    waitlist_id = req.route_params.get("waitlistId")

    body: dict = {}
    raw = req.get_body()

    if raw:
        try:
            body = req.get_json()
        except ValueError:
            return _error("body must be valid JSON", 400)
        if not isinstance(body, dict):
            return _error("body must be a JSON object", 400)

    waitlist_id = waitlist_id or body.get("waitlist_id")

    if not waitlist_id or not str(waitlist_id).strip():
        return _error("waitlist_id is required (route or body)", 400)

    waitlist_id = str(waitlist_id).strip()

    container = _cosmos_container()

    entry = _read_by_id(container, waitlist_id)

    if entry is None or entry.get("kind") != "waitlist":
        return _error(f"no waitlist entry with id {waitlist_id!r}", 404)

    # Already claimed? A retry of the same claim is a 200 with the
    # stored entry and the booking — the claim is not rewritten,
    # and the original claim time stands.
    if entry.get("status") == "claimed":
        booking = None
        if entry.get("offered_booking_id"):
            booking = _read_by_id(container, entry["offered_booking_id"])
        logger.info(
            "ClaimWaitlist: %s already claimed at %s",
            waitlist_id,
            entry.get("claimed_at", ""),
        )
        return _ok(entry, booking)

    booking = None
    if entry.get("offered_booking_id"):
        booking = _read_by_id(container, entry["offered_booking_id"])

    try:
        entry_fields, booking_fields = claim(
            entry, booking, datetime.now(SYDNEY)
        )
    except ValueError as exc:
        return _error(str(exc), 422)

    entry.update(entry_fields)
    container.replace_item(item=entry["id"], body=entry)

    booking.update(booking_fields)
    for field in CANCELLED_FIELDS:
        booking.pop(field, None)
    container.replace_item(item=booking["id"], body=booking)

    logger.info(
        "ClaimWaitlist: %s claimed slot %s for %s at %s",
        waitlist_id,
        booking["id"],
        entry.get("name", ""),
        entry_fields["claimed_at"],
    )

    return _ok(entry, booking)
