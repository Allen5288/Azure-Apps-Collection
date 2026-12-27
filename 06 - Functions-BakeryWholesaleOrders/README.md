# 06 - Functions-BakeryWholesaleOrders

**Technology Stack:** Python, Azure Functions (HTTP + Timer Trigger), Cosmos DB

**Architecture:** Wholesale order cutoff and bake sheet for a Sydney bakery

A small wholesale bakery supplies bread and pastries to cafes. The
whole business runs on one deadline: bread delivered tomorrow morning
is baked tonight, so cafe orders close at **14:00 Sydney time on the
last baking day before delivery**. The bakery does not bake on
Sunday, which makes Monday the interesting case — Monday's cutoff is
Saturday 14:00, not Sunday.

This case builds the order desk for that deadline:

- `SubmitOrder` (`POST /api/SubmitOrder`, function auth) — a cafe
  posts its order and gets a priced confirmation, or a rejection it
  can act on: cutoff missed (with the earliest delivery date still
  open), pack-size multiples, the $40 wholesale minimum, suburbs
  outside the delivery area.
- `BakeSheet` (timer trigger, 15:00 Sydney, Monday to Saturday) — an
  hour after cutoff, aggregates the delivery day into a bake list
  (total quantity per product) and a packing list (orders grouped by
  delivery run), and sends it to the bakers. Run on Saturday, it
  builds Monday's sheet.
- `CutoffReminder` (timer trigger, 12:00 Sydney, Monday to
  Saturday) — two hours before cutoff, reminds cafes that ordered
  for the same delivery day last week but have not ordered for the
  upcoming delivery yet.
- `GetOrder` (`GET /api/Order/{id}?delivery_date=YYYY-MM-DD`,
  function auth) — a cafe reads its confirmation back by order id
  and delivery date together.
- `ChangeOrder` (`PATCH` / `DELETE /api/Order/{id}?delivery_date=…`,
  function auth) — a cafe changes or cancels its order while the
  cutoff is still ahead; a late new order can opt in to the
  earliest delivery still open.

**Status: finished (5 of 5).** See `DEPLOY.md` for the
deployment path and its live-verification steps; no live
Azure deploy has been run yet, and no real message has been
sent.

## Day 1 of 5 — scaffold, order rules, bake sheet (2026-12-24)

What landed:

- `shared/catalogue.py` — six wholesale products with GST-inclusive
  prices in integer cents and pack sizes (croissants bake in trays of
  six, so seven is a picking problem), nine delivery suburbs grouped
  into four runs, and the money rules: $40 minimum, $12 delivery fee,
  free delivery from $120.
- `shared/orders.py` — pure validation and pricing, no Azure imports.
  The cutoff walk steps backwards over Sundays; every rejection is an
  `OrderError` with an HTTP status, a stable `code`, and details the
  cafe needs to fix the order. Prices are GST-inclusive, so the GST
  component is `total / 11`, rounded half-up. `build_bake_sheet`
  aggregates a delivery day by product and by run.
- `shared/store.py` — storage behind two methods
  (`save_if_absent`, `list_for_date`). Day 1 is in-memory, with
  idempotency: the same key and same order is a safe retry, the same
  key with a changed order is a conflict, never a silent overwrite.
- `SubmitOrder/` and `BakeSheet/` — thin function wrappers.
  `SubmitOrder` answers 201 for a new order, 200 for a duplicate
  retry, 409 for an idempotency conflict, 422 for rule rejections,
  400 for a body that is not JSON.
- `tests/` — cutoff walk (including Saturday-afternoon-Monday),
  pack sizes, minimum, pricing and GST, delivery area, idempotency,
  bake-sheet aggregation, and both wrappers end to end.

Example order:

```bash
curl -X POST http://localhost:7071/api/SubmitOrder \
  -H "Content-Type: application/json" \
  -d '{
    "cafe_name": "Corner Cup",
    "contact_email": "orders@cornercup.example",
    "suburb": "Newtown",
    "delivery_date": "2026-12-29",
    "items": [{"sku": "SD-800", "quantity": 10},
              {"sku": "CR-060", "quantity": 12}],
    "idempotency_key": "corner-cup-2026-12-29"
  }'
```

Run the tests (no Azure account or function host needed):

