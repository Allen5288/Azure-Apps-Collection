"""Store + status tests for day 2 (Cosmos persistence).

No Azure: the Cosmos store is exercised against a fake
container with the same two methods the real SDK exposes, and
the status shaping is pure.
"""

import pytest

from shared.store import (
    CosmosIntakeStore,
    InMemoryIntakeStore,
    get_store,
    public_status,
)

RECORD = {
    "id": "intake-abc123",
    "intake_id": "intake-abc123",
    "idempotency_key": "secret-ish-key",
    "phone": "+61412345678",
    "name": "Alex Chen",
    "email": "",
    "reason": "Lower back pain",
    "pain_score": 4,
    "preferred_days": ["mon"],
    "status": "triaged",
    "priority": "routine",
    "route": "front-desk-callback",
    "callback_window": "within 2 business days",
    "callback_by": "2026-12-17T17:00:00+11:00",
    "triage_reasons": ["no escalation words and pain below 5"],
    "submitted_at": "2026-12-15T00:00:00+00:00",
    "processed_at": "2026-12-15T00:00:05+00:00",
}


class FakeContainer:
    def __init__(self):
        self.items = {}
        self.queries = []

    def upsert_item(self, record):
        self.items[record["id"]] = dict(record)
        return dict(record)

    def query_items(self, query, parameters, enable_cross_partition_query=False):
        self.queries.append((query, parameters, enable_cross_partition_query))
        wanted = parameters[0]["value"]
        return [dict(r) for r in self.items.values() if r["id"] == wanted]


def test_memory_store_round_trip_and_miss():
    store = InMemoryIntakeStore()
    assert store.get_by_id("intake-abc123") is None
    store.upsert(RECORD)
    assert store.get_by_id("intake-abc123")["name"] == "Alex Chen"


def test_memory_store_upsert_overwrites_same_id():
    store = InMemoryIntakeStore()
    store.upsert(RECORD)
    store.upsert({**RECORD, "priority": "urgent"})
    assert store.get_by_id("intake-abc123")["priority"] == "urgent"


def test_cosmos_store_upsert_and_cross_partition_lookup():
    container = FakeContainer()
    store = CosmosIntakeStore(container)
    store.upsert(RECORD)
    found = store.get_by_id("intake-abc123")
    assert found["phone"] == "+61412345678"
    assert store.get_by_id("intake-nope") is None
    # Lookup by id cannot know the /phone partition.
    assert container.queries[0][2] is True


def test_get_store_without_settings_is_memory():
    assert isinstance(get_store({}), InMemoryIntakeStore)


def test_get_store_partial_settings_raise_listing_missing():
    with pytest.raises(ValueError, match="COSMOS_KEY"):
        get_store({"COSMOS_ENDPOINT": "https://x.documents.azure.com:443/"})


def test_public_status_hides_internals():
    status = public_status(RECORD)
    assert status["priority"] == "routine"
    assert status["callback_by"].startswith("2026-12-17")
    assert "idempotency_key" not in status
    assert "triage_reasons" not in status
    assert "reason" not in status
