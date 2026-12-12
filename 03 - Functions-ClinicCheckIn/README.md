# 03 - Functions clinic check-in


> Daily build, started 2026-12-09. The fourth Azure case, after the
> finished AsyncUserRegisterApi mirror (00), the finished
> BlobTrigger thumbnail pipeline (01) and the finished booking
> reminders (02). Same stack, same clinic, new question: the
> patient has arrived — did they turn up?


## What this is

A Sydney physio clinic (the same clinic as the AI Apps Physio
Clinic Assistant case and the Azure booking-reminders case)
confirms appointments and texts a reminder the evening before.
But a reminder is not attendance: the reminders case reports a
no-show rate every morning, and its own README says the rate is
an *upper bound*, not a verified rate, because the store records
no attendance. A patient who attended but was never marked
attended counts as a no-show.

This case records the attendance. The front desk calls one
endpoint when the patient walks in, the booking is marked
attended with the check-in time, and the morning report reads
the `attended` flag it already looks for — so the day the
clinic starts checking patients in, the same report becomes
exact, with no code change in that case. A second endpoint
lists the whole day — who is due, who arrived, who is late —
so the desk works from one view instead of opening every
booking. A third endpoint cancels a confirmed appointment
before the slot starts, records the reason, and frees the
slot — so the day sheet stops expecting a patient who is not
coming, and the slot is there to offer to the waitlist on
day 4.


## Architecture

```text
Patient arrives at the front desk
  │  clinic calls POST /api/CheckIn/{bookingId}
  ▼
Azure Functions (HTTP trigger, function-level auth)
  │  1. Read the booking from Cosmos DB (bookings container,
  │     the same container the reminders case uses)
  │  2. Check the rules in shared/checkin.py:
  │     confirmed appointment? not cancelled? now inside the
  │     check-in window?
  │  3. Write attended + checked_in_at + check_in_status
  ▼
Cosmos DB document, now carrying its attendance
  └─► the reminders case's morning report reads `attended`
      and the no-show rate stops being an upper bound
```

The day sheet reads the same documents and writes nothing:

```text
Front desk opens the day
  │  clinic calls GET /api/DaySheet?date=2026-12-10
  ▼
Azure Functions (HTTP trigger, function-level auth)
  │  1. Read the day's bookings from Cosmos DB, filtered by
  │     appointment_date
  │  2. Build the sheet in shared/daysheet.py: sort by time,
  │     derive each status from attended + the clock
  ▼
One JSON sheet: rows + summary counts, no writes
```

Cancellation writes onto the same document, and nothing else:

```text
Patient rings to cancel
  │  clinic calls POST /api/CancelCheckIn/{bookingId}
  │  with an optional {"reason": "..."}
  ▼
Azure Functions (HTTP trigger, function-level auth)
  │  1. Read the booking from Cosmos DB (bookings container,
  │     the same container the reminders case uses)
  │  2. Check the rules in shared/cancel.py:
  │     not already cancelled? not already checked in?
  │     confirmed appointment? now before the slot starts?
  │  3. Write status + cancelled_at + cancellation_reason
  ▼
Cosmos DB document, now carrying its cancellation
  ├─► the day sheet leaves it off (it already filters on
  │    `status` == "cancelled"), so the desk stops expecting
  │    a patient who is not coming
  └─► the check-in endpoint refuses it (422, a rule in place
      since day 1), so the slot cannot be resurrected

The freed slot is offered to the waitlist:

```text
Patient rings to cancel (day 3)
  │  CancelCheckIn marks the booking cancelled
  ▼  and offers the freed slot to the first patient in line
Cosmos DB waitlist entry, now "offered" with a 2-hour expiry
  │  the desk rings the patient; the patient says yes
  ▼
Patient claims the slot
  │  clinic calls POST /api/ClaimWaitlist/{waitlistId}
  ▼
Azure Functions (HTTP trigger, function-level auth)
  │  1. Read the waitlist entry + the freed booking
  │  2. Check the rules in shared/waitlist.py:
  │     a live offer? not expired? slot still cancelled?
  │  3. Write the entry "claimed" and re-book the slot
  ▼
