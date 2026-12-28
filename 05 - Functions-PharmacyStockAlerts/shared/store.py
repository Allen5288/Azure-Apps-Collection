"""Storage seam for stock records and alert records.

Day 1 kept both in process memory behind a small interface:
``upsert_stock`` / ``list_stock`` for the shelf counts, and
``save_alert`` / ``list_alerts`` for the morning check. Day 2
puts Cosmos DB behind exactly the same methods, so the
triggers and the rules did not change at all -- only
``get_store`` learned how to choose.

Cosmos layout (one container, partition key ``/sku``):

- a stock line is document ``stock-<SKU>`` with
  ``type="stock"`` and ``sku="<SKU>"``;
- an alert is document ``alert-<SKU>-<check date>`` (the id
  day 1 already built) with ``type="alert"`` and the same
  ``sku`` partition value, so a line and its alerts live in
  one logical partition and a point read never needs a
  cross-partition query.

Idempotency still lives in ``save_alert``, but now the
database enforces it: ``create_item`` refuses a document id
that already exists in the partition, so two function
instances racing the morning check cannot both create the
same alert. The loser gets a 409 and reports the alert as a
suppressed duplicate -- the same summary day 1 logged.

Configuration is all-or-nothing. With no Cosmos settings at
all the in-memory store is used, with a loud warning, for
local runs and tests. With *some* Cosmos settings present
but the endpoint or key missing, ``get_store`` raises
instead of silently falling back to memory: a deployed app
that quietly holds counts in process memory looks healthy
while losing them on every restart, which is worse than
failing loudly at startup.

Day 4 adds ``get_alert`` / ``update_alert`` to both stores
(the lifecycle in ``shared/lifecycle.py`` needs to fetch one
alert and write its new state back) and makes
``run_low_stock_check`` lifecycle-aware: an active alert
from an earlier day suppresses a fresh one, a resolved line
that drops again the same day raises a fresh ``-2`` alert,
restocked lines auto-resolve, and stale open/overdue alerts
escalate once per day.
"""

import copy
import logging
import os
from datetime import date, datetime

from shared.lifecycle import (
    ACTIVE_STATES,
    alert_state,
    escalate,
    escalation_due,
    initialise_alert,
    parse_alert_id,
    transition,
    wake_snoozed,
)
from shared.stock import low_stock_alerts, stock_status

logger = logging.getLogger(__name__)

# Environment variables (app settings in Azure, values in
# local.settings.json locally). Endpoint and key are the
# required pair; database and container have defaults so a
# minimal deployment only sets two values.
COSMOS_ENV_VARS = (
    "COSMOS_ENDPOINT",
    "COSMOS_KEY",
    "COSMOS_DATABASE",
    "COSMOS_CONTAINER",
)
DEFAULT_DATABASE = "pharmacy-stock"
DEFAULT_CONTAINER = "stock-alerts"

# Fields Cosmos adds to every document. They are storage
# bookkeeping, not part of a stock or alert record, so they
# are stripped before a record leaves this module -- the
# HTTP response shape is identical whichever store served it.
_COSMOS_SYSTEM_FIELDS = ("_rid", "_self", "_etag", "_attachments", "_ts")


def _clean(document: dict, drop=()) -> dict:
    return {
        key: value
        for key, value in document.items()
        if key not in _COSMOS_SYSTEM_FIELDS and key not in drop
    }


