# 02 - Functions booking reminders

> Daily build, started 2026-12-04. The third Azure case, after the
> finished AsyncUserRegisterApi mirror (00) and the finished
> BlobTrigger thumbnail pipeline (01). Same stack, new trigger
> type: this case never uses an HTTP endpoint at all — the clock
> is the event.

## What this is

A Sydney physio clinic (the same clinic as the AI Apps Physio
Clinic Assistant case) takes bookings by phone and online. A
booking on its own does not stop no-shows — a patient who booked
on Monday forgets by Saturday. This case texts every patient the
evening before their appointment: who they are seeing, when, for
how long, and what it costs, so they can check it against what
they booked — and call the clinic if it is wrong.

One timer run a day, at 17:00 Sydney time → every appointment
tomorrow gets one reminder text, and no appointment gets two.

## Architecture

```text
Clinic confirms a time (commit 2: the ConfirmBooking endpoint)
  │  booking stored in Cosmos DB, appointment_at set
  ▼
Azure Functions (timer trigger, daily 17:00 Sydney time)
  │  1. Query Cosmos DB: appointment_date = tomorrow,
  │     reminder_sent = false
  │  2. Build the reminder text from the booking
  │     (name, condition, practitioner, day, time, length, price)
  │  3. Send it (logged by default — real SMS via Communication
  │     Services when REMINDER_SENDER=acs, commit 3)
  │  4. Mark reminder_sent on the document
  ▼
Patient's phone
  └─► "Hi Alex, a reminder from the physio clinic: your Lower
      back pain appointment with Emma Walsh is tomorrow,
      Saturday 5 December at 10:30am (60 min, $120)."
```

## Why a timer trigger, and why not an HTTP endpoint

The finished cases used HTTP triggers (a client waiting for an
answer) and a blob trigger (a file landing). Here nobody calls
anything: the reminder is due because a day passed, not because
a request arrived. A timer trigger fits that shape — the
platform wakes the function once a day, and the function asks
the database who is due. An HTTP endpoint in the middle would
need something else to call it on a schedule, which is a timer
with extra steps.

## The booking this case reminds about

The AI Apps case (`04 - RAG/03 - Physio Clinic Assistant`) takes
the booking *request* — name, an Australian mobile, a condition
id (PH-001 to PH-006) and a session type — and records it. It
does not set a slot: a request is not an appointment yet, so
there is nothing to remind about. This case stores the
*confirmed* appointment, once the clinic assigns a time. The
two stores are separate for now; the link is the booking id and
the phone + condition, and commit 2 adds the endpoint that
confirms a booking into this store.

A confirmed appointment document in Cosmos DB:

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
  "appointment_at": "2026-12-05T10:30:00+11:00",
  "appointment_date": "2026-12-05",
  "reminder_sent": false,
  "reminded_at": ""
}
```

Two fields deserve a note:

- **`appointment_date`** is stored alongside `appointment_at`
  (the Sydney date of the appointment, `YYYY-MM-DD`), so the
  timer query is a plain equality filter — `appointment_date =
  tomorrow` — instead of a range scan over datetimes.
- **`appointment_at` must carry an offset.** A time with no
  timezone is rejected, not assumed to be Sydney time: a
  reminder about the wrong day is worse than no reminder, and
  the one time this bites is a midnight appointment, where the
  UTC date and the Sydney date differ.

## Project structure

```text
02 - Functions-BookingReminders/
├── README.md                    # this file
├── host.json                    # Functions v4 host config + extension bundle
├── requirements.txt             # runtime deps, pinned (see below)
├── requirements-dev.txt         # pytest, for the tests only
├── local.settings.json.example  # copy to local.settings.json, never commit secrets
├── .gitignore
├── shared/
│   ├── __init__.py
│   ├── reminders.py             # pure reminder rules (no Azure imports)
│   ├── confirm.py               # pure confirm rules (commit 2, no Azure imports)
│   └── sender.py                # swappable sender (log stub + real ACS SMS)
├── SendReminders/               # timer trigger, daily 17:00
│   ├── __init__.py
│   └── function.json
├── ConfirmBooking/              # HTTP trigger (commit 2)
│   ├── __init__.py
│   └── function.json
└── tests/
    ├── conftest.py
    ├── test_reminders.py        # due rule, message text, parsing
    ├── test_reminder_function.py  # trigger wiring, with faked Cosmos DB
    ├── test_confirm.py          # confirm rules, no Azure needed
    └── test_confirm_function.py  # endpoint wiring, with faked Cosmos DB
