# Deploying the patient intake queue (Day 5 — case finished)

Everything in this case was built and tested locally. This
guide is the last step: put the five functions on Azure, wire
the settings, and prove the first real enquiry travels the
whole path — form, queue, triage, callback list. Nothing here
was run against a real Azure subscription in this environment
— the commands below are the deployment, not a record of one.
Read the [honest limits](#honest-limits) at the bottom before
promising anyone a date.

## Before you start

- An Azure subscription, and the Azure CLI (`az`) signed in
  (`az login`).
- Azure Functions Core Tools (`func`), Python 3.12.
- The clinic's own mobile number, for the first real enquiry —
  it should land on the callback list, and the desk should ring
  it, before any patient does.

Names below are suggestions, not requirements — pick names
that fit the clinic's resource group conventions and use them
consistently. This case is built to share the Cosmos DB account
and `physio` database with cases 02–03, in its own container.

| Resource | Suggested name |
|---|---|
| Resource group | `physio-intake-rg` |
| Region | `australiaeast` (Sydney — the clinic, the patients, and the data stay in one region) |
| Storage account | `physiointakest` (lowercase, globally unique) — holds the `patient-intake` queue |
| Cosmos DB account | `physio-cosmos` (shared with cases 02–03) |
| Function App | `physio-intake-func` |

## Step 1 — check the code first

From the case folder, with a `local.settings.json` copied
from the example and filled in with the real values:

```bash
python -m pytest tests/ -q        # no Azure needed
python scripts/smoke_check.py     # config gate + offline end-to-end dry run
```

Both must pass. The smoke check loads `local.settings.json`,
validates every setting at once (`shared/config.py`), and runs
synthetic enquiries through validate → queue envelope →
triage → duplicate check → callback list → poison diagnosis,
offline — it enqueues nothing and stores nothing real. It is
deliberately stricter than running locally: Azurite storage,
missing or placeholder Cosmos settings, or the wrong time
zone fail it, because a deploy with those values would either
have no queue or quietly hold patient enquiries in process
memory. A settings file copied from the `.example` template
and not filled in is expected to fail. If either command
fails, fix the settings and re-run; do not publish a failing
build and debug it in Azure.

## Step 2 — create the resources

```bash
RG=physio-intake-rg
LOC=australiaeast

az group create --name $RG --location $LOC

# Storage account — this one is load-bearing twice: the
# Functions runtime needs it, and the patient-intake queue
# lives in it (the queue connection is AzureWebJobsStorage,
# so the case adds no separate queue resource or secret).
# The queue itself is created by the runtime on first use;
# patient-intake-poison is created the first time a message
# exhausts its retries.
az storage account create --name physiointakest \
  --resource-group $RG --location $LOC \
  --sku Standard_LRS --kind StorageV2

# Cosmos DB, serverless — skip the account/database creates
# if cases 02-03 already made them; the container is this
# case's own. Partition /phone: the duplicate check reads one
# patient's enquiries as a single-partition query.
az cosmosdb create --name physio-cosmos \
  --resource-group $RG --locations regionName=$LOC failoverPriority=0 \
  --capabilities EnableServerless

az cosmosdb sql database create --account-name physio-cosmos \
  --resource-group $RG --name physio

az cosmosdb sql container create --account-name physio-cosmos \
  --resource-group $RG --database-name physio \
  --name patient-intakes --partition-key-path /phone

# Function App — Consumption plan, Linux, Python 3.12.
az functionapp create --name physio-intake-func \
  --resource-group $RG --consumption-plan-location $LOC \
  --runtime python --runtime-version 3.12 \
  --functions-version 4 --os-type linux \
  --storage-account physiointakest
```

## Step 3 — set the app settings

Every setting the code reads, in one place. Copy the values
from the portal — never type a key from memory, and never
commit them. These are exactly the settings
`shared/config.py` validates, so the smoke check passing
locally with the same values is the rehearsal for this step.

```bash
APP=physio-intake-func

az functionapp config appsettings set --name $APP --resource-group $RG \
  --settings \
    FUNCTIONS_WORKER_RUNTIME="python" \
    COSMOS_ENDPOINT="https://physio-cosmos.documents.azure.com:443/" \
    COSMOS_KEY="<key from the Cosmos DB portal blade>" \
    COSMOS_DATABASE="physio" \
    COSMOS_CONTAINER="patient-intakes" \
    WEBSITE_TIME_ZONE="Australia/Sydney"
```

`AzureWebJobsStorage` is set by `az functionapp create` from
the storage account — do not overwrite it by hand. Check it
exists (`az functionapp config appsettings list`) rather than
assuming.

| Setting | Required? | Where it comes from |
|---|---|---|
| `AzureWebJobsStorage` | Yes | Set by function-app creation; the queue lives here |
| `FUNCTIONS_WORKER_RUNTIME` | Yes | `python` |
| `COSMOS_ENDPOINT` | Yes | Cosmos DB account → Keys → URI |
| `COSMOS_KEY` | Yes | Cosmos DB account → Keys → Primary key |
| `COSMOS_DATABASE` | Yes | `physio` (Step 2) |
| `COSMOS_CONTAINER` | Yes | `patient-intakes` (Step 2) |
| `WEBSITE_TIME_ZONE` | Yes | `Australia/Sydney` — keeps host logs and any future timer on the clinic's clock; callback-by times are computed in Sydney time in code |

Two settings deserve a second look before publishing:

- **All four Cosmos settings, or the deploy is wrong.** With
  none of them, the store falls back to in-memory with a log
  warning — fine on a laptop, silent data loss in Azure. With
  some of them, the code raises naming the missing ones. The
  smoke check rejects both shapes before publish; do not
  bypass it.
- **`SubmitIntake` uses function auth, so the website form
  cannot call it directly from the browser** — a function key
  embedded in a web page is a published key. Put a small
  server-side proxy (the website's own backend, or API
  Management) in front that holds the key, or change the auth
  level deliberately with rate limiting and abuse controls in
  front. The desk endpoints (`CallbackList`, `IntakeStatus`,
  `PoisonReport`) keep function auth either way: they name
  patients and phone numbers.

## Step 4 — publish

```bash
cd "04 - Functions-PatientIntakeQueue"
func azure functionapp publish physio-intake-func --python
```

Then confirm the deployment landed:

```bash
az functionapp function list --name physio-intake-func \
  --resource-group $RG --output table
# Expect five rows: SubmitIntake, ProcessIntake, IntakeStatus,
# CallbackList, PoisonReport.
```

## Step 5 — verify live (in this order)

Do not declare the deploy done until each of these passes.
Use the clinic's own mobile number throughout — no patient
data in a test.

1. **The host starts clean.** In Application Insights (or
   `az webapp log tail`), confirm the host started with no
   configuration or binding errors, and no "held in memory
   only" warning — that warning means the Cosmos settings did
   not land.
2. **Submit an enquiry.** With the function key (portal →
   SubmitIntake → Function Keys, or `az functionapp keys
   list`):
   ```bash
   curl -X POST "https://physio-intake-func.azurewebsites.net/api/SubmitIntake?code=<function key>" \
     -H "Content-Type: application/json" \
     -d '{"name":"Clinic Test","phone":"<clinic mobile>",
          "reason":"Deploy check, sore shoulder","pain_score":4,
          "preferred_days":["mon"],"consent":true}'
   ```
   Expect `202` with an `intake_id` and status `queued` —
   immediately, because the queue, not the processing, is what
   the patient waits for.
3. **It lands on the callback list.** Within a minute,
   `GET /api/CallbackList?code=<function key>` shows the test
   enquiry with its priority and callback-by time, and
   `GET /api/IntakeStatus/{intake_id}` returns the same record.
   A 404 from IntakeStatus in the first seconds means "not
   processed yet", not "lost".
4. **Submit it again, identically.** The second enquiry is
   stored marked `duplicate` pointing at the first, and the
   callback list still shows one entry. That is the double-tap
   protection working live.
5. **Check the poison report.** `GET /api/PoisonReport`
   returns an empty list with `action_required: false` (the
   poison queue may not exist yet — empty is healthy). Then
   decide who looks at it and how often: a poison queue nobody
   checks is a slower way to lose an enquiry, so put the check
   on the desk's weekly list, or alert on it, before go-live.

Only after step 3 has put the clinic's own number on the
callback list is the case verified live. Until then it is
deployed, not proven.

## Cost — worked from this case's own numbers

Assumptions, stated plainly so the clinic can substitute its
own: **15 new-patient enquiries a day, 6 days a week** (a
busy website form for one clinic), so about **390 enquiries a
month**. Each enquiry is two executions (submit, process),
three queue transactions (put, get, delete), one duplicate
check and one upsert; the desk reads the callback list a few
times a day. Nothing here is a quoted price — check the
current rates in the Azure pricing calculator before
promising a number to anyone.

| Piece | Volume (per month) | How it is billed | Cost |
|---|---|---|---|
| Function executions | ~1,200 (780 submit/process + desk reads) | Consumption plan: first 1,000,000 executions free | $0 |
| Function GB-seconds | ~1,000 GB-s (short runs at 512 MB) | First 400,000 GB-s free | $0 |
| Storage Queue transactions | ~1,200 (put/get/delete per enquiry, plus retries) | Per 10,000 transactions, fractions of a cent at assumed rates | ~$0.00 |
| Cosmos DB (serverless) | ~20,000 RU (duplicate check + upsert per enquiry, callback-list reads) | $0.25 per million RU (assumed rate) | ~$0.01 |
| Cosmos DB storage | A few hundred small documents, well under 1 GB | $0.25 per GB (assumed rate) | ~$0.00 |
| Application Insights | A few log lines per enquiry (kilobytes) | First 5 GB ingestion free per month | $0 |

There is no per-message charge like the reminders case's SMS,
so the whole case costs **about a cent a month, effectively
$0**, at clinic volume — and the queue is what makes that
safe: a burst of enquiries after a radio mention costs the
same per enquiry and simply drains over the following minutes
instead of failing. Ten times the enquiries is still ~12,000
executions (still free) and ~200,000 RU (~$0.05 at the assumed
rate). The cost lever, if there ever is one, is enquiry
volume, not infrastructure — and no enquiry should ever be
turned away to save a cent.

## Cleanup

Delete the whole deployment in one command when the case is
done — but note the Cosmos DB account is shared with cases
02–03, so delete only this case's container if those are
still running:

```bash
az cosmosdb sql container delete --account-name physio-cosmos \
  --resource-group $RG --database-name physio \
  --name patient-intakes --yes
az group delete --name physio-intake-rg --yes   # only if nothing shared remains
```

Locally, never commit `local.settings.json` — the Cosmos DB
key lives there. The `.example` file is the template.

## Honest limits

- **No real Azure deploy was run from this environment.**
  The commands above are written from the Functions v4 /
  Consumption-plan shape this case was built against, and the
  code paths they exercise were tested locally — but no
  resource group, function app, queue, or Cosmos container
  was created here, and no real enquiry has travelled the
  path. Step 5, with the clinic's own number, is still the
  proof.
- **The local `func start` run is still unverified.** The
  tests and the smoke check pass locally, but no function
  host was started in this environment, so trigger bindings
  are verified by reading `function.json`, not by a running
  host.
- **The website form still needs a server-side proxy** (Step
  3): `SubmitIntake` requires a function key, and a key in
  browser code is public. Wiring the real form, with rate
  limiting and abuse controls, is the natural next step after
  deployment.
- **Triage is routing, not diagnosis**, and the escalation
  word list is a front-desk heuristic, not a clinical screen.
  A practitioner should review the list and the callback
  windows before patients rely on them.