```bash
pip install -r requirements-dev.txt
python -m pytest tests/ -q
```

Run the functions locally with Azure Functions Core Tools and Python
3.12: copy `local.settings.example.json` to `local.settings.json`
(never commit the copy — it holds secrets), then `func start`. The
example sets `WEBSITE_TIME_ZONE=Australia/Sydney` so the 15:00 timer
means 15:00 in Sydney; check the timezone setting for your plan and
operating system before relying on it, and day 5 verifies it on a
real deploy.

### Honest limits on day 1

- Storage is in-memory: orders vanish when the host restarts, and
  the 15:00 bake sheet only sees orders taken by the same host
  process. Cosmos DB behind the same store interface is day 2,
  before anyone relies on this.
- No live Azure deploy has been run for this case; the timer
  schedule and timezone setting are unverified against a real
  function app. Day 5 is the live proof.
- The catalogue, prices and delivery suburbs are fixed in code. That
  is a deliberate day-1 choice for one bakery; moving them to
  configuration is a later decision, not an oversight.
- The bake sheet is logged as JSON only. Sending it to the bakers is
  day 3.

## Day 2 of 5 — Cosmos DB persistence and order lookup (2026-12-25)

Orders now survive a host restart. `shared/store.py` keeps the
day-1 interface (`save_if_absent`, `list_for_date`, plus
`get_order` for the lookup) and gains a Cosmos DB implementation
behind it; the order rules, the bake sheet and the HTTP status
codes did not change.

**Partition key: `/delivery_date`.** The bake sheet is the query
that matters — every confirmed order for one delivery day, read
once at 15:00 — so partitioning by delivery date makes it a
single-partition query, and the day's writes land in that same
partition. Partitioning by cafe would scatter one day's bake
sheet across every cafe partition, and there is no stable cafe id
yet (`cafe_name` is free text). One partition per delivery day
holds dozens of orders, so there is no hot-partition risk at
bakery volume. The partition key cannot be changed after the
container is created, which is why the choice is documented in
`shared/store.py` rather than left implicit.

Two consequences are handled explicitly:

- **Lookup needs the date.** `GET /api/Order/{id}` takes
  `delivery_date` as well, because id plus partition value is a
  point read — the cheapest read Cosmos offers — while the id
  alone would scan every day. Both values are on the confirmation
  the cafe already received. A wrong date is a plain 404.
- **Idempotency is checked before create.** The order id is
  derived from the idempotency key, but Cosmos only enforces id
  uniqueness within a partition, so a key reused for a different
  delivery date would land in a different partition and slip
  past `create_item`. `save_if_absent` therefore queries by id
  first (one small cross-partition query per submission, fine at
  bakery volume) and still uses `create_item` as the race guard:
  two instances submitting the same order at once cannot both
  create it, and the loser answers as a duplicate retry — or a
  409 conflict if the contents differ, exactly as on day 1.

**Configuration is all-or-nothing.** Set all four of
`COSMOS_ENDPOINT`, `COSMOS_KEY`, `COSMOS_DATABASE` and
`COSMOS_CONTAINER` (app settings in Azure, `local.settings.json`
locally — see `local.settings.example.json`) and orders go to
Cosmos DB. Set none of them and the in-memory store runs, with a
warning, for local runs and tests. Set only some — an endpoint
without a key, database or container — and startup fails loudly
naming the missing variables. There is no silent fallback to
memory: a deployed app quietly holding orders in process memory
looks healthy while losing them on every restart.

The database and container are expected to exist already,
created once at deployment time with partition key
`/delivery_date`; the code does not create them per cold start,
so a typo in a name fails instead of silently creating an empty
container. `azure-cosmos` is pinned in `requirements.txt` and
imported lazily, so local runs and tests never load it.

### Honest limits on day 2

- No live Azure deploy has been run for this case, and no real
  Cosmos DB account has been touched: the Cosmos store is proven
  against a fake container in `tests/test_store.py` (duplicate
  and conflict handling, the create race, single-partition
  bake-sheet reads, partial-config failures). Day 5 is the live
  proof, including the timer timezone setting.
- The key is a plain app setting for now. Managed identity
  instead of a stored key is a deployment decision for day 5.
- The catalogue, prices and delivery suburbs are still fixed in
  code, and the bake sheet is still logged as JSON only (day 3
  sends it to the bakers).

