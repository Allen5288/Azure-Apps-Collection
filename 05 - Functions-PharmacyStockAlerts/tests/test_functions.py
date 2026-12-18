"""Tests for the two triggers -- HTTP in, timer check.

The rules are covered in test_stock.py and the store in
test_store.py. These tests prove the wiring: RecordStock
stores a count and reports its status, rejects bad input
without storing anything, and the timer check is safe to run
twice on the same day.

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

    class TimerRequest:
        def __init__(self, past_due=False):
            self.past_due = past_due

    azure = types.ModuleType("azure")
    functions = types.ModuleType("azure.functions")
    functions.HttpResponse = HttpResponse
    functions.HttpRequest = HttpRequest
    functions.TimerRequest = TimerRequest
    azure.functions = functions
    sys.modules.setdefault("azure", azure)
    sys.modules["azure.functions"] = functions


_install_azure_stub_if_needed()
import azure.functions as func  # noqa: E402

from shared.store import get_store, reset_store  # noqa: E402


def _load(name, folder):
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(CASE_ROOT, folder, "__init__.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


record_stock = _load("record_stock", "RecordStock")
check_low_stock = _load("check_low_stock", "CheckLowStock")

COUNT = {
    "sku": "PARA-500-24",
    "name": "Paracetamol 500mg 24 pack",
    "quantity_on_hand": 6,
    "reorder_point": 10,
    "reorder_quantity": 48,
}


@pytest.fixture(autouse=True)
def fresh_store():
    reset_store()
    yield
    reset_store()


def _request(payload):
    if isinstance(payload, (bytes, str)):
        body = payload.encode() if isinstance(payload, str) else payload
    else:
        body = json.dumps(payload).encode()
    try:
        return func.HttpRequest(
            method="POST", url="/api/RecordStock", body=body, headers={}
        )
    except TypeError:
        return func.HttpRequest(body)


class _Timer:
    def __init__(self, past_due=False):
        self.past_due = past_due


def test_record_stock_creates_then_updates():
    response = record_stock.main(_request(COUNT))
    assert response.status_code == 201
    body = json.loads(response.get_body())
    assert body["created"] is True
    assert body["record"]["status"] == "low"

    response = record_stock.main(_request({**COUNT, "quantity_on_hand": 60}))
    assert response.status_code == 200
    body = json.loads(response.get_body())
    assert body["created"] is False
    assert body["record"]["status"] == "ok"


def test_record_stock_rejects_bad_json():
    response = record_stock.main(_request(b"{not json"))
    assert response.status_code == 400
    assert get_store().list_stock() == []


def test_record_stock_rejects_invalid_count_without_storing():
    response = record_stock.main(_request({**COUNT, "quantity_on_hand": -1}))
    assert response.status_code == 422
    assert "quantity_on_hand" in json.loads(response.get_body())["error"]
    assert get_store().list_stock() == []


def test_timer_check_creates_alerts_once_per_day():
    record_stock.main(_request(COUNT))  # low: 6 on hand, reorder at 10

    check_low_stock.main(_Timer())
    check_low_stock.main(_Timer())  # duplicate firing, same day

    alerts = get_store().list_alerts()
    assert len(alerts) == 1
    assert alerts[0]["sku"] == "PARA-500-24"
    assert alerts[0]["suggested_order_quantity"] == 48


def test_timer_check_with_nothing_low_creates_no_alerts():
    record_stock.main(_request({**COUNT, "quantity_on_hand": 60}))
    check_low_stock.main(_Timer(past_due=True))
    assert get_store().list_alerts() == []