Cosmos DB: the freed booking carries the new patient's name
```


## Why an HTTP trigger, and why this case stores nothing new

The finished cases used a timer (the clock is the event), a
blob trigger (a file landing) and an HTTP trigger (a client
waiting for an answer). A check-in is a person standing at a
desk: something has to be told, right now, that they arrived.
That is an HTTP trigger — the front desk is the client, and it
waits for the answer (200, or 422 with the reason).

And the case adds no new container, no new collection, no new
schema of its own: it writes three fields onto the document the
reminders case already stores. A second store for attendance
would be a second source of truth about the same appointment,
and the two would drift — the report would have to join them,
and a booking checked in here but missing there would count as
a no-show anyway. One document, one truth.

## The booking this case checks in

The confirmed appointment document from the reminders case,
plus the three fields this case writes:

```json
{
  "id": "B-1",
  "booking_id": "B-1",
  "name": "Alex Chen",
  "phone": "+61412345678",
  "condition_id": "PH-001",
  "condition": "Lower back pain",
  "practitioner": "Emma Walsh",
  "session_type": "initial",
  "duration_min": 60,
  "price_aud": 120,
  "appointment_at": "2026-12-10T10:30:00+11:00",
  "appointment_date": "2026-12-10",
  "reminder_sent": true,
  "reminded_at": "2026-12-09T17:00:00+11:00",
  "attended": true,
  "checked_in_at": "2026-12-10T10:20:00+11:00",
  "check_in_status": "early"
}
```

Three fields deserve a note:

- **`attended`** is False until the patient checks in. The
  reminders case's report already reads it when present, so
  the same report becomes exact the day this endpoint is used.
- **`checked_in_at`** is the moment of check-in, ISO 8601 with
  offset — so the clinic can see *when* the patient arrived,
  not just that they did.
- **`check_in_status`** is `early` | `on-time` | `late`: early
  is before the slot starts, on-time is the first 15 minutes
  of the slot, late is after that but before the slot ends.
  The clinic cares because a patient 25 minutes late into a
  30-minute slot has nearly no session left — the status is
  the record of that, not just a feeling at the desk.

Cancellation writes three more fields onto the same document
(`status`, `cancelled_at`, `cancellation_reason` — see
Cancellation below). The appointment itself is kept:
`appointment_at` stays, so the record shows *what* was
cancelled. A cancelled booking is still a booking — it is just
not one the desk expects any more.


## Project structure

```text
03 - Functions-ClinicCheckIn/

├── README.md                    # this file
├── DEPLOY.md                    # deployment guide + worked cost (day 5)
├── host.json                    # Functions v4 host config + extension bundle
├── requirements.txt             # runtime deps, pinned (see below)
├── requirements-dev.txt         # pytest, for the tests only
├── local.settings.json.example  # copy to local.settings.json, never commit secrets
├── .gitignore
├── shared/
│   ├── __init__.py
│   ├── checkin.py               # pure check-in rules (no Azure imports)
│   ├── daysheet.py              # pure day-sheet rules (no Azure imports)
│   ├── cancel.py                # pure cancellation rules (no Azure imports)
│   ├── waitlist.py              # pure waitlist rules (no Azure imports)
│   └── config.py                # startup config validation (no Azure imports)
├── CheckIn/                     # HTTP trigger
│   ├── __init__.py
│   └── function.json
├── DaySheet/                    # HTTP trigger
│   ├── __init__.py
│   └── function.json
├── CancelCheckIn/               # HTTP trigger
│   ├── __init__.py
│   └── function.json
├── JoinWaitlist/                # HTTP trigger
│   ├── __init__.py
│   └── function.json
├── Waitlist/                    # HTTP trigger
│   ├── __init__.py
│   └── function.json
├── ClaimWaitlist/               # HTTP trigger
│   ├── __init__.py
│   └── function.json
├── scripts/
│   └── smoke_check.py           # pre-deploy check: config + offline dry run
└── tests/
    ├── conftest.py
    ├── test_checkin.py          # window, status, rejections
    ├── test_checkin_function.py # endpoint wiring, with faked Cosmos DB
    ├── test_daysheet.py         # date parsing, ordering, status, summary
    ├── test_daysheet_function.py # endpoint wiring, with faked Cosmos DB
    ├── test_cancel.py           # reason parsing, rules, rejections
    ├── test_cancel_function.py  # endpoint wiring, with faked Cosmos DB
    ├── test_waitlist.py         # join validation, queue, offer, claim
    ├── test_waitlist_function.py # endpoint wiring + offer on cancel, faked Cosmos DB
    ├── test_config.py           # startup validation
    └── test_smoke_check.py      # the pre-deploy smoke check itself
