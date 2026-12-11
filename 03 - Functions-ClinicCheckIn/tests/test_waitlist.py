"""Tests for shared.waitlist — the pure waitlist rules.

No Azure imports, no Cosmos DB: the join validation, the queue
order, the offer selection and expiry, the claim rules, and the
list view. The endpoints are covered in test_waitlist_function.py.
"""

from datetime import datetime, timedelta

import pytest

from shared.checkin import SYDNEY
from shared.waitlist import (
    OFFER_WINDOW_MIN,
    claim,
    new_entry,
    offer_fields,
    offer_status,
    parse_join,
    position,
    queue,
    select_offer,
    waitlist_view,
)

NOW = datetime(2026, 12, 12, 9, 0, tzinfo=SYDNEY)


def _fields(**overrides):
    fields = {
        "name": "Sam Lee",
        "phone": "+61412345678",
        "practitioner": "Emma Walsh",
        "date": NOW.date(),
        "session_type": "initial",
    }
    fields.update(overrides)
    return fields


def _entry(**overrides):
    item = new_entry(_fields(), NOW)
    item.update(overrides)
    return item


def _booking(**overrides):
    item = {
        "id": "B-1",
        "booking_id": "B-1",
        "name": "Alex Chen",
        "phone": "+61499999999",
        "practitioner": "Emma Walsh",
        "appointment_at": "2026-12-12T10:30:00+11:00",
        "appointment_date": "2026-12-12",
        "status": "cancelled",
        "cancelled_at": "2026-12-12T08:00:00+11:00",
        "cancellation_reason": "patient unwell",
    }
    item.update(overrides)
    return item


# --- parse_join --------------------------------------------------------


def test_parse_join_happy_path_trims_and_keeps_types():
    fields = parse_join(
        {
            "name": "  Sam Lee  ",
            "phone": "+61412345678",
            "practitioner": "Emma Walsh",
            "date": "2026-12-12",
            "session_type": "  initial  ",
        },
        NOW,
    )

    assert fields["name"] == "Sam Lee"
    assert fields["phone"] == "+61412345678"
    assert fields["practitioner"] == "Emma Walsh"
    assert fields["date"].isoformat() == "2026-12-12"
    assert fields["session_type"] == "initial"


def test_parse_join_session_type_is_optional():
    fields = parse_join(
        {
            "name": "Sam Lee",
            "phone": "+61412345678",
            "practitioner": "Emma Walsh",
            "date": "2026-12-12",
        },
        NOW,
    )

    assert fields["session_type"] is None


def test_parse_join_blank_session_type_is_no_session_type():
    fields = parse_join(
        {
            "name": "Sam Lee",
            "phone": "+61412345678",
            "practitioner": "Emma Walsh",
            "date": "2026-12-12",
            "session_type": "   ",
        },
        NOW,
    )

    assert fields["session_type"] is None


def test_parse_join_missing_name_is_an_error():
    with pytest.raises(ValueError, match="name is required"):
        parse_join(
            {
                "phone": "+61412345678",
                "practitioner": "Emma Walsh",
                "date": "2026-12-12",
            },
            NOW,
        )


def test_parse_join_blank_name_is_an_error():
    with pytest.raises(ValueError, match="name is required"):
        parse_join(
            {
                "name": "   ",
                "phone": "+61412345678",
                "practitioner": "Emma Walsh",
                "date": "2026-12-12",
            },
            NOW,
        )


def test_parse_join_overlong_name_is_an_error():
    with pytest.raises(ValueError, match="100 characters or fewer"):
        parse_join(
            {
                "name": "x" * 101,
                "phone": "+61412345678",
                "practitioner": "Emma Walsh",
                "date": "2026-12-12",
            },
            NOW,
        )


def test_parse_join_bad_phone_is_an_error():
    with pytest.raises(ValueError, match="Australian mobile"):
        parse_join(
            {
                "name": "Sam Lee",
                "phone": "0412345678",
                "practitioner": "Emma Walsh",
                "date": "2026-12-12",
            },
            NOW,
        )


def test_parse_join_missing_phone_is_an_error():
    with pytest.raises(ValueError, match="Australian mobile"):
        parse_join(
            {
                "name": "Sam Lee",
                "practitioner": "Emma Walsh",
                "date": "2026-12-12",
            },
            NOW,
        )


