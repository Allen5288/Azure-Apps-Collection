"""Day 4 tests: alert lifecycle, guards, check integration.

No Azure, no network: the in-memory store, a fake Cosmos
container for the point-read/upsert paths, and a fake
notification sender. Dates are fixed so escalation and
snooze behaviour never depends on the day the suite runs.
"""

from datetime import date, datetime, timedelta, timezone

import pytest

from shared.lifecycle import (
    InvalidTransition,
    alert_action_response,
    allowed_actions,
    auto_resolve_alerts,
    parse_alert_id,
    transition,
)
from shared.notify import notify_after_check
from shared.orderlist import build_order_list
from shared.store import (
    CosmosStockStore,
    InMemoryStockStore,
    run_low_stock_check,
)

TODAY = date(2026, 12, 22)
NOW = datetime(2026, 12, 22, 7, 30, tzinfo=timezone.utc)
YESTERDAY = TODAY - timedelta(days=1)


def stock(sku="PARA-500-24", quantity=6, reorder_point=10):
    return {
        "sku": sku,
        "name": "Paracetamol 500mg 24 pack",
        "quantity_on_hand": quantity,
        "reorder_point": reorder_point,
        "reorder_quantity": 48,
        "supplier": "Example Wholesaler",
    }


def store_with_alert(quantity=6, check_date=TODAY, now=NOW):
    store = InMemoryStockStore()
    store.upsert_stock(stock(quantity=quantity), now)
    summary = run_low_stock_check(store, check_date, now)
    assert summary["alerts_created"] == 1
    return store, summary["alerts"][0]


def act(store, alert, action, now=NOW, **extra):
    status, body = alert_action_response(store, {
        "alert_id": alert["id"], "action": action,
        "actor": "Sam", **extra,
    }, now)
    assert status == 200, body
    return body


# --- state machine -------------------------------------------------

def test_happy_path_open_acknowledged_ordered_resolved():
    store, alert = store_with_alert()
    body = act(store, alert, "acknowledge")
    assert body["alert"]["state"] == "acknowledged"
    assert body["alert"]["acknowledged_by"] == "Sam"
    assert body["alert"]["acknowledged_at"] == NOW.isoformat()
    body = act(store, alert, "ordered",
               expected_delivery_date="2026-12-24")
    assert body["alert"]["state"] == "ordered"
    assert body["alert"]["expected_delivery_date"] == "2026-12-24"
    body = act(store, alert, "resolve", note="delivery landed")
    assert body["alert"]["state"] == "resolved"
    assert body["alert"]["resolved_by"] == "Sam"
    actions = [h["action"] for h in body["alert"]["history"]]
    assert actions == ["raised", "acknowledge", "ordered", "resolve"]
    assert body["allowed_actions"] == []


def test_repeat_action_is_idempotent_no_op():
    store, alert = store_with_alert()
    act(store, alert, "acknowledge")
    body = act(store, alert, "acknowledge")
    assert body["changed"] is False
    assert len(body["alert"]["history"]) == 2  # raised + ack, once


def test_invalid_transitions_are_409_with_allowed_actions():
    store, alert = store_with_alert()
    act(store, alert, "ordered")
    status, body = alert_action_response(store, {
        "alert_id": alert["id"], "action": "reopen",
        "actor": "Sam",
    }, NOW)
    assert status == 409
    assert body["state"] == "ordered"
    assert set(body["allowed_actions"]) == {"acknowledge", "resolve"}
    act(store, alert, "resolve")
    status, body = alert_action_response(store, {
        "alert_id": alert["id"], "action": "acknowledge",
        "actor": "Sam",
    }, NOW)
    assert status == 409
    assert body["allowed_actions"] == []


def test_transition_raises_and_does_not_mutate_input():
    _, alert = store_with_alert()
    with pytest.raises(InvalidTransition):
        transition({**alert, "state": "resolved"},
                   "acknowledge", "Sam", NOW)
    updated, changed = transition(alert, "acknowledge", "Sam", NOW)
    assert changed and updated["state"] == "acknowledged"
    assert alert["state"] == "open"


def test_malformed_requests_are_422_and_unknown_alert_404():
    store, alert = store_with_alert()
    for payload in (
        {"alert_id": alert["id"], "action": "explode",
         "actor": "Sam"},
        {"alert_id": alert["id"], "action": "acknowledge"},
        {"alert_id": alert["id"], "action": "acknowledge",
         "actor": "  "},
        {"alert_id": "not-an-alert", "action": "acknowledge",
         "actor": "Sam"},
        {"action": "acknowledge", "actor": "Sam"},
    ):
        status, _ = alert_action_response(store, payload, NOW)
        assert status == 422, payload
    status, _ = alert_action_response(store, {
        "alert_id": "alert-PARA-500-24-2026-12-20",
        "action": "acknowledge", "actor": "Sam",
    }, NOW)
    assert status == 404


