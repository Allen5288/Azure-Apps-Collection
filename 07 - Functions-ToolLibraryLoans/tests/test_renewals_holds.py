"""Day-4 rules: renewals, reservation hold expiry, repair return.

Dates: Wednesday 30 Dec 2026 is borrow day; a drill (power tool,
7 days) is due Wednesday 6 Jan 2027, a ladder (garden, 14 days)
Wednesday 13 Jan. The desk is closed Monday and Tuesday.
"""

from datetime import date

import pytest

from shared.loans import LoanDesk, LoanError, hold_expiry_for

WED = date(2026, 12, 30)


def payload(member="M-100", asset="DRILL-01", **extra):
    return {"member_id": member, "asset_id": asset,
            "contact_email": f"{member.lower()}@example.com", **extra}


def desk_with_queue():
    desk = LoanDesk()
    desk.borrow(payload(), WED)
    desk.reserve(payload(member="M-200"), WED)
    desk.reserve(payload(member="M-300"), WED)
    return desk


# --- renewals ------------------------------------------------------------


def test_renewal_extends_from_due_date_not_today():
    desk = LoanDesk()
    desk.borrow(payload(), WED)  # due Wed 6 Jan
    renewed = desk.renew(payload(), date(2027, 1, 2))  # renew early
    assert renewed["previous_due_date"] == "2027-01-06"
    assert renewed["due_date"] == "2027-01-13"  # +7 from due, not today
    assert renewed["renewal_count"] == 1
    assert renewed["renewed_on"] == "2027-01-02"
    view = desk.member_loans("M-100", date(2027, 1, 2))
    assert view["active_loans"][0]["renewal_count"] == 1


def test_garden_renewal_adds_a_fortnight():
    desk = LoanDesk()
    desk.borrow(payload(asset="LADDER-01"), WED)  # due Wed 13 Jan
    renewed = desk.renew(payload(asset="LADDER-01"), date(2027, 1, 13))
    assert renewed["due_date"] == "2027-01-27"


def test_second_renewal_is_refused():
    desk = LoanDesk()
    desk.borrow(payload(), WED)
    desk.renew(payload(), date(2027, 1, 5))
    with pytest.raises(LoanError) as err:
        desk.renew(payload(), date(2027, 1, 12))
    assert err.value.code == "already_renewed"
    assert err.value.details["due_date"] == "2027-01-13"


def test_renewal_refused_while_anyone_is_queued():
    desk = desk_with_queue()
    with pytest.raises(LoanError) as err:
        desk.renew(payload(), date(2027, 1, 5))
    assert err.value.code == "renewal_blocked_by_queue"
    assert err.value.details["reservation_queue_length"] == 2
    assert err.value.details["due_date"] == "2027-01-06"


def test_overdue_loan_cannot_be_renewed_away():
    desk = LoanDesk()
    desk.borrow(payload(), WED)
    with pytest.raises(LoanError) as err:
        desk.renew(payload(), date(2027, 1, 9))  # 3 days late
    assert err.value.code == "renewal_blocked_overdue"
    assert err.value.details["late_days"] == 3
    assert err.value.details["late_fee_cents_so_far"] == 600


def test_only_the_holder_may_renew_and_only_an_active_loan():
    desk = LoanDesk()
    with pytest.raises(LoanError) as err:
        desk.renew(payload(), WED)
    assert err.value.code == "not_on_loan"
    desk.borrow(payload(), WED)
    with pytest.raises(LoanError) as err:
        desk.renew(payload(member="M-200"), WED)
    assert err.value.code == "not_held_by_member"
    assert "M-100" not in err.value.message  # holder never named
    with pytest.raises(LoanError) as err:
        desk.renew({"asset_id": "DRILL-01"}, WED)
    assert err.value.code == "missing_member_id"


# --- hold expiry ---------------------------------------------------------


def test_hold_window_counts_open_days_only():
    # Returned Wednesday: Wed, Thu, Fri.
    assert hold_expiry_for(date(2027, 1, 6)) == date(2027, 1, 8)
    # Returned Sunday: Sun, then Mon/Tue are closed, Wed, Thu.
    assert hold_expiry_for(date(2027, 1, 3)) == date(2027, 1, 7)


def test_return_starts_hold_and_expiry_promotes_next_member():
    desk = desk_with_queue()
    result = desk.return_tool({"asset_id": "DRILL-01"}, date(2027, 1, 6))
    assert result["next_reservation_waiting"] is True
    assert result["hold_expires_on"] == "2027-01-08"  # Friday
    view = desk.availability("DRILL-01", date(2027, 1, 8))
    assert view["status"] == "reserved"
    assert view["hold_expires_on"] == "2027-01-08"
    # Last hold day: still the head's tool, nobody else's.
    with pytest.raises(LoanError) as err:
        desk.borrow(payload(member="M-300"), date(2027, 1, 8))
    assert err.value.code == "reserved_for_another_member"

    # Saturday: the no-show's hold has expired, M-300 is promoted
    # with a fresh window (Sat, Sun, Wed) and can borrow.
    view = desk.availability("DRILL-01", date(2027, 1, 9))
    assert view["status"] == "reserved"
    assert view["reservation_queue_length"] == 1
    assert view["hold_expires_on"] == "2027-01-13"
    with pytest.raises(LoanError) as err:
        desk.borrow(payload(member="M-200"), date(2027, 1, 9))
    assert err.value.code == "reserved_for_another_member"
    loan, created = desk.borrow(payload(member="M-300"), date(2027, 1, 9))
    assert created and loan["member_id"] == "M-300"


