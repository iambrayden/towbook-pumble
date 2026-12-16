"""Admin pages for calls, billing, driver payouts and reports."""
from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import and_, or_, select

from .. import ledger, reports
from ..ledger import (
    CLOSED_REASONS, INVOICE_LABELS, PAYMENT_METHODS, PAYOUT_METHODS, ZERO, LedgerError, call_date, get_ledger,
    load_money, money_str, parse_amount,
)
from ..models import CallLedger, DriverPayout, DriverPayoutItem, Event, OutboxMessage, Payment, Record
from ..notify.format import clean, status_label
from ..security import csrf_ok, sees_financials

PER_PAGE = 100
PAY_STATES = {
    "owed": "Owed", "short": "Partly paid", "paid": "Paid", "pending": "Pay pending", "open": "Call open",
    "before_tracking": "Before tracking", "overpaid": "Overpaid", "no_pay": "No driver pay",
}


@dataclass
class Range:
    start: date | None
    end: date | None

    def bounds(self, tz: str) -> tuple[datetime | None, datetime | None]:
        zone = ZoneInfo(tz)
        lo = datetime.combine(self.start, time.min, tzinfo=zone).astimezone(timezone.utc) if self.start else None
        hi = datetime.combine(self.end + timedelta(days=1), time.min, tzinfo=zone).astimezone(timezone.utc) if self.end else None
        return lo, hi


def parse_day(text: str | None) -> date | None:
    try:
        return date.fromisoformat((text or "").strip()) if text and text.strip() else None
    except ValueError:
        return None


def safe_next(value: str | None, default: str) -> str:
    v = (value or "").strip()
    if v.startswith("/") and not v.startswith("//") and "\\" not in v and len(v) < 500:
        return v
    return default


