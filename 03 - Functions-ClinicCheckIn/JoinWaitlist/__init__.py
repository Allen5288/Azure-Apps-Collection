"""JoinWaitlist — HTTP trigger.

Joins the waitlist for a practitioner and a day: the patient
rings, the clinic calls this endpoint with their name, phone,
practitioner and date, and the patient is added to the line for
that practitioner on that day. When a cancellation frees a slot
for that practitioner on that day (day 3, CancelCheckIn), the
first patient in line is offered it.

Flow, one call:

1. The body is required JSON — a join with no name, phone,
   practitioner or date is not a join, so a missing or malformed
   body is a 400, not an empty entry.
2. ``shared.waitlist.parse_join`` validates the fields — an
   Australian mobile, a date in YYYY-MM-DD that is not in the
   past, a name and a practitioner → 400 when they do not check
   out.
3. The container is read for an existing entry with the same
   phone, practitioner and date that is still in line (waiting
   or offered). Joining twice is a 200 with the stored entry and
   its position — a retry after a lost response does not create a
   second place in line, and the original join time stands, so
   the patient does not lose their place.
4. Otherwise a new entry is created (``shared.waitlist.
   new_entry``) and returned with 201, with its position in the
   line — position 1 is the next patient to be offered a slot.

The waitlist lives in the same ``bookings`` container as the
rest of this case, as a document with ``kind`` ``"waitlist"`` —
it has no ``appointment_at``, so the day sheet already leaves
it off, and the check-in and cancellation rules never see it.

Status taxonomy, kept consistent with the rest of this case:
400 = the request itself is malformed (bad JSON, a missing or
invalid field); a Cosmos DB failure is transient, so it
propagates and the runtime returns a 500 — the same rule as the
other cases, where a transient failure is retried instead of
silently swallowed.

This endpoint sends no SMS to the patient: this case sends no
SMS at all. The patient is told on the phone, at the time they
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
from shared.checkin import SYDNEY
from shared.config import validate_config
from shared.waitlist import new_entry, parse_join, position, queue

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


def _ok(entry: dict, line_position: int | None, status: int) -> func.HttpResponse:
    return func.HttpResponse(
        json.dumps({**entry, "position": line_position}),
        status_code=status,
        mimetype="application/json",
    )


def main(req: func.HttpRequest) -> func.HttpResponse:
    """HTTP trigger: join the waitlist for a practitioner and day."""

    # Fail fast on a bad configuration, before reading the store
    # — a missing Cosmos setting is a 500 the operator can see,
    # not a confusing 400 on a valid request.
    try:
        validate_config()
    except ValueError as exc:
        logger.error("JoinWaitlist: %s", exc)
        return _error(f"server configuration error: {exc}", 500)

    raw = req.get_body()

    if not raw:
        return _error("body must be a JSON object", 400)
    try:
        body = req.get_json()
    except ValueError:
        return _error("body must be valid JSON", 400)
    if not isinstance(body, dict):
        return _error("body must be a JSON object", 400)

    # The fields are a request problem, not a store problem, so
    # they are validated before the container is read — a
    # malformed request fails before any Cosmos DB call.
    try:
        fields = parse_join(body, datetime.now(SYDNEY))
    except ValueError as exc:
        return _error(str(exc), 400)

    container = _cosmos_container()

    # The line for this practitioner and day, from the store —
    # the join and the position both come from the same read, so
    # the position in the answer is the position that was stored.
    day_entries = list(
        container.query_items(
            query=(
                "SELECT * FROM c WHERE c.kind = @kind "
                "AND c.practitioner = @practitioner "
                "AND c.appointment_date = @date"
            ),
            parameters=[
                {"name": "@kind", "value": "waitlist"},
                {"name": "@practitioner", "value": fields["practitioner"]},
                {"name": "@date", "value": fields["date"].isoformat()},
            ],
            enable_cross_partition_query=True,
        )
    )

    # Already in line? A retry of the same join is a 200 with the
    # stored entry — the patient keeps their place, and joining
    # twice does not create a second place in line.
    for entry in day_entries:
        if (
            entry.get("kind") == "waitlist"
            and entry.get("status") in ("waiting", "offered")
            and str(entry.get("phone", "")).strip() == fields["phone"]
        ):
            logger.info(
                "JoinWaitlist: %s already in line for %s on %s "
                "(position %s)",
                fields["phone"],
                fields["practitioner"],
                fields["date"].isoformat(),
                position(entry, day_entries),
            )
            return _ok(entry, position(entry, day_entries), 200)

    entry = new_entry(fields, datetime.now(SYDNEY))
    container.create_item(body=entry)

    line = queue(day_entries + [entry], fields["practitioner"], fields["date"])
    line_position = position(entry, line)

    logger.info(
        "JoinWaitlist: %s joined the line for %s on %s "
        "(position %s)",
        fields["phone"],
        fields["practitioner"],
        fields["date"].isoformat(),
        line_position,
    )

    return _ok(entry, line_position, 201)
