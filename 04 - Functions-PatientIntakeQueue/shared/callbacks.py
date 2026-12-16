"""The front-desk callback list — ordering and filters, pure logic.

Day 4. ``IntakeStatus`` answers "what happened to this one
enquiry?"; the desk's morning question is "who do we ring, in
what order?" This module shapes that list from the stored
``triaged`` records:

- Urgent first, then soon, then routine; inside a priority, the
  earliest callback-by time first, then the earliest submitted.
  That is the order the desk should work down, so the endpoint
  returns it ready-made instead of leaving every caller to sort.
- Filters are narrow and explicit: ``priority``, ``route`` and
  ``due`` (``all``, ``overdue``, ``today``). ``today`` means due
  by the end of today in Sydney, which includes anything already
  overdue — yesterday's missed call is still today's first job.
- Items carry who to ring and by when, not the health reason,
  email or triage internals — the same line ``public_status``
  draws in ``shared/store.py``. Duplicates never appear: they
  are stored with status ``duplicate``, and only ``triaged``
  records are read for the list.
"""

from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo

SYDNEY = ZoneInfo("Australia/Sydney")

PRIORITIES = ("urgent", "soon", "routine")
ROUTES = ("practitioner-review", "front-desk-callback")
DUE_FILTERS = ("all", "overdue", "today")
MAX_LIMIT = 100
DEFAULT_LIMIT = 50

_PRIORITY_RANK = {name: rank for rank, name in enumerate(PRIORITIES)}


def _moment(raw) -> datetime | None:
    try:
        moment = datetime.fromisoformat(raw or "")
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def _item(record: dict, now: datetime) -> dict:
    callback_by = _moment(record.get("callback_by"))
    return {
        "intake_id": record["intake_id"],
        "name": record["name"],
        "phone": record["phone"],
        "priority": record["priority"],
        "route": record["route"],
        "callback_window": record["callback_window"],
        "callback_by": record["callback_by"],
        "overdue": bool(callback_by and callback_by < now),
        "preferred_days": list(record.get("preferred_days") or []),
        "submitted_at": record["submitted_at"],
    }


def validate_filters(*, priority=None, route=None, due="all", limit=DEFAULT_LIMIT):
    """Raise ValueError for an unknown filter value or bad limit."""
    if priority is not None and priority not in PRIORITIES:
        raise ValueError("priority must be one of: " + ", ".join(PRIORITIES))
    if route is not None and route not in ROUTES:
        raise ValueError("route must be one of: " + ", ".join(ROUTES))
    if due not in DUE_FILTERS:
        raise ValueError("due must be one of: " + ", ".join(DUE_FILTERS))
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ValueError(f"limit must be a whole number from 1 to {MAX_LIMIT}")
    if not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be a whole number from 1 to {MAX_LIMIT}")


def build_callback_list(
    records,
    *,
    now: datetime,
    priority: str | None = None,
    route: str | None = None,
    due: str = "all",
    limit: int = DEFAULT_LIMIT,
) -> dict:
    """Shape stored triaged records into the desk's call list.

    Raises ValueError with a caller-readable reason for an
    unknown filter value or an out-of-range limit; the HTTP
    trigger turns that into a 400 rather than silently returning
    an unfiltered list the desk would trust.
    """
    validate_filters(priority=priority, route=route, due=due, limit=limit)

    end_of_today = datetime.combine(
        now.astimezone(SYDNEY).date(), time.max, tzinfo=SYDNEY
    )

    selected = []
    for record in records or []:
        if record.get("status") != "triaged":
            continue  # duplicates and anything else stay off the list
        if priority is not None and record.get("priority") != priority:
            continue
        if route is not None and record.get("route") != route:
            continue
        callback_by = _moment(record.get("callback_by"))
        if due == "overdue" and not (callback_by and callback_by < now):
            continue
        if due == "today" and not (callback_by and callback_by <= end_of_today):
            continue
        selected.append(record)

    def sort_key(record):
        callback_by = _moment(record.get("callback_by"))
        submitted_at = _moment(record.get("submitted_at"))
        return (
            _PRIORITY_RANK.get(record.get("priority"), len(PRIORITIES)),
            callback_by or datetime.max.replace(tzinfo=timezone.utc),
            submitted_at or datetime.max.replace(tzinfo=timezone.utc),
            record.get("intake_id", ""),
        )

    selected.sort(key=sort_key)
    page = selected[:limit]
    by_priority = {name: 0 for name in PRIORITIES}
    for record in selected:
        if record.get("priority") in by_priority:
            by_priority[record["priority"]] += 1

    return {
        "generated_at": now.astimezone(timezone.utc).isoformat(),
        "filters": {"priority": priority, "route": route, "due": due},
        "count": len(page),
        "total_matching": len(selected),
        "truncated": len(selected) > len(page),
        "by_priority": by_priority,
        "overdue_count": sum(
            1
            for record in selected
            if (_moment(record.get("callback_by")) or now) < now
        ),
        "items": [_item(record, now) for record in page],
    }