## Day 3 of 5 — bake sheet to the bakers, cutoff reminders (2026-12-26)

The bake sheet was a JSON log line, which only helps whoever reads
function logs. Now it is pushed to humans, and so is the one
reminder that can still change an outcome:

- **15:00, `BakeSheet` sends the sheet.** Plain text — bake list
  first (what to make tonight), then the packing list by delivery
  run — because plain text survives a chat webhook, an email and a
  printed page taped to the oven. An empty day still sends: "no
  orders" from the system is information, while silence could just
  mean the timer died.
- **12:00, `CutoffReminder` nudges last week's cafes.** A cafe
  that ordered for the same delivery day last week but has no
  confirmed order for the upcoming delivery gets one reminder,
  two hours before the 14:00 cutoff, while it can still act. On
  Saturday the upcoming delivery is Monday, so the comparison is
  last Monday's orders — both reads are single-partition
  (`list_for_date` on the delivery date and on delivery minus
  seven days), which is the day-2 partition choice paying off
  again. A late or hand-run timer sends nothing: on Sunday, or
  once the cutoff is not later today, the run reports why it
  skipped instead of reminding a cafe about a deadline it can no
  longer meet.

**The sender is a seam, log by default.** `shared/notify.py`
follows the pattern from the earlier cases: with no `NOTIFY_*`
settings (or `NOTIFY_CHANNEL=log`) messages go to the function log
and nothing leaves the app; `NOTIFY_CHANNEL=webhook` plus
`NOTIFY_WEBHOOK_URL` posts `{kind, to, subject, text}` as JSON to
an https webhook the bakery already uses (`to` is the cafe's
contact email for a reminder, `null` for the bakers' sheet, so
the receiving end can route it). Partial or unknown settings —
webhook with no URL, a URL with no channel, an unknown channel —
fail loudly naming the variables, never their values, instead of
quietly falling back to the log. There is no email provider wired
up: which provider, and whose domain sends the mail, is a
deployment decision for day 5, not something to fake here.

**Sends are claimed before they are sent.** Each message has a
deterministic id (`bake-sheet:<delivery date>`,
`cutoff-reminder:<delivery date>:<cafe>`) and
`store.claim_notification` records it first — in Cosmos, a marker
document with `type="notification"` in the delivery date's
partition, so order queries never see it and `create_item` is the
race guard between instances, exactly as for orders. A timer
re-run or a second instance therefore cannot send the bakers the
same sheet twice (baking double is the expensive failure here).
The honest trade-off: if the send itself then fails, the claim
stands and a re-run will not retry it. The failure is logged as
an error and reported in the result, never swallowed — at bakery
volume, one missed message a human can see in the log beats a
duplicate sheet.

Cafe identity for reminders is the cafe name, case-insensitively,
with the reminder addressed to the contact email on the cafe's
most recent last-week order. There is no cafe id or account yet
(the same free-text limit day 2 noted for partitioning), so a
renamed cafe looks new and two cafes sharing a name look like
one. Cancelled orders count for neither side of the comparison;
cancellation itself is day 4, and the status filter is in place
so the rule is right when it lands.

### Honest limits on day 3

- No live Azure deploy has been run for this case, and no real
  message has been sent anywhere: the webhook sender is proven
  against an injected poster, the reminder and claim rules
  against the in-memory store and the fake Cosmos container.
  Day 5 is the live proof, including both timers' timezone
  setting.
- The default channel is the log. Until `NOTIFY_*` settings
  point at a real webhook (or day 5 wires an email provider),
  the bakers still get nothing outside the function log — on
  purpose, so a fresh deployment cannot message anyone by
  accident.
- A failed send is not retried (claim-first, above). There is
  no outbox or queue yet; if the bakery outgrows "check the
  log", that is the next design step, not a silent retry loop.


## Day 4 of 5 — order changes, cancellation, late orders (2026-12-27)

Cafes change their minds: a function on Saturday, a quiet Tuesday.
Until today the only answer was a phone call and a note on the bake
sheet. Now a cafe can fix its own order — but only while fixing it
is still physically possible:

