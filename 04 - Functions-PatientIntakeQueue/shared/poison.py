"""Poison-queue report — what got stuck, and why.

Day 3: a message that fails ``ProcessIntake`` five times
(``maxDequeueCount`` in ``host.json``) is moved by the runtime
to ``patient-intake-poison``. That keeps the enquiry from being
dropped, but a queue nobody looks at is only a slower way to
lose it. This module reads that queue back and explains each
message in front-desk terms.

Two deliberate limits:

- **Peek only.** The report uses ``peek_messages``, which does
  not dequeue, hide or delete anything and does not change the
  dequeue count. Looking at the report can never consume the
  evidence or lose an enquiry. Azure peeks at most 32 messages
  per call, so the report says when it may be truncated rather
  than pretending to be the whole queue.
- **No automatic replay.** A message that validates cleanly
  now probably failed on something transient downstream (for
  example the store), but replaying it without checking
  ``IntakeStatus`` first could ring the patient twice, and
  replaying a message that still cannot validate just poisons
  it again. Replay stays a manual, deliberate step after the
  cause is fixed; this report is what tells the desk there is
  something to act on.

The "why" is not guessed from the raw text: each message is run
back through the same parser ``ProcessIntake`` uses
(``shared.intake.parse_queue_message``), so the reason in the
report is the reason it would fail again today. The report
carries who to ring (name, phone, intake id) but not the
health reason or email — the desk needs to action the enquiry,
not read it in a queue listing.
"""

from __future__ import annotations

import json
import logging
import os
from collections import Counter
from datetime import UTC, datetime

logger = logging.getLogger(__name__)

POISON_QUEUE_NAME = "patient-intake-poison"

# Azure Queue Storage peeks at most 32 messages in one call.
MAX_PEEK = 32

# Parser error prefixes from shared.intake.parse_queue_message,
# mapped to a stable category the desk (and any alerting built
# on this later) can group by. Anything else the parser rejects
# is a form that no longer validates.
_CATEGORY_BY_PREFIX = (
    ("queue message is not valid JSON", "not_json"),
    ("queue message must be a JSON object", "not_object"),
    ("unsupported message version", "unsupported_version"),
    ("queue message has no intake_id", "missing_intake_id"),
)


def _default_parser():
    # Lazy, like the Cosmos import in shared/store.py: this
    # module stays importable (and testable with an injected
    # parser) without the rest of the case on the path.
    from shared.intake import parse_queue_message

    return parse_queue_message


def _best_effort_identity(content) -> dict:
    """Who the enquiry was from, read without trusting it.

    A poison message may be malformed, so every field is
    optional and type-checked. The health reason and email are
    deliberately left out of the report.
    """
    identity = {
        "intake_id": None,
        "submitted_at": None,
        "name": None,
        "phone": None,
    }
    try:
        envelope = json.loads(content)
    except (TypeError, ValueError):
        return identity
    if not isinstance(envelope, dict):
        return identity
    for field in ("intake_id", "submitted_at"):
        value = envelope.get(field)
        if isinstance(value, str) and value.strip():
            identity[field] = value.strip()
    intake = envelope.get("intake")
    if isinstance(intake, dict):
        for field in ("name", "phone"):
            value = intake.get(field)
            if isinstance(value, str) and value.strip():
                identity[field] = value.strip()
    return identity


def diagnose_message(content, parse_message=None) -> dict:
    """Explain one poison message: category plus plain detail."""
    if isinstance(content, (bytes, bytearray)):
        # The parser accepts bytes; identity extraction wants
        # text, and undecodable bytes are themselves the story.
        try:
            content = bytes(content).decode("utf-8")
        except UnicodeDecodeError:
            return {
                "category": "not_json",
                "detail": "queue message is not valid UTF-8 JSON",
                **_best_effort_identity(None),
            }
    parse = parse_message or _default_parser()
    try:
        parse(content)
    except ValueError as exc:
        detail = str(exc)
        category = next(
            (
                name
                for prefix, name in _CATEGORY_BY_PREFIX
                if detail.startswith(prefix)
            ),
            "invalid_intake",
        )
        return {
            "category": category,
            "detail": detail,
            **_best_effort_identity(content),
        }
    return {
        "category": "parses_cleanly",
        "detail": (
            "Message validates now, so the original failure was "
            "likely transient or downstream (for example the "
            "store). Check IntakeStatus before replaying, so "
            "the patient is not rung twice."
        ),
        **_best_effort_identity(content),
    }


