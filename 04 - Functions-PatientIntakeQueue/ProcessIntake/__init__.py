"""ProcessIntake — Storage Queue trigger.

Picks one enquiry off the ``patient-intake`` queue, re-validates
it, and triages it onto a callback list (urgent / soon /
routine) with a callback-by time in Sydney hours, and stores
the triaged record (Cosmos DB, partition /phone; in-memory
locally) so the desk can look it up by intake id.

Failure behaviour is the point of the queue:

- A message that can never succeed (bad JSON, wrong version,
  form no longer valid) raises ValueError out of main(). The
  runtime retries it up to maxDequeueCount (host.json, 5) and
  then moves it to the ``patient-intake-poison`` queue instead
  of dropping it — day 3 adds the report that reads that queue,
  so a stuck enquiry is visible, not silent.
- A transient failure raises too, and the same retry path
  covers it. Nothing here catches-and-swallows: a swallowed
  error would delete the message and lose the enquiry.
"""

import logging
from datetime import datetime, timezone

import azure.functions as func

from shared.intake import process_message
from shared.store import get_store


def main(msg: func.QueueMessage) -> None:
    """Queue trigger: triage one intake enquiry."""
    try:
        record = process_message(msg.get_body(), datetime.now(timezone.utc))
    except ValueError as exc:
        logging.error(
            "ProcessIntake: unprocessable message (dequeue %s): %s",
            msg.dequeue_count,
            exc,
        )
        raise

    # Upsert, not insert: if this message is a queue retry of
    # one already processed, it overwrites the same record
    # instead of creating a second callback. A store failure
    # raises, so the message retries rather than being deleted
    # with the enquiry unrecorded.
    get_store().upsert(record)

    logging.info(
        "ProcessIntake: %s triaged %s -> %s, callback by %s",
        record["intake_id"],
        record["priority"],
        record["route"],
        record["callback_by"],
    )
