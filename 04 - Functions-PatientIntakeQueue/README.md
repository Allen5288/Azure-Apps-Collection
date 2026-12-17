# 04 - Functions patient intake queue


> Daily build, started 2026-12-14. The fifth Azure case, after the
> finished AsyncUserRegisterApi mirror (00), the finished
> BlobTrigger thumbnail pipeline (01), the finished booking
> reminders (02) and the finished clinic check-in (03). Same
> clinic, earlier moment: a new patient fills in the website
> form — and nobody should have to wait, or be lost, because
> the front desk is busy.


## What this is

The Sydney physio clinic takes new-patient enquiries through a
website form. Posting that form straight into a booking flow
couples the patient to everything downstream: a slow step, a
closed clinic, or a transient failure means a spinner, a lost
enquiry, or a duplicate when the patient retries.

This case puts a Storage Queue between the form and the work:

```text
Patient submits the website form
  │  POST /api/SubmitIntake
  ▼
SubmitIntake (HTTP trigger)
  │  1. Validate the form in shared/intake.py
  │     (name, AU mobile, consent, pain 0–10)
  │  2. Enqueue a versioned message on `patient-intake`
  │  3. Return 202 + intake_id immediately
  ▼
Storage Queue: patient-intake
  │  holds the enquiry until it is processed;
  │  retries on failure, poison queue after 5 attempts
  ▼
ProcessIntake (queue trigger)
  │  1. Re-validate the message (it may be old, or edited)
  │  2. Triage in shared/intake.py: urgent / soon / routine
  │  3. Store the triaged record in Cosmos DB (partition /phone)
  ▼
Callback list for the front desk
  GET /api/CallbackList — who to ring, urgent first
  GET /api/IntakeStatus/{intake_id} — look one intake up by id
   Stuck enquiries
     GET /api/PoisonReport — peek patient-intake-poison, with reasons
```

The queue is the point. The patient gets a fast, honest answer
("queued, we will call you back"); the clinic gets every
enquiry exactly once on a list ordered by how soon it needs a
call; and a failure in between retries instead of vanishing.

## Triage is routing, not diagnosis

`shared/intake.py` decides which callback list an enquiry lands
on — nothing clinical:

| Priority | Rule | Callback |
| --- | --- | --- |
| urgent | pain score 8–10, or escalation words (numbness, weakness, bladder/bowel changes, chest pain, fever, after a fall, car accident) | same business day, practitioner review |
| soon | pain score 5–7, or the reason says it is getting worse | next business day |
| routine | everything else | within 2 business days |

Callback-by times are Sydney business hours: an urgent enquiry
at 18:30 on Friday is due Monday 10:00, not Saturday, because
nobody is at the desk to ring. The 202 response also tells the
patient to call 000 in an emergency — a web form is never the
right channel for one.

## Failure behaviour

- **Bad form** → 422 with the reason, nothing enqueued. Bad
  JSON → 400. The patient fixes it while they are still there.
- **Unprocessable queue message** (bad JSON, unknown version,
  form no longer valid) → `ProcessIntake` re-raises. The
  runtime retries up to `maxDequeueCount` (5, in `host.json`)
  and then moves the message to the `patient-intake-poison`
  queue. It is parked and visible, not dropped: `GET
  /api/PoisonReport` reads that queue (peek only) and says why
  each message is there.
- **Transient failure** → same retry path. Nothing in this case
  catches-and-swallows an error, because a swallowed error
  deletes the message and loses the enquiry.
- **Double submit** → every message carries an idempotency key
  (hash of phone + reason), and the duplicate check below
  recognises the second copy instead of ringing twice. The copy
  is stored marked `duplicate`, never dropped.

## Poison-queue report (2026-12-16)