class InMemoryStockStore:
    """Dict-backed store: stock by SKU, alerts by alert id.

    Local runs and tests only: records vanish on restart and
    are not shared between instances.
    """

    def __init__(self):
        self._stock = {}
        self._alerts = {}

    def upsert_stock(self, record: dict, now: datetime) -> tuple:
        """Insert or replace one line. Returns (stored, created).

        A fresh count replaces the old one wholesale -- the
        shelf count is the truth, not a delta to reconcile --
        and the stored copy carries the derived status and
        the count time, so a reader never recomputes them
        differently.
        """
        created = record["sku"] not in self._stock
        stored = {
            **record,
            "status": stock_status(record),
            "updated_at": now.isoformat(),
        }
        self._stock[record["sku"]] = stored
        return dict(stored), created

    def get_stock(self, sku: str):
        record = self._stock.get(sku)
        return dict(record) if record else None

    def list_stock(self) -> list:
        return [dict(self._stock[sku]) for sku in sorted(self._stock)]

    def save_alert(self, alert: dict) -> bool:
        """Store an alert unless its id already exists.

        Returns True when the alert is new. This single check
        is what makes the daily check safe to re-run.
        """
        if alert["id"] in self._alerts:
            return False
        self._alerts[alert["id"]] = copy.deepcopy(alert)
        return True

    def get_alert(self, alert_id: str):
        alert = self._alerts.get(alert_id)
        return copy.deepcopy(alert) if alert else None

    def update_alert(self, alert: dict) -> dict:
        """Replace one alert wholesale (a lifecycle transition).

        Raises KeyError for an unknown id: updating an alert
        that was never raised is a caller bug, and silently
        creating it would forge an audit trail.
        """
        if alert["id"] not in self._alerts:
            raise KeyError(alert["id"])
        self._alerts[alert["id"]] = copy.deepcopy(alert)
        return copy.deepcopy(alert)

    def list_alerts(self, check_date: date = None) -> list:
        alerts = [copy.deepcopy(a) for a in self._alerts.values()]
        if check_date is not None:
            alerts = [a for a in alerts if a["check_date"] == check_date.isoformat()]
        alerts.sort(key=lambda a: (a["check_date"], a["sku"]))
        return alerts


class CosmosStockStore:
    """Cosmos DB store, same interface as the in-memory one.

    ``container`` is an azure.cosmos ContainerProxy in Azure
    and a small fake in the tests -- this class only relies
    on ``read_item`` / ``upsert_item`` / ``create_item`` /
    ``query_items``, and on failures carrying a
    ``status_code`` (404 for a missing point read, 409 for
    a duplicate create), which is how the real SDK reports
    them. The SDK itself is imported lazily in
    ``build_cosmos_store`` so tests and local runs need no
    Azure packages beyond azure-functions.
    """

    def __init__(self, container):
        self._container = container

    @staticmethod
    def _stock_document_id(sku: str) -> str:
        return f"stock-{sku}"

    def upsert_stock(self, record: dict, now: datetime) -> tuple:
        """Insert or replace one line. Returns (stored, created).

        ``created`` is decided by a point read first (same
        partition, so it is the cheapest read Cosmos offers):
        the HTTP layer needs it to answer 201 versus 200,
        and ``upsert_item`` alone does not say which happened.
        """
        document_id = self._stock_document_id(record["sku"])
        created = self._read(document_id, record["sku"]) is None
        document = {
            **record,
            "id": document_id,
            "type": "stock",
            "status": stock_status(record),
            "updated_at": now.isoformat(),
        }
        saved = self._container.upsert_item(document)
        # id/type are storage layout, not record fields: the
        # in-memory store never returned them, so neither
        # does this one.
        return _clean(saved, drop=("id", "type")), created

    def _read(self, document_id: str, sku: str):
        try:
            return self._container.read_item(
                item=document_id, partition_key=sku
            )
        except Exception as exc:  # CosmosResourceNotFoundError
            if getattr(exc, "status_code", None) == 404:
                return None
            raise

    def get_stock(self, sku: str):
        document = self._read(self._stock_document_id(sku), sku)
        if document is None:
            return None
        return _clean(document, drop=("id", "type"))

    def list_stock(self) -> list:
        # Every line, for the morning check. This is a
        # cross-partition query by nature -- the check reads
        # the whole shelf -- and at pharmacy volume (hundreds
        # of lines, once a morning) that is a handful of
        # request units, not a design problem.
        documents = self._container.query_items(
            query="SELECT * FROM c WHERE c.type = @type",
            parameters=[{"name": "@type", "value": "stock"}],
            enable_cross_partition_query=True,
        )
        records = [_clean(d, drop=("id", "type")) for d in documents]
        records.sort(key=lambda r: r["sku"])
        return records

    def save_alert(self, alert: dict) -> bool:
        """Create the alert unless its id already exists.

        ``create_item`` (not upsert) is the point: Cosmos
        itself refuses the second create of
        ``alert-<SKU>-<date>`` in the SKU partition with a
        409, so the duplicate guarantee holds across
        instances and restarts, not just within one process.
        Returns True only when the alert is new.
        """
        document = {**alert, "type": "alert"}
        try:
            self._container.create_item(document)
        except Exception as exc:  # CosmosResourceExistsError
            if getattr(exc, "status_code", None) == 409:
                return False
            raise
        return True

    def get_alert(self, alert_id: str):
        """Point-read one alert; the id carries its partition.

        ``parse_alert_id`` recovers the SKU from the id, so
        this stays a single-partition point read, never a
        cross-partition query. 404 means no such alert.
        """
        sku, _, _ = parse_alert_id(alert_id)
        document = self._read(alert_id, sku)
        if document is None:
            return None
        return _clean(document, drop=("type",))

    def update_alert(self, alert: dict) -> dict:
        """Write a lifecycle transition back (upsert by id).

        The alert must already exist -- checked with the same
        point read, so a typo'd id raises KeyError instead of
        forging a record. Note the honest limit: this is
        last-writer-wins, with no etag condition, so two staff
        acting on the same alert in the same second can
        overwrite each other's history entry. At one
        pharmacy's volume that is a stated trade-off, not a
        hidden one; the state machine still refuses illegal
        jumps from whichever state each writer read.
        """
        if self.get_alert(alert["id"]) is None:
            raise KeyError(alert["id"])
        saved = self._container.upsert_item({**alert, "type": "alert"})
        return _clean(saved, drop=("type",))

    def list_alerts(self, check_date: date = None) -> list:
        query = "SELECT * FROM c WHERE c.type = @type"
        parameters = [{"name": "@type", "value": "alert"}]
        if check_date is not None:
            query += " AND c.check_date = @check_date"
            parameters.append(
                {"name": "@check_date", "value": check_date.isoformat()}
            )
        documents = self._container.query_items(
            query=query,
            parameters=parameters,
            enable_cross_partition_query=True,
        )
        # The alert id is a real record field (day 1 returned
        # it), so only the storage type tag is stripped.
        alerts = [_clean(d, drop=("type",)) for d in documents]
        alerts.sort(key=lambda a: (a["check_date"], a["sku"]))
        return alerts


