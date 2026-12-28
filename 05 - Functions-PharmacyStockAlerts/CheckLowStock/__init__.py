"""CheckLowStock -- timer trigger, the morning order check.

Runs at 07:30 Sydney time, Monday to Saturday (see
function.json and the WEBSITE_TIME_ZONE note in the README):
before opening, so the day's order can go to the wholesaler
with the morning run instead of being discovered at the
counter at noon.

One run reads every recorded line, and for each line at or
below its reorder point writes an alert record
(``shared.store.run_low_stock_check``). Alert ids carry the
check date, so the run is idempotent: a duplicate timer
firing, or a manual re-run after fixing a bad count, creates
no second alert for the same line on the same day -- the
summary logs it as suppressed instead.

Day 3 adds the staff notification: when this run raises new
alerts, the morning order list built from today's alerts
(shared/orderlist.py) is summarised and sent through the
sender seam (shared/notify.py) -- the function log by
default, a configured https webhook when NOTIFY_CHANNEL says
so. A re-run that creates no new alerts sends no second
notification, so staff get one summary per morning.

Day 4 makes the check lifecycle-aware (see
``run_low_stock_check``): active alerts from earlier days
suppress re-alerting, resolved lines that drop again raise
a fresh alert, restocked lines auto-resolve, snoozes wake,
and unacknowledged or overdue alerts escalate once per day
-- an escalation-only morning still notifies staff.
"""

import logging
from datetime import datetime
from zoneinfo import ZoneInfo

import azure.functions as func
from shared.notify import get_sender, notify_after_check
from shared.store import get_store, run_low_stock_check

logger = logging.getLogger(__name__)

SYDNEY = ZoneInfo("Australia/Sydney")


def main(mytimer: func.TimerRequest) -> None:
    """Timer trigger: raise today's low-stock alerts, once each."""
    if mytimer.past_due:
        logger.warning("CheckLowStock is running late (past_due)")

    now = datetime.now(SYDNEY)
    store = get_store()
    summary = run_low_stock_check(store, now.date(), now)
    notification = notify_after_check(
        store, summary, now.date(), get_sender()
    )

    for alert in summary["alerts"]:
        logger.info(
            "Low stock: %s (%s) %s, %d on hand, reorder at %d, "
            "suggested order %d",
            alert["sku"],
            alert["name"],
            alert["status"],
            alert["quantity_on_hand"],
            alert["reorder_point"],
            alert["suggested_order_quantity"],
        )
    logger.info(
        "CheckLowStock %s: %d lines checked, %d needing order, "
        "%d alerts created, %d suppressed as same-day duplicates, "
        "%d suppressed by an active earlier alert, "
        "%d fresh after resolved, %d auto-resolved, %d escalated",
        summary["check_date"],
        summary["lines_checked"],
        summary["lines_needing_order"],
        summary["alerts_created"],
        summary["alerts_suppressed_duplicate"],
        summary["alerts_suppressed_active"],
        summary["alerts_fresh_after_resolved"],
        summary["alerts_auto_resolved"],
        summary["alerts_escalated"],
    )
    for alert in summary["escalated_alerts"]:
        logger.warning(
            "Escalated: %s (%s) state %s, raised %s, level %d",
            alert["sku"], alert["name"], alert["state"],
            alert["check_date"], alert["escalation_level"],
        )
    logger.info(
        "CheckLowStock notification: sent=%s channel=%s %s",
        notification["sent"],
        notification["channel"],
        notification.get("subject") or notification.get("reason", ""),
    )