- **`PATCH /api/Order/{id}?delivery_date=…`** replaces items, suburb
  or notes and reprices from scratch: pack sizes, the $40 minimum,
  the delivery fee and GST all re-apply, so growing past $120 drops
  the delivery fee and shrinking brings it back. The response is the
  updated confirmation, with a `version` and a `history` entry
  recording what changed and the total before and after.
- **`DELETE` on the same route cancels.** The order stays in the
  store as `status="cancelled"` — the bake sheet and the cutoff
  reminder already filter on status, and the bakery keeps a record
  of what was cancelled and when. Cancelling twice is a no-op
  success, even if the retry lands after cutoff: the cafe's intent
  is already met. Amending a cancelled order is a 409.
- **The cutoff closes changes exactly as it closes new orders.**
  The same `cutoff_for` walk decides: Friday's order is changeable
  until Thursday 14:00, Monday's until Saturday 14:00 — Sunday is
  not a second chance. After cutoff the rejection says when orders
  closed and to call the bakery, because the bake is planned and
  the sheet goes to the bakers at 15:00. That timing is also why a
  change sends no notification: changes only land before cutoff, so
  the 15:00 sheet always shows the final order.
- **The delivery day cannot move.** It is the Cosmos partition key,
  so there is no document to edit in place on another day; moving
  means cancelling and placing a new order, and the error says so
  instead of failing obscurely.
- **Late orders roll, but only when the cafe says so.** A new order
  for a day whose cutoff has passed is still rejected with the
  earliest delivery still open — unless it carries
  `accept_earliest_delivery: true`, in which case it is booked for
  that earliest day (Saturday afternoon asking for Monday lands on
  Tuesday) and the confirmation carries `requested_delivery_date`
  and `delivery_rolled`, so nobody expects bread on the wrong
  morning. Silently moving a delivery day would be worse than
  rejecting it. Only a missed cutoff rolls; a Sunday date is a
  different mistake and is still rejected.

Two guards keep changes honest. The request must carry the
`contact_email` from the confirmation, so knowing an order id alone
is not enough to change another cafe's bread — a guard against
accidents, not real authentication (function auth is still the
outer gate; per-cafe accounts are a deployment decision). And the
store update carries the `version` the caller read:
`store.update_order` refuses a stale version on both stores — in
Cosmos the replace also carries the document's `_etag` as an
IfNotModified condition, so the guard holds between instances —
and the loser gets a 409 telling it to re-read, rather than two
racing changes silently overwriting each other. A repeat of the
same change is a no-op (`changed: false`, no version bump), so a
retried request is safe. One consequence worth knowing: amending
recomputes the order fingerprint, so resubmitting the original
order under the same idempotency key afterwards is a 409 conflict,
not a silent restore of the old contents.

### Honest limits on day 4

- No live Azure deploy has been run for this case: the change and
  cancel rules are proven with fixed clocks, the Cosmos replace and
  its etag condition against the fake container (which now honours
  a stale etag with a 412). Day 5 is the live proof.
- The email check is not authentication. Anyone with the function
  key, an order id, its delivery date and the cafe's email can
  change that order. Per-cafe accounts or signed links are a
  deployment decision for day 5, stated rather than faked.
- There is no refund or credit handling: cancelling before cutoff
  simply means no bread and no charge is taken anywhere in this
  case — payment was never in scope, and inventing it here would
  hide that.

## Day 5 of 5 — deployment guide, cost, case close (2026-12-28)

The case closes the way the earlier cases did: not with a new
feature, but with the path from this folder to a running
bakery order desk, and the checks that stop a quiet
misconfiguration from reaching Azure.

- **`DEPLOY.md`** — the full deployment: resource group,
  storage account, serverless Cosmos DB with the container
  created once at deployment time (partition key
  `/delivery_date`), Consumption-plan function app on Python
  3.12, every app setting in one table, publish, and a
  five-step live verification in order — host starts clean
  with no in-memory-store warning, a test order placed and
  safely retried, read back and changed before cutoff, the
  first 12:00 reminder, and the first 15:00 bake sheet in
  front of the bakers. Until that sheet lands, it is deployed,
  not proven.
