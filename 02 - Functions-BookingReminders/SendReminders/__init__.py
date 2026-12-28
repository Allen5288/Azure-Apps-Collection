"""SendReminders — timer trigger.

Runs once a day at 17:00 Sydney time (see function.json and the
WEBSITE_TIME_ZONE note in the README) and texts every patient
whose appointment is tomorrow. The reminder goes out the evening
before, so the patient has the night to check the time — and to
call the clinic if it is wrong — instead of finding out on the
morning of the appointment.

Flow, one run:

1. Tomorrow's Sydney date is the target.
2. One Cosmos DB query for that date: ``appointment_date`` equals
   tomorrow and ``reminder_sent`` is false. The date is stored
   as a plain field on the document (see shared.reminders), so
   the query is an equality filter, not a range scan.
3. The shared rule (``shared.reminders.appointments_due``) keeps
   only the sendable ones — confirmed for tomorrow, not yet
   reminded, with a +61 mobile. Unparseable documents and
   un-sendable numbers are logged and skipped, so one bad record
   never stops the day's reminders.
4. The reminder is sent (shared.sender — logged by default, real
   SMS via Communication Services when REMINDER_SENDER=acs),
   then ``reminder_sent`` is set on the document. The flag is
   the idempotency: a re-run, or a duplicate timer firing, finds
   the flag set and sends nothing twice.

Poison handling follows the finished cases: a transient failure
(Cosmos DB down, sender down) raises, so the runtime retries it;
a bad document is permanent, so it is logged and skipped, not
retried — retrying the same bad bytes will not make them a valid
appointment.

Environment variables (local.settings.json locally, app settings
in Azure — never commit the real values):
  COSMOS_ENDPOINT, COSMOS_KEY, COSMOS_DATABASE, COSMOS_CONTAINER,
  REMINDER_SENDER (default "log"; "acs" sends real SMS),
  ACS_CONNECTION_STRING, ACS_SENDER_PHONE (both required when
  the sender is "acs"), CLINIC_CONTACT (optional).
"""

import logging
import os
from datetime import UTC, datetime, timedelta, timezone

import azure.functions as func
from azure.cosmos import CosmosClient
from shared.config import validate_config
from shared.reminders import SYDNEY, appointments_due, build_message
from shared.sender import send_reminder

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


def main(mytimer: func.TimerRequest) -> None:
    """Timer trigger: remind tomorrow's patients, once each."""
    # Fail fast on a bad configuration, before any I/O — a
    # missing setting must surface in the log on this run, not
    # at 17:00 when the first reminder is due.
    validate_config()

    if mytimer.past_due:
        logger.warning("SendReminders is running late (past_due)")

    target = datetime.now(SYDNEY).date() + timedelta(days=1)
    logger.info("SendReminders: reminding appointments for %s", target)

    container = _cosmos_container()
    # One query a day, cross-partition (the container is
    # partitioned by /phone, the reminder is per patient). At
    # clinic volume — tens of bookings a day — the scan cost is
    # trivial; the query filters on appointment_date first, so
    # only tomorrow's documents come back.
    items = list(
        container.query_items(
            query=(
                "SELECT * FROM c WHERE c.appointment_date = @date "
                "AND c.reminder_sent = false"
            ),
            parameters=[{"name": "@date", "value": target.isoformat()}],
            enable_cross_partition_query=True,
        )
    )

    due = appointments_due(items, target)
    due_ids = {a.booking_id for a in due}
    skipped = [item.get("id") for item in items if item.get("id") not in due_ids]
    for booking_id in skipped:
        logger.warning("Skipping document %s: not due, not sendable, or unparseable", booking_id)

    clinic_contact = os.environ.get("CLINIC_CONTACT", "")
    by_id = {item.get("id"): item for item in items}
    for appointment in due:
        send_reminder(
            appointment.phone,
            build_message(appointment, clinic_contact),
        )
        item = by_id[appointment.booking_id]
        item["reminder_sent"] = True
        item["reminded_at"] = datetime.now(UTC).isoformat()
        container.replace_item(item=item["id"], body=item)
        logger.info(
            "Reminder sent for booking %s (%s, %s)",
            appointment.booking_id,
            appointment.name,
            appointment.appointment_date,
        )

    logger.info(
        "SendReminders done for %s: %d sent, %d skipped",
        target,
        len(due),
        len(skipped),
    )
