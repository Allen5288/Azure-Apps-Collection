"""Sending a reminder email -- one place to swap the sender.

The timer (SendLoanReminders) calls :func:`send_message` and never
imports a mail provider directly, so the provider can change without
touching the trigger or the reminder rules.

By default the sender is ``log``: the message is written to the
function log and nothing reaches the member. That is the honest
state of this case today -- no mail provider is configured yet, and
choosing one (and where its credentials live) is a deployment
decision for day 5. A log line must never be mistaken for a sent
email, so the log sender says so in every line it writes, and
:func:`validate_sender_config` warns once per run while it is in
use.

Any other ``REMINDER_SENDER`` value raises instead of falling back
to logging: a deployment that believes it configured a real sender
but typo'd the name must fail loudly, not quietly log reminders
members never receive.
"""

import logging
import os

logger = logging.getLogger(__name__)

# The only sender that exists so far. A real provider joins this
# tuple when it is wired up; until then naming one is a config
# error, not a silent downgrade to the log.
KNOWN_SENDERS = ("log",)


def sender_name(env=None):
    """The configured sender name, ``log`` when unset or blank."""
    env = os.environ if env is None else env
    return (env.get("REMINDER_SENDER") or "log").strip().lower() or "log"


def validate_sender_config(env=None):
    """Fail fast on an unknown sender, before any claim or send.

    Called at the start of a reminder run so a bad setting surfaces
    in the log on that run -- and, importantly, before the run
    claims any send-once keys it then cannot honour.
    """
    name = sender_name(env)
    if name not in KNOWN_SENDERS:
        raise ValueError(
            f"Unknown REMINDER_SENDER: {name!r}. Known senders: "
            + ", ".join(KNOWN_SENDERS)
            + ". No real email provider is configured yet, so "
            "refusing to fall back to logging reminders members "
            "would never receive."
        )
    if name == "log":
        logger.warning(
            "REMINDER_SENDER=log: reminders are written to the "
            "function log only and do not reach members."
        )
    return name


def send_message(to, subject, body, env=None):
    """Send one reminder email through the configured sender."""
    validate_sender_config(env)
    # Only the log sender exists (see module docstring); the branch
    # is where a real provider slots in without callers changing.
    logger.info(
        "Reminder email to %s (log sender -- no email provider "
        "configured, member does not receive this): %s\n%s",
        to, subject, body,
    )
