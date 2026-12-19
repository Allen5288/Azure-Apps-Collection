"""Day 2 tests: Cosmos persistence behind the day 1 interface.

No Azure and no azure-cosmos package needed: a small fake
container stands in for the SDK's ContainerProxy, honouring
the two behaviours the store relies on -- a point read of a
missing document fails with status_code 404, and creating a
document whose id already exists in the partition fails
with 409. Everything else is dict storage, with Cosmos
system fields stamped on so the tests prove they are
stripped before records leave the store.
"""

from datetime import date, datetime, timezone

import pytest

from shared.store import (
    CosmosStockStore,
    InMemoryStockStore,
    build_cosmos_store,
    cosmos_settings,
    get_store,
    reset_store,
    run_low_stock_check,
)

NOW = datetime(2026, 12, 20, 7, 30, tzinfo=timezone.utc)
CHECK_DATE = date(2026, 12, 20)

RECORD = {
    "sku": "PARA-500-24",
    "name": "Paracetamol 500mg 24 pack",
    "quantity_on_hand": 6,
    "reorder_point": 10,
    "reorder_quantity": 48,
    "supplier": "Example Wholesaler",
}


class FakeCosmosError(Exception):
    def __init__(self, status_code):
        super().__init__(f"fake Cosmos error {status_code}")
        self.status_code = status_code


class FakeContainer:
    """(partition, id) -> document, like one Cosmos container."""

    def __init__(self):
        self.documents = {}

    def _stamp(self, document):
        return {**document, "_rid": "r", "_etag": "e", "_ts": 1}

    def read_item(self, item, partition_key):
        try:
            return dict(self.documents[(partition_key, item)])
        except KeyError:
            raise FakeCosmosError(404) from None

    def upsert_item(self, document):
        stored = self._stamp(document)
        self.documents[(document["sku"], document["id"])] = stored
        return dict(stored)

    def create_item(self, document):
        key = (document["sku"], document["id"])
        if key in self.documents:
            raise FakeCosmosError(409)
        self.documents[key] = self._stamp(document)
        return dict(self.documents[key])

    def query_items(self, query, parameters, enable_cross_partition_query):
        assert enable_cross_partition_query is True
        wanted = {p["name"]: p["value"] for p in parameters}
        rows = [
            dict(d)
            for d in self.documents.values()
            if d["type"] == wanted["@type"]
            and ("@check_date" not in wanted or d["check_date"] == wanted["@check_date"])
        ]
        return iter(rows)


@pytest.fixture()
def cosmos_store():
    return CosmosStockStore(FakeContainer())


def test_upsert_creates_then_replaces_with_same_shape_as_memory(cosmos_store):
    stored, created = cosmos_store.upsert_stock(dict(RECORD), NOW)
    assert created is True
    assert stored["status"] == "low"
    assert stored["updated_at"] == NOW.isoformat()
    # Storage layout and Cosmos system fields never leak out.
    assert "id" not in stored and "type" not in stored
    assert not any(key.startswith("_") for key in stored)

    restocked = {**RECORD, "quantity_on_hand": 60}
    stored, created = cosmos_store.upsert_stock(restocked, NOW)
    assert created is False
    assert stored["status"] == "ok"
    assert cosmos_store.get_stock("PARA-500-24")["quantity_on_hand"] == 60
    assert cosmos_store.get_stock("NOPE-1") is None


def test_stock_document_lives_in_sku_partition(cosmos_store):
    cosmos_store.upsert_stock(dict(RECORD), NOW)
    (partition, document_id), = cosmos_store._container.documents.keys()
    assert partition == "PARA-500-24"
    assert document_id == "stock-PARA-500-24"


def test_list_stock_sorted_and_alerts_not_mixed_in(cosmos_store):
    cosmos_store.upsert_stock(dict(RECORD), NOW)
    cosmos_store.upsert_stock({**RECORD, "sku": "IBU-200-24", "quantity_on_hand": 0}, NOW)
    run_low_stock_check(cosmos_store, CHECK_DATE, NOW)
    assert [r["sku"] for r in cosmos_store.list_stock()] == ["IBU-200-24", "PARA-500-24"]


