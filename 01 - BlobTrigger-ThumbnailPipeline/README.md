# 01 - Blob-trigger thumbnail pipeline

> Daily build, started 2026-11-29. The second Azure case, after the
> finished AsyncUserRegisterApi mirror (00). Same stack, new trigger
> type: this case never uses an HTTP endpoint at all — a file landing
> in Blob Storage is the event.

## What this is

A photo-sharing site (or a real-estate agency, the same customer as
the AI Apps case) lets users upload listing photos. The full-size
original is what the detail page shows, but the search results page
needs a small thumbnail — and serving the 4 MB original to every
searcher is slow and expensive. This pipeline makes the thumbnail
the moment the upload lands, so the frontend never waits for it and
never serves the original where a thumbnail will do.

Upload an image to the `images` container → the function resizes it
to fit in a 256×256 box → the thumbnail lands in the `thumbnails`
container as `<name>-thumb.jpg`. Nothing else to call, nothing to
poll: the blob is the trigger and the thumbnail is the result.

## Architecture

```text
Uploader (portal, app, az CLI)
  │  PUT photo.png → Blob Storage, container "images"
  ▼
Azure Functions (blob trigger, Python)
  │  1. Read the blob
  │  2. Resize to fit 256×256, keep aspect ratio, JPEG out
  │  3. Write <name>-thumb.jpg to container "thumbnails"
  ▼
Blob Storage, container "thumbnails"
  └─► Frontend serves photo-thumb.jpg in search results
```

## Why a blob trigger, and why not an HTTP endpoint

The finished case used HTTP triggers because a client was waiting
for an answer. Here nobody is waiting: the upload already happened,
and the thumbnail is needed later, by a different request. A blob
trigger fits that shape — the platform watches the container and
invokes the function per blob, with retries and a poison queue
built in. An HTTP endpoint in the middle would add a service that
has to be called, secured, and kept up, for a job nobody is
waiting on. The trigger is the API.

## Project structure

```text
01 - BlobTrigger-ThumbnailPipeline/
├── README.md                    # this file
├── host.json                    # Functions v4 host config + extension bundle
├── requirements.txt             # runtime deps, pinned (see below)
├── requirements-dev.txt         # pytest, for the tests only
├── local.settings.json.example  # copy to local.settings.json, never commit secrets
├── .gitignore
├── shared/
│   ├── __init__.py
│   └── images.py                # pure resize logic (Pillow, no Azure imports)
├── CreateThumbnail/             # blob trigger
│   ├── __init__.py
│   └── function.json
└── tests/
    ├── conftest.py
    ├── test_images.py           # resize rules
    └── test_thumbnail_function.py  # trigger wiring, with faked storage
```

## Stack — same as the finished case, one deliberate addition

| Choice | What | Why |
|---|---|---|
| Runtime | Python 3.12, Functions v4, v1 programming model (`function.json` + `__init__.py`) | Same as the finished case — one runtime to learn, one deployment shape |
| Image library | Pillow 13.0.0 | The standard Python image library; no other resize dependency is needed |
| Storage SDK | azure-storage-blob 12.31.1 | Writes the thumbnail under a computed name (see below) |
| azure-functions | 1.26.0, **not** 2.x | 2.x needs Python 3.13+; on 3.12 the 1.x line is the latest that applies |
| Tests | pytest 9.2.0 | The finished case shipped no tests; this case starts with them |

Versions verified on PyPI 29 Nov 2026 and pinned exactly — a rebuild
next month should not silently change the runtime.

## The function

`CreateThumbnail` is a blob trigger on `%BLOB_CONTAINER_IN%/{name}`
(default container `images`), connection `STORAGE_CONNECTION`.

- **Three sizes from one upload (2026-11-30):** small (128),
  medium (256) and large (512) — the frontend picks per layout
    instead of stretching one thumbnail. `shared/images.py` decodes
    the image once and resizes each size from the original, never
    from another size, so the 512 px output is a real 512 px and not
    a 128 px thumbnail blown up. `THUMBNAIL_MAX_PX` still sets the
    medium size (default 256); small is half of it, large is double.
    A small input stays small at every size — no size upscales.
- **Resize rules** (`shared/images.py`, pure Pillow, no Azure
  imports so it is testable without a storage account): fit inside
   the size's box, keep the aspect ratio (800×600 becomes 256×192
   at medium), never upscale a small image, always output JPEG (RGB,
   quality 85) whatever the input format was. One output format for
  consumer, and JPEG is smaller than PNG for photos.
