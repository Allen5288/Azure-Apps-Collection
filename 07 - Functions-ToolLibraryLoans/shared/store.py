"""Loan-desk storage behind one small interface.

Day 1 kept every loan, queue and out-of-service note in process
memory inside ``LoanDesk``. Day 2 moves that state behind this
store, so the desk rules in ``shared/loans.py`` read and write
through the same methods whether the backing store is memory
(local runs, tests) or Cosmos DB (Azure). Restarting the function
app no longer forgets who has the drill.

Cosmos layout (one container, partition key ``/pk``):

The desk makes two hot reads that pull in opposite directions: "what
does this member hold?" (borrow checks, member lookup) and "what is
the state of this tool?" (availability, its reservation queue). No
single natural field serves both, so documents carry a synthetic
partition value naming the question they answer:

- a loan document sits in partition ``member#<member_id>``, so a
  member's loans -- active ones for the borrow checks, all of them
  for the lookup -- are one single-partition query;
- one asset-state document per tool sits in partition
  ``asset#<asset_id>`` (id ``state``), holding the reservation queue,
  the out-of-service reason, and a pointer to the active loan
  (loan id + member id). Availability and queue reads are a point
  read of that document; following the pointer to the loan itself is
  a second point read into the member partition.

Writes that must not interleave -- claiming a tool for a borrow,
joining its queue, clearing it on return -- replace the asset-state
document with an etag condition (IfNotModified). Two desk requests
racing for the same drill cannot both win: the loser's replace
fails its etag check and the desk answers 409 "try again", instead
of promising one drill to two members. The loan document itself is
created with ``create_item`` after the claim, and if that create
fails the claim is rolled back on a best-effort basis.

Two reads stay cross-partition, deliberately, at tool-library
volume: finding a loan by ``idempotency_key`` (the key alone does
not say which member partition holds it, and a reused key may sit
under a different member) and the active-loan listing day 3's
reminder timer uses (every tool out, whoever holds it). Both are
small, infrequent queries over a catalogue of eight tools; the
per-request desk reads are the ones kept in one partition.

Day 3 adds send-once claims for reminders. A claim is its own
document in partition ``notification#<claim key>`` with the claim
key as its id, created with ``create_item``: the first run to
create it wins the right to send that message, and every later
run -- a timer re-run, a duplicate firing, a second instance --
gets 409 and sends nothing. Claiming is atomic in a way a
read-then-set flag on the loan never is. A claim is deleted only
when its send raises, so the next run retries that one message;
see ``shared/reminders.py`` for the trade-off that leaves.

Configuration is all-or-nothing. With no Cosmos settings at all the
in-memory store is used, with a loud warning, for local runs and
tests. With *some* Cosmos settings present but any of endpoint, key,
database or container missing, ``get_store`` raises instead of
silently falling back to memory: a deployed app that quietly holds
loans in process memory looks healthy while losing them on every
restart, which is worse than failing loudly at startup.
"""

import copy
import logging
import os
import threading

# Environment variables (app settings in Azure, values in
# local.settings.json locally). All four are required together:
# database and container are named explicitly so a deployment can
# never quietly point at a default container nobody provisioned.
COSMOS_ENV_VARS = (
    "COSMOS_ENDPOINT",
    "COSMOS_KEY",
    "COSMOS_DATABASE",
    "COSMOS_CONTAINER",
)

# Fields Cosmos adds to every document. They are storage
# bookkeeping, not part of a loan, so they are stripped before a
# loan leaves this module -- the HTTP response shape is identical
# whichever store served it. ``_etag`` is kept separately where the
# desk needs it for a conditional replace.
_COSMOS_SYSTEM_FIELDS = ("_rid", "_self", "_etag", "_attachments", "_ts")


class StoreConflict(Exception):
    """A conditional write lost a race: the asset state changed
    between reading it and replacing it. The desk turns this into a
    409 the caller can retry, never a silent overwrite."""


