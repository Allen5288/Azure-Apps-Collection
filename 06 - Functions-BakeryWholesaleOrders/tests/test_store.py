"""Day-2 storage (plus day-3 claims, day-4 updates): Cosmos DB
behind the day-1 store interface.

No live Azure and no azure-cosmos install: a fake container stands
in for the SDK's ContainerProxy, honouring the two behaviours the
store relies on -- id uniqueness within a partition (409 on a
duplicate create) and 404 on a missing point read -- and recording
how each query was scoped, so the tests can prove the bake-sheet
read stays in one partition.
"""

import copy
from datetime import datetime

import pytest

from shared.orders import SYDNEY, amend_order, cancel_order, validate_order
from shared.store import (
    CosmosOrderStore,
    IdempotencyConflict,
    InMemoryStore,
    OrderVersionConflict,
    build_cosmos_store,
    cosmos_settings,
    get_store,
    reset_store,
)

THU_10AM = datetime(2026, 12, 24, 10, 0, tzinfo=SYDNEY)
FULL_ENV = {
    "COSMOS_ENDPOINT": "https://bakery-orders.example.documents.azure.com:443/",
    "COSMOS_KEY": "test-key-not-a-real-secret",
    "COSMOS_DATABASE": "bakery-orders",
    "COSMOS_CONTAINER": "orders",
}


def make_order(**overrides):
    payload = {
        "cafe_name": "Corner Cup",
        "contact_email": "orders@cornercup.example",
        "suburb": "Newtown",
        "delivery_date": "2026-12-25",
        "items": [{"sku": "SD-800", "quantity": 10}],
        "idempotency_key": "corner-cup-2026-12-25",
    }
    payload.update(overrides)
    return validate_order(payload, now=THU_10AM)


class FakeCosmosError(Exception):
    def __init__(self, status_code):
        super().__init__(f"fake cosmos error {status_code}")
        self.status_code = status_code


class FakeContainer:
    """Documents keyed by (partition value, id), like Cosmos."""

    def __init__(self):
        self.documents = {}
        self.queries = []  # (parameters, partition_key, cross_partition)
        self.race_on_create = False

    def create_item(self, document):
        key = (document["delivery_date"], document["id"])
        if key in self.documents:
            raise FakeCosmosError(409)
        stored = {**copy.deepcopy(document),
                  "_rid": "fake", "_etag": "fake", "_ts": 0}
        self.documents[key] = stored
        if self.race_on_create:
            # Another instance created the same order first and
            # this create lost: the document exists, we get 409.
            self.race_on_create = False
            raise FakeCosmosError(409)
        return copy.deepcopy(stored)

    def replace_item(self, item, body, etag=None, match_condition=None):
        # Honours the etag condition the store relies on: a
        # stale etag is a 412, like Cosmos IfNotModified.
        key = (body["delivery_date"], item)
        current = self.documents.get(key)
        if current is None:
            raise FakeCosmosError(404)
        if match_condition is not None and etag != current["_etag"]:
            raise FakeCosmosError(412)
        stored = {**copy.deepcopy(body), "_rid": "fake",
                  "_etag": current["_etag"] + "-next", "_ts": 0}
        self.documents[key] = stored
        return copy.deepcopy(stored)

    def read_item(self, item, partition_key):
        document = self.documents.get((partition_key, item))
        if document is None:
            raise FakeCosmosError(404)
        return copy.deepcopy(document)

    def query_items(self, query, parameters, partition_key=None,
                    enable_cross_partition_query=False):
        params = {p["name"]: p["value"] for p in parameters}
        self.queries.append((params, partition_key,
                             enable_cross_partition_query))
        results = []
        for (partition, _), document in self.documents.items():
            if partition_key is not None and partition != partition_key:
                continue
            if "@id" in params and document["id"] != params["@id"]:
                continue
            if ("@delivery_date" in params
                    and document["delivery_date"] != params["@delivery_date"]):
                continue
            if document.get("type") != params.get("@type"):
                continue
            results.append(copy.deepcopy(document))
        return results


