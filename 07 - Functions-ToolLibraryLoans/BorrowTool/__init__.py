"""POST /api/BorrowTool -- a member borrows a tool.

Thin wrapper: parse JSON, hand the payload to shared.loans for every
rule, answer 201 (or 200 for a safe retry with the same
idempotency_key). Rejections carry a stable ``code`` plus the detail
the desk needs, such as the due date of the loan blocking this one."""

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
        loan, created = get_desk().borrow(payload, date.today())
    except LoanError as err:
        return _error(err)
    logging.info("Loan %s: %s to member %s, due %s (%s)",
                 loan["id"], loan["asset_id"], loan["member_id"],
                 loan["due_date"], "created" if created else "duplicate retry")
    return _json_response({**loan, "duplicate": not created},
                          201 if created else 200)

