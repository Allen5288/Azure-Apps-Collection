"""Pre-deploy smoke check — the whole case, end to end, offline.

Run this before publishing to Azure, and again after any
settings change:

    python scripts/smoke_check.py [--settings local.settings.json]

What it does, in order:

1. Loads the settings file (default ``local.settings.json`` in
   the case folder) — real environment variables win over the
   file, so CI can inject secrets without writing them to disk.
2. Runs ``shared.config.validate_config`` — deploy-readiness,
   stricter than the local fallbacks: Azurite storage, missing
   or placeholder Cosmos settings, or the wrong time zone all
   fail here, in plain text, instead of in Azure. A settings
   file copied from the ``.example`` template and not filled in
   is *expected* to fail this check.
3. Runs synthetic enquiries through the whole case offline:
   validate → queue envelope → process/triage → in-memory
   store → duplicate check on a resubmission → callback list
   ordering → poison diagnosis of an unprocessable message.
   The rules under test are the same pure functions the
   triggers call — no queue, no Cosmos DB, no function host,
   no network, and nothing is enqueued or stored anywhere real.

Exit code 0 means every check passed; 1 means at least one
failed, and the failing check is named. Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import datetime, timezone

CASE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, CASE_ROOT)

from shared.callbacks import build_callback_list  # noqa: E402
from shared.config import validate_config  # noqa: E402
from shared.duplicates import find_duplicate, mark_duplicate  # noqa: E402
from shared.intake import build_message, process_message, validate_intake  # noqa: E402
from shared.poison import diagnose_message  # noqa: E402
from shared.store import InMemoryIntakeStore, public_status  # noqa: E402

logging.basicConfig(level=logging.WARNING, format="%(message)s")


def load_settings(path: str) -> list[str]:
    """Load a local.settings.json file's Values into os.environ.

    Only fills in names that are not already set — a real
    environment variable always wins over the file. Returns the
    names that were loaded.
    """
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    loaded = []
    for name, value in data.get("Values", {}).items():
        if name not in os.environ:
            os.environ[name] = str(value)
            loaded.append(name)
    return loaded


def check(name: str, func, results: list[tuple[str, bool, str]]) -> None:
    """Run one check, record PASS/FAIL with a detail string."""
    try:
        detail = func()
    except Exception as exc:  # noqa: BLE001 — a failed check is a result
        results.append((name, False, f"{type(exc).__name__}: {exc}"))
        return
    results.append((name, True, detail or ""))


def _process(store, form: dict, intake_id: str, submitted_at: datetime) -> dict:
    """SubmitIntake + ProcessIntake, minus Azure: validate,
    envelope, process, duplicate-check, store."""
    cleaned = validate_intake(form)
    envelope = build_message(cleaned, intake_id, submitted_at)
    record = process_message(json.dumps(envelope), submitted_at)
    match = find_duplicate(record, store.list_by_phone(record["phone"]))
    if match:
        record = mark_duplicate(record, match)
    return store.upsert(record)


def _dry_run() -> str:
    """Urgent + routine enquiries, a resubmission, the callback
    list, and a poison diagnosis — all offline, fixed clock."""
    # Friday 2026-12-18 09:00 Sydney = 2026-12-17 22:00 UTC.
    submitted = datetime(2026, 12, 17, 22, 0, tzinfo=timezone.utc)
    store = InMemoryIntakeStore()

    urgent = _process(
        store,
        {
            "name": "Alex Chen",
            "phone": "0412 345 678",
            "reason": "Sharp back pain with numbness down one leg",
            "pain_score": 9,
            "preferred_days": ["mon"],
            "consent": True,
        },
        "intake-smoke-urgent",
        submitted,
    )
    assert urgent["priority"] == "urgent", urgent
    assert urgent["status"] == "triaged", urgent

    routine = _process(
        store,
        {
            "name": "Sam Lee",
            "phone": "0423 456 789",
            "reason": "Mild shoulder stiffness after desk work",
            "pain_score": 3,
            "preferred_days": ["wed", "fri"],
            "consent": True,
        },
        "intake-smoke-routine",
        submitted,
    )
    assert routine["priority"] == "routine", routine

    # The double-tap: same phone, same reason, new intake id.
    copy = _process(
        store,
        {
            "name": "Alex Chen",
            "phone": "0412 345 678",
            "reason": "Sharp back pain with numbness down one leg",
            "pain_score": 9,
            "preferred_days": ["mon"],
            "consent": True,
        },
        "intake-smoke-copy",
        submitted,
    )
    assert copy["status"] == "duplicate", copy
    assert copy["duplicate_of"] == "intake-smoke-urgent", copy
    assert public_status(copy)["duplicate_of"] == "intake-smoke-urgent"

    listing = build_callback_list(store.list_triaged(), now=submitted)
    ids = [item["intake_id"] for item in listing["items"]]
    assert ids == ["intake-smoke-urgent", "intake-smoke-routine"], ids
    assert listing["by_priority"]["urgent"] == 1, listing

    poison = diagnose_message("this is not json")
    assert poison["category"] == "not_json", poison

    return (
        "urgent triaged for same-day practitioner review, routine "
        "queued behind it, resubmission marked duplicate of the "
        "original, callback list urgent-first, poison message "
        "diagnosed as not_json"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--settings",
        default=os.path.join(CASE_ROOT, "local.settings.json"),
        help="settings file to load (default: local.settings.json)",
    )
    args = parser.parse_args(argv)

    results: list[tuple[str, bool, str]] = []
    loaded = load_settings(args.settings)
    check(
        "settings file",
        lambda: (
            f"loaded {len(loaded)} value(s) from {args.settings}"
            if loaded
            else f"no settings file at {args.settings} — using environment only"
        ),
        results,
    )
    check(
        "configuration deploy-ready",
        lambda: validate_config() or "all required settings present and real",
        results,
    )
    check(
        "dry run: submit → triage → duplicate → callback list → poison",
        _dry_run,
        results,
    )

    failed = [r for r in results if not r[1]]
    for name, passed, detail in results:
        print(f"{'PASS' if passed else 'FAIL'}  {name}" + (f" — {detail}" if detail else ""))
    if failed:
        print(f"\n{len(failed)} check(s) failed — fix the settings and re-run.")
        return 1
    print("\nAll checks passed — safe to publish (see DEPLOY.md).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
