"""Poison-queue report tests for day 3.

No Azure: the queue client is a fake with the two read methods
the report uses (``peek_messages`` and
``get_queue_properties``), and it fails the test if anything
tries to receive or delete a message — the report must be
read-only. Diagnosis is exercised both with an injected parser
(the category mapping) and, where the case package is present,
against the real ``parse_queue_message`` the trigger uses.
"""

import importlib.util
import json
import os
import sys
import types
from datetime import datetime, timezone

import pytest

from shared.poison import (
    MAX_PEEK,
    build_report,
    diagnose_message,
    fetch_poison_report,
    get_poison_queue_client,
)

CASE_ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.abspath(CASE_ROOT))

NOW = datetime(2026, 12, 16, 0, 0, tzinfo=timezone.utc)

ENVELOPE = {
    "version": 1,
    "intake_id": "intake-abc123",
    "submitted_at": "2026-12-15T23:00:00+00:00",
    "idempotency_key": "abc123",
    "intake": {
        "name": "Alex Chen",
        "phone": "+61412345678",
        "email": "alex@example.com",
        "reason": "Lower back pain after gardening",
        "pain_score": 4,
        "preferred_days": ["mon"],
        "consent": True,
    },
}


def _raising(message):
    def parse(content):
        raise ValueError(message)

    return parse


def _accepting(content):
    return json.loads(content)


class FakeMessage:
    def __init__(self, content, message_id="msg-1", dequeue_count=5):
        self.content = content
        self.id = message_id
        self.dequeue_count = dequeue_count
        self.inserted_on = datetime(2026, 12, 15, 23, 5, tzinfo=timezone.utc)
        self.expires_on = datetime(2026, 12, 22, 23, 5, tzinfo=timezone.utc)


class FakeQueueClient:
    """Peek + properties only. Receive/delete are tripwires."""

    def __init__(self, messages, approximate=None):
        self._messages = messages
        self._approximate = (
            len(messages) if approximate is None else approximate
        )
        self.peek_limits = []

    def peek_messages(self, max_messages=None):
        self.peek_limits.append(max_messages)
        return self._messages[:max_messages]

    def get_queue_properties(self):
        return types.SimpleNamespace(
            approximate_message_count=self._approximate
        )

    def receive_messages(self, *args, **kwargs):  # pragma: no cover
        raise AssertionError("report must peek, never receive")

    def delete_message(self, *args, **kwargs):  # pragma: no cover
        raise AssertionError("report must never delete")


def test_diagnose_not_json_and_not_object():
    bad = diagnose_message(
        "{not json",
        parse_message=_raising("queue message is not valid JSON"),
    )
    assert bad["category"] == "not_json"
    assert bad["intake_id"] is None

    not_object = diagnose_message(
        "[1, 2]",
        parse_message=_raising("queue message must be a JSON object"),
    )
    assert not_object["category"] == "not_object"


def test_diagnose_unsupported_version_keeps_identity():
    content = json.dumps({**ENVELOPE, "version": 99})
    result = diagnose_message(
        content,
        parse_message=_raising("unsupported message version 99"),
    )
    assert result["category"] == "unsupported_version"
    assert result["intake_id"] == "intake-abc123"
    assert result["name"] == "Alex Chen"
    assert result["phone"] == "+61412345678"


def test_diagnose_invalid_intake_uses_parser_reason():
    result = diagnose_message(
        json.dumps(ENVELOPE),
        parse_message=_raising(
            "consent is required before the clinic can call back"
        ),
    )
    assert result["category"] == "invalid_intake"
    assert "consent" in result["detail"]


def test_diagnose_parses_cleanly_suggests_transient_failure():
    result = diagnose_message(
        json.dumps(ENVELOPE), parse_message=_accepting
    )
    assert result["category"] == "parses_cleanly"
    assert "IntakeStatus" in result["detail"]


def test_diagnose_undecodable_bytes():
    result = diagnose_message(b"\xff\xfe", parse_message=_accepting)
    assert result["category"] == "not_json"


def test_report_summarises_and_hides_health_detail():
    messages = [
        FakeMessage(json.dumps(ENVELOPE), "msg-1"),
        FakeMessage("{not json", "msg-2"),
    ]

    def parse(content):
        if content.startswith("{not"):
            raise ValueError("queue message is not valid JSON")
        return json.loads(content)

    report = build_report(
        messages,
        generated_at=NOW,
        approximate_message_count=2,
        parse_message=parse,
    )
    assert report["queue"] == "patient-intake-poison"
    assert report["peeked_count"] == 2
    assert report["action_required"] is True
    assert report["truncated"] is False
    assert report["by_category"] == {"not_json": 1, "parses_cleanly": 1}
    first = report["items"][0]
    assert first["message_id"] == "msg-1"
    assert first["dequeue_count"] == 5
    assert first["inserted_on"].startswith("2026-12-15")
    # Who to ring, yes; the health reason and email, no.
    assert first["phone"] == "+61412345678"
    assert "reason" not in first
    assert "email" not in first
    assert "gardening" not in json.dumps(report)


def test_report_flags_truncation_from_approximate_count():
    report = build_report(
        [FakeMessage(json.dumps(ENVELOPE))],
        generated_at=NOW,
        approximate_message_count=40,
        parse_message=_accepting,
    )
    assert report["truncated"] is True
    assert report["approximate_message_count"] == 40