def cosmos_settings(env=None) -> dict:
    """Resolve Cosmos settings from the environment.

    Returns {} when no Cosmos variable is set at all (the
    local/test case). Raises RuntimeError when configuration
    is partial -- some variable set, endpoint or key missing
    or blank, or an endpoint that is not an https URL --
    naming the missing variables but never their values.
    Falling back to memory in that state would hide a broken
    deployment behind apparently working responses.
    """
    env = os.environ if env is None else env
    values = {name: (env.get(name) or "").strip() for name in COSMOS_ENV_VARS}
    if not any(values.values()):
        return {}
    missing = [name for name in ("COSMOS_ENDPOINT", "COSMOS_KEY") if not values[name]]
    if missing:
        raise RuntimeError(
            "Partial Cosmos DB configuration: "
            + ", ".join(missing)
            + " not set. Set COSMOS_ENDPOINT and COSMOS_KEY "
            "(COSMOS_DATABASE / COSMOS_CONTAINER are optional), "
            "or unset every COSMOS_* variable for the local "
            "in-memory store."
        )
    if not values["COSMOS_ENDPOINT"].startswith("https://"):
        raise RuntimeError(
            "COSMOS_ENDPOINT must be an https:// URL "
            "(the account endpoint from the Azure portal)."
        )
    return {
        "endpoint": values["COSMOS_ENDPOINT"],
        "key": values["COSMOS_KEY"],
        "database": values["COSMOS_DATABASE"] or DEFAULT_DATABASE,
        "container": values["COSMOS_CONTAINER"] or DEFAULT_CONTAINER,
    }


def build_cosmos_store(settings: dict, client_factory=None) -> CosmosStockStore:
    """Build the Cosmos store from resolved settings.

    The database and container are expected to exist already
    (created once at deployment time, container partition
    key ``/sku``); this code deliberately does not create
    them per cold start -- provisioning is a deployment
    step, and a typo in a name should fail, not silently
    create an empty container. ``client_factory`` is the
    test seam.
    """
    if client_factory is None:
        from azure.cosmos import CosmosClient

        client_factory = CosmosClient
    client = client_factory(settings["endpoint"], credential=settings["key"])
    container = client.get_database_client(
        settings["database"]
    ).get_container_client(settings["container"])
    return CosmosStockStore(container)


_store = None


