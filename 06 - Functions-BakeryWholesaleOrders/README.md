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
- **Day 4:** order changes and cancellation before cutoff, with the
  same cutoff walk deciding what is still changeable; late-order
  handling after cutoff.
- **Day 5:** deployment guide, worked cost at bakery volume,
  deploy-time config validation, pre-deploy smoke check, case close.
