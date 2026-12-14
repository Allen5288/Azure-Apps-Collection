"""Tests for the two triggers — HTTP in, queue out; queue in, triage.

The rules themselves are covered in test_intake.py. These tests
prove the wiring: SubmitIntake returns 202 and enqueues exactly
one versioned message, rejects bad input without enqueueing, and
ProcessIntake re-raises unprocessable messages so the runtime
retries them into the poison queue instead of dropping them.

When the real azure-functions package is installed it is used;
otherwise a minimal stub stands in, so the wiring tests still
run on a bare checkout. Nothing here touches Azure either way.
"""

import importlib.util
import json
import os
import sys
import types

import pytest

CASE_ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.abspath(CASE_ROOT))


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
        def __init__(self, body=b""):
            self._body = body

        def get_json(self):
            return json.loads(self._body)

        def get_body(self):
            return self._body

    class QueueMessage:
        def __init__(self, body=b"", dequeue_count=1):
            self._body = body
            self.dequeue_count = dequeue_count

        def get_body(self):
            return self._body

    class Out:
        def __class_getitem__(cls, item):
            return cls

        def __init__(self):
            self.value = None

        def set(self, value):
            self.value = value

    azure = types.ModuleType("azure")
    functions = types.ModuleType("azure.functions")
    functions.HttpResponse = HttpResponse
    functions.HttpRequest = HttpRequest
    functions.QueueMessage = QueueMessage
    functions.Out = Out
    azure.functions = functions
    sys.modules.setdefault("azure", azure)
    sys.modules["azure.functions"] = functions


_install_azure_stub_if_needed()
import azure.functions as func  # noqa: E402


def _load(name, folder):
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(CASE_ROOT, folder, "__init__.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


submit = _load("submit_intake", "SubmitIntake")
process = _load("process_intake", "ProcessIntake")

FORM = {
    "name": "Alex Chen",
    "phone": "0412 345 678",
    "reason": "Lower back pain after gardening",
    "pain_score": 4,
    "consent": True,
}


class FakeOut:
    def __init__(self):
        self.value = None

    def set(self, value):
        self.value = value


def _request(payload):
    if isinstance(payload, (bytes, str)):
        body = payload.encode() if isinstance(payload, str) else payload
    else:
        body = json.dumps(payload).encode()
    try:
        return func.HttpRequest(
            method="POST", url="/api/SubmitIntake", body=body, headers={}
        )
    except TypeError:
        return func.HttpRequest(body)


def test_submit_returns_202_and_enqueues_one_message():
    out = FakeOut()
    response = submit.main(_request(FORM), out)
    assert response.status_code == 202
    body = json.loads(response.get_body())
    assert body["status"] == "queued"
    assert body["intake_id"].startswith("intake-")

    envelope = json.loads(out.value)
    assert envelope["version"] == 1
    assert envelope["intake_id"] == body["intake_id"]
    assert envelope["intake"]["phone"] == "+61412345678"
    assert envelope["idempotency_key"]


def test_submit_rejects_bad_json_without_enqueueing():
    out = FakeOut()
    response = submit.main(_request(b"{not json"), out)
    assert response.status_code == 400
    assert out.value is None


def test_submit_rejects_invalid_form_without_enqueueing():
    out = FakeOut()
    response = submit.main(_request({**FORM, "consent": False}), out)
    assert response.status_code == 422
    assert "consent" in json.loads(response.get_body())["error"]
    assert out.value is None


class _QueueMessage:
    """The two members ProcessIntake uses. azure-functions
    1.26 QueueMessage takes neither a positional body nor a
    dequeue_count, so the real class cannot be built in tests."""

    def __init__(self, body, dequeue_count=1):
        self._body = body
        self.dequeue_count = dequeue_count

    def get_body(self):
        return self._body


def _queue_message(body, dequeue_count=1):
    return _QueueMessage(body, dequeue_count)


def test_process_triages_a_queued_message():
    out = FakeOut()
    submit.main(_request({**FORM, "pain_score": 9}), out)
    # No exception = the runtime deletes the message: triaged.
    process.main(_queue_message(out.value.encode()))


def test_process_reraises_poison_so_it_is_not_dropped():
    with pytest.raises(ValueError):
        process.main(_queue_message(b"not json", dequeue_count=5))
