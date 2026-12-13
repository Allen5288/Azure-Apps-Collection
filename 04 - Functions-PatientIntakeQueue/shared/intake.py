"""Patient intake rules — validation, queue envelope and triage.

Pure logic, no Azure imports: both triggers (SubmitIntake over
HTTP, ProcessIntake off the queue) call into here, and the tests
cover every rule without touching Azure.

The clinic problem: the intake form on the website used to post
straight into the booking flow, so a slow downstream step (or a
closed clinic) meant the patient waited on a spinner — or the
enquiry was lost. This case splits the two halves with a Storage
Queue. The form gets a fast 202 with an intake id; the queue
holds the enquiry until the triage function picks it up, retries
it if something transient fails, and parks it in the poison
queue if it can never be processed.

Triage here is front-desk routing only — which callback list an
enquiry lands on, and how soon. It is not a diagnosis and never
tells a patient what their condition is.
"""

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

SYDNEY = ZoneInfo("Australia/Sydney")

QUEUE_NAME = "patient-intake"
MESSAGE_VERSION = 1

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

# Words that move an enquiry to practitioner review the same
# business day. Deliberately plain front-desk language: these
# are things a receptionist is trained to escalate, not a
# clinical assessment.
ESCALATE_PHRASES = (
    "numbness",
    "pins and needles",
    "weakness",
    "bladder",
    "bowel",
    "chest pain",
    "fever",
    "after a fall",
    "car accident",
    "getting worse quickly",
)

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PHONE_AU = re.compile(r"^(?:\+61|0)(4\d{8})$")


def _text(payload: dict, field: str, *, required: bool, max_len: int) -> str:
    value = payload.get(field, "")
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ValueError(f"{field} must be text")
    value = " ".join(value.split())
    if required and not value:
        raise ValueError(f"{field} is required")
    if len(value) > max_len:
        raise ValueError(f"{field} must be {max_len} characters or fewer")
    return value


def normalise_phone(raw: str) -> str:
    """Return an Australian mobile as +61 4xx xxx xxx digits only.

    Accepts 0412 345 678, +61 412 345 678 and the same without
    spaces. Anything else is rejected rather than guessed at —
    the callback number is the one field the clinic cannot
    afford to get wrong.
    """
    compact = re.sub(r"[\s\-()]", "", raw or "")
    match = _PHONE_AU.match(compact)
    if not match:
        raise ValueError("phone must be an Australian mobile (04xx xxx xxx)")
    return "+61" + match.group(1)


def validate_intake(payload) -> dict:
    """Validate one intake form submission; return the cleaned form.

    Raises ValueError with a patient-readable reason. Unknown
    fields are dropped, not stored — the queue message should
    carry exactly what the clinic asked for, nothing a browser
    chose to add.
    """
    if not isinstance(payload, dict):
        raise ValueError("body must be a JSON object")

    name = _text(payload, "name", required=True, max_len=80)
    if len(name) < 2:
        raise ValueError("name is required")
    phone = normalise_phone(_text(payload, "phone", required=True, max_len=20))
    email = _text(payload, "email", required=False, max_len=120).lower()
    if email and not _EMAIL.match(email):
        raise ValueError("email does not look like an email address")
    reason = _text(payload, "reason", required=True, max_len=500)
    if len(reason) < 3:
        raise ValueError("reason is required")

    pain = payload.get("pain_score")
    if pain is not None:
        # bool is a subclass of int — True is not a pain score.
        if isinstance(pain, bool) or not isinstance(pain, int):
            raise ValueError("pain_score must be a whole number from 0 to 10")
        if not 0 <= pain <= 10:
            raise ValueError("pain_score must be a whole number from 0 to 10")

    days = payload.get("preferred_days") or []
    if not isinstance(days, list) or any(
        not isinstance(d, str) or d.lower() not in WEEKDAYS for d in days
    ):
        raise ValueError("preferred_days must be a list like ['mon', 'wed']")
    # Keep the patient's order, drop duplicates.
    preferred_days = list(dict.fromkeys(d.lower() for d in days))

    if payload.get("consent") is not True:
        raise ValueError("consent is required before the clinic can call back")

    return {
        "name": name,
        "phone": phone,
        "email": email,
        "reason": reason,
        "pain_score": pain,
        "preferred_days": preferred_days,
        "consent": True,
    }


def idempotency_key(cleaned: dict) -> str:
    """Stable key for one enquiry: same phone + same reason.

    A patient who double-taps submit, or whose browser retries,
    produces the same key, so day 4's duplicate check can spot
    the second copy instead of ringing them twice.
    """
    material = f"{cleaned['phone']}|{cleaned['reason'].lower()}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def build_message(cleaned: dict, intake_id: str, submitted_at: datetime) -> dict:
    """The queue envelope: versioned, so a future shape change
    can be told apart from messages already sitting in the queue."""
    return {
        "version": MESSAGE_VERSION,
        "intake_id": intake_id,
        "submitted_at": submitted_at.astimezone(timezone.utc).isoformat(),
        "idempotency_key": idempotency_key(cleaned),
        "intake": cleaned,
    }


