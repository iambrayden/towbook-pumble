from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, select

from .models import Event, OutboxMessage, Record


def day_start(tz: str, now: datetime | None = None) -> datetime:
    now = now or datetime.now(timezone.utc)
    local = now.astimezone(ZoneInfo(tz))
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def overview(db, tz: str, include_financials: bool) -> dict:
    since = day_start(tz)
    with db.session() as s:
        def count_events(types):
            return s.scalar(select(func.count(Event.id)).where(and_(Event.event_type.in_(types), Event.created_at >= since))) or 0

        out = {
            "offers_today": count_events(["offer_received"]),
            "awarded_today": count_events(["offer_awarded"]),
            "accepted_waiting": s.scalar(select(func.count(Record.id)).where(and_(Record.kind == "offer", Record.status == "accepted"))) or 0,
            "missed_today": count_events(["offer_expired", "offer_declined", "offer_not_awarded", "offer_cancelled", "offer_unlisted"]),
            "pending_offers": s.scalar(select(func.count(Record.id)).where(and_(Record.kind == "offer", Record.status == "pending", Record.listed.is_(True)))) or 0,
            "active_calls": s.scalar(select(func.count(Record.id)).where(and_(Record.kind == "call", Record.listed.is_(True), Record.status.notin_(["completed", "cancelled"])))) or 0,
            "completed_today": count_events(["call_completed"]),
            "outbox_pending": s.scalar(select(func.count(OutboxMessage.id)).where(OutboxMessage.status == "pending")) or 0,
            "outbox_dead": s.scalar(select(func.count(OutboxMessage.id)).where(OutboxMessage.status == "dead")) or 0,
            "sent_24h": s.scalar(select(func.count(OutboxMessage.id)).where(and_(OutboxMessage.status == "sent", OutboxMessage.sent_at >= datetime.now(timezone.utc) - timedelta(hours=24)))) or 0,
        }
        if include_financials:
            done_today = select(Event.record_id).where(and_(Event.event_type == "call_completed", Event.created_at >= since))
            payouts = s.scalars(select(Record).where(and_(Record.kind == "call", Record.status == "completed", Record.id.in_(done_today)))).all()
            total = sum((Decimal(r.payout) for r in payouts if r.payout), Decimal("0.00"))
            driver = sum((Decimal(r.driver_pay) for r in payouts if r.driver_pay), Decimal("0.00"))
            out["completed_payout_today"] = total
            out["completed_driver_pay_today"] = driver
            out["completed_company_today"] = total - driver
            out["completed_missing_payout_today"] = sum(1 for r in payouts if not r.payout)
    return out
