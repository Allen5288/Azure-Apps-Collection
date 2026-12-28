"""ReportNoShows — timer trigger.

Runs once a day at 08:00 Sydney time (see function.json and the
WEBSITE_TIME_ZONE note in the README) and reports on the
previous seven days of appointments: how many patients did not
turn up, and who the clinic should call. The report is logged —
nothing is sent anywhere. There is no email or SMS output in
this commit on purpose: the clinic reads the report in
Application Insights, and a report that texts itself to
somebody is a new sender, not a report.

Flow, one run:

1. The window is the last seven days ending yesterday (Sydney
   dates). Yesterday, not today: today's appointments have not
   happened yet, and a no-show rate over appointments still in
   the future would count patients who are about to arrive.
2. One Cosmos DB query for that window: ``appointment_date``
   between start and end. The date is stored as a plain field
   on the document (see shared.reminders), so the query is a
   range filter on one field, not a scan over datetimes.
3. The shared rules (``shared.report``) compute the rate, the
   follow-up list, and the CSV. The function does no rate math
   itself — the same rule the tests cover, with no Azure
   imports, is the rule that runs.
4. The plain-text summary is logged. The function returns the
   Report object too, so tests can assert on it; the Functions
   runtime ignores a timer trigger's return value.

Poison handling follows the finished cases and SendReminders: a
transient failure (Cosmos DB down) raises, so the runtime
retries it; a bad document is a permanent failure, so the
report skips it (it never lands in ``total`` — a document with
no usable appointment_date cannot be placed in a window) and
the run still succeeds. A report that fails because one
document is malformed would hide every other no-show.

Environment variables (local.settings.json locally, app settings
in Azure — never commit the real values):
  COSMOS_ENDPOINT, COSMOS_KEY, COSMOS_DATABASE, COSMOS_CONTAINER.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta

import azure.functions as func
from azure.cosmos import CosmosClient
from shared.config import validate_config
from shared.reminders import SYDNEY
from shared.report import Report, renderReport

logger = logging.getLogger(__name__)

# How many days the report covers: a week of appointments is
# enough to see a pattern (one practitioner, one weekday) and
# short enough that the follow-up list stays callable in a day.
REPORT_DAYS = 7


_cosmos_client_cache = {}


def _cosmos_container():
    key = (os.environ["COSMOS_ENDPOINT"], os.environ["COSMOS_KEY"])
    client = _cosmos_client_cache.get(key)
    if client is None:
        client = CosmosClient(*key)
        _cosmos_client_cache[key] = client
    db = client.get_database_client(os.environ["COSMOS_DATABASE"])
    return db.get_container_client(os.environ["COSMOS_CONTAINER"])


def main(mytimer: func.TimerRequest) -> Report:
    """Timer trigger: log the no-show report for the last 7 days."""
    # Fail fast on a bad configuration, before any I/O — the
    # same rule as SendReminders: a missing setting must surface
    # in the log on this run, not after a silent partial report.
    validate_config()

    if mytimer.past_due:
        logger.warning("ReportNoShows is running late (past_due)")

    today = datetime.now(SYDNEY).date()
    end = today - timedelta(days=1)
    start = end - timedelta(days=REPORT_DAYS - 1)
    logger.info("ReportNoShows: reporting %s to %s", start, end)

    container = _cosmos_container()
    # One query a day, cross-partition (the container is
    # partitioned by /phone, the report is per clinic, not per
    # patient). At clinic volume — tens of bookings a day — the
    # scan cost is trivial; the query filters on
    # appointment_date first, so only the week's documents come
    # back.
    items = list(
        container.query_items(
            query=(
                "SELECT * FROM c WHERE c.appointment_date >= @start "
                "AND c.appointment_date <= @end"
            ),
            parameters=[
                {"name": "@start", "value": start.isoformat()},
                {"name": "@end", "value": end.isoformat()},
            ],
            enable_cross_partition_query=True,
        )
    )

    report = renderReport(items, start, end)
    logger.info(
        "No-show report for %s to %s:\n%s", start, end, report.text
    )
    return report
