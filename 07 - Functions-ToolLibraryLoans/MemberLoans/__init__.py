"""GET /api/MemberLoans?member_id=M-100 -- what does this member hold?

The desk's view of one member: active loans (soonest due first, with
overdue flags and the late fee so far), returned history, and whether
an overdue tool currently blocks them from borrowing. Unlike
Availability this names a member's loans, so it stays behind the
function key like the other desk endpoints -- it is for the volunteer
at the desk, not a public page. An unknown member id is an empty
history, not a 404 (there is no member registry yet; see
``LoanDesk.member_loans``).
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
    member_id = req.params.get("member_id")
    if not member_id:
        return _json_response(
            {"error": {"code": "missing_member_id",
                       "message": "Pass ?member_id=M-100."}}, 400)
    try:
        result = get_desk().member_loans(member_id, date.today())
    except LoanError as err:
        return _error(err)
    logging.info("Member lookup %s: %s active, blocked=%s",
                 result["member_id"], result["active_loan_count"],
                 result["blocked_by_overdue"])
    return _json_response(result, 200)
