# 07 - Functions-ToolLibraryLoans

A loan desk for a neighbourhood tool library: members borrow drills,
ladders and stand mixers instead of buying tools they use twice a
year. The desk runs Wednesday to Sunday, closed Monday and Tuesday.
The problems this case solves are the ones a paper ledger gets wrong:
the same drill promised to two members, a due date that lands on a
closed day, a popular tool with no fair queue, a late fee that grows
past what the tool is worth, and a damaged tool going straight back
out because nobody wrote the damage down.

**Status:** Day 4 of 5 — Cosmos DB persistence behind the desk
interface (all-or-nothing configuration, no silent in-memory
fallback), a member-loans lookup endpoint, a daily reminder
timer (due-soon, overdue, reserved-tool-back) with send-once
claims through a log-by-default sender, and now renewals,
reservation hold expiry and returning a repaired tool to
service. Deployment lands on day 5 (build plan below). No live
Azure deploy has been run yet, and no real email provider is
configured — reminders are logged, not delivered, until day 5.

## How it works

Each tool is one physical asset with its own id (`DRILL-01`,
`DRILL-02` — two drills, two rows), so availability is a yes/no
question, never a count that can drift. Loan length and late fee are
set per category so the desk volunteer remembers three rules, not
eight: power tools and kitchen gear go out for 7 days, garden tools
for 14 (the job usually waits on weather). Money is integer cents,
and a late fee is capped at the tool's replacement value.

- `POST /api/BorrowTool` — `{member_id, asset_id, contact_email,
  idempotency_key?}`. Checks, in desk order: the tool exists and is
  not out of service; the member has no overdue tool and holds fewer
  than three; the tool is not already out; if a reservation queue
  exists, only the member at its head may borrow, and borrowing
  consumes their reservation. A due date landing on a closed Monday
  or Tuesday rolls forward to Wednesday. A retried request with the
  same `idempotency_key` returns the same loan (200) instead of
  failing as "already on loan"; the same key with different details
  is a 409 conflict.
- `POST /api/ReturnTool` — `{asset_id, condition?, note?}`. Closes
  the active loan, charges late days at the category rate capped at
  replacement value, and reports whether a reservation is waiting
  (without naming that member). `condition: "damaged"` requires a
  note and takes the tool out of service until repaired.
- `POST /api/ReserveTool` — join the FIFO queue for a tool that is
  out; returns the queue position. Reserving a tool that is sitting
  on the shelf is rejected — borrow it instead.
- `GET /api/Availability?asset_id=DRILL-01` — public-safe view:
  status (`available` / `on_loan` / `reserved` / `out_of_service`),
  due date if it is out, queue length. Never who holds it.
- `GET /api/MemberLoans?member_id=M-100` — the desk's view of one
  member: active loans soonest-due first (each flagged if overdue,
  with the late fee reached so far), returned history, and whether
  an overdue tool currently blocks them. Behind the function key
  like the other desk endpoints, since it names a member's loans.
  An unknown member id is an empty history, not a 404 — there is no
  member registry yet, so the desk cannot tell a new member from a
  mistyped id.
- `POST /api/RenewLoan` — `{member_id, asset_id}`. Renew the
  active loan once, extending from the current due date by the
  category loan length. Refused while anyone is queued, once the
  loan is overdue, after the one renewal is used, and for anyone
  but the member holding the tool (who is never named).
- `POST /api/ReturnToService` — `{asset_id, note?}`. A repaired
  tool goes back on the shelf: clears the out-of-service note,
  records the repair, and starts the head-of-queue hold clock.
- `SendLoanReminders` (timer, daily 09:00 Sydney time) — the
  day's reminder emails: due soon, overdue, and "your reserved
  tool is back" to the head of the queue. Expired holds are swept
  first. See "Reminders" below.

Every rejection carries a stable `code` plus the detail the desk
needs to act, such as the due date blocking a borrow or the overdue
asset ids blocking a member. All desk rules live in `shared/loans.py`
behind a small `LoanDesk` object (reminder rules in
`shared/reminders.py`); the function folders are thin wrappers. Day 2 swapped the storage under the desk without touching
the rules, as planned.

## Persistence (day 2)

State lives behind `shared/store.py`: Cosmos DB in Azure, memory for
local runs and tests, same interface and same desk rules either way.
Restarting the function app no longer forgets who has the drill.

One container, partition key `/pk`, with a synthetic partition value
naming the question each document answers — because the desk's two
hot reads pull in opposite directions and no single natural field
serves both:

- a **loan** document sits in partition `member#<member_id>`, so
  "what does this member hold?" (borrow checks, the member lookup)
  is one single-partition query;
- one **asset-state** document per tool sits in partition
  `asset#<asset_id>`, holding the reservation queue, the
  out-of-service reason, and a pointer to the active loan (loan id
  + member id). Availability and queue reads are a point read of
  that document; following the pointer is a second point read into
  the member partition.