- **Naming:** `photo.png` → `photo-thumb.jpg` at medium (the day-1
  name, unchanged, so existing consumers keep working),
    `photo-thumb-small.jpg` and `photo-thumb-large.jpg` for the
    other two; a folder prefix is kept, so `uploads/2026/photo.webp`
    → `uploads/2026/photo-thumb.jpg` (and `-small` / `-large`). The
    output is written with the storage SDK rather than an output
    binding, because the thumbnail name is computed from the input
    name and a binding path cannot express that rename.
- **Metadata on every thumbnail:** `source_blob` (the original
  blob name), `size_label` (`small` / `medium` / `large`) and
    `max_px` — so the frontend, or a later cleanup job, can tell
    which original a thumbnail came from and which size it is
    without parsing the name.
- **Idempotency, by construction:** blob triggers deliver
  at-least-once, the same as Service Bus did in the finished case.
  Re-running this function for the same blob writes the same
  thumbnail bytes to the same names (`overwrite=True`), so a
  duplicate delivery changes nothing — the fourth idempotency
  shape in this repo, after the Cosmos id, the status check, and
  the `welcome_sent` flag.
- **Poison handling — same rule as the finished case:** a blob
  that is not a decodable image is a permanent failure, so it is
  logged and dropped, not retried — retrying bad bytes five times
  will not make them an image. A storage failure is transient, so
  it propagates, the runtime retries it, and after the retries the
  blob is dead-lettered to the poison queue instead of being lost
  silently.

## Local run

Prerequisites: an Azure account, Azure Functions Core Tools
(`func`), Python 3.12, and Azurite (the local storage emulator)
or a real storage account.

```bash
cd "01 - BlobTrigger-ThumbnailPipeline"
cp local.settings.json.example local.settings.json
# local.settings.json uses UseDevelopmentStorage=true — start Azurite:
azurite --silent --location /tmp/azurite --debug /tmp/azurite/debug.log &
# Or point STORAGE_CONNECTION at a real storage account instead.

python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest tests/ -q   # 40 tests, no Azure needed
func start
```

Then upload a test image (Azurite must be running — use the
connection string from `local.settings.json`, never a real account
key in a command you might paste somewhere):

```bash
CONN="DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;BlobEndpoint=http://127.0.0.1:10000/devstoreaccount1;"
# (Azurite's default key goes here — see the Azurite docs for the
# well-known development key, or use `azurite --help`. For a real
# storage account, use `az storage account show-connection-string`.)
az storage blob upload --connection-string "$CONN" \
  --container-name images --name photo.png --file ./photo.png
# Check the thumbnail:
az storage blob list --connection-string "$CONN" \
  --container-name thumbnails --output table
```

> The local `func start` + Azurite run has **not** been verified
> yet — the tests above were run locally (40/40 passed), but no
> function host was started in this environment. The first
> end-to-end run (upload → thumbnail appears) is the thing to
> confirm before calling the case done.

## Cost and cleanup

- Consumption plan: you pay per execution, not per server. A
  thumbnail is one execution plus two storage operations; at demo
  volume this is inside the free grant, ~$0.
- Blob Storage: ~$0.02/GB/month for hot tier, plus a fraction of a
  cent per 10,000 operations. The thumbnails are small by design —
  that is the point of the pipeline.
- Delete the resource group when done:
  `az group delete --name <rg> --yes`
- Never commit `local.settings.json` — connection strings live
  there. Use the `.example` file as the template.

## Tests

```bash
python -m pytest tests/ -q
```

40 tests, all local, no Azure needed: resize rules (aspect ratio, no upscaling, PNG→JPEG, transparency→RGB, bad bytes rejected), thumbnail naming, the trigger wiring with faked storage (right container, right name, JPEG content type, undecodable and empty blobs dropped without an upload), the upload validation (name, type, size, decodable bytes, error codes), and the poison-blob report (covered blobs excluded, grace period, folder prefixes, oldest first). Sample images are generated with Pillow inside the tests, so no binary fixture is committed.

## Poison-blob report (commit 4)

`report.py` lists uploads the pipeline skipped, so a bad upload is
visible instead of silently dropped. It compares the `images`
container with the `thumbnails` container and reports every blob
older than the grace period (default 60 minutes) that has no medium
thumbnail:

```bash
cd "01 - BlobTrigger-ThumbnailPipeline"
python report.py --connection-string "$CONN"
python report.py --connection-string "$CONN" --json   # machine-readable
```