def test_expired_hold_with_empty_queue_frees_the_tool():
    desk = LoanDesk()
    desk.borrow(payload(), WED)
    desk.reserve(payload(member="M-200"), WED)
    desk.return_tool({"asset_id": "DRILL-01"}, date(2027, 1, 6))
    expired = desk.expire_holds(date(2027, 1, 9))
    assert [e["member_id"] for e in expired] == ["M-200"]
    assert expired[0]["hold_expires_on"] == "2027-01-08"
    assert desk.availability("DRILL-01", date(2027, 1, 9))["status"] \
        == "available"
    # The member who missed the hold may still borrow as a walk-in.
    _, created = desk.borrow(payload(member="M-200"), date(2027, 1, 9))
    assert created


def test_hold_clock_does_not_run_while_tool_is_out():
    desk = desk_with_queue()
    # Weeks pass with the drill still out: nobody expires.
    assert desk.expire_holds(date(2027, 2, 1)) == []
    view = desk.availability("DRILL-01", date(2027, 2, 1))
    assert view["status"] == "on_loan"
    assert view["reservation_queue_length"] == 2
    assert view["hold_expires_on"] is None


def test_unstamped_legacy_hold_gets_a_fresh_window():
    desk = LoanDesk()
    desk.borrow(payload(), WED)
    desk.reserve(payload(member="M-200"), WED)
    desk.return_tool({"asset_id": "DRILL-01"}, date(2027, 1, 6))
    # Simulate a hold recorded before day 4: no stamps on the head.
    state = desk.store.get_asset_state("DRILL-01")
    for key in ("hold_started_on", "hold_expires_on"):
        state["queue"][0].pop(key, None)
    desk.store.save_asset_state(state)
    # First desk touch afterwards stamps it from that day (Sunday
    # 10 Jan: Sun, Wed, Thu) instead of expiring it on sight.
    view = desk.availability("DRILL-01", date(2027, 1, 10))
    assert view["status"] == "reserved"
    assert view["hold_expires_on"] == "2027-01-14"
    _, created = desk.borrow(payload(member="M-200"), date(2027, 1, 14))
    assert created


def test_reserve_after_expiry_joins_behind_promoted_head():
    desk = desk_with_queue()
    desk.return_tool({"asset_id": "DRILL-01"}, date(2027, 1, 6))
    reservation = desk.reserve(payload(member="M-400"), date(2027, 1, 9))
    # M-200 expired, M-300 promoted to head, M-400 queues behind.
    assert reservation["queue_position"] == 2


# --- returning a repaired tool to service --------------------------------


def test_repair_return_starts_the_hold_clock():
    desk = LoanDesk()
    desk.borrow(payload(), WED)
    desk.reserve(payload(member="M-200"), WED)
    desk.return_tool({"asset_id": "DRILL-01", "condition": "damaged",
                      "note": "Chuck wobbles; needs repair."},
                     date(2027, 1, 6))
    # The queue waits out the repair: no expiry while out of service.
    assert desk.expire_holds(date(2027, 1, 20)) == []
    view = desk.availability("DRILL-01", date(2027, 1, 20))
    assert view["status"] == "out_of_service"
    assert view["reservation_queue_length"] == 1

    result = desk.return_to_service(
        {"asset_id": "DRILL-01", "note": "Replaced chuck."},
        date(2027, 1, 20))  # Wednesday
    assert result["status"] == "reserved"
    assert result["previous_out_of_service"] == \
        "Chuck wobbles; needs repair."
    assert result["hold_expires_on"] == "2027-01-22"  # Wed, Thu, Fri
    state = desk.store.get_asset_state("DRILL-01")
    assert state["last_repair"]["note"] == "Replaced chuck."
    assert state["last_repair"]["repaired_on"] == "2027-01-20"
    with pytest.raises(LoanError) as err:
        desk.borrow(payload(member="M-300"), date(2027, 1, 21))
    assert err.value.code == "reserved_for_another_member"
    _, created = desk.borrow(payload(member="M-200"), date(2027, 1, 22))
    assert created


def test_repair_return_without_queue_and_rejections():
    desk = LoanDesk()
    with pytest.raises(LoanError) as err:
        desk.return_to_service({"asset_id": "DRILL-01"}, WED)
    assert err.value.code == "not_out_of_service"
    desk.borrow(payload(), WED)
    desk.return_tool({"asset_id": "DRILL-01", "condition": "damaged",
                      "note": "Cracked casing."}, WED)
    with pytest.raises(LoanError) as err:
        desk.return_to_service({"asset_id": "DRILL-01", "note": "  "}, WED)
    assert err.value.code == "bad_repair_note"
    result = desk.return_to_service({"asset_id": "DRILL-01"}, WED)
    assert result["status"] == "available"
    assert result["hold_expires_on"] is None
    _, created = desk.borrow(payload(member="M-200"), WED)
    assert created