```


## Stack — same as the finished cases

| Choice | What | Why |
|---|---|---|
| Runtime | Python 3.12, Functions v4, v1 programming model (`function.json` + `__init__.py`) | Same as the finished cases — one runtime to learn, one deployment shape |
| Database | Cosmos DB (NoSQL API), container `bookings`, partition key `/phone` | The same container the reminders case uses — one document, one truth |
| azure-functions | 1.26.0, **not** 2.x | 2.x needs Python 3.13+; on 3.12 the 1.x line is the latest that applies |
| azure-cosmos | 4.17.1 | The Cosmos DB SDK; the finished reminders case pins it |
| Tests | pytest 9.2.0 | Same as the finished cases |

Versions verified on PyPI 4 Dec 2026 by the finished
booking-reminders case and pinned exactly — a rebuild next
month should not silently change the runtime.


## The check-in window

The window opens 30 minutes before the slot starts and closes
when the slot ends (start + duration, from the stored booking
— a caller cannot stretch their own session by checking in).
Before the window opens the patient is too early: the room is
still the previous patient's, and the front desk cannot take
someone for a session that has not started turning over. After
it closes the appointment is over and the patient is a
no-show, not a check-in — the clinic re-books them instead of
pretending the session happened.

Inside the window, the status is the arrival, not the
appointment: early is before the slot starts, on-time is the
first 15 minutes of the slot, late is after that. The
boundaries belong to the patient: checking in exactly when the
window opens, or exactly when the slot ends, is allowed.

## The endpoint

`CheckIn` is an HTTP trigger, `POST /api/CheckIn/{bookingId}`
(function-level auth — the caller passes the function key).
The body is optional: a check-in carries no payload, so an
empty body is a valid request, and the booking id can also come
from `booking_id` in the JSON body when the route has no id.

```bash
curl -X POST "http://localhost:7071/api/CheckIn/B-1?code=<function key>"
```

```json
{
  "id": "B-1",
  "booking_id": "B-1",
  "name": "Alex Chen",
  "phone": "+61412345678",
  "condition_id": "PH-001",
  "condition": "Lower back pain",
  "practitioner": "Emma Walsh",
  "session_type": "initial",
  "duration_min": 60,
  "price_aud": 120,
  "appointment_at": "2026-12-10T10:30:00+11:00",
  "appointment_date": "2026-12-10",
  "reminder_sent": true,
  "reminded_at": "2026-12-09T17:00:00+11:00",
  "attended": true,
  "checked_in_at": "2026-12-10T10:20:00+11:00",
  "check_in_status": "early"
}
```

Three rules decide whether a booking can be checked in, all in
`shared/checkin.py` with no Azure imports, so they are testable
without Cosmos DB:

1. **The booking must have a confirmed appointment** (422 when
   it does not). A booking with no `appointment_at` is a
   request, not an appointment — there is nothing to check in
   to. The clinic confirms it first (reminders case,
   ConfirmBooking).
2. **The booking must not be cancelled** (422). Day 3 adds
   cancellation; a cancelled booking checked in would resurrect
   a slot the clinic already gave away. The check is here from
   day 1 so the rule is in place before cancellation exists.
3. **Now must be inside the check-in window** (422): 30 minutes
   before the slot starts until the slot ends. Too early names
   the time the window opens; too late names the time the
   appointment ended — the front desk can tell the patient
   exactly why, and when to come back.

A fourth rule is checked by the endpoint: **already checked in
is a 200 with the stored document**, not an error. A retry after
a lost response changes nothing — the original check-in time
stands, and checking in twice does not create a second
attendance record.

The status codes follow one taxonomy, the same as the reminders
case: 400 = the request itself is malformed (bad JSON, missing
booking id); 404 = no booking with that id; 422 = the request
parses but the booking cannot be checked in (not confirmed,
cancelled, too early, too late). A Cosmos DB failure is
transient, so it propagates and the runtime returns a 500 — the
same rule as the other cases, where a transient failure is
retried instead of silently swallowed.


## The day sheet

`DaySheet` is an HTTP trigger, `GET /api/DaySheet?date=YYYY-MM-DD`
(function-level auth — the caller passes the function key, the
same as CheckIn). It reads; it never writes.

```bash
curl "http://localhost:7071/api/DaySheet?date=2026-12-10&code=<function key>"
```

```json
{
  "date": "2026-12-10",
  "bookings": [
    {
      "booking_id": "B-1",
      "name": "Alex Chen",
      "practitioner": "Emma Walsh",
      "appointment_at": "2026-12-10T10:30:00+11:00",
      "time": "10:30",
      "status": "booked",
      "minutes_until": 90,
      "check_in_status": null
    }
  ],
  "summary": {
    "total": 1,
    "checked_in": 0,
    "still_expected": 1,
    "late": 0,
    "no_show_risk": 0
  }
}
```

The date is strict: exactly `YYYY-MM-DD`, anything else is a
400 naming the format — a wrongly formatted date is a caller
error, not a day the clinic should silently misread. No
`?date=` means today in UTC; the caller who wants the clinic's
day passes the date explicitly, in Sydney terms. An empty day
is a valid sheet — an empty list and zero counts, not a 404 —
because "nobody booked today" is an answer, not an error.

Each row is one appointment that day, sorted by time, with the
booking id, patient name, practitioner, time (`time` is HH:MM
Sydney for the desk, `appointment_at` is the full ISO moment),
status, and `minutes_until` — the signed minutes from now to
the slot start, positive while the patient is still due,
negative once the slot has started (so -20 means 20 minutes
overdue). The whole clinic is on one sheet; the practitioner
rides along in each row, so the desk can read one
practitioner's column off the same view.

The status is the desk's question — is this patient still
expected? — answered from the stored attendance and the clock,
all in `shared/daysheet.py` with no Azure imports:

- **`booked`** — not attended, slot has not started yet.
- **`checked-in`** — `attended` is True. The `check_in_status`
  the CheckIn endpoint stored (early / on-time / late) rides
  along in the row, so the desk can see a late arrival that
  still arrived — a patient who arrived late is checked-in,
  not late, because they are no longer expected.
- **`late`** — not attended, slot started within the last 15
  minutes. The patient is late but the session is still
  running, and the check-in window closes when the slot ends,
  so they can still be checked in.
- **`no-show-risk`** — not attended, slot started more than 15
  minutes ago. At exactly 15 minutes the patient is still
  "late" — the boundary belongs to the patient, the same as
  the check-in window edges on day 1. This is a working label
  for the desk's follow-up list, not a clinic policy and not
  a record that the patient did not come: a patient who
  arrives 20 minutes late can still be checked in while the
  slot runs, and the label only says nobody has marked them
  attended yet.

Two kinds of booking never reach the sheet: cancelled ones —
the slot was given away, so the patient is not expected — and
unconfirmed ones with no `appointment_at`, which have no slot
to put on the sheet. The summary counts what the desk asks
first: total appointments, how many have checked in, how many
are still expected, and how many of those are late or at
no-show risk.

## Cancellation

`CancelCheckIn` is an HTTP trigger,
`POST /api/CancelCheckIn/{bookingId}` (function-level auth —
the caller passes the function key, the same as CheckIn). The
body is optional: a cancellation carries no payload beyond an
optional reason, so an empty body is a valid request, and the
booking id can also come from `booking_id` in the JSON body
when the route has no id.

```bash
curl -X POST "http://localhost:7071/api/CancelCheckIn/B-1?code=<function key>" \
  -H "Content-Type: application/json" \
  -d '{"reason": "patient unwell"}'