def _field(message, name, default=None):
    if isinstance(message, dict):
        return message.get(name, default)
    return getattr(message, name, default)


def _iso(value):
    if value is None or isinstance(value, str):
        return value
    isoformat = getattr(value, "isoformat", None)
    return isoformat() if callable(isoformat) else str(value)


def build_report(
    messages,
    *,
    generated_at: datetime,
    approximate_message_count=None,
    parse_message=None,
    note: str | None = None,
) -> dict:
    """Shape peeked messages into the report the endpoint returns."""
    items = []
    for message in messages:
        content = _field(message, "content")
        if content is None:
            content = _field(message, "body", "")
        items.append(
            {
                "message_id": _field(message, "id"),
                "dequeue_count": _field(message, "dequeue_count"),
                "inserted_on": _iso(_field(message, "inserted_on")),
                "expires_on": _iso(_field(message, "expires_on")),
                **diagnose_message(content, parse_message=parse_message),
            }
        )
    by_category = dict(sorted(Counter(i["category"] for i in items).items()))
    # Truncated means "there may be more than this page": the
    # approximate count says so, or a full 32-message page came
    # back and no count was available to rule it out.
    truncated = (
        approximate_message_count is not None
        and approximate_message_count > len(items)
    ) or (approximate_message_count is None and len(items) >= MAX_PEEK)
    report = {
        "queue": POISON_QUEUE_NAME,
        "generated_at": generated_at.astimezone(UTC).isoformat(),
        "peeked_count": len(items),
        "approximate_message_count": approximate_message_count,
        "truncated": truncated,
        "action_required": bool(items),
        "by_category": by_category,
        "items": items,
    }
    if note:
        report["note"] = note
    return report


def get_poison_queue_client(env: dict | None = None):
    """Queue client for the poison queue, from app settings.

    Uses ``AzureWebJobsStorage`` — the same connection the
    triggers already use, so day 3 adds no new secret. Missing
    configuration raises naming the setting (never its value);
    there is no in-memory fallback for a queue report, because
    an empty-looking report would hide stuck enquiries.
    """
    env = os.environ if env is None else env
    connection_string = (env.get("AzureWebJobsStorage") or "").strip()
    if not connection_string:
        raise ValueError(
            "AzureWebJobsStorage is not set; cannot read the poison queue"
        )
    # Lazy import: azure-storage-queue is a runtime dependency
    # in Azure, not something local tests should require.
    from azure.storage.queue import QueueClient

    return QueueClient.from_connection_string(
        connection_string, POISON_QUEUE_NAME
    )


def _is_not_found(exc: Exception) -> bool:
    # Matched by name/status instead of importing azure.core at
    # module level, so tests can raise a same-shaped fake.
    return type(exc).__name__ == "ResourceNotFoundError" or (
        getattr(exc, "status_code", None) == 404
    )


def fetch_poison_report(
    client=None,
    env: dict | None = None,
    *,
    limit: int = MAX_PEEK,
    generated_at: datetime | None = None,
    parse_message=None,
) -> dict:
    """Peek the poison queue and build the report. Read-only."""
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ValueError("limit must be a whole number from 1 to 32")
    if not 1 <= limit <= MAX_PEEK:
        raise ValueError("limit must be a whole number from 1 to 32")
    generated_at = generated_at or datetime.now(UTC)
    client = client if client is not None else get_poison_queue_client(env)
    try:
        # Peek, never receive: the messages stay exactly where
        # they are, visible and with their dequeue counts
        # unchanged, until someone deliberately replays or
        # deletes them.
        messages = list(client.peek_messages(max_messages=limit))
        properties = client.get_queue_properties()
        approximate = getattr(properties, "approximate_message_count", None)
    except Exception as exc:
        if not _is_not_found(exc):
            raise
        # The runtime creates the poison queue when the first
        # message lands in it. Before that, "no queue" is the
        # healthy state, not an error to page anyone over.
        logger.info(
            "PoisonReport: %s does not exist yet; nothing has poisoned",
            POISON_QUEUE_NAME,
        )
        return build_report(
            [],
            generated_at=generated_at,
            approximate_message_count=0,
            parse_message=parse_message,
            note=(
                "The poison queue does not exist yet, which means "
                "no intake message has exhausted its retries."
            ),
        )
    return build_report(
        messages,
        generated_at=generated_at,
        approximate_message_count=approximate,
        parse_message=parse_message,
    )
