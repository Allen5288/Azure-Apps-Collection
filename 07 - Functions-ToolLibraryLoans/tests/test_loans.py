"""Day 1 loan-desk rules: borrow, return, reserve, availability."""

from datetime import date

import pytest

from shared.loans import LoanDesk, LoanError, due_date_for, next_open_day
from shared.catalogue import ASSETS

WED = date(2026, 12, 30)  # a Wednesday, an open day


def payload(member="M-100", asset="DRILL-01", **extra):
    return {"member_id": member, "asset_id": asset,
            "contact_email": f"{member.lower()}@example.com", **extra}


def test_borrow_sets_due_date_by_category():
    desk = LoanDesk()
    loan, created = desk.borrow(payload(), WED)
    assert created and loan["status"] == "active"
    assert loan["due_date"] == "2027-01-06"  # power tool: 7 days
    garden, _ = desk.borrow(payload(asset="LADDER-01"), WED)
    assert garden["due_date"] == "2027-01-13"  # garden: 14 days


def test_due_date_rolls_past_closed_days():
    # Borrowed Monday 28 Dec, 7 days lands Monday 4 Jan (closed),
    # Tuesday is closed too, so the due date is Wednesday 6 Jan.
    assert due_date_for(ASSETS["DRILL-01"], date(2026, 12, 28)) == date(2027, 1, 6)
    assert next_open_day(date(2027, 1, 3)) == date(2027, 1, 3)  # Sunday open


def test_second_borrow_of_same_tool_is_rejected_with_due_date():
    desk = LoanDesk()
    desk.borrow(payload(), WED)
    with pytest.raises(LoanError) as err:
        desk.borrow(payload(member="M-200"), WED)
    assert err.value.code == "already_on_loan"
    assert err.value.details["due_date"] == "2027-01-06"


def test_idempotent_retry_returns_same_loan():
    desk = LoanDesk()
    first, created = desk.borrow(payload(idempotency_key="desk-1"), WED)
    again, created_again = desk.borrow(payload(idempotency_key="desk-1"), WED)
    assert created and not created_again
    assert again["id"] == first["id"]


def test_idempotency_key_reuse_for_different_loan_conflicts():
    desk = LoanDesk()
    desk.borrow(payload(idempotency_key="desk-1"), WED)
    with pytest.raises(LoanError) as err:
        desk.borrow(payload(asset="SANDER-01", idempotency_key="desk-1"), WED)
    assert err.value.code == "idempotency_conflict"
    assert err.value.status == 409


def test_unknown_asset_and_bad_email_are_rejected():
    desk = LoanDesk()
    with pytest.raises(LoanError) as err:
        desk.borrow(payload(asset="CHAINSAW-99"), WED)
    assert err.value.code == "unknown_asset" and err.value.status == 404
    bad = payload()
    bad["contact_email"] = "not-an-email"
    with pytest.raises(LoanError) as err:
        desk.borrow(bad, WED)
    assert err.value.code == "bad_contact_email"


def test_member_loan_limit_is_three():
    desk = LoanDesk()
    for asset in ("DRILL-01", "SANDER-01", "LADDER-01"):
        desk.borrow(payload(asset=asset), WED)
    with pytest.raises(LoanError) as err:
        desk.borrow(payload(asset="HEDGE-01"), WED)
    assert err.value.code == "loan_limit_reached"


def test_overdue_member_is_blocked_until_return():
    desk = LoanDesk()
    desk.borrow(payload(), WED)
    later = date(2027, 1, 8)  # two days past the 6 Jan due date
    with pytest.raises(LoanError) as err:
        desk.borrow(payload(asset="SANDER-01"), later)
    assert err.value.code == "member_blocked_overdue"
    assert err.value.details["overdue_asset_ids"] == ["DRILL-01"]
    desk.return_tool({"asset_id": "DRILL-01"}, later)
    loan, created = desk.borrow(payload(asset="SANDER-01"), later)
    assert created and loan["asset_id"] == "SANDER-01"


def test_return_on_time_charges_no_fee():
    desk = LoanDesk()
    desk.borrow(payload(), WED)
    result = desk.return_tool({"asset_id": "DRILL-01"}, date(2027, 1, 6))
    assert result["status"] == "returned"
    assert result["late_days"] == 0 and result["late_fee_cents"] == 0
    assert desk.availability("DRILL-01")["status"] == "available"


