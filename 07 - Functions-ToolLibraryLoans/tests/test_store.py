"""Day-2 storage and day-3 send-once claims.

Day 2: Cosmos DB behind the desk, and the member lookup.

No live Azure and no azure-cosmos install: a fake container stands
in for the SDK's ContainerProxy, honouring the behaviours the store
relies on -- id uniqueness within a partition (409 on a duplicate
create), 404 on a missing point read, and 412 when a replace's etag
condition fails -- and recording how each query was scoped, so the
tests can prove a member's loans and a tool's state each stay in one
partition.
"""

import copy
from datetime import date

import pytest

from shared.loans import LoanDesk, LoanError
from shared.store import (
    CosmosLoanStore,
    InMemoryStore,
    StoreConflict,
    build_cosmos_store,
    cosmos_settings,
    get_store,
    reset_store,
)

WED = date(2026, 12, 30)  # a Wednesday: the desk is open
FULL_ENV = {
    "COSMOS_ENDPOINT": "https://tool-library.example.documents.azure.com:443/",
    "COSMOS_KEY": "test-key-not-a-real-secret",
    "COSMOS_DATABASE": "tool-library",
    "COSMOS_CONTAINER": "loans",
}


def borrow_payload(**overrides):
    payload = {
        "member_id": "M-100",
        "asset_id": "DRILL-01",
        "contact_email": "m-100@example.com",
    }
    payload.update(overrides)
    return payload


class FakeCosmosError(Exception):
    def __init__(self, status_code):
        super().__init__(f"fake cosmos error {status_code}")
        self.status_code = status_code


class FakeContainer:
    """Documents keyed by (partition value, id), like Cosmos."""

    def __init__(self):
        self.documents = {}
        self.queries = []  # (params, partition_key, cross_partition)
        self._etag_counter = 0

    def _stored(self, document):
        self._etag_counter += 1
        return {**copy.deepcopy(document), "_rid": "fake",
                "_etag": f"etag-{self._etag_counter}", "_ts": 0}

    def create_item(self, document):
        key = (document["pk"], document["id"])
        if key in self.documents:
            raise FakeCosmosError(409)
        stored = self._stored(document)
        self.documents[key] = stored
        return copy.deepcopy(stored)

    def read_item(self, item, partition_key):
        document = self.documents.get((partition_key, item))
        if document is None:
            raise FakeCosmosError(404)
        return copy.deepcopy(document)

    def replace_item(self, item, body, etag=None, match_condition=None):
        key = (body["pk"], item)
        current = self.documents.get(key)
        if current is None:
            raise FakeCosmosError(404)
        if match_condition is not None and etag != current["_etag"]:
            raise FakeCosmosError(412)
        stored = self._stored(body)
        self.documents[key] = stored
        return copy.deepcopy(stored)

    def delete_item(self, item, partition_key):
        key = (partition_key, item)
        if key not in self.documents:
            raise FakeCosmosError(404)
        del self.documents[key]

    def query_items(self, query, parameters, partition_key=None,
                    enable_cross_partition_query=False):
        params = {p["name"]: p["value"] for p in parameters}
        self.queries.append((params, partition_key,
                             enable_cross_partition_query))
        results = []
        for (partition, _), document in self.documents.items():
            if partition_key is not None and partition != partition_key:
                continue
            if document.get("type") != params.get("@type"):
                continue
            if "@member_id" in params and \
                    document.get("member_id") != params["@member_id"]:
                continue
            if "@key" in params and \
                    document.get("idempotency_key") != params["@key"]:
                continue
            if "@status" in params and \
                    document.get("status") != params["@status"]:
                continue
            results.append(copy.deepcopy(document))
        return results


@pytest.fixture
def cosmos_desk():
    container = FakeContainer()
    return LoanDesk(CosmosLoanStore(container)), container


# --- the desk over Cosmos, same rules as day 1 -----------------------


