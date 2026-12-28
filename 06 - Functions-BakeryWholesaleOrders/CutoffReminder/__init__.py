"""Timer trigger, 12:00 Sydney Mon-Sat -- cutoff reminders to cafes.

Two hours before the 14:00 cutoff, cafes that ordered for the
same delivery day last week but have not ordered for the
upcoming delivery get one reminder, while there is still time
to act. On Saturday the upcoming delivery is Monday (no Sunday
bake), so the comparison is last Monday's orders. The rules,
the message and the send-once claim live in
``shared/notify.py``; this wrapper only wires the clock, the
store and the sender together. Sending defaults to the
function log until NOTIFY_* settings configure a webhook.
"""

import json
import logging

from shared.notify import get_sender, run_cutoff_reminders
from shared.orders import now_sydney
from shared.store import get_store

logger = logging.getLogger(__name__)


def main(timer):
    summary = run_cutoff_reminders(get_store(), get_sender(), now_sydney())
    logger.info("Cutoff reminders: %s", json.dumps(summary))
    return summary
