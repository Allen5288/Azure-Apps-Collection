"""Tests for shared.config — startup validation.

The rules: every problem is listed at once, a blank counts as
missing, a placeholder from the .example file is rejected, the
endpoint must be https, the time zone must be a real IANA zone,
and the clinic contact must be an Australian mobile when set.
This case sends no SMS, so there is no sender / ACS pair to
check — the reminders case has those, this one does not.
"""

import pytest

from shared.config import validate_config


def _env(**overrides):
    env = {
        "COSMOS_ENDPOINT": "https://localhost:8081/",
        "COSMOS_KEY": "fake-key-for-tests",
        "COSMOS_DATABASE": "physio",
        "COSMOS_CONTAINER": "bookings",
        "WEBSITE_TIME_ZONE": "Australia/Sydney",
    }
    env.update(overrides)
    return env


def test_valid_config_passes():
    validate_config(_env())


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
    env = _env()
    del env["COSMOS_KEY"]
    with pytest.raises(ValueError, match="COSMOS_KEY"):
        validate_config(env)


def test_blank_counts_as_missing():
    with pytest.raises(ValueError, match="COSMOS_KEY is not set"):
        validate_config(_env(COSMOS_KEY="   "))


def test_placeholder_value_from_the_example_file_rejected():
    with pytest.raises(ValueError, match="placeholder"):
        validate_config(_env(COSMOS_KEY="<key from the portal>"))


def test_endpoint_must_be_https():
    with pytest.raises(ValueError, match="https://"):
        validate_config(_env(COSMOS_ENDPOINT="http://localhost:8081/"))


def test_emulator_url_passes():
    # The local Cosmos DB emulator runs on https, so a local
    # https endpoint is fine.
    validate_config(_env(COSMOS_ENDPOINT="https://localhost:8081/"))


def test_missing_or_unknown_time_zone_rejected():
    env = _env()
    del env["WEBSITE_TIME_ZONE"]
    with pytest.raises(ValueError, match="WEBSITE_TIME_ZONE"):
        validate_config(env)
    with pytest.raises(ValueError, match="not a known IANA"):
        validate_config(_env(WEBSITE_TIME_ZONE="Sydney"))


def test_bad_clinic_contact_rejected_unset_contact_allowed():
    with pytest.raises(ValueError, match="CLINIC_CONTACT"):
        validate_config(_env(CLINIC_CONTACT="0412345678"))
    validate_config(_env(CLINIC_CONTACT="+61412345678"))
    validate_config(_env(CLINIC_CONTACT=""))
