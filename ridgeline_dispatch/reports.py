"""Figures for the reports board. Gross is the Towbook payout (or admin override);
company share is what Ridgeline keeps after driver pay."""
from __future__ import annotations

import csv
import io
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from .ledger import ZERO, CallMoney, call_date


@dataclass
class Group:
    name: str
    calls: int = 0
    completed: int = 0
    goa: int = 0
    cancelled: int = 0
    priced: int = 0
    gross: Decimal = ZERO
    driver_pay: Decimal = ZERO
    company: Decimal = ZERO
    pending: int = 0

    @property
    def average(self) -> Decimal | None:
        return (self.gross / self.priced).quantize(Decimal("0.01")) if self.priced else None

    def add(self, rec, m: CallMoney) -> None:
        self.calls += 1
        if m.status == "completed":
            self.completed += 1
        elif m.status == "goa":
            self.goa += 1
        elif m.status == "cancelled":
            self.cancelled += 1
        if not m.finished or (m.status == "cancelled" and m.payout == ZERO):
            return
        if m.payout is None:
            self.pending += 1
            return
        self.priced += 1
        self.gross += m.payout
        self.driver_pay += m.driver_pay or ZERO
        self.company += m.company_share or ZERO


@dataclass
class Report:
    total: Group
    services: list[Group]
    accounts: list[Group]
    drivers: list[Group]
    months: list[Group]
    invoiced: Decimal = ZERO
    collected: Decimal = ZERO
    not_invoiced: int = 0
    open_balance: Decimal = ZERO
    driver_owed: Decimal = ZERO
    driver_paid: Decimal = ZERO
    max_values: dict = field(default_factory=dict)


SORTS = {"gross": lambda g: g.gross, "company": lambda g: g.company, "calls": lambda g: g.calls,
         "average": lambda g: g.average or ZERO}


def build(rows: list[tuple], tz: str, sort: str = "gross") -> Report:
    zone = ZoneInfo(tz)
    total = Group("All calls")
    services: dict[str, Group] = {}
    accounts: dict[str, Group] = {}
    drivers: dict[str, Group] = {}
    months: dict[str, Group] = {}
    rep = Report(total, [], [], [], [])
    for rec, m in rows:
        total.add(rec, m)
        services.setdefault(rec.service or "Not recorded", Group(rec.service or "Not recorded")).add(rec, m)
        accounts.setdefault(rec.account or "No account", Group(rec.account or "No account")).add(rec, m)
        drivers.setdefault(m.driver or "Unassigned", Group(m.driver or "Unassigned")).add(rec, m)
        key = call_date(rec).astimezone(zone).strftime("%Y-%m")
        months.setdefault(key, Group(key)).add(rec, m)
        if m.invoice_number and m.invoice_amount is not None and m.invoice_status != "closed":
            rep.invoiced += m.invoice_amount
        rep.collected += m.payments
        if m.finished and m.tracked and m.invoice_status == "not_invoiced" and m.payout is not None:
            rep.not_invoiced += 1
        if m.balance is not None and m.balance > ZERO:
            rep.open_balance += m.balance
        if m.driver_owed is not None and m.driver_owed > ZERO:
            rep.driver_owed += m.driver_owed
        rep.driver_paid += m.driver_paid
    key = SORTS.get(sort, SORTS["gross"])
    rep.services = sorted(services.values(), key=key, reverse=True)
    rep.accounts = sorted(accounts.values(), key=key, reverse=True)
    rep.drivers = sorted(drivers.values(), key=lambda g: g.driver_pay, reverse=True)
    rep.months = [months[k] for k in sorted(months)]
    for name, groups in (("services", rep.services), ("accounts", rep.accounts), ("drivers", rep.drivers), ("months", rep.months)):
        rep.max_values[name] = max([key(g) if name != "drivers" else g.driver_pay for g in groups] + [Decimal("0")]) if name != "months" \
            else max([g.gross for g in groups] + [Decimal("0")])
    return rep


def bar_pct(value, maximum) -> float:
    if not maximum or not value:
        return 0.0
    return max(0.6, min(100.0, float(Decimal(value) / Decimal(maximum) * 100)))


def calls_csv(rows: list[tuple], tz: str) -> str:
    zone = ZoneInfo(tz)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["date", "call_number", "towbook_id", "status", "account", "service", "driver", "pickup", "destination",
                "payout", "payout_source", "driver_pay", "company_share", "invoice_number", "invoice_amount",
                "payments", "balance", "invoice_status", "driver_paid", "driver_owed"])

    def f(v):
        if v is None:
            return ""
        if isinstance(v, Decimal):
            return format(v, "f")
        text = str(v)
        return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text

    for rec, m in rows:
        w.writerow([call_date(rec).astimezone(zone).strftime("%Y-%m-%d %H:%M"), f(rec.call_number), f(rec.source_id),
                    m.status, f(rec.account), f(rec.service), f(m.driver), f(rec.pickup), f(rec.destination),
                    f(m.payout), m.payout_source or "", f(m.driver_pay), f(m.company_share), f(m.invoice_number),
                    f(m.invoice_amount), f(m.payments), f(m.balance), m.invoice_label, f(m.driver_paid), f(m.driver_owed)])
    return buf.getvalue()




def month_label(key: str) -> str:
    return datetime.strptime(key, "%Y-%m").strftime("%b %Y")


def nice_ceiling(value: Decimal) -> Decimal:
    if value <= 0:
        return Decimal("100")
    v = float(value)
    mag = 10 ** (len(str(int(v))) - 1)
    for step in (1, 2, 2.5, 5, 10):
        if v <= step * mag:
            return Decimal(str(step * mag))
    return Decimal(str(10 * mag))


def trend(months: list[Group], width: int = 1100, height: int = 240) -> dict | None:
    """Column geometry for the monthly gross chart, with empty months filled in."""
    if not months:
        return None
    by_key = {g.name: g for g in months}
    first = datetime.strptime(months[0].name, "%Y-%m")
    last = datetime.strptime(months[-1].name, "%Y-%m")
    keys = []
    y, m = first.year, first.month
    while (y, m) <= (last.year, last.month):
        keys.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    keys = keys[-36:]
    top = nice_ceiling(max((by_key[k].gross for k in keys if k in by_key), default=ZERO))
    left, plot_h = 64, height - 26 - 8
    plot_w = width - left - 8
    slot = plot_w / len(keys)
    bar_w = max(4.0, min(44.0, slot * 0.6))
    bars = []
    for i, k in enumerate(keys):
        g = by_key.get(k) or Group(k)
        h = float(g.gross / top) * plot_h if top else 0
        x = left + i * slot + (slot - bar_w) / 2
        bars.append({"key": k, "x": round(x, 1), "w": round(bar_w, 1), "y": round(8 + plot_h - h, 1), "h": round(h, 1),
                     "gross": g.gross, "company": g.company, "calls": g.calls,
                     "label": datetime.strptime(k, "%Y-%m").strftime("%b"), "year": k[:4],
                     "show_label": len(keys) <= 14 or i % max(1, len(keys) // 12) == 0})
    ticks = [{"y": round(8 + plot_h - plot_h * f, 1), "value": top * Decimal(str(f))} for f in (0, 0.5, 1)]
    return {"bars": bars, "ticks": ticks, "width": width, "height": height, "left": left, "base": 8 + plot_h,
            "slot": slot, "right": width - 8}

