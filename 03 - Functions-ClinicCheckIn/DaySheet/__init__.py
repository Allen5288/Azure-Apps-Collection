"""DaySheet — HTTP trigger.

Lists one day's appointments with their check-in status, so the
front desk sees who is due, who arrived, and who is late, in one
view — without opening every booking. The whole clinic, sorted
by appointment time; the practitioner rides along in each row,
so the desk can read one practitioner's column off the same
sheet.

Flow, one call:

1. The date comes from ``?date=YYYY-MM-DD``. No date means today
   in UTC — the caller who wants the clinic's day passes the
   date explicitly, in Sydney terms. A date that is not
   YYYY-MM-DD is a 400, not a silently wrong day.
2. The day's bookings are read from the Cosmos DB ``bookings``
   container (the same container, same partition key /phone, as
   the reminders case and the CheckIn endpoint — this case
   stores nothing new of its own), filtered by the stored
   ``appointment_date``.
3. ``shared.daysheet.day_sheet`` builds the sheet from those
   documents: rows sorted by time, each with the booking id,
   patient name, practitioner, time, status (booked /
   checked-in / late / no-show-risk), minutes until the slot
   starts (negative once it has started), and the summary
   counts — total, checked in, still expected, late,
   no-show-risk.

Status taxonomy, kept consistent with the reminders case and
the CheckIn endpoint: 400 = the request itself is malformed
(a date that is not YYYY-MM-DD); 422 is not used here — there
is no booking to reject, an empty day is a valid sheet with
zero counts. A Cosmos DB failure is transient, so it
propagates and the runtime returns a 500 — the same rule as
the other cases, where a transient failure is retried instead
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
from shared.checkin import SYDNEY
from shared.config import validate_config
from shared.daysheet import day_sheet, resolve_day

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


def _ok(sheet: dict) -> func.HttpResponse:
    return func.HttpResponse(
        json.dumps(sheet),
        status_code=200,
        mimetype="application/json",
    )


def main(req: func.HttpRequest) -> func.HttpResponse:
    """HTTP trigger: the day sheet for one date."""
    # Fail fast on a bad configuration, before reading the
    # bookings — a missing Cosmos setting is a 500 the operator
    # can see, not a confusing 400 on a valid request.
    try:
        validate_config()
    except ValueError as exc:
        logger.error("DaySheet: %s", exc)
        return _error(f"server configuration error: {exc}", 500)

    try:
        day = resolve_day(req.params.get("date"))
    except ValueError as exc:
        return _error(str(exc), 400)

    container = _cosmos_container()
    # Cross-partition read by date: the container is partitioned
    # by /phone, and the sheet is by day, not by patient. At
    # clinic volume — tens of bookings a day — the scan cost is
    # trivial, the same as the CheckIn endpoint's read by id.
    found = list(
        container.query_items(
            query="SELECT * FROM c WHERE c.appointment_date = @date",
            parameters=[{"name": "@date", "value": day.isoformat()}],
            enable_cross_partition_query=True,
        )
    )
    sheet = day_sheet(found, day, datetime.now(SYDNEY))
    logger.info(
        "DaySheet: %s — %s bookings, %s checked in, %s still expected",
        sheet["date"],
        sheet["summary"]["total"],
        sheet["summary"]["checked_in"],
        sheet["summary"]["still_expected"],
    )
    return _ok(sheet)
