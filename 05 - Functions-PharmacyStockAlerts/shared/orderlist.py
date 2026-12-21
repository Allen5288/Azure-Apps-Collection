"""Morning order list: today's alerts, grouped for ordering.

Day 1 raised one alert record per low line and day 2 made
those records durable. Neither answered the question staff
actually ask at 07:35: "what do we order, from whom, and how
much?" This module turns a day's alert records into that
answer, as pure functions over plain dicts -- no Azure
imports, so the grouping rules are testable on a bare
checkout and the HTTP trigger stays a thin wrapper.

Ordering choices, made for the person placing the order:

- Lines are worst first (out of stock before low, then SKU),
  the same stable order the alerts were raised in, so a
  re-read never reshuffles the list.
- Lines are also grouped by supplier, because orders go out
  per wholesaler, not per shelf. Groups sort by supplier
  name with "no supplier recorded" last -- an unassigned
  line still has to be ordered, it just needs a human to
  decide from whom.
- Totals (lines, out-of-stock count, units to order) ride
  along so the summary a notification carries and the list
  staff read can never disagree: both are built here.

Aggregation is idempotent: alerts are de-duplicated by id
before anything is counted, so feeding the same day's
alerts twice (a re-run check, a retried read) produces the
same list, not double quantities.

Day 4 (alert lifecycle): an alert that is already
``ordered``, ``resolved``, or ``snoozed`` until a future
date is not something to order this morning, so it leaves
the list -- ordering it again is the double-order the
lifecycle exists to prevent. The counts ride along as
``excluded`` so the shorter list still explains itself;
``open`` and ``acknowledged`` lines (and a snooze whose
date has arrived) stay, with their state on the line.
"""

from datetime import date

UNKNOWN_SUPPLIER_LABEL = "No supplier recorded"


def _worst_first(alert: dict) -> tuple:
    return (0 if alert.get("status") == "out_of_stock" else 1,
            alert.get("sku", ""))


def _line(alert: dict) -> dict:
    """One order-list line: the alert snapshot, order-shaped."""
    return {
        "alert_id": alert["id"],
        "sku": alert["sku"],
        "name": alert["name"],
        "status": alert["status"],
        "quantity_on_hand": alert["quantity_on_hand"],
        "reorder_point": alert["reorder_point"],
        "suggested_order_quantity": alert["suggested_order_quantity"],
        "supplier": alert.get("supplier"),
        "check_date": alert["check_date"],
        "state": alert.get("state", "open"),
        "escalation_level": alert.get("escalation_level", 0),
    }


def build_order_list(alerts, check_date: date, supplier=None) -> dict:
    """Aggregate one day's alerts into the morning order list.

    Only alerts for ``check_date`` count -- yesterday's list
    must not leak into today's order. ``supplier`` filters to
    one wholesaler (case-insensitive, surrounding space
    ignored); the unfiltered totals are not kept, the result
    describes exactly what it contains.
    """
    wanted = supplier.strip().casefold() if supplier else None

    by_id = {}
    excluded_ids = {"ordered": set(), "resolved": set(),
                    "snoozed": set()}
    for alert in alerts:
        if alert.get("check_date") != check_date.isoformat():
            continue
        if wanted is not None:
            recorded = (alert.get("supplier") or "").strip().casefold()
            if recorded != wanted:
                continue
        state = alert.get("state") or "open"
        if state in ("ordered", "resolved"):
            excluded_ids[state].add(alert["id"])
            continue
        if state == "snoozed" and (
            alert.get("snoozed_until") or ""
        ) > check_date.isoformat():
            excluded_ids["snoozed"].add(alert["id"])
            continue
        # First copy wins; duplicates are the same record.
        by_id.setdefault(alert["id"], alert)

    lines = [_line(a) for a in by_id.values()]
    lines.sort(key=_worst_first)

    groups = {}
    for line in lines:
        key = line["supplier"] or None
        group = groups.setdefault(key, {
            "supplier": key,
            "supplier_label": key or UNKNOWN_SUPPLIER_LABEL,
            "lines": 0,
            "out_of_stock": 0,
            "units_to_order": 0,
            "items": [],
        })
        group["lines"] += 1
        group["out_of_stock"] += line["status"] == "out_of_stock"
        group["units_to_order"] += line["suggested_order_quantity"]
        group["items"].append(line)

    ordered_groups = sorted(
        groups.values(),
        key=lambda g: (g["supplier"] is None,
                       (g["supplier"] or "").casefold()),
    )

    return {
        "check_date": check_date.isoformat(),
        "supplier_filter": supplier.strip() if supplier else None,
        "totals": {
            "lines": len(lines),
            "out_of_stock": sum(
                1 for line in lines if line["status"] == "out_of_stock"
            ),
            "low": sum(1 for line in lines if line["status"] == "low"),
            "units_to_order": sum(
                line["suggested_order_quantity"] for line in lines
            ),
            "suppliers": len(ordered_groups),
        },
        "groups": ordered_groups,
        "items": lines,
        # Day 4: lines kept off the list by their lifecycle
        # state, counted so a shorter list explains itself.
        "excluded": {
            state: len(ids) for state, ids in excluded_ids.items()
        },
    }


def parse_check_date(value, today: date) -> date:
    """Parse the optional ``date`` query value.

    Absent means today (Sydney, decided by the caller). A
    malformed or future date raises ValueError: silently
    returning an empty list for a typo'd future date would
    read as "nothing to order", which is the one wrong
    answer this endpoint must never give by accident.
    """
    if value is None or not str(value).strip():
        return today
    try:
        parsed = date.fromisoformat(str(value).strip())
    except ValueError:
        raise ValueError("date must be YYYY-MM-DD") from None
    if parsed > today:
        raise ValueError("date must not be in the future")
    return parsed


def order_list_response(store, params: dict, today: date):
    """Endpoint logic without the HTTP types.

    Returns ``(status, body, mimetype)`` where body is a dict
    for JSON or a string for ``format=text`` (the same plain
    text the staff notification carries, for a quick read in
    a browser or a printed copy at the counter). Keeping this
    here means the trigger only translates HTTP, and every
    branch below is covered by local tests.
    """
    # Imported here to keep the module graph one-way:
    # notify builds on orderlist, not the reverse.
    from shared.notify import build_notification

    try:
        check_date = parse_check_date(params.get("date"), today)
    except ValueError as exc:
        return 422, {"error": str(exc)}, "application/json"

    output_format = (params.get("format") or "json").strip().casefold()
    if output_format not in ("json", "text"):
        return 422, {"error": "format must be json or text"}, \
            "application/json"

    supplier = params.get("supplier")
    if supplier is not None and not supplier.strip():
        return 422, {"error": "supplier must not be blank"}, \
            "application/json"

    order_list = build_order_list(
        store.list_alerts(check_date), check_date, supplier=supplier
    )
    notification = build_notification(order_list)

    if output_format == "text":
        return 200, notification["text"], "text/plain"
    return 200, {"order_list": order_list,
                 "notification": notification}, "application/json"
