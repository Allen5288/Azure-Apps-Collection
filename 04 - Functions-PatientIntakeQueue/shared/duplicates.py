"""Duplicate detection for patient intakes — pure rules, no Azure.

Day 4. A double-tap on submit, a browser retry, or a patient who
re-sends the form an hour later because nobody has rung yet must
not put the same person on the callback list twice. The desk
rings once; the second copy is stored, marked ``duplicate`` and
pointed at the first, so a status lookup explains itself instead
of looking lost.

Two strengths of match, both requiring the same normalised phone
number — two family members sharing a reason ("back pain") are
not duplicates, and the same person with a genuinely new problem
is not either:

- ``exact`` — the idempotency keys match (same phone + same
  reason text, hashed at submit time in ``shared/intake.py``).
- ``similar`` — the reason word sets overlap heavily (Jaccard
  similarity at or above ``SIMILARITY_THRESHOLD``), which catches
  "Lower back pain after gardening" re-sent as "lower back pain
  from gardening!" without pretending to understand the words.

Only enquiries submitted within ``DUPLICATE_WINDOW`` of each
other can match: the same back pain reported again next month
is a new enquiry and deserves its own callback. Records already
marked ``duplicate`` never anchor a match, so a third copy points
at the original, not at the second copy. The candidate's own id
is excluded, so a queue retry reprocessing the same message is
an upsert, not a duplicate of itself.

The threshold is a front-desk heuristic, not a clinical one. It
errs towards keeping both enquiries (a second call is a small
annoyance; a swallowed enquiry is a lost patient), and every
decision is stored on the record so the desk can see why.
"""

import re
from datetime import datetime, timedelta, timezone

DUPLICATE_WINDOW = timedelta(hours=72)
SIMILARITY_THRESHOLD = 0.6

# Words that carry no signal about which problem the patient is
# reporting. Kept short on purpose: stripping too much makes
# different reasons look alike.
_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "the",
        "my",
        "i",
        "me",
        "in",
        "on",
        "of",
        "to",
        "for",
        "with",
        "after",
        "from",
        "since",
        "have",
        "has",
        "had",
        "is",
        "it",
    }
)

_WORD = re.compile(r"[a-z0-9]+")


def reason_tokens(reason: str) -> frozenset:
    """The meaningful words of a reason, lowercased, as a set."""
    return frozenset(
        word
        for word in _WORD.findall((reason or "").lower())
        if word not in _STOPWORDS
    )


def reason_similarity(first: str, second: str) -> float:
    """Jaccard similarity of two reasons' word sets, 0.0 to 1.0."""
    left, right = reason_tokens(first), reason_tokens(second)
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def _submitted_at(record: dict) -> datetime | None:
    raw = record.get("submitted_at") or ""
    try:
        moment = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def find_duplicate(candidate: dict, existing) -> dict | None:
    """Return the match for ``candidate`` among ``existing``, or None.

    ``existing`` is the stored records for the candidate's phone
    number (the store seam in ``shared/store.py``); records for
    other phones are ignored here too, so the rule holds even if
    a caller passes a wider list. When several records match,
    the earliest submitted one wins — that is the enquiry the
    desk will ring about.
    """
    candidate_at = _submitted_at(candidate)
    matches = []
    for record in existing or []:
        if record.get("intake_id") == candidate.get("intake_id"):
            continue  # queue retry of the same message, not a copy
        if record.get("phone") != candidate.get("phone"):
            continue
        if record.get("status") == "duplicate":
            continue  # anchor on the original, never on a copy
        record_at = _submitted_at(record)
        if candidate_at is None or record_at is None:
            continue  # cannot prove they are close in time
        if abs(candidate_at - record_at) > DUPLICATE_WINDOW:
            continue

        if (
            candidate.get("idempotency_key")
            and record.get("idempotency_key") == candidate["idempotency_key"]
        ):
            match_type, similarity = "exact", 1.0
        else:
            similarity = reason_similarity(
                candidate.get("reason", ""), record.get("reason", "")
            )
            if similarity < SIMILARITY_THRESHOLD:
                continue
            match_type = "similar"
        matches.append((record_at, record, match_type, similarity))

    if not matches:
        return None
    matches.sort(key=lambda item: item[0])
    _, original, match_type, similarity = matches[0]
    return {
        "duplicate_of": original["intake_id"],
        "match_type": match_type,
        "similarity": round(similarity, 3),
        "window_hours": int(DUPLICATE_WINDOW.total_seconds() // 3600),
    }


def mark_duplicate(record: dict, match: dict) -> dict:
    """Return ``record`` marked as a duplicate of the original.

    The triage fields stay on the record — the desk can see what
    the copy would have been — but ``status`` keeps it off the
    callback list, which only reads ``triaged`` records.
    """
    return {
        **record,
        "status": "duplicate",
        "duplicate_of": match["duplicate_of"],
        "duplicate_match": match["match_type"],
        "duplicate_similarity": match["similarity"],
    }
