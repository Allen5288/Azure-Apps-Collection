"""SendLoanReminders -- daily timer trigger (day 3).

Runs once a day at 09:00 Sydney time (see function.json; the
schedule follows WEBSITE_TIME_ZONE=Australia/Sydney, which is also
what makes ``date.today()`` the library's local date) and sends
the day's three kinds of reminder email: due soon (the day before
the due date, or the due date itself after a missed run),
overdue (at most one nudge per three late days), and "your
reserved tool is back" to the head of a queue whose tool is on
the shelf. Expired reservation holds are swept first, so a
promoted head is notified in the same run. The rules, windows
and wording live in
``shared/reminders.py``; this wrapper only supplies the desk and
today's date, and surfaces failures.

Send-once is claimed in the store before each send, so a re-run
of this timer -- manual, duplicate firing, or a second instance
-- sends nothing twice. A message whose send raises has its
claim released and is retried on the next run; the run still
finishes the rest of the day's messages, then raises so the
failure is visible in the function log instead of passing as a
clean run. A store failure while claiming stops the run outright:
no claim, no send.

The sender is log-by-default (``shared/sender.py``): until a real
email provider is configured at deployment (day 5), reminders are
written to the function log and do not reach members, and the run
logs a warning saying so. An unknown REMINDER_SENDER value fails
the run before anything is claimed.
"""

import logging
from datetime import date

from shared.loans import get_desk
from shared.reminders import run_reminders


def main(mytimer):
    if getattr(mytimer, "past_due", False):
        logging.warning(
            "SendLoanReminders is running late (past_due); "
            "due-soon and overdue windows catch up by design.")
    today = date.today()
    summary = run_reminders(get_desk(), today)
    logging.info(
        "SendLoanReminders %s: %s planned, %s sent, %s already "
        "claimed, %s failed, %s skipped, %s hold(s) expired.",
        summary["date"], summary["planned"], summary["sent"],
        summary["already_claimed"], summary["failed"],
        summary["skipped"], summary.get("holds_expired", 0))
    if summary["failed"]:
        raise RuntimeError(
            f"{summary['failed']} reminder(s) failed to send on "
            f"{summary['date']}; their send-once claims were "
            "released, so the next run retries them.")
