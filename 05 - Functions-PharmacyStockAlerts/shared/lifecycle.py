"""Alert lifecycle: acknowledge, ordered, snoozed, resolved.

Days 1-3 raised an alert and put it on the morning order
list, but the alert itself never changed: a line already
ordered yesterday alerted again today, a restocked line
stayed on the list until tomorrow, and nobody could record
"I have seen this" or "the order is placed". Day 4 gives the
alert a small state machine, as pure functions over plain
dicts plus duck-typed store helpers, so every guard is
testable without Azure:

    open -> acknowledged -> ordered -> resolved
      |          |             |
      +----------+---- snoozed +----> resolved
      (snoozed wakes back to open when its date arrives)

Rules that matter at the counter:

- ``resolved`` is terminal. A resolved line that drops again
  raises a *fresh* alert (same day: an ``-2``/``-3`` id
  suffix), so the audit trail of the first alert is never
  rewritten to look like the second incident.
- Repeating the action that already put the alert in its
  current state is an idempotent no-op, not an error: a
  double-tap or a retried request must not 409.
- Any other jump the machine does not allow (resolved ->
  acknowledged, ordered -> open, ...) is refused. The
  endpoint answers 409 with the current state and the
  actions that *are* allowed, so the caller can recover.
- Every real transition appends to ``history`` and stamps
  its own audit fields (``acknowledged_at``/``_by``,
  ``ordered_at``/``_by``, ``resolved_at``/``_by``,
  ``snoozed_until``). Who did what, when, is part of the
  record, not a log line that rotates away.
- Stock recovering above the reorder point resolves active
  alerts automatically (actor ``system``): the shelf is the
  truth, staff should not have to close alerts by hand for
  a delivery that already landed.
- An alert still ``open`` the next morning -- nobody has
  even acknowledged it -- escalates once per day
  (``escalation_level`` + ``last_escalated_date``), and an
  ``ordered`` alert past its expected delivery date does
  the same. Escalation never changes the state; it makes
  the neglect visible and countable.
"""

import copy
import re
from datetime import date, datetime, timedelta

STATES = ("open", "acknowledged", "ordered", "snoozed", "resolved")
ACTIVE_STATES = ("open", "acknowledged", "ordered", "snoozed")

# action name (what staff send) -> state it moves to
ACTIONS = {
    "acknowledge": "acknowledged",
    "ordered": "ordered",
    "snooze": "snoozed",
    "resolve": "resolved",
    "reopen": "open",
}

TRANSITIONS = {
    "open": ("acknowledged", "ordered", "snoozed", "resolved"),
    # acknowledged -> open is "un-acknowledge": seen in error,
    # or handed back to the morning list.
    "acknowledged": ("open", "ordered", "snoozed", "resolved"),
    # ordered -> acknowledged is "order not actually placed /
    # cancelled"; ordered -> open would lose the fact that
    # someone already acted, so it is refused.
    "ordered": ("acknowledged", "resolved"),
    "snoozed": ("open", "acknowledged", "ordered", "resolved"),
    "resolved": (),
}

MAX_SNOOZE_DAYS = 30

# alert-<SKU>-YYYY-MM-DD, plus the -2/-3 suffix a fresh alert
# gets when a resolved line drops again the same day. The SKU
# itself contains hyphens, so parse from the right: the last
# three groups are the date, an optional trailing number
# after the date is the sequence.
_ALERT_ID = re.compile(
    r"^alert-(?P<sku>[A-Z0-9][A-Z0-9-]*)-"
    r"(?P<check_date>\d{4}-\d{2}-\d{2})"
    r"(?:-(?P<sequence>\d+))?$"
)


class InvalidTransition(ValueError):
    """The state machine refuses this jump (endpoint: 409)."""

    def __init__(self, alert, target):
        self.current = alert_state(alert)
        self.target = target
        self.allowed = allowed_actions(alert)
        super().__init__(
            f"alert is {self.current}; cannot move to {target}. "
            f"Allowed actions: {', '.join(self.allowed) or 'none'}"
        )


