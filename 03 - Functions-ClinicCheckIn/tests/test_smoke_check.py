"""Tests for scripts/smoke_check.py — the pre-deploy check.

The smoke script is not a package (it is run as
``python scripts/smoke_check.py``), so it is loaded by path.
Its dry run uses the same pure rules the triggers call, so
these tests need no Azure either — the point of the script is
that it proves the case end to end before anything is
published, and the point of these tests is that the script
itself cannot silently stop proving it.
"""

import importlib.util
import json
import os

_SMOKE_PATH = os.path.join(
    os.path.dirname(__file__), "..", "scripts", "smoke_check.py"
)
_spec = importlib.util.spec_from_file_location("smoke_check", _SMOKE_PATH)
smoke_check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(smoke_check)


def _write_settings(tmp_path, values):
    path = tmp_path / "local.settings.json"
    path.write_text(json.dumps({"Values": values}), encoding="utf-8")
    return str(path)


def test_load_settings_fills_missing_names(tmp_path, monkeypatch):
    monkeypatch.delenv("COSMOS_DATABASE", raising=False)
    path = _write_settings(tmp_path, {"COSMOS_DATABASE": "physio"})
    loaded = smoke_check.load_settings(path)
    assert loaded == ["COSMOS_DATABASE"]
    assert os.environ["COSMOS_DATABASE"] == "physio"


def test_load_settings_environment_wins_over_file(tmp_path, monkeypatch):
    # CI injects secrets through the environment; a stale file
    # on disk must never override them.
    monkeypatch.setenv("COSMOS_DATABASE", "from-environment")
    path = _write_settings(tmp_path, {"COSMOS_DATABASE": "from-file"})
    assert smoke_check.load_settings(path) == []
    assert os.environ["COSMOS_DATABASE"] == "from-environment"


def test_load_settings_missing_file_loads_nothing(tmp_path):
    missing = str(tmp_path / "no-such-settings.json")
    assert smoke_check.load_settings(missing) == []


def test_dry_run_checks_in_and_claims_offline():
    detail = smoke_check._dry_run()
    assert "checked in early" in detail
    assert "claimed" in detail
    assert "no Azure touched" in detail


def test_main_passes_with_valid_config(tmp_path, capsys):
    # conftest puts a valid configuration in the environment,
    # so an empty settings file is enough here.
    path = _write_settings(tmp_path, {})
    assert smoke_check.main(["--settings", path]) == 0
    out = capsys.readouterr().out
    assert "PASS  configuration valid" in out
    assert "All checks passed" in out


def test_main_fails_when_config_is_missing(tmp_path, monkeypatch, capsys):
    for name in (
        "COSMOS_ENDPOINT",
        "COSMOS_KEY",
        "COSMOS_DATABASE",
        "COSMOS_CONTAINER",
        "WEBSITE_TIME_ZONE",
    ):
        monkeypatch.delenv(name, raising=False)
    path = _write_settings(tmp_path, {})
    assert smoke_check.main(["--settings", path]) == 1
    out = capsys.readouterr().out
    assert "FAIL  configuration valid" in out
    # The dry run itself still passes — a settings problem is
    # reported as a settings problem, not as broken rules.
    assert "PASS  dry run" in out

