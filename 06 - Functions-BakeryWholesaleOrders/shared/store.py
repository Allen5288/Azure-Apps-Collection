"""Order storage behind one small interface.

Day 1 is an in-memory store: enough to run the functions locally and
to pin the interface (save-if-absent by idempotency key, list by
delivery date) before day 2 swaps in Cosmos DB behind the same two
methods. In-memory means orders vanish when the host restarts -- that
is a day-1 limit, stated plainly, not a deployment plan.
"""

import threading


class IdempotencyConflict(Exception):
    """Same idempotency key, different order: the cafe changed its mind
    mid-retry, and silently keeping either version would be wrong."""


class InMemoryStore:
    def __init__(self):
        self._by_key = {}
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
                return existing, False
            self._by_key[order["idempotency_key"]] = order
            return order, True

    def list_for_date(self, delivery_date):
        with self._lock:
            return [o for o in self._by_key.values()
                    if o["delivery_date"] == delivery_date]


# One store per host process, shared by both functions on day 1.
STORE = InMemoryStore()