def test_borrow_reserve_return_round_trip_on_cosmos(cosmos_desk):
    desk, container = cosmos_desk
    loan, created = desk.borrow(
        borrow_payload(idempotency_key="desk-42"), WED)
    assert created is True
    # Storage bookkeeping never leaks into the loan shape.
    assert "pk" not in loan and "type" not in loan
    assert "_etag" not in loan and "idempotency_key" not in loan

    retry, created = desk.borrow(
        borrow_payload(idempotency_key="desk-42"), WED)
    assert created is False and retry["id"] == loan["id"]

    reservation = desk.reserve(
        borrow_payload(member_id="M-200",
                       contact_email="m-200@example.com"), WED)
    assert reservation["queue_position"] == 1

    view = desk.availability("DRILL-01", WED)
    assert view["status"] == "on_loan"
    assert view["reservation_queue_length"] == 1

    returned = desk.return_tool({"asset_id": "DRILL-01"}, WED)
    assert returned["status"] == "returned"
    assert returned["next_reservation_waiting"] is True

    # The head of the queue can now borrow, consuming the reservation.
    loan2, created = desk.borrow(
        borrow_payload(member_id="M-200",
                       contact_email="m-200@example.com"), WED)
    assert created is True
    assert desk.availability("DRILL-01", WED)["reservation_queue_length"] == 0

    # Documents landed in the partitions the layout promises.
    partitions = {pk for pk, _ in container.documents}
    assert "member#M-100" in partitions
    assert "member#M-200" in partitions
    assert "asset#DRILL-01" in partitions


def test_member_loans_reads_one_partition(cosmos_desk):
    desk, container = cosmos_desk
    desk.borrow(borrow_payload(), WED)
    desk.borrow(borrow_payload(asset_id="LADDER-01"), WED)
    desk.borrow(borrow_payload(member_id="M-200", asset_id="MIXER-01",
                               contact_email="m-200@example.com"), WED)
    desk.return_tool({"asset_id": "LADDER-01"}, WED)

    container.queries.clear()
    view = desk.member_loans("M-100", WED)
    assert view["active_loan_count"] == 1
    assert [loan["asset_id"] for loan in view["active_loans"]] == ["DRILL-01"]
    assert [loan["asset_id"] for loan in view["returned_loans"]] == ["LADDER-01"]
    assert view["blocked_by_overdue"] is False
    # The lookup is a single-partition query, never cross-partition.
    assert container.queries
    assert all(pk == "member#M-100" and not cross
               for _, pk, cross in container.queries)


def test_member_loans_flags_overdue_and_blocks(cosmos_desk):
    desk, _ = cosmos_desk
    desk.borrow(borrow_payload(), WED)  # drill: due 7 days later
    later = date(2027, 1, 20)
    view = desk.member_loans("M-100", later)
    assert view["blocked_by_overdue"] is True
    active = view["active_loans"][0]
    assert active["overdue"] is True
    assert active["late_days_so_far"] > 0
    assert 0 < active["late_fee_cents_so_far"] <= 14900


def test_unknown_member_is_an_empty_history_not_a_404(cosmos_desk):
    desk, _ = cosmos_desk
    view = desk.member_loans("M-NEW", WED)
    assert view["active_loans"] == [] and view["returned_loans"] == []
    assert view["active_loan_count"] == 0
    with pytest.raises(LoanError) as excinfo:
        desk.member_loans("  ", WED)
    assert excinfo.value.code == "missing_member_id"


def test_idempotency_key_reused_by_another_member_conflicts(cosmos_desk):
    desk, _ = cosmos_desk
    desk.borrow(borrow_payload(idempotency_key="desk-42"), WED)
    # The key sits in M-100's partition; M-200 reusing it for a
    # different tool must still be caught.
    with pytest.raises(LoanError) as excinfo:
        desk.borrow(borrow_payload(
            member_id="M-200", asset_id="LADDER-01",
            contact_email="m-200@example.com",
            idempotency_key="desk-42"), WED)
    assert excinfo.value.code == "idempotency_conflict"


def test_stale_asset_state_save_conflicts_instead_of_overwriting(cosmos_desk):
    desk, _ = cosmos_desk
    desk.borrow(borrow_payload(), WED)
    store = desk.store
    first = store.get_asset_state("DRILL-01")
    second = store.get_asset_state("DRILL-01")
    store.save_asset_state({**first, "queue": []})
    # ``second`` still carries the old etag: its save must lose.
    with pytest.raises(StoreConflict):
        store.save_asset_state(second)


def test_in_memory_store_has_the_same_etag_contract():
    store = InMemoryStore()
    state = store.get_asset_state("DRILL-01")
    saved = store.save_asset_state(state)
    assert saved["_etag"] == 1
    with pytest.raises(StoreConflict):
        store.save_asset_state(state)  # stale: etag None again


def test_failed_loan_create_rolls_the_claim_back():
    class FailingCreateStore(InMemoryStore):
        def create_loan(self, loan):
            raise RuntimeError("cosmos unavailable")

    desk = LoanDesk(FailingCreateStore())
    with pytest.raises(LoanError) as excinfo:
        desk.borrow(borrow_payload(), WED)
    assert excinfo.value.code == "store_unavailable"
    assert excinfo.value.status == 503
    # The tool is not left pointing at a loan that does not exist.
    assert desk.availability("DRILL-01", WED)["status"] == "available"