```

```bash
# No reason given — also valid.
curl -X POST "http://localhost:7071/api/CancelCheckIn/B-1?code=<function key>"
```

```json
{
  "id": "B-1",
  "booking_id": "B-1",
  "name": "Alex Chen",
  "phone": "+61412345678",
  "condition_id": "PH-001",
  "condition": "Lower back pain",
  "practitioner": "Emma Walsh",
  "session_type": "initial",
  "duration_min": 60,
  "price_aud": 120,
  "appointment_at": "2026-12-11T10:30:00+11:00",
  "appointment_date": "2026-12-11",
  "reminder_sent": true,
  "reminded_at": "2026-12-10T17:00:00+11:00",
  "attended": false,
  "checked_in_at": "",
  "status": "cancelled",
  "cancelled_at": "2026-12-11T08:00:00+11:00",
  "cancellation_reason": "patient unwell"
}
```

Three rules decide whether a booking can be cancelled, all in
`shared/cancel.py` with no Azure imports, so they are testable
without Cosmos DB:

1. **The booking must not already be checked in** (422). A
   patient who has arrived has had their session — cancelling
   would rewrite history, and the morning report would lose an
   attendance it already counted.
2. **The booking must have a confirmed appointment** (422). An
   unconfirmed booking is a request, not an appointment — there
   is no slot to free, and nothing to cancel. The clinic
   declines the request instead.
3. **Now must be before the slot starts** (422). Once the slot
   has started the patient is late or a no-show, not a
   cancellation — the clinic re-books them instead of
   pretending the appointment was cancelled in time. At exactly
   the slot start the session has begun, so that is too late:
   "before the slot starts" is read literally, and the error
   names the start time so the desk can say when the window
   closed.

A fourth rule is checked by the endpoint: **already cancelled
is a 200 with the stored document**, not an error. A retry after
a lost response changes nothing — the original cancellation
time and reason stand, and cancelling twice does not create a
second cancellation record.

The reason is validated separately (`shared/cancel.py`,
`parse_reason`) because it is a request problem, not a booking
problem: a reason that is not a string, or is longer than 500
characters, is a 400, while a booking that cannot be cancelled
is a 422. A blank reason is no reason, not an error — it is
stored as `null`, and the reason is trimmed, so
`"  unwell  "` is stored as `"unwell"`.

What the cancellation writes, and what it does not:

- It writes `status` `"cancelled"`, `cancelled_at` (the moment
  of cancellation, ISO 8601 with offset), and
  `cancellation_reason` (the trimmed reason, or `null`). The
  `status` value is the one the check-in rules and the day
  sheet already look for, so no code change was needed there —
  the slot is freed on the day sheet the moment the booking is
  cancelled, and a cancelled booking cannot be checked in.
- It keeps `appointment_at`, so the record shows *what* was
  cancelled. The waitlist on day 4 offers the freed slot on,
  and it needs to know which slot freed up.
- It sends no SMS to the patient: this case sends no SMS at
  all, and a cancellation text is a new sender, not a
  cancellation. The patient is told on the phone, at the time
  they ring.

Two follow-ups live in the reminders case (02), not this one,
and the plan's "a cancelled booking cannot be reminded about"
is not fully true until they land:

- `SendReminders` still texts a cancelled booking whose
  `reminder_sent` is false — `shared/reminders.py`
  `appointments_due` has no `status` filter. Cancel before the
  17:00 reminder run, or the patient gets a reminder for an
  appointment that no longer exists.
- `ConfirmBooking`'s double-booking check still sees the
  cancelled document's `appointment_at` —
  `shared/confirm.py` `is_double_booked` skips only unparseable
  records — so the freed slot cannot be re-booked for the same
  practitioner until that filter lands either.

Both are one-line filters in case 02 (`status` !=
`"cancelled"`), and both belong to that case: this case writes
the marker, the reminders case has to honour it. The day sheet
and the check-in endpoint in this case already do.


## The waitlist

Three endpoints, all HTTP triggers with function-level auth —
the caller passes the function key, the same as CheckIn.

**Join** — `POST /api/JoinWaitlist` with a JSON body:

```bash
curl -X POST "http://localhost:7071/api/JoinWaitlist?code=<function key>" \
  -H "Content-Type: application/json" \
  -d '{"name": "Sam Lee", "phone": "+61412345678", "practitioner": "Emma Walsh", "date": "2026-12-13", "session_type": "initial"}'