def _clean(document, drop=()):
    return {
        key: copy.deepcopy(value)
        for key, value in document.items()
        if key not in _COSMOS_SYSTEM_FIELDS and key not in drop
    }


def _empty_asset_state(asset_id):
    return {
        "asset_id": asset_id,
        "queue": [],
        "out_of_service": None,
        "active_loan_id": None,
        "active_member_id": None,
        "_etag": None,
    }


class InMemoryStore:
    """Dict-backed store with the same contract as the Cosmos one.

    Local runs and tests only: loans vanish on restart and are not
    shared between instances. Everything is deep-copied in and out,
    so callers cannot mutate stored state by accident -- the same
    isolation the Cosmos store gives for free.
    """

    def __init__(self):
        self._loans = {}          # loan_id -> loan dict
        self._asset_states = {}   # asset_id -> asset-state dict
        self._notification_claims = {}  # claim key -> claim dict
        self._lock = threading.Lock()

    # -- loans -----------------------------------------------------

    def create_loan(self, loan):
        with self._lock:
            self._loans[loan["id"]] = copy.deepcopy(loan)
        return copy.deepcopy(loan)

    def update_loan(self, loan):
        with self._lock:
            self._loans[loan["id"]] = copy.deepcopy(loan)
        return copy.deepcopy(loan)

    def get_loan(self, loan_id, member_id):
        with self._lock:
            loan = self._loans.get(loan_id)
            if loan is None or loan["member_id"] != member_id:
                return None
            return copy.deepcopy(loan)

    def loans_of(self, member_id):
        with self._lock:
            loans = [copy.deepcopy(loan) for loan in self._loans.values()
                     if loan["member_id"] == member_id]
        return sorted(loans, key=lambda loan: (loan["borrowed_on"],
                                               loan["id"]))

    def find_by_idempotency_key(self, key):
        with self._lock:
            for loan in self._loans.values():
                if loan.get("idempotency_key") == key:
                    return copy.deepcopy(loan)
        return None

    def active_loans(self):
        with self._lock:
            return [copy.deepcopy(loan) for loan in self._loans.values()
                    if loan["status"] == "active"]

    # -- asset state -----------------------------------------------

    def get_asset_state(self, asset_id):
        with self._lock:
            state = self._asset_states.get(asset_id)
            if state is None:
                return _empty_asset_state(asset_id)
            return copy.deepcopy(state)

    def save_asset_state(self, state):
        """Replace the asset state, etag-checked like Cosmos.

        The in-memory ``_etag`` is a plain counter: a save carrying
        a stale etag raises ``StoreConflict`` exactly as a failed
        IfNotModified replace does, so the desk's race handling is
        exercised by the same tests either way.
        """
        with self._lock:
            current = self._asset_states.get(state["asset_id"])
            current_etag = current["_etag"] if current else None
            if state.get("_etag") != current_etag:
                raise StoreConflict(state["asset_id"])
            saved = copy.deepcopy(state)
            saved["_etag"] = (current_etag or 0) + 1
            self._asset_states[state["asset_id"]] = saved
            return copy.deepcopy(saved)

    # -- notification claims (day 3) --------------------------------

    def claim_notification(self, key, claim):
        """Claim the right to send one reminder, exactly once.

        True for the first caller, False for everyone after --
        the in-memory twin of the Cosmos create-or-409 below, so
        timer re-runs are exercised the same way in tests.
        """
        with self._lock:
            if key in self._notification_claims:
                return False
            self._notification_claims[key] = {
                **copy.deepcopy(claim), "key": key}
            return True

    def release_notification_claim(self, key):
        """Give a claim back after a failed send, for a retry."""
        with self._lock:
            self._notification_claims.pop(key, None)