Claiming a tool for a borrow, joining its queue and clearing it on
return replace the asset-state document under an etag condition
(IfNotModified). Two desk requests racing for the same drill cannot
both win: the loser gets a 409 `concurrent_update` to retry, never
one drill promised to two members. The loan document is created
after the claim; if that create fails, the claim is rolled back and
the borrow answers 503 having borrowed nothing.

Two reads stay cross-partition, deliberately, at this volume:
finding a loan by `idempotency_key` (the key alone does not say
which member partition holds it, and a key reused by a different
member must still be caught) and the active-loan listing the
reminder timer uses. The per-request desk reads are the ones kept
in one partition.

Configuration is all-or-nothing. `COSMOS_ENDPOINT`, `COSMOS_KEY`,
`COSMOS_DATABASE` and `COSMOS_CONTAINER` together select Cosmos
DB; none of them set means the in-memory store with a loud warning,
for local runs and tests; some but not all set fails at startup
naming the missing variables, never silently falling back to memory
that would lose loans on restart while returning 201s. The database
and container are expected to exist already (container partition
key `/pk`) — provisioning is a deployment step (day 5), and a typo
in a name should fail, not silently create an empty container. The
Cosmos key is a plain app setting for now; managed identity is a
day-5 deployment decision.

## Reminders (day 3, 2026-12-31)

`SendLoanReminders` is a timer trigger (`0 0 9 * * *` — daily
09:00, following `WEBSITE_TIME_ZONE=Australia/Sydney`) that sends
three kinds of email to the `contact_email` captured at borrow or
reserve time. The rules and wording live in
`shared/reminders.py`; the trigger only supplies the desk and
today's date.

- **Due soon** — the day before the due date, so the member can
  plan the trip back. The window also covers the due date itself,
  so a missed timer run still produces a "due today" message the
  next morning instead of silence. One message per loan per due
  date, so a renewal that moves the due date (day 4) earns a
  fresh reminder.
- **Overdue** — a nudge once a tool is late, then at most one
  every three late days. The claim key buckets late days (1–3,
  4–6, …), so a missed run sends late within its bucket rather
  than skipping to the next. The message states the late fee
  reached so far — and when it has hit the replacement-value cap,
  that it will not grow further — and that borrowing is blocked
  until the tool comes back.
- **Reserved tool back** — to the head of the queue only, once
  the tool is on the shelf for them (no active loan, not out of
  service), so a damaged return notifies nobody and the second
  member in the queue is never told the tool is theirs. One
  message per reservation; reservations carry a stable id so the
  claim keys on the reservation, not on member + date. Since
  day 4 the message states the hold deadline, and the run sweeps
  expired holds before planning, so a promoted head is notified
  the same morning.

Send-once is a claim, not a flag checked then set. Before
sending, the run claims the message's key in the store: in Cosmos
DB that is a `create_item` of a claim document in partition
`notification#<claim key>` (id = the claim key), so the first run
wins and a re-run, duplicate firing or racing instance gets 409
and sends nothing; the in-memory store honours the same contract
for tests. If the send raises, the claim is released so the next
run retries that one message, the rest of the day's messages
still go out, and the timer then raises so the failure is visible
in the log. A store failure while claiming stops the run —
sending without a claim would break send-once. Malformed records
(a loan or head-of-queue reservation with no usable contact
email, an unparseable due date) are logged and skipped, never
allowed to stop the day's other reminders.

The sender seam is `shared/sender.py`, log-by-default like the
finished cases: `REMINDER_SENDER=log` (the default) writes each
message to the function log and warns once per run that members
do not receive it. No real email provider is configured yet —
choosing one and where its credentials live is a day-5 deployment
decision — and any other `REMINDER_SENDER` value fails the run
before anything is claimed, rather than silently falling back to
logging reminders nobody receives.

## Renewals, hold expiry and repairs (day 4, 2027-01-01)

- **Renewals** — once per loan, only while nobody is queued and
  the loan is not overdue. The new due date extends from the
  current due date by the category loan length (7 or 14 days,
  rolling past closed days), so renewing early never shortens
  the loan; the previous due date and renewal count stay on the
  loan record. A queue blocks renewal because those members'
  wait was priced on the current due date, and an overdue loan
  cannot be renewed away — the late fee already running must be
  settled by a return. The queue check is serialised against a
  racing reservation by claiming the asset state under its etag
  before the loan document moves: whichever write lands first
  decides, the loser retries against the new reality.
