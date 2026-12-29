"""POST /api/ReserveTool -- join the FIFO queue for a tool that is out.

Reserving a tool that is sitting on the shelf is rejected: borrow it
instead. Queue position is returned so the member knows where they
stand."""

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
        result = get_desk().reserve(payload, date.today())
    except LoanError as err:
        return _error(err)
    logging.info("Reservation: %s for member %s at position %s", result["asset_id"], result["member_id"], result["queue_position"])
    return _json_response(result, 201)

