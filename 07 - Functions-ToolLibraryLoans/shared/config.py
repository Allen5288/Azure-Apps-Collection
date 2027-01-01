"""Deploy-time configuration validation -- fail before publishing.

Day 5, case close. The runtime fallbacks in this case are
deliberate for a laptop and dangerous in Azure: with no
``COSMOS_*`` settings at all, ``shared/store.py`` keeps loans in
process memory (lost on restart, not shared between instances --
the desk could lend the same drill twice after a restart, and
the 09:00 reminder timer could read an empty store and remind
nobody), and ``REMINDER_SENDER=log`` writes reminders to the
function log, where no member will see them. Both look healthy
from the outside. A wrong ``WEBSITE_TIME_ZONE`` is quieter
still: the timer in ``SendLoanReminders/function.json``
(``0 0 9 * * *``) would fire at 09:00 somewhere else, and
``date.today()`` in the desk endpoints would be the wrong
calendar day near midnight, so a due date could be computed
against a day the library is not on.

``validate_config`` is the pre-deploy gate (run by
``scripts/smoke_check.py``): it checks *every* setting a real
deploy needs and raises one ``ValueError`` listing *all* the
problems at once, so a deploy is fixed in one round of edits
instead of one failure per missing setting. It is deliberately
stricter than the runtime: local development with the in-memory
store and log reminders still works, it just does not pass
this check, because it is not deploy-ready.

Two judgement calls, stated plainly:

- All four ``COSMOS_*`` settings are required here, matching
  ``shared/store.py``: a deploy names the database and container
  it means to use, so the values created in DEPLOY.md Step 2 and
  the values the app reads are compared by a human once, instead
  of a typo quietly aiming at an empty container the desk would
  read as "nothing is on loan".
- A missing or ``log`` reminder sender is a *warning*, not a
  problem (see ``config_warnings``). ``log`` is the only sender
  that exists in this case -- no real email provider is wired
  up -- so requiring a real one would make the case
  undeployable. What a deploy must not do is go out believing
  members are being emailed, so the smoke check prints the
  warning in plain text. An *unknown* sender value is a
  problem, matching ``shared/sender.py``, which raises on it
  rather than silently downgrading to the log.

Pure Python, no Azure imports: testable without an account, a
function host, or any cloud credentials. Values are never echoed
back for secrets -- problems name the variable, and only
non-secret values (endpoint, database, time zone) are quoted.
"""

from __future__ import annotations

import os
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

# Kept in step with shared/sender.py by hand: importing it here
# would tie the gate to the sender module for one tuple, and the
# tests pin both lists to the same value.
KNOWN_SENDERS = ("log",)

# The timer schedule means 09:00 Sydney only under this zone,
# and date.today() is the library's local date only under it
# too, so the zone is part of the feature, not a cosmetic log
# setting.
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
        # shared/store.py raises on a partial set at runtime;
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


def _check_sender(problems: list[str], env: dict) -> None:
    sender = _value(env, "REMINDER_SENDER").lower()
    if sender and sender not in KNOWN_SENDERS:
        problems.append(
            "REMINDER_SENDER must be 'log' (the only sender this "
            f"case has), got {_value(env, 'REMINDER_SENDER')!r} -- "
            "shared/sender.py raises on unknown senders rather "
            "than falling back to logging reminders members "
            "would never receive"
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
            f"09:00 reminder timer and date.today() mean Sydney "
            f"time, got {zone!r}"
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
    _check_sender(problems, env)
    _check_time_zone(problems, env)
    return problems


def config_warnings(env: dict | None = None) -> list[str]:
    """Deployable-but-probably-not-intended settings, as lines.

    Warnings never fail the gate; they exist so a choice with a
    visible consequence is made on purpose. Today there is one:
    reminders going to the function log instead of to members,
    which is the only sender this case has, so a deploy is
    allowed -- but nobody should discover it from a member
    asking why they were never reminded.
    """
    env = os.environ if env is None else env
    warnings: list[str] = []
    sender = _value(env, "REMINDER_SENDER").lower()
    if sender in ("", "log"):
        warnings.append(
            "REMINDER_SENDER is "
            + ("not set" if not sender else "'log'")
            + ": due-soon, overdue and reserved-tool-back "
            "reminders will be written to the function log only "
            "-- members receive no email. That is the only "
            "sender this case has (see DEPLOY.md Step 3); "
            "confirm the desk reads the log each morning, or "
            "wire a real email provider into shared/sender.py "
            "before promising members reminders."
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
