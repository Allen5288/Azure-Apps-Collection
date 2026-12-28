"""Sending a reminder text — one place to swap the sender.

The same shape as the finished case's welcome sender
(SendWelcome): by default the reminder is logged (``log``), and a
real SMS sender is swapped in via the REMINDER_SENDER setting.
The timer function calls :func:`send_reminder` and never imports
an SMS provider directly, so the provider can change without
touching the trigger.

The real sender is Azure Communication Services SMS (``acs``,
commit 3). It is built lazily — importing this module never needs
the SDK — from the app settings ``ACS_CONNECTION_STRING`` and
``ACS_SENDER_PHONE``. When the sender is ``acs`` and either
setting is missing, :func:`send_reminder` raises a
``ValueError``: a reminder the clinic thinks was sent but was
only logged is worse than an error, so there is no silent
fallback to logging. A failure inside the SMS client propagates
too — the timer treats it as transient and the runtime retries.
"""

from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)


def _send_log(phone: str, message: str) -> None:
    """Stub sender: logs the reminder. No SMS provider configured."""
    logger.info(
        "Reminder to %s (log sender — no SMS provider configured): %s",
        phone,
        message,
    )


def _get_sms_client(connection_string):
    """Build the Azure Communication Services SMS client.

    The SDK is imported here, not at module level, so importing
    ``shared.sender`` never needs azure-communication-sms
    installed — only the ``acs`` sender path does. Kept as its
    own function so tests can monkeypatch it with a fake client.
    """
    from azure.communication.sms import SmsClient

    return SmsClient.from_connection_string(connection_string)


def _send_acs(phone: str, message: str, client=None) -> None:
    """Send the reminder as a real SMS via Communication Services.

    ``client`` is injectable for tests: pass a fake that records
    the call instead of touching the network. When it is None,
    the client is built from ``ACS_CONNECTION_STRING`` and the
    text is sent from ``ACS_SENDER_PHONE``. Either setting
    missing raises ``ValueError`` — never silently log instead.
    A failure inside the client propagates to the caller.
    """
    from_number = os.environ.get("ACS_SENDER_PHONE", "")
    if not from_number:
        raise ValueError(
            "ACS_SENDER_PHONE is not set — set the ACS-provisioned "
            "number (or REMINDER_SENDER=log) before sending real SMS"
        )
    connection_string = os.environ.get("ACS_CONNECTION_STRING", "")
    if not connection_string:
        raise ValueError(
            "ACS_CONNECTION_STRING is not set — set it (or REMINDER_SENDER=log) "
            "before sending real SMS"
        )
    if client is None:
        client = _get_sms_client(connection_string)
    # SmsClient.send(from_=..., to=..., message=...) — verified
    # against azure-communication-sms 1.1.0. `to` takes one number
    # here; one reminder, one patient, one text.
    client.send(from_=from_number, to=phone, message=message)
    logger.info("Reminder SMS sent to %s via Communication Services", phone)


def send_reminder(phone: str, message: str) -> None:
    """Send the reminder text. One place to swap the sender."""
    sender_name = os.environ.get("REMINDER_SENDER", "log")
    senders = {"log": _send_log, "acs": _send_acs}
    sender = senders.get(sender_name)
    if sender is None:
        raise ValueError(f"Unknown REMINDER_SENDER: {sender_name!r}")
    sender(phone, message)
