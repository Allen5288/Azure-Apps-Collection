"""Deploy-time configuration validation -- fail before publishing.

Day 5. The runtime fallbacks in this case are deliberate for a
laptop and dangerous in Azure: with no ``COSMOS_*`` settings at
all, ``shared/store.py`` keeps orders in process memory (lost on
restart, not shared between instances -- the 15:00 bake sheet
could read an empty store and tell the bakers to bake nothing),
and with no ``NOTIFY_*`` settings the bake sheet and the cutoff
reminders go to the function log, where no baker or cafe will
see them. Both look healthy from the outside. A wrong
``WEBSITE_TIME_ZONE`` is quieter still: the timers in
``CutoffReminder/function.json`` (``0 0 12 * * 1-6``) and
``BakeSheet/function.json`` (``0 0 15 * * 1-6``) would fire at
12:00 and 15:00 somewhere else, so the reminder could land after
the 14:00 cutoff it exists to beat.

``validate_config`` is the pre-deploy gate (run by
``scripts/smoke_check.py``): it checks *every* setting a real
deploy needs and raises one ``ValueError`` listing *all* the
problems at once, so a deploy is fixed in one round of edits
instead of one failure per missing setting. It is deliberately
stricter than the runtime: local development with the in-memory
store and log notification still works, it just does not pass
this check, because it is not deploy-ready.

Two judgement calls, stated plainly:

- All four ``COSMOS_*`` settings are required here, matching
  ``shared/store.py``: a deploy names the database and container
  it means to use, so the values created in DEPLOY.md Step 2 and
  the values the app reads are compared by a human once, instead
  of a typo quietly aiming at an empty container the bake sheet
  would read as "no orders today".
- A missing or ``log`` notification channel is a *warning*, not
  a problem (see ``config_warnings``). A bakery that prints the
  bake sheet from the function log by habit may deploy that way
  on purpose; what it must not do is deploy that way by
  accident, so the smoke check prints the warning in plain text.
  A half-configured channel (webhook with no URL, URL with no
  channel, an unknown channel, a non-https URL) is a problem,
  matching ``shared/notify.py``, which raises on those shapes.

Pure Python, no Azure imports: testable without an account, a
function host, or any cloud credentials. Values are never echoed
back for secrets -- problems name the variable, and only
non-secret values (endpoint, database, time zone) are quoted.
"""

from __future__ import annotations

import os
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Every setting a deployed copy of this case must have. The
# storage connection is the function app's own storage account
# (the timer's schedule state lives there), so there is no
# separate storage secret to forget.
REQUIRED = (
    "AzureWebJobsStorage",
    "FUNCTIONS_WORKER_RUNTIME",
    "COSMOS_ENDPOINT",
    "COSMOS_KEY",
    "COSMOS_DATABASE",
    "COSMOS_CONTAINER",
    "WEBSITE_TIME_ZONE",
)

COSMOS_SETTINGS = (
    "COSMOS_ENDPOINT",
    "COSMOS_KEY",
    "COSMOS_DATABASE",
    "COSMOS_CONTAINER",
)

NOTIFY_SETTINGS = ("NOTIFY_CHANNEL", "NOTIFY_WEBHOOK_URL")

# The timer schedules mean 12:00 / 15:00 Sydney only under this
# zone; the reminder must land before the 14:00 cutoff and the
# sheet an hour after it, so the zone is part of the feature,
# not a cosmetic log setting.
EXPECTED_TIME_ZONE = "Australia/Sydney"


def _value(env: dict, name: str) -> str:
    return (env.get(name) or "").strip()


def _is_placeholder(value: str) -> bool:
    """True when a value is still template text from the
    ``.example`` file (``<key from the portal ...>``) rather
    than a real setting."""
    return "<" in value or ">" in value


def _check_storage(problems: list[str], env: dict) -> None:
    value = _value(env, "AzureWebJobsStorage")
    if not value or _is_placeholder(value):
        return  # already reported by the REQUIRED loop
    if value.lower().startswith("usedevelopmentstorage"):
        problems.append(
            "AzureWebJobsStorage is UseDevelopmentStorage=true "
            "(local emulator) -- a deploy needs the real storage "
            "account connection string, or the timer trigger has "
            "nowhere to keep its schedule state"
        )


def _check_runtime(problems: list[str], env: dict) -> None:
    value = _value(env, "FUNCTIONS_WORKER_RUNTIME")
    if value and value != "python":
        problems.append(
            f"FUNCTIONS_WORKER_RUNTIME must be 'python', got {value!r}"
        )