```

## Stack — same as the finished cases

| Choice | What | Why |
|---|---|---|
| Runtime | Python 3.12, Functions v4, v1 programming model (`function.json` + `__init__.py`) | Same as the finished cases — one runtime to learn, one deployment shape |
| Database | Cosmos DB (NoSQL API), container `bookings`, partition key `/phone` | The reminder is sent per patient; a patient lookup is by phone |
| azure-functions | 1.26.0, **not** 2.x | 2.x needs Python 3.13+; on 3.12 the 1.x line is the latest that applies |
| azure-cosmos | 4.17.1 | The Cosmos DB SDK; the finished register case used it unpinned, this case pins it |
| azure-communication-sms | 1.1.0 | The real SMS sender (commit 3); verified on PyPI 6 Dec 2026 |
| Tests | pytest 9.2.0 | Same as the thumbnail pipeline case |

Versions verified on PyPI 4 Dec 2026 and pinned exactly — a rebuild
next month should not silently change the runtime.

## The same pattern on AWS and GCP

| Piece | Azure (this case) | AWS | GCP |
|---|---|---|---|
| The clock | Timer trigger, NCRONTAB `0 0 17 * * *` | EventBridge Scheduler → Lambda | Cloud Scheduler → Cloud Functions (2nd gen) |
| The store | Cosmos DB (NoSQL API), `/phone` | DynamoDB, partition key `phone` | Firestore, document id = booking id |
| The text | Communication Services SMS (commit 3) | SNS SMS | No native SMS — Twilio / Vonage from the function |
| The bill | Consumption plan, pay per execution | Lambda pay per use | Cloud Functions pay per use |
| The logs | Application Insights | CloudWatch | Cloud Logging |

The rule is the same on all three: the schedule wakes the
function, the function asks the database who is due, the flag
stops the second text. Only the service names change — which is
why the reminder rule lives in `shared/reminders.py` with no
Azure imports at all.

## The function

`SendReminders` is a timer trigger, schedule `0 0 17 * * *`
(17:00 daily, six-field NCRONTAB: second, minute, hour, day,
month, day of week).

- **The time is Sydney time, on purpose.** A Functions timer
  runs on UTC unless the app setting `WEBSITE_TIME_ZONE` is
  set — 17:00 UTC would text patients at 4am Sydney time in
  summer. `local.settings.json.example` sets
  `WEBSITE_TIME_ZONE` to `Australia/Sydney`; the same setting
  goes in the app settings on deploy. If the setting is ever
  missing, the reminders go out at the wrong hour, not the
  wrong day — the date is computed from the Sydney clock in
  code, so the window is still tomorrow's appointments.
- **The reminder window is tomorrow, not "the next 24 hours".**
  The run at 17:00 reminds about appointments dated tomorrow
  (Sydney date), from 00:00 to 23:59. A "next 24 hours" window
  would split tomorrow in two and miss the early appointments
  on the day after — a date window has no edge at midnight.
- **The message is the booking, repeated back.** Name,
  condition, practitioner, day, time, duration and price all
  come from the stored booking, so the patient can check them.
  The contact line is only added when `CLINIC_CONTACT` is set
  — no phone number is invented here. A wrong number in a
  reminder sends patients to a stranger.
- **Idempotency, by flag:** the timer fires once a day, but the
  platform can fire a timer twice (a late run, a retry after a
  crash). The document carries `reminder_sent`, the same shape
  as the finished case's `welcome_sent` flag: the function sets
  it after a successful send, and a re-run finds it set and
  sends nothing. The fifth idempotency shape in this repo, after
  the Cosmos id, the status check, the `welcome_sent` flag, and
  the thumbnail overwrite.
- **Poison handling — same rule as the finished cases:** a
  document that is not a usable appointment (no id, no phone,
  no parseable time) is a permanent failure, so it is logged
  and skipped, not retried. A Cosmos DB or sender failure is
  transient, so it propagates, the runtime retries it, and the
  run is a failure the operator can see — a silent partial run
  would leave patients un-reminded with nothing in the log.

## The sender — log vs real SMS (commit 3)

`shared/sender.py` is the one place the reminder leaves the
machine. The timer calls `send_reminder(phone, message)` and
never imports an SMS provider; which sender runs is decided by
the `REMINDER_SENDER` setting.

| Sender | What happens | When to use it |
|---|---|---|
| `log` (default) | The reminder is written to the log, nothing is sent | Local runs, tests, and any environment with no SMS provider |
| `acs` | A real SMS goes out via Azure Communication Services | The deployed function, and local runs once an ACS resource exists |

With `acs`, the client is built lazily from the app settings —
`ACS_CONNECTION_STRING` (from the portal) and
`ACS_SENDER_PHONE` (the ACS-provisioned number the text comes
from). The SDK import lives inside the function, so importing
`shared.sender` never needs azure-communication-sms installed;
only the `acs` path does.

Two rules, both deliberate:

- **Missing settings fail loudly, never fall back to logging.**
  With `REMINDER_SENDER=acs` and either `ACS_CONNECTION_STRING`
  or `ACS_SENDER_PHONE` unset, `send_reminder` raises a
  `ValueError`. A reminder the clinic thinks was sent but was
  only logged is worse than an error — the patient never gets
  the text and nobody knows.
- **A failure inside the SMS client propagates.** The timer
  treats it as transient, the runtime retries, and the run is a
  failure the operator can see. The `reminder_sent` flag is only
  set after a successful send, so a retry does not double-text.

> No real SMS has been sent from this case yet — there is no
> ACS resource or connection string in this environment, so the
> `acs` path is tested with a fake client only (see Tests). The
> first real text, to the clinic's own number, is the thing to
> confirm before calling the case done.

## The confirm endpoint (commit 2)

`ConfirmBooking` is an HTTP trigger, `POST /api/ConfirmBooking/{bookingId}`
(function-level auth — the caller passes the function key). The
clinic calls it once a time is agreed with the patient; until then
the booking has no slot and nothing to remind about.

```bash
curl -X POST "http://localhost:7071/api/ConfirmBooking/B-1?code=<function key>" \
  -H "Content-Type: application/json" \
  -d '{"appointment_at": "2026-12-08T10:30:00+11:00"}'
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
  "appointment_at": "2026-12-08T10:30:00+11:00",
  "appointment_date": "2026-12-08",
  "reminder_sent": false,
  "reminded_at": ""
}
```

The booking id can also come from `booking_id` in the JSON body
when the route has no id, and `practitioner` in the body overrides
the practitioner's name on the stored booking (the clinic reassigns
a slot to another practitioner). Duration and price always come
from the stored booking, never from the request — a caller cannot
re-price an appointment by confirming it.

Three rules decide whether a time can be confirmed, all in
`shared/confirm.py` with no Azure imports, so they are testable
without Cosmos DB:

1. **The time must carry a timezone offset.** A naive value is
   rejected (400), not assumed to be Sydney time — the same rule
   as the reminder parsing. A 10:30 given in UTC is 21:30 in
   Sydney, and the clinic is closed.
2. **The appointment must be in the future** (422 when it is in
   the past).
3. **The appointment must fit inside clinic hours, 08:00–18:00
   Sydney time** (422). The start must be at or after 08:00 and
   the end (start + duration) at or before 18:00 — a 60-minute
   appointment at 17:30 ends at 18:30, so it does not fit, even
   though it starts inside hours. Hours are judged in Sydney
   time, not in the offset the caller happened to use.

A fourth rule is checked by the endpoint: **no double-booking
the practitioner** (422). Two appointments clash when their
half-open windows [start, start+duration) intersect — an
appointment starting exactly when the previous one ends is
fine, so back-to-back bookings are allowed. Appointments for
another practitioner never clash.

The status codes follow one taxonomy: 400 = the request itself
is malformed (bad JSON, missing booking id or time, a time with
no offset); 404 = no booking with that id; 409 = the booking is
already confirmed for a *different* time (re-book instead of
confirming again — silently moving an appointment would text
the patient about a time they never agreed to); 422 = the
request parses but the booking cannot be confirmed (past,
outside clinic hours, double-booked, or a stored booking with
no usable duration or price). Confirming the *same* time twice
is a 200 with the stored document — a retry after a lost
response changes nothing and does not error.

## Local run

Prerequisites: an Azure account, Azure Functions Core Tools
(`func`), Python 3.12, and a Cosmos DB account (or the Cosmos DB
emulator) with a database `physio` and a container `bookings`
partitioned by `/phone`.

```bash
cd "02 - Functions-BookingReminders"
cp local.settings.json.example local.settings.json
# Fill in COSMOS_ENDPOINT and COSMOS_KEY in local.settings.json
# (from the portal — never commit the real values), and set
# CLINIC_CONTACT to the clinic's number if reminders should
# carry it. To send real SMS locally, also set
# REMINDER_SENDER=acs plus ACS_CONNECTION_STRING and
# ACS_SENDER_PHONE (from the Communication Services resource in
# the portal — never commit the real values). With
# REMINDER_SENDER left at "log", reminders are only logged and
# no SMS provider is needed.