def register(app: FastAPI, h: SimpleNamespace) -> None:
    db = h.db
    store = h.services.store
    require = h.require
    page = h.page
    back = h.back

    def today() -> date:
        return datetime.now(ZoneInfo(h.tzname())).date()

    async def read_form(request: Request, user):
        form = await request.form()
        if not csrf_ok(user.csrf, form.get("csrf")):
            raise HTTPException(status_code=403, detail="Form expired. Reload the page and try again.")
        return form

    def calls_with_money(s, q) -> list[tuple[Record, ledger.CallMoney]]:
        recs = list(s.scalars(q))
        money = load_money(s, recs, store)
        return [(r, money[r.id]) for r in recs]

    def search_cond(q: str):
        like = f"%{q.replace('%', '').replace('_', '')}%"
        inv_ids = select(CallLedger.record_id).where(CallLedger.invoice_number.ilike(like))
        return or_(Record.source_id.ilike(like), Record.call_number.ilike(like), Record.account.ilike(like),
                   Record.pickup.ilike(like), Record.destination.ilike(like), Record.vehicle.ilike(like),
                   Record.driver.ilike(like), Record.service.ilike(like), Record.id.in_(inv_ids))

    def call_filters(request: Request) -> dict:
        qp = request.query_params
        f = {k: (qp.get(k) or "").strip()[:100] for k in ("q", "status", "driver", "account", "service", "inv", "pay", "imported", "view")}
        if "from" in qp or "to" in qp:
            f["from"] = parse_day(qp.get("from"))
            f["to"] = parse_day(qp.get("to"))
        else:
            f["from"] = today() - timedelta(days=29)
            f["to"] = None
        return f

    def filtered_calls(s, f: dict, fin: bool) -> list[tuple[Record, ledger.CallMoney]]:
        lo, hi = Range(f["from"], f["to"]).bounds(h.tzname())
        q = ledger.calls_query(lo, hi)
        if f["account"]:
            q = q.where(Record.account == f["account"])
        if f["service"]:
            q = q.where(Record.service == f["service"])
        if f["imported"] == "only":
            q = q.where(Record.imported.is_(True))
        elif f["imported"] == "hide":
            q = q.where(Record.imported.is_(False))
        if f["q"]:
            q = q.where(search_cond(f["q"]))
        rows = calls_with_money(s, q)
        if f["status"]:
            rows = [(r, m) for r, m in rows if m.status == f["status"]]
        if f["driver"]:
            rows = [(r, m) for r, m in rows if (m.driver or "") == f["driver"] or (f["driver"] == "-" and not m.driver)]
        if fin and f["inv"] in INVOICE_LABELS:
            rows = [(r, m) for r, m in rows if m.invoice_status == f["inv"]]
        if fin and f["inv"] == "needs":
            rows = [(r, m) for r, m in rows if m.finished and m.tracked and m.invoice_status == "not_invoiced"]
        if fin and f["pay"] in PAY_STATES:
            rows = [(r, m) for r, m in rows if m.driver_pay_state == f["pay"]]
        return rows

    def query_without(f: dict, *drop: str, **extra) -> str:
        out = {}
        for k, v in f.items():
            if k in drop:
                continue
            if isinstance(v, date):
                v = v.isoformat()
            if k in ("from", "to"):
                out[k] = v or ""
            elif v:
                out[k] = v
        out.update({k: v for k, v in extra.items() if v not in (None, "")})
        return urlencode(out)

    def choices(s) -> dict:
        def distinct(col):
            return [v for (v,) in s.execute(select(col).where(and_(Record.kind == "call", col.is_not(None))).distinct().order_by(col)) if v]
        drivers = set(distinct(Record.driver)) | {v for (v,) in s.execute(select(CallLedger.driver_override).where(CallLedger.driver_override.is_not(None)).distinct()) if v}
        return {"accounts": distinct(Record.account), "services": distinct(Record.service), "drivers": sorted(drivers),
                "statuses": sorted({v for (v,) in s.execute(select(Record.status).where(Record.kind == "call").distinct())}
                                   | set(ledger.STATUS_CHOICES))}

    @app.get("/calls", response_class=HTMLResponse)
    async def calls(request: Request, page_no: int = 1, user=Depends(require("viewer"))):
        fin = sees_financials(user.role)
        f = call_filters(request)
        if f["view"] == "offers":
            return await offers_list(request, user, f, page_no)

        def work():
            with db.session() as s:
                rows = filtered_calls(s, f, fin)
                return rows, choices(s)

        rows, opts = await asyncio.to_thread(work)
        page_no = max(1, page_no)
        pages = max(1, (len(rows) + PER_PAGE - 1) // PER_PAGE)
        shown = rows[(page_no - 1) * PER_PAGE: page_no * PER_PAGE]
        totals = None
        if fin:
            priced = [m for _, m in rows if m.finished and m.payout is not None]
            totals = {"gross": sum((m.payout for m in priced), ZERO),
                      "driver": sum((m.driver_pay or ZERO for m in priced), ZERO),
                      "company": sum((m.company_share or ZERO for m in priced), ZERO),
                      "balance": sum((m.balance for _, m in rows if m.balance is not None and m.balance > ZERO), ZERO),
                      "pending": sum(1 for _, m in rows if m.finished and m.payout is None)}
        return page(request, "calls.html", user, rows=shown, total=len(rows), f=f, opts=opts, totals=totals,
                    page_no=page_no, pages=pages, qs=query_without(f), inv_labels=INVOICE_LABELS, pay_states=PAY_STATES,
                    today=today(), payout_methods=PAYOUT_METHODS)

    async def offers_list(request: Request, user, f: dict, page_no: int):
        lo, hi = Range(f["from"], f["to"]).bounds(h.tzname())

        def work():
            from sqlalchemy import func
            when = func.coalesce(Record.received_at, Record.first_seen_at)
            q = select(Record).where(Record.kind == "offer")
            if lo:
                q = q.where(when >= lo)
            if hi:
                q = q.where(when < hi)
            if f["status"]:
                q = q.where(Record.status == f["status"])
            if f["q"]:
                q = q.where(search_cond(f["q"]))
            with db.session() as s:
                return list(s.scalars(q.order_by(when.desc()).limit(1000)))

        rows = await asyncio.to_thread(work)
        return page(request, "offers.html", user, rows=rows, f=f, qs=query_without(f))

    @app.get("/calls.csv")
    async def calls_csv(request: Request, user=Depends(require("admin"))):
        f = call_filters(request)

        def work():
            with db.session() as s:
                return reports.calls_csv(filtered_calls(s, f, True), h.tzname())

        body = await asyncio.to_thread(work)
        store.audit(user.username, "export_calls_csv", query_without(f))
        return Response(body, media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="ridgeline-calls.csv"'})

    @app.get("/calls/{rid}", response_class=HTMLResponse)
    async def call_detail(request: Request, rid: int, user=Depends(require("viewer"))):
        fin = sees_financials(user.role)
        with db.session() as s:
            row = s.get(Record, rid)
            if row is None:
                raise HTTPException(404, "Not found")
            events = list(s.scalars(select(Event).where(Event.record_id == rid).order_by(Event.id)))
            msgs = list(s.scalars(select(OutboxMessage).where(OutboxMessage.event_id.in_([e.id for e in events])).order_by(OutboxMessage.id))) if events else []
            m = led = None
            payments: list = []
            items: list = []
            same_invoice: list = []
            if row.kind == "call":
                m = load_money(s, [row], store)[row.id]
                if fin:
                    led = s.get(CallLedger, rid)
                    payments = list(s.scalars(select(Payment).where(Payment.record_id == rid).order_by(Payment.received_on, Payment.id)))
                    items = list(s.execute(select(DriverPayoutItem, DriverPayout).join(DriverPayout, DriverPayout.id == DriverPayoutItem.payout_id)
                                           .where(DriverPayoutItem.record_id == rid).order_by(DriverPayout.paid_on)))
                    if led and led.invoice_number:
                        same_invoice = list(s.scalars(select(Record).join(CallLedger, CallLedger.record_id == Record.id)
                                                      .where(and_(CallLedger.invoice_number == led.invoice_number, Record.id != rid)).limit(50)))
            drivers = choices(s)["drivers"] if fin and row.kind == "call" else []
            s.expunge_all()
        if not fin:
            msgs = [x for x in msgs if x.audience != "admin"]
        raw = None
        if fin and row.raw_json:
            try:
                raw = json.dumps(json.loads(row.raw_json), indent=2)[:50000]
            except ValueError:
                raw = None
        return page(request, "call_detail.html", user, r=row, m=m, led=led, payments=payments, items=items,
                    same_invoice=same_invoice, events=events, msgs=msgs, raw=raw, closed_reasons=CLOSED_REASONS,
                    payment_methods=PAYMENT_METHODS, today=today(), pay_states=PAY_STATES,
                    status_choices=ledger.STATUS_CHOICES, drivers=drivers)

    @app.post("/calls/{rid}/books")
    async def call_books(request: Request, rid: int, user=Depends(require("admin"))):
        form = await read_form(request, user)
        dest = f"/calls/{rid}"
        try:
            inv_amount = parse_amount(form.get("invoice_amount", ""))
            payout_override = parse_amount(form.get("payout_override", ""))
            dp_override = parse_amount(form.get("driver_pay_override", ""))
        except LedgerError as exc:
            return back(dest, err=str(exc))
        inv_date_raw = (form.get("invoice_date") or "").strip()
        inv_date = parse_day(inv_date_raw)
        if inv_date_raw and inv_date is None:
            return back(dest, err="Invoice date is not a date")
        reason = form.get("closed_reason") or ""
        if reason not in CLOSED_REASONS:
            return back(dest, err="Unknown close reason")
        with db.session() as s:
            driver_choice = clean(form.get("driver_override") or "", 255)
            if driver_choice and driver_choice not in choices(s)["drivers"]:
                return back(dest, err="Pick a driver from the list")
            rec = s.get(Record, rid)
            if rec is None or rec.kind != "call":
                raise HTTPException(404, "Not found")
            led = get_ledger(s, rid)
            new = {
                "invoice_number": clean(form.get("invoice_number") or "", 64) or None,
                "invoice_date": inv_date,
                "invoice_amount": money_str(inv_amount),
                "closed_reason": reason or None,
                "payout_override": money_str(payout_override),
                "driver_pay_override": money_str(dp_override),
                "driver_override": clean(form.get("driver_override") or "", 255) or None,
                "admin_notes": (form.get("admin_notes") or "").strip()[:5000] or None,
            }
            changed = [k for k, v in new.items() if getattr(led, k) != v]
            for k, v in new.items():
                setattr(led, k, v)
            led.updated_by = user.username
            label = rec.call_number or rec.source_id
        if changed:
            store.audit(user.username, "call_books_saved", f"call {label}: {', '.join(changed)}")
        return back(dest, msg="Saved" if changed else "No changes")

    @app.post("/calls/{rid}/payments")
    async def call_payment(request: Request, rid: int, user=Depends(require("admin"))):
        form = await read_form(request, user)
        dest = safe_next(form.get("next"), f"/calls/{rid}")
        try:
            amount = parse_amount(form.get("amount", ""))
            if amount is None:
                raise LedgerError("Enter the amount received")
            received = parse_day(form.get("received_on")) or today()
            with db.session() as s:
                number = clean(form.get("invoice_number") or "", 64)
                if number:
                    led = get_ledger(s, rid)
                    led.invoice_number = number
                    led.updated_by = user.username
                p = add_payment_checked(s, rid, received, amount, form, user.username)
                rec = s.get(Record, rid)
                label = rec.call_number or rec.source_id
                amount_s = p.amount
        except LedgerError as exc:
            return back(dest, err=str(exc))
        store.audit(user.username, "payment_added", f"call {label}: {amount_s}")
        return back(dest, msg=f"Payment of ${Decimal(amount_s):,.2f} recorded for call {label}")

    def add_payment_checked(s, rid, received, amount, form, username):
        rec = s.get(Record, rid)
        if rec is None or rec.kind != "call":
            raise LedgerError("Call not found")
        return ledger.add_payment(s, rid, received, amount, form.get("method") or "", clean(form.get("reference") or "", 128),
                                  (form.get("note") or "").strip()[:2000], username)

    @app.post("/calls/{rid}/invoice")
    async def call_invoice(request: Request, rid: int, user=Depends(require("admin"))):
        form = await read_form(request, user)
        dest = safe_next(form.get("next"), f"/calls/{rid}")
        number = clean(form.get("invoice_number") or "", 64)
        with db.session() as s:
            rec = s.get(Record, rid)
            if rec is None or rec.kind != "call":
                raise HTTPException(404, "Not found")
            led = get_ledger(s, rid)
            old = led.invoice_number
            led.invoice_number = number or None
            if number and not led.invoice_date:
                led.invoice_date = today()
            led.updated_by = user.username
            label = rec.call_number or rec.source_id
        if old != (number or None):
            store.audit(user.username, "invoice_saved", f"call {label}: {old or 'none'} -> {number or 'none'}")
        return back(dest, msg=f"Invoice {number} saved for call {label}" if number else f"Invoice number removed from call {label}")

    @app.post("/calls/{rid}/status")
    async def call_status(request: Request, rid: int, user=Depends(require("admin"))):
        form = await read_form(request, user)
        dest = safe_next(form.get("next"), f"/calls/{rid}")
        status = form.get("status") or ""
        if status and status not in ledger.STATUS_CHOICES:
            return back(dest, err="Unknown status")
        with db.session() as s:
            rec = s.get(Record, rid)
            if rec is None or rec.kind != "call":
                raise HTTPException(404, "Not found")
            led = get_ledger(s, rid)
            old = led.status_override
            led.status_override = status or None
            led.updated_by = user.username
            label = rec.call_number or rec.source_id
        if old != (status or None):
            store.audit(user.username, "call_status_set", f"call {label}: {old or 'towbook'} -> {status or 'towbook'}")
        return back(dest, msg=f"Call {label} set to {status_label(status, None)}" if status else f"Call {label} follows Towbook's status again")

    @app.post("/calls/{rid}/driver-pay")
    async def call_driver_pay(request: Request, rid: int, user=Depends(require("admin"))):
        form = await read_form(request, user)
        dest = f"/calls/{rid}"
        try:
            amount = None if form.get("reset") else parse_amount(form.get("driver_pay", ""))
        except LedgerError as exc:
            return back(dest, err=str(exc))
        with db.session() as s:
            rec = s.get(Record, rid)
            if rec is None or rec.kind != "call":
                raise HTTPException(404, "Not found")
            led = get_ledger(s, rid)
            old = led.driver_pay_override
            led.driver_pay_override = money_str(amount)
            led.updated_by = user.username
            label = rec.call_number or rec.source_id
        if old != money_str(amount):
            store.audit(user.username, "driver_pay_set", f"call {label}: {old or 'auto'} -> {money_str(amount) or 'auto'}")
        if amount is None:
            return back(dest, msg=f"Driver pay on call {label} is automatic again")
        return back(dest, msg=f"Driver pay on call {label} set to ${amount:,.2f}")

    @app.post("/calls/{rid}/driver-paid")
    async def call_driver_paid(request: Request, rid: int, user=Depends(require("admin"))):
        form = await read_form(request, user)
        dest = safe_next(form.get("next"), f"/calls/{rid}")
        return mark_paid(user, [rid], form, dest)

    @app.post("/calls/driver-paid")
    async def calls_driver_paid(request: Request, user=Depends(require("admin"))):
        form = await read_form(request, user)
        dest = safe_next(form.get("next"), "/calls")
        try:
            ids = [int(v) for v in form.getlist("rid")]
        except ValueError:
            return back(dest, err="A selected call is not valid")
        if not ids:
            return back(dest, err="Tick the calls you paid first")
        return mark_paid(user, ids, form, dest)

    def mark_paid(user, ids, form, dest):
        method = form.get("method") or "ach"
        paid_on = parse_day(form.get("paid_on")) or today()
        try:
            with db.session() as s:
                payouts = ledger.pay_calls(s, ids, paid_on, method, store, user.username)
                done = [(p.id, p.driver, p.total) for p in payouts]
        except LedgerError as exc:
            return back(dest, err=str(exc))
        if not done:
            return back(dest, err="Nothing is owed on the selected calls")
        for pid, driver, total in done:
            store.audit(user.username, "payout_created", f"#{pid} {driver}: {total}")
        text = "; ".join(f"{d} ${Decimal(t):,.2f}" for _, d, t in done)
        return back(dest, msg=f"Marked paid to driver: {text}")

    @app.post("/calls/{rid}/driver-unpaid")
    async def call_driver_unpaid(request: Request, rid: int, user=Depends(require("admin"))):
        form = await read_form(request, user)
        dest = safe_next(form.get("next"), f"/calls/{rid}")
        try:
            with db.session() as s:
                ledger.unpay_call(s, rid, user.username)
        except LedgerError as exc:
            return back(dest, err=str(exc))
        store.audit(user.username, "payout_voided", f"record {rid} marked unpaid")
        return back(dest, msg="Driver payment undone")

    @app.post("/payments/{pid}/delete")
    async def payment_delete(request: Request, pid: int, user=Depends(require("admin"))):
        form = await read_form(request, user)
        with db.session() as s:
            p = s.get(Payment, pid)
            if p is None:
                raise HTTPException(404, "Not found")
            rid, amount = p.record_id, p.amount
            s.delete(p)
        store.audit(user.username, "payment_deleted", f"record {rid}: {amount}")
        return back(safe_next(form.get("next"), f"/calls/{rid}"), msg="Payment removed")

    @app.get("/billing", response_class=HTMLResponse)
    async def billing(request: Request, tab: str = "queue", account: str = "", user=Depends(require("admin"))):
        tab = tab if tab in ("queue", "open", "paid") else "queue"

        def work():
            with db.session() as s:
                rows = calls_with_money(s, ledger.calls_query())
                return rows, choices(s)["accounts"]

        rows, accounts = await asyncio.to_thread(work)
        if account:
            rows = [(r, m) for r, m in rows if (r.account or "") == account]
        queue = [(r, m) for r, m in rows if m.finished and m.tracked and m.invoice_status == "not_invoiced" and m.status in ledger.BILLABLE]
        queue.sort(key=lambda x: (x[0].received_at is not None, call_date(x[0])), reverse=True)
        open_ = [(r, m) for r, m in rows if m.balance is not None and m.balance > ZERO]
        open_.sort(key=lambda x: (x[0].received_at is not None, call_date(x[0])), reverse=True)
        paid = [(r, m) for r, m in rows if m.invoice_status == "paid"][:200]
        sums = {
            "queue": len(queue), "queue_amount": sum((m.payout for _, m in queue if m.payout is not None), ZERO),
            "open": len(open_), "open_amount": sum((m.balance for _, m in open_), ZERO),
            "paid": sum(1 for _, m in rows if m.invoice_status == "paid"),
            "paid_amount": sum((m.payments for _, m in rows if m.invoice_status == "paid"), ZERO),
        }
        ledgers = {}
        with db.session() as s:
            ids = [r.id for r, _ in open_ + paid]
            for i in range(0, len(ids), 500):
                for led in s.scalars(select(CallLedger).where(CallLedger.record_id.in_(ids[i:i + 500]))):
                    ledgers[led.record_id] = led.invoice_date
        return page(request, "billing.html", user, tab=tab, queue=queue, open_rows=open_, paid=paid, sums=sums,
                    invoice_dates=ledgers, accounts=accounts, account=account, today=today(), payment_methods=PAYMENT_METHODS)

    @app.post("/billing/invoices")
    async def billing_invoices(request: Request, user=Depends(require("admin"))):
        form = await read_form(request, user)
        dest = safe_next(form.get("next"), "/billing")
        default_date = parse_day(form.get("invoice_date_all")) or today()
        saved = []
        with db.session() as s:
            for key in form.keys():
                if not key.startswith("inv_"):
                    continue
                number = clean(form.get(key) or "", 64)
                if not number:
                    continue
                try:
                    rid = int(key[4:])
                except ValueError:
                    continue
                rec = s.get(Record, rid)
                if rec is None or rec.kind != "call":
                    continue
                led = get_ledger(s, rid)
                led.invoice_number = number
                led.invoice_date = parse_day(form.get(f"date_{rid}")) or led.invoice_date or default_date
                led.updated_by = user.username
                saved.append(f"{rec.call_number or rec.source_id}={number}")
        if not saved:
            return back(dest, err="Type an invoice number next to at least one call")
        store.audit(user.username, "invoices_saved", "; ".join(saved)[:2000])
        return back(dest, msg=f"Saved {len(saved)} invoice number{'s' if len(saved) != 1 else ''}")

    def driver_summaries(rows):
        out: dict[str, dict] = {}
        for r, m in rows:
            name = m.driver or ""
            d = out.setdefault(name, {"name": name, "owed": ZERO, "owed_calls": 0, "pending": 0, "paid": ZERO,
                                      "calls": 0, "earned": ZERO, "last_call": None})
            d["calls"] += 1
            when = call_date(r)
            d["last_call"] = max(d["last_call"], when) if d["last_call"] else when
            if m.driver_owed is not None and m.driver_owed > ZERO:
                d["owed"] += m.driver_owed
                d["owed_calls"] += 1
            if m.finished and m.tracked and m.driver_pay is None:
                d["pending"] += 1
            if m.finished and m.tracked and m.driver_pay is not None:
                d["earned"] += m.driver_pay
            d["paid"] += m.driver_paid
        return out

    @app.get("/drivers", response_class=HTMLResponse)
    async def drivers(request: Request, user=Depends(require("admin"))):
        def work():
            with db.session() as s:
                rows = calls_with_money(s, ledger.calls_query())
                last = {d: (p, t) for d, p, t in s.execute(
                    select(DriverPayout.driver, DriverPayout.paid_on, DriverPayout.total)
                    .where(DriverPayout.voided.is_(False)).order_by(DriverPayout.paid_on))}
                return rows, last

        rows, last = await asyncio.to_thread(work)
        summary = sorted(driver_summaries(rows).values(), key=lambda d: (-d["owed"], d["name"].lower()))
        total_owed = sum((d["owed"] for d in summary), ZERO)
        return page(request, "drivers.html", user, drivers=summary, last=last, total_owed=total_owed,
                    start=ledger.bookkeeping_start(store))

    @app.get("/driver", response_class=HTMLResponse)
    async def driver_detail(request: Request, name: str = "", user=Depends(require("admin"))):
        name = name[:255]

        def work():
            with db.session() as s:
                rows = [(r, m) for r, m in calls_with_money(s, ledger.calls_query()) if (m.driver or "") == name]
                payouts = list(s.scalars(select(DriverPayout).where(DriverPayout.driver == name).order_by(DriverPayout.paid_on.desc(), DriverPayout.id.desc()).limit(100)))
                s.expunge_all()
                return rows, payouts

        rows, payouts = await asyncio.to_thread(work)
        if not rows and not payouts:
            raise HTTPException(404, "No calls for that driver")
        owed = [(r, m) for r, m in rows if m.driver_owed is not None and m.driver_owed > ZERO]
        owed.sort(key=lambda x: (x[0].received_at is not None, call_date(x[0])), reverse=True)
        pending = [(r, m) for r, m in rows if m.finished and m.tracked and m.driver_pay is None]
        recent = [(r, m) for r, m in rows if m.driver_pay_state in ("paid", "overpaid")][:50]
        summary = driver_summaries(rows).get(name) or {"owed": ZERO, "paid": ZERO, "earned": ZERO, "owed_calls": 0, "pending": 0}
        return page(request, "driver.html", user, driver_name=name, owed=owed, pending=pending, recent=recent, payouts=payouts,
                    summary=summary, methods=PAYOUT_METHODS, today=today())

    @app.post("/payouts")
    async def payout_create(request: Request, user=Depends(require("admin"))):
        form = await read_form(request, user)
        driver = (form.get("driver") or "")[:255]
        dest = "/driver?" + urlencode({"name": driver})
        try:
            ids = [int(v) for v in form.getlist("rid")]
        except ValueError:
            return back(dest, err="A selected call is not valid")
        adjustments = []
        try:
            for i in range(1, 4):
                amount = parse_amount(form.get(f"adj_amount_{i}", ""), allow_negative=True)
                if amount is not None:
                    adjustments.append((clean(form.get(f"adj_desc_{i}") or "Adjustment", 255), amount))
            paid_on = parse_day(form.get("paid_on")) or today()
            with db.session() as s:
                p = ledger.create_payout(s, driver, ids, paid_on, form.get("method") or "", clean(form.get("reference") or "", 128),
                                         (form.get("note") or "").strip()[:2000], adjustments, store, user.username)
                pid, total = p.id, p.total
        except LedgerError as exc:
            return back(dest, err=str(exc))
        store.audit(user.username, "payout_created", f"#{pid} {driver}: {total} for {len(ids)} calls")
        return back(f"/payouts/{pid}", msg=f"Payout recorded: ${Decimal(total):,.2f} to {driver}")

    @app.get("/payouts", response_class=HTMLResponse)
    async def payouts(request: Request, driver: str = "", user=Depends(require("admin"))):
        with db.session() as s:
            q = select(DriverPayout).order_by(DriverPayout.paid_on.desc(), DriverPayout.id.desc()).limit(500)
            if driver:
                q = q.where(DriverPayout.driver == driver[:255])
            rows = list(s.scalars(q))
            counts = defaultdict(int)
            for pid, in s.execute(select(DriverPayoutItem.payout_id).where(DriverPayoutItem.payout_id.in_([p.id for p in rows] or [0]))):
                counts[pid] += 1
            s.expunge_all()
        return page(request, "payouts.html", user, rows=rows, counts=counts, driver=driver)

    @app.get("/payouts.csv")
    async def payouts_csv(request: Request, user=Depends(require("admin"))):
        import csv
        import io
        with db.session() as s:
            rows = list(s.execute(select(DriverPayout, DriverPayoutItem, Record)
                                  .join(DriverPayoutItem, DriverPayoutItem.payout_id == DriverPayout.id)
                                  .outerjoin(Record, Record.id == DriverPayoutItem.record_id)
                                  .order_by(DriverPayout.paid_on, DriverPayout.id, DriverPayoutItem.id)))
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(["payout_id", "paid_on", "driver", "method", "reference", "voided", "call_number", "line", "amount", "payout_total"])

            def t(v):
                v = "" if v is None else str(v)
                return "'" + v if v[:1] in ("=", "+", "-", "@", "\t", "\r") else v

            for p, item, rec in rows:
                w.writerow([p.id, p.paid_on.isoformat(), t(p.driver), p.method, t(p.reference), "yes" if p.voided else "",
                            t(rec.call_number or rec.source_id) if rec else "", t(item.description), item.amount, p.total])
        store.audit(user.username, "export_payouts_csv", "")
        return Response(buf.getvalue(), media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="ridgeline-payouts.csv"'})

    @app.get("/payouts/{pid}", response_class=HTMLResponse)
    async def payout_detail(request: Request, pid: int, user=Depends(require("admin"))):
        with db.session() as s:
            p = s.get(DriverPayout, pid)
            if p is None:
                raise HTTPException(404, "Not found")
            items = list(s.execute(select(DriverPayoutItem, Record).outerjoin(Record, Record.id == DriverPayoutItem.record_id)
                                   .where(DriverPayoutItem.payout_id == pid).order_by(DriverPayoutItem.id)))
            s.expunge_all()
        return page(request, "payout.html", user, p=p, items=items)

    @app.post("/payouts/{pid}/void")
    async def payout_void(request: Request, pid: int, user=Depends(require("admin"))):
        await read_form(request, user)
        try:
            with db.session() as s:
                p = ledger.void_payout(s, pid, user.username)
                driver, total = p.driver, p.total
        except LedgerError as exc:
            return back(f"/payouts/{pid}", err=str(exc))
        store.audit(user.username, "payout_voided", f"#{pid} {driver}: {total}")
        return back(f"/payouts/{pid}", msg="Payout voided. Its calls show as owed again.")

    def report_range(request: Request) -> tuple[Range, str]:
        qp = request.query_params
        t = today()
        presets = {
            "month": Range(t.replace(day=1), t),
            "last_month": Range((t.replace(day=1) - timedelta(days=1)).replace(day=1), t.replace(day=1) - timedelta(days=1)),
            "90": Range(t - timedelta(days=89), t),
            "ytd": Range(t.replace(month=1, day=1), t),
            "12m": Range((t.replace(day=1) - timedelta(days=335)).replace(day=1), t),
            "all": Range(None, None),
        }
        preset = qp.get("range") or ("" if ("from" in qp or "to" in qp) else "12m")
        if preset in presets:
            return presets[preset], preset
        return Range(parse_day(qp.get("from")), parse_day(qp.get("to"))), ""

    @app.get("/reports", response_class=HTMLResponse)
    async def reports_page(request: Request, sort: str = "gross", user=Depends(require("admin"))):
        rng, preset = report_range(request)
        sort = sort if sort in reports.SORTS else "gross"
        lo, hi = rng.bounds(h.tzname())

        def work():
            with db.session() as s:
                return reports.build(calls_with_money(s, ledger.calls_query(lo, hi)), h.tzname(), sort)

        rep = await asyncio.to_thread(work)
        trend = reports.trend(rep.months)
        return page(request, "reports.html", user, rep=rep, rng=rng, preset=preset, sort=sort, trend=trend,
                    bar_pct=reports.bar_pct, month_label=reports.month_label,
                    range_qs=urlencode({"from": rng.start.isoformat() if rng.start else "", "to": rng.end.isoformat() if rng.end else ""}))

    @app.get("/reports.csv")
    async def reports_csv(request: Request, user=Depends(require("admin"))):
        rng, _ = report_range(request)
        lo, hi = rng.bounds(h.tzname())

        def work():
            with db.session() as s:
                return reports.calls_csv(calls_with_money(s, ledger.calls_query(lo, hi)), h.tzname())

        body = await asyncio.to_thread(work)
        store.audit(user.username, "export_report_csv", f"{rng.start} to {rng.end}")
        return Response(body, media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="ridgeline-report.csv"'})

    def books_overview() -> dict:
        with db.session() as s:
            rows = calls_with_money(s, ledger.calls_query())
        return {
            "not_invoiced": sum(1 for r, m in rows if m.finished and m.tracked and m.invoice_status == "not_invoiced" and m.status in ledger.BILLABLE),
            "open_balance": sum((m.balance for _, m in rows if m.balance is not None and m.balance > ZERO), ZERO),
            "open_count": sum(1 for _, m in rows if m.balance is not None and m.balance > ZERO),
            "driver_owed": sum((m.driver_owed for _, m in rows if m.driver_owed is not None and m.driver_owed > ZERO), ZERO),
            "pay_pending": sum(1 for _, m in rows if m.finished and m.tracked and m.payout is None),
        }

    h.books_overview = books_overview
