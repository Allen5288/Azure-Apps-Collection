"""Sending the bake sheet to the bakers and cutoff reminders to cafes.

Day 1 logged the bake sheet as JSON, which is only useful to
whoever reads function logs. Day 3 pushes two messages to humans:

- At 15:00, after cutoff, the bake sheet goes to the bakers --
  bake list first (what to make), then the packing list by run.
  An empty day still sends: "no orders" from the system is
  information, silence could just mean the timer died.
- At 12:00, two hours before cutoff, cafes that ordered for the
  same delivery day last week but have not ordered for the
  upcoming delivery get one reminder. Last week is the signal:
  a cafe that ordered Monday bread last week probably wants it
  this week too, and 12:00 still leaves time to act.

Both go through a sender seam, the same shape as the earlier
cases in this collection:

- ``LogNotificationSender`` (the default) writes the message to
  the function log. Local runs and a fresh deployment send
  nothing anywhere until a channel is configured on purpose.
- ``WebhookNotificationSender`` posts ``{kind, to, subject,
  text}`` as JSON to an ``https://`` URL from settings, for
  whatever chat or ticketing webhook the bakery already uses;
  ``to`` is the cafe's contact email for a reminder and ``None``
  for the bakers' sheet, so the receiving end can route it.
  The HTTP call goes through an injectable poster so tests
  never touch the network. There is no email provider wired up
  yet -- that is a deployment choice, not something to fake.

Configuration follows the day-2 rule: partial or unknown
settings raise instead of silently falling back to the log. A
deployed app that believes it messages the bakers while quietly
logging instead is worse than one that fails loudly.

Sends are claimed before they are sent. Each message has a
deterministic id (``bake-sheet:<delivery date>``,
``cutoff-reminder:<delivery date>:<cafe>``) and the store
records the claim first (see ``claim_notification`` in
``shared/store.py``), so a timer re-run or a second instance
cannot send the same sheet or reminder twice. The honest
trade-off: if the send itself then fails, the claim stands and
a re-run will not retry it -- the failure is logged as an
error and reported in the result, never swallowed. At bakery
volume, one missed message that a human can see in the log
beats bakers getting the sheet twice and baking double.
"""

import hashlib
import json
import logging
import os
import urllib.request
from datetime import timedelta

from shared.orders import cutoff_for, earliest_delivery

logger = logging.getLogger(__name__)

NOTIFY_ENV_VARS = ("NOTIFY_CHANNEL", "NOTIFY_WEBHOOK_URL")


def _money(cents):
    return f"${cents / 100:.2f}"


def build_bake_sheet_message(sheet):
    """Subject + plain-text body for the bakers.

    Plain text on purpose: it survives a chat webhook, an email
    and a printed page taped to the oven without a template
    engine. Bake list first because that is the first job of
    the night; the packing list by run comes after.
    """
    delivery = sheet["delivery_date"]
    if sheet["order_count"] == 0:
        return {
            "kind": "bake_sheet",
            "to": None,
            "subject": f"Bake sheet {delivery}: no orders",
            "text": (
                f"No confirmed orders for delivery on {delivery}. "
                "Nothing to bake for wholesale tonight."
            ),
        }

    items = sum(line["quantity"] for line in sheet["bake_list"])
    subject = (
        f"Bake sheet {delivery}: {sheet['order_count']} order(s), "
        f"{items} item(s), {_money(sheet['grand_total_cents'])}"
    )
    lines = [f"Bake list for delivery on {delivery}:"]
    for line in sheet["bake_list"]:
        lines.append(
            f"- {line['sku']} {line['name']}: {line['quantity']} "
            f"({line['cafes']} cafe(s))"
        )
    lines.append("")
    lines.append("Packing list by run:")
    for run in sheet["runs"]:
        lines.append(f"{run['run']} ({_money(run['total_cents'])}):")
        for order in run["orders"]:
            packed = ", ".join(
                f"{item['sku']} x{item['quantity']}"
                for item in order["items"]
            )
            lines.append(
                f"- {order['cafe_name']} ({order['suburb']}): {packed}"
            )
    return {"kind": "bake_sheet", "to": None,
            "subject": subject, "text": "\n".join(lines)}


def cafes_to_remind(last_week_orders, upcoming_orders):
    """Cafes that ordered last week but not for the upcoming day.

    Identity is the cafe name, case-insensitively: there is no
    cafe id or account yet (``cafe_name`` is free text, the
    same limit day 2 noted for partitioning), so "Corner Cup"
    and "corner cup" are one cafe and a renamed cafe looks
    new. The reminder goes to the contact email on the cafe's
    most recent last-week order. Cancelled orders count for
    neither side -- a cafe that cancelled last week has not
    shown a habit, and one that cancelled for tomorrow has
    already decided (cancellation itself lands on day 4; the
    status filter is here so the rule is right when it does).
    """
    upcoming = {
        order["cafe_name"].strip().casefold()
        for order in upcoming_orders
        if order["status"] == "confirmed"
    }
    latest = {}
    for order in last_week_orders:
        if order["status"] != "confirmed":
            continue
        key = order["cafe_name"].strip().casefold()
        if key in upcoming:
            continue
        if key not in latest or order["created_at"] > latest[key]["created_at"]:
            latest[key] = order
    return [
        {"cafe_name": order["cafe_name"],
         "contact_email": order["contact_email"]}
        for _, order in sorted(latest.items())
    ]