python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest tests/ -q   # 58 tests, no Azure needed
func start
```

The timer fires at 17:00; to run it on demand locally, use the
admin endpoint (`POST http://localhost:7071/admin/functions/SendReminders`
with the master key from `local.settings.json` — the Functions
host prints it on start).

> The local `func start` run has **not** been verified yet — the
> tests above were run locally (58/58 passed), but no function
> host was started in this environment, and no real SMS has been
> sent (no ACS resource / connection string here). The first
> end-to-end run (confirm a booking, then a seeded booking for
> tomorrow → one real reminder text) is the thing to confirm
> before calling the case done.

## Cost and cleanup

- Consumption plan: you pay per execution, not per server. One
  timer run a day is one execution; at clinic volume (tens of
  bookings a day) the whole case is inside the free grant, ~$0.
- Cosmos DB: serverless or the free tier fits a clinic's
  booking volume — a few dozen reads and writes a day. Confirm
  the numbers for the deployment region in the Azure pricing
  calculator before promising them to anyone.
- Delete the resource group when done:
  `az group delete --name <rg> --yes`
- Never commit `local.settings.json` — the Cosmos DB key lives
  there. Use the `.example` file as the template.

## Tests

```bash
python -m pytest tests/ -q
```

58 tests, all local, no Azure needed: parsing (Sydney date vs
UTC date at midnight, naive datetimes rejected, missing fields),
the phone rule (+61 mobiles only), the due rule (tomorrow only,
already-reminded / bad-phone / bad-document skipped), the message
text (every booking fact present, contact line only when set),
the Cosmos round trip, and the trigger wiring with faked Cosmos
DB (one due booking sent and marked, already-reminded / bad-phone
/ unparseable skipped, the query asks for tomorrow's unsent
bookings, an unknown sender name raises). Commit 2 adds 31: the
confirm rules (happy path, Sydney date from a UTC offset, naive /
garbage / past rejected, before-opening and ending-after-close
rejected, opening and closing times exactly allowed, hours judged
in Sydney time, duration and price from the booking) and the
overlap rule (clash, back-to-back allowed, different
practitioner, unparseable stored appointments skipped), plus the
endpoint wiring with faked Cosmos DB (happy path, booking id
from the body, practitioner override, already-confirmed same
time 200 with no write, different time 409, missing booking
404, bad body / missing time / naive time 400, outside hours /
past / double-booked 422, back-to-back 200). Commit 3 adds 6:
the sender (default is log, unknown sender raises, the ACS
sender with a fake client sends to the right phone with the
right message from the configured number, missing
ACS_CONNECTION_STRING or ACS_SENDER_PHONE raises instead of
falling back to logging, a client failure propagates).