A poison queue nobody looks at is only a slower way to lose an enquiry, so day 3 adds the report: `GET /api/PoisonReport` (function auth, like `IntakeStatus`, because it names patients and phone numbers).
- **Peek only.** The report uses `peek_messages`, which does not dequeue, hide or delete anything and does not change the dequeue count. Azure peeks at most 32 messages per call (`?limit=` 1–32), and the report sets `truncated` when the approximate queue count says there may be more.
- **The why is re-derived, not guessed.** Each message is run back through the same parser `ProcessIntake` uses: `not_json`, `not_object`, `unsupported_version`, `missing_intake_id` or `invalid_intake`. `parses_cleanly` means it validates now, so the original failure was likely transient or downstream — check `IntakeStatus/{intake_id}` before replaying, so the patient is not rung twice.
- **Who, not what.** Items carry intake id, name, phone, times and dequeue count — enough to ring the patient — but not the health reason or email.
- **Empty is healthy.** Before anything has poisoned, `patient-intake-poison` may not exist yet; the report returns an empty list with a note, not an error. `action_required` is true exactly when items exist, and `by_category` groups them.
- **No automatic replay.** There is deliberately no replay or delete endpoint. Acting on a stuck enquiry stays manual: fix the cause, check `IntakeStatus`, then requeue the original message to `patient-intake` and remove the poison copy — or ring the patient for a fresh enquiry.

The report reuses the `AzureWebJobsStorage` connection the triggers already use, so it adds no new secret (`azure-storage-queue` pinned in `requirements.txt`, imported lazily). No live Azure deploy has read a real poison queue for this case yet; the client is covered locally by a fake with peek/properties surface and tripwires against receive/delete.

## Duplicate detection and the callback list (2026-12-17)

Day 4 closes the loop the idempotency key opened on day 1, and gives the desk its morning list.

**Duplicates.** Before `ProcessIntake` stores a record, it reads the stored enquiries for the same phone number (`list_by_phone` in `shared/store.py` — a single-partition query, which is what the `/phone` partition key was chosen for) and runs `shared/duplicates.py`:

- `exact` — the idempotency keys match: same phone, same reason text. A double-tap or a browser retry.
- `similar` — the reason word sets overlap at Jaccard similarity 0.6 or higher, so "Lower back pain after gardening" re-sent as "…gardening yesterday" is caught without pretending to understand the words. Filler words are ignored; the threshold errs towards keeping both enquiries, because a second call is a small annoyance and a swallowed enquiry is a lost patient.
- Same phone is required, and the two submissions must be within 72 hours. The same back pain reported again next month is a new enquiry; a new problem from the same phone this week is too.
- A copy is **stored, marked `duplicate`, and pointed at the original** (`duplicate_of`, match type and similarity on the record, `duplicate_of` also in the `IntakeStatus` response). It never joins the callback list, a third copy points at the original rather than the second copy, and a queue retry of the same message is excluded by id so it still upserts instead of duplicating itself. If the by-phone read fails, the message retries rather than guessing "not a duplicate".

**Callback list.** `GET /api/CallbackList` (function auth, like the other desk endpoints) returns every `triaged` record in the order the desk should work it: urgent, then soon, then routine; earliest callback-by first inside each priority. Filters narrow it without changing the order — `?priority=`, `?route=`, `?due=all|overdue|today` (today is Sydney time and includes anything already overdue, because yesterday's missed call is still today's first job) and `?limit=` 1–100 with `total_matching`/`truncated` when the page is not the whole list. `by_priority` and `overdue_count` summarise the matching set. Items carry name, phone, priority, route, callback-by, overdue flag and preferred days — not the health reason, email or triage internals. An unknown filter is a 400, never a silently unfiltered list; a partial Cosmos configuration is a 503 naming the missing settings, and a store failure is a plain 502.

No live Azure deploy has run this yet: the Cosmos queries are covered locally by a fake container (single-partition by phone, cross-partition for the triaged list), and the rules and ordering are pure functions with their own tests.

## Deploying it (2026-12-18 — case finished)

Day 5 closes the case. [DEPLOY.md](DEPLOY.md) is the full
guide: resources (storage account holding the queue, shared
Cosmos DB account with its own `patient-intakes` container
partitioned by `/phone`, Consumption-plan function app in
`australiaeast`), app settings, publish, and a five-step live
verification using the clinic's own number — submit, callback
list, identical resubmission marked duplicate, poison report
empty and healthy.

Two new guards come with it:

- **Deploy-time config validation** (`shared/config.py`).
  Every setting a deploy needs is checked at once and all
  problems listed together. It is stricter than the local
  fallbacks on purpose: Azurite storage, missing or
  placeholder Cosmos settings, or the wrong time zone fail
  the check, because in Azure those values mean no queue, or
  patient enquiries held in process memory until the next
  restart.
- **Pre-deploy smoke check** (`scripts/smoke_check.py`).
  Loads `local.settings.json`, runs the config validation,
  then runs synthetic enquiries offline through validate →
  queue envelope → triage → duplicate check → callback list
  → poison diagnosis. It enqueues and stores nothing real,
  and exits non-zero naming the failing check. A settings
  file copied from the `.example` template and not filled in
  is expected to fail it.

Worked cost, assumptions stated in DEPLOY.md (15 enquiries a
day, 6 days a week, ~390/month; rates labelled assumptions,
not quotes): about a cent a month, effectively $0 — there is
no per-message charge, and a burst of enquiries drains from
the queue instead of failing.

No real Azure deploy has been run for this case, and the
local `func start` run is still unverified; the tests and
smoke check cover the rules offline, and DEPLOY.md Step 5 is
the live proof. The website form also still needs a
server-side proxy holding the function key — a key in
browser code is a published key.

## Running it locally

Needs Python 3.12, Azure Functions Core Tools (`func`) and
Azurite (or a real storage account) for the queue:

```bash
cp local.settings.json.example local.settings.json
pip install -r requirements.txt
func start
```

```bash
curl -X POST http://localhost:7071/api/SubmitIntake \
  -H "Content-Type: application/json" \
  -d '{"name":"Alex Chen","phone":"0412 345 678",
       "reason":"Lower back pain after gardening",
       "pain_score":4,"preferred_days":["mon","wed"],
       "consent":true}'
# 202 {"intake_id": "intake-…", "status": "queued", …}
```

The queue trigger then stores the triaged record (or marks it
a duplicate of an earlier enquiry from the same phone),
`GET /api/CallbackList` returns the desk's call list in order,
and `GET /api/IntakeStatus/{intake_id}` returns one record's
desk view (who, which callback list, by when). A 404 means "not
processed yet", not "lost" — the response says so. Without
Cosmos settings the store falls back to in-memory with a loud
log warning (local only; records vanish on restart), and
partial Cosmos settings raise instead of falling back. No
real Azure deploy has been run for this case yet; the rules
and store are covered by local tests:

```bash
pip install -r requirements-dev.txt
python -m pytest tests -q
```

## Build plan

- **Day 1 (2026-12-14):** scaffold, `SubmitIntake`
  HTTP trigger with queue output binding, `ProcessIntake`
  queue trigger, validation + triage + callback-by rules in
  `shared/intake.py`, local tests.
- **Day 2 (2026-12-15):** store the triaged
  record in Cosmos DB (partition `/phone`, same account as
  cases 02–03, container `patient-intakes`) via
  `shared/store.py`, upsert-by-id so a queue retry overwrites
  rather than duplicates, plus `GET
  /api/IntakeStatus/{intake_id}` for the desk.
- **Day 3 (2026-12-16):** poison-queue report —
  `GET /api/PoisonReport` peeks `patient-intake-poison` and lists
  what landed there and why, so a stuck enquiry is actioned
  instead of discovered weeks later.
- **Day 4 (2026-12-17):** duplicate detection on
  the idempotency key plus similar-reason matching within
  72 hours, and the callback list endpoint (urgent first,
  filterable by priority, route and due).
- **Day 5 (2026-12-18, this commit):** deployment guide
  ([DEPLOY.md](DEPLOY.md)), worked cost (queue + consumption
  functions at clinic volume, ~$0/month), deploy-time config
  validation (`shared/config.py`) and a pre-deploy smoke check
  (`scripts/smoke_check.py`). **Case finished 5 of 5.**

## Notes

- Queue name `patient-intake`; the poison queue
  `patient-intake-poison` is created by the runtime.
- The queue connection is `AzureWebJobsStorage` — the function
  app's own storage account, so day 1 adds no new resource and
  no new secret.
- Unknown form fields are dropped at validation, not stored.
- Never commit `local.settings.json` — it holds secrets.