```

```json
{
  "id": "W-abcdef01",
  "kind": "waitlist",
  "name": "Sam Lee",
  "phone": "+61412345678",
  "practitioner": "Emma Walsh",
  "appointment_date": "2026-12-13",
  "session_type": "initial",
  "waitlisted_at": "2026-12-12T09:00:00+11:00",
  "status": "waiting",
  "offered_booking_id": null,
  "offered_at": null,
  "offer_expires_at": null,
  "claimed_at": null,
  "position": 1
}
```

The body is required — a join with no name, phone,
practitioner or date is not a join, so a missing or malformed
body is a 400. The phone must be an Australian mobile
(`+614xxxxxxxx`, the same rule as the clinic contact), the date
must be `YYYY-MM-DD` and not in the past, and the session type
is optional. Joining twice is a 200 with the stored entry and
its position, not a second place in line — a retry after a lost
response does not move the patient back. A new join is a 201
with the entry and its position: position 1 is the next patient
to be offered a slot.

**List** — `GET /api/Waitlist?practitioner=Emma+Walsh&date=2026-12-13`
(function-level auth, the same as JoinWaitlist). It reads; it
never writes. The practitioner is required (400 without it);
the date defaults to today, the same rule as the day sheet. An
empty line is a valid list — an empty list and zero counts, not
a 404 — because "nobody is waiting" is an answer, not an error.

```json
{
  "practitioner": "Emma Walsh",
  "date": "2026-12-13",
  "entries": [
    {
      "waitlist_id": "W-abcdef01",
      "position": 1,
      "name": "Sam Lee",
      "phone": "+61412345678",
      "session_type": "initial",
      "waitlisted_at": "2026-12-12T09:00:00+11:00",
      "status": "offered",
      "offered_booking_id": "B-1",
      "offer_expires_at": "2026-12-12T11:00:00+11:00"
    }
  ],
  "summary": {"total": 1, "waiting": 0, "offered": 1, "expired": 0}
}
```

**Claim** — `POST /api/ClaimWaitlist/{waitlistId}` (the id can
also come from `waitlist_id` in the JSON body, and the body is
optional — a claim carries no payload). The entry must hold a
live offer, the offer must not have expired, and the freed
booking must still exist and still be cancelled — otherwise a
422 naming the reason. The claim writes the entry `"claimed"`
with `claimed_at` and re-books the freed booking to the
waitlisted patient: their name and phone, attendance reset, and
the cancellation fields removed. The slot's own details stay —
the session type, duration and price are the slot's, not the
patient's: the patient takes the slot that freed up, as it is.
Claiming twice is a 200 with the stored entry and the booking,
not a second booking.

```bash
curl -X POST "http://localhost:7071/api/ClaimWaitlist/W-abcdef01?code=<function key>"
```

The offer itself is made by the cancellation, not by a fourth
endpoint: when `CancelCheckIn` marks a booking cancelled, it
offers the freed slot to the first patient in line for the same
practitioner on the same day — the entry becomes `"offered"`
with the booking id and an expiry two hours from the offer, and
the offer is logged. The offer is a clinic policy, stated in
`shared/waitlist.py` (`OFFER_WINDOW_MIN = 120`) so it can be
argued with: two hours is long enough for the desk to ring the
patient and for the patient to ring back, and short enough that
a slot freed in the morning is not still held at lunchtime while
the next patient in line waits.

Three things the waitlist does not do, stated plainly:

- **It does not text the patient.** The offer is logged, not
  texted — this case sends no SMS at all, and an offer text is
  a new sender, not a waitlist. The desk rings the patient.
- **It does not check the session length fits the freed slot.**
  A patient waiting for a 60-minute initial cannot use a
  30-minute follow-up slot, and the desk checks that when they
  ring. The entry records the session type so the desk can see
  it. The queue is first-come, first-served for the practitioner
  and day — the README's plan, not a matching engine.
- **Nothing sweeps expired offers.** An offer past its expiry
  reads `"expired"` on the list and is refused at claim time,
  derived from the stored `offer_expires_at` and the clock —
  there is no timer in this case, and a background job rewriting
  entries would be a second writer racing the desk. The next
  cancellation offers the slot to the next patient in line.

The waitlist lives in the same `bookings` container as the rest
of this case, as a document with `kind` `"waitlist"` — it has no
`appointment_at`, so the day sheet already leaves it off, and
the check-in and cancellation rules never see it. The offer step
in `CancelCheckIn` runs after the cancellation is already
written, and it is best-effort: if it fails, the cancellation
stands and the failure is logged, not returned as an error on a
cancellation that already happened — the desk can see the freed
slot on the day sheet and offer it by hand.


## Startup config validation

Every function in this case reads its settings from the
environment, but a missing setting only surfaces when the code
first uses it — a missing `COSMOS_KEY` would fail the first
check-in of the day, in front of a patient standing at the
desk. The trigger calls `shared/config.py`'s `validate_config()`
at the start of `main`, before any I/O, and it checks *every*
setting and raises one `ValueError` listing *all* the problems
at once. For the HTTP trigger a bad configuration returns a 500
with the list. This case sends no SMS, so there is no
`REMINDER_SENDER` / ACS pair to check — the reminders case has
those, this one does not. Pure Python, no Azure imports — the
tests pass it a dict.


## Local run

Prerequisites: an Azure account, Azure Functions Core Tools
(`func`), Python 3.12, and a Cosmos DB account (or the Cosmos DB
emulator) with a database `physio` and a container `bookings`
partitioned by `/phone` — the same database the reminders case
uses, because this case writes onto the same documents.

```bash
cd "03 - Functions-ClinicCheckIn"
cp local.settings.json.example local.settings.json
# Fill in COSMOS_ENDPOINT and COSMOS_KEY in local.settings.json
# (from the portal — never commit the real values).