- **Hold expiry** — when a tool reaches the shelf for the head
  of the queue (an undamaged return, or a repair return), the
  head is stamped with a hold covering three open days counting
  that day, skipping closed Mondays and Tuesdays: returned
  Sunday means held Sunday, Wednesday and Thursday. After the
  last hold day the reservation is removed and the next member
  is promoted with a fresh three-open-day window starting the
  day the expiry is noticed, so a missed sweep never eats into
  the next member's hold. The clock never runs while the tool is
  on loan or out of service — a queue can wait out a repair
  without expiring. Expiry is lazy plus swept: borrow, reserve
  and availability apply it for the tool they touch, and the
  daily timer sweeps every tool before planning reminders, so
  correctness never depends on the timer having run. A hold
  recorded before day 4 has no stamp; the first desk touch
  stamps it from that day rather than expiring it on sight.
  Availability and the return/repair responses expose
  `hold_expires_on` (a date, never who the hold is for).
- **Repair return** — `ReturnToService` clears the
  out-of-service note, keeps a `last_repair` record on the asset
  state (when, what was done, what the fault was), and starts
  the hold clock. Repairing a tool that is not out of service is
  a 409, not a silent no-op.

## Run the tests

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
python -m pytest tests -q
```

Tests shim `azure.functions` (see `tests/conftest.py`), so no
function host and no Azure account are needed; the reminder tests
use a recording fake sender. To run the functions locally, copy
`local.settings.example.json` to `local.settings.json`, install
`requirements.txt`, and `func start` (Azure Functions Core
Tools). `WEBSITE_TIME_ZONE=Australia/Sydney` is what makes
`date.today()` the library's local date in Azure and puts the
09:00 reminder timer on Sydney time. The four `COSMOS_*` values
in the example are blank, which selects the in-memory store
locally; fill all four to run against Cosmos DB.
`REMINDER_SENDER=log` in the example is the only sender that
exists so far.

## Build plan

- **Day 1 (done):** catalogue, loan rules (due-date roll past closed
  days, loan limit, overdue block, FIFO reservations with head-of-
  queue hold, capped late fees, damaged-tool quarantine, idempotent
  borrow), four HTTP functions, tests.
- **Day 2 (done):** Cosmos DB persistence behind the desk interface
  (partitioned so a member's loans and a tool's queue each read one
  partition), all-or-nothing configuration with no silent in-memory
  fallback in Azure, and a member-loans lookup endpoint.
- **Day 3 (done):** timer trigger — a due-soon reminder the day
  before the due date (catching up on the due date after a missed
  run), an overdue nudge at most once per three late days, and a
  "your reserved tool is back" message to the head of the queue,
  through a log-by-default sender seam with send-once claims so a
  timer re-run cannot send twice.
- **Day 4 (done):** renewals (once, only when nobody is queued and
  not overdue, extending from the due date), reservation hold
  expiry (three open days on the shelf, lazy plus timer-swept,
  promoted head gets a fresh window), and returning a repaired
  tool to service with a repair record.
- **Day 5:** deployment guide, deploy-time config validation,
  pre-deploy smoke check, worked cost at tool-library volume, case
  close.

## Honest limits (day 4)

No live Azure deploy has been run and no real Cosmos DB account has
been touched: the Cosmos store is proven against a fake container
that honours the behaviours the code relies on (409 on a duplicate
create within a partition, 404 on a missing point read, 412 on a
failed etag condition), and the database/container must be
provisioned with partition key `/pk` before deploy. The borrow
claim-then-create sequence is not a multi-document transaction —
Cosmos transactions do not span partitions — so a crash between
the claim and the loan create can leave the asset state pointing at
a loan that does not exist; the code rolls the claim back on a
create failure and logs loudly if even that fails, and availability
then reads no active loan rather than inventing one. Member
identity is still a bare `member_id` plus contact email — fine for
a desk volunteer typing it in, not a member-facing login, which is
also why the member lookup cannot 404 an unknown id, and why
renewal trusts the typed member id. An expired hold sends no
"your hold lapsed" email — the reserved-tool-back message states
the deadline up front, and the member can simply reserve again;
expired reservations are not archived, and `last_repair` keeps
only the most recent repair, not a service history. `func start`
has not been run for this case
yet; the wrappers are verified by tests against the shim, and the
bindings by reading `function.json`.

Reminders specifically: the sender is log-only, so today a
"sent" reminder is a function-log line the member never sees —
the run warns about this, but nothing reaches a member until a
real email provider is configured at deployment (day 5). The
send-once claim is taken before sending and released if the send
raises, which covers timer re-runs and ordinary send failures;
the one gap is a provider that accepts a message but reports
failure back, where the retry would send a duplicate — that
trade-off gets revisited when a real provider is wired up.
Notification claim documents are kept indefinitely for now (one
small document per message sent); a TTL or cleanup is a
deployment-time decision, not yet made. The timer runs once a
day, so a tool returned in the morning is announced to the head
of the queue at the next 09:00 run, not immediately.
