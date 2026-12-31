"""Day-3 reminders: due-soon, overdue, reserved-tool-back.

The sender is a recording fake throughout -- no email provider,
no function host, no Azure account. What is under test is the
windows, the wording, and above all send-once: a timer re-run
must send nothing twice, and a failed send must be retried.
"""

import importlib.util
import json
import os
from datetime import date

import pytest

from shared.loans import LoanDesk
from shared.reminders import plan_reminders, run_reminders
from shared.sender import send_message, validate_sender_config

CASE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WED = date(2026, 12, 30)  # borrow day; a drill is due 2027-01-06


def payload(member="M-100", asset="DRILL-01", **extra):
    return {"member_id": member, "asset_id": asset,
            "contact_email": f"{member.lower()}@example.com", **extra}


class RecordingSender:
    def __init__(self, fail_for=()):
        self.sent = []  # (to, subject, body)
        self.fail_for = set(fail_for)

    def __call__(self, to, subject, body):
        if to in self.fail_for:
            raise RuntimeError("mail provider unavailable")
        self.sent.append((to, subject, body))


def desk_with_drill_out():
    desk = LoanDesk()
    desk.borrow(payload(), WED)  # due Wednesday 2027-01-06
    return desk


# --- due soon ----------------------------------------------------------


def test_due_soon_the_day_before_and_only_once():
    desk = desk_with_drill_out()
    sender = RecordingSender()
    summary = run_reminders(desk, date(2027, 1, 5), send=sender)
    assert summary["sent"] == 1 and summary["failed"] == 0
    to, subject, body = sender.sent[0]
    assert to == "m-100@example.com"
    assert "due tomorrow" in subject
    assert "Wednesday 6 January 2027" in body
    assert "closed Monday and Tuesday" in body

    # A timer re-run the same day sends nothing twice.
    again = run_reminders(desk, date(2027, 1, 5), send=sender)
    assert again["sent"] == 0 and again["already_claimed"] == 1
    assert len(sender.sent) == 1


def test_due_soon_catches_up_on_the_due_date_after_a_missed_run():
    desk = desk_with_drill_out()
    sender = RecordingSender()
    summary = run_reminders(desk, date(2027, 1, 6), send=sender)
    assert summary["sent"] == 1
    assert "due today" in sender.sent[0][1]


def test_nothing_sent_before_the_window_or_after_return():
    desk = desk_with_drill_out()
    sender = RecordingSender()
    early = run_reminders(desk, date(2027, 1, 4), send=sender)
    assert early["planned"] == 0 and sender.sent == []

    desk.return_tool({"asset_id": "DRILL-01"}, date(2027, 1, 4))
    after = run_reminders(desk, date(2027, 1, 5), send=sender)
    assert after["planned"] == 0 and sender.sent == []


# --- overdue -----------------------------------------------------------


def test_overdue_nudge_once_per_three_late_days():
    desk = desk_with_drill_out()
    sender = RecordingSender()

    first = run_reminders(desk, date(2027, 1, 7), send=sender)  # 1 late
    assert first["sent"] == 1
    _, subject, body = sender.sent[0]
    assert "1 day overdue" in subject
    assert "$2.00" in body  # 1 x $2.00 power-tool rate
    assert "cannot borrow another tool" in body

    # Same bucket (late days 1-3): no repeat, even on a later day.
    for day in (date(2027, 1, 8), date(2027, 1, 9)):
        summary = run_reminders(desk, day, send=sender)
        assert summary["sent"] == 0 and summary["already_claimed"] == 1

    # Next bucket starts at 4 late days.
    second = run_reminders(desk, date(2027, 1, 10), send=sender)
    assert second["sent"] == 1
    assert "4 days overdue" in sender.sent[1][1]
    assert "$8.00" in sender.sent[1][2]


def test_overdue_missed_bucket_start_still_sends_within_bucket():
    desk = desk_with_drill_out()
    sender = RecordingSender()
    # No run on late day 1; late day 2 is the same bucket and the
    # member still gets the nudge rather than waiting for day 4.
    summary = run_reminders(desk, date(2027, 1, 8), send=sender)
    assert summary["sent"] == 1
    assert "2 days overdue" in sender.sent[0][1]


