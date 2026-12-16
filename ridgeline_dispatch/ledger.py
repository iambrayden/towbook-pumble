"""Bookkeeping for calls: effective payout and driver pay, RelayFi invoices, payments
received, and driver payouts. All of it is local to Ridgeline Admin."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal

from sqlalchemy import Integer, and_, cast, func, select
from sqlalchemy.orm import Session

from .commission import CENT, parse_money, parse_percent, split_payout
from .models import CallLedger, DriverPayout, DriverPayoutItem, Payment, Record

ZERO = Decimal("0.00")
PAYMENT_METHODS = ["ach", "check", "card", "wire", "cash", "other"]
PAYOUT_METHODS = ["ach", "check", "cash", "zelle", "payroll", "other"]
CLOSED_REASONS = {"": "", "written_off": "Written off", "no_charge": "No charge", "paid_elsewhere": "Paid outside Ridgeline"}
FINISHED = {"completed", "cancelled", "goa"}
BILLABLE = {"completed", "goa"}
STATUS_CHOICES = ["completed", "goa", "cancelled", "waiting", "dispatched", "enroute", "on_scene", "towing", "destination"]

INVOICE_LABELS = {
    "not_invoiced": "Not invoiced",
    "invoiced": "Invoiced",
    "partial": "Partly paid",
    "paid": "Paid",
    "closed": "Closed",
    "no_amount": "No amount",
}


def dec(value) -> Decimal | None:
    return parse_money(value)


def money_str(value: Decimal | None) -> str | None:
    return None if value is None else format(value.quantize(CENT), "f")


@dataclass
class CallMoney:
    status: str
    status_overridden: bool
    payout: Decimal | None
    payout_source: str | None
    driver: str | None
    driver_pay: Decimal | None
    driver_pay_source: str | None
    company_share: Decimal | None
    rate: Decimal | None
    invoice_number: str | None
    invoice_amount: Decimal | None
    payments: Decimal
    balance: Decimal | None
    invoice_status: str
    driver_paid: Decimal
    driver_owed: Decimal | None
    finished: bool
    tracked: bool
    payout_ids: list[int] = field(default_factory=list)

    @property
    def invoice_label(self) -> str:
        return INVOICE_LABELS[self.invoice_status]

    @property
    def driver_pay_state(self) -> str:
        if not self.finished:
            return "open"
        if self.driver_pay is None:
            return "pending"
        if not self.tracked:
            return "before_tracking"
        if self.driver_pay == ZERO and self.driver_paid == ZERO:
            return "no_pay"
        if self.driver_owed is not None and self.driver_owed > ZERO:
            return "owed" if self.driver_paid == ZERO else "short"
        if self.driver_owed is not None and self.driver_owed < ZERO:
            return "overpaid"
        return "paid"


def call_date(rec: Record) -> datetime:
    d = rec.received_at or rec.first_seen_at
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def compute(rec: Record, led: CallLedger | None, payments: Decimal, paid: Decimal, current_rate: Decimal,
            start: date | None, payout_ids: list[int] | None = None) -> CallMoney:
    call_status = (led.status_override if led and led.status_override else None) or rec.status
    override = dec(led.payout_override) if led else None
    towbook = dec(rec.payout)
    if override is not None:
        payout, payout_source = override, "override"
    elif call_status == "cancelled":
        payout, payout_source = ZERO, "cancelled"
    else:
        payout, payout_source = towbook, ("towbook" if towbook is not None else None)
    rate = parse_percent(rec.commission_rate) if rec.commission_rate and override is None else current_rate
    split = split_payout(payout, rate) if payout is not None else None
    dp_override = dec(led.driver_pay_override) if led else None
    if dp_override is not None:
        driver_pay, dp_source = dp_override, "override"
    elif call_status == "cancelled":
        driver_pay, dp_source = ZERO, "cancelled"
    elif split is not None:
        driver_pay, dp_source = split.driver_pay, "rate"
    else:
        driver_pay, dp_source = None, None
    company = (payout - driver_pay) if (payout is not None and driver_pay is not None) else None
    invoice_number = (led.invoice_number or None) if led else None
    inv_amount = dec(led.invoice_amount) if led and led.invoice_amount else payout
    closed = bool(led and led.closed_reason)
    if closed:
        status = "closed"
    elif not invoice_number and payments <= ZERO:
        status = "not_invoiced"
    elif inv_amount is None:
        status = "no_amount"
    elif payments <= ZERO:
        status = "invoiced"
    elif payments < inv_amount:
        status = "partial"
    else:
        status = "paid"
    balance = None if (inv_amount is None or closed or (not invoice_number and payments <= ZERO)) else inv_amount - payments
    finished = call_status in FINISHED
    tracked = start is None or call_date(rec).date() >= start
    owed = (driver_pay - paid) if (driver_pay is not None and finished and tracked) else None
    return CallMoney(call_status, bool(led and led.status_override), payout, payout_source, (led.driver_override if led and led.driver_override else rec.driver),
                     driver_pay, dp_source, company, rate, invoice_number, inv_amount, payments, balance, status,
                     paid, owed, finished, tracked, payout_ids or [])


def bookkeeping_start(store) -> date | None:
    raw = store.get("bookkeeping_start_date") or ""
    try:
        return date.fromisoformat(raw) if raw else None
    except ValueError:
        return None


def current_rate(store) -> Decimal:
    return parse_percent(store.get("driver_commission_percent") or "65")


def load_money(s: Session, records: list[Record], store) -> dict[int, CallMoney]:
    ids = [r.id for r in records]
    if not ids:
        return {}
    ledgers: dict[int, CallLedger] = {}
    pays: dict[int, Decimal] = defaultdict(lambda: ZERO)
    paid: dict[int, Decimal] = defaultdict(lambda: ZERO)
    payout_ids: dict[int, list[int]] = defaultdict(list)
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        for led in s.scalars(select(CallLedger).where(CallLedger.record_id.in_(chunk))):
            ledgers[led.record_id] = led
        for rid, amount in s.execute(select(Payment.record_id, Payment.amount).where(Payment.record_id.in_(chunk))):
            pays[rid] += dec(amount) or ZERO
        q = (select(DriverPayoutItem.record_id, DriverPayoutItem.amount, DriverPayout.id)
             .join(DriverPayout, DriverPayout.id == DriverPayoutItem.payout_id)
             .where(and_(DriverPayoutItem.record_id.in_(chunk), DriverPayout.voided.is_(False))))
        for rid, amount, pid in s.execute(q):
            paid[rid] += dec(amount) or ZERO
            payout_ids[rid].append(pid)
    rate = current_rate(store)
    start = bookkeeping_start(store)
    return {r.id: compute(r, ledgers.get(r.id), pays[r.id], paid[r.id], rate, start, payout_ids[r.id]) for r in records}


def get_ledger(s: Session, record_id: int) -> CallLedger:
    led = s.get(CallLedger, record_id)
    if led is None:
        led = CallLedger(record_id=record_id)
        s.add(led)
    return led


def calls_query(start_dt: datetime | None = None, end_dt: datetime | None = None):
    when = func.coalesce(Record.received_at, Record.first_seen_at)
    q = select(Record).where(Record.kind == "call")
    if start_dt is not None:
        q = q.where(when >= start_dt)
    if end_dt is not None:
        q = q.where(when < end_dt)
    return q.order_by(Record.received_at.is_(None), when.desc(), cast(Record.call_number, Integer).desc(), Record.id.desc())


class LedgerError(ValueError):
    pass


def create_payout(s: Session, driver: str, record_ids: list[int], paid_on: date, method: str, reference: str,
                  note: str, adjustments: list[tuple[str, Decimal]], store, username: str) -> DriverPayout:
    if method not in PAYOUT_METHODS:
        raise LedgerError("Choose a payout method")
    if not record_ids and not adjustments:
        raise LedgerError("Select at least one call or add an adjustment")
    records = list(s.scalars(select(Record).where(and_(Record.id.in_(record_ids), Record.kind == "call")))) if record_ids else []
    if len(records) != len(set(record_ids)):
        raise LedgerError("A selected call no longer exists")
    money = load_money(s, records, store)
    items = []
    for rec in records:
        m = money[rec.id]
        if (m.driver or "") != driver:
            raise LedgerError(f"Call {rec.call_number or rec.source_id} is not assigned to {driver}")
        if m.driver_owed is None or m.driver_owed <= ZERO:
            raise LedgerError(f"Call {rec.call_number or rec.source_id} has nothing owed")
        items.append(DriverPayoutItem(record_id=rec.id, description=f"Call {rec.call_number or rec.source_id}",
                                      amount=money_str(m.driver_owed)))
    for desc, amount in adjustments:
        if amount == ZERO:
            continue
        items.append(DriverPayoutItem(record_id=None, description=desc[:255] or "Adjustment", amount=money_str(amount)))
    total = sum((dec(i.amount) for i in items), ZERO)
    payout = DriverPayout(driver=driver, paid_on=paid_on, method=method, reference=(reference or "")[:128] or None,
                          note=note or None, total=money_str(total), created_by=username)
    s.add(payout)
    s.flush()
    for i in items:
        i.payout_id = payout.id
        s.add(i)
    return payout


def pay_calls(s: Session, record_ids: list[int], paid_on: date, method: str, store, username: str) -> list[DriverPayout]:
    """Marks calls paid to their drivers: one payout per driver for what each call still owes. Calls with
    nothing owed are skipped."""
    records = list(s.scalars(select(Record).where(and_(Record.id.in_(record_ids), Record.kind == "call")))) if record_ids else []
    money = load_money(s, records, store)
    by_driver: dict[str, list[int]] = defaultdict(list)
    for rec in records:
        m = money[rec.id]
        if m.driver and m.driver_owed is not None and m.driver_owed > ZERO:
            by_driver[m.driver].append(rec.id)
    return [create_payout(s, driver, ids, paid_on, method, "", "", [], store, username) for driver, ids in sorted(by_driver.items())]


def unpay_call(s: Session, record_id: int, username: str) -> int:
    """Voids the payouts that cover only this call. A payout shared with other calls is left alone."""
    q = (select(DriverPayout).join(DriverPayoutItem, DriverPayoutItem.payout_id == DriverPayout.id)
         .where(and_(DriverPayoutItem.record_id == record_id, DriverPayout.voided.is_(False))))
    payouts = list(s.scalars(q).unique())
    if not payouts:
        raise LedgerError("This call has no payout to undo")
    for p in payouts:
        others = s.scalar(select(func.count(DriverPayoutItem.id)).where(and_(DriverPayoutItem.payout_id == p.id,
                                                                             DriverPayoutItem.record_id != record_id)))
        if others or s.scalar(select(func.count(DriverPayoutItem.id)).where(and_(DriverPayoutItem.payout_id == p.id,
                                                                                 DriverPayoutItem.record_id.is_(None)))):
            raise LedgerError(f"Payout {p.id} also covers other calls or adjustments. Void it from the payout page.")
    for p in payouts:
        void_payout(s, p.id, username)
    return len(payouts)


def void_payout(s: Session, payout_id: int, username: str) -> DriverPayout:
    p = s.get(DriverPayout, payout_id)
    if p is None:
        raise LedgerError("Payout not found")
    if p.voided:
        raise LedgerError("This payout is already void")
    p.voided = True
    p.voided_at = datetime.now(timezone.utc)
    p.voided_by = username
    return p


def add_payment(s: Session, record_id: int, received_on: date, amount: Decimal, method: str, reference: str,
                note: str, username: str) -> Payment:
    if method not in PAYMENT_METHODS:
        raise LedgerError("Choose a payment method")
    if amount <= ZERO or amount > Decimal("1000000"):
        raise LedgerError("Payment amount must be more than $0.00")
    if s.get(Record, record_id) is None:
        raise LedgerError("Call not found")
    p = Payment(record_id=record_id, received_on=received_on, amount=money_str(amount), method=method,
                reference=(reference or "")[:128] or None, note=note or None, created_by=username)
    s.add(p)
    return p


def parse_amount(text: str, allow_negative: bool = False) -> Decimal | None:
    raw = (text or "").strip()
    if not raw:
        return None
    neg = raw.startswith("-")
    value = parse_money(raw.lstrip("-"))
    if value is None:
        raise LedgerError(f"'{raw[:20]}' is not an amount")
    if neg:
        if not allow_negative:
            raise LedgerError("Amount cannot be negative")
        value = -value
    if abs(value) > Decimal("1000000"):
        raise LedgerError("Amount is too large")
    return value
