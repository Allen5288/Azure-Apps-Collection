"""Order storage behind one small interface.

Day 1 kept orders in process memory behind three methods
(``save_if_absent``, ``list_for_date``, and -- added on day 2
for the lookup endpoint -- ``get_order``). Day 2 puts Cosmos
DB behind exactly the same methods, so the order rules and
the bake sheet did not change at all; only ``get_store``
learned how to choose.

Cosmos layout (one container, partition key ``/delivery_date``):

- The bake sheet is the query that matters: every confirmed
  order for one delivery day, read once at 15:00. Partitioning
  by delivery date makes that a single-partition query, and
  the day's writes land in that same partition.
- Partitioning by cafe instead would scatter one day's bake
  sheet across every cafe partition (a cross-partition query
  for the main read), and there is no stable cafe id yet --
  ``cafe_name`` is free text a cafe can type differently.
  A cafe's own order history is not a query this case makes.
- One partition per delivery day is small (dozens of cafe
  orders) and days never share a partition, so there is no
  hot-partition risk at bakery volume. The partition key
  cannot be changed after the container is created, which is
  why the choice is written down here rather than implied.
- ``GET /api/Order/{id}`` is a point read, so it needs the
  partition value too: the cafe passes ``delivery_date``
  from its confirmation. That is the cheapest read Cosmos
  offers and never scans other days.

Idempotency: the order id is derived from the idempotency
key, but Cosmos only enforces id uniqueness *within* a
partition. A key reused for a different delivery date would
land in a different partition and slip past ``create_item``,
so ``save_if_absent`` first queries by id across partitions
(one small query per submission, at bakery volume) and only
then creates. ``create_item`` is still the race guard: two
instances submitting the same order at once cannot both
create it -- the loser gets a 409, point-reads the winner,
and answers as a duplicate retry (or a conflict, if the
contents differ), exactly as day 1 did in memory.

Day 3 adds ``claim_notification``: before the bake sheet or a
cutoff reminder is sent, the sender claims a deterministic
notification id here. The marker document lives in the same
container, in the delivery date's partition, with
``type="notification"`` so order queries never see it; a
duplicate create (409) means another run already sent it.
Claiming before sending is what makes a timer re-run safe --
see ``shared/notify.py`` for the trade-off when a send fails.

Day 4 adds ``update_order`` for amendments and cancellation.
An update carries the version the caller read, and the store
refuses it if the stored version has moved on -- two changes
racing (the cafe on the phone and the cafe on the website)
must not silently overwrite each other. In Cosmos the replace
also carries the document's ``_etag`` as an IfNotModified
condition, so the guard holds between instances, not just
within one process; a 412 from Cosmos is the same refusal.

Configuration is all-or-nothing. With no Cosmos settings at
all the in-memory store is used, with a loud warning, for
local runs and tests. With *some* Cosmos settings present
but any of endpoint, key, database or container missing,
``get_store`` raises instead of silently falling back to
memory: a deployed app that quietly holds orders in process
memory looks healthy while losing them on every restart,
which is worse than failing loudly at startup.
"""

import copy
import logging
import os
import threading

logger = logging.getLogger(__name__)

# Environment variables (app settings in Azure, values in
# local.settings.json locally). All four are required
# together: database and container are named explicitly so a
# deployment can never quietly point at a default container
# nobody provisioned.
COSMOS_ENV_VARS = (
    "COSMOS_ENDPOINT",
    "COSMOS_KEY",
    "COSMOS_DATABASE",
    "COSMOS_CONTAINER",
)

# Fields Cosmos adds to every document. They are storage
# bookkeeping, not part of an order, so they are stripped
# before an order leaves this module -- the HTTP response
# shape is identical whichever store served it.
_COSMOS_SYSTEM_FIELDS = ("_rid", "_self", "_etag", "_attachments", "_ts")


def _clean(document, drop=()):
    return {
        key: copy.deepcopy(value)
        for key, value in document.items()
        if key not in _COSMOS_SYSTEM_FIELDS and key not in drop
    }


class OrderVersionConflict(Exception):
    """The order changed since the caller read it.

    The caller answers 409 and the cafe re-reads the order
    before deciding again, rather than the store picking a
    winner between two versions of the same change.
    """


class IdempotencyConflict(Exception):
    """Same idempotency key, different order: the cafe changed its mind
    mid-retry, and silently keeping either version would be wrong."""


