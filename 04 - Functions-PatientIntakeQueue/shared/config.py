"""Deploy-time configuration validation — fail before publishing.

Day 5. Until now a missing setting only surfaced when the code
first used it, and the worst case in this case is quiet: with no
Cosmos settings at all, ``shared/store.py`` falls back to
in-memory storage with a log warning. That is right on a laptop
and wrong in Azure, where enquiries would vanish on the next
restart while the form kept returning 202.

``validate_config`` is the pre-deploy gate (run by
``scripts/smoke_check.py``): it checks *every* setting a real
deploy needs and raises one ``ValueError`` listing *all* the
problems at once, so a deploy is fixed in one round of edits
instead of one failure per missing setting. It is deliberately
stricter than the runtime fallbacks — local development with
Azurite and the in-memory store still works, it just does not
pass this check, because it is not deploy-ready.

Pure Python, no Azure imports: testable without an account, a
function host, or any cloud credentials.
"""

from __future__ import annotations

import os
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Every setting a deployed copy of this case reads. The queue
# connection is the function app's own storage account, so there
# is no separate queue secret to forget.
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

# Callback-by times are Sydney business hours, computed in
# shared/intake.py. A host running on another zone would not
# change those, but its logs and any future timer would drift
# from the clinic's clock, so the deploy pins it.
EXPECTED_TIME_ZONE = "Australia/Sydney"


def _is_placeholder(value: str) -> bool:
    """True when a value is still template text from the
    ``.example`` file (``<account>``, ``<key from the portal
    ...>``) rather than a real setting."""
    return "<" in value or ">" in value


def _check_storage(problems: list[str], env: dict) -> None:
    value = env.get("AzureWebJobsStorage", "").strip()
    if not value or _is_placeholder(value):
        return  # already reported by the REQUIRED loop
    if value.lower().startswith("usedevelopmentstorage"):
        problems.append(
            "AzureWebJobsStorage is UseDevelopmentStorage=true "
            "(Azurite) — a deploy needs the real storage account "
            "connection string, or the queue triggers have no queue"
        )


def _check_runtime(problems: list[str], env: dict) -> None:
    value = env.get("FUNCTIONS_WORKER_RUNTIME", "").strip()
    if value and value != "python":
        problems.append(
            f"FUNCTIONS_WORKER_RUNTIME must be 'python', got {value!r}"
        )


def _check_cosmos(problems: list[str], env: dict) -> None:
    present = [n for n in COSMOS_SETTINGS if env.get(n, "").strip()]
    if present and len(present) != len(COSMOS_SETTINGS):
        # shared/store.py raises on partial config at runtime;
        # naming it here moves that failure to before publish.
        missing = [n for n in COSMOS_SETTINGS if n not in present]
        problems.append(
            "Partial Cosmos configuration; missing: "
            + ", ".join(missing)
            + " (partial settings raise at runtime instead of "
            "falling back to in-memory storage)"
        )
    endpoint = env.get("COSMOS_ENDPOINT", "").strip()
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
        value = env.get(name, "").strip()
        if value and not _is_placeholder(value) and " " in value:
            problems.append(f"{name} must not contain spaces, got {value!r}")


def _check_time_zone(problems: list[str], env: dict) -> None:
    zone = env.get("WEBSITE_TIME_ZONE", "").strip()
    if not zone:
        return  # already reported by the REQUIRED loop
    try:
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError):
        problems.append(f"WEBSITE_TIME_ZONE is not a known time zone: {zone!r}")
        return
    if zone != EXPECTED_TIME_ZONE:
        problems.append(
            f"WEBSITE_TIME_ZONE must be {EXPECTED_TIME_ZONE} for "
            f"this clinic, got {zone!r}"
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
        value = env.get(name, "").strip()
        if not value:
            problems.append(f"{name} is not set")
        elif _is_placeholder(value):
            problems.append(
                f"{name} still holds a placeholder from "
                "local.settings.json.example"
            )

    _check_storage(problems, env)
    _check_runtime(problems, env)
    _check_cosmos(problems, env)
    _check_time_zone(problems, env)
    return problems


def validate_config(env: dict | None = None) -> None:
    """Raise ``ValueError`` listing every problem, or return None.

    ``env`` defaults to ``os.environ``; pass a dict in tests.
    """
    problems = config_problems(env)
    if problems:
        raise ValueError(
            "Invalid configuration:\n"
            + "\n".join(f"  - {problem}" for problem in problems)
        )
