# 05 - Functions pharmacy stock alerts

> Daily build, started 2026-12-19. The sixth Azure case,
> after the finished AsyncUserRegisterApi mirror (00), the
> finished BlobTrigger thumbnail pipeline (01), the finished
> booking reminders (02), the finished clinic check-in (03)
> and the finished patient intake queue (04). A different
> counter this time: a community pharmacy, and the shelf
> that turns out to be empty when a patient is standing at
> it.

## What this is

A pharmacy runs on reorder points. Every line on the shelf
has a level at which ordering should start, set by how fast
it sells and how long the wholesaler takes to deliver. The
failure mode is not exotic: counts live in someone's head or
on a sticky note, the morning order goes out from memory,
and a fast-moving line is discovered empty at the counter.

This case puts the count and the check in two small
functions:

```text
Staff count a shelf / dispensing system reports a level
  │  POST /api/RecordStock
  ▼
RecordStock (HTTP trigger, function auth)
  │  1. Validate the count in shared/stock.py
  │     (SKU shape, whole-number counts, name required)
  │  2. Store it via the shared/store.py seam
  │     (Cosmos DB when configured, day 2)
  │  3. Return the record with its derived status:
  │     ok / low / out_of_stock -- known immediately,
  │     not at the next check
  ▼
CheckLowStock (timer trigger, 07:30 Sydney, Mon-Sat)
  │  1. Read every recorded line
  │  2. For each line at or below its reorder point,
  │     write an alert record: quantity, reorder point,
  │     suggested order quantity, supplier
  │  3. Alert ids are alert-<SKU>-<check date>, so a
  │     re-run the same day creates no duplicates
  ▼
OrderList (HTTP trigger, function auth) + staff notification
  │  1. GET /api/OrderList reads today's alerts back,
  │     grouped by supplier, worst first, with totals;
  │     ?supplier= filters, ?date= reads a past day,
  │     ?format=text returns the plain-text summary
  │  2. When the timer raises new alerts, the same summary
  │     is sent to staff (log by default, https webhook
  │     when configured); a re-run sends no second copy
  ▼
Morning order, placed per supplier before opening
```

The timer is the point, and so is the idempotent alert id.
The check runs before opening, when the order can still go
out with the wholesaler's morning run; and because the alert
identity is derived from the line and the day, the check is
safe to re-run -- after a bad count is fixed, or if the
timer fires twice -- without the order list doubling.

## The rules

`shared/stock.py` is pure functions, no Azure imports:

| Status | Rule |
| --- | --- |
| `out_of_stock` | quantity on hand is 0 |
| `low` | quantity is at or below the reorder point |
| `ok` | quantity is above the reorder point |

At the reorder point counts as low, not ok: the reorder
point is the level at which ordering should start, so
waiting for one more sale is already late. A reorder point
of 0 means "only tell me when it is gone", which the same
rule gives for free.

The suggested order quantity prefers a staff-set
`reorder_quantity` -- they know the pack sizes and shelf
space. Without one, the suggestion tops back up to twice
the reorder point, with a floor of 1 so an out-of-stock
line never suggests ordering nothing. Alerts are ordered
worst first (out of stock before low, then by SKU), and each
alert snapshots the numbers it was raised on, so the morning
list still explains itself after counts change later in the
day.

Validation is strict about shape and quiet about extras:
SKUs are 3-32 characters of letters, digits and hyphens
(safe in a document id and an alert id without escaping),
counts are whole numbers (a JSON `true` is not a stock
count), and unknown fields are dropped, not stored.

## Persistence (day 2)

`shared/store.py` now has two implementations of the same
interface, and the triggers cannot tell them apart:

- **Cosmos DB** (`CosmosStockStore`) when `COSMOS_ENDPOINT`
  and `COSMOS_KEY` are set. One container (default database
  `pharmacy-stock`, container `stock-alerts`, overridable
  with `COSMOS_DATABASE` / `COSMOS_CONTAINER`), partition
  key `/sku`. A stock line is document `stock-<SKU>` with
  `type="stock"`; an alert keeps its day 1 id
  `alert-<SKU>-<check date>` with `type="alert"` and the
  same `sku`, so a line and its alerts share one logical
  partition. The `id`/`type` storage fields and the Cosmos
  system fields (`_rid`, `_etag`, ...) are stripped before a
  record leaves the store, so the HTTP response shape is
  exactly what day 1 returned.
- **In memory** (`InMemoryStockStore`, day 1) when no
  `COSMOS_*` variable is set at all -- local runs and tests,
  with a loud warning in the log.

The duplicate-alert guarantee moved into the database:
`save_alert` uses `create_item`, not upsert, so Cosmos
itself refuses a second `alert-<SKU>-<date>` in the SKU
partition with a 409. Two function instances racing the
morning check, or a manual re-run after a restart, create
one alert between them; the loser logs it as a suppressed
duplicate, same as day 1. A failure that is not a 409 is
raised, never swallowed as a "duplicate".

