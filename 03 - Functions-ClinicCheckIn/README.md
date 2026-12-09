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
booking.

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

## Project structure

```text
03 - Functions-ClinicCheckIn/
├── README.md                    # this file
├── host.json                    # Functions v4 host config + extension bundle
├── requirements.txt             # runtime deps, pinned (see below)
├── requirements-dev.txt         # pytest, for the tests only
├── local.settings.json.example  # copy to local.settings.json, never commit secrets
├── .gitignore
├── shared/
│   ├── __init__.py
│   ├── checkin.py               # pure check-in rules (no Azure imports)
│   ├── daysheet.py              # pure day-sheet rules (no Azure imports)
│   └── config.py                # startup config validation (no Azure imports)
├── CheckIn/                     # HTTP trigger
│   ├── __init__.py
│   └── function.json
├── DaySheet/                    # HTTP trigger
│   ├── __init__.py
│   └── function.json
└── tests/
    ├── conftest.py
    ├── test_checkin.py          # window, status, rejections
    ├── test_checkin_function.py # endpoint wiring, with faked Cosmos DB
    ├── test_daysheet.py         # date parsing, ordering, status, summary
    ├── test_daysheet_function.py # endpoint wiring, with faked Cosmos DB
    └── test_config.py           # startup validation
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
python -m pytest tests/ -q   # 62 tests, no Azure needed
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

> The local `func start` run has **not** been verified yet —
> the tests below were run locally, but no function host was
> started in this environment, and no real Azure deploy was
> run. The first end-to-end run (confirm a booking, then check
> it in and read the document back with `attended: true`) is
> the thing to confirm before calling the case done.

## Cost and cleanup

- Consumption plan: you pay per execution, not per server.
  One check-in is one HTTP execution plus one Cosmos read and
  one write, inside the Consumption free grants and the
  serverless Cosmos free tier at clinic volume — ~$0, the same
  as the reminders case's own numbers. The worked cost lands
  with the deployment guide on day 5.
- Delete the resource group when done:
  `az group delete --name <rg> --yes`
- Never commit `local.settings.json` — the Cosmos DB key lives
  there. Use the `.example` file as the template.

## Tests

```bash
python -m pytest tests/ -q
```

62 tests, all local, no Azure needed: the window (opens 30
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
Cosmos setting is a 500), and the config
validation (valid passes, empty lists every missing setting,
blank counts as missing, placeholder rejected, endpoint must
be https, time zone must be a real IANA zone, bad clinic
contact rejected).

## Build plan — day 2 of 5 (2026-12-10)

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
  cannot be checked in or reminded about.
- **Commit 4 (2026-12-12):** the waitlist — join a waitlist
  for a practitioner and day, and when a cancellation frees
  a slot the first waitlisted patient is offered it (logged,
  not texted — the offer is a new sender, not a waitlist).
- **Commit 5 (2026-12-13):** deployment + cost — the deploy
  guide for this function app (same resource group and Cosmos
  DB as the reminders case, one app or two), worked cost from
  the case's own numbers, and a pre-deploy smoke check
  (config + offline confirm → check-in → day sheet dry run,
  never touching Azure).

## Case status

**Day 2 of 5 (2026-12-10).** What lands today: the day sheet
— the `DaySheet` HTTP trigger and the pure rules in
`shared/daysheet.py`, 62 local tests. What it does not do yet
— the honest limits: no cancellation (commit 3), no waitlist
(commit 4), no deployment guide or worked cost (commit 5), no
real Azure deploy was run from this environment, and the local
`func start` run is still unverified. The first end-to-end run
— confirm a booking, check it in, read the document back with
`attended: true` — is still the proof.