def test_parse_join_missing_practitioner_is_an_error():
    with pytest.raises(ValueError, match="practitioner is required"):
        parse_join(
            {
                "name": "Sam Lee",
                "phone": "+61412345678",
                "date": "2026-12-12",
            },
            NOW,
        )


def test_parse_join_bad_date_format_is_an_error():
    with pytest.raises(ValueError, match="date must be YYYY-MM-DD"):
        parse_join(
            {
                "name": "Sam Lee",
                "phone": "+61412345678",
                "practitioner": "Emma Walsh",
                "date": "12/12/2026",
            },
            NOW,
        )


def test_parse_join_impossible_date_is_an_error():
    with pytest.raises(ValueError, match="date must be YYYY-MM-DD"):
        parse_join(
            {
                "name": "Sam Lee",
                "phone": "+61412345678",
                "practitioner": "Emma Walsh",
                "date": "2026-02-30",
            },
            NOW,
        )


def test_parse_join_past_date_is_an_error():
    with pytest.raises(ValueError, match="is in the past"):
        parse_join(
            {
                "name": "Sam Lee",
                "phone": "+61412345678",
                "practitioner": "Emma Walsh",
                "date": "2026-12-11",
            },
            NOW,
        )


def test_parse_join_today_is_allowed():
    fields = parse_join(
        {
            "name": "Sam Lee",
            "phone": "+61412345678",
            "practitioner": "Emma Walsh",
            "date": "2026-12-12",
        },
        NOW,
    )

    assert fields["date"].isoformat() == "2026-12-12"


def test_parse_join_non_string_session_type_is_an_error():
    with pytest.raises(ValueError, match="session_type must be a string"):
        parse_join(
            {
                "name": "Sam Lee",
                "phone": "+61412345678",
                "practitioner": "Emma Walsh",
                "date": "2026-12-12",
                "session_type": 60,
            },
            NOW,
        )


def test_parse_join_naive_now_is_an_error():
    with pytest.raises(ValueError, match="timezone-aware"):
        parse_join(
            {
                "name": "Sam Lee",
                "phone": "+61412345678",
                "practitioner": "Emma Walsh",
                "date": "2026-12-12",
            },
            datetime(2026, 12, 12, 9, 0),
        )


# --- new_entry ---------------------------------------------------------


def test_new_entry_starts_waiting_with_no_offer():
    entry = new_entry(_fields(), NOW)

    assert entry["id"].startswith("W-")
    assert entry["kind"] == "waitlist"
    assert entry["name"] == "Sam Lee"
    assert entry["phone"] == "+61412345678"
    assert entry["practitioner"] == "Emma Walsh"
    assert entry["appointment_date"] == "2026-12-12"
    assert entry["session_type"] == "initial"
    assert entry["waitlisted_at"] == NOW.isoformat()
    assert entry["status"] == "waiting"
    assert entry["offered_booking_id"] is None
    assert entry["offered_at"] is None
    assert entry["offer_expires_at"] is None
    assert entry["claimed_at"] is None


def test_new_entry_ids_are_unique():
    first = new_entry(_fields(), NOW)
    second = new_entry(_fields(), NOW)

    assert first["id"] != second["id"]


# --- queue and position ------------------------------------------------


def test_queue_orders_by_join_time_then_id():
    late = _entry(id="W-aaa", waitlisted_at=(NOW + timedelta(minutes=5)).isoformat())
    early = _entry(id="W-bbb", waitlisted_at=NOW.isoformat())
    same_time = _entry(
        id="W-ccc", waitlisted_at=NOW.isoformat(), phone="+61411111111"
    )

    lined_up = queue([late, early, same_time], "Emma Walsh", NOW.date())

    assert [entry["id"] for entry in lined_up] == ["W-bbb", "W-ccc", "W-aaa"]


def test_queue_filters_other_practitioner_and_day():
    other_practitioner = _entry(practitioner="Liam Chen")
    other_day = _entry(appointment_date="2026-12-13")
    claimed = _entry(status="claimed")
    mine = _entry()

    lined_up = queue(
        [other_practitioner, other_day, claimed, mine],
        "Emma Walsh",
        NOW.date(),
    )

    assert lined_up == [mine]


