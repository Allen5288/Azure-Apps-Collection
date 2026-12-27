"""Day 5: deploy-time config validation + the smoke dry run.

The gate is stricter than the runtime on purpose: settings
that run happily on a laptop (in-memory store, log
notification, emulator storage) must not pass as deploy-ready,
because in Azure each of those fails quietly -- orders lost on
restart and an empty bake sheet, a sheet and reminders nobody
sees, 12:00 / 15:00 timers firing in the wrong time zone. Every problem is listed at once, and
no secret value is ever echoed back.
"""

import importlib.util
import os
import tempfile

import pytest

from shared.config import config_problems, config_warnings, validate_config

CASE_ROOT = os.path.join(os.path.dirname(__file__), "..")


def deploy_ready_env(**overrides):
    env = {
        "AzureWebJobsStorage": (
            "DefaultEndpointsProtocol=https;AccountName=bakeryordersst;"
            "AccountKey=not-a-real-key;EndpointSuffix=core.windows.net"
        ),
        "FUNCTIONS_WORKER_RUNTIME": "python",
        "COSMOS_ENDPOINT": "https://bakery-cosmos.documents.azure.com:443/",
        "COSMOS_KEY": "not-a-real-key",
        "COSMOS_DATABASE": "bakery-orders",
        "COSMOS_CONTAINER": "orders",
        "WEBSITE_TIME_ZONE": "Australia/Sydney",
        "NOTIFY_CHANNEL": "webhook",
        "NOTIFY_WEBHOOK_URL": "https://hooks.example.invalid/bakers",
    }
    env.update(overrides)
    return env


def test_deploy_ready_settings_pass_with_no_warnings():
    env = deploy_ready_env()
    assert config_problems(env) == []
    assert config_warnings(env) == []
    validate_config(env)  # must not raise


def test_empty_settings_list_every_missing_setting_at_once():
    problems = config_problems({})
    text = "\n".join(problems)
    for name in (
        "AzureWebJobsStorage", "FUNCTIONS_WORKER_RUNTIME",
        "COSMOS_ENDPOINT", "COSMOS_KEY", "COSMOS_DATABASE",
        "COSMOS_CONTAINER", "WEBSITE_TIME_ZONE",
    ):
        assert f"{name} is not set" in text
    with pytest.raises(ValueError, match="COSMOS_ENDPOINT is not set"):
        validate_config({})


def test_example_template_values_fail_as_placeholders():
    env = deploy_ready_env(
        COSMOS_KEY="<key from the Cosmos DB portal blade>",
        NOTIFY_WEBHOOK_URL="<staff webhook url>",
    )
    text = "\n".join(config_problems(env))
    assert "COSMOS_KEY still holds a placeholder" in text
    assert "NOTIFY_WEBHOOK_URL still holds a placeholder" in text


def test_emulator_storage_is_not_deploy_ready():
    env = deploy_ready_env(AzureWebJobsStorage="UseDevelopmentStorage=true")
    assert any("UseDevelopmentStorage" in p for p in config_problems(env))


def test_partial_cosmos_names_the_missing_settings():
    # Endpoint + key alone is partial configuration: the runtime
    # raises on it, and the deploy gate names it before publish.
    env = deploy_ready_env(COSMOS_DATABASE="", COSMOS_CONTAINER="")
    text = "\n".join(config_problems(env))
    assert "Partial Cosmos configuration" in text
    assert "COSMOS_DATABASE" in text
    assert "COSMOS_CONTAINER" in text


def test_cosmos_endpoint_must_be_an_https_cosmos_url():
    env = deploy_ready_env(COSMOS_ENDPOINT="http://example.invalid/")
    assert any("must start with https://" in p for p in config_problems(env))
    env = deploy_ready_env(COSMOS_ENDPOINT="https://example.invalid/")
    assert any("documents.azure.com" in p for p in config_problems(env))


