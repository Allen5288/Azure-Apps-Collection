"""Day 5: deploy-time config gate and the offline smoke dry run.

The gate is stricter than the runtime on purpose: settings that
run fine on a laptop (in-memory store, log reminders, emulator
storage) must not pass as deploy-ready, because in Azure they
lose loans, remind nobody, or fire the 09:00 timer in the
wrong zone. Each test names one way a deploy can look healthy
while being wrong.
"""

import importlib.util
import os

import pytest

from shared.config import (
    KNOWN_SENDERS as CONFIG_KNOWN_SENDERS,
    config_problems,
    config_warnings,
    validate_config,
)
from shared.sender import KNOWN_SENDERS as SENDER_KNOWN_SENDERS

CASE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

GOOD_ENV = {
    "AzureWebJobsStorage": (
        "DefaultEndpointsProtocol=https;AccountName=toollibraryst;"
        "AccountKey=not-a-real-key;EndpointSuffix=core.windows.net"
    ),
    "FUNCTIONS_WORKER_RUNTIME": "python",
    "COSMOS_ENDPOINT": "https://tool-library.documents.azure.com:443/",
    "COSMOS_KEY": "not-a-real-key",
    "COSMOS_DATABASE": "tool-library",
    "COSMOS_CONTAINER": "loans",
    "WEBSITE_TIME_ZONE": "Australia/Sydney",
    "REMINDER_SENDER": "log",
}


def _problems(**overrides):
    env = {**GOOD_ENV, **overrides}
    return config_problems(env)


def _load_smoke():
    path = os.path.join(CASE_ROOT, "scripts", "smoke_check.py")
    spec = importlib.util.spec_from_file_location("smoke_check", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_good_env_is_deploy_ready():
    assert config_problems(GOOD_ENV) == []
    assert validate_config(GOOD_ENV) is None


def test_every_missing_setting_is_named_at_once():
    problems = config_problems({})
    text = "\n".join(problems)
    for name in ("AzureWebJobsStorage", "FUNCTIONS_WORKER_RUNTIME",
                 "COSMOS_ENDPOINT", "COSMOS_KEY", "COSMOS_DATABASE",
                 "COSMOS_CONTAINER", "WEBSITE_TIME_ZONE"):
        assert f"{name} is not set" in text


def test_local_example_shape_fails_the_gate():
    # The .example file's shape: emulator storage, blank Cosmos
    # values, log sender. Fine on a laptop, not deploy-ready.
    problems = _problems(
        AzureWebJobsStorage="UseDevelopmentStorage=true",
        COSMOS_ENDPOINT="", COSMOS_KEY="",
        COSMOS_DATABASE="", COSMOS_CONTAINER="")
    text = "\n".join(problems)
    assert "UseDevelopmentStorage" in text
    assert "COSMOS_ENDPOINT is not set" in text


def test_partial_cosmos_names_the_missing_settings():
    problems = _problems(COSMOS_KEY="", COSMOS_CONTAINER="")
    assert any("Partial Cosmos" in p and "COSMOS_KEY" in p
               and "COSMOS_CONTAINER" in p for p in problems)


def test_placeholder_values_are_problems_not_settings():
    problems = _problems(COSMOS_KEY="<key from the portal>")
    assert any("COSMOS_KEY still holds a placeholder" in p
               for p in problems)


def test_cosmos_endpoint_must_be_https_cosmos():
    assert any("must start with https://" in p for p in
               _problems(COSMOS_ENDPOINT="http://x.documents.azure.com/"))
    assert any("does not look like a Cosmos DB endpoint" in p for p in
               _problems(COSMOS_ENDPOINT="https://example.org/"))


def test_database_and_container_must_not_contain_spaces():
    problems = _problems(COSMOS_DATABASE="tool library",
                         COSMOS_CONTAINER="loan docs")
    assert any("COSMOS_DATABASE must not contain spaces" in p
               for p in problems)
    assert any("COSMOS_CONTAINER must not contain spaces" in p
               for p in problems)


def test_wrong_runtime_and_time_zone_are_problems():
    assert any("FUNCTIONS_WORKER_RUNTIME must be 'python'" in p
               for p in _problems(FUNCTIONS_WORKER_RUNTIME="node"))
    assert any("must be Australia/Sydney" in p
               for p in _problems(WEBSITE_TIME_ZONE="UTC"))
    assert any("not a known time zone" in p
               for p in _problems(WEBSITE_TIME_ZONE="Sydney/Australia"))


def test_unknown_sender_is_a_problem_not_a_fallback():
    problems = _problems(REMINDER_SENDER="smtp")
    assert any("REMINDER_SENDER must be 'log'" in p for p in problems)


def test_log_sender_warns_but_does_not_fail():
    # Log is the only sender this case has, so it deploys -- but
    # never silently: the warning says members get no email.
    assert config_problems(GOOD_ENV) == []
    warnings = config_warnings(GOOD_ENV)
    assert len(warnings) == 1
    assert "members receive no email" in warnings[0]
    unset = {k: v for k, v in GOOD_ENV.items() if k != "REMINDER_SENDER"}
    assert "not set" in config_warnings(unset)[0]


def test_known_senders_match_the_sender_module():
    # config.py keeps its own copy of the tuple; pin them equal
    # so the gate and the runtime cannot drift apart.
    assert CONFIG_KNOWN_SENDERS == SENDER_KNOWN_SENDERS


def test_secrets_are_never_quoted_back():
    problems = _problems(WEBSITE_TIME_ZONE="UTC",
                         COSMOS_ENDPOINT="https://example.org/")
    text = "\n".join(problems)
    assert GOOD_ENV["COSMOS_KEY"] not in text
    assert "not-a-real-key" not in text


def test_validate_config_raises_one_error_listing_all():
    with pytest.raises(ValueError) as caught:
        validate_config({})
    message = str(caught.value)
    assert message.startswith("Invalid configuration:")
    assert message.count("  - ") >= 7


def test_smoke_dry_run_covers_the_loan_week():
    smoke = _load_smoke()
    detail = smoke._dry_run()
    assert "due-soon reminder sent once" in detail
    assert "head of queue borrows" in detail
    assert "damaged sander quarantined" in detail


def test_smoke_main_fails_on_example_settings(tmp_path, monkeypatch):
    # A settings file copied from the template and not filled in
    # must fail the smoke check, naming the config gate -- while
    # the offline dry run itself still passes.
    for name in list(os.environ):
        if name.startswith("COSMOS_") or name in (
                "AzureWebJobsStorage", "FUNCTIONS_WORKER_RUNTIME",
                "WEBSITE_TIME_ZONE", "REMINDER_SENDER"):
            monkeypatch.delenv(name, raising=False)
    settings = tmp_path / "local.settings.json"
    settings.write_text(
        '{"IsEncrypted": false, "Values": {'
        '"AzureWebJobsStorage": "UseDevelopmentStorage=true",'
        '"FUNCTIONS_WORKER_RUNTIME": "python",'
        '"WEBSITE_TIME_ZONE": "Australia/Sydney",'
        '"COSMOS_ENDPOINT": "", "COSMOS_KEY": "",'
        '"COSMOS_DATABASE": "", "COSMOS_CONTAINER": "",'
        '"REMINDER_SENDER": "log"}}',
        encoding="utf-8")
    smoke = _load_smoke()
    assert smoke.main(["--settings", str(settings)]) == 1