def test_queue_keeps_offered_entries_in_line():
    offered = _entry(
        status="offered",
        offered_booking_id="B-1",
        offered_at=NOW.isoformat(),
        offer_expires_at=(NOW + timedelta(hours=2)).isoformat(),
    )

    assert queue([offered], "Emma Walsh", NOW.date()) == [offered]


def test_queue_ignores_bookings():
    booking = _booking()
    mine = _entry()

    assert queue([booking, mine], "Emma Walsh", NOW.date()) == [mine]


def test_queue_practitioner_match_is_case_insensitive():
    entry = _entry(practitioner="emma walsh")

    assert queue([entry], "Emma Walsh", NOW.date()) == [entry]


def test_position_is_one_based_in_line_order():
    first = _entry(id="W-1", waitlisted_at=NOW.isoformat())
    second = _entry(
        id="W-2",
        waitlisted_at=(NOW + timedelta(minutes=5)).isoformat(),
        phone="+61411111111",
    )
    entries = [second, first]

    assert position(first, entries) == 1
    assert position(second, entries) == 2


def test_position_is_none_when_not_in_line():
    claimed = _entry(status="claimed")

    assert position(claimed, [claimed]) is None
    assert position(_entry(), []) is None


# --- offer status and selection ----------------------------------------


def test_offer_status_waiting_is_waiting():
    assert offer_status(_entry(), NOW) == "waiting"


def test_offer_status_offered_is_offered_inside_the_window():
    entry = _entry(
        status="offered",
        offered_booking_id="B-1",
        offered_at=NOW.isoformat(),
        offer_expires_at=(NOW + timedelta(hours=2)).isoformat(),
    )

    assert offer_status(entry, NOW + timedelta(minutes=30)) == "offered"


def test_offer_status_expired_after_the_window_without_a_write():
    entry = _entry(
        status="offered",
        offered_booking_id="B-1",
        offered_at=NOW.isoformat(),
        offer_expires_at=(NOW + timedelta(hours=2)).isoformat(),
    )

    # The stored status is still "offered" — expiry is derived,
    # not written by a sweeper.
    assert offer_status(entry, NOW + timedelta(hours=2, minutes=1)) == "expired"
    assert entry["status"] == "offered"


def test_offer_status_at_exactly_the_expiry_still_stands():
    entry = _entry(
        status="offered",
        offered_booking_id="B-1",
        offered_at=NOW.isoformat(),
        offer_expires_at=(NOW + timedelta(hours=2)).isoformat(),
    )

    assert offer_status(entry, NOW + timedelta(hours=2)) == "offered"


def test_offer_fields_set_a_two_hour_window():
    fields = offer_fields("B-1", NOW)

    assert fields["status"] == "offered"
    assert fields["offered_booking_id"] == "B-1"
    assert fields["offered_at"] == NOW.isoformat()
    assert fields["offer_expires_at"] == (
        NOW + timedelta(minutes=OFFER_WINDOW_MIN)
    ).isoformat()


def test_select_offer_picks_the_first_waiting_patient():
    second = _entry(
        id="W-2",
        waitlisted_at=(NOW + timedelta(minutes=5)).isoformat(),
        phone="+61411111111",
    )
    first = _entry(id="W-1", waitlisted_at=NOW.isoformat())

    assert select_offer(_booking(), [second, first]) == first


def test_select_offer_skips_offered_and_claimed_entries():
    offered = _entry(
        id="W-1",
        status="offered",
        offered_booking_id="B-9",
        offered_at=NOW.isoformat(),
        offer_expires_at=(NOW + timedelta(hours=2)).isoformat(),
    )
    claimed = _entry(id="W-2", status="claimed")
    waiting = _entry(id="W-3", phone="+61411111111")

    assert select_offer(_booking(), [offered, claimed, waiting]) == waiting


def test_select_offer_is_none_when_nobody_waits():
    assert select_offer(_booking(), []) is None
    assert select_offer(_booking(), [_entry(practitioner="Liam Chen")]) is None
    assert (
        select_offer(_booking(), [_entry(appointment_date="2026-12-13")])
        is None
    )


def test_select_offer_is_none_when_the_booking_has_no_day():
    booking = _booking(appointment_date="", appointment_at="")

    assert select_offer(booking, [_entry()]) is None


# --- claim -------------------------------------------------------------