class CosmosLoanStore:
    """Cosmos DB store, same interface as the in-memory one.

    ``container`` is an azure.cosmos ContainerProxy in Azure and a
    small fake in the tests -- this class only relies on
    ``create_item`` / ``read_item`` / ``replace_item`` /
    ``query_items``, and on failures carrying a ``status_code``
    (404 for a missing point read, 409 for a duplicate create, 412
    for a failed etag condition), which is how the real SDK reports
    them. The SDK itself is imported lazily in
    ``build_cosmos_store`` so tests and local runs need no Azure
    packages beyond azure-functions.
    """

    def __init__(self, container):
        self._container = container

    # -- loans -----------------------------------------------------

    def create_loan(self, loan):
        saved = self._container.create_item(
            {**loan, "type": "loan", "pk": f"member#{loan['member_id']}"})
        return _clean(saved, drop=("type", "pk"))

    def update_loan(self, loan):
        saved = self._container.replace_item(
            item=loan["id"],
            body={**loan, "type": "loan",
                  "pk": f"member#{loan['member_id']}"})
        return _clean(saved, drop=("type", "pk"))

    def get_loan(self, loan_id, member_id):
        # A point read: the member id is the partition value, which
        # is why the asset-state pointer carries it alongside the
        # loan id.
        try:
            document = self._container.read_item(
                item=loan_id, partition_key=f"member#{member_id}")
        except Exception as exc:  # CosmosResourceNotFoundError
            if getattr(exc, "status_code", None) == 404:
                return None
            raise
        return _clean(document, drop=("type", "pk"))

    def loans_of(self, member_id):
        # The member lookup: one partition, because loans are
        # partitioned by member.
        documents = self._container.query_items(
            query=("SELECT * FROM c WHERE c.type = @type "
                   "AND c.member_id = @member_id"),
            parameters=[
                {"name": "@type", "value": "loan"},
                {"name": "@member_id", "value": member_id},
            ],
            partition_key=f"member#{member_id}",
        )
        loans = [_clean(d, drop=("type", "pk")) for d in documents]
        return sorted(loans, key=lambda loan: (loan["borrowed_on"],
                                               loan["id"]))

    def find_by_idempotency_key(self, key):
        # Cross-partition by necessity: the key alone does not say
        # which member partition holds the loan, and a key reused
        # by a different member must still be caught. One small
        # query per borrow that carries a key, at desk volume.
        documents = self._container.query_items(
            query=("SELECT * FROM c WHERE c.type = @type "
                   "AND c.idempotency_key = @key"),
            parameters=[
                {"name": "@type", "value": "loan"},
                {"name": "@key", "value": key},
            ],
            enable_cross_partition_query=True,
        )
        for document in documents:
            return _clean(document, drop=("type", "pk"))
        return None

    def active_loans(self):
        # Cross-partition: every tool out, whoever holds it. This
        # feeds the overdue listing (day 3's timers), not a
        # per-request desk read, and the catalogue is eight tools.
        documents = self._container.query_items(
            query=("SELECT * FROM c WHERE c.type = @type "
                   "AND c.status = @status"),
            parameters=[
                {"name": "@type", "value": "loan"},
                {"name": "@status", "value": "active"},
            ],
            enable_cross_partition_query=True,
        )
        return [_clean(d, drop=("type", "pk")) for d in documents]

    # -- asset state -----------------------------------------------

    def get_asset_state(self, asset_id):
        try:
            document = self._container.read_item(
                item="state", partition_key=f"asset#{asset_id}")
        except Exception as exc:  # CosmosResourceNotFoundError
            if getattr(exc, "status_code", None) == 404:
                return _empty_asset_state(asset_id)
            raise
        state = _clean(document, drop=("type", "pk", "id"))
        state["_etag"] = document.get("_etag")
        return state

    def save_asset_state(self, state):
        """Create or etag-checked replace of the asset-state doc.

        First write for a tool is a ``create_item`` (a racing first
        write gets 409); later writes are ``replace_item``
        conditional on the etag the caller read (a racing update
        gets 412). Both surface as ``StoreConflict`` so the desk
        answers one honest 409 instead of overwriting the winner.
        """
        body = {key: copy.deepcopy(value) for key, value in state.items()
                if key != "_etag"}
        body.update(id="state", type="asset_state",
                    pk=f"asset#{state['asset_id']}")
        try:
            if state.get("_etag") is None:
                saved = self._container.create_item(body)
            else:
                try:
                    from azure.cosmos import MatchConditions

                    match_condition = MatchConditions.IfNotModified
                except ImportError:  # tests: the fake records the value
                    match_condition = "IfNotModified"
                saved = self._container.replace_item(
                    item="state", body=body,
                    etag=state["_etag"], match_condition=match_condition)
        except Exception as exc:
            if getattr(exc, "status_code", None) in (409, 412):
                raise StoreConflict(state["asset_id"]) from exc
            raise
        result = _clean(saved, drop=("type", "pk", "id"))
        result["_etag"] = saved.get("_etag")
        return result

    # -- notification claims (day 3) --------------------------------

    def claim_notification(self, key, claim):
        """Claim the right to send one reminder, exactly once.

        The claim document's id is the claim key and its partition
        is derived from the key, so claiming is a single
        ``create_item``: the first run creates it and sends, a
        re-run or racing instance gets 409 and sends nothing.
        Any other failure propagates -- the caller must not send
        without a claim. Claim keys use ``:`` separators because
        Cosmos ids cannot contain ``#``.
        """
        try:
            self._container.create_item({
                **claim,
                "id": key,
                "type": "notification_claim",
                "pk": f"notification#{key}",
            })
        except Exception as exc:
            if getattr(exc, "status_code", None) == 409:
                return False
            raise
        return True

    def release_notification_claim(self, key):
        """Delete a claim after a failed send, so a later run can
        retry that message. Already gone (404) is fine."""
        try:
            self._container.delete_item(
                item=key, partition_key=f"notification#{key}")
        except Exception as exc:
            if getattr(exc, "status_code", None) == 404:
                return
            raise