def test_snooze_requires_a_sane_future_date():
    store, alert = store_with_alert()
    for extra in ({}, {"snooze_until": "2026-12-22"},
                  {"snooze_until": "2027-03-01"},
                  {"snooze_until": "next week"}):
        status, _ = alert_action_response(store, {
            "alert_id": alert["id"], "action": "snooze",
            "actor": "Sam", **extra,
        }, NOW)
        assert status == 422, extra
    body = act(store, alert, "snooze", snooze_until="2026-12-28",
               note="supplier closed over Christmas")
    assert body["alert"]["state"] == "snoozed"
    assert body["alert"]["snoozed_until"] == "2026-12-28"


def test_parse_alert_id_recovers_sku_and_sequence():
    assert parse_alert_id("alert-PARA-500-24-2026-12-22") == (
        "PARA-500-24", TODAY, 1)
    assert parse_alert_id("alert-PARA-500-24-2026-12-22-3") == (
        "PARA-500-24", TODAY, 3)
    with pytest.raises(ValueError):
        parse_alert_id("stock-PARA-500-24")


# --- check integration ---------------------------------------------

def test_ordered_line_stops_realerting_next_day():
    store, alert = store_with_alert(
        check_date=YESTERDAY,
        now=NOW - timedelta(days=1),
    )
    act(store, alert, "ordered", now=NOW - timedelta(days=1))
    summary = run_low_stock_check(store, TODAY, NOW)
    assert summary["alerts_created"] == 0
    assert summary["alerts_suppressed_active"] == 1
    assert len(store.list_alerts()) == 1


def test_resolved_line_dropping_again_raises_fresh_alert():
    store, alert = store_with_alert()
    act(store, alert, "resolve", note="found a box out the back")
    summary = run_low_stock_check(store, TODAY, NOW)
    assert summary["alerts_created"] == 1
    assert summary["alerts_fresh_after_resolved"] == 1
    fresh = summary["alerts"][0]
    assert fresh["id"] == alert["id"] + "-2"
    assert fresh["state"] == "open"
    # The resolved original keeps its own audit trail.
    assert store.get_alert(alert["id"])["state"] == "resolved"
    # And a re-run now suppresses against the fresh alert.
    again = run_low_stock_check(store, TODAY, NOW)
    assert again["alerts_created"] == 0
    assert again["alerts_suppressed_duplicate"] == 1


def test_restock_auto_resolves_active_alerts():
    store, alert = store_with_alert()
    act(store, alert, "ordered")
    store.upsert_stock(stock(quantity=60), NOW)
    resolved = auto_resolve_alerts(store, "PARA-500-24", NOW)
    assert [a["id"] for a in resolved] == [alert["id"]]
    stored = store.get_alert(alert["id"])
    assert stored["state"] == "resolved"
    assert stored["resolved_by"] == "system"
    assert "recovered" in stored["history"][-1]["note"]


def test_check_auto_resolves_when_count_recovered():
    store, alert = store_with_alert(
        check_date=YESTERDAY, now=NOW - timedelta(days=1))
    store.upsert_stock(stock(quantity=60), NOW)
    summary = run_low_stock_check(store, TODAY, NOW)
    assert summary["alerts_auto_resolved"] == 1
    assert summary["alerts_created"] == 0
    assert store.get_alert(alert["id"])["state"] == "resolved"


def test_unacknowledged_alert_escalates_once_per_day():
    store, alert = store_with_alert(
        check_date=YESTERDAY, now=NOW - timedelta(days=1))
    summary = run_low_stock_check(store, TODAY, NOW)
    assert summary["alerts_escalated"] == 1
    stored = store.get_alert(alert["id"])
    assert stored["escalation_level"] == 1
    assert stored["state"] == "open"
    # Same-day re-run: no second bump, no fresh alert either.
    again = run_low_stock_check(store, TODAY, NOW)
    assert again["alerts_escalated"] == 0
    assert store.get_alert(alert["id"])["escalation_level"] == 1
    # Acknowledged alerts do not escalate.
    act(store, alert, "acknowledge")
    tomorrow = run_low_stock_check(
        store, TODAY + timedelta(days=1), NOW + timedelta(days=1))
    assert tomorrow["alerts_escalated"] == 0


def test_overdue_order_escalates():
    store, alert = store_with_alert(
        check_date=YESTERDAY, now=NOW - timedelta(days=1))
    act(store, alert, "ordered", now=NOW - timedelta(days=1),
        expected_delivery_date="2026-12-21")
    summary = run_low_stock_check(store, TODAY, NOW)
    assert summary["alerts_escalated"] == 1
    assert summary["escalated_alerts"][0]["state"] == "ordered"