def test_morning_check_is_idempotent_across_store_instances():
    # Two store objects over one container = two function
    # instances over one Cosmos container. The second run
    # must create nothing: the 409 from create_item is the
    # guarantee, not a dict in one process.
    container = FakeContainer()
    first = CosmosStockStore(container)
    second = CosmosStockStore(container)
    first.upsert_stock(dict(RECORD), NOW)

    summary = run_low_stock_check(first, CHECK_DATE, NOW)
    assert summary["alerts_created"] == 1
    assert summary["alerts"][0]["id"] == "alert-PARA-500-24-2026-12-20"
    assert summary["alerts"][0]["suggested_order_quantity"] == 48

    summary = run_low_stock_check(second, CHECK_DATE, NOW)
    assert summary["alerts_created"] == 0
    assert summary["alerts_suppressed_duplicate"] == 1

    alerts = second.list_alerts(CHECK_DATE)
    assert len(alerts) == 1
    assert alerts[0]["state"] == "open"
    assert "type" not in alerts[0]
    assert second.list_alerts(date(2026, 12, 21)) == []


def test_non_409_create_failure_is_not_swallowed(cosmos_store):
    class BrokenContainer(FakeContainer):
        def create_item(self, document):
            raise FakeCosmosError(503)

    store = CosmosStockStore(BrokenContainer())
    with pytest.raises(FakeCosmosError):
        store.save_alert({"id": "alert-X-2026-12-20", "sku": "X"})


def test_no_cosmos_settings_means_local_in_memory():
    assert cosmos_settings({}) == {}
    assert cosmos_settings({"COSMOS_ENDPOINT": "  ", "COSMOS_KEY": ""}) == {}
    reset_store()
    try:
        assert isinstance(get_store({}), InMemoryStockStore)
    finally:
        reset_store()


@pytest.mark.parametrize(
    "env,missing",
    [
        ({"COSMOS_ENDPOINT": "https://example.documents.azure.com:443/"}, "COSMOS_KEY"),
        ({"COSMOS_KEY": "secret"}, "COSMOS_ENDPOINT"),
        ({"COSMOS_DATABASE": "pharmacy-stock"}, "COSMOS_ENDPOINT"),
        ({"COSMOS_CONTAINER": "stock-alerts"}, "COSMOS_KEY"),
    ],
)
def test_partial_cosmos_config_fails_loudly(env, missing):
    with pytest.raises(RuntimeError, match=missing):
        cosmos_settings(env)
    reset_store()
    try:
        with pytest.raises(RuntimeError, match="Partial Cosmos"):
            get_store(env)
    finally:
        reset_store()


def test_endpoint_must_be_https_and_key_never_in_error():
    env = {"COSMOS_ENDPOINT": "http://example.documents.azure.com", "COSMOS_KEY": "s3cret"}
    with pytest.raises(RuntimeError) as excinfo:
        cosmos_settings(env)
    assert "https" in str(excinfo.value)
    assert "s3cret" not in str(excinfo.value)


def test_full_settings_with_defaults_and_overrides():
    settings = cosmos_settings(
        {"COSMOS_ENDPOINT": "https://example.documents.azure.com:443/", "COSMOS_KEY": "k"}
    )
    assert settings["database"] == "pharmacy-stock"
    assert settings["container"] == "stock-alerts"
    settings = cosmos_settings(
        {
            "COSMOS_ENDPOINT": "https://example.documents.azure.com:443/",
            "COSMOS_KEY": "k",
            "COSMOS_DATABASE": "db",
            "COSMOS_CONTAINER": "c",
        }
    )
    assert (settings["database"], settings["container"]) == ("db", "c")


def test_build_cosmos_store_wires_database_and_container_names():
    seen = {}

    class FakeClient:
        def __init__(self, endpoint, credential):
            seen["endpoint"] = endpoint
            seen["credential"] = credential

        def get_database_client(self, database):
            seen["database"] = database
            return self

        def get_container_client(self, container):
            seen["container"] = container
            return FakeContainer()

    settings = cosmos_settings(
        {"COSMOS_ENDPOINT": "https://example.documents.azure.com:443/", "COSMOS_KEY": "k"}
    )
    store = build_cosmos_store(settings, client_factory=FakeClient)
    assert isinstance(store, CosmosStockStore)
    assert seen == {
        "endpoint": "https://example.documents.azure.com:443/",
        "credential": "k",
        "database": "pharmacy-stock",
        "container": "stock-alerts",
    }
