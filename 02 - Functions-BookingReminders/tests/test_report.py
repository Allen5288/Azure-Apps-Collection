"""Tests for the no-show report — shared.report and the
ReportNoShows timer wiring.

The rules are pure (no Azure imports); the timer test fakes
Cosmos DB the same way test_reminder_function.py does. Nothing
here touches Azure, and no real SMS or email is sent — the
report is logged, not delivered.
"""

import importlib.util
import os
import sys
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

CASE_ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.abspath(CASE_ROOT))

from shared.report import (  # noqa: E402
    Report,
    bookingsNeedingFollowUp,
    noShowRate,
    renderReport,
)
from shared.reminders import SYDNEY  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "report_no_shows",
    os.path.join(os.path.dirname(__file__), "..", "ReportNoShows", "__init__.py"),
)
fn = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fn)

# A fixed "now" for the pure-rule tests: Monday 7 December 2026,
# 09:00 Sydney time (AEDT, +11:00). Appointments dated 2–3
# December are in the past; 8 December is in the future.
NOW = datetime(2026, 12, 7, 9, 0, tzinfo=SYDNEY)
START = date(2026, 12, 1)
END = date(2026, 12, 7)


def _item(**overrides):
    item = {
        "id": "B-1",
        "booking_id": "B-1",
        "name": "Alex Chen",
        "phone": "+61412345678",
        "condition_id": "PH-001",
        "condition": "Lower back pain",
        "practitioner": "Emma Walsh",
        "session_type": "initial",
        "duration_min": 60,
        "price_aud": 120,
        "appointment_at": "2026-12-02T10:30:00+11:00",
        "appointment_date": "2026-12-02",
        "reminder_sent": True,
        "reminded_at": "2026-12-01T17:00:00+11:00",
    }
    item.update(overrides)
    return item


# --- noShowRate ---


def test_empty_window_rate_is_zero():
    result = noShowRate([], START, END, now=NOW)
    assert result == {"total": 0, "confirmed": 0, "noShow": 0, "noShowRate": 0.0}


def test_rate_math_one_of_four():
    bookings = [
        _item(id="B-1"),
        _item(id="B-2", name="Priya Nair", appointment_at="2026-12-03T10:30:00+11:00",
              appointment_date="2026-12-03", attended=True),
        _item(id="B-3", name="Tom Baker", appointment_at="2026-12-03T11:30:00+11:00",
              appointment_date="2026-12-03", attended=True),
        _item(id="B-4", name="Sara Kim", appointment_at="2026-12-04T10:30:00+11:00",
              appointment_date="2026-12-04", attended=True),
    ]
    result = noShowRate(bookings, START, END, now=NOW)
    assert result["total"] == 4
    assert result["confirmed"] == 4
    assert result["noShow"] == 1
    assert result["noShowRate"] == pytest.approx(0.25)


def test_rate_all_no_show_is_one():
    bookings = [_item(id="B-1"), _item(id="B-2", name="Priya Nair")]
    result = noShowRate(bookings, START, END, now=NOW)
    assert result["noShowRate"] == pytest.approx(1.0)


def test_rate_zero_when_all_attended():
    bookings = [_item(id="B-1", attended=True)]
    result = noShowRate(bookings, START, END, now=NOW)
    assert result["noShow"] == 0
    assert result["noShowRate"] == 0.0


def test_future_appointments_not_no_show():
    bookings = [_item(appointment_at="2026-12-08T10:30:00+11:00",
                      appointment_date="2026-12-08")]
    # Window covers 8 December too, but the appointment is still
    # in the future at NOW, so it is not a no-show.
    result = noShowRate(bookings, START, date(2026, 12, 8), now=NOW)
    assert result["confirmed"] == 1
    assert result["noShow"] == 0
    assert result["noShowRate"] == 0.0