A blob on the list is one of two things: a bad upload the function
dropped (check the function logs for "not a decodable image"), or a
blob the pipeline never saw (the trigger missed it, or the function
is down). The report never deletes or reprocesses anything — it
lists, and the operator decides. The usual fix for a bad upload is
telling the uploader, not retrying the same bytes. Run it as a
daily check, or after any upload that a customer says never got a
thumbnail.

 ## Deployment (commit 5)

Prerequisites: an Azure account, the Azure CLI (`az`), Azure
Functions Core Tools (`func`), Python 3.12. Deploy from the
project folder, `01 - BlobTrigger-ThumbnailPipeline`.

### 1. Create the resources

```bash
az group create --name <rg> --location australiaeast
az storage account create --name <storage> --resource-group <rg> \
  --sku Standard_LRS --kind StorageV2
az functionapp create --resource-group <rg> \
  --consumption-plan-location australiaeast \
  --runtime python --runtime-version 3.12 --functions-version 4 \
  --name <app> --storage-account <storage> --os-type linux
```

Consumption plan, Linux, Python 3.12, Functions v4 — the same
shape as the finished AsyncUserRegisterApi case. The function app
create sets `AzureWebJobsStorage` and
`FUNCTIONS_WORKER_RUNTIME=python` itself; the settings below are
the ones this pipeline adds.

### 2. App settings — the pipeline's own configuration

```bash
CONN=$(az storage account show-connection-string \
  --name <storage> --resource-group <rg> --query connectionString -o tsv)
az functionapp config appsettings set --name <app> --resource-group <rg> \
  --settings STORAGE_CONNECTION="$CONN" \
    BLOB_CONTAINER_IN=images BLOB_CONTAINER_OUT=thumbnails \
    THUMBNAIL_MAX_PX=256
az storage container create --name images --connection-string "$CONN"
az storage container create --name thumbnails --connection-string "$CONN"
```

The names come straight from `local.settings.json.example`:
`STORAGE_CONNECTION` is the connection string the blob trigger
binding and the SDK both use; `BLOB_CONTAINER_IN` /
`BLOB_CONTAINER_OUT` are the two containers; `THUMBNAIL_MAX_PX`
is the medium size (small is half, large is double). The
connection string is set with the CLI, never pasted into a file
that gets committed — `local.settings.json` stays gitignored, as
the Cost and cleanup section says.

### 3. Publish

```bash
func azure functionapp publish <app>
```

The first publish takes minutes: the build runs remotely on
Azure (Oryx), and the extension bundle from `host.json` is
resolved there. Confirm the functions arrived before testing
anything:

```bash
az functionapp function list --name <app> --resource-group <rg> --output table
# expect: CreateThumbnail (blobTrigger), UploadImage (httpTrigger)
```

### 4. Application Insights — wiring, not code

`host.json` already configures sampling (Request telemetry
excluded, sampling on), so the only deploy step is pointing the
app at an Insights resource:

```bash
az monitor app-insights component create --app <app>-insights \
  --resource-group <rg> --location australiaeast
az functionapp config appsettings set --name <app> --resource-group <rg> \
  --settings APPLICATIONINSIGHTS_CONNECTION_STRING="<connection string from the create output>"
```

After that, invocations, the "not a decodable image" errors, and
the storage-failure retries all show up in Insights without any
code change. The poison-blob report is the other half of the
observability story: Insights shows what the function did, the
report shows what it never saw.

### 5. Deployment slots — the honest note

The Consumption plan has no deployment slots. A staging slot
needs the Premium plan (EP1 or above) or a Dedicated App Service
plan — an always-on plan with a fixed monthly cost, roughly two
orders of magnitude above the Consumption bill at the volumes in
the cost table below. That is only worth it when zero-downtime
slot swaps matter. Until then, deploy straight to production and
let the tests (40/40, no Azure needed) plus the poison-blob
report be the safety net: a bad deploy is caught by the tests
before it ships, and a bad upload is caught by the report after.

### 6. First live check — the end-to-end run the case still owes

The local `func start` + Azurite run has not been verified yet
(see the note in Local run above). The first thing to do after
deploy is the live run, against the real function app:

```bash
# Upload through the endpoint (function key from the portal, or
# az functionapp function keys list --name <app> -g <rg> -n UploadImage):
curl -X POST "https://<app>.azurewebsites.net/api/upload?name=photo.png&code=<key>" \
  --data-binary @./photo.png
# Or write straight to Blob Storage:
az storage blob upload --connection-string "$CONN" \
  --container-name images --name photo.png --file ./photo.png
# Then check the thumbnails, and run the report against the real account:
az storage blob list --connection-string "$CONN" \
  --container-name thumbnails --output table
python report.py --connection-string "$CONN"
# expect: "No unprocessed blobs: every upload older than 60 minutes has a thumbnail."
```

