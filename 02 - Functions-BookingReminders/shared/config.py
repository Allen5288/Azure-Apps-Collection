"""Startup configuration validation — fail fast, list everything.

Every function in this case reads its settings from the
environment (``local.settings.json`` locally, app settings in
Azure). Until this commit, a missing setting only surfaced
when the code first used it: a missing ``COSMOS_KEY`` failed
the first Cosmos call, and a missing ``ACS_CONNECTION_STRING``
failed at 17:00, when the timer tried to send the day's
reminders — the worst possible moment to discover a typo.

``validate_config`` is called at the start of each trigger's
``main`` (timer and HTTP alike), before any I/O. It checks
*every* setting and raises one ``ValueError`` listing *all*
the problems at once, so a deploy is fixed in one round of
edits instead of one failure per missing setting. A bad deploy
fails loudly in the log on its first run instead of silently
skipping reminders for a day.

Pure Python — no Azure imports, so it is testable without a
Cosmos DB account, a function host, or any cloud credentials.
"""

from __future__ import annotations

import os
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from shared.reminders import SENDABLE_PHONE_RE

# The settings every trigger needs, whatever it does.
REQUIRED = ("COSMOS_ENDPOINT", "COSMOS_KEY", "COSMOS_DATABASE", "COSMOS_CONTAINER")

# The timer runs on UTC unless this is set — 17:00 UTC would
# text patients at 4am Sydney time in summer. The date is
# computed from the Sydney clock in code, so the window would
# still be tomorrow's appointments, but at the wrong hour.
# Required, not optional: a reminder at 4am is a bug, not a
# degraded mode.
TIME_ZONE_SETTING = "WEBSITE_TIME_ZONE"

SENDERS = ("log", "acs")


def _is_placeholder(value: str) -> bool:
    """True when a value is still the template text from the
    ``.example`` file, not a real setting — ``<key from the
    portal ...>`` is not a key, it is a reminder to fill one in.
    """
    return value.strip().startswith("<")


def _check_endpoint(problems: list[str], env: dict) -> None:
    # Missing / placeholder values are already reported by the
    # REQUIRED loop above; this only checks the shape of a value
    # that was actually supplied.
    endpoint = env.get("COSMOS_ENDPOINT", "").strip()
    if not endpoint or _is_placeholder(endpoint):
        return
    if not endpoint.startswith("https://"):
        problems.append(
            f"COSMOS_ENDPOINT must start with https://, got {endpoint!r}"
        )


def _check_sender(problems: list[str], env: dict) -> None:
    sender = env.get("REMINDER_SENDER", "log").strip()
    if sender not in SENDERS:
        problems.append(
            f"REMINDER_SENDER must be one of {', '.join(SENDERS)}, got {sender!r}"
        )
        return
    if sender != "acs":
        return
    # Real SMS: both settings are required, and missing either
    # one must fail here — never fall back to logging, or the
    # clinic thinks a text went out that never did (the same
    # rule shared/sender.py enforces at send time; this check
    # moves the failure to startup, where it is seen sooner).
    for name in ("ACS_CONNECTION_STRING", "ACS_SENDER_PHONE"):
        value = env.get(name, "").strip()
        if not value:
            problems.append(
                f"{name} is not set — it is required when REMINDER_SENDER=acs"
            )
        elif _is_placeholder(value):
            problems.append(
                f"{name} still holds the placeholder from "
                "local.settings.json.example"
            )
    phone = env.get("ACS_SENDER_PHONE", "").strip()
    if phone and not phone.startswith("+"):
        problems.append(
            f"ACS_SENDER_PHONE must be an international number "
            f"starting with '+', got {phone!r}"
        )


def _check_contact(problems: list[str], env: dict) -> None:
    contact = env.get("CLINIC_CONTACT", "").strip()
    if contact and not SENDABLE_PHONE_RE.match(contact):
        problems.append(
            "CLINIC_CONTACT must be an Australian mobile "
            f"(+614...), got {contact!r} — a wrong number in a "
            "reminder sends patients to a stranger"
        )


def _check_time_zone(problems: list[str], env: dict) -> None:
    zone = env.get(TIME_ZONE_SETTING, "").strip()
    if not zone:
        problems.append(
            f"{TIME_ZONE_SETTING} is not set — without it the "
            "timers run on UTC and reminders go out at the wrong "
            "hour (set it to Australia/Sydney)"
        )
        return
    try:
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError):
        problems.append(
            f"{TIME_ZONE_SETTING} is not a known time zone: {zone!r}"
        )


def validate_config(env: dict | None = None) -> None:
    """Check every setting this case needs; raise listing all problems.

    ``env`` defaults to ``os.environ``. Pass a dict in tests to
    check a configuration without touching the process
    environment. Returns ``None`` when the configuration is
    usable; raises ``ValueError`` with one line per problem
    otherwise, so a deploy is fixed in one round, not one
    failure per missing setting.
    """
    env = os.environ if env is None else env
    problems: list[str] = []

    for name in REQUIRED:
        value = env.get(name, "").strip()
        if not value:
            problems.append(f"{name} is not set")
        elif _is_placeholder(value):
            problems.append(
                f"{name} still holds the placeholder from "
                "local.settings.json.example"
            )

    _check_endpoint(problems, env)
    _check_time_zone(problems, env)
    _check_sender(problems, env)
    _check_contact(problems, env)

    if problems:
        raise ValueError(
            "Invalid configuration:\n" + "\n".join(f"  - {p}" for p in problems)
        )
