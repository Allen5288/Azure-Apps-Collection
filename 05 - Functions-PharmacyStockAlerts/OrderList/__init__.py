"""OrderList -- HTTP trigger, the morning order list.

    GET /api/OrderList
    GET /api/OrderList?supplier=Example%20Wholesaler
    GET /api/OrderList?date=2026-12-21&format=text

Reads back the alert records the 07:30 timer raised, grouped
by supplier and worst first (``shared/orderlist.py``), with
the same plain-text summary the staff notification carries.
``format=text`` returns just that summary, for a quick read
or a printed copy at the counter; the default JSON carries
the grouped list plus the notification subject/text, so a
caller never has to rebuild either.

Function auth, like RecordStock: what the pharmacy is about
to order is the pharmacy's business. A malformed or future
``date`` is a 422, never an empty list -- an empty list must
only ever mean "nothing to order".
"""

import json
from datetime import datetime
from zoneinfo import ZoneInfo

import azure.functions as func

from shared.orderlist import order_list_response
from shared.store import get_store

SYDNEY = ZoneInfo("Australia/Sydney")


def main(req: func.HttpRequest) -> func.HttpResponse:
    """HTTP trigger: today's order list, or a past day's."""
    today = datetime.now(SYDNEY).date()
    status, body, mimetype = order_list_response(
        get_store(), dict(req.params), today
    )
    return func.HttpResponse(
        body if isinstance(body, str) else json.dumps(body),
        status_code=status,
        mimetype=mimetype,
    )