def build_reminder_message(cafe, delivery, cutoff):
    """One cafe's cutoff reminder, two hours before orders close."""
    delivery_text = delivery.strftime("%A %d %B")
    cutoff_text = cutoff.strftime("%H:%M")
    return {
        "kind": "cutoff_reminder",
        "to": cafe["contact_email"],
        "subject": (
            f"Orders for {delivery_text} close at {cutoff_text} today"
        ),
        "text": (
            f"Hi {cafe['cafe_name']},\n\n"
            f"You ordered for delivery last {delivery.strftime('%A')}, "
            f"but we have no order from you for {delivery_text} yet. "
            f"Orders close at {cutoff_text} Sydney time today -- "
            "reply or place your order before then and it will be "
            "baked tonight.\n\n"
            "If you do not need bread tomorrow, no action needed; "
            "this is the only reminder we send."
        ),
    }


class LogNotificationSender:
    """Default sender: the message lands in the function log."""

    channel = "log"

    def send(self, message):
        logger.info(
            "Notification (log only) kind=%s to=%s: %s\n%s",
            message["kind"], message["to"],
            message["subject"], message["text"],
        )


def _urllib_poster(url, payload):
    """POST JSON, return the HTTP status. Real network: only
    used when a webhook channel is configured in Azure."""
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return response.status


class WebhookNotificationSender:
    """Post the message to a configured https webhook."""

    channel = "webhook"

    def __init__(self, url, poster=None):
        if not url or not url.startswith("https://"):
            raise ValueError("NOTIFY_WEBHOOK_URL must be an https:// URL")
        self._url = url
        self._poster = poster or _urllib_poster

    def send(self, message):
        status = self._poster(self._url, {
            "kind": message["kind"],
            "to": message["to"],
            "subject": message["subject"],
            "text": message["text"],
        })
        if not 200 <= status < 300:
            raise RuntimeError(
                f"notification webhook returned HTTP {status}")


def get_sender(env=None):
    """Choose the sender from settings, failing loudly.

    No NOTIFY_* settings (or NOTIFY_CHANNEL=log) means the log
    sender. NOTIFY_CHANNEL=webhook requires the URL. Anything
    else -- an unknown channel, a URL with no channel, a
    webhook channel with no URL -- raises naming the variables,
    never their values.
    """
    env = os.environ if env is None else env
    values = {name: (env.get(name) or "").strip()
              for name in NOTIFY_ENV_VARS}
    channel = values["NOTIFY_CHANNEL"].casefold()
    url = values["NOTIFY_WEBHOOK_URL"]

    if not channel and not url:
        return LogNotificationSender()
    if channel == "log" and not url:
        return LogNotificationSender()
    if channel == "webhook":
        if not url:
            raise ValueError(
                "NOTIFY_CHANNEL=webhook requires NOTIFY_WEBHOOK_URL")
        return WebhookNotificationSender(url)
    if url and channel != "webhook":
        raise ValueError(
            "NOTIFY_WEBHOOK_URL is set but NOTIFY_CHANNEL is not "
            "'webhook'; refusing to guess the channel")
    raise ValueError("NOTIFY_CHANNEL must be 'log' or 'webhook'")


def _send_claimed(store, sender, notification_id, delivery_date,
                  message):
    """Claim, then send. See the module docstring for why the
    claim comes first and what a failed send means."""
    claimed = store.claim_notification(
        notification_id, delivery_date,
        message["kind"], message["to"])
    if not claimed:
        return {"sent": False, "channel": sender.channel,
                "reason": "already sent", "subject": message["subject"]}
    try:
        sender.send(message)
    except Exception as exc:
        logger.error(
            "Notification %s via %s failed: %s",
            notification_id, sender.channel, exc)
        return {"sent": False, "channel": sender.channel,
                "reason": f"send failed: {exc}",
                "subject": message["subject"]}
    return {"sent": True, "channel": sender.channel,
            "subject": message["subject"]}


def send_bake_sheet(store, sender, sheet):
    """Send one delivery day's bake sheet to the bakers, once."""
    delivery_date = sheet["delivery_date"]
    return _send_claimed(
        store, sender, f"bake-sheet:{delivery_date}", delivery_date,
        build_bake_sheet_message(sheet))


def run_cutoff_reminders(store, sender, now):
    """Remind last week's cafes that have not ordered yet.

    ``now`` is a Sydney-aware datetime (the 12:00 timer). The
    upcoming delivery is the first whose cutoff has not passed
    -- tomorrow, or Monday when run on Saturday, reusing the
    day-1 cutoff walk. Guards, because a timer can fire late
    or be run by hand: on Sunday, or once the cutoff day is
    not today / the cutoff has passed, nothing is sent and the
    summary says why. A reminder after cutoff would only tell
    a cafe what it can no longer fix.
    """
    delivery = earliest_delivery(now)
    cutoff = cutoff_for(delivery)
    summary = {
        "delivery_date": delivery.isoformat(),
        "cutoff": cutoff.isoformat(),
        "reminded": [],
        "skipped": None,
    }
    if now.weekday() == 6:
        summary["skipped"] = "Sunday: the bakery does not bake"
        return summary
    if cutoff.date() != now.date() or now >= cutoff:
        summary["skipped"] = "cutoff is not later today"
        return summary

    last_week = (delivery - timedelta(days=7)).isoformat()
    cafes = cafes_to_remind(
        store.list_for_date(last_week),
        store.list_for_date(delivery.isoformat()),
    )
    for cafe in cafes:
        # The cafe name is free text, so the claim id hashes it
        # rather than embedding whatever was typed.
        cafe_key = hashlib.sha256(
            cafe["cafe_name"].strip().casefold().encode()
        ).hexdigest()[:12]
        result = _send_claimed(
            store, sender,
            f"cutoff-reminder:{delivery.isoformat()}:{cafe_key}",
            delivery.isoformat(),
            build_reminder_message(cafe, delivery, cutoff))
        summary["reminded"].append({
            "cafe_name": cafe["cafe_name"],
            "contact_email": cafe["contact_email"],
            **result,
        })
    return summary