def _offered_entry(**overrides):
    item = _entry(
        status="offered",
        offered_booking_id="B-1",
        offered_at=NOW.isoformat(),
        offer_expires_at=(NOW + timedelta(hours=2)).isoformat(),
    )
    item.update(overrides)
    return item


def test_claim_rebooks_the_freed_booking_to_the_waitlisted_patient():
    entry_fields, booking_fields = claim(
        _offered_entry(), _booking(), NOW + timedelta(minutes=30)
    )

    assert entry_fields == {
        "status": "claimed",
        "claimed_at": (NOW + timedelta(minutes=30)).isoformat(),
    }
    assert booking_fields["name"] == "Sam Lee"
    assert booking_fields["phone"] == "+61412345678"
    assert booking_fields["attended"] is False
    assert booking_fields["checked_in_at"] == ""
    assert booking_fields["check_in_status"] is None


def test_claim_at_exactly_the_expiry_still_stands():
    entry_fields, _ = claim(
        _offered_entry(), _booking(), NOW + timedelta(hours=2)
    )

    assert entry_fields["status"] == "claimed"


def test_claim_never_offered_is_an_error():
    with pytest.raises(ValueError, match="no live offer"):
        claim(_entry(), _booking(), NOW)


def test_claim_expired_offer_is_an_error_naming_the_expiry():
    with pytest.raises(ValueError, match="expired at 11:00 Sydney time"):
        claim(
            _offered_entry(),
            _booking(),
            NOW + timedelta(hours=2, minutes=1),
        )


def test_claim_already_claimed_is_an_error():
    with pytest.raises(ValueError, match="already claimed"):
        claim(
            _offered_entry(
                status="claimed", claimed_at=NOW.isoformat()
            ),
            _booking(),
            NOW,
        )


def test_claim_missing_booking_is_an_error():
    with pytest.raises(ValueError, match="no longer exists"):
        claim(_offered_entry(), None, NOW)


def test_claim_booking_no_longer_cancelled_is_an_error():
    booking = _booking()
    del booking["status"]

    with pytest.raises(ValueError, match="no longer cancelled"):
        claim(_offered_entry(), booking, NOW)


def test_claim_non_waitlist_entry_is_an_error():
    with pytest.raises(ValueError, match="not a waitlist entry"):
        claim(_booking(), _booking(), NOW)


def test_claim_naive_now_is_an_error():
    with pytest.raises(ValueError, match="timezone-aware"):
        claim(
            _offered_entry(),
            _booking(),
            datetime(2026, 12, 12, 9, 30),
        )


# --- waitlist view -----------------------------------------------------


def test_waitlist_view_rows_in_line_order_with_positions_and_summary():
    second = _entry(
        id="W-2",
        waitlisted_at=(NOW + timedelta(minutes=5)).isoformat(),
        phone="+61411111111",
        name="Jo Park",
    )
    first = _entry(id="W-1", waitlisted_at=NOW.isoformat())

    view = waitlist_view([second, first], "Emma Walsh", NOW.date(), NOW)

    assert view["practitioner"] == "Emma Walsh"
    assert view["date"] == "2026-12-12"
    assert [row["waitlist_id"] for row in view["entries"]] == ["W-1", "W-2"]
    assert [row["position"] for row in view["entries"]] == [1, 2]
    assert view["entries"][1]["name"] == "Jo Park"
    assert view["summary"] == {
        "total": 2,
        "waiting": 2,
        "offered": 0,
        "expired": 0,
    }


def test_waitlist_view_shows_an_expired_offer_as_expired():
    entry = _offered_entry()

    view = waitlist_view(
        [entry], "Emma Walsh", NOW.date(), NOW + timedelta(hours=3)
    )

    assert view["entries"][0]["status"] == "expired"
    assert view["summary"] == {
        "total": 1,
        "waiting": 0,
        "offered": 0,
        "expired": 1,
    }


def test_waitlist_view_leaves_claimed_entries_and_bookings_off():
    claimed = _entry(status="claimed")
    booking = _booking()

    view = waitlist_view(
        [claimed, booking], "Emma Walsh", NOW.date(), NOW
    )

    assert view["entries"] == []
    assert view["summary"] == {
        "total": 0,
        "waiting": 0,
        "offered": 0,
        "expired": 0,
    }