def test_overdue_fee_wording_when_capped_at_replacement_value():
    desk = desk_with_drill_out()
    sender = RecordingSender()
    run_reminders(desk, date(2027, 6, 30), send=sender)
    body = sender.sent[0][2]
    assert "$149.00" in body  # the drill's replacement value
    assert "will not grow further" in body


# --- reserved tool back --------------------------------------------------


def test_reserved_tool_back_notifies_head_only_once():
    desk = desk_with_drill_out()
    desk.reserve(payload(member="M-200"), WED)
    desk.reserve(payload(member="M-300"), WED)
    sender = RecordingSender()

    # Still out: nobody is told it is back.
    while_out = run_reminders(desk, date(2027, 1, 3), send=sender)
    assert while_out["planned"] == 0

    desk.return_tool({"asset_id": "DRILL-01"}, date(2027, 1, 6))
    summary = run_reminders(desk, date(2027, 1, 7), send=sender)
    assert summary["sent"] == 1
    to, subject, body = sender.sent[0]
    assert to == "m-200@example.com"  # head only, never M-300
    assert "is back for you" in subject
    assert "held for you at the head of the queue" in body

    again = run_reminders(desk, date(2027, 1, 8), send=sender)
    assert again["sent"] == 0 and again["already_claimed"] == 1
    assert len(sender.sent) == 1


def test_next_in_queue_notified_after_head_borrows_and_returns():
    desk = desk_with_drill_out()
    desk.reserve(payload(member="M-200"), WED)
    desk.reserve(payload(member="M-300"), WED)
    desk.return_tool({"asset_id": "DRILL-01"}, date(2027, 1, 6))
    sender = RecordingSender()
    run_reminders(desk, date(2027, 1, 7), send=sender)

    desk.borrow(payload(member="M-200"), date(2027, 1, 7))
    desk.return_tool({"asset_id": "DRILL-01"}, date(2027, 1, 13))
    summary = run_reminders(desk, date(2027, 1, 14), send=sender)
    assert summary["sent"] == 1
    assert sender.sent[1][0] == "m-300@example.com"


def test_damaged_return_notifies_nobody():
    desk = desk_with_drill_out()
    desk.reserve(payload(member="M-200"), WED)
    desk.return_tool({"asset_id": "DRILL-01", "condition": "damaged",
                      "note": "Chuck wobbles"}, date(2027, 1, 6))
    sender = RecordingSender()
    summary = run_reminders(desk, date(2027, 1, 7), send=sender)
    assert summary["planned"] == 0 and sender.sent == []


def test_reservations_carry_stable_ids():
    desk = desk_with_drill_out()
    first = desk.reserve(payload(member="M-200"), WED)
    second = desk.reserve(payload(member="M-300"), WED)
    assert first["id"] and second["id"] and first["id"] != second["id"]


# --- failures, malformed records, sender seam ----------------------------


def test_failed_send_releases_claim_and_others_still_send():
    desk = desk_with_drill_out()
    desk.borrow(payload(member="M-200", asset="SANDER-01"), WED)
    sender = RecordingSender(fail_for={"m-100@example.com"})
    summary = run_reminders(desk, date(2027, 1, 5), send=sender)
    assert summary["sent"] == 1 and summary["failed"] == 1
    assert summary["failures"] == [{
        "kind": "due_soon", "asset_id": "DRILL-01",
        "member_id": "M-100"}]

    # The failed claim was released: the next run retries it, and
    # does not repeat the one that already went out.
    sender.fail_for.clear()
    retry = run_reminders(desk, date(2027, 1, 6), send=sender)
    assert retry["sent"] == 1 and retry["already_claimed"] == 1
    assert [to for to, _, _ in sender.sent] == [
        "m-200@example.com", "m-100@example.com"]


def test_malformed_loan_is_skipped_not_fatal():
    desk = desk_with_drill_out()
    desk.store.create_loan({
        "id": "broken-loan", "asset_id": "SANDER-01",
        "asset_name": "Orbital sander", "member_id": "M-999",
        "contact_email": "not-an-email", "borrowed_on": "2026-12-30",
        "due_date": "2027-01-06", "status": "active",
        "returned_on": None, "late_days": None, "late_fee_cents": None,
    })
    sender = RecordingSender()
    summary = run_reminders(desk, date(2027, 1, 5), send=sender)
    assert summary["sent"] == 1 and summary["skipped"] == 1