class InMemoryStore:
    """Dict-backed store, keyed by idempotency key.

    Local runs and tests only: orders vanish on restart and
    are not shared between instances.
    """

    def __init__(self):
        self._by_key = {}
        self._notifications = set()
        self._lock = threading.Lock()

    def save_if_absent(self, order):
        """Store ``order`` unless its idempotency key already exists.

        Returns ``(stored_order, created)``. A retry with the same key
        and the same contents returns the original order with
        ``created=False``; the same key with different contents raises
        ``IdempotencyConflict``.
        """
        with self._lock:
            existing = self._by_key.get(order["idempotency_key"])
            if existing is not None:
                if existing["fingerprint"] != order["fingerprint"]:
                    raise IdempotencyConflict(order["idempotency_key"])
                return copy.deepcopy(existing), False
            self._by_key[order["idempotency_key"]] = copy.deepcopy(order)
            return copy.deepcopy(order), True

    def update_order(self, order, expected_version):
        """Replace an order, if it is still at ``expected_version``.

        Returns the stored order, or None if there is no such
        order. Raises ``OrderVersionConflict`` when the stored
        version has moved on since the caller read it.
        """
        with self._lock:
            current = self._by_key.get(order["idempotency_key"])
            if (current is None or current["id"] != order["id"]
                    or current["delivery_date"] != order["delivery_date"]):
                return None
            if current.get("version", 1) != expected_version:
                raise OrderVersionConflict(order["id"])
            self._by_key[order["idempotency_key"]] = copy.deepcopy(order)
            return copy.deepcopy(order)

    def list_for_date(self, delivery_date):
        with self._lock:
            orders = [copy.deepcopy(o) for o in self._by_key.values()
                      if o["delivery_date"] == delivery_date]
        orders.sort(key=lambda o: (o["cafe_name"], o["id"]))
        return orders

    def claim_notification(self, notification_id, delivery_date,
                           kind, recipient):
        """Claim one notification send; True only for the first claim.

        The id is deterministic per message (see
        ``shared/notify.py``), so a timer re-run claiming the
        same id gets False and sends nothing twice.
        """
        with self._lock:
            if notification_id in self._notifications:
                return False
            self._notifications.add(notification_id)
            return True

    def get_order(self, order_id, delivery_date):
        """One order by id and delivery date, or None.

        The delivery date is part of the lookup because the
        Cosmos store needs it as the partition value for a
        point read; both stores keep the same signature and
        the same answer for a wrong date (not found).
        """
        with self._lock:
            for order in self._by_key.values():
                if order["id"] == order_id and order["delivery_date"] == delivery_date:
                    return copy.deepcopy(order)
        return None


class CosmosOrderStore:
    """Cosmos DB store, same interface as the in-memory one.

    ``container`` is an azure.cosmos ContainerProxy in Azure
    and a small fake in the tests -- this class only relies
    on ``create_item`` / ``read_item`` / ``query_items`` /
    ``replace_item``, and
    on failures carrying a ``status_code`` (404 for a missing
    point read, 409 for a duplicate create, 412 for a failed
    etag condition on replace), which is how the
    real SDK reports them. The SDK itself is imported lazily
    in ``build_cosmos_store`` so tests and local runs need no
    Azure packages beyond azure-functions.
    """

    def __init__(self, container):
        self._container = container

    def save_if_absent(self, order):
        """Create the order unless its idempotency key was used.

        Same contract as the in-memory store: ``(stored,
        created)``, a duplicate retry returns the original,
        and a changed order under the same key raises
        ``IdempotencyConflict``. See the module docstring for
        why this queries by id before creating.
        """
        existing = self._find_by_id(order["id"])
        if existing is not None:
            return self._duplicate_or_conflict(existing, order)
        try:
            saved = self._container.create_item({**order, "type": "order"})
        except Exception as exc:  # CosmosResourceExistsError
            if getattr(exc, "status_code", None) != 409:
                raise
            # Lost a race with another instance: the winner's
            # document is in this order's partition, so a point
            # read settles duplicate-versus-conflict.
            winner = self._read(order["id"], order["delivery_date"])
            if winner is None:  # pragma: no cover - 409 means it exists
                raise
            return self._duplicate_or_conflict(winner, order)
        return _clean(saved, drop=("type",)), True

    @staticmethod
    def _duplicate_or_conflict(existing, order):
        if existing["fingerprint"] != order["fingerprint"]:
            raise IdempotencyConflict(order["idempotency_key"])
        return existing, False

    def _find_by_id(self, order_id):
        # Cross-partition by necessity: the id alone does not
        # say which delivery-date partition holds the order,
        # and a reused key may sit under a different date.
        documents = self._container.query_items(
            query="SELECT * FROM c WHERE c.type = @type AND c.id = @id",
            parameters=[
                {"name": "@type", "value": "order"},
                {"name": "@id", "value": order_id},
            ],
            enable_cross_partition_query=True,
        )
        for document in documents:
            return _clean(document, drop=("type",))
        return None

    def _read(self, order_id, delivery_date):
        try:
            document = self._container.read_item(
                item=order_id, partition_key=delivery_date)
        except Exception as exc:  # CosmosResourceNotFoundError
            if getattr(exc, "status_code", None) == 404:
                return None
            raise
        return _clean(document, drop=("type",))

    def list_for_date(self, delivery_date):
        # The bake-sheet read: one partition, because the
        # partition key is the delivery date being listed.
        documents = self._container.query_items(
            query=("SELECT * FROM c WHERE c.type = @type "
                   "AND c.delivery_date = @delivery_date"),
            parameters=[
                {"name": "@type", "value": "order"},
                {"name": "@delivery_date", "value": delivery_date},
            ],
            partition_key=delivery_date,
        )
        orders = [_clean(d, drop=("type",)) for d in documents]
        orders.sort(key=lambda o: (o["cafe_name"], o["id"]))
        return orders

    def get_order(self, order_id, delivery_date):
        """Point-read one order; 404 (or a wrong date) is None."""
        return self._read(order_id, delivery_date)

    def update_order(self, order, expected_version):
        """Replace an order, if it is still at ``expected_version``.

        Same contract as the in-memory store. The replace is
        conditional on the ``_etag`` just read (IfNotModified),
        so another instance writing between the read and the
        replace gets a 412 here instead of being overwritten.
        The delivery date cannot change -- it is the partition
        key, and ``amend_order`` already refuses to move it.
        """
        try:
            current = self._container.read_item(
                item=order["id"], partition_key=order["delivery_date"])
        except Exception as exc:  # CosmosResourceNotFoundError
            if getattr(exc, "status_code", None) == 404:
                return None
            raise
        if current.get("version", 1) != expected_version:
            raise OrderVersionConflict(order["id"])
        try:
            from azure.cosmos import MatchConditions

            match_condition = MatchConditions.IfNotModified
        except ImportError:  # tests: the fake records the value
            match_condition = "IfNotModified"
        try:
            saved = self._container.replace_item(
                item=order["id"],
                body={**order, "type": "order"},
                etag=current.get("_etag"),
                match_condition=match_condition,
            )
        except Exception as exc:  # CosmosAccessConditionFailedError
            if getattr(exc, "status_code", None) == 412:
                raise OrderVersionConflict(order["id"]) from exc
            raise
        return _clean(saved, drop=("type",))

    def claim_notification(self, notification_id, delivery_date,
                           kind, recipient):
        """Claim one notification send; True only for the first claim.

        The marker is a document in the delivery date's
        partition with ``type="notification"``, so order
        queries (which filter on ``type="order"``) never see
        it, and ``create_item`` is the race guard exactly as
        it is for orders: two instances claiming at once
        cannot both win, the loser gets 409 and sends nothing.
        """
        try:
            self._container.create_item({
                "id": notification_id,
                "type": "notification",
                "delivery_date": delivery_date,
                "kind": kind,
                "recipient": recipient,
            })
        except Exception as exc:  # CosmosResourceExistsError
            if getattr(exc, "status_code", None) == 409:
                return False
            raise
        return True


