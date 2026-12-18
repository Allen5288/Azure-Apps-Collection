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

Day 1 writes alert records and logs the summary; it does not
send anything anywhere. Notifying staff (and an endpoint to
read the morning list) is a later day in the build plan, and
the alert record is the thing that notification will read.
"""

import logging
from datetime import datetime
from zoneinfo import ZoneInfo

import azure.functions as func

from shared.store import get_store, run_low_stock_check

SYDNEY = ZoneInfo("Australia/Sydney")


def main(mytimer: func.TimerRequest) -> None:
    """Timer trigger: raise today's low-stock alerts, once each."""
    if mytimer.past_due:
        logging.warning("CheckLowStock is running late (past_due)")

    now = datetime.now(SYDNEY)
    summary = run_low_stock_check(get_store(), now.date(), now)

    for alert in summary["alerts"]:
        logging.info(
            "Low stock: %s (%s) %s, %d on hand, reorder at %d, "
            "suggested order %d",
            alert["sku"],
            alert["name"],
            alert["status"],
            alert["quantity_on_hand"],
            alert["reorder_point"],
            alert["suggested_order_quantity"],
        )
    logging.info(
        "CheckLowStock %s: %d lines checked, %d needing order, "
        "%d alerts created, %d suppressed as same-day duplicates",
        summary["check_date"],
        summary["lines_checked"],
        summary["lines_needing_order"],
        summary["alerts_created"],
        summary["alerts_suppressed_duplicate"],
    )