def parse_alert_id(alert_id):
    """Split an alert id into (sku, check_date, sequence).

    Raises ValueError on anything that is not an alert id
    this case could have issued. The SKU is what the Cosmos
    point read needs as its partition key, so the endpoint
    can fetch one alert without a cross-partition query.
    """
    if not isinstance(alert_id, str):
        raise ValueError("alert_id is required")
    match = _ALERT_ID.match(alert_id.strip())
    if not match:
        raise ValueError(
            "alert_id must look like alert-<SKU>-YYYY-MM-DD"
        )
    try:
        check_date = date.fromisoformat(match.group("check_date"))
    except ValueError:
        raise ValueError("alert_id carries an invalid date") from None
    sequence = int(match.group("sequence") or 1)
    if sequence < 1:
        raise ValueError("alert_id sequence must be at least 1")
    return match.group("sku"), check_date, sequence


def alert_state(alert: dict) -> str:
    """Current state; day 1-3 records default to open."""
    state = alert.get("state") or "open"
    return state if state in STATES else "open"


def allowed_actions(alert: dict) -> list:
    """Action names staff may take from the current state."""
    targets = TRANSITIONS[alert_state(alert)]
    return [name for name, state in ACTIONS.items() if state in targets]


def _clean_text(value, field, maximum, required=False):
    if value is None:
        if required:
            raise ValueError(f"{field} is required")
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    value = value.strip()
    if len(value) > maximum:
        raise ValueError(f"{field} must be at most {maximum} characters")
    return value


def _parse_day(value, field) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError(f"{field} must be YYYY-MM-DD") from None


def initialise_alert(alert: dict, now: datetime) -> dict:
    """Stamp a freshly raised alert with its audit baseline."""
    alert = dict(alert)
    alert.setdefault("state", "open")
    alert.setdefault("escalation_level", 0)
    alert.setdefault("history", [])
    if not alert["history"]:
        alert["history"] = [{
            "action": "raised",
            "from_state": None,
            "to_state": "open",
            "actor": "system",
            "at": now.isoformat(),
            "note": None,
        }]
    alert["updated_at"] = now.isoformat()
    return alert


def transition(alert: dict, action: str, actor, now: datetime,
               note=None, snooze_until=None,
               expected_delivery_date=None):
    """Apply one staff action. Returns (alert, changed).

    The input is not mutated. ``changed`` is False for the
    idempotent repeat of the current state. Raises
    ValueError for a malformed request (unknown action, no
    actor, bad snooze/delivery date) and InvalidTransition
    for a jump the machine refuses -- the endpoint maps
    those to 422 and 409 respectively.
    """
    if action not in ACTIONS:
        raise ValueError(
            "action must be one of: " + ", ".join(sorted(ACTIONS))
        )
    actor = _clean_text(actor, "actor", 80, required=True)
    note = _clean_text(note, "note", 200)
    target = ACTIONS[action]
    current = alert_state(alert)

    if target == current:
        return copy.deepcopy(alert), False
    if target not in TRANSITIONS[current]:
        raise InvalidTransition(alert, target)

    updated = copy.deepcopy(alert)
    today = now.date()
    if target == "snoozed":
        if snooze_until is None:
            raise ValueError(
                "snooze_until (YYYY-MM-DD) is required to snooze"
            )
        until = _parse_day(snooze_until, "snooze_until")
        if until <= today:
            raise ValueError("snooze_until must be after today")
        if until > today + timedelta(days=MAX_SNOOZE_DAYS):
            raise ValueError(
                f"snooze_until must be within {MAX_SNOOZE_DAYS} days"
            )
        updated["snoozed_until"] = until.isoformat()
    if target == "ordered" and expected_delivery_date is not None:
        expected = _parse_day(
            expected_delivery_date, "expected_delivery_date"
        )
        if expected < today:
            raise ValueError(
                "expected_delivery_date must not be in the past"
            )
        updated["expected_delivery_date"] = expected.isoformat()

    stamp = now.isoformat()
    updated["state"] = target
    updated["updated_at"] = stamp
    if target == "acknowledged":
        updated["acknowledged_at"] = stamp
        updated["acknowledged_by"] = actor
    elif target == "ordered":
        updated["ordered_at"] = stamp
        updated["ordered_by"] = actor
    elif target == "resolved":
        updated["resolved_at"] = stamp
        updated["resolved_by"] = actor
        updated["snoozed_until"] = None
    elif target == "open":
        updated["snoozed_until"] = None

    history = updated.get("history") or []
    history.append({
        "action": action,
        "from_state": current,
        "to_state": target,
        "actor": actor,
        "at": stamp,
        "note": note,
    })
    updated["history"] = history
    updated.setdefault("escalation_level", 0)
    return updated, True


