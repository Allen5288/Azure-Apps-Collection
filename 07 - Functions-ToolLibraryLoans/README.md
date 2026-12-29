# 07 - Functions-ToolLibraryLoans

A loan desk for a neighbourhood tool library: members borrow drills,
ladders and stand mixers instead of buying tools they use twice a
year. The desk runs Wednesday to Sunday, closed Monday and Tuesday.
The problems this case solves are the ones a paper ledger gets wrong:
the same drill promised to two members, a due date that lands on a
closed day, a popular tool with no fair queue, a late fee that grows
past what the tool is worth, and a damaged tool going straight back
out because nobody wrote the damage down.

**Status:** Day 2 of 5 — Cosmos DB persistence behind the desk
interface (all-or-nothing configuration, no silent in-memory
fallback) and a member-loans lookup endpoint. Reminder timers,
renewals/hold expiry and deployment land over the next three days
(build plan below). No live Azure deploy has been run yet.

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

Every rejection carries a stable `code` plus the detail the desk
needs to act, such as the due date blocking a borrow or the overdue
asset ids blocking a member. All rules live in `shared/loans.py`
behind a small `LoanDesk` object; the function folders are thin HTTP
wrappers. Day 2 swapped the storage under the desk without touching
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
member must still be caught) and the overdue listing day 3's timers
will use. The per-request desk reads are the ones kept in one
partition.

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

## Run the tests

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
python -m pytest tests -q
```

Tests shim `azure.functions` (see `tests/conftest.py`), so no
function host and no Azure account are needed. To run the functions
locally, copy `local.settings.example.json` to `local.settings.json`,
install `requirements.txt`, and `func start` (Azure Functions Core
Tools). `WEBSITE_TIME_ZONE=Australia/Sydney` is what makes
`date.today()` the library's local date in Azure. The four
`COSMOS_*` values in the example are blank, which selects the
in-memory store locally; fill all four to run against Cosmos DB.

## Build plan

- **Day 1 (done):** catalogue, loan rules (due-date roll past closed
  days, loan limit, overdue block, FIFO reservations with head-of-
  queue hold, capped late fees, damaged-tool quarantine, idempotent
  borrow), four HTTP functions, tests.
- **Day 2 (done):** Cosmos DB persistence behind the desk interface
  (partitioned so a member's loans and a tool's queue each read one
  partition), all-or-nothing configuration with no silent in-memory
  fallback in Azure, and a member-loans lookup endpoint.
- **Day 3:** timer triggers — a due-soon reminder the day before the
  due date, an overdue nudge, and a "your reserved tool is back"
  message to the head of the queue, through a log-by-default sender
  seam with send-once claims so a timer re-run cannot send twice.
- **Day 4:** renewals (once, only when nobody is queued), reservation
  hold expiry so a no-show cannot block a tool forever, and returning
  a repaired tool to service.
- **Day 5:** deployment guide, deploy-time config validation,
  pre-deploy smoke check, worked cost at tool-library volume, case
  close.

## Honest limits (day 2)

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
also why the member lookup cannot 404 an unknown id. A reserved
tool whose head-of-queue member never shows up stays held until
day 4 adds hold expiry. `func start` has not been run for this case
yet; the wrappers are verified by tests against the shim, and the
bindings by reading `function.json`.
