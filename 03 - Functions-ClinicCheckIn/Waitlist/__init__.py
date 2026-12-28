"""Waitlist — HTTP trigger.

Lists the waitlist for a practitioner and a day: the front desk
opens the line to see who is waiting, who holds a live offer,
and whose offer has expired unclaimed — so the desk rings the
right patient first, and knows when a slot has come back.

Flow, one call:

1. The practitioner comes from ``?practitioner=`` — a list with
   no practitioner is a list of nobody, so a missing one is a
   400. The date comes from ``?date=YYYY-MM-DD`` and defaults to
   today, the same rule as the day sheet
   (``shared.daysheet.resolve_day``) — a date that does not parse
   is a 400 naming the format.
2. The day's waitlist documents are read from the Cosmos DB
   ``bookings`` container (the same container as the rest of this
   case — a waitlist entry is a document with ``kind``
   ``"waitlist"``), filtered by practitioner and appointment
   date.
3. ``shared.waitlist.waitlist_view`` builds the list: rows in
   line order with their position, plus summary counts. An empty
   line is a valid list — an empty list and zero counts, not a
   404 — because "nobody is waiting" is an answer, not an error.

It reads; it never writes. An offer past its expiry reads
``"expired"`` on the list without any write — there is no
sweeper in this case, so expiry is derived from the stored
``offer_expires_at`` and the clock. Claimed entries are not rows
— the patient is booked now, and shows on the day sheet instead.

Status taxonomy, kept consistent with the rest of this case:
400 = the request itself is malformed (a missing practitioner,
a bad date); a Cosmos DB failure is transient, so it propagates
and the runtime returns a 500 — the same rule as the other
cases, where a transient failure is retried instead of silently
swallowed.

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
from shared.daysheet import resolve_day
from shared.waitlist import waitlist_view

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


def main(req: func.HttpRequest) -> func.HttpResponse:
    """HTTP trigger: list the waitlist for a practitioner and day."""

    # Fail fast on a bad configuration, before reading the store
    # — a missing Cosmos setting is a 500 the operator can see,
    # not a confusing 400 on a valid request.
    try:
        validate_config()
    except ValueError as exc:
        logger.error("Waitlist: %s", exc)
        return _error(f"server configuration error: {exc}", 500)

    practitioner = req.params.get("practitioner")
    if not practitioner or not str(practitioner).strip():
        return _error("practitioner is required (?practitioner=)", 400)
    practitioner = str(practitioner).strip()

    try:
        day = resolve_day(req.params.get("date"))
    except ValueError as exc:
        return _error(str(exc), 400)

    container = _cosmos_container()

    entries = list(
        container.query_items(
            query=(
                "SELECT * FROM c WHERE c.kind = @kind "
                "AND c.practitioner = @practitioner "
                "AND c.appointment_date = @date"
            ),
            parameters=[
                {"name": "@kind", "value": "waitlist"},
                {"name": "@practitioner", "value": practitioner},
                {"name": "@date", "value": day.isoformat()},
            ],
            enable_cross_partition_query=True,
        )
    )

    view = waitlist_view(entries, practitioner, day, datetime.now(SYDNEY))

    return func.HttpResponse(
        json.dumps(view),
        status_code=200,
        mimetype="application/json",
    )