def test_window_excludes_other_dates():
    bookings = [
        _item(id="B-1"),  # 2 Dec, in window, past, no-show
        _item(id="B-2", name="Priya Nair",
              appointment_at="2026-11-20T10:30:00+11:00",
              appointment_date="2026-11-20"),  # November, out of window
    ]
    result = noShowRate(bookings, START, END, now=NOW)
    assert result["total"] == 1
    assert result["noShow"] == 1


def test_unconfirmed_counts_in_total_not_confirmed():
    # A request with a date but no slot: dated in the window, so
    # it is counted, but it is not a confirmed appointment and
    # cannot be a no-show.
    bookings = [_item(appointment_at="", appointment_date="2026-12-02")]
    result = noShowRate(bookings, START, END, now=NOW)
    assert result["total"] == 1
    assert result["confirmed"] == 0
    assert result["noShow"] == 0
    assert result["noShowRate"] == 0.0


def test_unparseable_appointment_at_not_confirmed():
    bookings = [_item(appointment_at="not-a-date")]
    result = noShowRate(bookings, START, END, now=NOW)
    assert result["total"] == 1
    assert result["confirmed"] == 0
    assert result["noShowRate"] == 0.0


def test_booking_without_date_excluded_entirely():
    # No appointment_date means the booking cannot be placed in
    # a window at all — it is not counted anywhere.
    bookings = [_item(appointment_date="")]
    result = noShowRate(bookings, START, END, now=NOW)
    assert result == {"total": 0, "confirmed": 0, "noShow": 0, "noShowRate": 0.0}


# --- bookingsNeedingFollowUp ---


def test_follow_up_confirmed_no_reminder_past_grace():
    bookings = [_item(reminder_sent=False, reminded_at="")]
    result = bookingsNeedingFollowUp(bookings, now=NOW)
    assert [b["id"] for b in result] == ["B-1"]


def test_follow_up_within_grace_not_listed():
    # Appointment 1 hour ago: the patient may still be on the
    # way, so the clinic waits instead of chasing.
    recent = datetime(2026, 12, 7, 8, 0, tzinfo=SYDNEY)
    bookings = [_item(
        appointment_at=recent.isoformat(),
        appointment_date="2026-12-07",
        reminder_sent=False, reminded_at="",
    )]
    assert bookingsNeedingFollowUp(bookings, now=NOW) == []


def test_follow_up_reminded_but_no_attendance():
    bookings = [_item(reminder_sent=True)]
    result = bookingsNeedingFollowUp(bookings, now=NOW)
    assert [b["id"] for b in result] == ["B-1"]


def test_follow_up_attended_not_listed():
    bookings = [_item(attended=True)]
    assert bookingsNeedingFollowUp(bookings, now=NOW) == []


def test_follow_up_future_not_listed():
    bookings = [_item(appointment_at="2026-12-08T10:30:00+11:00",
                      appointment_date="2026-12-08")]
    assert bookingsNeedingFollowUp(bookings, now=NOW) == []


def test_follow_up_bad_phone_still_listed():
    # The reminder could never be sent to this number, which is
    # exactly why the clinic needs to see it: fix the number,
    # then call the patient.
    bookings = [_item(phone="0412345678", reminder_sent=False, reminded_at="")]
    result = bookingsNeedingFollowUp(bookings, now=NOW)
    assert [b["id"] for b in result] == ["B-1"]


def test_follow_up_sorted_earliest_first():
    bookings = [
        _item(id="B-2", name="Priya Nair",
              appointment_at="2026-12-03T10:30:00+11:00",
              appointment_date="2026-12-03",
              reminder_sent=False, reminded_at=""),
        _item(id="B-1"),
    ]
    result = bookingsNeedingFollowUp(bookings, now=NOW)
    assert [b["id"] for b in result] == ["B-1", "B-2"]


# --- renderReport ---


def test_csv_header_and_columns():
    report = renderReport([_item()], START, END, now=NOW)
    lines = report.csv.splitlines()
    assert lines[0] == "date,patient,phone,status,remindersSent,outcome"
    assert len(lines) == 2
    assert lines[1] == "2026-12-02,Alex Chen,+61412345678,confirmed,1,no-show"


