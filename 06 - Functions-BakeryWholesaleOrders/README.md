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
  delivery run). Run on Saturday, it builds Monday's sheet.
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


## Build plan

- **Day 1 (done):** scaffold, catalogue, order validation and
  pricing, in-memory idempotent store, `SubmitOrder` + `BakeSheet`,
  tests.
- **Day 2 (done):** Cosmos DB persistence behind `shared/store.py`
  (partition `/delivery_date`, so the bake sheet reads one partition),
  all-or-nothing configuration, plus `GET /api/Order/{id}` for a
  cafe checking its confirmation.
- **Day 3:** send the bake sheet to the bakers (webhook / email) and
  a cutoff reminder to cafes that ordered last week but not today.
- **Day 4:** order changes and cancellation before cutoff, with the
  same cutoff walk deciding what is still changeable; late-order
  handling after cutoff.
- **Day 5:** deployment guide, worked cost at bakery volume,
  deploy-time config validation, pre-deploy smoke check, case close.
