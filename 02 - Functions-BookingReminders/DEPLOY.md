# Deploying the booking reminders (Day 5 — case finished)

Everything in this case was built and tested locally. This
guide is the last step: put the three functions on Azure, wire
the settings, and prove the first real reminder goes out.
Nothing here was run against a real Azure subscription in this
environment — the commands below are the deployment, not a
record of one. Read the [honest limits](#honest-limits) at the
bottom before promising anyone a date.

## Before you start

- An Azure subscription, and the Azure CLI (`az`) signed in
  (`az login`).
- Azure Functions Core Tools (`func`), Python 3.12.
- A Communication Services resource with an SMS-enabled phone
  number — the number the reminders come from. Get this first:
  provisioning a number can take longer than the rest of the
  deploy combined.
- The clinic's own mobile number, for the first real text.

Names below are suggestions, not requirements — pick names
that fit the clinic's resource group conventions and use them
consistently:

| Resource | Suggested name |
|---|---|
| Resource group | `physio-reminders-rg` |
| Region | `australiaeast` (Sydney — the clinic, the patients, and the data stay in one region) |
| Storage account | `physioremindersst` (lowercase, globally unique) |
| Cosmos DB account | `physio-cosmos` |
| Function App | `physio-reminders-func` |
| Communication Services | `physio-comms` |

## Step 1 — check the code first

From the case folder, with a `local.settings.json` copied
from the example and filled in:

```bash
python -m pytest tests/ -q        # 100 tests, no Azure needed
python scripts/smoke_check.py     # config + offline end-to-end dry run
```

Both must pass. The smoke check loads `local.settings.json`,
validates every setting at once, and runs a synthetic booking
through confirm → remind → report with the log sender — it
never sends a real text, even when the settings say `acs`.
If either command fails, fix the settings and re-run; do not
publish a failing build and debug it in Azure.

## Step 2 — create the resources

```bash
RG=physio-reminders-rg
LOC=australiaeast

az group create --name $RG --location $LOC

# Storage account — the Functions runtime needs one, even
# though this case stores nothing in Blob Storage.
az storage account create --name physioremindersst \
  --resource-group $RG --location $LOC \
  --sku Standard_LRS --kind StorageV2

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

# Communication Services + an SMS number (portal: the number
# is provisioned in the Communication Services resource —
# buy or port one before this step, or the sender has no
# number to send from).
az communication create --name physio-comms \
  --resource-group $RG --location global --data-location Australia

# Function App — Consumption plan, Linux, Python 3.12.
az functionapp create --name physio-reminders-func \
  --resource-group $RG --consumption-plan-location $LOC \
  --runtime python --runtime-version 3.12 \
  --functions-version 4 --os-type linux \
  --storage-account physioremindersst
```

## Step 3 — set the app settings

Every setting the code reads, in one place. Copy the values
from the portal — never type a key from memory, and never
commit them.

```bash
APP=physio-reminders-func

az functionapp config appsettings set --name $APP --resource-group $RG \
  --settings \
    COSMOS_ENDPOINT="https://physio-cosmos.documents.azure.com:443/" \
    COSMOS_KEY="<key from the Cosmos DB portal blade>" \
    COSMOS_DATABASE="physio" \
    COSMOS_CONTAINER="bookings" \
    REMINDER_SENDER="acs" \
    ACS_CONNECTION_STRING="<connection string from the Communication Services portal blade>" \
    ACS_SENDER_PHONE="<the ACS-provisioned number, e.g. +61290000000>" \
    WEBSITE_TIME_ZONE="Australia/Sydney" \
    CLINIC_CONTACT="<the clinic's number, optional>"
```

| Setting | Required? | Where it comes from |
|---|---|---|
| `COSMOS_ENDPOINT` | Yes | Cosmos DB account → Keys → URI |
| `COSMOS_KEY` | Yes | Cosmos DB account → Keys → Primary key |
| `COSMOS_DATABASE` | Yes | `physio` (created in Step 2) |
| `COSMOS_CONTAINER` | Yes | `bookings` (created in Step 2) |
| `REMINDER_SENDER` | Yes (`log` default) | `acs` in Azure, `log` locally |
| `ACS_CONNECTION_STRING` | When sender is `acs` | Communication Services → Keys |
| `ACS_SENDER_PHONE` | When sender is `acs` | The ACS-provisioned number |
| `WEBSITE_TIME_ZONE` | Yes | `Australia/Sydney` — without it the timers run on UTC and reminders go out at the wrong hour |
| `CLINIC_CONTACT` | No | The clinic's number, printed in the reminder text when set |

Two settings deserve a second look before publishing:

- **`WEBSITE_TIME_ZONE` must be `Australia/Sydney`.** The
  timer schedules (`0 0 17 * * *`, `0 0 8 * * *`) are
  six-field NCRONTAB, and a Functions timer runs on UTC
  unless this is set. 17:00 UTC is 4am Sydney time in summer.
  The code computes the date from the Sydney clock, so the
  window would still be tomorrow's appointments — but at the
  wrong hour, to sleeping patients.
- **`REMINDER_SENDER` must be `acs` in Azure.** The default
  is `log`: publish with the default and the timer runs, logs
  every reminder, and sends nothing. If either ACS setting is
  missing with `acs`, the function fails loudly at startup
  (see `shared/config.py`) instead of silently logging —
  check the log after the first deploy, do not assume it
  worked.

## Step 4 — publish

```bash
cd "02 - Functions-BookingReminders"
func azure functionapp publish physio-reminders-func --python
```

Then confirm the deployment landed:

```bash
az functionapp function list --name physio-reminders-func \
  --resource-group $RG --output table
# Expect three rows: SendReminders, ConfirmBooking, ReportNoShows.
```

## Step 5 — verify live (in this order)

Do not declare the deploy done until each of these passes.
The first three need no patients and no SMS.

1. **The config check runs.** In Application Insights (or
   `az webapp log tail`), trigger nothing — just confirm the
   host started with no `Invalid configuration` error. A
   config error lists every missing setting in one message;
   fix them all and restart.
2. **Confirm a booking.** Seed one booking document in
   Cosmos DB (Data Explorer, or the AI Apps booking
   endpoint), then confirm it for tomorrow:
   ```bash
   curl -X POST "https://physio-reminders-func.azurewebsites.net/api/ConfirmBooking/B-1?code=<function key>" \
     -H "Content-Type: application/json" \
     -d '{"appointment_at": "2026-12-09T10:30:00+11:00"}'
   ```
   Expect a 200 with the stored document, `reminder_sent:
   false`. The function key is in the portal under the
   function → Function Keys (or `az functionapp keys list`).
3. **Run the reminder timer on demand.** In the portal, open
   SendReminders → Test/Run, or call the admin endpoint.
   Check the log: `Reminder sent for booking B-1` — and, if
   the seed booking used the clinic's own number, **one real
   text arrives on that phone**. That text is the deploy's
   proof. Confirm the document now has `reminder_sent: true`
   and `reminded_at` set.
4. **Run it again.** A second run must send nothing — the
   flag is the idempotency, and a re-run that double-texts
   means the flag write failed.
5. **Check the morning report.** Run ReportNoShows on demand
   and read the logged summary in Application Insights: the
   seeded booking appears in the CSV, and the attendance
   caveat is printed (the store records no attendance yet,
   so the rate is an upper bound — see the README).

Only after step 3 has produced a real text to the clinic's
own number is the case verified live. Until then it is
deployed, not proven.

## Cost — worked from this case's own numbers

Assumptions, stated plainly so the clinic can substitute its
own: **30 appointments a day, 6 days a week** (the case was
built for "tens of bookings a day", and a physio clinic is
closed Sundays), so about **780 appointments a month** and
one reminder text per appointment. Confirmations, timers and
report runs are the only executions. Nothing here is a quoted
price — check the current rates in the Azure pricing
calculator before promising a number to anyone.

| Piece | Volume (per month) | How it is billed | Cost |
|---|---|---|---|
| Function executions | ~830 (780 confirms + 31 timer runs + 31 report runs) | Consumption plan: first 1,000,000 executions free | $0 |
| Function GB-seconds | ~2,000 GB-s (each run a few seconds at 512 MB) | First 400,000 GB-s free | $0 |
| Cosmos DB (serverless) | ~17,000 RU (~650 RU/day: confirms, one timer query, reminder writes, one report query) | $0.25 per million RU | ~$0.00 |
| Cosmos DB storage | A few hundred small documents, well under 1 GB | $0.25 per GB | ~$0.00 |
| Application Insights | A few log lines a day (kilobytes) | First 5 GB ingestion free per month | $0 |
| **ACS SMS** | **780 messages** | **Per message, varies by destination** | **The whole bill** |

The SMS is the only real cost, and it is linear in
appointments: at an assumed $0.02 per message to an
Australian mobile it is about **$15.60/month**; at $0.03,
about **$23.40**; at $0.05, about **$39.00**. (Those rates are
assumptions for planning, not quotes — the current Australia
rate is in the Azure pricing calculator under Communication
Services → SMS.) If the clinic ever drops to the log sender,
the whole case costs ~$0 — the functions, the database and
the logs are all inside free grants at this volume.

What would change the bill: ten times the appointments is
still ~8,300 executions (still free) and ~170,000 RU (~$0.04)
— only the SMS count moves. The cost lever is the message
count, not the infrastructure.

## Cleanup

Delete the whole deployment in one command when the case is
done — the resource group holds every resource above:

```bash
az group delete --name physio-reminders-rg --yes
```

Locally, never commit `local.settings.json` — the Cosmos DB
key and the ACS connection string live there. The `.example`
file is the template.

## Honest limits

- **No real Azure deploy was run from this environment.**
  The commands above are written from the Functions v4 /
  Consumption-plan shape this case was built against, and the
  code paths they exercise were tested locally — but no
  resource group, function app, or ACS number was created
  here, and no real SMS was sent. The first real text, to the
  clinic's own number (Step 5.3), is still the proof.
- **The local `func start` run is still unverified.** The
  tests (99/99) and the smoke check pass locally, but no
  function host was started in this environment.
- **The no-show rate is an upper bound, not a verified rate,
  until the clinic records attendance.** The store has no
  attendance field and no endpoint that sets one; a patient
  who attended but was never marked attended counts as a
  no-show, and the report says so. Recording attendance is
  the natural next step after deployment.