python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest tests/ -q   # 173 tests, no Azure needed
python scripts/smoke_check.py  # config + offline dry run, never touches Azure
func start
```

To check a patient in locally, confirm a booking first (the
reminders case, `ConfirmBooking`, or seed a confirmed document
directly), then call the endpoint with the function key the
host prints on start:

```bash
curl -X POST "http://localhost:7071/api/CheckIn/B-1?code=<function key>"
```

To read the day sheet locally, call the second endpoint with
the same key:

```bash
curl "http://localhost:7071/api/DaySheet?date=2026-12-10&code=<function key>"
```

To cancel a booking locally, call the third endpoint — before
the slot starts, with an optional reason:

```bash
curl -X POST "http://localhost:7071/api/CancelCheckIn/B-1?code=<function key>" \
  -H "Content-Type: application/json" \
  -d '{"reason": "patient unwell"}'
```

To join the waitlist locally, call the fourth endpoint — the
cancellation above offers the freed slot to the first patient
in line, and the claim endpoint re-books it to them:

```bash
curl -X POST "http://localhost:7071/api/JoinWaitlist?code=<function key>" \
  -H "Content-Type: application/json" \
  -d '{"name": "Sam Lee", "phone": "+61412345678", "practitioner": "Emma Walsh", "date": "2026-12-13"}'
