# Deploying the clinic check-in (Day 5 — case finished)

Everything in this case was built and tested locally. This
guide is the last step: put the six functions on Azure, wire
the settings, and prove a real check-in lands on a real
document. Nothing here was run against a real Azure
subscription in this environment — the commands below are the
deployment, not a record of one. Read the
[honest limits](#honest-limits) at the bottom before
promising anyone a date.

## One app or two?

This case shares the reminders case's Cosmos DB account,
database (`physio`) and container (`bookings`) — one document,
one truth is the whole design. It does **not** share its
Function App. Deploy this case as a second Function App in
the same resource group:

- The two codebases are separate folders with separate
  `requirements.txt` files; publishing one over the other
  would replace the reminders functions, not add to them.
- Separate apps mean separate function keys: the front desk's
  check-in key cannot run the reminder timer, and a bad
  publish here cannot take the 17:00 reminders down with it.
- The extra app costs nothing at clinic volume (see Cost) —
  the Consumption plan bills executions, not apps.

## Before you start

- An Azure subscription, and the Azure CLI (`az`) signed in
  (`az login`).
- Azure Functions Core Tools (`func`), Python 3.12.
- The reminders case already deployed (its resource group and
  Cosmos DB account are reused below), or a Cosmos DB account
  with a database `physio` and a container `bookings`
  partitioned by `/phone` — Step 2 creates them if they do
  not exist yet.
- One confirmed booking you are allowed to check in, cancel
  and re-book — the clinic's own test booking, not a patient.

Names below follow the reminders case's guide, so the two
deploys sit side by side:

| Resource | Name |
|---|---|
| Resource group | `physio-reminders-rg` (shared with case 02) |
| Region | `australiaeast` (Sydney — the clinic, the patients, and the data stay in one region) |
| Cosmos DB account | `physio-cosmos` (shared — same `physio` / `bookings`) |
| Storage account | `physiocheckinst` (new, lowercase, globally unique — the Functions runtime needs one per app) |
| Function App | `physio-checkin-func` (new — see "One app or two?") |

## Step 1 — check the code first

From the case folder, with a `local.settings.json` copied
from the example and filled in:

```bash
python -m pytest tests/ -q        # 173 tests, no Azure needed
python scripts/smoke_check.py     # config + offline end-to-end dry run
```

Both must pass. The smoke check loads `local.settings.json`,
validates every setting at once, and runs synthetic bookings
through check-in → day sheet and cancel → waitlist offer →
claim — it never touches Azure, and this case sends no SMS,
so there is nothing in it that can text a real patient. If
either command fails, fix the settings and re-run; do not
publish a failing build and debug it in Azure.

## Step 2 — create the resources

If the reminders case is already deployed, only the storage
account and the Function App are new — skip the group and
Cosmos DB commands (running them against existing resources
is harmless, but creating a second Cosmos DB account would
split the one document into two truths).

```bash
RG=physio-reminders-rg
LOC=australiaeast

# Only if case 02 is not deployed yet:
az group create --name $RG --location $LOC

# Cosmos DB, serverless — the clinic's volume (tens of
# bookings a day) never needs provisioned throughput, and
# serverless bills per request instead of per hour.
az cosmosdb create --name physio-cosmos \
  --resource-group $RG --locations regionName=$LOC failoverPriority=0 \
  --capabilities EnableServerless

az cosmosdb sql database create --account-name physio-cosmos \
  --resource-group $RG --name physio

az cosmosdb sql container create --account-name physio-cosmos \
  --resource-group $RG --database-name physio --name bookings \
  --partition-key-path /phone

# Always new for this case: its own storage account and
# Function App (Consumption plan, Linux, Python 3.12).
az storage account create --name physiocheckinst \
  --resource-group $RG --location $LOC \
  --sku Standard_LRS --kind StorageV2

az functionapp create --name physio-checkin-func \
  --resource-group $RG --consumption-plan-location $LOC \
  --runtime python --runtime-version 3.12 \
  --functions-version 4 --os-type linux \
  --storage-account physiocheckinst
```

## Step 3 — set the app settings

Every setting the code reads, in one place. Copy the values
from the portal — never type a key from memory, and never
commit them. The Cosmos values are the same ones the
reminders app uses; that is the point.

```bash
APP=physio-checkin-func

az functionapp config appsettings set --name $APP --resource-group $RG \
  --settings \
    COSMOS_ENDPOINT="https://physio-cosmos.documents.azure.com:443/" \
    COSMOS_KEY="<key from the Cosmos DB portal blade>" \
    COSMOS_DATABASE="physio" \
    COSMOS_CONTAINER="bookings" \
    WEBSITE_TIME_ZONE="Australia/Sydney" \
    CLINIC_CONTACT="<the clinic's number, optional>"
```

| Setting | Required? | Where it comes from |
|---|---|---|
| `COSMOS_ENDPOINT` | Yes | Cosmos DB account → Keys → URI |
| `COSMOS_KEY` | Yes | Cosmos DB account → Keys → Primary key |
| `COSMOS_DATABASE` | Yes | `physio` (shared with case 02) |
| `COSMOS_CONTAINER` | Yes | `bookings` (shared with case 02) |
| `WEBSITE_TIME_ZONE` | Yes | `Australia/Sydney` — the day sheet's "today" and the waitlist's not-in-the-past check are Sydney days, not UTC days |
| `CLINIC_CONTACT` | No | The clinic's number, validated as an Australian mobile when set |

Two things this case deliberately does **not** set:
`REMINDER_SENDER` and the `ACS_*` pair belong to the
reminders case. This case sends no SMS — no check-in text, no
cancellation text, no waitlist-offer text — so there is no
sender to misconfigure, and `shared/config.py` does not ask
for one. `AzureWebJobsStorage` and `FUNCTIONS_WORKER_RUNTIME`
are set by `az functionapp create`; they only appear in
`local.settings.json.example` for local runs.

A missing or placeholder setting fails loudly: every trigger
calls `validate_config()` before any I/O and returns a 500
listing *all* the problems at once, instead of failing the
first check-in of the day in front of a patient.

## Step 4 — publish

```bash
cd "03 - Functions-ClinicCheckIn"
func azure functionapp publish physio-checkin-func --python
```

Then confirm the deployment landed:

```bash
az functionapp function list --name physio-checkin-func \
  --resource-group $RG --output table
# Expect six rows: CheckIn, DaySheet, CancelCheckIn,
# JoinWaitlist, Waitlist, ClaimWaitlist.
```

## Step 5 — verify live (in this order)

Do not declare the deploy done until each of these passes.
The function key is in the portal under the function →
Function Keys (or `az functionapp keys list`). Use the
clinic's own test bookings throughout.

1. **The config check runs.** In Application Insights (or
   `az webapp log tail`), confirm the host started with no
   `invalid configuration` error. A config error lists every
   missing setting in one message; fix them all and restart.
2. **Read the day sheet.** Seed one confirmed booking for
   today in Cosmos DB (Data Explorer, or confirm one through
   the reminders case), then:
   ```bash
   curl "https://physio-checkin-func.azurewebsites.net/api/DaySheet?date=<today, YYYY-MM-DD>&code=<function key>"
   ```
   Expect a 200 with the seeded booking as a `booked` row.
   An empty day is also a 200 with zero counts — that proves
   the read path, not the data.
3. **Check the patient in.** The check-in window opens 30
   minutes before the slot and closes when it ends, so seed
   (or re-time) the test booking to start within that window,
   then:
   ```bash
   curl -X POST "https://physio-checkin-func.azurewebsites.net/api/CheckIn/B-1?code=<function key>"
   ```
   Expect a 200 with `attended: true`, `checked_in_at` set,
   and an early / on-time / late `check_in_status`. Read the
   document back in Data Explorer and confirm the same three
   fields are on the stored booking — **that document is the
   deploy's proof**, and it is the moment the reminders
   case's no-show rate stops being an upper bound.
4. **Check in again.** A second call must return the same
   document with the original `checked_in_at` — the retry is
   a safe no-op, not a second attendance record.
5. **Cancel, offer, claim.** Join the waitlist for a
   practitioner and tomorrow, cancel a confirmed booking for
   that practitioner tomorrow, and read the list back: the
   entry should read `offered` with a two-hour expiry. Then
   claim it and confirm the freed booking now carries the
   waitlisted patient's name and phone, with the cancellation
   fields gone.
   ```bash
   curl -X POST "https://physio-checkin-func.azurewebsites.net/api/JoinWaitlist?code=<function key>" \
     -H "Content-Type: application/json" \
     -d '{"name": "Sam Lee", "phone": "+61412345678", "practitioner": "Emma Walsh", "date": "<tomorrow, YYYY-MM-DD>"}'
   curl -X POST "https://physio-checkin-func.azurewebsites.net/api/CancelCheckIn/B-2?code=<function key>" \
     -H "Content-Type: application/json" \
     -d '{"reason": "deploy test"}'
   curl "https://physio-checkin-func.azurewebsites.net/api/Waitlist?practitioner=Emma+Walsh&date=<tomorrow, YYYY-MM-DD>&code=<function key>"
   curl -X POST "https://physio-checkin-func.azurewebsites.net/api/ClaimWaitlist/<waitlistId>?code=<function key>"
   ```

Only after step 3 has put `attended: true` on a real stored
document is the case verified live. Until then it is
deployed, not proven.

## Cost — worked from this case's own numbers

Assumptions, stated plainly so the clinic can substitute its
own — the same clinic volume the reminders case costed:
**30 appointments a day, 6 days a week**, so about **780
appointments a month**. The day sheet is read about 10 times
a clinic day (~260 reads a month); cancellations and
waitlist joins are assumed at about 5% of appointments (~40
each a month, with a claim for most offers). Free-grant
assumptions: the Consumption plan's first 1,000,000
executions and 400,000 GB-seconds a month, and Application
Insights' first 5 GB of ingestion a month. No Cosmos DB free
tier is assumed — serverless is costed per request unit, so
the numbers below are the conservative version. Nothing here
is a quoted price — check the current rates in the Azure
pricing calculator before promising a number to anyone.

| Piece | Volume (per month) | How it is billed | Cost |
|---|---|---|---|
| Function executions | ~1,150 (780 check-ins + 260 day-sheet reads + ~110 cancels / joins / lists / claims) | Consumption plan: first 1,000,000 executions free | $0 |
| Function GB-seconds | ~600 GB-s (assumed ~1 second per execution at 512 MB) | First 400,000 GB-s free | $0 |
| Cosmos DB (serverless, incremental) | ~30,000 RU (assumed ~5–10 RU per point read/write and small query, ~3,000 operations) | $0.25 per million RU (assumed rate) | ~$0.01 |
| Cosmos DB storage | Waitlist entries beside the bookings, well under 1 GB — and the container is already paid for by case 02 | $0.25 per GB (assumed rate) | ~$0.00 |
| Application Insights | A few log lines a day (kilobytes) | First 5 GB ingestion free per month | $0 |
| SMS | None — this case sends no texts | — | $0 |

So the whole case costs **about a cent a month** at clinic
volume, and that cent is Cosmos DB request units on a
container the reminders case already uses. The contrast with
case 02 is the lesson: there, the SMS messages were the
whole bill (~$16–39/month at assumed per-message rates);
here there is no per-message anything, so there is almost no
bill. The runtime storage account (`physiocheckinst`) holds
function-host state only — small, usage-billed, and worth
checking on the first invoice rather than assuming it is
exactly zero.

What would change the bill: ten times the appointments is
still ~11,500 executions (still free) and ~300,000 RU
(~$0.08). The cost lever in this case is not volume — it is
the plan choice. The same code on a Premium plan or a
dedicated App Service plan would bill by the hour whether
patients arrive or not; Consumption is what makes an idle
front desk free.

## Cleanup

This case shares its resource group and Cosmos DB with the
reminders case, so cleanup deletes **only this case's app
and storage** — deleting the group would take the reminders
(and the bookings) with it:

```bash
az functionapp delete --name physio-checkin-func \
  --resource-group physio-reminders-rg
az storage account delete --name physiocheckinst \
  --resource-group physio-reminders-rg --yes
```

Only if case 02 was never deployed and the group holds
nothing else is the one-command version safe:
`az group delete --name physio-reminders-rg --yes`.

Locally, never commit `local.settings.json` — the Cosmos DB
key lives there. The `.example` file is the template.

## Honest limits

- **No real Azure deploy was run from this environment.**
  The commands above are written from the Functions v4 /
  Consumption-plan shape this case was built against, and
  the code paths they exercise were tested locally — but no
  function app was created here, and no real check-in has
  landed on a real document. Step 5.3, `attended: true` read
  back from Cosmos DB, is still the proof.
- **The local `func start` run is still unverified.** The
  tests (173) and the smoke check pass locally, but no
  function host was started in this environment.
- **Two follow-ups still live in the reminders case (02),
  and this deploy does not fix them.** Its timer still texts
  a cancelled booking whose `reminder_sent` is false, and
  its double-booking check still sees a cancelled slot —
  both need a one-line `status` filter in that case (see the
  README's Cancellation section). Until they land, cancel
  before the 17:00 reminder run, and expect a freed slot to
  be re-bookable only through this case's waitlist claim,
  not through a fresh confirmation.
- **The waitlist offer is logged, not texted, and nothing
  sweeps expired offers.** The desk rings the patient; an
  offer past its two hours reads `expired` and is refused at
  claim time. The offer also does not check the session
  length fits the freed slot — the desk checks that on the
  call.