def get_store(env=None):
    """The process-wide store the triggers share.

    Cosmos DB when configured, in-memory (with a warning)
    when no Cosmos settings exist at all, and a loud
    RuntimeError when configuration is partial -- see
    ``cosmos_settings``.
    """
    global _store
    if _store is None:
        settings = cosmos_settings(env)
        if settings:
            _store = build_cosmos_store(settings)
            logger.info(
                "Using Cosmos DB stock store: database %s, "
                "container %s, partition /sku.",
                settings["database"],
                settings["container"],
            )
        else:
            logger.warning(
                "Using the in-memory stock store: records vanish on "
                "restart and are not shared between instances. "
                "Local runs and tests only."
            )
            _store = InMemoryStockStore()
    return _store


def reset_store() -> None:
    """Drop the shared store. For tests, so cases stay isolated."""
    global _store
    _store = None


def run_low_stock_check(store, check_date: date, now: datetime) -> dict:
    """One morning check, lifecycle-aware (day 4).

    Order of business, and why:

    1. Wake snoozes whose date arrived, and auto-resolve
       active alerts whose line is back above its reorder
       point -- both before deciding what is still active.
    2. Escalate alerts nobody acknowledged overnight (and
       orders past their expected delivery), once per day.
    3. Raise alerts for lines needing order, unless an
       active alert for that line already exists -- from
       today (the day 1 duplicate) or an earlier day (the
       line is already acknowledged/ordered/snoozed, so a
       fresh alert would double-order it). A line whose
       alerts today are all resolved and which is low again
       raises a fresh alert with an ``-2``/``-3`` id suffix.
    """
    records = store.list_stock()
    by_sku = {r["sku"]: r for r in records}
    existing = store.list_alerts()

    auto_resolved = []
    escalated = []
    current = []
    for alert in existing:
        alert, woke = wake_snoozed(alert, check_date, now)
        if woke:
            store.update_alert(alert)
        record = by_sku.get(alert.get("sku"))
        if (
            alert_state(alert) in ACTIVE_STATES
            and record is not None
            and stock_status(record) == "ok"
        ):
            alert, changed = transition(
                alert, "resolve", "system", now,
                note="stock recovered above the reorder point",
            )
            if changed:
                store.update_alert(alert)
                auto_resolved.append(alert)
        if escalation_due(alert, check_date):
            alert = escalate(alert, check_date, now)
            store.update_alert(alert)
            escalated.append(alert)
        current.append(alert)

    active_skus = {
        a["sku"] for a in current
        if alert_state(a) in ACTIVE_STATES
    }
    today_ids = {
        a["id"] for a in current
        if a.get("check_date") == check_date.isoformat()
    }

    candidates = low_stock_alerts(records, check_date, now)
    created = []
    suppressed_duplicate = 0
    suppressed_active = 0
    fresh_after_resolved = 0
    for alert in candidates:
        if alert["sku"] in active_skus:
            # Same-day active alert is the classic duplicate;
            # an earlier day's active alert means the line is
            # already being handled and must not re-alert.
            if alert["id"] in today_ids:
                suppressed_duplicate += 1
            else:
                suppressed_active += 1
            continue
        if alert["id"] in today_ids:
            # Today's alert exists but is resolved, and the
            # line is low again: a fresh incident, fresh id.
            sequence = 2
            while f"{alert['id']}-{sequence}" in today_ids:
                sequence += 1
            alert = {**alert, "id": f"{alert['id']}-{sequence}"}
            fresh_after_resolved += 1
        alert = initialise_alert(alert, now)
        if store.save_alert(alert):
            created.append(alert)
            today_ids.add(alert["id"])
            active_skus.add(alert["sku"])
        else:
            # Lost a race with another instance (Cosmos 409).
            suppressed_duplicate += 1
    return {
        "check_date": check_date.isoformat(),
        "lines_checked": len(records),
        "lines_needing_order": len(candidates),
        "alerts_created": len(created),
        "alerts_suppressed_duplicate": suppressed_duplicate,
        "alerts_suppressed_active": suppressed_active,
        "alerts_fresh_after_resolved": fresh_after_resolved,
        "alerts_auto_resolved": len(auto_resolved),
        "alerts_escalated": len(escalated),
        "alerts": created,
        "auto_resolved_alerts": auto_resolved,
        "escalated_alerts": escalated,
    }
