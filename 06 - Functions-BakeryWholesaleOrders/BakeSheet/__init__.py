"""Timer trigger, 15:00 Sydney Mon-Sat -- bake sheet to the bakers.

Runs an hour after the 14:00 cutoff so late-but-legal orders are in.
On Saturday it builds Monday's sheet (no Sunday bake or delivery);
every other day it builds tomorrow's. Orders come from
``shared.store.get_store`` -- Cosmos DB in Azure, where listing one
delivery date reads a single partition, and in-memory locally.

Day 3 sends the sheet instead of only logging it: through
``shared.notify.get_sender`` (log by default, an https webhook
when NOTIFY_* settings say so), claimed in the store first so a
timer re-run cannot send the bakers the same sheet twice. The
sheet is still logged as JSON, and the returned sheet carries
the notification result -- a failed send is logged as an error
there, not raised, because the orders are already stored and
failing the timer would neither un-store them nor retry the
send (see ``shared/notify.py``).
"""

import json
import logging
from datetime import timedelta

from shared.notify import get_sender, send_bake_sheet
from shared.orders import build_bake_sheet, earliest_delivery, now_sydney
from shared.store import get_store

logger = logging.getLogger(__name__)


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
    store = get_store()
    sheet = build_bake_sheet(
        store.list_for_date(delivery.isoformat()), delivery)
    logger.info("Bake sheet for %s: %s", delivery.isoformat(), json.dumps(sheet))
    sheet["notification"] = send_bake_sheet(store, get_sender(), sheet)
    return sheet
