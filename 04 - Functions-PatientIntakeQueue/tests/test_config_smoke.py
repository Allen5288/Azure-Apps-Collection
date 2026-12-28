"""Day 5: deploy-time config validation + the smoke check.

The config tests pin the deploy gate: every problem listed at
once, placeholders and local-only values rejected, a complete
real configuration accepted. The smoke tests run the offline
dry run and the script's exit codes — no Azure anywhere.
"""

import importlib.util
import json
import os

import pytest
from shared.config import config_problems, validate_config

CASE_ROOT = os.path.join(os.path.dirname(__file__), "..")


def _good_env():
    return {
        "AzureWebJobsStorage": (
            "DefaultEndpointsProtocol=https;AccountName=physiointakest;"
            "AccountKey=fake-for-tests;EndpointSuffix=core.windows.net"
        ),
        "FUNCTIONS_WORKER_RUNTIME": "python",
        "COSMOS_ENDPOINT": "https://physio-cosmos.documents.azure.com:443/",
        "COSMOS_KEY": "fake-key-for-tests",
        "COSMOS_DATABASE": "physio",
        "COSMOS_CONTAINER": "patient-intakes",
        "WEBSITE_TIME_ZONE": "Australia/Sydney",
    }


def _smoke_module():
    path = os.path.join(CASE_ROOT, "scripts", "smoke_check.py")
    spec = importlib.util.spec_from_file_location("smoke_check", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- config validation ---------------------------------------------


@pytest.fixture(autouse=True)
def _isolate_env():
    snapshot = os.environ.copy()
    try:
        yield
    finally:
        for key in list(os.environ.keys()):
            if key not in snapshot:
                os.environ.pop(key, None)
        for key, val in snapshot.items():
            os.environ[key] = val

def test_complete_real_config_passes():
    assert config_problems(_good_env()) == []
    assert validate_config(_good_env()) is None


def test_empty_env_lists_every_missing_setting_at_once():
    problems = config_problems({})
    joined = "\n".join(problems)
    for name in (
        "AzureWebJobsStorage",
        "FUNCTIONS_WORKER_RUNTIME",
        "COSMOS_ENDPOINT",
        "COSMOS_KEY",
        "COSMOS_DATABASE",
        "COSMOS_CONTAINER",
        "WEBSITE_TIME_ZONE",
    ):
        assert f"{name} is not set" in joined
    with pytest.raises(ValueError, match="Invalid configuration"):
        validate_config({})


def test_example_placeholders_are_rejected():
    env = _good_env()
    env["COSMOS_ENDPOINT"] = "https://<account>.documents.azure.com:443/"
    env["COSMOS_KEY"] = "<key from the portal — never commit the real value>"
    problems = config_problems(env)
    assert any("COSMOS_ENDPOINT still holds a placeholder" in p for p in problems)
    assert any("COSMOS_KEY still holds a placeholder" in p for p in problems)


def test_azurite_storage_is_not_deploy_ready():
    env = _good_env()
    env["AzureWebJobsStorage"] = "UseDevelopmentStorage=true"
    problems = config_problems(env)
    assert any("UseDevelopmentStorage" in p for p in problems)


def test_partial_cosmos_is_named():
    env = _good_env()
    del env["COSMOS_KEY"]
    del env["COSMOS_CONTAINER"]
    problems = config_problems(env)
    assert any(
        "Partial Cosmos configuration; missing: COSMOS_KEY, COSMOS_CONTAINER" in p
        for p in problems
    )


def test_no_cosmos_at_all_is_not_deploy_ready():
    # Locally this falls back to in-memory storage; for a deploy
    # it must fail, or enquiries vanish on restart.
    env = _good_env()
    for name in list(env):
        if name.startswith("COSMOS_"):
            del env[name]
    problems = config_problems(env)
    assert sum("is not set" in p for p in problems) == 4


def test_endpoint_shape_is_checked():
    env = _good_env()
    env["COSMOS_ENDPOINT"] = "http://physio-cosmos.documents.azure.com:443/"
    assert any("must start with https://" in p for p in config_problems(env))
    env["COSMOS_ENDPOINT"] = "https://example.com/"
    assert any("does not look like a Cosmos DB" in p for p in config_problems(env))


def test_wrong_runtime_and_time_zone_are_rejected():
    env = _good_env()
    env["FUNCTIONS_WORKER_RUNTIME"] = "node"
    env["WEBSITE_TIME_ZONE"] = "UTC"
    problems = config_problems(env)
    assert any("FUNCTIONS_WORKER_RUNTIME must be 'python'" in p for p in problems)
    assert any("WEBSITE_TIME_ZONE must be Australia/Sydney" in p for p in problems)


def test_unknown_time_zone_is_rejected():
    env = _good_env()
    env["WEBSITE_TIME_ZONE"] = "Australia/Nowhere"
    assert any("not a known time zone" in p for p in config_problems(env))


def test_database_and_container_names_must_not_have_spaces():
    env = _good_env()
    env["COSMOS_CONTAINER"] = "patient intakes"
    assert any(
        "COSMOS_CONTAINER must not contain spaces" in p
        for p in config_problems(env)
    )


# --- smoke check ----------------------------------------------------


def test_smoke_dry_run_end_to_end():
    smoke = _smoke_module()
    detail = smoke._dry_run()
    assert "urgent" in detail
    assert "duplicate" in detail


def test_smoke_main_passes_with_deploy_ready_settings(tmp_path, monkeypatch):
    smoke = _smoke_module()
    for name in _good_env():
        monkeypatch.delenv(name, raising=False)
    settings = tmp_path / "local.settings.json"
    settings.write_text(
        json.dumps({"IsEncrypted": False, "Values": _good_env()}),
        encoding="utf-8",
    )
    assert smoke.main(["--settings", str(settings)]) == 0


def test_smoke_main_fails_on_template_settings(tmp_path, monkeypatch):
    # The .example file as-is: Azurite + placeholders. The dry
    # run still passes, but the deploy gate must fail the script.
    smoke = _smoke_module()
    for name in _good_env():
        monkeypatch.delenv(name, raising=False)
    settings = tmp_path / "local.settings.json"
    settings.write_text(
        json.dumps(
            {
                "IsEncrypted": False,
                "Values": {
                    "AzureWebJobsStorage": "UseDevelopmentStorage=true",
                    "FUNCTIONS_WORKER_RUNTIME": "python",
                    "COSMOS_ENDPOINT": "https://<account>.documents.azure.com:443/",
                    "COSMOS_KEY": "<key from the portal>",
                    "COSMOS_DATABASE": "physio",
                    "COSMOS_CONTAINER": "patient-intakes",
                    "WEBSITE_TIME_ZONE": "Australia/Sydney",
                },
            }
        ),
        encoding="utf-8",
    )
    assert smoke.main(["--settings", str(settings)]) == 1


def test_smoke_load_settings_never_overrides_environment(tmp_path, monkeypatch):
    smoke = _smoke_module()
    monkeypatch.setenv("COSMOS_DATABASE", "from-environment")
    monkeypatch.delenv("COSMOS_CONTAINER", raising=False)
    settings = tmp_path / "local.settings.json"
    settings.write_text(
        json.dumps(
            {
                "Values": {
                    "COSMOS_DATABASE": "from-file",
                    "COSMOS_CONTAINER": "patient-intakes",
                }
            }
        ),
        encoding="utf-8",
    )
    loaded = smoke.load_settings(str(settings))
    assert loaded == ["COSMOS_CONTAINER"]
    assert os.environ["COSMOS_DATABASE"] == "from-environment"
