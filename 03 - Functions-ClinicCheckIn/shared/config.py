"""Startup configuration validation — fail fast, list everything.

Every function in this case reads its settings from the
environment (``local.settings.json`` locally, app settings in
Azure). A missing setting that only surfaces when the code
first uses it fails at the worst moment — a missing
``COSMOS_KEY`` fails the first check-in of the day, in front
of a patient standing at the desk.

``validate_config`` is called at the start of each trigger's
``main``, before any I/O. It checks *every* setting and raises
one ``ValueError`` listing *all* the problems at once, so a
deploy is fixed in one round of edits instead of one failure
per missing setting.

This case needs less than the reminders case: it sends no SMS,
so there is no ``REMINDER_SENDER`` / ACS pair to check. What
it checks: the four Cosmos settings present (and not still the
``<...>`` placeholder from the ``.example`` file), the endpoint
an ``https://`` URL, ``WEBSITE_TIME_ZONE`` set to a real IANA
zone (the timers in the later commits run on it — a missing
one means they run on UTC), and ``CLINIC_CONTACT`` an
Australian mobile when it is set.

Pure Python — no Azure imports, so it is testable without a
Cosmos DB account, a function host, or any cloud credentials.
"""

from __future__ import annotations

import os
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# The settings every trigger needs, whatever it does.
REQUIRED = ("COSMOS_ENDPOINT", "COSMOS_KEY", "COSMOS_DATABASE", "COSMOS_CONTAINER")

# The timers in the later commits run on this zone — a missing
# one means they run on UTC. Required, not optional: a report
# at the wrong hour is a bug, not a degraded mode.
TIME_ZONE_SETTING = "WEBSITE_TIME_ZONE"

# Same rule as the reminders case: the clinic confirms by text,
# so only a +61 mobile can be a contact number.
CONTACT_RE = re.compile(r"^\+614\d{8}$")


def _is_placeholder(value: str) -> bool:
    """True when a value is still the template text from the
    ``.example`` file, not a real setting — ``<key from the
    portal ...>`` is not a key, it is a reminder to fill one in.
    """
    return value.strip().startswith("<")


def validate_config(env: dict | None = None) -> None:
    """Raise ValueError listing every configuration problem.

    ``env`` defaults to the real environment. A dict can be
    passed instead, which is how the tests drive it — no
    environment mutation needed.
    """
    if env is None:
        env = dict(os.environ)
    problems: list[str] = []

    for name in REQUIRED:
        value = env.get(name, "")
        if not value or not str(value).strip():
            problems.append(f"{name} is not set")
        elif _is_placeholder(str(value)):
            problems.append(
                f"{name} still has the placeholder value from "
                "local.settings.json.example — fill in the real value"
            )

    endpoint = str(env.get("COSMOS_ENDPOINT", "")).strip()
    if endpoint and not _is_placeholder(endpoint):
        if not endpoint.startswith("https://"):
            problems.append(
                "COSMOS_ENDPOINT must be an https:// URL, got "
                f"{endpoint!r}"
            )

    zone = str(env.get(TIME_ZONE_SETTING, "")).strip()
    if not zone:
        problems.append(f"{TIME_ZONE_SETTING} is not set")
    else:
        try:
            ZoneInfo(zone)
        except ZoneInfoNotFoundError:
            problems.append(
                f"{TIME_ZONE_SETTING} {zone!r} is not a known IANA "
                "time zone"
            )

    contact = str(env.get("CLINIC_CONTACT", "")).strip()
    if contact and not CONTACT_RE.match(contact):
        problems.append(
            "CLINIC_CONTACT must be an Australian mobile "
            "(+614xxxxxxxx), got "
            f"{contact!r}"
        )

    if problems:
        raise ValueError(
            "invalid configuration: " + "; ".join(problems)
        )
