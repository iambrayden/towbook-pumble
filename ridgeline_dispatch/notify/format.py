"""Event routing and message text.

Driver-facing channels never receive the Towbook payout, the company share, the
commission rate or anything that reveals them. Only the driver's own pay is shown,
and it reads "Pending" whenever the payout is unknown.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from ..commission import fmt_money, fmt_percent
from ..store import ADMIN_CHANNELS

ROUTES: dict[str, str] = {
    "offer_received": "dispatch",
    "offer_accepted": "call-updates",
    "offer_awarded": "dispatch",
    "offer_not_awarded": "missed-calls",
    "offer_declined": "missed-calls",
    "offer_expired": "missed-calls",
    "offer_cancelled": "missed-calls",
    "offer_unlisted": "missed-calls",
    "offer_status_changed": "call-updates",
    "call_created": "dispatch",
    "manual_call_created": "dispatch",
    "call_status_changed": "call-updates",
    "call_driver_assigned": "call-updates",
    "call_completed": "completed-calls",
    "call_cancelled": "call-updates",
    "payout_changed": "call-updates",
    "integration_auth_expired": "dispatch-errors",
    "integration_unavailable": "dispatch-errors",
    "integration_error": "dispatch-errors",
    "integration_recovered": "dispatch-errors",
    "delivery_failed": "dispatch-errors",
    "initial_sync": "dispatch-admin",
    "test_message": "dispatch-admin",
}

ADMIN_COPY = {"offer_received", "offer_awarded", "call_created", "manual_call_created", "call_completed", "payout_changed"}

TITLES = {
    "offer_received": "New dispatch offer",
    "offer_accepted": "Offer accepted, waiting for award confirmation from Towbook",
    "offer_awarded": "Offer awarded (confirmed by Towbook)",
    "offer_not_awarded": "Offer not awarded",
    "offer_declined": "Offer declined",
    "offer_expired": "Offer expired",
    "offer_cancelled": "Offer cancelled",
    "offer_unlisted": "Offer no longer listed in Towbook (outcome not reported)",
    "offer_status_changed": "Offer status changed",
    "call_created": "New call",
    "manual_call_created": "New manual call",
    "call_status_changed": "Call status update",
    "call_driver_assigned": "Driver assigned",
    "call_completed": "Call completed",
    "call_cancelled": "Call cancelled",
    "payout_changed": "Pay updated",
}

STATUS_LABELS = {
    "pending": "Waiting for response", "accepted": "Accepted, awaiting award", "awarded": "Awarded",
    "not_awarded": "Not awarded", "declined": "Declined", "expired": "Expired", "waiting": "Waiting",
    "dispatched": "Dispatched", "enroute": "En route", "on_scene": "On scene", "towing": "Towing",
    "destination": "At destination", "completed": "Completed", "cancelled": "Cancelled", "goa": "GOA",
}


def status_label(status: str | None, raw: str | None) -> str:
    if status and status != "unknown" and status in STATUS_LABELS:
        return STATUS_LABELS[status]
    if raw:
        return f"Towbook status {raw} (not mapped yet)" if str(raw).isdigit() else str(raw)
    return "Unknown"


_MENTION = re.compile(r"@(channel|here|everyone|all)\b", re.I)


def clean(value, limit: int = 300) -> str:
    if value is None:
        return ""
    text = unicodedata.normalize("NFKC", str(value))
    text = "".join(ch for ch in text if ch in "\n\t" or unicodedata.category(ch)[0] != "C")
    text = text.replace("\n", " ").replace("\t", " ")
    text = _MENTION.sub(lambda m: "@​" + m.group(1), text)
    text = text.replace("<!", "< !")
    text = re.sub(r"\s{2,}", " ", text).strip()
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def local_time(dt: datetime | None, tz: str) -> str:
    if dt is None:
        return "Unknown"
    return dt.astimezone(ZoneInfo(tz)).strftime("%b %d %I:%M %p %Z")


@dataclass
class Target:
    channel: str
    audience: str


def targets_for(event_type: str, settings: dict, has_webhook) -> list[Target]:
    primary = ROUTES.get(event_type)
    if primary is None:
        return []
    channels = settings.get("channels") or {}
    if settings.get("single_channel_mode"):
        audience = settings.get("single_channel_audience", "driver")
        if not has_webhook("single"):
            return []
        if audience == "admin":
            return [Target("single", "admin")]
        return [Target("single", "driver")]
    out = []
    wanted = [primary]
    if event_type in ADMIN_COPY and primary not in ADMIN_CHANNELS:
        wanted.append("dispatch-admin")
    for ch in wanted:
        if not (channels.get(ch) or {}).get("enabled", True):
            continue
        if not has_webhook(ch):
            continue
        out.append(Target(ch, "admin" if ch in ADMIN_CHANNELS else "driver"))
    return out


def render(event_type: str, rec: dict | None, data: dict, audience: str, tz: str) -> str:
    if rec is None:
        title = data.get("title") or event_type.replace("_", " ").capitalize()
        body = clean(data.get("message", ""), 1500)
        return f"[Ridgeline Admin] {clean(title, 120)}\n{body}".strip()

    title = TITLES.get(event_type, event_type.replace("_", " ").capitalize())
    kind = rec.get("kind")
    ident = rec.get("call_number") or rec.get("source_id")
    label = "Call" if kind == "call" else "Offer"
    lines = [f"{title}", f"{label}: {clean(ident, 64)}"]

    def add(name, value, limit=300):
        if value not in (None, ""):
            lines.append(f"{name}: {clean(value, limit)}")

    add("Account", rec.get("account"))
    add("Service", rec.get("service"))
    add("Pickup", rec.get("pickup"))
    add("Destination", rec.get("destination"))
    add("Vehicle", rec.get("vehicle"))
    if rec.get("eta_minutes") is not None:
        add("Requested ETA", f"{rec['eta_minutes']} min")
    add("Driver", rec.get("driver"))
    add("Status", status_label(rec.get("status"), rec.get("raw_status")))
    if kind == "offer" and rec.get("expires_at") is not None and event_type == "offer_received":
        lines.append(f"Expires: {local_time(rec['expires_at'], tz)}")
    if data.get("previous_status") and event_type in ("call_status_changed", "offer_status_changed"):
        add("Previous status", data["previous_status"])
    if data.get("first_seen_terminal"):
        lines.append("Note: first seen by Ridgeline Admin already in this state.")
    if event_type == "call_created" and rec.get("linked_id"):
        add("From offer", rec.get("linked_id"))

    if kind == "call" and rec.get("status") == "cancelled":
        lines.append("Driver pay: $0.00 (cancelled)")
    else:
        lines.append(f"Driver pay: {fmt_money(rec.get('driver_pay'))}")
    if event_type == "payout_changed" and audience == "driver" and data.get("previous_driver_pay") != rec.get("driver_pay"):
        lines.append(f"Previous driver pay: {fmt_money(data.get('previous_driver_pay'))}")

    if audience == "admin":
        if kind == "call" and rec.get("status") == "cancelled":
            lines.append("Towbook payout: $0.00 (cancelled)")
            lines.append("Company share: $0.00")
        else:
            lines.append(f"Towbook payout: {fmt_money(rec.get('payout'))}")
            lines.append(f"Company share: {fmt_money(rec.get('company_share'))}")
        lines.append(f"Driver rate: {fmt_percent(rec.get('commission_rate'))}")
        if event_type == "payout_changed":
            lines.append(f"Previous payout: {fmt_money(data.get('previous_payout'))}")

    return "\n".join(lines)
