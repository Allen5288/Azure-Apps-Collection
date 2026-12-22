# Deploying the pharmacy stock alerts (Day 5 — case finished)

Everything in this case was built and tested locally. This
guide is the last step: put the four functions on Azure, wire
the settings, and prove the first real morning check travels
the whole path — shelf count, 07:30 timer, order list, staff
notification, lifecycle. Nothing here was run against a real
Azure subscription in this environment — the commands below
are the deployment, not a record of one. Read the
[honest limits](#honest-limits) at the bottom before promising
anyone a date.

## Before you start

- An Azure subscription, and the Azure CLI (`az`) signed in
  (`az login`).
- Azure Functions Core Tools (`func`), Python 3.12.
- A staff notification destination if staff are to be notified
  rather than reading the order list by habit: an `https://`
  webhook URL for a chat or ticketing tool the pharmacy
  already uses. Without one the deploy still works, but the
  morning summary goes to the function log only — the smoke
  check warns about exactly that.
- One test line staff recognise as a test (for example SKU
  `TEST-DEPLOY-1`), so the first alert is not mistaken for a
  real order. Note there is no delete endpoint: the test stock
  record stays in the container afterwards, restocked to a
  healthy count so it stops alerting. Use a real line staff
  are about to order instead if a leftover test record is not
  acceptable.

Names below are suggestions, not requirements — pick names
that fit the pharmacy's resource group conventions and use
them consistently.

| Resource | Suggested name |
|---|---|
| Resource group | `pharmacy-stock-rg` |
| Region | `australiaeast` (Sydney — the pharmacy and its stock data stay in one region) |
| Storage account | `pharmacystockst` (lowercase, globally unique) — the Functions runtime and the timer's schedule state |
| Cosmos DB account | `pharmacy-cosmos` (serverless) |
| Cosmos database / container | `pharmacy-stock` / `stock-alerts`, partition key `/sku` |
| Function App | `pharmacy-stock-func` |

## Step 1 — check the code first

From the case folder, with a `local.settings.json` copied
from the example and filled in with the real values:

```bash
python -m pytest tests/ -q        # no Azure needed
python scripts/smoke_check.py     # config gate + offline end-to-end dry run
```

Both must pass. The smoke check loads `local.settings.json`,
validates every setting at once (`shared/config.py`), and runs
synthetic shelf counts through validate → store → morning
check → order list → notification (captured, never sent) →
acknowledge/ordered → next-morning suppression → restock
auto-resolve, offline — it stores nothing real and calls no
webhook. It is deliberately stricter than running locally:
emulator storage, missing or placeholder Cosmos settings, a
half-configured notify channel, or a time zone other than
`Australia/Sydney` fail it, because a deploy with those values
would hold counts in process memory, notify nobody, or fire
the 07:30 timer at 07:30 somewhere else. A settings file
copied from the `.example` template and not filled in is
expected to fail. A `WARN` line about log-only notification
does not fail the check, but read it: it means no staff member
is notified until the webhook settings land. If either command
fails, fix the settings and re-run; do not publish a failing
build and debug it in Azure.

## Step 2 — create the resources

```bash
RG=pharmacy-stock-rg
LOC=australiaeast

az group create --name $RG --location $LOC

# Storage account — the Functions runtime needs it, and the
# timer trigger keeps its schedule state in it, so the case
# adds no separate storage resource or secret.
az storage account create --name pharmacystockst \
  --resource-group $RG --location $LOC \
  --sku Standard_LRS --kind StorageV2

# Cosmos DB, serverless. The database and container are
# created here, once: the code deliberately does not create
# them per cold start, so a typo in a setting fails loudly
# instead of silently creating an empty container the morning
# check would read as "nothing low". Partition /sku: a stock
# line and its alerts share one logical partition, so fetching
# one alert is a point read, not a cross-partition query.
az cosmosdb create --name pharmacy-cosmos \
  --resource-group $RG --locations regionName=$LOC failoverPriority=0 \
  --capabilities EnableServerless

az cosmosdb sql database create --account-name pharmacy-cosmos \
  --resource-group $RG --name pharmacy-stock

az cosmosdb sql container create --account-name pharmacy-cosmos \
  --resource-group $RG --database-name pharmacy-stock \
  --name stock-alerts --partition-key-path /sku

# Function App — Consumption plan, Linux, Python 3.12.
az functionapp create --name pharmacy-stock-func \
  --resource-group $RG --consumption-plan-location $LOC \
  --runtime python --runtime-version 3.12 \
  --functions-version 4 --os-type linux \
  --storage-account pharmacystockst
```

## Step 3 — set the app settings

Every setting the code reads, in one place. Copy the values
from the portal — never type a key from memory, and never
commit them. These are exactly the settings
`shared/config.py` validates, so the smoke check passing
locally with the same values is the rehearsal for this step.

```bash
APP=pharmacy-stock-func

az functionapp config appsettings set --name $APP --resource-group $RG \
  --settings \
    FUNCTIONS_WORKER_RUNTIME="python" \
    COSMOS_ENDPOINT="https://pharmacy-cosmos.documents.azure.com:443/" \
    COSMOS_KEY="<key from the Cosmos DB portal blade>" \
    COSMOS_DATABASE="pharmacy-stock" \
    COSMOS_CONTAINER="stock-alerts" \
    WEBSITE_TIME_ZONE="Australia/Sydney" \
    NOTIFY_CHANNEL="webhook" \
    NOTIFY_WEBHOOK_URL="<https staff webhook url>"
```

`AzureWebJobsStorage` is set by `az functionapp create` from
the storage account — do not overwrite it by hand. Check it
exists (`az functionapp config appsettings list`) rather than
assuming.

| Setting | Required? | Where it comes from |
|---|---|---|
| `AzureWebJobsStorage` | Yes | Set by function-app creation; the timer's schedule state lives here |
| `FUNCTIONS_WORKER_RUNTIME` | Yes | `python` |
| `COSMOS_ENDPOINT` | Yes | Cosmos DB account → Keys → URI |
| `COSMOS_KEY` | Yes | Cosmos DB account → Keys → Primary key |
| `COSMOS_DATABASE` | Yes at deploy | `pharmacy-stock` (Step 2). The runtime has this as a default; the deploy gate still requires it set, so the database created and the database read are compared once by a human |
| `COSMOS_CONTAINER` | Yes at deploy | `stock-alerts` (Step 2), same reasoning |
| `WEBSITE_TIME_ZONE` | Yes | `Australia/Sydney` — this is what makes the timer schedule (`0 30 7 * * 1-6`) mean 07:30 Sydney, Monday to Saturday, instead of 07:30 UTC |
| `NOTIFY_CHANNEL` | For staff notification | `webhook`. Omit both `NOTIFY_*` settings (or set `log`) only if someone reads `GET /api/OrderList` every morning by habit |
| `NOTIFY_WEBHOOK_URL` | With `webhook` | The staff chat/ticketing webhook, `https://` only. Treat it as a secret: webhook URLs commonly carry a token in the path |

Three settings deserve a second look before publishing:

- **All four Cosmos settings, or the deploy is wrong.** With
  none of them, the store falls back to in-memory with a log
  warning — fine on a laptop, silent data loss in Azure.
  With some of them, the code raises naming the missing ones.
  The smoke check rejects both shapes before publish; do not
  bypass it.
- **The time zone is part of the feature.** The check exists
  so the order can go out with the wholesaler's morning run.
  `WEBSITE_TIME_ZONE` wrong or missing does not break the
  deploy — it just moves the alert to the wrong hour, which
  is worse, because nobody notices until a shelf is empty.
  The smoke check requires `Australia/Sydney` exactly.
- **The HTTP endpoints use function auth, so a browser page
  cannot call them directly** — a function key embedded in a
  web page is a published key. Stock levels are the pharmacy's
  business. If staff get a web page for counts and actions,
  put a small server-side proxy (the page's own backend, or
  API Management) in front that holds the key. Note the
  lifecycle `actor` is free text the caller claims, not an
  authenticated identity; per-staff identity belongs with that
  proxy or real deployment auth, not with this case.

## Step 4 — publish

```bash
cd "05 - Functions-PharmacyStockAlerts"
func azure functionapp publish pharmacy-stock-func --python
```

Then confirm the deployment landed:

```bash
az functionapp function list --name pharmacy-stock-func \
  --resource-group $RG --output table
# Expect four rows: RecordStock, CheckLowStock, OrderList,
# AlertAction.
```

## Step 5 — verify live (in this order)

Do not declare the deploy done until each of these passes.
The timer only fires at 07:30 Sydney, Monday to Saturday, so
steps 4–6 are proved on the first morning after publishing —
deploy the day before and check before opening, rather than
declaring success on publish day.

1. **The host starts clean.** In Application Insights (or
   `az webapp log tail`), confirm the host started with no
   configuration or binding errors, and no in-memory-store
   warning — that warning means the Cosmos settings did not
   land and counts would vanish on restart.
2. **Record a low test count.** With the function key (portal
   → RecordStock → Function Keys, or `az functionapp keys
   list`):
   ```bash
   curl -X POST "https://pharmacy-stock-func.azurewebsites.net/api/RecordStock?code=<function key>" \
     -H "Content-Type: application/json" \
     -d '{"sku":"TEST-DEPLOY-1","name":"Deploy test line",
          "quantity_on_hand":1,"reorder_point":5,
          "reorder_quantity":10,"supplier":"Example Wholesaler"}'
   ```
   Expect `201` with `"status": "low"` in the returned record
   — the status is known immediately, not at the next check.
3. **The order list answers, empty for now.**
   `GET /api/OrderList?code=<function key>` returns `200`
   with zero lines: no alert exists until the timer runs, and
   empty here must mean exactly that, not an error.
4. **The first morning check alerts once.** After 07:30 on
   the next Monday–Saturday, the staff webhook receives one
   summary naming the test line (or, on log-only notification,
   the summary is in the function log and this step is where
   that choice stops being abstract), and
   `GET /api/OrderList` shows the line grouped under its
   supplier. One summary, not one per timer firing.
5. **Act on the alert.** `POST /api/AlertAction` with
   `{"alert_id":"alert-TEST-DEPLOY-1-<check date>",
   "action":"acknowledge","actor":"<your name>"}`, then
   `"action":"ordered"` with an `expected_delivery_date`.
   Expect `200` both times, the audit history growing, and
   the line leaving `GET /api/OrderList` (counted under
   `excluded`). Repeating `ordered` returns `200` with
   `"changed": false` — a double-tap must not error.
6. **Restock resolves it.** `POST /api/RecordStock` for the
   test SKU with a count above the reorder point; the
   response lists the alert under `auto_resolved_alert_ids`,
   and the line does not reappear on the next morning's list.

Only after step 4 has put the test line in front of staff at
07:30 is the case verified live. Until then it is deployed,
not proven.

## Cost — worked from this case's own numbers

Assumptions, stated plainly so the pharmacy can substitute
its own: **600 recorded lines, 100 shelf counts a day, 6 days
a week** (fast-moving lines counted daily, the rest on
rotation), so about **2,600 counts a month**, **26 morning
checks**, the order list read about **4 times a day**, and
about **20 lifecycle actions a day** — roughly **3,300
function executions a month**. About **30 lines a day** are
at or below their reorder point, so about **780 alerts a
month**. Nothing here is a quoted price — rates, free grants
and currency are labelled assumptions; check the current
rates in the Azure pricing calculator before promising a
number to anyone.

| Piece | Volume (per month) | How it is billed | Cost |
|---|---|---|---|
| Function executions | ~3,300 (counts, checks, order-list reads, actions) | Consumption plan: first 1,000,000 executions free (assumed grant) | $0 |
| Function GB-seconds | ~1,700 GB-s (short runs at 512 MB, ~1 s each assumed) | First 400,000 GB-s free (assumed grant) | $0 |
| Cosmos DB (serverless) | ~150,000 RU assumed (a point upsert per count, the morning cross-partition read of the shelf and alert history, one create per alert, point reads/writes per action) | $0.25 per million RU (assumed rate) | ~$0.04 |
| Cosmos DB storage | 600 stock documents plus alert history, well under 1 GB in the first year | $0.25 per GB (assumed rate) | ~$0.03 |
| Storage account | Timer schedule state and runtime bookkeeping, kilobytes | Per-GB and per-transaction, fractions of a cent at assumed rates | ~$0.00 |
| Application Insights | A few log lines per execution (kilobytes) | First 5 GB ingestion free per month (assumed grant) | $0 |

There is no per-message charge — the notification is one
webhook post per morning to a tool the pharmacy already pays
for (that tool's own cost, if any, is outside Azure and not
counted here) — so the whole case costs **about ten cents a
month, effectively $0**, at pharmacy volume. Ten times the
counts is still ~33,000 executions (still inside the assumed
free grant) and roughly ten times the RU (~$0.40 at the
assumed rate). The cost lever, if there ever is one, is the
morning check reading the whole shelf and the full alert
history cross-partition once a day: trivial at hundreds of
lines, and the first thing to revisit (a date-bounded alert
read, an archive/TTL policy) if the catalogue or the history
grows by orders of magnitude — see the honest limits.

## Cleanup

Delete the whole deployment in one command when the case is
done. Everything this case created lives in its own resource
group, so nothing shared is at risk:

```bash
az group delete --name pharmacy-stock-rg --yes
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
  morning check has fired. Step 5, on the first real morning,
  is still the proof.
- **The local `func start` run is still unverified.** The
  tests and the smoke check pass locally, but no function
  host was started in this environment, so trigger bindings
  are verified by reading `function.json`, not by a running
  host.
- **A failed notification send is not retried.** One summary
  per morning is tied to new alerts (or a once-per-day
  escalation) being raised, so a webhook outage at 07:30
  means staff must read `GET /api/OrderList` that day. The
  order list is the fallback; make sure staff know it exists.
- **Lifecycle writes are last-writer-wins on Cosmos.**
  `update_alert` upserts without an etag condition, so two
  staff acting on the same alert in the same second can
  overwrite each other's history entry. Conditional writes
  are the hardening step if the counter gets busier than this
  case's volume.
- **An acknowledged alert suppresses re-alerting without
  escalating.** Escalation watches `open` and overdue
  `ordered` alerts only: a line acknowledged and then
  forgotten stays quiet. The audit history shows who
  acknowledged it; it does not chase them.
- **Actor is a free-text name**, not an authenticated
  identity, and the function key is shared by every caller.
  Per-staff identity belongs with the server-side proxy or
  real deployment auth described in Step 3.
- **Counts are only as fresh as the last post.** There is no
  dispensing-system integration and no expiry-date tracking;
  a line nobody recounts keeps alerting on stale numbers,
  and a line never recorded never alerts at all.
- **The morning check reads the whole shelf and the full
  alert history** with cross-partition queries, and alert
  history is never deleted or archived. At pharmacy volume
  that is a handful of request units; the read grows with
  history, so a date-bounded read or a TTL/archive policy is
  the known next step before warehouse volume.
- **The Cosmos key sits in app settings.** That matches the
  other cases in this collection and keeps the deploy simple;
  managed identity with Cosmos RBAC would remove the stored
  key and is the natural hardening step for a real pharmacy.
