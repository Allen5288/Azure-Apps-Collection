"""Timer trigger, 15:00 Sydney Mon-Sat -- build tomorrow's bake sheet.

Runs an hour after the 14:00 cutoff so late-but-legal orders are in.
On Saturday it builds Monday's sheet (no Sunday bake or delivery);
every other day it builds tomorrow's. Day 1 logs the sheet as JSON;
day 3 sends it to the bakers. Because day-1 storage is in-memory, a
host restart between cutoff and 15:00 loses the day's orders -- the
reason Cosmos DB lands on day 2, before anyone relies on this.
"""

import json
import logging
from datetime import timedelta

from shared.orders import build_bake_sheet, earliest_delivery, now_sydney
from shared.store import STORE


def next_delivery_date(now):
    """The delivery day this run is baking for.

    Reuses the cutoff walk: at 15:00 the next open delivery date is
    exactly the one whose orders just closed (tomorrow, or Monday
    when run on Saturday).
    """
    # Step back before the 14:00 cutoff so earliest_delivery names the
    # day that just closed rather than the one after it.
    return earliest_delivery(now - timedelta(hours=2))


def main(timer):
    now = now_sydney()
    delivery = next_delivery_date(now)
    sheet = build_bake_sheet(STORE.list_for_date(delivery.isoformat()), delivery)
    logging.info("Bake sheet for %s: %s", delivery.isoformat(), json.dumps(sheet))
    return sheet