curl "http://localhost:7071/api/Waitlist?practitioner=Emma+Walsh&date=2026-12-13&code=<function key>"
curl -X POST "http://localhost:7071/api/ClaimWaitlist/W-abcdef01?code=<function key>"
```

> The local `func start` run has **not** been verified yet —
> the tests below were run locally, but no function host was
> started in this environment, and no real Azure deploy was
> run. The first end-to-end run (confirm a booking, then check
> it in and read the document back with `attended: true`) is
> the thing to confirm before calling the deployment proven — see
> [DEPLOY.md](DEPLOY.md) Step 5.


## Cost and cleanup

Worked in full in [DEPLOY.md](DEPLOY.md): at the reminders
case's clinic volume (30 appointments a day, 6 days a week,
~780 a month) this case is ~1,150 executions and ~30,000
Cosmos DB request units a month — inside the Consumption
free grants (1,000,000 executions, 400,000 GB-seconds) and
about a cent of serverless Cosmos DB on the container case
02 already pays for. No SMS, so unlike the reminders case
there is no per-message bill at all: about **$0.01/month**,
on clearly labelled assumptions, not quotes.

Cleanup deletes only this case's Function App and storage
account — the resource group and Cosmos DB are shared with
the reminders case, and deleting the group would take the
reminders and the bookings with it. Commands in
[DEPLOY.md](DEPLOY.md). Never commit `local.settings.json` —
the Cosmos DB key lives there. Use the `.example` file as
the template.


## Tests

```bash
python -m pytest tests/ -q
```

173 tests, all local, no Azure needed: the window (opens 30
minutes before, closes at the end, no window without a
confirmed appointment or a usable duration), the status (early
/ on-time / late, with the 15-minute grace boundary), the
check-in rules (on-time, early and late all mark attended; the
window edges belong to the patient; the stored duration decides
the end, not the request), the rejections (unconfirmed,
cancelled, too early naming the opening time, too late naming
the end time, naive `now`, bad duration), the endpoint wiring
with faked Cosmos DB (happy path writes the attendance, empty
body works, booking id from the body, already checked in
returns the stored document with no rewrite, 404 / 400 / 422
for each case, missing Cosmos setting is a 500), the day sheet
(date parsing strict YYYY-MM-DD with impossible dates
rejected, default today in UTC, rows sorted by time, only the
requested day, cancelled and unconfirmed left off, status
derivation with the 15-minute no-show-risk boundary,
minutes-until positive before and negative after, summary
counts, empty day returns an empty list with zero counts, and
the endpoint wiring with faked Cosmos DB — happy path, default
date, bad date is a 400, empty day, checked-in and late rows
from the store, query filtered by appointment_date, missing
Cosmos setting is a 500), the cancellation (reason parsing —
trimmed, blank is no reason, non-string and over 500
characters rejected; the rules — writes status, time and
reason, no reason stores null, one minute before the slot is
allowed, already cancelled and already checked in rejected,
unconfirmed and unparseable rejected, at the slot start and
after it is too late naming the start time, naive `now`; and
the endpoint wiring with faked Cosmos DB — happy path writes
the cancellation and keeps the appointment, empty body works,
reason from the body is stored trimmed, booking id from the
body, already cancelled returns the stored document with no
rewrite, 404 / 400 / 422 for each case, missing Cosmos setting
is a 500), the waitlist (join validation — trimmed name,
Australian mobile, practitioner, YYYY-MM-DD date not in the
past, optional session type, naive `now`; the queue — ordered
by join time then id, filters other practitioners and days,
offered entries stay in line, claimed entries and bookings do
not; the offer — a two-hour window, expiry derived not
written, at exactly the expiry the offer still stands,
first-waiting selection skipping offered and claimed entries;
the claim — re-books the freed slot to the waitlisted patient
and keeps the slot's own details, never offered, expired
naming the expiry time, already claimed, missing or re-booked
booking; and the list view — rows in line order with
positions, summary counts, expired offers shown as expired,
claimed entries left off; and the endpoint wiring with faked
Cosmos DB — join creates at position 1, a second patient is
position 2, joining twice returns the stored entry with no
new write, 400 / 500 for each case; list happy path, empty
day, bad date, expired offer, missing setting; claim happy
path writes both documents, claiming twice returns the stored
entry with no rewrite, 404 / 400 / 422 for each case; and the
offer on cancellation — a freed slot is offered to the first
in line, nobody waiting writes only the cancellation, another
practitioner's line and another day's line are not offered),
the config validation (valid passes, empty lists
every missing setting, blank counts as missing, placeholder
rejected, endpoint must be https, time zone must be a real
IANA zone, bad clinic contact rejected), and the pre-deploy
smoke check (settings file fills missing names but the
environment wins, a missing file loads nothing, the offline
dry run checks a patient in and claims a freed slot, and
`main` passes with a valid config and fails — naming the
config, not the rules — without one).


## Build plan — day 5 of 5 (2026-12-13), case finished

- **Commit 1 (2026-12-09):** scaffold + README + check-in
  rules + HTTP trigger. The endpoint marks a confirmed
  appointment attended with the check-in time and an
  early / on-time / late status; the window is 30 minutes
  before the slot until the slot ends. Startup config
  validation from day 1 — a missing Cosmos setting fails
  loudly before the booking is read, not in front of a
  patient at the desk.
- **Commit 2 (2026-12-10):** the day sheet — an HTTP endpoint
  that lists that day's appointments for the whole clinic with
  their check-in status, sorted by time, so the front desk
  sees who is due, who arrived, and who is late, in one view.
  Status is booked / checked-in / late / no-show-risk, the
  no-show-risk line is 15 minutes after the slot starts, and
  an empty day is a valid sheet with zero counts.
- **Commit 3 (2026-12-11):** cancellation — an endpoint that
  cancels a confirmed appointment (before the slot starts),
  frees the slot, and records the reason; a cancelled booking
  cannot be checked in or reminded about. The reason is
  optional, trimmed, and capped at 500 characters; cancelling
  twice returns the stored document. The slot is freed on the
  day sheet immediately; the reminders case still needs its
  two one-line `status` filters before the freed slot can be
  re-booked and before a cancelled booking stops being texted
  (see Cancellation).
- **Commit 4 (2026-12-12):** the waitlist — join a waitlist
  for a practitioner and day, list the line with positions, and
  when a cancellation frees a slot the first waitlisted patient
  is offered it (logged, not texted — the offer is a new sender,
  not a waitlist). The offer lasts two hours; claiming it
  re-books the freed slot to the patient. Joining twice returns
  the stored entry, claiming twice returns the stored claim.
  The offer does not check the session length fits the freed
  slot — the desk checks that when they ring.
- **Commit 5 (2026-12-13):** deployment + cost — the deploy
  guide in [DEPLOY.md](DEPLOY.md) (same resource group and
  Cosmos DB as the reminders case, but a second Function App
  so the desk's key cannot run the reminder timer and a bad
  publish cannot take the reminders down), worked cost from
  the case's own numbers (~$0.01/month, no SMS bill), and a
  pre-deploy smoke check in `scripts/smoke_check.py` (config
  validation + an offline dry run — confirmed booking →
  check-in → day sheet, then cancel → waitlist offer →
  claim — never touching Azure). Case finished.


## Case status

**Finished — day 5 of 5 (2026-12-13).** What lands today:
the deployment guide ([DEPLOY.md](DEPLOY.md)) and the
pre-deploy smoke check (`scripts/smoke_check.py`), 173 local
tests (6 new). The case as a whole: six HTTP triggers on the
reminders case's own Cosmos DB documents — check-in with its
30-minute window and early / on-time / late status, the day
sheet, cancellation that frees the slot, and a waitlist that
is offered the freed slot and can claim it — with startup
config validation from day 1 and no SMS anywhere. Worked
cost is about a cent a month at clinic volume, because there
is no per-message bill.

What it does not do — the honest limits, unchanged by
finishing: no real Azure deploy was run from this
environment and the local `func start` run is still
unverified, so the first end-to-end run (confirm a booking,
check it in, read the document back with `attended: true`)
is still the proof — DEPLOY.md Step 5 is that checklist. Two
follow-ups still live in the reminders case (02): its timer
still texts a cancelled booking, and its double-booking
check still sees a cancelled slot — both need a one-line
`status` filter there before cancellation is fully honoured
outside this case. The waitlist offer is logged, not texted,
nothing sweeps expired offers, and the offer does not check
the session length fits the freed slot — the desk checks
that when they ring.
