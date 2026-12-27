# Deploying the bakery wholesale orders (Day 5 — case finished)

Everything in this case was built and tested locally. This
guide is the last step: put the five functions on Azure, wire
the settings, and prove the first real order day travels the
whole path — cafe order before the 14:00 cutoff, 12:00
reminder, 15:00 bake sheet to the bakers. Nothing here was run
against a real Azure subscription in this environment — the
commands below are the deployment, not a record of one. Read
the [honest limits](#honest-limits) at the bottom before
promising anyone a date.

## Before you start

- An Azure subscription, and the Azure CLI (`az`) signed in
  (`az login`).
- Azure Functions Core Tools (`func`), Python 3.12.
- A notification destination if the bakers and cafes are to be
  notified rather than reading the function log: an
  `https://` webhook URL for a chat or ticketing tool the
  bakery already uses. Without one the deploy still works, but
  the bake sheet and reminders go to the function log only —
  the smoke check warns about exactly that. Note the webhook
  receives both kinds of message (`bake_sheet` with `to: null`,
  `cutoff_reminder` addressed to the cafe's contact email), so
  the receiving end must route reminders onward; there is no
  email provider wired up in this case.
- One test cafe the bakers recognise as a test (for example
  "Deploy Test Cafe"), so the first bake sheet is not mistaken
  for a real bake. Note there is no delete: a test order can be
  cancelled before cutoff (`DELETE /api/Order/{id}`), which
  keeps it off the sheet but leaves the cancelled record in
  the container. Use a real cafe's first real order instead if
  a leftover test record is not acceptable.

Names below are suggestions, not requirements — pick names
that fit the bakery's resource group conventions and use them
consistently.

| Resource | Suggested name |
|---|---|
| Resource group | `bakery-orders-rg` |
| Region | `australiaeast` (Sydney — the bakery and its order data stay in one region) |
| Storage account | `bakeryordersst` (lowercase, globally unique) — the Functions runtime and the timers' schedule state |
| Cosmos DB account | `bakery-cosmos` (serverless) |
| Cosmos database / container | `bakery-orders` / `orders`, partition key `/delivery_date` |
| Function App | `bakery-orders-func` |

## Step 1 — check the code first

From the case folder, with a `local.settings.json` copied
from the example and filled in with the real values:

```bash
python -m pytest tests/ -q        # no Azure needed
python scripts/smoke_check.py     # config gate + offline end-to-end dry run
```

Both must pass. The smoke check loads `local.settings.json`,
validates every setting at once (`shared/config.py`), and runs
synthetic cafe orders through last week's order → 12:00 cutoff
reminder (captured, never sent) → today's orders → duplicate
retry → amend before cutoff → 15:00 bake sheet sent once, not
again on a re-run → order lookup, offline — it stores nothing
real and calls no webhook. It is deliberately stricter than
running locally: emulator storage, missing or placeholder
Cosmos settings, a half-configured notify channel, or a time
zone other than `Australia/Sydney` fail it, because a deploy
with those values would hold orders in process memory, notify
nobody, or fire the 12:00 reminder after the cutoff it exists
to beat. A settings file copied from the `.example` template
and not filled in is expected to fail. A `WARN` line about
log-only notification does not fail the check, but read it: it
means the bakers get no sheet until the webhook settings land.
If either command fails, fix the settings and re-run; do not
publish a failing build and debug it in Azure.

## Step 2 — create the resources

```bash
RG=bakery-orders-rg
LOC=australiaeast

az group create --name $RG --location $LOC

# Storage account — the Functions runtime needs it, and the
# timer triggers keep their schedule state in it, so the case
# adds no separate storage resource or secret.
az storage account create --name bakeryordersst \
  --resource-group $RG --location $LOC \
  --sku Standard_LRS --kind StorageV2

# Cosmos DB, serverless. The database and container are
# created here, once: the code deliberately does not create
# them per cold start, so a typo in a setting fails loudly
# instead of silently creating an empty container the bake
# sheet would read as "no orders today". Partition
# /delivery_date: the bake sheet and the reminder comparison
# each read one delivery day, so both are single-partition
# queries, and id + delivery date is a point read.
az cosmosdb create --name bakery-cosmos \
  --resource-group $RG --locations regionName=$LOC failoverPriority=0 \
  --capabilities EnableServerless

az cosmosdb sql database create --account-name bakery-cosmos \
  --resource-group $RG --name bakery-orders

az cosmosdb sql container create --account-name bakery-cosmos \
  --resource-group $RG --database-name bakery-orders \
  --name orders --partition-key-path /delivery_date

# Function App — Consumption plan, Linux, Python 3.12.
az functionapp create --name bakery-orders-func \
  --resource-group $RG --consumption-plan-location $LOC \
  --runtime python --runtime-version 3.12 \
  --functions-version 4 --os-type linux \
  --storage-account bakeryordersst
```

## Step 3 — set the app settings

Every setting the code reads, in one place. Copy the values
from the portal — never type a key from memory, and never
commit them. These are exactly the settings
`shared/config.py` validates, so the smoke check passing
locally with the same values is the rehearsal for this step.

```bash
APP=bakery-orders-func

az functionapp config appsettings set --name $APP --resource-group $RG \
  --settings \
    FUNCTIONS_WORKER_RUNTIME="python" \
    COSMOS_ENDPOINT="https://bakery-cosmos.documents.azure.com:443/" \
    COSMOS_KEY="<key from the Cosmos DB portal blade>" \
    COSMOS_DATABASE="bakery-orders" \
    COSMOS_CONTAINER="orders" \
    WEBSITE_TIME_ZONE="Australia/Sydney" \
    NOTIFY_CHANNEL="webhook" \
    NOTIFY_WEBHOOK_URL="<https bakery webhook url>"
```

`AzureWebJobsStorage` is set by `az functionapp create` from
the storage account — do not overwrite it by hand. Check it
exists (`az functionapp config appsettings list`) rather than
assuming.

| Setting | Required? | Where it comes from |
|---|---|---|
| `AzureWebJobsStorage` | Yes | Set by function-app creation; the timers' schedule state lives here |
| `FUNCTIONS_WORKER_RUNTIME` | Yes | `python` |
| `COSMOS_ENDPOINT` | Yes | Cosmos DB account → Keys → URI |
| `COSMOS_KEY` | Yes | Cosmos DB account → Keys → Primary key |
| `COSMOS_DATABASE` | Yes | `bakery-orders` (Step 2) — all four Cosmos settings together, or the code refuses to start |
| `COSMOS_CONTAINER` | Yes | `orders` (Step 2), same reasoning |
| `WEBSITE_TIME_ZONE` | Yes | `Australia/Sydney` — this is what makes the timer schedules (`0 0 12 * * 1-6`, `0 0 15 * * 1-6`) mean 12:00 and 15:00 Sydney, Monday to Saturday, instead of 12:00 and 15:00 UTC |
| `NOTIFY_CHANNEL` | For notification | `webhook`. Omit both `NOTIFY_*` settings (or set `log`) only if someone relays the bake sheet from the function log every day |
| `NOTIFY_WEBHOOK_URL` | With `webhook` | The bakery chat/ticketing webhook, `https://` only. Treat it as a secret: webhook URLs commonly carry a token in the path |

Three settings deserve a second look before publishing:

- **All four Cosmos settings, or the deploy is wrong.** With
  none of them, the store falls back to in-memory with a log
  warning — fine on a laptop, silent data loss in Azure, and
  the 15:00 bake sheet could read an empty store. With some
  of them, the code raises naming the missing ones. The smoke
  check rejects both shapes before publish; do not bypass it.
- **The time zone is part of the feature.** The reminder must
  land before the 14:00 cutoff and the sheet an hour after
  it. `WEBSITE_TIME_ZONE` wrong or missing does not break the
  deploy — it just moves both messages to the wrong hour,
  which is worse, because nobody notices until a cafe misses
  cutoff. The smoke check requires `Australia/Sydney`
  exactly.
- **The HTTP endpoints use function auth, so a cafe-facing
  page cannot call them directly** — a function key embedded
  in a web page is a published key, and every cafe would share
  it. If cafes get an ordering page, put a small server-side
  proxy (the page's own backend, or API Management) in front
  that holds the key. Note the `contact_email` check on
  `ChangeOrder` is an accident guard, not authentication;
  per-cafe accounts or signed links belong with that proxy or
  real deployment auth, not with this case.

## Step 4 — publish

```bash
cd "06 - Functions-BakeryWholesaleOrders"
func azure functionapp publish bakery-orders-func --python
```

Then confirm the deployment landed:

```bash
az functionapp function list --name bakery-orders-func \
  --resource-group $RG --output table
# Expect five rows: SubmitOrder, GetOrder, ChangeOrder,
# BakeSheet, CutoffReminder.
```

## Step 5 — verify live (in this order)

Do not declare the deploy done until each of these passes.
The timers only fire at 12:00 and 15:00 Sydney, Monday to
Saturday, so steps 4–5 are proved on the first order day
after publishing — deploy the day before and check before
cutoff, rather than declaring success on publish day. Pick a
delivery date whose cutoff is still ahead (tomorrow, or
Monday when testing on Saturday).

1. **The host starts clean.** In Application Insights (or
   `az webapp log tail`), confirm the host started with no
   configuration or binding errors, and no in-memory-store
   warning — that warning means the Cosmos settings did not
   land and orders would vanish on restart.
2. **Place a test order.** With the function key (portal →
   SubmitOrder → Function Keys, or `az functionapp keys
   list`):
   ```bash
   curl -X POST "https://bakery-orders-func.azurewebsites.net/api/SubmitOrder?code=<function key>" \
     -H "Content-Type: application/json" \
     -d '{"cafe_name":"Deploy Test Cafe",
          "contact_email":"orders@deploytest.example",
          "suburb":"Newtown",
          "delivery_date":"<next delivery date>",
          "items":[{"sku":"SD-800","quantity":10},
                   {"sku":"CR-060","quantity":12}],
          "idempotency_key":"deploy-test-<delivery date>"}'
   ```
   Expect `201` with the priced confirmation, its `id`, and
   GST-inclusive totals in cents. Repeat the same request:
   expect `200`, the same order, not a second one.
3. **Read it back, then change it.** `GET
   /api/Order/{id}?delivery_date=<date>&code=<function key>`
   returns the confirmation; the wrong `delivery_date`
   returns `404`. Then `PATCH` the same route with the
   contact email and a larger croissant quantity: expect
   `200`, a repriced total and `version` bumped. If the test
   order should not be baked, `DELETE` it now (same route,
   contact email in the body) and confirm the cancellation —
   it stays stored as `status="cancelled"` and off the sheet.
4. **The first reminder fires once, before cutoff.** At 12:00
   Sydney on the next Monday–Saturday, cafes that ordered for
   the same delivery day last week and have not ordered yet
   get one reminder each through the webhook (or, on log-only
   notification, the reminder is in the function log and this
   step is where that choice stops being abstract). One
   reminder per cafe, not one per timer firing.
5. **The first bake sheet reaches the bakers.** At 15:00
   Sydney, after cutoff, the webhook receives one plain-text
   sheet — bake list first, packing list by delivery run —
   naming the day's confirmed orders (an empty day still
   sends "no orders"). The totals must match the confirmations
   from step 2, including any amendment from step 3, and a
   cancelled test order must not appear.

Only after step 5 has put a correct sheet in front of the
bakers at 15:00 is the case verified live. Until then it is
deployed, not proven.

## Cost — worked from this case's own numbers

Assumptions, stated plainly so the bakery can substitute its
own: **40 cafes, about 30 orders a day, 6 delivery days a
week**, so about **780 orders a month**, each read back or
changed about once in four times (~200 lookups/changes), plus
**26 reminder runs and 26 bake-sheet runs** — roughly
**1,050 function executions a month**. About **10 reminders a
day** go out on top of the daily sheet. Nothing here is a
quoted price — rates, free grants and currency are labelled
assumptions; check the current rates in the Azure pricing
calculator before promising a number to anyone.

| Piece | Volume (per month) | How it is billed | Cost |
|---|---|---|---|
| Function executions | ~1,050 (orders, lookups, changes, two timers) | Consumption plan: first 1,000,000 executions free (assumed grant) | $0 |
| Function GB-seconds | ~550 GB-s (short runs at 512 MB, ~1 s each assumed) | First 400,000 GB-s free (assumed grant) | $0 |
| Cosmos DB (serverless) | ~80,000 RU assumed (an idempotency query + create per order, point reads/writes per lookup and change, two single-partition reads a day for the reminder and sheet, one claim document per message) | $0.25 per million RU (assumed rate) | ~$0.02 |
| Cosmos DB storage | ~780 order documents a month plus notification claims, well under 1 GB in the first year | $0.25 per GB (assumed rate) | ~$0.03 |
| Storage account | Timer schedule state and runtime bookkeeping, kilobytes | Per-GB and per-transaction, fractions of a cent at assumed rates | ~$0.00 |
| Application Insights | A few log lines per execution (kilobytes) | First 5 GB ingestion free per month (assumed grant) | $0 |

There is no per-message charge — the bake sheet and reminders
are webhook posts to a tool the bakery already pays for (that
tool's own cost, if any, is outside Azure and not counted
here) — so the whole case costs **about five to ten cents a
month, effectively $0**, at bakery volume. Ten times the
orders is still ~10,500 executions (still inside the assumed
free grant) and roughly ten times the RU (~$0.20 at the
assumed rate). The cost lever, if there ever is one, is the
per-submission idempotency query across partitions: trivial
at dozens of orders a day, and the first thing to revisit
alongside a TTL/archive policy for old delivery days if the
bakery grows by orders of magnitude — see the honest limits.

## Cleanup

Delete the whole deployment in one command when the case is
done. Everything this case created lives in its own resource
group, so nothing shared is at risk:

```bash
az group delete --name bakery-orders-rg --yes
```

Locally, never commit `local.settings.json` — the Cosmos DB
key and the webhook URL live there. The `.example` file is
the template.

## Honest limits

- **No real Azure deploy was run from this environment.**
  The commands above are written from the Functions v4 /
  Consumption-plan shape this case was built against, and the
  code paths they exercise were tested locally — but no
  resource group, function app, or Cosmos container was
  created here, no real webhook was posted to, and no real
  12:00 reminder or 15:00 bake sheet has fired. Step 5, on
  the first real order day, is still the proof.
- **The local `func start` run is still unverified.** The
  tests and the smoke check pass locally, but no function
  host was started in this environment, so trigger bindings
  and the `WEBSITE_TIME_ZONE` behaviour are verified by
  reading `function.json`, not by a running host.
- **No real message has been sent.** The webhook sender is
  proven against an injected poster; whether the bakery's
  chat tool accepts the payload and routes reminders to cafes
  is a deployment question. There is no email provider —
  choosing one, and whose domain sends the mail, is still
  open.
- **A failed send is not retried.** Sends are claimed before
  they are sent, so a webhook outage at 15:00 means the
  bakers must read the sheet from the function log that day.
  The log is the fallback; make sure the bakers know it
  exists.
- **The contact-email check is not authentication.** Anyone
  with the function key, an order id, its delivery date and
  the cafe's email can change that order. Per-cafe accounts
  or signed links belong with the server-side proxy described
  in Step 3.
- **Cafe identity is free text.** Reminders match on cafe
  name, case-insensitively: a renamed cafe looks new and two
  cafes sharing a name look like one. A cafe id belongs with
  real accounts.
- **The catalogue, prices and delivery suburbs are fixed in
  code**, and order history is never archived or deleted. At
  bakery volume both are fine; a price change is a deploy,
  and a TTL/archive policy is the known next step before
  warehouse volume.
- **The Cosmos key sits in app settings.** That matches the
  other cases in this collection and keeps the deploy simple;
  managed identity with Cosmos RBAC would remove the stored
  key and is the natural hardening step for a real bakery.