Configuration is all-or-nothing. Some `COSMOS_*` variables
set but the endpoint or key missing (or an endpoint that is
not an `https://` URL) raises at startup, naming the
missing variables but never their values. Silently falling
back to memory in that state would look healthy while
losing every count on restart -- a loud failure is the
honest behaviour for a broken deployment.

The database and container are expected to exist already,
created once at deployment time with partition key `/sku`.
The code does not create them per cold start: provisioning
is a deployment step (day 5 writes it down), and a typo in
a name should fail, not silently create an empty container
the morning check then reads as "nothing low".

## Morning order list + staff notification (day 3)

Alert records answer "which lines are low"; staff placing
the order ask "what do we order, from whom, how much".
`shared/orderlist.py` turns one day's alerts into that list
as pure functions: lines worst first (out of stock before
low, then SKU -- the order the alerts were raised in, so a
re-read never reshuffles), grouped by supplier because
orders go out per wholesaler, with "No supplier recorded"
last rather than dropped. Totals (lines, out of stock, low,
units to order, supplier groups) are computed in the same
pass, so the list and the notification summary built from
it cannot disagree. Aggregation de-duplicates by alert id,
so the same day's alerts fed in twice give the same list,
not double quantities; another day's alerts never leak in.

`GET /api/OrderList` (function auth, like `RecordStock`)
returns the grouped list plus the notification subject/text
as JSON. `?supplier=` filters to one wholesaler
(case-insensitive), `?date=YYYY-MM-DD` reads a past day, and
`?format=text` returns just the plain-text summary -- for a
quick read or a printed copy at the counter. A malformed or
future date is a 422, never an empty list: empty must only
ever mean "nothing to order".

The notification itself (`shared/notify.py`) is a subject
plus plain text, grouped by supplier, worst lines first --
plain text survives email, chat webhooks and print without
a template engine. It goes out through a sender seam after
the timer raises *new* alerts, built from all of today's
stored alerts so the summary is the whole morning order
even if an earlier partial run raised some of them:

- **Log sender (default):** with no `NOTIFY_*` settings, or
  `NOTIFY_CHANNEL=log`, the summary is written to the
  function log and nothing is sent anywhere.
- **Webhook sender:** `NOTIFY_CHANNEL=webhook` plus an
  `https://` `NOTIFY_WEBHOOK_URL` posts `{subject, text}` as
  JSON to whatever chat or ticketing webhook the pharmacy
  already uses.

Notify configuration is all-or-nothing, same rule as
Cosmos on day 2: a webhook channel with no URL, a URL with
no channel, or an unknown channel raises naming the
variables, never their values. A deployed app that believes
it notifies staff while quietly logging instead is worse
than one that fails loudly.

## Failure behaviour

- **Bad JSON** -> 400. **Well-formed JSON, unusable record**
  (bad SKU, negative count, missing name) -> 422 with the
  reason, nothing stored. The caller fixes it while they are
  still looking at the shelf.
- **Duplicate timer firing / manual re-run** -> the same
  alert ids are rebuilt, the store refuses them (a Cosmos
  409 when persisted), and the run summary logs them as
  suppressed duplicates. One alert per line per day.
- **Still low tomorrow** -> a new alert, because the date is
  part of the identity. A line that stays low keeps
  appearing on the morning list until it is restocked; a
  restocked line stops alerting on the next check.
- **Nothing recorded yet** -> the check is a quiet no-op
  that logs zero lines checked, not an error.
- **Partial Cosmos configuration** -> startup raises with
  the missing variable names. No silent in-memory fallback
  once any `COSMOS_*` setting is present.
- **Bad order-list query** (malformed/future `date`,
  unknown `format`, blank `supplier`) -> 422 with the
  reason. An empty list only ever means nothing to order.
- **Duplicate timer firing** -> no new alerts, so no second
  staff notification either: one summary per morning.
- **Notification send fails** (webhook down, non-2xx) ->
  logged as an error and reported in the run summary; the
  alerts stay stored and `GET /api/OrderList` still shows
  the full list. The send is not retried by a re-run,
  because a re-run raises no new alerts -- that is the
  price of one-notification-per-morning, stated plainly.
- **Partial notify configuration** -> raises naming the
  variables. No silent log-only fallback once any
  `NOTIFY_*` setting is present.

## Honest limits (day 3)

- **The default notification goes to the log, not to a
  person.** Until `NOTIFY_CHANNEL=webhook` and a real
  `NOTIFY_WEBHOOK_URL` are configured at deployment, staff
  see the summary only by reading the log or
  `GET /api/OrderList`. No real webhook, email or SMS has
  been sent by this case; the webhook sender is covered by
  local tests through a fake poster.
- **A failed send is not retried.** One notification per
  morning is tied to new alerts being raised, so a webhook
  outage at 07:30 means staff must read the endpoint that
  day. Day 4's alert lifecycle is where a retry/ack state
  would belong.
- **Supplier grouping is by the recorded string.** The
  filter matches case-insensitively, but "Example
  Wholesaler" and "example wholesaler" recorded on
  different lines form two groups. Consistent supplier
  names are a data-entry discipline this case does not
  enforce.
