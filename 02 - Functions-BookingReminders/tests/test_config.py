"""Tests for shared/config.py — startup validation.

Pure Python, no Azure needed: validate_config takes a dict, so
each test builds the configuration it wants to check and
asserts on the raised ValueError (or its absence). The tests
also prove the error lists *all* problems at once — one deploy
fix, not one failure per missing setting.
"""

import pytest

from shared.config import validate_config

VALID = {
    "COSMOS_ENDPOINT": "https://physio-cosmos.documents.azure.com:443/",
    "COSMOS_KEY": "fake-key-for-tests",
    "COSMOS_DATABASE": "physio",
    "COSMOS_CONTAINER": "bookings",
    "REMINDER_SENDER": "log",
    "WEBSITE_TIME_ZONE": "Australia/Sydney",
    "CLINIC_CONTACT": "",
}


def test_valid_config_passes():
    validate_config(dict(VALID))


def test_empty_config_lists_every_missing_setting():
    with pytest.raises(ValueError) as excinfo:
        validate_config({})
    message = str(excinfo.value)
    for name in (
        "COSMOS_ENDPOINT",
        "COSMOS_KEY",
        "COSMOS_DATABASE",
        "COSMOS_CONTAINER",
        "WEBSITE_TIME_ZONE",
    ):
        assert name in message


def test_one_missing_setting_still_raises():
    env = dict(VALID)
    del env["COSMOS_KEY"]
    with pytest.raises(ValueError, match="COSMOS_KEY is not set"):
        validate_config(env)


def test_blank_setting_counts_as_missing():
    env = dict(VALID, COSMOS_DATABASE="   ")
    with pytest.raises(ValueError, match="COSMOS_DATABASE is not set"):
        validate_config(env)


def test_placeholder_values_rejected():
    env = dict(VALID, COSMOS_KEY="<key from the portal — never commit the real value>")
    with pytest.raises(ValueError, match="COSMOS_KEY still holds the placeholder"):
        validate_config(env)


def test_endpoint_must_be_https():
    env = dict(VALID, COSMOS_ENDPOINT="http://localhost:8081/")
    with pytest.raises(ValueError, match="must start with https://"):
        validate_config(env)


def test_emulator_endpoint_is_https_and_passes():
    # The Cosmos DB emulator runs on https://localhost:8081 —
    # an https URL, so it passes the shape check.
    env = dict(VALID, COSMOS_ENDPOINT="https://localhost:8081/")
    validate_config(env)


def test_unknown_sender_rejected():
    env = dict(VALID, REMINDER_SENDER="smoke-signal")
    with pytest.raises(ValueError, match="REMINDER_SENDER must be one of log, acs"):
        validate_config(env)


def test_sender_defaults_to_log_when_unset():
    env = dict(VALID)
    del env["REMINDER_SENDER"]
    validate_config(env)


def test_acs_sender_requires_both_settings():
    env = dict(VALID, REMINDER_SENDER="acs")
    with pytest.raises(ValueError) as excinfo:
        validate_config(env)
    message = str(excinfo.value)
    assert "ACS_CONNECTION_STRING is not set" in message
    assert "ACS_SENDER_PHONE is not set" in message


def test_acs_sender_passes_when_both_set():
    env = dict(
        VALID,
        REMINDER_SENDER="acs",
        ACS_CONNECTION_STRING="endpoint=https://example.test/;accesskey=fake",
        ACS_SENDER_PHONE="+61290000000",
    )
    validate_config(env)


def test_acs_sender_phone_must_be_international():
    env = dict(
        VALID,
        REMINDER_SENDER="acs",
        ACS_CONNECTION_STRING="endpoint=https://example.test/;accesskey=fake",
        ACS_SENDER_PHONE="0290000000",
    )
    with pytest.raises(ValueError, match="must be an international number"):
        validate_config(env)


def test_missing_time_zone_rejected():
    env = dict(VALID)
    del env["WEBSITE_TIME_ZONE"]
    with pytest.raises(ValueError, match="WEBSITE_TIME_ZONE is not set"):
        validate_config(env)


def test_unknown_time_zone_rejected():
    env = dict(VALID, WEBSITE_TIME_ZONE="Sydney/Australia")
    with pytest.raises(ValueError, match="not a known time zone"):
        validate_config(env)


def test_bad_clinic_contact_rejected():
    env = dict(VALID, CLINIC_CONTACT="0290000000")
    with pytest.raises(ValueError, match="CLINIC_CONTACT must be an Australian mobile"):
        validate_config(env)


def test_clinic_contact_may_be_unset():
    env = dict(VALID, CLINIC_CONTACT="")
    validate_config(env)


def test_validate_config_reads_os_environ_by_default(monkeypatch):
    for name, value in VALID.items():
        monkeypatch.setenv(name, value)
    validate_config()


def test_validate_config_reads_os_environ_missing(monkeypatch):
    for name in VALID:
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ValueError, match="COSMOS_ENDPOINT is not set"):
        validate_config()