@pytest.fixture
def cosmos():
    container = FakeContainer()
    return CosmosOrderStore(container), container


# --- duplicate handling, same contract as day 1 ---------------------

def test_cosmos_create_then_duplicate_retry(cosmos):
    store, container = cosmos
    order = make_order()
    stored, created = store.save_if_absent(order)
    assert created is True
    # Storage bookkeeping never leaks into the order shape.
    assert "type" not in stored and "_etag" not in stored

    retry, created = store.save_if_absent(make_order())
    assert created is False
    assert retry["id"] == order["id"]
    assert len(container.documents) == 1


def test_cosmos_changed_order_same_key_conflicts(cosmos):
    store, _ = cosmos
    store.save_if_absent(make_order())
    changed = make_order(items=[{"sku": "SD-800", "quantity": 12}])
    with pytest.raises(IdempotencyConflict):
        store.save_if_absent(changed)


def test_cosmos_key_reused_for_another_date_conflicts(cosmos):
    # The id is derived from the key, but Cosmos only enforces id
    # uniqueness within a partition -- a different delivery date is
    # a different partition. The by-id query before create is what
    # keeps day 1's guarantee here.
    store, container = cosmos
    store.save_if_absent(make_order())
    other_day = make_order(delivery_date="2026-12-26")
    with pytest.raises(IdempotencyConflict):
        store.save_if_absent(other_day)
    assert len(container.documents) == 1


def test_cosmos_create_race_loser_reads_the_winner(cosmos):
    store, container = cosmos
    container.race_on_create = True
    stored, created = store.save_if_absent(make_order())
    assert created is False
    assert stored["cafe_name"] == "Corner Cup"
    assert len(container.documents) == 1


# --- reads ------------------------------------------------------------

def test_cosmos_list_for_date_is_one_partition(cosmos):
    store, container = cosmos
    store.save_if_absent(make_order())
    store.save_if_absent(make_order(
        cafe_name="Aardvark Cafe", idempotency_key="aardvark-2026-12-25"))
    store.save_if_absent(make_order(
        delivery_date="2026-12-26", idempotency_key="corner-cup-2026-12-26"))

    orders = store.list_for_date("2026-12-25")
    assert [o["cafe_name"] for o in orders] == ["Aardvark Cafe", "Corner Cup"]
    params, partition_key, cross_partition = container.queries[-1]
    assert partition_key == "2026-12-25"
    assert cross_partition is False


def test_get_order_point_read_both_stores(cosmos):
    store, _ = cosmos
    order = make_order()
    store.save_if_absent(order)
    assert store.get_order(order["id"], "2026-12-25")["id"] == order["id"]
    assert store.get_order(order["id"], "2026-12-26") is None
    assert store.get_order("ord-missing", "2026-12-25") is None

    memory = InMemoryStore()
    memory.save_if_absent(order)
    assert memory.get_order(order["id"], "2026-12-25")["id"] == order["id"]
    assert memory.get_order(order["id"], "2026-12-26") is None


# --- configuration: all-or-nothing, never a silent fallback ---------

def test_no_cosmos_settings_means_local_in_memory():
    assert cosmos_settings({}) == {}
    assert cosmos_settings({name: "" for name in FULL_ENV}) == {}
    reset_store()
    try:
        assert isinstance(get_store({}), InMemoryStore)
    finally:
        reset_store()


@pytest.mark.parametrize("missing", sorted(FULL_ENV))
def test_partial_cosmos_settings_fail_loudly(missing):
    env = {k: v for k, v in FULL_ENV.items() if k != missing}
    with pytest.raises(RuntimeError, match=missing):
        cosmos_settings(env)
    # And through get_store: no quiet in-memory fallback.
    reset_store()
    try:
        with pytest.raises(RuntimeError, match="Partial Cosmos"):
            get_store(env)
    finally:
        reset_store()


def test_endpoint_without_the_rest_names_every_missing_variable():
    with pytest.raises(RuntimeError) as exc:
        cosmos_settings({"COSMOS_ENDPOINT": FULL_ENV["COSMOS_ENDPOINT"]})
    message = str(exc.value)
    for name in ("COSMOS_KEY", "COSMOS_DATABASE", "COSMOS_CONTAINER"):
        assert name in message
    # Variable names are named; values never are.
    assert FULL_ENV["COSMOS_ENDPOINT"] not in message


