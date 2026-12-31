"""POST /api/RenewLoan -- renew a loan once, queue permitting.

Thin wrapper: the rules (once only, nobody queued, not overdue,
only the holder) live in shared.loans. The new due date extends
from the current due date, so renewing early never shortens the
loan. Rejections carry a stable ``code`` plus the due date or
queue length the desk needs to explain the answer.
"""

import json
import logging
from datetime import date

import azure.functions as func

from shared.loans import LoanError, get_desk


def _json_response(body, status):
    return func.HttpResponse(json.dumps(body), status_code=status,
                             mimetype="application/json")


def _error(err):
    return _json_response(
        {"error": {"code": err.code, "message": err.message, **err.details}},
        err.status)


def main(req):
    try:
        payload = req.get_json()
    except ValueError:
        return _json_response(
            {"error": {"code": "bad_json",
                       "message": "Request body must be JSON."}}, 400)
    try:
        # WEBSITE_TIME_ZONE=Australia/Sydney makes date.today() the
        # library's local date in Azure; see README.
        loan = get_desk().renew(payload, date.today())
    except LoanError as err:
        return _error(err)
    logging.info("Renewal %s: %s for member %s, due %s -> %s",
                 loan["id"], loan["asset_id"], loan["member_id"],
                 loan["previous_due_date"], loan["due_date"])
    return _json_response(loan, 200)
