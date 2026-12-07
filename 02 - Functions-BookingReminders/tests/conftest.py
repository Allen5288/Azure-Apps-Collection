"""Make the case folder importable when pytest runs from anywhere.

The function code imports `shared.reminders` as a top-level package, so
the case folder itself has to be on sys.path. This keeps the tests
working whether pytest is run from the case folder or the repo root.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


@pytest.fixture(autouse=True)
def valid_config_env(monkeypatch):
    """Every test runs with a valid configuration in place.

    Each trigger calls shared.config.validate_config() at the
    start of main(), so a test that calls main() needs the
    settings a real local run would have (local.settings.json).
    The values are dummies — Cosmos DB is always faked in the
    wiring tests, so nothing here touches Azure. Tests that
    check validation itself (test_config.py) pass their own
    dict to validate_config, and tests that check a missing
    setting delete the name with monkeypatch, which overrides
    this fixture for that test.
    """
    monkeypatch.setenv("COSMOS_ENDPOINT", "https://localhost:8081/")
    monkeypatch.setenv("COSMOS_KEY", "fake-key-for-tests")
    monkeypatch.setenv("COSMOS_DATABASE", "physio")
    monkeypatch.setenv("COSMOS_CONTAINER", "bookings")
    monkeypatch.setenv("REMINDER_SENDER", "log")
    monkeypatch.setenv("WEBSITE_TIME_ZONE", "Australia/Sydney")
    monkeypatch.delenv("ACS_CONNECTION_STRING", raising=False)
    monkeypatch.delenv("ACS_SENDER_PHONE", raising=False)
    monkeypatch.delenv("CLINIC_CONTACT", raising=False)