def test_non_https_endpoint_is_rejected():
    env = {**FULL_ENV, "COSMOS_ENDPOINT": "http://not-secure.example/"}
    with pytest.raises(RuntimeError, match="https"):
        cosmos_settings(env)


def test_full_settings_build_a_cosmos_store_without_the_sdk():
    seen = {}

    class FakeDatabase:
        def get_container_client(self, name):
            seen["container"] = name
            return FakeContainer()

    def fake_client(endpoint, credential):
        seen["endpoint"] = endpoint
        seen["credential"] = credential
        return type("Client", (), {
            "get_database_client": lambda self, name: (
                seen.__setitem__("database", name), FakeDatabase())[1],
        })()

    settings = cosmos_settings(FULL_ENV)
    store = build_cosmos_store(settings, client_factory=fake_client)
    assert isinstance(store, CosmosOrderStore)
    assert seen == {
        "endpoint": FULL_ENV["COSMOS_ENDPOINT"],
        "credential": FULL_ENV["COSMOS_KEY"],
        "database": "bakery-orders",
        "container": "orders",
    }


# --- day 3: notification claims, same contract both stores ----------

def test_claim_notification_only_first_claim_wins(cosmos):
    store, container = cosmos
    assert store.claim_notification(
        "bake-sheet:2026-12-28", "2026-12-28", "bake_sheet", None) is True
    assert store.claim_notification(
        "bake-sheet:2026-12-28", "2026-12-28", "bake_sheet", None) is False
    # The marker sits in the delivery date's partition and order
    # queries never see it.
    marker = container.documents[("2026-12-28", "bake-sheet:2026-12-28")]
    assert marker["type"] == "notification"
    assert store.list_for_date("2026-12-28") == []

    memory = InMemoryStore()
    assert memory.claim_notification(
        "bake-sheet:2026-12-28", "2026-12-28", "bake_sheet", None) is True
    assert memory.claim_notification(
        "bake-sheet:2026-12-28", "2026-12-28", "bake_sheet", None) is False


# --- day-4 updates, same contract on both stores --------------------

def test_update_order_round_trip_both_stores(cosmos):
    cosmos_store, container = cosmos
    for store in (InMemoryStore(), cosmos_store):
        order = make_order()
        store.save_if_absent(order)
        amended, changed = amend_order(
            order, {"items": [{"sku": "SD-800", "quantity": 16}]},
            now=THU_10AM)
        assert changed is True
        stored = store.update_order(amended, expected_version=1)
        assert stored["version"] == 2
        assert stored["total_cents"] == 12480
        assert "type" not in stored and "_etag" not in stored
        read_back = store.get_order(order["id"], order["delivery_date"])
        assert read_back["items"][0]["quantity"] == 16
    # The Cosmos document kept its type marker and a fresh etag.
    document = next(iter(container.documents.values()))
    assert document["type"] == "order"
    assert document["_etag"].endswith("-next")


def test_update_order_stale_version_conflicts_both_stores(cosmos):
    cosmos_store, _ = cosmos
    for store in (InMemoryStore(), cosmos_store):
        order = make_order()
        store.save_if_absent(order)
        amended, _ = amend_order(order, {"notes": "First"}, now=THU_10AM)
        store.update_order(amended, expected_version=1)
        # A second change built on the version-1 read must not
        # silently overwrite the first.
        stale, _ = cancel_order(order, now=THU_10AM)
        with pytest.raises(OrderVersionConflict):
            store.update_order(stale, expected_version=1)
        assert store.get_order(order["id"], order["delivery_date"])["status"] == "confirmed"


def test_update_order_missing_order_returns_none_both_stores(cosmos):
    cosmos_store, _ = cosmos
    order = make_order()
    assert InMemoryStore().update_order(order, expected_version=1) is None
    assert cosmos_store.update_order(order, expected_version=1) is None
