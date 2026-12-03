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
Clinic confirms a time (commit 2 adds the endpoint)
  │  booking stored in Cosmos DB, appointment_at set
  ▼
Azure Functions (timer trigger, daily 17:00 Sydney time)
  │  1. Query Cosmos DB: appointment_date = tomorrow,
  │     reminder_sent = false
  │  2. Build the reminder text from the booking
  │     (name, condition, practitioner, day, time, length, price)
  │  3. Send it (logged for now — real SMS in commit 3)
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
│   └── sender.py                # swappable sender (log stub for now)
├── SendReminders/               # timer trigger, daily 17:00
│   ├── __init__.py
│   └── function.json
└── tests/
    ├── conftest.py
    ├── test_reminders.py        # due rule, message text, parsing
    └── test_reminder_function.py  # trigger wiring, with faked Cosmos DB
```

## Stack — same as the finished cases

| Choice | What | Why |
|---|---|---|
| Runtime | Python 3.12, Functions v4, v1 programming model (`function.json` + `__init__.py`) | Same as the finished cases — one runtime to learn, one deployment shape |
| Database | Cosmos DB (NoSQL API), container `bookings`, partition key `/phone` | The reminder is sent per patient; a patient lookup is by phone |
| azure-functions | 1.26.0, **not** 2.x | 2.x needs Python 3.13+; on 3.12 the 1.x line is the latest that applies |
| azure-cosmos | 4.17.1 | The Cosmos DB SDK; the finished register case used it unpinned, this case pins it |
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
# carry it.

python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest tests/ -q   # 21 tests, no Azure needed
func start
```

The timer fires at 17:00; to run it on demand locally, use the
admin endpoint (`POST http://localhost:7071/admin/functions/SendReminders`
with the master key from `local.settings.json` — the Functions
host prints it on start).

> The local `func start` run has **not** been verified yet — the
> tests above were run locally (21/21 passed), but no function
> host was started in this environment. The first end-to-end
> run (a seeded booking for tomorrow → one reminder logged) is
> the thing to confirm before calling the case done.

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

21 tests, all local, no Azure needed: parsing (Sydney date vs
UTC date at midnight, naive datetimes rejected, missing fields),
the phone rule (+61 mobiles only), the due rule (tomorrow only,
already-reminded / bad-phone / bad-document skipped), the message
text (every booking fact present, contact line only when set),
the Cosmos round trip, and the trigger wiring with faked Cosmos
DB (one due booking sent and marked, already-reminded / bad-phone
/ unparseable skipped, the query asks for tomorrow's unsent
bookings, an unknown sender name raises).

## Build plan — case 1 of 5 (2026-12-04)

- **Commit 1 (today):** scaffold + README + reminder rules +
  timer function (this commit). The sender logs the reminder;
  no SMS leaves the machine yet.
- **Commit 2:** the confirm endpoint — an HTTP trigger that sets
  `appointment_at` on a booking once the clinic confirms the
  time (clinic hours, no double-booking the practitioner).
- **Commit 3:** the real SMS sender — Azure Communication
  Services, behind the `REMINDER_SENDER` switch, with the log
  sender kept for local runs.
- **Commit 4:** the no-show report — bookings with no reminder
  (bad phone, unparseable time) listed for the clinic, the same
  idea as the thumbnail pipeline's poison-blob report.
- **Commit 5:** deployment + cost at real volume.

## Case status

Commit 1 of 5. What the case delivers today: the reminder rule
is written, tested and honest about its limits — one timer run,
tomorrow's appointments, one text each, bad records visible in
the log instead of silently skipped. What it does not do yet:
confirm a booking's time, or send a real text.
