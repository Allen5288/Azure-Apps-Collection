"""Tests for shared.intake — validation, triage, queue envelope.

Pure logic only: nothing here touches Azure. Dates are fixed
Sydney moments so the callback-by rules are checked exactly,
including the weekend roll-over.
"""

import json
from datetime import datetime, timezone

import pytest

from shared.intake import (
    SYDNEY,
    build_message,
    callback_by,
    idempotency_key,
    normalise_phone,
    parse_queue_message,
    process_message,
    triage,
    validate_intake,
)


def _form(**overrides):
    form = {
        "name": "Alex Chen",
        "phone": "0412 345 678",
        "email": "Alex@Example.com",
        "reason": "Lower back pain after gardening",
        "pain_score": 4,
        "preferred_days": ["mon", "wed"],
        "consent": True,
    }
    form.update(overrides)
    return form


# --- validation -------------------------------------------------


def test_valid_form_is_cleaned():
    cleaned = validate_intake(_form(name="  Alex   Chen ", extra_field="drop me"))
    assert cleaned["name"] == "Alex Chen"
    assert cleaned["phone"] == "+61412345678"
    assert cleaned["email"] == "alex@example.com"
    assert "extra_field" not in cleaned


@pytest.mark.parametrize(
    "raw", ["0412345678", "0412 345 678", "+61412345678", "+61 412 345 678"]
)
def test_phone_formats_normalise_the_same(raw):
    assert normalise_phone(raw) == "+61412345678"


@pytest.mark.parametrize("raw", ["", "12345", "0212345678", "+14125550123"])
def test_bad_phone_is_rejected(raw):
    with pytest.raises(ValueError, match="Australian mobile"):
        normalise_phone(raw)


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"name": ""}, "name is required"),
        ({"reason": "  "}, "reason is required"),
        ({"email": "not-an-email"}, "email"),
        ({"pain_score": 11}, "pain_score"),
        ({"pain_score": True}, "pain_score"),
        ({"pain_score": 4.5}, "pain_score"),
        ({"preferred_days": ["monday"]}, "preferred_days"),
        ({"consent": False}, "consent is required"),
        ({"consent": "yes"}, "consent is required"),
    ],
)
def test_invalid_forms_are_rejected(overrides, message):
    with pytest.raises(ValueError, match=message):
        validate_intake(_form(**overrides))


def test_preferred_days_deduplicated_in_order():
    cleaned = validate_intake(_form(preferred_days=["Wed", "mon", "wed"]))
    assert cleaned["preferred_days"] == ["wed", "mon"]


def test_optional_fields_may_be_missing():
    cleaned = validate_intake(
        {"name": "Sam", "phone": "0400000000", "reason": "Sore knee", "consent": True}
    )
    assert cleaned["email"] == ""
    assert cleaned["pain_score"] is None
    assert cleaned["preferred_days"] == []


# --- triage -----------------------------------------------------


def test_routine_enquiry():
    decision = triage(validate_intake(_form()))
    assert decision["priority"] == "routine"
    assert decision["route"] == "front-desk-callback"


def test_high_pain_is_urgent():
    decision = triage(validate_intake(_form(pain_score=8)))
    assert decision["priority"] == "urgent"
    assert decision["route"] == "practitioner-review"


def test_escalation_words_are_urgent_even_with_low_pain():
    decision = triage(
        validate_intake(_form(reason="Back pain with numbness in my foot", pain_score=2))
    )
    assert decision["priority"] == "urgent"
    assert decision["triage_reasons"] == ["numbness"]


def test_mid_pain_is_soon():
    assert triage(validate_intake(_form(pain_score=5)))["priority"] == "soon"


# --- callback-by ------------------------------------------------

# Monday 2026-12-14, 10:00 Sydney.
MON_10AM = datetime(2026, 12, 14, 10, 0, tzinfo=SYDNEY)
# Friday 2026-12-18, 18:30 Sydney — after the desk closes.
FRI_EVENING = datetime(2026, 12, 18, 18, 30, tzinfo=SYDNEY)


def test_urgent_same_business_day_before_close():
    assert callback_by("urgent", MON_10AM) == MON_10AM.replace(hour=17)


def test_urgent_after_hours_rolls_to_next_business_morning():
    # Friday evening -> Monday 10:00, not Saturday.
    result = callback_by("urgent", FRI_EVENING)
    assert (result.weekday(), result.hour) == (0, 10)
    assert result.date().isoformat() == "2026-12-21"


def test_soon_and_routine_skip_the_weekend():
    assert callback_by("soon", FRI_EVENING).date().isoformat() == "2026-12-21"
    assert callback_by("routine", FRI_EVENING).date().isoformat() == "2026-12-22"


# --- queue envelope ---------------------------------------------


def test_message_round_trip_and_record_shape():
    cleaned = validate_intake(_form(pain_score=9))
    envelope = build_message(cleaned, "intake-abc123", MON_10AM)
    record = process_message(
        json.dumps(envelope).encode(), datetime(2026, 12, 14, 0, 5, tzinfo=timezone.utc)
    )
    assert record["intake_id"] == "intake-abc123"
    assert record["status"] == "triaged"
    assert record["priority"] == "urgent"
    assert record["phone"] == "+61412345678"
    assert record["callback_by"].startswith("2026-12-14T17:00")


def test_idempotency_key_matches_for_a_double_submit():
    first = validate_intake(_form())
    second = validate_intake(_form(phone="+61 412 345 678"))
    assert idempotency_key(first) == idempotency_key(second)
    other = validate_intake(_form(reason="Shoulder pain"))
    assert idempotency_key(first) != idempotency_key(other)


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[1, 2]",
        json.dumps({"version": 99, "intake_id": "x", "intake": _form()}).encode(),
        json.dumps({"version": 1, "intake": _form()}).encode(),
        # A hand-edited message cannot skip validation.
        json.dumps(
            {"version": 1, "intake_id": "x", "intake": _form(consent=False)}
        ).encode(),
    ],
)
def test_unprocessable_messages_raise_for_the_poison_queue(body):
    with pytest.raises(ValueError):
        parse_queue_message(body)
