"""Staff notification: the morning list, pushed to humans.

An order list nobody looks at is a log line with extra
steps. After the timer raises new alerts, the summary built
here goes out through a sender seam:

- ``LogNotificationSender`` (the default) writes the summary
  to the function log. Local runs and a fresh deployment
  send nothing anywhere until a channel is configured on
  purpose.
- ``WebhookNotificationSender`` posts the same subject/text
  as JSON to an ``https://`` URL from settings, for whatever
  chat or ticketing webhook the pharmacy already uses. It is
  only constructed when ``NOTIFY_CHANNEL=webhook``, and the
  HTTP call goes through an injectable poster so tests never
  touch the network.

Configuration follows the day 2 rule: partial or unknown
settings raise instead of silently falling back. A deployed
app that believes it notifies staff while quietly logging
instead is worse than one that fails loudly at startup.

Sending is deliberately tied to *new* alerts. The timer
re-running the same day creates no alerts (day 1 ids, day 2
409), so it also sends no second notification -- staff get
one morning summary, not one per timer firing. The trade-off
is honest: if the first send fails, a re-run will not retry
it, because no new alerts appear. The order list endpoint
still shows the full list, and the failure is logged as an
error, not swallowed.

Day 4 adds one more send trigger: escalations. An alert
nobody acknowledged overnight (or an order past its
expected delivery) escalates once per day in the check,
and that escalation is sent even when no new alert was
raised -- otherwise the one alert that most needs a human
would be the one nobody hears about. Escalation is
once-per-day by construction, so this cannot become a
notification per timer firing either.
"""

import json
import logging
import os
import urllib.request

from shared.orderlist import build_order_list

logger = logging.getLogger(__name__)

NOTIFY_ENV_VARS = ("NOTIFY_CHANNEL", "NOTIFY_WEBHOOK_URL")


def build_notification(order_list: dict) -> dict:
    """Subject + plain-text body for one day's order list.

    Plain text on purpose: it survives email, chat webhooks
    and a printed page at the counter without a template
    engine. Worst lines first within each supplier group,
    exactly as the order list orders them.
    """
    totals = order_list["totals"]
    check_date = order_list["check_date"]

    if totals["lines"] == 0:
        return {
            "subject": f"Pharmacy stock {check_date}: nothing to order",
            "text": (
                f"Morning stock check for {check_date}: "
                "no lines at or below their reorder point. "
                "Nothing to order."
            ),
        }

    subject = (
        f"Pharmacy order list {check_date}: {totals['lines']} "
        f"line(s) to order, {totals['out_of_stock']} out of stock"
    )
    lines = [
        f"Morning order list for {check_date}: "
        f"{totals['lines']} line(s), "
        f"{totals['out_of_stock']} out of stock, "
        f"{totals['low']} low, "
        f"{totals['units_to_order']} unit(s) to order "
        f"across {totals['suppliers']} supplier group(s).",
    ]
    for group in order_list["groups"]:
        lines.append("")
        lines.append(
            f"{group['supplier_label']} "
            f"({group['lines']} line(s), "
            f"{group['units_to_order']} unit(s)):"
        )
        for item in group["items"]:
            marker = "OUT" if item["status"] == "out_of_stock" else "LOW"
            lines.append(
                f"- [{marker}] {item['sku']} {item['name']}: "
                f"{item['quantity_on_hand']} on hand, "
                f"reorder at {item['reorder_point']}, "
                f"order {item['suggested_order_quantity']}"
            )
    return {"subject": subject, "text": "\n".join(lines)}