def test_wrong_time_zone_fails_because_the_timer_would_drift():
    env = deploy_ready_env(WEBSITE_TIME_ZONE="UTC")
    text = "\n".join(config_problems(env))
    assert "Australia/Sydney" in text
    assert "12:00" in text and "15:00" in text
    env = deploy_ready_env(WEBSITE_TIME_ZONE="Not/AZone")
    assert any("not a known time zone" in p for p in config_problems(env))


def test_half_configured_notify_channel_is_a_problem():
    env = deploy_ready_env(NOTIFY_WEBHOOK_URL="")
    assert any(
        "requires NOTIFY_WEBHOOK_URL" in p for p in config_problems(env)
    )
    env = deploy_ready_env(NOTIFY_CHANNEL="")
    assert any("refusing to guess" in p for p in config_problems(env))
    env = deploy_ready_env(NOTIFY_CHANNEL="email")
    assert any("must be 'log' or 'webhook'" in p for p in config_problems(env))
    env = deploy_ready_env(
        NOTIFY_WEBHOOK_URL="http://hooks.example.invalid/staff"
    )
    assert any("https:// URL" in p for p in config_problems(env))


def test_log_notification_warns_but_does_not_fail():
    for channel in ("", "log"):
        env = deploy_ready_env(NOTIFY_CHANNEL=channel, NOTIFY_WEBHOOK_URL="")
        assert config_problems(env) == []
        warnings = config_warnings(env)
        assert len(warnings) == 1
        assert "bakers get" in warnings[0]
        validate_config(env)  # warnings never raise


def test_problems_never_echo_secret_values():
    env = deploy_ready_env(
        COSMOS_KEY="<secret-key-value>",
        NOTIFY_WEBHOOK_URL="https://hooks.example.invalid/secret-token",
        NOTIFY_CHANNEL="",
    )
    text = "\n".join(config_problems(env))
    assert "secret-key-value" not in text
    assert "secret-token" not in text


def _load_smoke_check():
    path = os.path.join(CASE_ROOT, "scripts", "smoke_check.py")
    spec = importlib.util.spec_from_file_location("smoke_check", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_smoke_dry_run_covers_the_whole_case_offline():
    detail = _load_smoke_check()._dry_run()
    assert "reminded once" in detail
    assert "bake sheet sent once" in detail
    assert "lookup by id + date" in detail


def test_smoke_main_fails_on_unfilled_settings(monkeypatch):
    # A settings file copied from the .example template and not
    # filled in is expected to fail, naming the settings.
    names = [
        name for name in list(os.environ)
        if name.startswith(("COSMOS_", "NOTIFY_")) or name in (
            "AzureWebJobsStorage", "FUNCTIONS_WORKER_RUNTIME",
            "WEBSITE_TIME_ZONE",
        )
    ]
    for name in names:
        monkeypatch.delenv(name, raising=False)
    loaded_names = (
        "AzureWebJobsStorage", "FUNCTIONS_WORKER_RUNTIME",
        "WEBSITE_TIME_ZONE", "COSMOS_ENDPOINT", "COSMOS_KEY",
        "COSMOS_DATABASE", "COSMOS_CONTAINER",
        "NOTIFY_CHANNEL", "NOTIFY_WEBHOOK_URL",
    )
    try:
        with tempfile.TemporaryDirectory() as folder:
            settings = os.path.join(folder, "local.settings.json")
            with open(settings, "w", encoding="utf-8") as handle:
                handle.write(
                    '{"Values": {"AzureWebJobsStorage": '
                    '"UseDevelopmentStorage=true", '
                    '"FUNCTIONS_WORKER_RUNTIME": "python", '
                    '"WEBSITE_TIME_ZONE": "Australia/Sydney", '
                    '"COSMOS_ENDPOINT": "", "COSMOS_KEY": "", '
                    '"COSMOS_DATABASE": "", "COSMOS_CONTAINER": "", '
                    '"NOTIFY_CHANNEL": "", "NOTIFY_WEBHOOK_URL": ""}}'
                )
            smoke = _load_smoke_check()
            assert smoke.main(["--settings", settings]) == 1
    finally:
        # load_settings writes into os.environ; do not leak the
        # template values into other test modules.
        for name in loaded_names:
            os.environ.pop(name, None)
