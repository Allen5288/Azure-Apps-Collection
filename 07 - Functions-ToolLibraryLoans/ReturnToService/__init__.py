"""POST /api/ReturnToService -- a repaired tool goes back out.

Clears the out-of-service note a damaged return left, records the
repair, and starts the head-of-queue hold clock (three open days)
from today. The response says whether a reservation is waiting
and when its hold expires, without naming that member.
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
        result = get_desk().return_to_service(payload, date.today())
    except LoanError as err:
        return _error(err)
    logging.info("Returned to service %s: status %s, hold expires %s",
                 result["asset_id"], result["status"],
                 result["hold_expires_on"])
    return _json_response(result, 200)
