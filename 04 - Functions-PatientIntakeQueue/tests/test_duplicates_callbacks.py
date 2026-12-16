"""Day 4 tests — duplicate detection and the callback list.

No Azure: the rules are pure, the Cosmos store is exercised
against a fake container, and the two triggers are loaded with
a stubbed store. The point being pinned down is desk behaviour:
the patient is rung once, the copy explains itself, and the
callback list comes back in the order the desk should work it.
"""

import importlib.util
import json
import os
import sys
import types
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

CASE_ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.abspath(CASE_ROOT))

from shared.callbacks import build_callback_list  # noqa: E402
from shared.duplicates import (  # noqa: E402
    find_duplicate,
    mark_duplicate,
    reason_similarity,
)
from shared.intake import build_message, validate_intake  # noqa: E402
from shared.store import CosmosIntakeStore, InMemoryIntakeStore  # noqa: E402

SYDNEY = ZoneInfo("Australia/Sydney")
# Thursday 2026-12-17, 09:00 in Sydney.
NOW = datetime(2026, 12, 17, 9, 0, tzinfo=SYDNEY)


def _record(intake_id="intake-1", **overrides):
    record = {
        "id": intake_id,
        "intake_id": intake_id,
        "idempotency_key": f"key-{intake_id}",
        "phone": "+61412345678",
        "name": "Alex Chen",
        "email": "alex@example.com",
        "reason": "Lower back pain after gardening",
        "pain_score": 4,
        "preferred_days": ["mon", "wed"],
        "status": "triaged",
        "priority": "routine",
        "route": "front-desk-callback",
        "callback_window": "within 2 business days",
        "callback_by": "2026-12-21T17:00:00+11:00",
        "triage_reasons": ["no escalation words and pain below 5"],
        "submitted_at": "2026-12-17T00:00:00+00:00",
        "processed_at": "2026-12-17T00:00:05+00:00",
    }
    record.update(overrides)
    return record


# --- duplicate rules -------------------------------------------------


def test_exact_idempotency_key_is_a_duplicate():
    original = _record("intake-1", idempotency_key="same-key")
    copy = _record(
        "intake-2",
        idempotency_key="same-key",
        submitted_at="2026-12-17T01:00:00+00:00",
    )
    match = find_duplicate(copy, [original])
    assert match["duplicate_of"] == "intake-1"
    assert match["match_type"] == "exact"
    assert match["similarity"] == 1.0


def test_reworded_reason_from_same_phone_is_similar_duplicate():
    original = _record("intake-1")
    copy = _record(
        "intake-2",
        reason="Lower back pain after gardening yesterday",
        submitted_at="2026-12-17T03:00:00+00:00",
    )
    match = find_duplicate(copy, [original])
    assert match["match_type"] == "similar"
    assert match["similarity"] == pytest.approx(0.8)


def test_same_reason_different_phone_is_not_a_duplicate():
    original = _record("intake-1", idempotency_key="same-key")
    other_patient = _record(
        "intake-2", phone="+61498765432", idempotency_key="same-key"
    )
    assert find_duplicate(other_patient, [original]) is None


def test_new_problem_from_same_phone_is_not_a_duplicate():
    original = _record("intake-1")
    new_problem = _record(
        "intake-2",
        reason="Shoulder stiffness in the morning",
        submitted_at="2026-12-17T02:00:00+00:00",
    )
    assert find_duplicate(new_problem, [original]) is None


def test_match_outside_the_window_is_a_new_enquiry():
    original = _record("intake-1", idempotency_key="same-key")
    next_month = _record(
        "intake-2",
        idempotency_key="same-key",
        submitted_at="2026-12-20T00:00:01+00:00",  # 72h + 1s later
    )
    assert find_duplicate(next_month, [original]) is None
    at_the_edge = _record(
        "intake-3",
        idempotency_key="same-key",
        submitted_at="2026-12-20T00:00:00+00:00",  # exactly 72h
    )
    assert find_duplicate(at_the_edge, [original]) is not None


def test_queue_retry_of_same_message_is_not_its_own_duplicate():
    record = _record("intake-1", idempotency_key="same-key")
    assert find_duplicate(record, [record]) is None


def test_duplicate_copy_never_anchors_and_earliest_original_wins():
    later = _record(
        "intake-2",
        idempotency_key="same-key",
        submitted_at="2026-12-17T01:00:00+00:00",
    )
    copy = _record(
        "intake-3",
        idempotency_key="same-key",
        status="duplicate",
        duplicate_of="intake-1",
        submitted_at="2026-12-17T00:30:00+00:00",
    )
    earliest = _record("intake-1", idempotency_key="same-key")
    candidate = _record(
        "intake-4",
        idempotency_key="same-key",
        submitted_at="2026-12-17T02:00:00+00:00",
    )
    match = find_duplicate(candidate, [later, copy, earliest])
    assert match["duplicate_of"] == "intake-1"