def triage(cleaned: dict) -> dict:
    """Decide the callback list and how soon. Routing, not diagnosis."""
    reason = cleaned["reason"].lower()
    pain = cleaned.get("pain_score")
    escalated = [p for p in ESCALATE_PHRASES if p in reason]

    if escalated or (pain is not None and pain >= 8):
        return {
            "priority": "urgent",
            "route": "practitioner-review",
            "callback_window": "same business day",
            "triage_reasons": escalated
            or [f"pain_score {pain} is 8 or higher"],
        }
    if (pain is not None and pain >= 5) or "getting worse" in reason:
        return {
            "priority": "soon",
            "route": "front-desk-callback",
            "callback_window": "next business day",
            "triage_reasons": [f"pain_score {pain} is 5 or higher"]
            if pain is not None and pain >= 5
            else ["reason says it is getting worse"],
        }
    return {
        "priority": "routine",
        "route": "front-desk-callback",
        "callback_window": "within 2 business days",
        "triage_reasons": ["no escalation words and pain below 5"],
    }


def _add_business_days(moment: datetime, days: int) -> datetime:
    """Move forward whole business days (Mon–Fri), same clock time."""
    result = moment
    remaining = days
    while remaining:
        result += timedelta(days=1)
        if result.weekday() < 5:
            remaining -= 1
    return result


def callback_by(priority: str, submitted_at: datetime) -> datetime:
    """Latest callback moment, Sydney time.

    Urgent enquiries submitted before 17:00 on a business day
    are due that day; after hours they roll to 10:00 the next
    business day, because nobody is at the desk to ring.
    """
    local = submitted_at.astimezone(SYDNEY)
    if priority == "urgent":
        if local.weekday() < 5 and local.hour < 17:
            return local.replace(hour=17, minute=0, second=0, microsecond=0)
        nxt = _add_business_days(local, 1)
        return nxt.replace(hour=10, minute=0, second=0, microsecond=0)
    if priority == "soon":
        return _add_business_days(local, 1).replace(
            hour=17, minute=0, second=0, microsecond=0
        )
    return _add_business_days(local, 2).replace(
        hour=17, minute=0, second=0, microsecond=0
    )


def parse_queue_message(body) -> dict:
    """Parse one queue message body into its envelope.

    Raises ValueError for anything that can never succeed —
    bad JSON, wrong version, a form that no longer validates.
    ProcessIntake lets that propagate: the runtime retries a
    few times (host.json maxDequeueCount) and then moves the
    message to the patient-intake-poison queue, where day 3's
    report will surface it instead of it vanishing.
    """
    if isinstance(body, (bytes, bytearray)):
        body = body.decode("utf-8", errors="strict")
    try:
        envelope = json.loads(body)
    except (TypeError, ValueError, UnicodeDecodeError) as exc:
        raise ValueError("queue message is not valid JSON") from exc
    if not isinstance(envelope, dict):
        raise ValueError("queue message must be a JSON object")
    if envelope.get("version") != MESSAGE_VERSION:
        raise ValueError(f"unsupported message version {envelope.get('version')!r}")
    if not str(envelope.get("intake_id") or "").strip():
        raise ValueError("queue message has no intake_id")
    # Re-validate on the way out of the queue: the message may
    # have been sitting there while the rules changed, and a
    # hand-edited message should not skip the checks.
    envelope["intake"] = validate_intake(envelope.get("intake"))
    return envelope


def process_message(body, processed_at: datetime) -> dict:
    """Turn one queue message into the triaged intake record.

    Day 1 returns (and logs) this record; day 2 stores it in
    Cosmos DB and adds a status endpoint, so the record shape
    is fixed here, where the tests can pin it.
    """
    envelope = parse_queue_message(body)
    cleaned = envelope["intake"]
    decision = triage(cleaned)
    submitted_at = datetime.fromisoformat(envelope["submitted_at"])
    return {
        "id": envelope["intake_id"],
        "intake_id": envelope["intake_id"],
        "idempotency_key": envelope.get("idempotency_key")
        or idempotency_key(cleaned),
        "phone": cleaned["phone"],
        "name": cleaned["name"],
        "email": cleaned["email"],
        "reason": cleaned["reason"],
        "pain_score": cleaned["pain_score"],
        "preferred_days": cleaned["preferred_days"],
        "status": "triaged",
        "priority": decision["priority"],
        "route": decision["route"],
        "callback_window": decision["callback_window"],
        "callback_by": callback_by(decision["priority"], submitted_at).isoformat(),
        "triage_reasons": decision["triage_reasons"],
        "submitted_at": envelope["submitted_at"],
        "processed_at": processed_at.astimezone(timezone.utc).isoformat(),
    }