def test_plan_is_pure_and_ordered_by_due_date():
    candidates, skipped = plan_reminders(
        [{"id": "b", "asset_id": "SANDER-01", "member_id": "M-2",
          "contact_email": "m-2@example.com", "due_date": "2027-01-06"},
         {"id": "a", "asset_id": "DRILL-01", "member_id": "M-1",
          "contact_email": "m-1@example.com", "due_date": "2027-01-05"}],
        [], date(2027, 1, 5))
    assert skipped == []
    # Both are in the due-soon window on the 5th; soonest due
    # first, whatever order the store handed them over in.
    assert [c["asset_id"] for c in candidates] == ["DRILL-01", "SANDER-01"]


def test_sender_is_log_by_default_and_unknown_sender_fails():
    assert validate_sender_config({}) == "log"
    assert validate_sender_config({"REMINDER_SENDER": " log "}) == "log"
    # The log sender accepts and logs; it does not raise.
    send_message("m-100@example.com", "Subject", "Body", env={})
    with pytest.raises(ValueError):
        validate_sender_config({"REMINDER_SENDER": "smtp"})
    with pytest.raises(ValueError):
        send_message("m-100@example.com", "Subject", "Body",
                     env={"REMINDER_SENDER": "smtp"})


# --- timer wrapper --------------------------------------------------------


def load_timer():
    path = os.path.join(CASE_ROOT, "SendLoanReminders", "__init__.py")
    spec = importlib.util.spec_from_file_location(
        "fn_SendLoanReminders", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeTimer:
    def __init__(self, past_due=False):
        self.past_due = past_due


def test_timer_binding_is_daily_9am():
    with open(os.path.join(CASE_ROOT, "SendLoanReminders",
                           "function.json")) as handle:
        binding = json.load(handle)["bindings"][0]
    assert binding["type"] == "timerTrigger"
    assert binding["schedule"] == "0 0 9 * * *"


def test_timer_passes_desk_and_today_and_surfaces_failures(monkeypatch):
    timer = load_timer()
    desk = LoanDesk()
    seen = {}

    def fake_run(passed_desk, today):
        seen["desk"] = passed_desk
        seen["today"] = today
        return {"date": today.isoformat(), "planned": 2, "sent": 1,
                "already_claimed": 0, "failed": 1, "skipped": 0,
                "failures": []}

    monkeypatch.setattr(timer, "get_desk", lambda: desk)
    monkeypatch.setattr(timer, "run_reminders", fake_run)
    with pytest.raises(RuntimeError):
        timer.main(FakeTimer(past_due=True))
    assert seen["desk"] is desk
    assert seen["today"] == date.today()


# --- day 4: hold deadline and expiry sweep -------------------------------


def test_reserved_ready_message_states_the_hold_deadline():
    desk = desk_with_drill_out()
    desk.reserve(payload(member="M-200"), WED)
    desk.return_tool({"asset_id": "DRILL-01"}, date(2027, 1, 6))
    sender = RecordingSender()
    run_reminders(desk, date(2027, 1, 7), send=sender)
    assert "hold it until the end of Friday 8 January 2027" in sender.sent[0][2]


def test_timer_expires_hold_and_notifies_promoted_head_same_run():
    desk = desk_with_drill_out()
    desk.reserve(payload(member="M-200"), WED)
    desk.reserve(payload(member="M-300"), WED)
    desk.return_tool({"asset_id": "DRILL-01"}, date(2027, 1, 6))
    sender = RecordingSender()
    # Saturday 9 Jan: M-200's hold (Wed-Fri) has expired. The run
    # sweeps it before planning, so only the promoted M-300 is told
    # the tool is theirs, with their fresh deadline (Sat, Sun, Wed).
    summary = run_reminders(desk, date(2027, 1, 9), send=sender)
    assert summary["holds_expired"] == 1
    assert summary["expired_holds"][0]["member_id"] == "M-200"
    assert [to for to, _, _ in sender.sent] == ["m-300@example.com"]
    assert "hold it until the end of Wednesday 13 January 2027" \
        in sender.sent[0][2]
