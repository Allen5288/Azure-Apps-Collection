"""Sending a reminder text — one place to swap the sender.

The same shape as the finished case's welcome sender
(SendWelcome): by default the reminder is logged (``log``), and a
real SMS sender is swapped in via the REMINDER_SENDER setting.
The timer function calls :func:`send_reminder` and never imports
an SMS provider directly, so the provider can change without
touching the trigger — the real sender (Azure Communication
Services SMS) lands in commit 3, and this file is where it plugs
in.
"""

from __future__ import annotations

import logging
import os


def _send_log(phone: str, message: str) -> None:
    """Stub sender: logs the reminder. No SMS provider configured."""
    logging.info(
        "Reminder to %s (log sender — no SMS provider configured): %s",
        phone,
        message,
    )


def send_reminder(phone: str, message: str) -> None:
    """Send the reminder text. One place to swap the sender."""
    sender_name = os.environ.get("REMINDER_SENDER", "log")
    senders = {"log": _send_log}
    sender = senders.get(sender_name)
    if sender is None:
        raise ValueError(f"Unknown REMINDER_SENDER: {sender_name!r}")
    sender(phone, message)