def _check_cosmos(problems: list[str], env: dict) -> None:
    present = [n for n in COSMOS_SETTINGS if _value(env, n)]
    if present and len(present) != len(COSMOS_SETTINGS):
        # shared/store.py raises on a partial pair at runtime;
        # naming it here moves that failure to before publish.
        missing = [n for n in COSMOS_SETTINGS if n not in present]
        problems.append(
            "Partial Cosmos configuration; missing: "
            + ", ".join(missing)
            + " (a deploy names all four, so the database and "
            "container created at deployment are the ones the "
            "app reads -- see DEPLOY.md Step 2)"
        )
    endpoint = _value(env, "COSMOS_ENDPOINT")
    if endpoint and not _is_placeholder(endpoint):
        if not endpoint.startswith("https://"):
            problems.append(
                f"COSMOS_ENDPOINT must start with https://, got {endpoint!r}"
            )
        elif ".documents.azure.com" not in endpoint:
            problems.append(
                "COSMOS_ENDPOINT does not look like a Cosmos DB "
                f"endpoint (no .documents.azure.com): {endpoint!r}"
            )
    for name in ("COSMOS_DATABASE", "COSMOS_CONTAINER"):
        value = _value(env, name)
        if value and not _is_placeholder(value) and " " in value:
            problems.append(f"{name} must not contain spaces, got {value!r}")


def _check_notify(problems: list[str], env: dict) -> None:
    channel = _value(env, "NOTIFY_CHANNEL").casefold()
    url = _value(env, "NOTIFY_WEBHOOK_URL")
    if channel and channel not in ("log", "webhook"):
        problems.append(
            "NOTIFY_CHANNEL must be 'log' or 'webhook', "
            f"got {_value(env, 'NOTIFY_CHANNEL')!r}"
        )
        return
    if channel == "webhook" and not url:
        problems.append(
            "NOTIFY_CHANNEL=webhook requires NOTIFY_WEBHOOK_URL "
            "(shared/notify.py raises on this shape at runtime)"
        )
    if url and channel != "webhook":
        problems.append(
            "NOTIFY_WEBHOOK_URL is set but NOTIFY_CHANNEL is not "
            "'webhook'; refusing to guess the channel"
        )
    if url and not _is_placeholder(url):
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.netloc:
            # The URL itself is not quoted: webhook URLs commonly
            # carry a secret token in the path.
            problems.append(
                "NOTIFY_WEBHOOK_URL must be an https:// URL with a host"
            )
    if url and _is_placeholder(url):
        problems.append(
            "NOTIFY_WEBHOOK_URL still holds a placeholder from "
            "local.settings.example.json"
        )


def _check_time_zone(problems: list[str], env: dict) -> None:
    zone = _value(env, "WEBSITE_TIME_ZONE")
    if not zone:
        return  # already reported by the REQUIRED loop
    try:
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError):
        problems.append(
            f"WEBSITE_TIME_ZONE is not a known time zone: {zone!r}"
        )
        return
    if zone != EXPECTED_TIME_ZONE:
        problems.append(
            f"WEBSITE_TIME_ZONE must be {EXPECTED_TIME_ZONE} so the "
            f"12:00 reminder and 15:00 bake sheet mean Sydney time, got {zone!r}"
        )


def config_problems(env: dict | None = None) -> list[str]:
    """Every deploy-readiness problem in ``env``, as plain lines.

    An empty list means the settings are deploy-ready. Split out
    from ``validate_config`` so the smoke check and tests can
    inspect the list without catching an exception.
    """
    env = os.environ if env is None else env
    problems: list[str] = []

    for name in REQUIRED:
        value = _value(env, name)
        if not value:
            problems.append(f"{name} is not set")
        elif _is_placeholder(value):
            problems.append(
                f"{name} still holds a placeholder from "
                "local.settings.example.json"
            )

    _check_storage(problems, env)
    _check_runtime(problems, env)
    _check_cosmos(problems, env)
    _check_notify(problems, env)
    _check_time_zone(problems, env)
    return problems


def config_warnings(env: dict | None = None) -> list[str]:
    """Deployable-but-probably-not-intended settings, as lines.

    Warnings never fail the gate; they exist so a choice with a
    visible consequence is made on purpose. Today there is one:
    the bake sheet and cutoff reminders going to the function
    log instead of to the bakers and cafes, which is only safe
    if someone reads the log and relays the sheet by habit.
    """
    env = os.environ if env is None else env
    warnings: list[str] = []
    channel = _value(env, "NOTIFY_CHANNEL").casefold()
    if channel in ("", "log"):
        warnings.append(
            "NOTIFY_CHANNEL is "
            + ("not set" if not channel else "'log'")
            + ": the bake sheet and cutoff reminders will be "
            "written to the function log only -- the bakers get "
            "no sheet and cafes get no reminder. Set "
            "NOTIFY_CHANNEL=webhook with an https "
            "NOTIFY_WEBHOOK_URL (DEPLOY.md Step 3), or confirm "
            "someone relays the sheet from the log every day."
        )
    return warnings


def validate_config(env: dict | None = None) -> None:
    """Raise ``ValueError`` listing every problem, or return None.

    ``env`` defaults to ``os.environ``; pass a dict in tests.
    Warnings (``config_warnings``) do not raise.
    """
    problems = config_problems(env)
    if problems:
        raise ValueError(
            "Invalid configuration:\n"
            + "\n".join(f"  - {problem}" for problem in problems)
        )