def test_reason_similarity_ignores_case_punctuation_and_filler():
    assert reason_similarity(
        "Lower back pain after gardening!", "lower BACK pain, gardening"
    ) == pytest.approx(1.0)
    assert reason_similarity("back pain", "neck stiffness") == 0.0
    assert reason_similarity("", "back pain") == 0.0


def test_mark_duplicate_keeps_triage_but_leaves_the_list():
    marked = mark_duplicate(
        _record("intake-2"),
        {"duplicate_of": "intake-1", "match_type": "exact", "similarity": 1.0},
    )
    assert marked["status"] == "duplicate"
    assert marked["duplicate_of"] == "intake-1"
    assert marked["priority"] == "routine"


# --- callback list ---------------------------------------------------


def _list_records():
    return [
        _record(
            "intake-routine",
            priority="routine",
            callback_by="2026-12-16T17:00:00+11:00",  # overdue, still last
        ),
        _record(
            "intake-soon",
            priority="soon",
            callback_by="2026-12-17T17:00:00+11:00",
            submitted_at="2026-12-16T23:00:00+00:00",
        ),
        _record(
            "intake-urgent-late",
            priority="urgent",
            route="practitioner-review",
            callback_by="2026-12-17T17:00:00+11:00",
            submitted_at="2026-12-16T22:30:00+00:00",
        ),
        _record(
            "intake-urgent-early",
            priority="urgent",
            route="practitioner-review",
            callback_by="2026-12-17T10:00:00+11:00",
            submitted_at="2026-12-16T21:00:00+00:00",
        ),
        _record("intake-copy", status="duplicate", duplicate_of="intake-soon"),
    ]


def test_callback_list_is_urgent_first_then_callback_by():
    report = build_callback_list(_list_records(), now=NOW)
    assert [item["intake_id"] for item in report["items"]] == [
        "intake-urgent-early",
        "intake-urgent-late",
        "intake-soon",
        "intake-routine",
    ]
    assert report["by_priority"] == {"urgent": 2, "soon": 1, "routine": 1}
    assert report["overdue_count"] == 1
    assert report["items"][-1]["overdue"] is True


def test_callback_list_items_hide_reason_email_and_key():
    item = build_callback_list(_list_records(), now=NOW)["items"][0]
    assert item["phone"] == "+61412345678"
    assert item["preferred_days"] == ["mon", "wed"]
    for hidden in ("reason", "email", "idempotency_key", "triage_reasons"):
        assert hidden not in item


def test_callback_list_filters_priority_and_route():
    by_priority = build_callback_list(
        _list_records(), now=NOW, priority="urgent"
    )
    assert by_priority["total_matching"] == 2
    by_route = build_callback_list(
        _list_records(), now=NOW, route="front-desk-callback"
    )
    assert [i["priority"] for i in by_route["items"]] == ["soon", "routine"]


def test_callback_list_due_today_includes_overdue_excludes_tomorrow():
    records = _list_records() + [
        _record(
            "intake-tomorrow",
            priority="soon",
            callback_by="2026-12-18T17:00:00+11:00",
        )
    ]
    today = build_callback_list(records, now=NOW, due="today")
    ids = [item["intake_id"] for item in today["items"]]
    assert "intake-routine" in ids  # overdue is still today's job
    assert "intake-tomorrow" not in ids
    overdue = build_callback_list(records, now=NOW, due="overdue")
    assert [i["intake_id"] for i in overdue["items"]] == ["intake-routine"]


def test_callback_list_limit_reports_truncation():
    report = build_callback_list(_list_records(), now=NOW, limit=2)
    assert report["count"] == 2
    assert report["total_matching"] == 4
    assert report["truncated"] is True


@pytest.mark.parametrize(
    "kwargs",
    [
        {"priority": "whenever"},
        {"route": "reception"},
        {"due": "this-week"},
        {"limit": 0},
        {"limit": 101},
        {"limit": True},
    ],
)
def test_callback_list_rejects_unknown_filters(kwargs):
    with pytest.raises(ValueError):
        build_callback_list([], now=NOW, **kwargs)


# --- store seam ------------------------------------------------------


def test_memory_store_lists_by_phone_and_triaged_only():
    store = InMemoryIntakeStore()
    store.upsert(_record("intake-1"))
    store.upsert(_record("intake-2", status="duplicate"))
    store.upsert(_record("intake-3", phone="+61498765432"))
    assert [r["intake_id"] for r in store.list_by_phone("+61412345678")] == [
        "intake-1",
        "intake-2",
    ]
    assert [r["intake_id"] for r in store.list_triaged()] == [
        "intake-1",
        "intake-3",
    ]


class _FakeContainer:
    def __init__(self, items):
        self.items = items
        self.queries = []

    def query_items(self, query, parameters, **kwargs):
        self.queries.append((query, parameters, kwargs))
        field = "phone" if "@phone" in query else "status"
        wanted = parameters[0]["value"]
        return [dict(r) for r in self.items if r.get(field) == wanted]


