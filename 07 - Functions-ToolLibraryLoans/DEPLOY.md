# Deploying the tool library loan desk (Day 5 — case finished)

Everything in this case was built and tested locally. This
guide is the last step: put the eight functions on Azure, wire
the settings, and prove the first real loan travels the whole
path — borrow at the desk, reservation queue, 09:00 reminder,
return, hold for the next member. Nothing here was run against
a real Azure subscription in this environment — the commands
below are the deployment, not a record of one. Read the
[honest limits](#honest-limits) at the bottom before promising
anyone a date, in particular: reminders are log-only in this
case, so no member receives an email from a deploy that follows
this guide exactly.

## Before you start

- An Azure subscription, and the Azure CLI (`az`) signed in
  (`az login`).
- Azure Functions Core Tools (`func`), Python 3.12.
- One test member the desk recognises as a test (for example
  `M-TEST`), so the first loan is not mistaken for a real one.
  Note there is no delete: a test loan returned the same day
  stays in that member's returned history, and its reminder
  claim documents stay in the container. Use a real member's
  first real loan instead if a leftover test record is not
  acceptable.
- A decision about reminders, made with eyes open: the only
  sender in this case writes to the function log. Deploying
  as-is means the desk reads the log each morning after 09:00
  and contacts members itself, or members get no reminders.
  Wiring a real email provider into `shared/sender.py` (and
  choosing whose domain sends the mail) is the first job
  after this case, not part of it.

Names below are suggestions, not requirements — pick names
that fit the library's resource group conventions and use them
consistently.

| Resource | Suggested name |
|---|---|
| Resource group | `tool-library-rg` |
| Region | `australiaeast` (Sydney — the desk and its loan data stay in one region) |
| Storage account | `toollibraryst` (lowercase, globally unique) — the Functions runtime and the timer's schedule state |
| Cosmos DB account | `tool-library-cosmos` (serverless) |
| Cosmos database / container | `tool-library` / `loans`, partition key `/pk` |
| Function App | `tool-library-func` |

## Step 1 — check the code first

From the case folder, with a `local.settings.json` copied
from the example and filled in with the real values:

```bash
python -m pytest tests/ -q        # no Azure needed
python scripts/smoke_check.py     # config gate + offline end-to-end dry run
```

Both must pass. The smoke check loads `local.settings.json`,
validates every setting at once (`shared/config.py`), and runs
a synthetic loan week through borrow → idempotent retry →
reservation → renewal refused while queued → due-soon reminder
sent once, not again on a re-run → return on the due date with
the three-open-day hold stamped → reserved-tool-back reminder
naming the deadline → head of the queue borrows → member
lookup, plus a damaged tool quarantined and repaired back into
service, offline — it stores nothing real and sends no email.
It is deliberately stricter than running locally: emulator
storage, missing or placeholder Cosmos settings, an unknown
reminder sender, or a time zone other than
`Australia/Sydney` fail it, because a deploy with those values
would hold loans in process memory, remind nobody, or fire
the 09:00 timer in the wrong zone. A settings file copied
from the `.example` template and not filled in is expected to
fail. A `WARN` line about log-only reminders does not fail
the check, but read it: it means members receive no email
until a real sender is wired up. If either command fails, fix
the settings and re-run; do not publish a failing build and
debug it in Azure.

## Step 2 — create the resources

```bash
RG=tool-library-rg
LOC=australiaeast

az group create --name $RG --location $LOC

# Storage account — the Functions runtime needs it, and the
# timer trigger keeps its schedule state in it, so the case
# adds no separate storage resource or secret.
az storage account create --name toollibraryst \
  --resource-group $RG --location $LOC \
  --sku Standard_LRS --kind StorageV2

# Cosmos DB, serverless. The database and container are
# created here, once: the code deliberately does not create
# them per cold start, so a typo in a setting fails loudly
# instead of silently creating an empty container the desk
# would read as "nothing is on loan". Partition key /pk: the
# synthetic partition value names the question each document
# answers -- member#<id> for loans, asset#<id> for each tool's
# queue and state, notification#<key> for send-once claims --
# so a member's loans and a tool's queue each read one
# partition. See README "Persistence (day 2)".
az cosmosdb create --name tool-library-cosmos \
  --resource-group $RG --locations regionName=$LOC failoverPriority=0 \
  --capabilities EnableServerless

az cosmosdb sql database create --account-name tool-library-cosmos \
  --resource-group $RG --name tool-library

az cosmosdb sql container create --account-name tool-library-cosmos \
  --resource-group $RG --database-name tool-library \
  --name loans --partition-key-path /pk

# Function App — Consumption plan, Linux, Python 3.12.
az functionapp create --name tool-library-func \
  --resource-group $RG --consumption-plan-location $LOC \
  --runtime python --runtime-version 3.12 \
  --functions-version 4 --os-type linux \
  --storage-account toollibraryst
```

## Step 3 — set the app settings

Every setting the code reads, in one place. Copy the values
from the portal — never type a key from memory, and never
commit them. These are exactly the settings
`shared/config.py` validates, so the smoke check passing
locally with the same values is the rehearsal for this step.

```bash
APP=tool-library-func

az functionapp config appsettings set --name $APP --resource-group $RG \
  --settings \
    FUNCTIONS_WORKER_RUNTIME="python" \
    COSMOS_ENDPOINT="https://tool-library-cosmos.documents.azure.com:443/" \
    COSMOS_KEY="<key from the Cosmos DB portal blade>" \
    COSMOS_DATABASE="tool-library" \
    COSMOS_CONTAINER="loans" \
    WEBSITE_TIME_ZONE="Australia/Sydney" \
    REMINDER_SENDER="log"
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
| `COSMOS_DATABASE` | Yes | `tool-library` (Step 2) — all four Cosmos settings together, or the code refuses to start |
| `COSMOS_CONTAINER` | Yes | `loans` (Step 2), same reasoning |
| `WEBSITE_TIME_ZONE` | Yes | `Australia/Sydney` — this is what makes the timer schedule (`0 0 9 * * *`) mean 09:00 Sydney instead of 09:00 UTC, and `date.today()` the library's local date for due dates |
| `REMINDER_SENDER` | Yes, as `log` | The only sender this case has. Any other value fails the reminder run loudly rather than pretending to email members; a real provider is wired into `shared/sender.py` when one is chosen |

Three settings deserve a second look before publishing:

- **All four Cosmos settings, or the deploy is wrong.** With
  none of them, the store falls back to in-memory with a log
  warning — fine on a laptop, silent data loss in Azure: a
  restart forgets who has the drill, and the reminder timer
  can read an empty store. With some of them, the code raises
  naming the missing ones. The smoke check rejects both
  shapes before publish; do not bypass it.
- **The time zone is part of the feature.** Due dates roll
  past closed Mondays and Tuesdays and holds count open days,
  all computed from the local date; the reminder timer fires
  at 09:00. `WEBSITE_TIME_ZONE` wrong or missing does not
  break the deploy — it just moves the timer and, near
  midnight, the calendar day, which is worse, because nobody
  notices until a member is reminded about the wrong day.
  The smoke check requires `Australia/Sydney` exactly.
- **The HTTP endpoints use function auth, so a member-facing
  page cannot call them directly** — a function key embedded
  in a web page is a published key, and every member would
  share it. That includes `Availability`, whose response is
  public-safe (never who holds a tool) but whose binding is
  still function-key only. If members get a catalogue page,
  put a small server-side proxy (the page's own backend, or
  API Management) in front that holds the key. Note
  `member_id` is a desk-typed identifier, not authentication:
  anyone with the function key can borrow or renew as any
  member id, so per-member accounts belong with that proxy or
  real deployment auth, not with this case.

## Step 4 — publish

```bash
cd "07 - Functions-ToolLibraryLoans"
func azure functionapp publish tool-library-func --python
```

Then confirm the deployment landed:

```bash
az functionapp function list --name tool-library-func \
  --resource-group $RG --output table
# Expect eight rows: Availability, BorrowTool, MemberLoans,
# RenewLoan, ReserveTool, ReturnToService, ReturnTool,
# SendLoanReminders.
```

## Step 5 — verify live (in this order)

Do not declare the deploy done until each of these passes.
The timer only fires at 09:00 Sydney, so step 5 is proved on
the first morning after publishing — deploy the day before
and check the log after 09:00, rather than declaring success
on publish day.

1. **The host starts clean.** In Application Insights (or
   `az webapp log tail`), confirm the host started with no
   configuration or binding errors, and no in-memory-store
   warning — that warning means the Cosmos settings did not
   land and loans would vanish on restart.
2. **Borrow a tool.** With the function key (portal →
   BorrowTool → Function Keys, or `az functionapp keys list`):
   ```bash
   curl -X POST "https://tool-library-func.azurewebsites.net/api/BorrowTool?code=<function key>" \
     -H "Content-Type: application/json" \
     -d '{"member_id":"M-TEST","asset_id":"DRILL-01",
          "contact_email":"desk-test@example.org",
          "idempotency_key":"deploy-test-drill-01"}'
   ```
   Expect `201` with the loan and a due date seven days out,
   rolled past any closed Monday/Tuesday. Repeat the same
   request: expect `200`, the same loan, not a second one.
3. **Queue, availability, renewal refusal.** Reserve the same
   drill for a second test member (`POST /api/ReserveTool`):
   expect queue position 1. `GET
   /api/Availability?asset_id=DRILL-01&code=<function key>`
   shows `on_loan`, the due date and queue length 1 — and no
   member id anywhere. `POST /api/RenewLoan` for `M-TEST`
   is refused with `renewal_blocked_by_queue`.
4. **Return it, and the hold starts.** `POST
   /api/ReturnTool` with `{"asset_id":"DRILL-01"}`: expect
   no late fee, `next_reservation_waiting: true` and a
   `hold_expires_on` three open days out. Availability now
   reads `reserved` with that deadline. `GET
   /api/MemberLoans?member_id=M-TEST&code=<function key>`
   shows the loan in returned history and nothing active.
   The second test member can then borrow the drill, which
   consumes the reservation — or leave the hold to expire
   and watch availability return to `available` after the
   deadline, which also proves lazy hold expiry live.
5. **The first reminder run is in the log at 09:00.** On the
   next morning, the log shows the reminder run, the
   `REMINDER_SENDER=log` warning, and one log line per
   reminder that was due (for example the reserved-tool-back
   message from step 4, if the hold is still live and the
   tool still on the shelf) — each line saying plainly that
   the member does not receive it. One line per reminder,
   not one per timer firing; a second morning must not
   repeat a message already claimed. This step is where the
   log-only choice stops being abstract: until a real email
   provider is wired up, someone at the desk reads these
   lines and contacts members.

Only after step 5 has put a correct reminder run in the log
at 09:00 Sydney is the case verified live. Until then it is
deployed, not proven.

## Cost — worked from this case's own numbers

Assumptions, stated plainly so the library can substitute its
own: **about 120 members, the eight catalogue tools mostly
out, desk open Wednesday to Sunday**, so about **30 loans a
month** (a tool out for 7–14 days can only turn over so
often), **30 returns, 10 reservations, 5 renewals**, about
**100 availability and member lookups**, **30 reminder timer
runs** and about **15 reminders a month** — roughly **215
function executions a month**. Nothing here is a quoted
price — rates, free grants and currency are labelled
assumptions; check the current rates in the Azure pricing
calculator before promising a number to anyone.

| Piece | Volume (per month) | How it is billed | Cost |
|---|---|---|---|
| Function executions | ~215 (desk endpoints + daily timer) | Consumption plan: first 1,000,000 executions free (assumed grant) | $0 |
| Function GB-seconds | ~110 GB-s (short runs at 512 MB, ~1 s each assumed) | First 400,000 GB-s free (assumed grant) | $0 |
| Cosmos DB (serverless) | ~20,000 RU assumed (an idempotency query, asset-state claim and loan create per borrow; point reads/writes per return, reservation and lookup; one cross-partition active-loan listing per timer run; one claim document per reminder) | $0.25 per million RU (assumed rate) | ~$0.01 |
| Cosmos DB storage | ~30 loan documents a month plus asset states and reminder claims, well under 1 GB in the first year | $0.25 per GB (assumed rate) | ~$0.03 |
| Storage account | Timer schedule state and runtime bookkeeping, kilobytes | Per-GB and per-transaction, fractions of a cent at assumed rates | ~$0.00 |
| Application Insights | A few log lines per execution (kilobytes) | First 5 GB ingestion free per month (assumed grant) | $0 |
| Reminder email | ~15 messages, log-only in this case | No provider, no charge — and no delivery. A real provider's per-message cost, if one is wired up later, is outside this table | $0 |

So the whole case costs **about one to five cents a month,
effectively $0**, at tool-library volume. A catalogue ten
times larger (80 tools, ~300 loans a month) is still ~2,000
executions (inside the assumed free grant) and roughly ten
times the RU (~$0.05 at the assumed rate). The cost lever, if
there ever is one, is the two deliberate cross-partition
reads — finding a loan by idempotency key, and the timer's
active-loan listing: trivial at dozens of loans a month, and
the first thing to revisit alongside a TTL/archive policy
for old loans and reminder claims if the library grows by
orders of magnitude — see the honest limits.

## Cleanup

Delete the whole deployment in one command when the case is
done. Everything this case created lives in its own resource
group, so nothing shared is at risk:

```bash
az group delete --name tool-library-rg --yes
```

Locally, never commit `local.settings.json` — the Cosmos DB
key lives there. The `.example` file is the template.

## Honest limits

- **No real Azure deploy was run from this environment.**
  The commands above are written from the Functions v4 /
  Consumption-plan shape this case was built against, and the
  code paths they exercise were tested locally — but no
  resource group, function app, or Cosmos container was
  created here, and no real 09:00 reminder run has fired.
  Step 5, on the first morning after publishing, is still
  the proof.
- **The local `func start` run is still unverified.** The
  tests and the smoke check pass locally, but no function
  host was started in this environment, so trigger bindings
  and the `WEBSITE_TIME_ZONE` behaviour are verified by
  reading `function.json`, not by a running host.
- **No reminder reaches a member.** The sender is log-only;
  choosing an email provider, whose domain sends the mail,
  and where its credentials live is still open. The
  send-once claim is taken before sending and released if
  the send raises, which covers timer re-runs and ordinary
  failures; a provider that accepts a message but reports
  failure back would duplicate on retry — that trade-off
  gets revisited when a real provider is wired up.
- **Member identity is a bare `member_id` plus contact
  email** — fine for a desk volunteer typing it in, not a
  member-facing login, which is also why the member lookup
  cannot 404 an unknown id and renewal trusts the typed id.
- **The borrow claim-then-create sequence is not a
  multi-document transaction** — Cosmos transactions do not
  span partitions — so a crash between the asset-state claim
  and the loan create can leave the asset state pointing at
  a loan that does not exist; the code rolls the claim back
  on a create failure and logs loudly if even that fails,
  and availability then reads no active loan rather than
  inventing one.
- **History is kept indefinitely.** Loan documents,
  notification claim documents (one small document per
  reminder) and the single most recent `last_repair` record
  per tool are never archived or deleted, and expired
  reservations are not archived. At library volume that is
  fine; a TTL or cleanup policy is the known next step
  before warehouse volume. An expired hold also sends no
  "your hold lapsed" message — the reserved-tool-back
  message states the deadline up front.
- **The catalogue is fixed in code** — eight tools, three
  category rules. Adding a tool or changing a late fee is a
  deploy, which suits a desk that relabels tools rarely.
- **The Cosmos key sits in app settings.** That matches the
  other cases in this collection and keeps the deploy
  simple; managed identity with Cosmos RBAC would remove
  the stored key and is the natural hardening step for a
  real library.
