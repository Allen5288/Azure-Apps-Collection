"""POST /api/ReturnTool -- a tool comes back to the desk.

Closes the active loan, charges any late fee (capped at replacement
value), and takes a damaged tool out of service. The response says
whether a reservation is waiting, without naming that member."""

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
        result = get_desk().return_tool(payload, date.today())
    except LoanError as err:
        return _error(err)
    logging.info("Return %s: %s, late fee %s cents", result["id"], result["asset_id"], result["late_fee_cents"])
    return _json_response(result, 200)