def test_empty_report_is_the_healthy_state():
    report = build_report(
        [], generated_at=NOW, approximate_message_count=0
    )
    assert report["action_required"] is False
    assert report["items"] == []
    assert report["by_category"] == {}


def test_fetch_peeks_with_limit_and_never_receives():
    client = FakeQueueClient(
        [FakeMessage(json.dumps(ENVELOPE))], approximate=1
    )
    report = fetch_poison_report(
        client=client,
        limit=10,
        generated_at=NOW,
        parse_message=_accepting,
    )
    assert client.peek_limits == [10]
    assert report["peeked_count"] == 1


def test_fetch_rejects_out_of_range_limit():
    client = FakeQueueClient([])
    for bad in (0, MAX_PEEK + 1, True, "10"):
        with pytest.raises(ValueError, match="limit"):
            fetch_poison_report(client=client, limit=bad)


def test_fetch_missing_queue_is_empty_report_not_error():
    class ResourceNotFoundError(Exception):
        status_code = 404

    class MissingQueueClient:
        def peek_messages(self, max_messages=None):
            raise ResourceNotFoundError("queue does not exist")

    report = fetch_poison_report(
        client=MissingQueueClient(), generated_at=NOW
    )
    assert report["peeked_count"] == 0
    assert report["action_required"] is False
    assert "does not exist yet" in report["note"]


def test_fetch_other_storage_errors_propagate():
    class BrokenClient:
        def peek_messages(self, max_messages=None):
            raise RuntimeError("storage unavailable")

    with pytest.raises(RuntimeError, match="storage unavailable"):
        fetch_poison_report(client=BrokenClient(), generated_at=NOW)


def test_client_requires_connection_setting():
    with pytest.raises(ValueError, match="AzureWebJobsStorage"):
        get_poison_queue_client({})


def test_real_parser_diagnoses_a_stuck_message():
    intake = pytest.importorskip("shared.intake")
    stuck = {
        **ENVELOPE,
        "intake": {**ENVELOPE["intake"], "consent": False},
    }
    result = diagnose_message(
        json.dumps(stuck), parse_message=intake.parse_queue_message
    )
    assert result["category"] == "invalid_intake"
    assert "consent" in result["detail"]

    clean = diagnose_message(
        json.dumps(ENVELOPE), parse_message=intake.parse_queue_message
    )
    assert clean["category"] == "parses_cleanly"


# --- Endpoint wiring -------------------------------------------------


def _install_azure_stub_if_needed():
    try:
        import azure.functions  # noqa: F401

        return
    except ImportError:
        pass

    class HttpResponse:
        def __init__(self, body=None, status_code=200, mimetype=None):
            self._body = (body or "").encode()
            self.status_code = status_code
            self.mimetype = mimetype

        def get_body(self):
            return self._body

    class HttpRequest:
        def __init__(self, params=None):
            self.params = params or {}

    azure = types.ModuleType("azure")
    functions = types.ModuleType("azure.functions")
    functions.HttpResponse = HttpResponse
    functions.HttpRequest = HttpRequest
    azure.functions = functions
    sys.modules.setdefault("azure", azure)
    sys.modules["azure.functions"] = functions


def _load_endpoint():
    _install_azure_stub_if_needed()
    spec = importlib.util.spec_from_file_location(
        "poison_report", os.path.join(CASE_ROOT, "PoisonReport", "__init__.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Request:
    def __init__(self, params=None):
        self.params = params or {}


def test_endpoint_returns_report(monkeypatch):
    endpoint = _load_endpoint()
    seen = {}

    def fake_fetch(limit):
        seen["limit"] = limit
        return {
            "queue": "patient-intake-poison",
            "peeked_count": 0,
            "action_required": False,
            "by_category": {},
            "items": [],
        }

    monkeypatch.setattr(endpoint, "fetch_poison_report", fake_fetch)
    response = endpoint.main(_Request({"limit": "5"}))
    assert response.status_code == 200
    assert seen["limit"] == 5
    assert json.loads(response.get_body())["action_required"] is False


def test_endpoint_rejects_bad_limit(monkeypatch):
    endpoint = _load_endpoint()
    monkeypatch.setattr(
        endpoint,
        "fetch_poison_report",
        lambda limit: pytest.fail("must not read the queue"),
    )
    for bad in ("0", "33", "many"):
        response = endpoint.main(_Request({"limit": bad}))
        assert response.status_code == 400


def test_endpoint_config_error_is_503(monkeypatch):
    endpoint = _load_endpoint()

    def fake_fetch(limit):
        raise ValueError("AzureWebJobsStorage is not set")

    monkeypatch.setattr(endpoint, "fetch_poison_report", fake_fetch)
    response = endpoint.main(_Request())
    assert response.status_code == 503
    assert "AzureWebJobsStorage" in json.loads(response.get_body())["error"]


def test_endpoint_storage_error_is_plain_502(monkeypatch):
    endpoint = _load_endpoint()

    def fake_fetch(limit):
        raise RuntimeError("AccountKey=should-not-leak")

    monkeypatch.setattr(endpoint, "fetch_poison_report", fake_fetch)
    response = endpoint.main(_Request())
    assert response.status_code == 502
    assert "should-not-leak" not in response.get_body().decode()