def _system_transition(alert, target, now, note):
    """transition() for system moves, bypassing staff fields."""
    return transition(alert, _action_for(target), "system", now,
                      note=note)


def _action_for(state):
    return next(name for name, s in ACTIONS.items() if s == state)


def auto_resolve_alerts(store, sku: str, now: datetime) -> list:
    """Resolve every active alert for one restocked line.

    Called when a fresh count puts the line back above its
    reorder point. Returns the resolved alerts (possibly
    empty). Ordered alerts resolve too: the delivery landed,
    which is exactly what "ordered" was waiting for.
    """
    resolved = []
    for alert in store.list_alerts():
        if alert.get("sku") != sku:
            continue
        if alert_state(alert) not in ACTIVE_STATES:
            continue
        updated, changed = _system_transition(
            alert, "resolved", now,
            "stock recovered above the reorder point",
        )
        if changed:
            store.update_alert(updated)
            resolved.append(updated)
    return resolved


def wake_snoozed(alert: dict, today: date, now: datetime):
    """A snooze whose date has arrived wakes back to open."""
    if alert_state(alert) != "snoozed":
        return alert, False
    until = alert.get("snoozed_until")
    if not until or _parse_day(until, "snoozed_until") > today:
        return alert, False
    return _system_transition(alert, "open", now, "snooze expired")


def escalation_due(alert: dict, today: date) -> bool:
    """Unacknowledged overnight, or an order now overdue.

    Once per day at most: ``last_escalated_date`` is the
    guard, so re-running the morning check never bumps the
    level twice for the same morning.
    """
    if alert.get("last_escalated_date") == today.isoformat():
        return False
    state = alert_state(alert)
    if state == "open":
        raised = alert.get("check_date")
        return bool(raised) and raised < today.isoformat()
    if state == "ordered":
        expected = alert.get("expected_delivery_date")
        return bool(expected) and expected < today.isoformat()
    return False


def escalate(alert: dict, today: date, now: datetime):
    """Bump the escalation level; state itself is unchanged."""
    updated = copy.deepcopy(alert)
    updated["escalation_level"] = (
        int(updated.get("escalation_level") or 0) + 1
    )
    updated["last_escalated_date"] = today.isoformat()
    updated["escalated_at"] = now.isoformat()
    updated["updated_at"] = now.isoformat()
    history = updated.get("history") or []
    history.append({
        "action": "escalated",
        "from_state": alert_state(alert),
        "to_state": alert_state(alert),
        "actor": "system",
        "at": now.isoformat(),
        "note": (
            "still unacknowledged"
            if alert_state(alert) == "open"
            else "order past its expected delivery date"
        ),
    })
    updated["history"] = history
    return updated


def alert_action_response(store, payload, now: datetime):
    """Endpoint logic without the HTTP types.

    Returns ``(status, body)``: 200 with the updated alert
    (``changed`` False on an idempotent repeat), 404 for an
    unknown alert id, 409 for a refused transition (with
    the current state and allowed actions), 422 for a
    malformed request.
    """
    if not isinstance(payload, dict):
        return 422, {"error": "body must be a JSON object"}
    try:
        parse_alert_id(payload.get("alert_id"))
    except ValueError as exc:
        return 422, {"error": str(exc)}
    alert = store.get_alert(payload["alert_id"].strip())
    if alert is None:
        return 404, {"error": "alert not found"}
    try:
        updated, changed = transition(
            alert,
            payload.get("action"),
            payload.get("actor"),
            now,
            note=payload.get("note"),
            snooze_until=payload.get("snooze_until"),
            expected_delivery_date=payload.get(
                "expected_delivery_date"
            ),
        )
    except InvalidTransition as exc:
        return 409, {
            "error": str(exc),
            "state": exc.current,
            "allowed_actions": exc.allowed,
        }
    except ValueError as exc:
        return 422, {"error": str(exc)}
    if changed:
        store.update_alert(updated)
    return 200, {
        "alert": updated,
        "changed": changed,
        "allowed_actions": allowed_actions(updated),
    }