def cosmos_settings(env=None):
    """Resolve Cosmos settings from the environment.

    Returns {} when no Cosmos variable is set at all (the
    local/test case). Raises RuntimeError when configuration is
    partial -- some variable set, any of the four missing or blank,
    or an endpoint that is not an https URL -- naming the missing
    variables but never their values. Falling back to memory in
    that state would hide a broken deployment behind apparently
    working responses.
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
    (created once at deployment time, container partition key
    ``/pk``); this code deliberately does not create them per cold
    start -- provisioning is a deployment step, and a typo in a
    name should fail, not silently create an empty container.
    ``client_factory`` is the test seam.
    """
    if client_factory is None:
        from azure.cosmos import CosmosClient

        client_factory = CosmosClient
    client = client_factory(settings["endpoint"], credential=settings["key"])
    container = client.get_database_client(
        settings["database"]
    ).get_container_client(settings["container"])
    return CosmosLoanStore(container)


_store = None


def get_store(env=None):
    """The process-wide store the triggers share.

    Cosmos DB when configured, in-memory (with a warning) when no
    Cosmos settings exist at all, and a loud RuntimeError when
    configuration is partial -- see ``cosmos_settings``. A failed
    configuration is not cached, so fixing the settings and
    restarting is enough.
    """
    global _store
    if _store is None:
        settings = cosmos_settings(env)
        if settings:
            _store = build_cosmos_store(settings)
            logging.info(
                "Using Cosmos DB loan store: database %s, "
                "container %s, partition /pk.",
                settings["database"],
                settings["container"],
            )
        else:
            logging.warning(
                "Using the in-memory loan store: loans vanish on "
                "restart and are not shared between instances. "
                "Local runs and tests only."
            )
            _store = InMemoryStore()
    return _store


def reset_store():
    """Drop the shared store. For tests, so cases stay isolated."""
    global _store
    _store = None