- **`shared/config.py`** — deploy-time config validation, the
  pre-deploy gate. It is deliberately stricter than the
  runtime fallbacks, which are right for a laptop and
  dangerous in Azure: no `COSMOS_*` settings at all would hold
  orders in process memory (and the bake sheet could read an
  empty store), no `NOTIFY_*` settings would send the sheet
  and reminders to the function log where no baker or cafe
  sees them, and a wrong `WEBSITE_TIME_ZONE` would fire the
  12:00 reminder after the cutoff it exists to beat. The gate
  lists every problem at once — emulator storage, missing or
  placeholder settings, partial Cosmos configuration, a
  half-configured notify channel, a time zone other than
  `Australia/Sydney` — and never echoes a secret value.
  Log-only notification is a warning, not a failure: a bakery
  may relay the sheet from the log by habit, but it must
  choose that, not drift into it.
- **`scripts/smoke_check.py`** — run before publishing, and
  after any settings change. It loads `local.settings.json`
  (real environment variables win), runs the config gate, then
  a fixed-clock offline dry run of the whole case: last week's
  order, the 12:00 reminder captured and not repeated on a
  re-run, today's orders, a duplicate retry, an amend before
  cutoff with its version bump, the 15:00 bake sheet sent once
  with the amended quantities, and the lookup by id + date.
  No Cosmos DB, no function host, no network, nothing sent.
- **Worked cost, assumptions stated** (in `DEPLOY.md`): 40
  cafes, about 30 orders a day, 6 delivery days a week —
  roughly 1,050 executions and 80,000 Cosmos RU a month, well
  inside the assumed free grants, for about five to ten cents
  a month, effectively $0. Rates and grants are labelled
  assumptions, not quotes; the first cost lever at larger
  volume is the per-submission idempotency query, alongside a
  TTL/archive policy for old delivery days.

**Case finished (5 of 5).** A cafe can order for tomorrow
morning before the 14:00 cutoff (Saturday for Monday), change
or cancel while the cutoff is still ahead, opt in to the
earliest open delivery when late, and read its confirmation
back; last week's cafes are reminded at 12:00 while they can
still act; and at 15:00 the bakers get one bake sheet with the
final orders, claimed before sending so a timer re-run cannot
bake double. Orders persist in Cosmos DB partitioned by
delivery date, configuration fails loudly instead of falling
back quietly, and the deploy path is written down with its
verification steps.

### Honest limits at close

- No live Azure deploy has been run for this case, no real
  Cosmos DB account has been touched, and no real message has
  been sent: every store, sender and timer behaviour is proven
  against the in-memory store, the fake Cosmos container and
  an injected poster, with fixed clocks. `DEPLOY.md` Step 5 —
  the first real order day, ending with a correct sheet in
  front of the bakers at 15:00 — is still the live proof.
- The local `func start` run is unverified: no function host
  was started in this environment, so trigger bindings and
  `WEBSITE_TIME_ZONE` behaviour are verified by reading
  `function.json`, not by a running host.
- Decisions stated rather than faked, for whoever deploys
  this for real: an email provider (and whose domain sends
  reminders), per-cafe accounts or signed links instead of
  the contact-email guard and the shared function key, a
  cafe id instead of free-text names, managed identity
  instead of the stored Cosmos key, and moving the catalogue,
  prices and suburbs out of code. None of them block the
  deploy in `DEPLOY.md`; all of them matter before a real
  bakery's cafes depend on it.

## Build plan

- **Day 1 (done):** scaffold, catalogue, order validation and
  pricing, in-memory idempotent store, `SubmitOrder` + `BakeSheet`,
  tests.
- **Day 2 (done):** Cosmos DB persistence behind `shared/store.py`
  (partition `/delivery_date`, so the bake sheet reads one partition),
  all-or-nothing configuration, plus `GET /api/Order/{id}` for a
  cafe checking its confirmation.
- **Day 3 (done):** bake sheet sent to the bakers at 15:00 and a
  12:00 cutoff reminder to cafes that ordered last week but not
  today, through a log-by-default sender seam with send-once
  claims in the store.
- **Day 4 (done):** order changes and cancellation before cutoff,
  with the same cutoff walk deciding what is still changeable;
  late orders roll to the earliest open delivery when the cafe
  opts in.
- **Day 5 (done):** deployment guide (`DEPLOY.md`), worked
  cost at bakery volume, deploy-time config validation
  (`shared/config.py`), pre-deploy smoke check
  (`scripts/smoke_check.py`), case close.