def cosmos_settings(env=None):
    """Resolve Cosmos settings from the environment.

    Returns {} when no Cosmos variable is set at all (the
    local/test case). Raises RuntimeError when configuration
    is partial -- some variable set, any of the four missing
    or blank, or an endpoint that is not an https URL --
    naming the missing variables but never their values.
    Falling back to memory in that state would hide a broken
    deployment behind apparently working responses.
    """
    env = os.environ if env is None else env
    values = {name: (env.get(name) or "").strip() for name in COSMOS_ENV_VARS}
    if not any(values.values()):
        return {}
    missing = [name for name in COSMOS_ENV_VARS if not values[name]]
    if missing:
        raise RuntimeError(
            "Partial Cosmos DB configuration: "
            + ", ".join(missing)
            + " not set. Set COSMOS_ENDPOINT, COSMOS_KEY, "
            "COSMOS_DATABASE and COSMOS_CONTAINER together, "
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
        "database": values["COSMOS_DATABASE"],
        "container": values["COSMOS_CONTAINER"],
    }


def build_cosmos_store(settings, client_factory=None):
    """Build the Cosmos store from resolved settings.

    The database and container are expected to exist already
    (created once at deployment time, container partition
    key ``/delivery_date``); this code deliberately does not
    create them per cold start -- provisioning is a
    deployment step, and a typo in a name should fail, not
    silently create an empty container. ``client_factory``
    is the test seam.
    """
    if client_factory is None:
        from azure.cosmos import CosmosClient

        client_factory = CosmosClient
    client = client_factory(settings["endpoint"], credential=settings["key"])
    container = client.get_database_client(
        settings["database"]
    ).get_container_client(settings["container"])
    return CosmosOrderStore(container)


_store = None


def get_store(env=None):
    """The process-wide store the triggers share.

    Cosmos DB when configured, in-memory (with a warning)
    when no Cosmos settings exist at all, and a loud
    RuntimeError when configuration is partial -- see
    ``cosmos_settings``. A failed configuration is not
    cached, so fixing the settings and restarting is enough.
    """
    global _store
    if _store is None:
        settings = cosmos_settings(env)
        if settings:
            _store = build_cosmos_store(settings)
            logger.info(
                "Using Cosmos DB order store: database %s, "
                "container %s, partition /delivery_date.",
                settings["database"],
                settings["container"],
            )
        else:
            logger.warning(
                "Using the in-memory order store: orders vanish on "
                "restart and are not shared between instances. "
                "Local runs and tests only."
            )
            _store = InMemoryStore()
    return _store


def reset_store():
    """Drop the shared store. For tests, so cases stay isolated."""
    global _store
    _store = None
