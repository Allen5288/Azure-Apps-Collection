"""Tests for shared.sender — the log stub and the real ACS SMS sender.

No Azure needed: the ACS sender is tested with a fake client that
records the call and never touches the network. The real
``SmsClient.send`` signature (``send(from_=..., to=..., message=...)``)
was verified against the installed azure-communication-sms 1.1.0.
"""

import os
import sys

import pytest

CASE_ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.abspath(CASE_ROOT))

from shared import sender  # noqa: E402


class FakeSmsClient:
    """Stands in for SmsClient: records every send, sends nothing."""

    def __init__(self, fail_with=None):
        self.calls = []
        self.fail_with = fail_with

    def send(self, from_, to, message, **kwargs):
        self.calls.append({"from_": from_, "to": to, "message": message})
        if self.fail_with is not None:
            raise self.fail_with
        return []


@pytest.fixture(autouse=True)
def clean_sender_env(monkeypatch):
    """Each test starts with no sender settings at all."""
    for name in ("REMINDER_SENDER", "ACS_CONNECTION_STRING", "ACS_SENDER_PHONE"):
        monkeypatch.delenv(name, raising=False)


def test_default_sender_is_log(monkeypatch):
    """No REMINDER_SENDER set: the reminder is logged, no ACS env needed."""
    calls = []
    monkeypatch.setattr(sender, "_send_log", lambda p, m: calls.append((p, m)))
    sender.send_reminder("+61412345678", "hi Alex")
    assert calls == [("+61412345678", "hi Alex")]


def test_unknown_sender_raises(monkeypatch):
    monkeypatch.setenv("REMINDER_SENDER", "smoke-signal")
    with pytest.raises(ValueError, match="Unknown REMINDER_SENDER"):
        sender.send_reminder("+61412345678", "hello")


def test_acs_sender_sends_with_fake_client(monkeypatch):
    """REMINDER_SENDER=acs with a fake client: the right phone, the
    right message, sent from the configured ACS number."""
    monkeypatch.setenv("REMINDER_SENDER", "acs")
    monkeypatch.setenv("ACS_CONNECTION_STRING", "endpoint=https://example.test/;accesskey=fake")
    monkeypatch.setenv("ACS_SENDER_PHONE", "+61290000000")
    client = FakeSmsClient()
    monkeypatch.setattr(sender, "_get_sms_client", lambda conn: client)

    sender.send_reminder("+61412345678", "Hi Alex, reminder tomorrow 10:30am")

    assert len(client.calls) == 1
    call = client.calls[0]
    assert call["from_"] == "+61290000000"
    assert call["to"] == "+61412345678"
    assert call["message"] == "Hi Alex, reminder tomorrow 10:30am"


def test_acs_without_connection_string_raises(monkeypatch):
    """ACS sender with no ACS_CONNECTION_STRING: fail loudly, never
    fall back to logging a reminder the clinic thinks was sent."""
    monkeypatch.setenv("REMINDER_SENDER", "acs")
    monkeypatch.setenv("ACS_SENDER_PHONE", "+61290000000")
    client = FakeSmsClient()
    monkeypatch.setattr(sender, "_get_sms_client", lambda conn: client)
    with pytest.raises(ValueError, match="ACS_CONNECTION_STRING"):
        sender.send_reminder("+61412345678", "hello")
    assert client.calls == []


def test_acs_without_sender_phone_raises(monkeypatch):
    """ACS sender with no ACS_SENDER_PHONE: fail loudly."""
    monkeypatch.setenv("REMINDER_SENDER", "acs")
    monkeypatch.setenv("ACS_CONNECTION_STRING", "endpoint=https://example.test/;accesskey=fake")
    client = FakeSmsClient()
    monkeypatch.setattr(sender, "_get_sms_client", lambda conn: client)
    with pytest.raises(ValueError, match="ACS_SENDER_PHONE"):
        sender.send_reminder("+61412345678", "hello")
    assert client.calls == []


def test_acs_client_failure_propagates(monkeypatch):
    """A failure inside the SMS client propagates — the timer treats
    it as transient and the runtime retries, instead of marking
    the reminder sent."""
    monkeypatch.setenv("REMINDER_SENDER", "acs")
    monkeypatch.setenv("ACS_CONNECTION_STRING", "endpoint=https://example.test/;accesskey=fake")
    monkeypatch.setenv("ACS_SENDER_PHONE", "+61290000000")
    client = FakeSmsClient(fail_with=RuntimeError("ACS unavailable"))
    monkeypatch.setattr(sender, "_get_sms_client", lambda conn: client)
    with pytest.raises(RuntimeError, match="ACS unavailable"):
        sender.send_reminder("+61412345678", "hello")
    assert len(client.calls) == 1
