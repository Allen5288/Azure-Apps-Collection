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
  │  3. Log the triaged record with its callback-by time
  ▼
Callback list for the front desk
     (day 2 stores the record in Cosmos DB)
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
  queue. It is parked and visible, not dropped. Day 3 adds the
  report that reads the poison queue.
- **Transient failure** → same retry path. Nothing in this case
  catches-and-swallows an error, because a swallowed error
  deletes the message and loses the enquiry.
- **Double submit** → every message carries an idempotency key
  (hash of phone + reason), so day 4's duplicate check can
  recognise the second copy instead of ringing twice.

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

The queue trigger then logs the triaged record. No real Azure
deploy has been run for this case yet; the rules are covered
by local tests:

```bash
pip install -r requirements-dev.txt
python -m pytest tests -q
```

## Build plan

- **Day 1 (2026-12-14, this commit):** scaffold, `SubmitIntake`
  HTTP trigger with queue output binding, `ProcessIntake`
  queue trigger, validation + triage + callback-by rules in
  `shared/intake.py`, local tests.
- **Day 2:** store the triaged record in Cosmos DB (partition
  `/phone`, same account as cases 02–03) and add a status
  endpoint so the desk can look an intake up by id.
- **Day 3:** poison-queue report — list what landed in
  `patient-intake-poison` and why, so a stuck enquiry is
  actioned instead of discovered weeks later.
- **Day 4:** duplicate detection on the idempotency key, plus
  the callback list endpoint (today's calls, urgent first).
- **Day 5:** deployment guide, worked cost (queue + consumption
  functions at clinic volume), pre-deploy smoke check, case
  finished.

## Notes

- Queue name `patient-intake`; the poison queue
  `patient-intake-poison` is created by the runtime.
- The queue connection is `AzureWebJobsStorage` — the function
  app's own storage account, so day 1 adds no new resource and
  no new secret.
- Unknown form fields are dropped at validation, not stored.
- Never commit `local.settings.json` — it holds secrets.