def build_escalation_notification(escalated, check_date) -> dict:
    """Subject + text for alerts escalated this morning."""
    lines = [
        f"{len(escalated)} pharmacy stock alert(s) escalated "
        f"on {check_date}: still unacknowledged, or ordered "
        "past the expected delivery date.",
    ]
    for alert in escalated:
        lines.append(
            f"- {alert['sku']} {alert['name']}: "
            f"state {alert.get('state', 'open')}, raised "
            f"{alert.get('check_date')}, escalation level "
            f"{alert.get('escalation_level', 0)}"
        )
    return {
        "subject": (
            f"Pharmacy stock {check_date}: "
            f"{len(escalated)} alert(s) escalated"
        ),
        "text": "\n".join(lines),
    }


class LogNotificationSender:
    """Default sender: the summary lands in the function log."""

    channel = "log"

    def send(self, notification: dict) -> None:
        logger.info(
            "Staff notification (log only): %s\n%s",
            notification["subject"],
            notification["text"],
        )


def _urllib_poster(url: str, payload: dict) -> int:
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
    """Post the summary to a configured https webhook."""

    channel = "webhook"

    def __init__(self, url: str, poster=None):
        if not url or not url.startswith("https://"):
            raise ValueError(
                "NOTIFY_WEBHOOK_URL must be an https:// URL"
            )
        self._url = url
        self._poster = poster or _urllib_poster

    def send(self, notification: dict) -> None:
        status = self._poster(self._url, {
            "subject": notification["subject"],
            "text": notification["text"],
        })
        if not 200 <= status < 300:
            raise RuntimeError(
                f"notification webhook returned HTTP {status}"
            )


def get_sender(env=None):
    """Choose the sender from settings, failing loudly.

    No NOTIFY_* settings (or NOTIFY_CHANNEL=log) means the
    log sender. NOTIFY_CHANNEL=webhook requires the URL.
    Anything else -- an unknown channel, a URL with no
    channel, a webhook channel with no URL -- raises naming
    the variables, never their values.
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
                "NOTIFY_CHANNEL=webhook requires NOTIFY_WEBHOOK_URL"
            )
        return WebhookNotificationSender(url)
    if url and channel != "webhook":
        raise ValueError(
            "NOTIFY_WEBHOOK_URL is set but NOTIFY_CHANNEL is "
            "not 'webhook'; refusing to guess the channel"
        )
    raise ValueError(
        "NOTIFY_CHANNEL must be 'log' or 'webhook'"
    )


def notify_after_check(store, summary: dict, check_date,
                       sender) -> dict:
    """Send the morning summary if this run raised new alerts.

    Builds the list from *all* of today's stored alerts, not
    just the ones this run created, so the summary is the
    whole morning order even if an earlier partial run raised
    some of them. Day 4: escalated alerts are appended to
    that summary, and an escalation-only morning (no new
    alerts) still sends -- once, because escalation itself
    is once per day. A send failure is reported in the
    result and logged, never raised: the alerts are already
    stored, and failing the timer would not un-store them
    or retry the send.
    """
    escalated = summary.get("escalated_alerts") or []
    if summary["alerts_created"] == 0 and not escalated:
        return {"sent": False, "channel": sender.channel,
                "reason": "no new alerts this run"}

    if summary["alerts_created"]:
        order_list = build_order_list(
            store.list_alerts(check_date), check_date
        )
        notification = build_notification(order_list)
        lines = order_list["totals"]["lines"]
        if escalated:
            escalation = build_escalation_notification(
                escalated, check_date.isoformat()
            )
            notification = {
                "subject": notification["subject"]
                + f"; {len(escalated)} escalated",
                "text": notification["text"]
                + "\n\n" + escalation["text"],
            }
    else:
        notification = build_escalation_notification(
            escalated, check_date.isoformat()
        )
        lines = 0
    try:
        sender.send(notification)
    except Exception as exc:
        logger.error(
            "Staff notification via %s failed: %s",
            sender.channel, exc,
        )
        return {"sent": False, "channel": sender.channel,
                "reason": f"send failed: {exc}",
                "subject": notification["subject"]}
    return {"sent": True, "channel": sender.channel,
            "subject": notification["subject"],
            "lines": lines,
            "escalated": len(escalated)}
