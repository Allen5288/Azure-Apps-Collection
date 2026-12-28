"""ProcessIntake — Storage Queue trigger.

Picks one enquiry off the ``patient-intake`` queue, re-validates
it, and triages it onto a callback list (urgent / soon /
routine) with a callback-by time in Sydney hours, and stores
the triaged record (Cosmos DB, partition /phone; in-memory
locally) so the desk can look it up by intake id.

Day 4 adds the duplicate check before the record is stored: if
the same phone number already has a closely matching enquiry
inside the duplicate window (``shared/duplicates.py``), the new
copy is stored marked ``duplicate`` and pointed at the original
instead of joining the callback list — the patient is rung
once, and a status lookup on the copy explains why.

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
from datetime import UTC, datetime, timezone

import azure.functions as func
from shared.duplicates import find_duplicate, mark_duplicate
from shared.intake import process_message
from shared.store import get_store

logger = logging.getLogger(__name__)


def main(msg: func.QueueMessage) -> None:
    """Queue trigger: triage one intake enquiry."""
    try:
        record = process_message(msg.get_body(), datetime.now(UTC))
    except ValueError as exc:
        logger.error(
            "ProcessIntake: unprocessable message (dequeue %s): %s",
            msg.dequeue_count,
            exc,
        )
        raise

    store = get_store()

    # Duplicate check, same phone only: list_by_phone is the
    # single-partition read the /phone key was chosen for. A
    # queue retry of this same message finds its own record
    # and is excluded by id inside find_duplicate, so retries
    # still upsert. If the read fails it raises and the
    # message retries — guessing "not a duplicate" on a failed
    # read is how the patient gets rung twice.
    match = find_duplicate(record, store.list_by_phone(record["phone"]))
    if match is not None:
        record = mark_duplicate(record, match)
        logger.info(
            "ProcessIntake: %s is a %s duplicate of %s "
            "(similarity %s); stored off the callback list",
            record["intake_id"],
            match["match_type"],
            match["duplicate_of"],
            match["similarity"],
        )

    # Upsert, not insert: if this message is a queue retry of
    # one already processed, it overwrites the same record
    # instead of creating a second callback. A store failure
    # raises, so the message retries rather than being deleted
    # with the enquiry unrecorded.
    store.upsert(record)

    if match is None:
        logger.info(
            "ProcessIntake: %s triaged %s -> %s, callback by %s",
            record["intake_id"],
            record["priority"],
            record["route"],
            record["callback_by"],
        )
