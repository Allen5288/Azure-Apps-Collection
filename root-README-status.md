### 06 - Functions-BakeryWholesaleOrders

**Technology Stack:** Python, Azure Functions (HTTP + Timer Trigger), Cosmos DB

**Architecture:** Wholesale order cutoff and bake sheet for a Sydney bakery

Cafes order bread and pastries for tomorrow morning, and the whole
business runs on one deadline: orders close at 14:00 Sydney time on the
last baking day before delivery. The bakery does not bake on Sunday, so
Monday's cutoff is Saturday 14:00. `SubmitOrder` validates and prices
each cafe order — pack sizes, the $40 wholesale minimum, delivery
suburbs and runs, GST-inclusive totals in integer cents — and a 15:00
timer trigger (`BakeSheet`, Monday to Saturday) turns the day's orders
into a bake list per product and a packing list per delivery run.
Orders persist in Cosmos DB partitioned by `/delivery_date`, so the
bake sheet reads one partition, and `GET /api/Order/{id}` lets a cafe
check its confirmation.

**Status:** In progress (2 of 5) — day 1 scaffold, catalogue, order
rules with the Sunday-skipping cutoff walk, `SubmitOrder` +
`BakeSheet`; day 2 Cosmos DB persistence behind the store interface
(all-or-nothing configuration, no silent in-memory fallback) and the
order lookup endpoint. Next: send the bake sheet to the bakers and a
cutoff reminder to cafes. No live Azure deploy has been run yet.

[📖 View Project Details](./06%20-%20Functions-BakeryWholesaleOrders/README.md)