def test_snooze_wakes_on_its_date_without_a_duplicate():
    store, alert = store_with_alert(
        check_date=YESTERDAY, now=NOW - timedelta(days=1))
    act(store, alert, "snooze", now=NOW - timedelta(days=1),
        snooze_until="2026-12-22")
    summary = run_low_stock_check(store, TODAY, NOW)
    stored = store.get_alert(alert["id"])
    assert stored["state"] == "open"
    assert stored["snoozed_until"] is None
    # Woken alert is active, so no duplicate is raised. It
    # was raised yesterday and is open again, so the
    # unacknowledged-overnight escalation applies.
    assert summary["alerts_created"] == 0
    assert summary["alerts_escalated"] == 1


def test_snoozed_future_alert_suppresses_and_stays_off_list():
    store, alert = store_with_alert()
    act(store, alert, "snooze", snooze_until="2026-12-28")
    result = build_order_list(store.list_alerts(TODAY), TODAY)
    assert result["totals"]["lines"] == 0
    assert result["excluded"] == {
        "ordered": 0, "resolved": 0, "snoozed": 1}


def test_order_list_excludes_ordered_and_resolved():
    store, alert = store_with_alert()
    act(store, alert, "ordered")
    result = build_order_list(store.list_alerts(TODAY), TODAY)
    assert result["totals"]["lines"] == 0
    assert result["excluded"]["ordered"] == 1
    act(store, alert, "resolve")
    result = build_order_list(store.list_alerts(TODAY), TODAY)
    assert result["excluded"]["resolved"] == 1


def test_acknowledged_line_stays_on_order_list():
    store, alert = store_with_alert()
    act(store, alert, "acknowledge")
    result = build_order_list(store.list_alerts(TODAY), TODAY)
    assert result["totals"]["lines"] == 1
    assert result["items"][0]["state"] == "acknowledged"


# --- notification + store seams ------------------------------------

class FakeSender:
    channel = "fake"

    def __init__(self):
        self.sent = []

    def send(self, notification):
        self.sent.append(notification)


def test_escalation_only_morning_still_notifies_once():
    store, alert = store_with_alert(
        check_date=YESTERDAY, now=NOW - timedelta(days=1))
    summary = run_low_stock_check(store, TODAY, NOW)
    assert summary["alerts_created"] == 0
    sender = FakeSender()
    result = notify_after_check(store, summary, TODAY, sender)
    assert result["sent"] is True
    assert result["escalated"] == 1
    assert "escalated" in sender.sent[0]["subject"]
    # Re-run: nothing new, nothing escalated, no second send.
    again = run_low_stock_check(store, TODAY, NOW)
    result = notify_after_check(store, again, TODAY, sender)
    assert result["sent"] is False
    assert len(sender.sent) == 1


class FakeCosmosError(Exception):
    def __init__(self, status_code):
        self.status_code = status_code


class FakeContainer:
    """Honours the 404/409 behaviour the store relies on."""

    def __init__(self):
        self.items = {}

    def read_item(self, item, partition_key):
        doc = self.items.get((partition_key, item))
        if doc is None:
            raise FakeCosmosError(404)
        return dict(doc)

    def upsert_item(self, document):
        self.items[(document["sku"], document["id"])] = dict(document)
        return dict(document)

    def create_item(self, document):
        key = (document["sku"], document["id"])
        if key in self.items:
            raise FakeCosmosError(409)
        self.items[key] = dict(document)
        return dict(document)

    def query_items(self, query, parameters,
                    enable_cross_partition_query):
        wanted = {p["name"]: p["value"] for p in parameters}
        return [
            dict(d) for d in self.items.values()
            if d.get("type") == wanted["@type"]
            and ("@check_date" not in wanted
                 or d.get("check_date") == wanted["@check_date"])
        ]


def test_cosmos_get_and_update_alert_round_trip():
    store = CosmosStockStore(FakeContainer())
    store.upsert_stock(stock(), NOW)
    summary = run_low_stock_check(store, TODAY, NOW)
    alert = summary["alerts"][0]
    fetched = store.get_alert(alert["id"])
    assert fetched["state"] == "open"
    assert "type" not in fetched
    body = act(store, alert, "acknowledge")
    assert body["alert"]["state"] == "acknowledged"
    assert store.get_alert(alert["id"])["acknowledged_by"] == "Sam"
    assert store.get_alert(
        "alert-PARA-500-24-2026-12-20") is None
    with pytest.raises(KeyError):
        store.update_alert({**alert, "id": "alert-XXX-1-2026-12-22"})


def test_allowed_actions_follow_the_machine():
    _, alert = store_with_alert()
    assert set(allowed_actions(alert)) == {
        "acknowledge", "ordered", "snooze", "resolve"}
    assert allowed_actions({**alert, "state": "resolved"}) == []