def test_csv_row_values_unconfirmed_and_unreminded():
    bookings = [_item(appointment_at="", appointment_date="2026-12-02",
                      reminder_sent=False, reminded_at="")]
    report = renderReport(bookings, START, END, now=NOW)
    rows = report.csv.splitlines()
    assert rows[1] == "2026-12-02,Alex Chen,+61412345678,unconfirmed,0,unconfirmed"


def test_render_text_contains_counts_and_rate():
    bookings = [
        _item(id="B-1"),
        _item(id="B-2", name="Priya Nair",
              appointment_at="2026-12-03T10:30:00+11:00",
              appointment_date="2026-12-03", attended=True),
    ]
    report = renderReport(bookings, START, END, now=NOW)
    assert isinstance(report, Report)
    assert "2026-12-01 to 2026-12-07" in report.text
    assert "No-show: 1 of 2 confirmed (50.0%)" in report.text
    assert "Follow-up needed: 1" in report.text
    assert "Alex Chen" in report.text
    assert "no reminder sent" not in report.text  # B-1 was reminded
    assert "reminded, no attendance recorded" in report.text
    assert report.summary["noShowRate"] == pytest.approx(0.5)


def test_render_text_warns_when_attendance_unrecorded():
    report = renderReport([_item()], START, END, now=NOW)
    assert "upper bound" in report.text


def test_render_text_no_warning_when_attendance_recorded():
    bookings = [
        _item(id="B-1"),
        _item(id="B-2", name="Priya Nair",
              appointment_at="2026-12-03T10:30:00+11:00",
              appointment_date="2026-12-03", attended=True),
    ]
    report = renderReport(bookings, START, END, now=NOW)
    assert "upper bound" not in report.text


# --- ReportNoShows timer wiring ---


class FakeContainer:
    """Stands in for the Cosmos DB container: records the query,
    returns the preset documents."""

    def __init__(self, items):
        self.items = items
        self.queries = []

    def query_items(self, query, parameters, enable_cross_partition_query=False):
        self.queries.append((query, parameters, enable_cross_partition_query))
        return list(self.items)


def _in_report_window(**overrides):
    """A booking dated inside the timer's window (the last 7 days
    ending yesterday, from the real Sydney clock)."""
    today = datetime.now(SYDNEY).date()
    day = today - timedelta(days=2)
    item = _item(
        appointment_at=f"{day.isoformat()}T10:30:00+11:00",
        appointment_date=day.isoformat(),
    )
    item.update(overrides)
    return item


def test_timer_returns_report_and_queries_range(monkeypatch):
    container = FakeContainer([_in_report_window(), _in_report_window(id="B-2",
                              name="Priya Nair", attended=True)])
    monkeypatch.setattr(fn, "_cosmos_container", lambda: container)
    report = fn.main(SimpleNamespace(past_due=False))
    assert isinstance(report, Report)
    assert report.summary["total"] == 2
    assert report.summary["noShow"] == 1
    assert len(container.queries) == 1
    query, parameters, cross = container.queries[0]
    assert "appointment_date >= @start" in query
    assert "appointment_date <= @end" in query
    today = datetime.now(SYDNEY).date()
    assert parameters == [
        {"name": "@start", "value": (today - timedelta(days=7)).isoformat()},
        {"name": "@end", "value": (today - timedelta(days=1)).isoformat()},
    ]
    assert cross is True
    assert report.csv.splitlines()[0] == \
        "date,patient,phone,status,remindersSent,outcome"


def test_timer_empty_window_returns_zero_rate(monkeypatch):
    container = FakeContainer([])
    monkeypatch.setattr(fn, "_cosmos_container", lambda: container)
    report = fn.main(SimpleNamespace(past_due=False))
    assert report.summary["noShowRate"] == 0.0
    assert "No appointments in this window." in report.text
    assert report.csv.splitlines() == \
        ["date,patient,phone,status,remindersSent,outcome"]
