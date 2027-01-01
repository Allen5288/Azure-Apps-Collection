# Azure Deployment Project Collections

> **Live Interactive Showcase:** [allen5288.github.io/Azure-Apps-Collection](https://allen5288.github.io/Azure-Apps-Collection/) · **Main Portfolio:** [allen5288.github.io](https://allen5288.github.io/)

A collection of Azure serverless applications and deployment patterns, built with Azure Functions and other Azure services. Each project is a working example of a real deployment pattern — not just a code snippet — with its own detailed README explaining the architecture, setup, and trade-offs.

## 🎯 Overview

This repository contains hands-on Azure deployment examples, starting with an asynchronous user-registration API built on Azure Functions. The first project is an Azure mirror of the AWS Async User Register API (00 - AsyncUserRegisterApi in [AWS-Apps-Collection](https://github.com/Allen5288/AWS-Apps-Collection)): the same event-driven pattern, rebuilt with Azure services, so the two collections can be compared side by side.

The project is a daily build, started 2026-11-20, and the folder will be extended over the next few days. Each project folder contains its own detailed README with setup instructions, architecture, and next steps.

## 📂 Projects

### 00 - AzureFunctions-AsyncUserRegisterApi

**Technology Stack:** Python, Azure Functions, Cosmos DB (NoSQL API), Service Bus topic and queue, API Management / Functions HTTP

**Architecture:** Event-driven serverless application with asynchronous processing

An async user-registration API. The client gets an immediate 202 Accepted response with a registration id, while the real work — validation, storing the user, and sending a welcome message — happens asynchronously.

1. The client sends `POST /api/register` to an Azure Functions HTTP trigger (Python).
2. The function validates the input, writes the user record to Cosmos DB, and publishes a registration event to a Service Bus topic.
3. A Service Bus-triggered function reads the message, marks the user active in Cosmos DB, and publishes a welcome event.
4. A welcome function sends the welcome message (email / push — stubbed for now).

**Key Features:**
- Immediate 202 Accepted response with a registration id, so the client never waits on slow work
- Input validation before the user record is stored
- User records stored in Cosmos DB (NoSQL API), partitioned by `user_id`
- Pub/sub welcome flow via a Service Bus topic and queue
- Consumption plan — pay per execution, so an idle app costs almost nothing

**Azure Services Used:**
- Azure Functions (HTTP trigger and Service Bus trigger)
- Cosmos DB (NoSQL API)
- Service Bus topic
- Service Bus queue
- API Management / Functions HTTP

**AWS → Azure mapping:**
| AWS (AWS-Apps-Collection) | Azure (this repo) |
| --- | --- |
| Lambda | Azure Functions |
| DynamoDB | Cosmos DB (NoSQL API), partition by `user_id` |
| SNS | Service Bus topic |
| SQS | Service Bus queue |
| API Gateway | API Management / Functions HTTP |

**Status:** The design and documentation are in place; the function code lands next — the RegisterUser HTTP trigger and `shared/models.py` on 2026-11-21, then the ProcessRegistration queue trigger and welcome event on 2026-11-22.

[📖 View Project Details](./00%20-%20AzureFunctions-AsyncUserRegisterApi/README.md)

### 01 - BlobTrigger-ThumbnailPipeline

**Technology Stack:** Python, Azure Functions, Blob Storage, Pillow

**Architecture:** Blob-triggered serverless image pipeline

Upload an image to Blob Storage and a thumbnail comes back: a blob trigger fires the function, Pillow resizes the image to fit a 256×256 box, and the thumbnail lands in a second container as `<name>-thumb.jpg`. No HTTP endpoint — the blob is the event, and the thumbnail is the result.

**Status:** Commit 1 of 5 landed 2026-11-29 — scaffold, blob trigger, resize logic, and 14 tests. Next: more sizes (128/256/512), then an upload endpoint, a poison-blob report, and deployment + cost.

[📖 View Project Details](./01%20-%20BlobTrigger-ThumbnailPipeline/README.md)

### 02 - Functions-BookingReminders

**Technology Stack:** Python, Azure Functions (HTTP + Timer Trigger), Cosmos DB, Azure Communication Services (SMS)

**Architecture:** Scheduled reminder workflow for a Sydney physiotherapy clinic

A booking confirmation endpoint (`ConfirmBooking`) validates Sydney clinic hours (08:00–18:00) and double-booking overlaps, then a daily 17:00 Sydney timer trigger (`SendReminders`) texts every patient with an appointment tomorrow via Azure Communication Services and records `reminder_sent = true` so no appointment receives two reminders.

**Status:** Finished 2026-12-08 (5 of 5) — confirm endpoint, daily 17:00 reminder timer with ACS SMS, morning no-show report, startup config validation, deployment guide with worked cost, and a pre-deploy smoke check.

[📖 View Project Details](./02%20-%20Functions-BookingReminders/README.md)

### 03 - Functions-ClinicCheckIn

**Technology Stack:** Python, Azure Functions (HTTP Trigger), Cosmos DB

**Architecture:** Front-desk check-in for the same Sydney physiotherapy clinic

The patient has arrived — did they turn up? The front desk calls `POST /api/CheckIn/{bookingId}` and the booking is marked attended with the check-in time and an early / on-time / late status. The check-in window opens 30 minutes before the slot and closes when the slot ends; too early or too late is a 422 with the reason, and checking in twice is a safe retry. It writes onto the same Cosmos DB document the reminders case stores — one document, one truth — and the reminders case's morning no-show report already reads the `attended` flag, so the day the clinic starts checking patients in, its no-show rate stops being an upper bound and becomes exact.

**Status:** Finished 2026-12-13 (5 of 5) — check-in with its 30-minute window, the day sheet, cancellation that frees the slot, a waitlist that is offered the freed slot and can claim it, startup config validation, a deployment guide with worked cost (~$0.01/month — no SMS bill), and a pre-deploy smoke check. 173 local tests; no real Azure deploy run yet.

[📖 View Project Details](./03%20-%20Functions-ClinicCheckIn/README.md)

### 04 - Functions-PatientIntakeQueue

**Technology Stack:** Python, Azure Functions (HTTP + Storage Queue Trigger), Storage Queue

**Architecture:** Queue-triggered new-patient intake for the same Sydney physiotherapy clinic

The website form gets a fast 202 and the enquiry goes onto a Storage Queue (`patient-intake`); a queue-triggered function re-validates it and triages it onto an urgent / soon / routine callback list with a Sydney business-hours callback-by time. A message that can never be processed retries 5 times and lands in the `patient-intake-poison` queue instead of being dropped, and every message carries an idempotency key so a double submit is recognisable. Triage is front-desk routing, not diagnosis.

**Status:** Finished 2026-12-18 (5 of 5) — SubmitIntake + ProcessIntake with validation and triage, Cosmos DB storage (partition `/phone`) + status endpoint, poison-queue report, duplicate detection + callback list, deploy-time config validation, a deployment guide with worked cost (~$0/month), and a pre-deploy smoke check. No real Azure deploy run yet.

[📖 View Project Details](./04%20-%20Functions-PatientIntakeQueue/README.md)

### 05 - Functions-PharmacyStockAlerts

**Technology Stack:** Python, Azure Functions (HTTP + Timer Trigger), Cosmos DB

**Architecture:** Morning low-stock check for a community pharmacy

Staff post a shelf count to `POST /api/RecordStock` and get the
derived status straight back — ok, low, or out of stock. A timer
trigger (`CheckLowStock`, 07:30 Sydney, Monday to Saturday) then
checks every recorded line before opening and writes an alert
record for each line at or below its reorder point, with a
suggested order quantity. Alert ids carry the check date
(`alert-<SKU>-<date>`), so re-running the morning check creates
no duplicate alerts.

**Status:** Case finished 5 of 5 on 2026-12-23 — alert lifecycle (POST /api/AlertAction acknowledge / ordered / snooze / resolve with audit history; ordered lines stop re-alerting, restock auto-resolves, unacknowledged alerts escalate once per day), deployment guide (DEPLOY.md), worked cost at pharmacy volume (~$0.10/month on stated assumptions), deploy-time config validation and a pre-deploy smoke check. No live Azure deploy has been run; DEPLOY.md Step 5 is the live proof.




[📖 View Project Details](./05%20-%20Functions-PharmacyStockAlerts/README.md)


### 06 - Functions-BakeryWholesaleOrders

**Technology Stack:** Python, Azure Functions (HTTP + Timer Trigger), Cosmos DB

**Architecture:** Wholesale order cutoff and bake sheet for a Sydney bakery

Cafes order bread and pastries for tomorrow morning, and the whole business runs on one deadline: orders close at 14:00 Sydney time on the last baking day before delivery. The bakery does not bake on Sunday, so Monday's cutoff is Saturday 14:00. `SubmitOrder` validates and prices each cafe order — pack sizes, the $40 wholesale minimum, delivery suburbs and runs, GST-inclusive totals in integer cents — and a 15:00 timer trigger (`BakeSheet`, Monday to Saturday) turns the day's orders into a bake list per product and a packing list per delivery run and sends it to the bakers. A 12:00 timer (`CutoffReminder`) reminds cafes that ordered for the same delivery day last week but have not ordered yet. Orders persist in Cosmos DB partitioned by `/delivery_date`, so the bake sheet and the reminder comparison each read one partition, and `GET /api/Order/{id}` lets a cafe check its confirmation. `PATCH` / `DELETE` on the same route (`ChangeOrder`) let a cafe change or cancel its order while the cutoff is still ahead, and a late order can opt in to the earliest delivery still open instead of being turned away.

**Status:** Finished (5 of 5) — day 1 scaffold, catalogue, order rules with the Sunday-skipping cutoff walk, `SubmitOrder` + `BakeSheet`; day 2 Cosmos DB persistence behind the store interface (all-or-nothing configuration, no silent in-memory fallback) and the order lookup endpoint; day 3 bake sheet sent to the bakers and a cutoff reminder to last week's cafes, through a log-by-default sender seam (https webhook when configured) with send-once claims in the store so a timer re-run cannot send twice; day 4 order changes and cancellation before cutoff (same cutoff walk, version-checked store updates with a Cosmos etag condition, confirmation-email guard) and opt-in late-order roll to the earliest open delivery; day 5 deployment guide (`DEPLOY.md`), deploy-time config validation and a pre-deploy smoke check, worked cost at bakery volume (about five to ten cents a month on stated assumptions, effectively $0). No live Azure deploy has been run yet, and no real message has been sent.

[📖 View Project Details](./06%20-%20Functions-BakeryWholesaleOrders/README.md)

### 07 - Functions-ToolLibraryLoans

**Technology Stack:** Python, Azure Functions (HTTP + Timer Triggers), Cosmos DB

**Architecture:** Loan desk for a neighbourhood tool library

Members borrow drills, ladders and stand mixers from a desk open Wednesday to Sunday. Each tool is one physical asset with its own id, so availability is a yes/no question, never a drifting count. `BorrowTool` enforces the desk rules in order — tool in service, member not blocked by an overdue loan and under the three-tool limit, tool not already out, and a reservation queue that only its head may borrow past — with due dates rolling forward past the closed Monday and Tuesday, and an idempotency key so a retried request returns the same loan. `ReturnTool` charges late days at the category rate capped at the tool's replacement value and quarantines damaged tools; `ReserveTool` is the FIFO queue for popular tools; `Availability` is the public-safe view that never names who holds a tool; `MemberLoans` is the desk's view of one member, active loans with overdue flags plus returned history; `RenewLoan` renews once only while nobody is queued and the loan is not overdue, a head-of-queue hold expires after three open days on the shelf so a no-show cannot block a tool, and `ReturnToService` puts a repaired tool back out and starts that hold clock. Loans persist in Cosmos DB behind the desk interface, partitioned by a synthetic `/pk` — `member#<id>` for loans, `asset#<id>` for each tool's queue and state — so a member's loans and a tool's queue each read one partition, and claiming a tool is an etag-conditional replace two racing borrows cannot both win.

**Status:** Finished (5 of 5) on 2027-01-02 — day 1 catalogue, loan rules and four HTTP functions; day 2 Cosmos DB persistence (all-or-nothing configuration, no silent in-memory fallback) and the member-loans lookup; day 3 daily reminder timer (due-soon, overdue, reserved-tool-back) with send-once claims through a log-by-default sender; day 4 renewals, reservation hold expiry and repair return; day 5 deployment guide (`DEPLOY.md`), deploy-time config validation and a pre-deploy smoke check, worked cost at tool-library volume (about one to five cents a month on stated assumptions, effectively $0). No live Azure deploy has been run yet and no real email provider is configured — reminders are logged, not delivered.

[📖 View Project Details](./07%20-%20Functions-ToolLibraryLoans/README.md)

## 🚀 Getting Started

Each project contains its own detailed README with specific setup instructions. Generally, you'll need:

### Prerequisites
- An Azure account with appropriate permissions
- Azure CLI installed and configured
- Azure Functions Core Tools (`func`) and Python 3.12

### General Setup Steps
1. Sign in to Azure:
   ```bash
   az login
   ```
2. Create the function app (consumption plan, `australiaeast`, Python 3.12, Functions v4):
   ```bash
   az functionapp create --consumption-plan-location australiaeast --runtime python --runtime-version 3.12 --functions-version 4 --name <your-app> --storage <your-storage>
   ```
3. Run the function app locally:
   ```bash
   func start
   ```
4. Test the registration endpoint:
   ```bash
   curl -X POST http://localhost:7071/api/register -H "Content-Type: application/json" -d '{"email":"a@example.com","name":"Allen"}'
   ```

> Note: these run steps apply once the function code lands in the project folder — see the project's [README](./00%20-%20AzureFunctions-AsyncUserRegisterApi/README.md) for its schedule.

### Cost and cleanup
- The consumption plan is pay-per-execution, so an idle app costs almost nothing; Cosmos DB has a serverless / free tier option.
- Delete the resource group when finished:
  ```bash
  az group delete --name <rg> --yes
  ```
- Never commit `local.settings.json` — it holds secrets.

## 🛠️ Azure Services Covered

| Service | Purpose | Projects |
| --- | --- | --- |
| Azure Functions | Serverless compute (HTTP and Service Bus triggers) | 00 - Async User Register API |
| Cosmos DB (NoSQL API) | NoSQL database for user records | 00 - Async User Register API |
| Service Bus topic | Pub/sub messaging for registration events | 00 - Async User Register API |
| Service Bus queue | Message queueing for background processing | 00 - Async User Register API |
| API Management / Functions HTTP | HTTP API front door | 00 - Async User Register API |

## 🎓 Learning Outcomes

Through these projects, you will learn:
- **Serverless Architecture Patterns**: Event-driven design, asynchronous processing, and message-based decoupling
- **Azure Service Integration**: How Azure Functions, Cosmos DB, and Service Bus work together in a real application
- **Deployment Automation**: Azure CLI, the consumption plan, and managing resources from the command line
- **API Design**: Async request patterns — return 202 Accepted immediately, do the slow work in the background
- **Cloud Cost Management**: Consumption pricing, Cosmos DB serverless / free tier, and cleaning up resources when finished

## 📈 Future Projects

- The bakery wholesale orders case (06) started 2026-12-24 — a 14:00 order cutoff and bake sheet for a Sydney wholesale bakery, after the pharmacy stock alerts case (05) finished 2026-12-23.
- More Azure deployment examples and patterns to follow — this collection grows alongside the AWS collection

## 🤝 Contributing

Contributions and suggestions are welcome! If you'd like to add a project or improve the documentation:
- Fork this repository
- Create a feature branch for your changes
- Submit a pull request with a clear description of the improvements

## 📄 License

This project collection is provided for educational and demonstration purposes.