## Build plan — case 3 of 5 (2026-12-06)

- **Commit 1 (2026-12-04):** scaffold + README + reminder rules +
  timer function. The sender logs the reminder; no SMS leaves
  the machine yet.
- **Commit 2 (today):** the confirm endpoint — an HTTP trigger
  that sets `appointment_at` on a booking once the clinic
  confirms the time (clinic hours 08:00–18:00 Sydney time, no
  double-booking the practitioner, idempotent on the same time,
  409 on a different time). The rules live in
  `shared/confirm.py` with no Azure imports.
- **Commit 3 (2026-12-06):** the real SMS sender — Azure
  Communication Services, behind the `REMINDER_SENDER` switch
  (`log` stays the default for local runs), with the log sender
  kept. Missing ACS settings fail loudly instead of silently
  logging, and a client failure propagates so the timer retries.
  No real SMS has been sent in this environment yet — no ACS
  resource exists here, so the sender is tested with a fake
  client only.
- **Commit 4:** the no-show report — bookings with no reminder
  (bad phone, unparseable time) listed for the clinic, the same
  idea as the thumbnail pipeline's poison-blob report.
- **Commit 5:** deployment + cost at real volume.

## Case status

Commit 3 of 5. What the case delivers today: a booking can be
confirmed into a slot — the time is validated (offset, future,
clinic hours), the practitioner cannot be double-booked, and
confirming the same time twice is a safe retry — and the timer
picks the confirmed appointment up on its next run and now
sends it as a real SMS when `REMINDER_SENDER=acs` (logged by
default, so local runs still need no SMS provider). What it
does not do yet: send a real text in this environment — no ACS
resource or connection string exists here, so the `acs` path
has only been tested against a fake client; the first real
text, to the clinic's own number, is still to be confirmed.