If the thumbnail is there and the report is empty, the pipeline
works end to end. If the report lists the blob, the function logs
in Application Insights say why — "not a decodable image" means
the upload was bad, anything else means the pipeline missed it.

## Cost at real volume (commit 5)

The README's Cost section says demo volume is ~$0 inside the free
grant. This table is the same pipeline at real volume. Prices are
Azure's published list shape, not a quote: the Consumption free
grant is 1 million executions and 400,000 GB-s a month, hot-tier
Blob Storage is ~$0.02/GB/month (as the Cost section already
says), the first 100 GB of egress a month is free. Confirm the
numbers for the deployment region in the Azure pricing calculator
before promising them to anyone.

Assumptions, stated so they can be checked: an average original is
~4 MB; a thumbnail averages ~30 KB; one upload takes the function
~2 seconds at 512 MB. The table is for **10,000 uploads a month**
(~333 a day). At that volume the function runs twice per upload
when the HTTP endpoint is used — once for `UploadImage`, once for
the blob trigger — or once per upload when the uploader writes
straight to Blob Storage.

| Line | Count at 10,000 uploads/month | ≈ / month |
|---|---|---|
| Functions executions | 20,000 (10,000 HTTP + 10,000 blob trigger) | $0 — inside the 1M free grant |
| Functions GB-s | 20,000 × ~2 s × 0.5 GB ≈ 20,000 GB-s | $0 — inside the 400,000 GB-s free grant |
| Blob Storage, originals | 10,000 × ~4 MB ≈ 40 GB | ~$0.80 |
| Blob Storage, thumbnails | 30,000 × ~30 KB ≈ 0.9 GB | ~$0.02 |
| Blob operations | ~40,000 writes + reads | ~$0.20 |
| Egress (thumbnails served) | ~1 GB | $0 — inside the first 100 GB free |
| Application Insights | Well under the 5 GB/month free ingestion | $0 |
| **Total** | | **≈ $1/month** |

At the 1,000-uploads-a-day volume the case aimed at (30,000 a
month): executions and GB-s are still $0 — 60,000 executions is
nowhere near the free grant — originals are ~120 GB (~$2.40),
operations ~$0.60, total **≈ $3/month**.

The one line that does not scale with volume is storage of the
originals: it scales with history. A year at 1,000 uploads a day
is ~1.4 TB of originals (~$29/month at hot-tier prices) if nothing
is ever deleted. Set a lifecycle policy before the bill, not
after: hot → cool after 90 days, delete after a year — the
thumbnails are the durable asset, the originals are only needed
while a re-encode might still happen.

## Case finished (2026-12-03)

All five commits are done:

- **Commit 1 (29 Nov):** blob trigger + resize rules — one upload
  becomes a 256 px thumbnail, idempotent by construction.
- **Commit 2 (30 Nov):** three sizes — small (128), medium (256),
  large (512) from one upload, plus a `sizes` note in the
  thumbnail blob metadata.
- **Commit 3 (1 Dec):** HTTP upload endpoint (`UploadImage`,
  `POST /api/upload?name=photo.png`) — validates name, type, size
  (5 MiB) and decodability before writing to the `images`
  container, returns 201 with the thumbnail names that will
  appear. A SAS-token flow was considered and rejected for browser
  uploads: the endpoint keeps the storage key server-side.
- **Commit 4 (2 Dec):** a dead-letter / poison-blob report
  (`report.py`) — lists blobs with no thumbnail after a 60-minute
  grace period, so a bad upload is visible instead of silently
  skipped.
- **Commit 5 (3 Dec):** deployment + cost at real volume (this
  section and the one above).

What the case delivers end to end: a user uploads a listing photo
(either through `POST /api/upload`, which validates it, or
straight to the `images` container) → the function makes three
thumbnails within seconds → the frontend serves the right size
from the `thumbnails` container → a bad upload is visible in the
daily poison-blob report instead of silently dropped. 40 tests,
all local, no Azure needed. Cost ≈ $1/month at 10,000 uploads,
≈ $3/month at 1,000 a day.

One verification is still owed and is a deployment step, not a
code gap: the first live end-to-end run (upload → thumbnail
appears) against a real function app — see step 6 in Deployment
above. Until that runs, the pipeline is verified by its tests,
not by a live run.
