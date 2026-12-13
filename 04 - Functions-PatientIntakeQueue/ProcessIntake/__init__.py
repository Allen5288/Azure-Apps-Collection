"""ProcessIntake — Storage Queue trigger.

Picks one enquiry off the ``patient-intake`` queue, re-validates
it, and triages it onto a callback list (urgent / soon /
routine) with a callback-by time in Sydney hours. Day 1 logs
the triaged record; day 2 stores it in Cosmos DB.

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

import json
import logging
from datetime import datetime, timezone

import azure.functions as func

from shared.intake import process_message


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

    logging.info(
        "ProcessIntake: %s triaged %s -> %s, callback by %s",
        record["intake_id"],
        record["priority"],
        record["route"],
        record["callback_by"],
    )
    logging.info("ProcessIntake record: %s", json.dumps(record))
