"""HTTP wrappers, via the azure.functions shim in conftest."""

import importlib.util
import json
import os
from datetime import date

import pytest

from shared import loans as loans_module
from shared.loans import LoanDesk

CASE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_function(name):
    path = os.path.join(CASE_ROOT, name, "__init__.py")
    spec = importlib.util.spec_from_file_location(f"fn_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeRequest:
    def __init__(self, body=None, params=None):
        self._body = body
        self.params = params or {}

    def get_json(self):
        return json.loads(self._body)


@pytest.fixture(autouse=True)
def fresh_desk(monkeypatch):
    # Functions loaded inside a test do
    # `from shared.loans import get_desk`, so swapping the module
    # attribute gives each test a clean in-memory desk.
    desk = LoanDesk()
    monkeypatch.setattr(loans_module, "get_desk", lambda: desk)
    return desk


def body(response):
    return json.loads(response.get_body())


def test_borrow_then_availability_then_return(fresh_desk):
    borrow = load_function("BorrowTool")
    response = borrow.main(FakeRequest(json.dumps({
        "member_id": "M-100", "asset_id": "DRILL-01",
        "contact_email": "m-100@example.com",
        "idempotency_key": "desk-42"})))
    assert response.status_code == 201
    loan = body(response)
    assert loan["status"] == "active" and loan["duplicate"] is False

    retry = borrow.main(FakeRequest(json.dumps({
        "member_id": "M-100", "asset_id": "DRILL-01",
        "contact_email": "m-100@example.com",
        "idempotency_key": "desk-42"})))
    assert retry.status_code == 200
    assert body(retry)["id"] == loan["id"]

    availability = load_function("Availability")
    view = body(availability.main(FakeRequest(params={"asset_id": "DRILL-01"})))
    assert view["status"] == "on_loan"

    reserve = load_function("ReserveTool")
    queued = reserve.main(FakeRequest(json.dumps({
        "member_id": "M-200", "asset_id": "DRILL-01",
        "contact_email": "m-200@example.com"})))
    assert queued.status_code == 201
    assert body(queued)["queue_position"] == 1

    return_tool = load_function("ReturnTool")
    returned = return_tool.main(FakeRequest(json.dumps(
        {"asset_id": "DRILL-01"})))
    assert returned.status_code == 200
    result = body(returned)
    assert result["status"] == "returned"
    assert result["next_reservation_waiting"] is True
    # Borrowed and returned the same day, whatever today is.
    assert result["borrowed_on"] == date.today().isoformat()


def test_bad_json_and_rule_rejections_carry_codes(fresh_desk):
    borrow = load_function("BorrowTool")
    bad = borrow.main(FakeRequest("not json"))
    assert bad.status_code == 400
    assert body(bad)["error"]["code"] == "bad_json"

    unknown = borrow.main(FakeRequest(json.dumps({
        "member_id": "M-100", "asset_id": "NOPE-01",
        "contact_email": "m-100@example.com"})))
    assert unknown.status_code == 404
    assert body(unknown)["error"]["code"] == "unknown_asset"

    availability = load_function("Availability")
    missing = availability.main(FakeRequest())
    assert missing.status_code == 400
    assert body(missing)["error"]["code"] == "missing_asset_id"


def test_member_loans_lookup(fresh_desk):
    borrow = load_function("BorrowTool")
    borrow.main(FakeRequest(json.dumps({
        "member_id": "M-100", "asset_id": "DRILL-01",
        "contact_email": "m-100@example.com"})))

    lookup = load_function("MemberLoans")
    response = lookup.main(FakeRequest(params={"member_id": "M-100"}))
    assert response.status_code == 200
    view = body(response)
    assert view["member_id"] == "M-100"
    assert view["active_loan_count"] == 1
    assert view["active_loans"][0]["asset_id"] == "DRILL-01"
    assert view["blocked_by_overdue"] is False

    # Unknown member: empty history, not a 404. Missing id: 400.
    empty = body(lookup.main(FakeRequest(params={"member_id": "M-NEW"})))
    assert empty["active_loans"] == []
    missing = lookup.main(FakeRequest())
    assert missing.status_code == 400
    assert body(missing)["error"]["code"] == "missing_member_id"


def test_renew_then_second_renewal_rejected(fresh_desk):
    borrow = load_function("BorrowTool")
    borrow.main(FakeRequest(json.dumps({
        "member_id": "M-100", "asset_id": "DRILL-01",
        "contact_email": "m-100@example.com"})))
    renew = load_function("RenewLoan")
    response = renew.main(FakeRequest(json.dumps(
        {"member_id": "M-100", "asset_id": "DRILL-01"})))
    assert response.status_code == 200
    loan = body(response)
    assert loan["renewal_count"] == 1
    assert loan["previous_due_date"] < loan["due_date"]
    again = renew.main(FakeRequest(json.dumps(
        {"member_id": "M-100", "asset_id": "DRILL-01"})))
    assert again.status_code == 409
    assert body(again)["error"]["code"] == "already_renewed"


def test_return_to_service_after_damaged_return(fresh_desk):
    borrow = load_function("BorrowTool")
    borrow.main(FakeRequest(json.dumps({
        "member_id": "M-100", "asset_id": "DRILL-01",
        "contact_email": "m-100@example.com"})))
    return_tool = load_function("ReturnTool")
    return_tool.main(FakeRequest(json.dumps({
        "asset_id": "DRILL-01", "condition": "damaged",
        "note": "Chuck wobbles"})))
    repair = load_function("ReturnToService")
    response = repair.main(FakeRequest(json.dumps(
        {"asset_id": "DRILL-01", "note": "Replaced chuck"})))
    assert response.status_code == 200
    assert body(response)["status"] == "available"
    again = repair.main(FakeRequest(json.dumps({"asset_id": "DRILL-01"})))
    assert again.status_code == 409
    assert body(again)["error"]["code"] == "not_out_of_service"