def test_damaged_return_quarantine_survives_in_store(cosmos_desk):
    desk, _ = cosmos_desk
    desk.borrow(borrow_payload(), WED)
    desk.return_tool({"asset_id": "DRILL-01", "condition": "damaged",
                      "note": "Chuck wobbles"}, WED)
    # A fresh desk over the same store sees the quarantine: the
    # state is in the store, not in the desk object.
    fresh = LoanDesk(desk.store)
    assert fresh.availability("DRILL-01", WED)["status"] == "out_of_service"
    with pytest.raises(LoanError) as excinfo:
        fresh.borrow(borrow_payload(member_id="M-200",
                                    contact_email="m-200@example.com"), WED)
    assert excinfo.value.code == "out_of_service"


# --- configuration: all or nothing ------------------------------------


def test_no_cosmos_settings_means_in_memory():
    assert cosmos_settings({}) == {}
    assert cosmos_settings({"COSMOS_ENDPOINT": "  "}) == {}


def test_partial_cosmos_settings_fail_loudly():
    with pytest.raises(RuntimeError) as excinfo:
        cosmos_settings({"COSMOS_ENDPOINT": FULL_ENV["COSMOS_ENDPOINT"]})
    message = str(excinfo.value)
    assert "COSMOS_KEY" in message and "COSMOS_CONTAINER" in message
    # Variable names, never values.
    assert FULL_ENV["COSMOS_ENDPOINT"] not in message


def test_non_https_endpoint_fails_loudly():
    env = {**FULL_ENV, "COSMOS_ENDPOINT": "http://example.invalid/"}
    with pytest.raises(RuntimeError):
        cosmos_settings(env)


def test_full_settings_build_a_cosmos_store_via_factory():
    seen = {}

    class FakeClient:
        def __init__(self, endpoint, credential=None):
            seen["endpoint"] = endpoint
            seen["credential"] = credential

        def get_database_client(self, database):
            seen["database"] = database
            return self

        def get_container_client(self, container):
            seen["container"] = container
            return FakeContainer()

    store = build_cosmos_store(cosmos_settings(FULL_ENV),
                               client_factory=FakeClient)
    assert isinstance(store, CosmosLoanStore)
    assert seen["database"] == "tool-library"
    assert seen["container"] == "loans"


def test_get_store_partial_config_is_not_cached():
    reset_store()
    try:
        with pytest.raises(RuntimeError):
            get_store({"COSMOS_ENDPOINT": FULL_ENV["COSMOS_ENDPOINT"]})
        # Fixing the settings is enough; the failure was not cached.
        assert isinstance(get_store({}), InMemoryStore)
    finally:
        reset_store()


# --- day 3: send-once notification claims ------------------------------


def test_notification_claim_is_won_exactly_once_in_memory():
    store = InMemoryStore()
    claim = {"kind": "due_soon", "member_id": "M-100",
             "asset_id": "DRILL-01", "claimed_on": "2027-01-05"}
    assert store.claim_notification("due-soon:loan-1:2027-01-06",
                                    claim) is True
    # A timer re-run (or a racing instance) loses and sends nothing.
    assert store.claim_notification("due-soon:loan-1:2027-01-06",
                                    claim) is False
    # A different message is a different claim.
    assert store.claim_notification("overdue:loan-1:2027-01-06:0",
                                    claim) is True
    # Releasing after a failed send lets the next run retry.
    store.release_notification_claim("due-soon:loan-1:2027-01-06")
    assert store.claim_notification("due-soon:loan-1:2027-01-06",
                                    claim) is True


def test_notification_claim_is_create_or_409_on_cosmos(cosmos_desk):
    desk, container = cosmos_desk
    store = desk.store
    claim = {"kind": "reserved_ready", "member_id": "M-200",
             "asset_id": "DRILL-01", "claimed_on": "2027-01-07"}
    key = "reserved-ready:reservation-1"
    assert store.claim_notification(key, claim) is True
    assert store.claim_notification(key, claim) is False
    # The claim is its own document, partitioned by its key, so
    # claiming never touches the loan or asset-state partitions.
    document = container.documents[(f"notification#{key}", key)]
    assert document["type"] == "notification_claim"
    assert document["member_id"] == "M-200"
    # Release deletes it; releasing again is not an error.
    store.release_notification_claim(key)
    store.release_notification_claim(key)
    assert store.claim_notification(key, claim) is True