- **One alert per line per day cuts both ways.** If a line
  is restocked and sells through again the same day, the
  second drop does not raise a fresh alert until tomorrow.
  Resolving and re-opening alerts within a day is part of
  the later alert-lifecycle work, not day 2.
- **Counts are only as fresh as the last post.** There is
  no dispensing-system integration and no expiry-date
  tracking in this case; a line nobody recounts keeps
  alerting on stale numbers.
- **The morning check reads the whole shelf** with a
  cross-partition query. At pharmacy volume (hundreds of
  lines, once a morning) that is a handful of request
  units; it would be the wrong shape for a warehouse.
- **No live Azure deploy has been run for this case**, and
  no real Cosmos account has been touched: the Cosmos store
  is covered by local tests against a fake container that
  honours the 404/409 behaviour the code relies on, the
  order list and notification logic by local tests over
  plain alert dicts and a fake poster, and the local
  `func start` run is unverified. The container, its
  `/sku` partition key and the app settings (Cosmos and
  notify) still have to be created at deployment time
  (day 5).

## Running it locally

Needs Python 3.12 and Azure Functions Core Tools (`func`):

```bash
cp local.settings.json.example local.settings.json
pip install -r requirements.txt
func start
```

With the example settings as-is (every `COSMOS_*` value
blank) the app runs on the in-memory store and logs the
warning. To run against a real Cosmos account, fill in
`COSMOS_ENDPOINT` and `COSMOS_KEY` in `local.settings.json`
(and `COSMOS_DATABASE` / `COSMOS_CONTAINER` if the defaults
`pharmacy-stock` / `stock-alerts` do not match), with the
database and a `/sku`-partitioned container created first.
Filling in only some of them fails at startup on purpose.

```bash
curl -X POST http://localhost:7071/api/RecordStock \
  -H "Content-Type: application/json" \
  -d '{"sku":"PARA-500-24","name":"Paracetamol 500mg 24 pack",
       "quantity_on_hand":6,"reorder_point":10,
       "reorder_quantity":48,"supplier":"Example Wholesaler"}'
# 201 {"record": {..., "status": "low"}, "created": true}

# After the timer has run (or with alerts stored), read the
# morning list back -- grouped JSON, one supplier, or text:
curl "http://localhost:7071/api/OrderList"
curl "http://localhost:7071/api/OrderList?supplier=Example%20Wholesaler"
curl "http://localhost:7071/api/OrderList?format=text"
```

With the example settings as-is (every `NOTIFY_*` value
blank) the staff summary goes to the function log only. To
post it to a real webhook, set `NOTIFY_CHANNEL=webhook` and
`NOTIFY_WEBHOOK_URL` to an `https://` URL in
`local.settings.json`; setting only one of them fails on
purpose.

`WEBSITE_TIME_ZONE=Australia/Sydney` in the settings is what
makes the timer schedule (`0 30 7 * * 1-6` in
`CheckLowStock/function.json`) mean 07:30 Sydney time rather
than 07:30 UTC -- the same setting the booking reminders
case (02) relies on. Never commit `local.settings.json`; it
holds secrets once real settings land in it.

Tests need no Azure and no settings:

```bash
pip install -r requirements-dev.txt
python -m pytest tests -q
```

## Build plan

- **Day 1 (2026-12-19):** scaffold,
  `RecordStock` HTTP trigger, `CheckLowStock` timer trigger
  (07:30 Sydney, Mon-Sat), validation + status + suggested
  order rules in `shared/stock.py`, in-memory store seam in
  `shared/store.py` with idempotent alert records, local
  tests.
- **Day 2 (2026-12-20):** stock and alert
  records persist in Cosmos DB (partition `/sku`) behind
  the same store interface, so counts and the
  duplicate-alert guarantee survive restarts and scale-out;
  partial Cosmos configuration fails loudly instead of
  falling back to memory.
- **Day 3 (2026-12-21, this commit):** morning order list
  endpoint (`GET /api/OrderList`, function auth, worst
  first, grouped and filterable by supplier, past days and
  plain-text format) plus a staff notification summary
  built from the day's alerts, sent once per morning
  through a log-by-default sender seam with an https
  webhook channel behind settings.
- **Day 4:** alert lifecycle -- acknowledge / ordered /
  resolved states, so a line already on order stops
  re-alerting, and a resolved line that drops again can
  raise a fresh alert the same day.
- **Day 5:** deployment guide, worked cost at pharmacy
  volume, deploy-time config validation and a pre-deploy
  smoke check, following the pattern of the finished cases.
  **Case finished 5 of 5.**

## Notes

- Function auth on `RecordStock`: stock levels are the
  pharmacy's business, not a public feed.
- The example supplier and product names in this README and
  the tests are illustrative, not a real pharmacy's data.
- Never commit `local.settings.json` -- it holds secrets,
  including `COSMOS_KEY` once it is filled in.
