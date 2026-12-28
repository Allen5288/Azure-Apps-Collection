"""Intake record store — Cosmos DB in Azure, in-memory locally.

Day 2: the triaged record stops being a log line and becomes a
row the front desk can look up. The container is partitioned by
``/phone`` (same account and database as cases 02-03, its own
container), because every lookup the clinic does starts from
"the patient who rang" — and the record already carries the
normalised phone as a top-level field for exactly this.

Two implementations behind one small interface:

- ``CosmosIntakeStore`` — the real store. The Azure SDK import
  is lazy, so local tests and the log-only path never need it
  installed. Writes are upserts keyed by ``id``: a queue retry
  that reprocesses the same message overwrites the same record
  instead of creating a second callback.
- ``InMemoryIntakeStore`` — local runs and tests. It is the
  fallback when no Cosmos settings are present, and it says so
  in the log: records held in memory vanish on restart, which
  is fine for a laptop and never acceptable silently in Azure.

Day 4 adds the two reads the duplicate check and the callback
list need: ``list_by_phone`` (the duplicate check only ever
compares enquiries from the same number, and ``/phone`` is the
partition key, so this is the cheap query the container was
shaped for) and ``list_triaged`` (every record still waiting
for a call; duplicates are stored with a different status and
stay off the list).
"""

from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)


class InMemoryIntakeStore:
    """Dict-backed store with the same shape as the Cosmos one."""

    def __init__(self) -> None:
        self._records: dict[str, dict] = {}

    def upsert(self, record: dict) -> dict:
        self._records[record["id"]] = dict(record)
        return dict(record)

    def get_by_id(self, intake_id: str) -> dict | None:
        record = self._records.get(intake_id)
        return dict(record) if record else None

    def list_by_phone(self, phone: str) -> list[dict]:
        return [
            dict(record)
            for record in self._records.values()
            if record.get("phone") == phone
        ]

    def list_triaged(self) -> list[dict]:
        return [
            dict(record)
            for record in self._records.values()
            if record.get("status") == "triaged"
        ]


class CosmosIntakeStore:
    """Cosmos DB store, partition key /phone."""

    def __init__(self, container) -> None:
        self._container = container

    @classmethod
    def from_env(cls, env: dict | None = None) -> CosmosIntakeStore:
        env = os.environ if env is None else env
        # Lazy import: azure-cosmos is a runtime dependency in
        # Azure, not something local tests should require.
        from azure.cosmos import CosmosClient

        client = CosmosClient(env["COSMOS_ENDPOINT"], env["COSMOS_KEY"])
        database = client.get_database_client(env["COSMOS_DATABASE"])
        container = database.get_container_client(env["COSMOS_CONTAINER"])
        return cls(container)

    def upsert(self, record: dict) -> dict:
        # Upsert by id within the /phone partition: reprocessing
        # the same queue message lands on the same record.
        return self._container.upsert_item(record)

    def get_by_id(self, intake_id: str) -> dict | None:
        # The desk looks up by intake id and does not know the
        # phone, so this is a cross-partition query. At clinic
        # volume (tens of intakes a day) that is cheap; the
        # partition key still serves the phone-first lookups.
        rows = list(
            self._container.query_items(
                query="SELECT * FROM c WHERE c.id = @id",
                parameters=[{"name": "@id", "value": intake_id}],
                enable_cross_partition_query=True,
            )
        )
        return rows[0] if rows else None

    def list_by_phone(self, phone: str) -> list[dict]:
        # Single-partition query: /phone is the partition key,
        # so the duplicate check reads one patient's enquiries
        # without scanning the container.
        return list(
            self._container.query_items(
                query="SELECT * FROM c WHERE c.phone = @phone",
                parameters=[{"name": "@phone", "value": phone}],
                partition_key=phone,
            )
        )

    def list_triaged(self) -> list[dict]:
        # The callback list spans every phone, so this one is
        # cross-partition. At clinic volume (tens of intakes a
        # day, and only the still-triaged ones match) that is
        # cheap; ordering and filtering happen in
        # shared/callbacks.py, where the tests can pin them.
        return list(
            self._container.query_items(
                query="SELECT * FROM c WHERE c.status = @status",
                parameters=[{"name": "@status", "value": "triaged"}],
                enable_cross_partition_query=True,
            )
        )


COSMOS_SETTINGS = ("COSMOS_ENDPOINT", "COSMOS_KEY", "COSMOS_DATABASE", "COSMOS_CONTAINER")

_memory_store = InMemoryIntakeStore()


def get_store(env: dict | None = None):
    """The store for this run: Cosmos when configured, else memory.

    Partial configuration is a deploy mistake, not a fallback:
    if some Cosmos settings are present and others are missing,
    raise listing the missing ones instead of quietly holding
    patient enquiries in process memory.
    """
    env = os.environ if env is None else env
    present = [name for name in COSMOS_SETTINGS if env.get(name, "").strip()]
    if not present:
        logger.warning(
            "No Cosmos settings present; intake records are held "
            "in memory only and will not survive a restart."
        )
        return _memory_store
    if len(present) != len(COSMOS_SETTINGS):
        missing = [n for n in COSMOS_SETTINGS if n not in present]
        raise ValueError(
            "Partial Cosmos configuration; missing: " + ", ".join(missing)
        )
    return CosmosIntakeStore.from_env(env)


def public_status(record: dict) -> dict:
    """What the status endpoint returns for one record.

    The desk needs who, how urgent, and by when — not the
    triage internals or the idempotency key. A duplicate says
    which original enquiry it duplicates, so the desk rings
    about that one instead of treating the copy as lost.
    """
    return {
        "intake_id": record["intake_id"],
        "status": record["status"],
        "duplicate_of": record.get("duplicate_of"),
        "name": record["name"],
        "phone": record["phone"],
        "priority": record["priority"],
        "route": record["route"],
        "callback_window": record["callback_window"],
        "callback_by": record["callback_by"],
        "submitted_at": record["submitted_at"],
        "processed_at": record["processed_at"],
    }