def test_late_fee_per_day_and_capped_at_replacement_value():
    desk = LoanDesk()
    desk.borrow(payload(), WED)
    result = desk.return_tool({"asset_id": "DRILL-01"}, date(2027, 1, 9))
    assert result["late_days"] == 3
    assert result["late_fee_cents"] == 600  # 3 x $2.00 power-tool rate

    desk2 = LoanDesk()
    desk2.borrow(payload(asset="SANDER-01"), WED)
    result2 = desk2.return_tool({"asset_id": "SANDER-01"}, date(2027, 6, 30))
    assert result2["late_fee_cents"] == 8900  # capped, not months of fees


def test_return_without_active_loan_is_rejected():
    desk = LoanDesk()
    with pytest.raises(LoanError) as err:
        desk.return_tool({"asset_id": "DRILL-01"}, WED)
    assert err.value.code == "not_on_loan"


def test_damaged_return_takes_tool_out_of_service():
    desk = LoanDesk()
    desk.borrow(payload(), WED)
    with pytest.raises(LoanError) as err:
        desk.return_tool({"asset_id": "DRILL-01", "condition": "damaged"}, WED)
    assert err.value.code == "damage_note_required"
    result = desk.return_tool(
        {"asset_id": "DRILL-01", "condition": "damaged",
         "note": "Chuck wobbles; needs repair."}, WED)
    assert result["condition"] == "damaged"
    assert desk.availability("DRILL-01")["status"] == "out_of_service"
    with pytest.raises(LoanError) as err:
        desk.borrow(payload(member="M-200"), WED)
    assert err.value.code == "out_of_service"


def test_reserve_only_when_unavailable_and_fifo_positions():
    desk = LoanDesk()
    with pytest.raises(LoanError) as err:
        desk.reserve(payload(member="M-200"), WED)
    assert err.value.code == "available_now"
    desk.borrow(payload(), WED)
    first = desk.reserve(payload(member="M-200"), WED)
    second = desk.reserve(payload(member="M-300"), WED)
    assert (first["queue_position"], second["queue_position"]) == (1, 2)
    with pytest.raises(LoanError) as err:
        desk.reserve(payload(member="M-200"), WED)
    assert err.value.code == "already_reserved"
    with pytest.raises(LoanError) as err:
        desk.reserve(payload(), WED)  # the current borrower
    assert err.value.code == "already_borrowed_by_member"


def test_returned_tool_is_held_for_head_of_queue():
    desk = LoanDesk()
    desk.borrow(payload(), WED)
    desk.reserve(payload(member="M-200"), WED)
    desk.reserve(payload(member="M-300"), WED)
    result = desk.return_tool({"asset_id": "DRILL-01"}, date(2027, 1, 6))
    assert result["next_reservation_waiting"] is True
    assert desk.availability("DRILL-01")["status"] == "reserved"
    with pytest.raises(LoanError) as err:
        desk.borrow(payload(member="M-300"), date(2027, 1, 6))
    assert err.value.code == "reserved_for_another_member"
    loan, created = desk.borrow(payload(member="M-200"), date(2027, 1, 6))
    assert created  # head of queue borrows; reservation consumed
    assert desk.availability("DRILL-01")["reservation_queue_length"] == 1


def test_availability_never_names_the_borrower():
    desk = LoanDesk()
    desk.borrow(payload(), WED)
    view = desk.availability("drill-01")  # ids are case-insensitive
    assert view["status"] == "on_loan"
    assert view["due_date"] == "2027-01-06"
    assert "member_id" not in view and "contact_email" not in view


def test_overdue_listing_reports_fee_so_far():
    desk = LoanDesk()
    desk.borrow(payload(), WED)
    desk.borrow(payload(member="M-200", asset="LADDER-01"), WED)
    overdue = desk.overdue_loans(date(2027, 1, 9))
    assert [loan["asset_id"] for loan in overdue] == ["DRILL-01"]
    assert overdue[0]["late_days"] == 3
    assert overdue[0]["late_fee_cents_so_far"] == 600