def test_cosmos_store_phone_query_is_single_partition():
    container = _FakeContainer([_record("intake-1"), _record("intake-2")])
    store = CosmosIntakeStore(container)
    assert len(store.list_by_phone("+61412345678")) == 2
    _, parameters, kwargs = container.queries[0]
    assert parameters == [{"name": "@phone", "value": "+61412345678"}]
    assert kwargs == {"partition_key": "+61412345678"}


def test_cosmos_store_triaged_query_is_cross_partition():
    container = _FakeContainer(
        [_record("intake-1"), _record("intake-2", status="duplicate")]
    )
    store = CosmosIntakeStore(container)
    assert [r["intake_id"] for r in store.list_triaged()] == ["intake-1"]
    _, parameters, kwargs = container.queries[0]
    assert parameters == [{"name": "@status", "value": "triaged"}]
    assert kwargs == {"enable_cross_partition_query": True}


# --- trigger wiring --------------------------------------------------


def _install_azure_stub_if_needed():
    try:
        import azure.functions  # noqa: F401

        return
    except ImportError:
        pass

    class HttpResponse:
        def __init__(self, body=None, status_code=200, mimetype=None):
            self._body = (body or "").encode()
            self.status_code = status_code
            self.mimetype = mimetype

        def get_body(self):
            return self._body

    azure = types.ModuleType("azure")
    functions = types.ModuleType("azure.functions")
    functions.HttpResponse = HttpResponse
    functions.HttpRequest = object
    functions.QueueMessage = object
    azure.functions = functions
    sys.modules.setdefault("azure", azure)
    sys.modules["azure.functions"] = functions


_install_azure_stub_if_needed()


def _load(name, folder):
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(CASE_ROOT, folder, "__init__.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


process = _load("process_intake_day4", "ProcessIntake")
callback_list = _load("callback_list_day4", "CallbackList")

FORM = {
    "name": "Alex Chen",
    "phone": "0412 345 678",
    "reason": "Lower back pain after gardening",
    "pain_score": 4,
    "consent": True,
}


class _QueueMessage:
    def __init__(self, body, dequeue_count=1):
        self._body = body
        self.dequeue_count = dequeue_count

    def get_body(self):
        return self._body


def _message(intake_id, submitted_at, **form_overrides):
    cleaned = validate_intake({**FORM, **form_overrides})
    envelope = build_message(cleaned, intake_id, submitted_at)
    return _QueueMessage(json.dumps(envelope).encode())


def test_process_marks_second_submit_duplicate_and_keeps_first(monkeypatch):
    store = InMemoryIntakeStore()
    monkeypatch.setattr(process, "get_store", lambda: store)
    submitted = datetime(2026, 12, 17, tzinfo=timezone.utc)

    process.main(_message("intake-1", submitted))
    process.main(_message("intake-2", submitted + timedelta(hours=1)))
    # A queue retry of the first message upserts, not duplicates.
    process.main(_message("intake-1", submitted))
    # A genuinely new problem from the same phone still triages.
    process.main(
        _message(
            "intake-3",
            submitted + timedelta(hours=2),
            reason="Shoulder stiffness in the morning",
        )
    )

    assert store.get_by_id("intake-1")["status"] == "triaged"
    duplicate = store.get_by_id("intake-2")
    assert duplicate["status"] == "duplicate"
    assert duplicate["duplicate_of"] == "intake-1"
    assert duplicate["duplicate_match"] == "exact"
    assert store.get_by_id("intake-3")["status"] == "triaged"
    assert [r["intake_id"] for r in store.list_triaged()] == [
        "intake-1",
        "intake-3",
    ]


def _request(params):
    return types.SimpleNamespace(params=params)


def test_callback_list_endpoint_filters_and_orders(monkeypatch):
    store = InMemoryIntakeStore()
    for record in _list_records():
        store.upsert(record)
    monkeypatch.setattr(callback_list, "get_store", lambda: store)

    response = callback_list.main(_request({"priority": "urgent"}))
    assert response.status_code == 200
    body = json.loads(response.get_body())
    assert [item["intake_id"] for item in body["items"]] == [
        "intake-urgent-early",
        "intake-urgent-late",
    ]
    assert body["filters"]["priority"] == "urgent"


@pytest.mark.parametrize(
    "params", [{"limit": "lots"}, {"limit": "0"}, {"due": "soonish"}]
)
def test_callback_list_endpoint_rejects_bad_params(monkeypatch, params):
    monkeypatch.setattr(
        callback_list, "get_store", lambda: InMemoryIntakeStore()
    )
    response = callback_list.main(_request(params))
    assert response.status_code == 400
    assert "error" in json.loads(response.get_body())


def test_callback_list_endpoint_store_failures_are_plain(monkeypatch):
    def broken():
        raise RuntimeError("connection string detail that must not leak")

    monkeypatch.setattr(callback_list, "get_store", broken)
    response = callback_list.main(_request({}))
    assert response.status_code == 502
    assert "connection string" not in response.get_body().decode()

    def misconfigured():
        raise ValueError("Partial Cosmos configuration; missing: COSMOS_KEY")

    monkeypatch.setattr(callback_list, "get_store", misconfigured)
    response = callback_list.main(_request({}))
    assert response.status_code == 503
