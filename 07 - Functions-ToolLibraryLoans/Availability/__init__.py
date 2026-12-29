"""GET /api/Availability?asset_id=DRILL-01 -- is this tool on the shelf?

Public-safe view: status, due date if it is out, and how many members
are queued. Never who holds it or who is waiting."""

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
    asset_id = req.params.get("asset_id")
    if not asset_id:
        return _json_response(
            {"error": {"code": "missing_asset_id",
                       "message": "Pass ?asset_id=DRILL-01."}}, 400)
    try:
        result = get_desk().availability(asset_id, date.today())
    except LoanError as err:
        return _error(err)
    return _json_response(result, 200)

