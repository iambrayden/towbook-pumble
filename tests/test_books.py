import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from ridgeline_dispatch import ledger, reports
from ridgeline_dispatch.models import AuditLog, DriverPayout, Payment, Record
from ridgeline_dispatch.notify.format import render
from ridgeline_dispatch.workers import run_retention

from .test_web import PW, app_env, csrf_of, login  # noqa: F401

D = Decimal


def add_call(db, sid, payout="200.00", status="completed", driver="Sam", account="Club A", service="Tow",
             when=datetime(2026, 11, 3, 15, tzinfo=timezone.utc), rate="65"):
    with db.session() as s:
        r = Record(kind="call", source_id=sid, source="mock", call_number=f"C{sid}", status=status, account=account,
                   service=service, driver=driver, payout=payout, commission_rate=rate, received_at=when,
                   first_seen_at=when, last_seen_at=when, last_changed_at=when, fingerprint=sid, listed=False)
        s.add(r)
        s.flush()
        return r.id


def money(db, store, rid):
    with db.session() as s:
        return ledger.load_money(s, [s.get(Record, rid)], store)[rid]


def test_driver_pay_and_company_share_from_payout(db, store):
    rid = add_call(db, "1", payout="187.50")
    m = money(db, store, rid)
    assert m.payout == D("187.50") and m.driver_pay == D("121.88") and m.company_share == D("65.62")
    assert m.driver_owed == D("121.88") and m.driver_pay_state == "owed"
    assert m.invoice_status == "not_invoiced"


def test_missing_payout_stays_pending(db, store):
    rid = add_call(db, "1", payout=None)
    m = money(db, store, rid)
    assert m.payout is None and m.driver_pay is None and m.driver_owed is None
    assert m.driver_pay_state == "pending"


def test_open_call_is_not_owed(db, store):
    rid = add_call(db, "1", status="enroute")
    m = money(db, store, rid)
    assert m.driver_owed is None and m.driver_pay_state == "open"


def test_overrides(db, store):
    rid = add_call(db, "1", payout="100.00")
    with db.session() as s:
        led = ledger.get_ledger(s, rid)
        led.payout_override = "150.00"
        led.driver_override = "Alex"
    m = money(db, store, rid)
    assert m.payout == D("150.00") and m.payout_source == "override" and m.driver_pay == D("97.50") and m.driver == "Alex"
    with db.session() as s:
        ledger.get_ledger(s, rid).driver_pay_override = "90.00"
    m = money(db, store, rid)
    assert m.driver_pay == D("90.00") and m.company_share == D("60.00")


def test_invoice_statuses(db, store):
    rid = add_call(db, "1", payout="200.00")
    with db.session() as s:
        led = ledger.get_ledger(s, rid)
        led.invoice_number = "INV-9"
    assert money(db, store, rid).invoice_status == "invoiced"
    with db.session() as s:
        ledger.add_payment(s, rid, date(2026, 11, 10), D("50.00"), "ach", "", "", "t")
    m = money(db, store, rid)
    assert m.invoice_status == "partial" and m.balance == D("150.00")
    with db.session() as s:
        ledger.add_payment(s, rid, date(2026, 11, 12), D("150.00"), "check", "1001", "", "t")
    m = money(db, store, rid)
    assert m.invoice_status == "paid" and m.balance == D("0.00")
    with db.session() as s:
        ledger.get_ledger(s, rid).closed_reason = "written_off"
    assert money(db, store, rid).invoice_status == "closed"


def test_payment_validation(db, store):
    rid = add_call(db, "1")
    with db.session() as s:
        with pytest.raises(ledger.LedgerError):
            ledger.add_payment(s, rid, date.today(), D("0"), "ach", "", "", "t")
        with pytest.raises(ledger.LedgerError):
            ledger.add_payment(s, rid, date.today(), D("5"), "bitcoin", "", "", "t")
    with pytest.raises(ledger.LedgerError):
        ledger.parse_amount("-5")
    assert ledger.parse_amount("-5", allow_negative=True) == D("-5.00")
    assert ledger.parse_amount("$1,234.5") == D("1234.50")


def test_payout_cannot_pay_twice_and_void_restores(db, store):
    a = add_call(db, "1", payout="100.00")
    b = add_call(db, "2", payout="200.00")
    with db.session() as s:
        p = ledger.create_payout(s, "Sam", [a, b], date(2026, 11, 20), "ach", "", "", [("Fuel advance", D("-20.00"))], store, "t")
        pid = p.id
        assert p.total == "175.00"
    assert money(db, store, a).driver_pay_state == "paid" and money(db, store, b).driver_owed == D("0.00")
    with db.session() as s, pytest.raises(ledger.LedgerError, match="nothing owed"):
        ledger.create_payout(s, "Sam", [a], date(2026, 11, 21), "ach", "", "", [], store, "t")
    with db.session() as s:
        ledger.void_payout(s, pid, "t")
    assert money(db, store, a).driver_owed == D("65.00")
    with db.session() as s, pytest.raises(ledger.LedgerError, match="already void"):
        ledger.void_payout(s, pid, "t")


def test_payout_checks_driver(db, store):
    a = add_call(db, "1", driver="Sam")
    with db.session() as s, pytest.raises(ledger.LedgerError, match="not assigned"):
        ledger.create_payout(s, "Alex", [a], date(2026, 11, 20), "ach", "", "", [], store, "t")


def test_payout_raise_after_payment_shows_remaining(db, store):
    a = add_call(db, "1", payout="100.00")
    with db.session() as s:
        ledger.create_payout(s, "Sam", [a], date(2026, 11, 20), "ach", "", "", [], store, "t")
    with db.session() as s:
        s.get(Record, a).payout = "140.00"
    m = money(db, store, a)
    assert m.driver_owed == D("26.00") and m.driver_pay_state == "short"


def test_bookkeeping_start_date(db, store):
    old = add_call(db, "1", when=datetime(2026, 1, 5, tzinfo=timezone.utc))
    new = add_call(db, "2", when=datetime(2026, 11, 5, tzinfo=timezone.utc))
    store.set("bookkeeping_start_date", "2026-10-01")
    assert money(db, store, old).driver_owed is None and money(db, store, old).driver_pay_state == "before_tracking"
    assert money(db, store, new).driver_owed == D("130.00")


def test_report_groups_and_totals(db, store):
    add_call(db, "1", payout="100.00", service="Tow", account="Club A")
    add_call(db, "2", payout="300.00", service="Lockout", account="Club B")
    add_call(db, "3", payout="200.00", service="Tow", account="Club B", when=datetime(2026, 10, 2, 15, tzinfo=timezone.utc))
    add_call(db, "4", payout=None, service="Tow")
    add_call(db, "5", payout="999.00", status="towing")
    with db.session() as s:
        rows = [(r, m) for r in s.scalars(ledger.calls_query()) for m in [ledger.load_money(s, [r], store)[r.id]]]
    rep = reports.build(rows, "America/Chicago", "gross")
    assert rep.total.gross == D("600.00") and rep.total.pending == 1 and rep.total.calls == 5
    assert rep.total.company == D("210.00")
    assert [g.name for g in rep.accounts][:1] == ["Club B"] and rep.accounts[0].gross == D("500.00")
    tow = next(g for g in rep.services if g.name == "Tow")
    assert tow.gross == D("300.00") and tow.average == D("150.00") and tow.pending == 1
    assert [g.name for g in rep.months] == ["2026-10", "2026-11"]
    by_calls = reports.build(rows, "America/Chicago", "calls")
    assert by_calls.services[0].name == "Tow"
    t = reports.trend(rep.months)
    assert len(t["bars"]) == 2 and t["bars"][1]["h"] > 0


def test_csv_escapes_formulas(db, store):
    add_call(db, "1", account="=HYPERLINK(\"x\")")
    with db.session() as s:
        recs = list(s.scalars(ledger.calls_query()))
        rows = [(r, ledger.load_money(s, [r], store)[r.id]) for r in recs]
    text = reports.calls_csv(rows, "America/Chicago")
    assert "'=HYPERLINK" in text and "130.00" in text


def test_retention_keeps_calls(db, store):
    old = datetime.now(timezone.utc) - timedelta(days=900)
    rid = add_call(db, "1", when=old)
    with db.session() as s:
        s.add(Record(kind="offer", source_id="o1", source="mock", status="expired", fingerprint="x", listed=False,
                     first_seen_at=old, last_seen_at=old, last_changed_at=old))
    run_retention(store)
    with db.session() as s:
        assert s.get(Record, rid) is not None
        assert s.scalar(select(Record).where(Record.kind == "offer")) is None


def test_pumble_prefix_renamed():
    from ridgeline_dispatch.notify import format as f
    assert "[Ridgeline Admin]" in open(f.__file__).read()


def seed_web(app):
    db = app.state.services.db
    return db, add_call(db, "w1", payout="200.00", when=datetime.now(timezone.utc) - timedelta(days=2))


def test_money_pages_are_admin_only(app_env):
    client, app, mock, db = app_env
    seed_web(app)
    login(client, "driver")
    for path in ("/billing", "/drivers", "/driver?name=Sam", "/payouts", "/reports", "/reports.csv", "/calls.csv", "/payouts.csv"):
        assert client.get(path).status_code == 403, path
    html = client.get("/calls").text
    assert "$130.00" in html and "$200.00" not in html and "Invoice" not in html


def test_billing_payment_and_payout_flow(app_env):
    client, app, mock, db = app_env
    _, rid = seed_web(app)
    token = login(client, "boss")
    html = client.get("/billing").text
    assert "Cw1" in html and f'name="inv_{rid}"' in html
    r = client.post("/billing/invoices", data={"csrf": token, f"inv_{rid}": "RF-1001", "invoice_date_all": "2026-12-01"})
    assert "Saved 1 invoice number" in r.text
    assert "RF-1001" in client.get("/billing?tab=open").text
    assert "RF-1001" in client.get("/calls?q=RF-1001").text
    r = client.post(f"/calls/{rid}/payments", data={"csrf": token, "amount": "200.00", "method": "ach", "received_on": "2026-12-05",
                                                    "next": "/billing?tab=open"})
    assert "Payment of $200.00 recorded" in r.text
    assert client.post(f"/calls/{rid}/payments", data={"csrf": token, "amount": "5", "method": "ach", "next": "https://evil.example"},
                       follow_redirects=False).headers["location"].startswith(f"/calls/{rid}")
    assert "Owed to drivers" in client.get("/drivers").text
    r = client.post("/payouts", data={"csrf": token, "driver": "Sam", "rid": str(rid), "method": "ach", "paid_on": "2026-12-06",
                                      "adj_desc_1": "Bonus", "adj_amount_1": "10"})
    assert "Payout recorded: $140.00 to Sam" in r.text
    again = client.post("/payouts", data={"csrf": token, "driver": "Sam", "rid": str(rid), "method": "ach"})
    assert "nothing owed" in again.text
    with db.session() as s:
        pid = s.scalar(select(DriverPayout.id))
        assert s.scalar(select(Payment.amount)) == "200.00"
    assert "$140.00" in client.get(f"/payouts/{pid}").text
    assert "void" in client.post(f"/payouts/{pid}/void", data={"csrf": token}).text.lower()
    assert "Pay" in client.get("/driver?name=Sam").text
    csv = client.get("/payouts.csv").text
    assert "Bonus" in csv and "yes" in csv
    with db.session() as s:
        actions = {a for (a,) in s.execute(select(AuditLog.action))}
    assert {"invoices_saved", "payment_added", "payout_created", "payout_voided"} <= actions


def test_call_books_form_and_reports(app_env):
    client, app, mock, db = app_env
    _, rid = seed_web(app)
    token = login(client, "boss")
    r = client.post(f"/calls/{rid}/books", data={"csrf": token, "invoice_number": "RF-7", "invoice_amount": "210",
                                                 "payout_override": "", "driver_pay_override": "", "closed_reason": "",
                                                 "admin_notes": "Customer paid tolls"})
    assert "Saved" in r.text and "RF-7" in r.text and "Customer paid tolls" in r.text
    bad = client.post(f"/calls/{rid}/books", data={"csrf": token, "invoice_amount": "abc"})
    assert "is not an amount" in bad.text
    rep = client.get("/reports?range=all").text
    assert "By service" in rep and "Club A" in rep and "$200.00" in rep
    assert client.get("/reports.csv?from=&to=").text.startswith("date,call_number")
    s = client.post("/settings", data={"csrf": token, "driver_commission_percent": "65", "timezone": "America/Chicago",
                                       "poll_interval_seconds": "10", "retention_days": "90", "raw_retention_days": "14",
                                       "initial_sync_post_window_minutes": "0", "max_send_attempts": "8",
                                       "send_interval_seconds": "1", "pumble_text_field": "text", "bookkeeping_start_date": "2026-10-01"})
    assert "Settings saved" in s.text and app.state.services.store.get("bookkeeping_start_date") == "2026-10-01"


def test_brand_name(app_env):
    client, *_ = app_env
    assert "Ridgeline Admin" in client.get("/login").text


def test_one_click_driver_paid_and_undo(app_env):
    client, app, mock, db = app_env
    _, rid = seed_web(app)
    other = add_call(db, "w2", payout="100.00", driver="Alex", when=datetime.now(timezone.utc) - timedelta(days=1))
    token = login(client, "boss")
    r = client.post(f"/calls/{rid}/driver-paid", data={"csrf": token})
    assert "Marked paid to driver: Sam $130.00" in r.text
    assert "Undo driver payment" in r.text
    assert "Nothing is owed" in client.post(f"/calls/{rid}/driver-paid", data={"csrf": token}).text
    r = client.post(f"/calls/{rid}/driver-unpaid", data={"csrf": token})
    assert "Driver payment undone" in r.text and "Mark paid to Sam" in r.text
    r = client.post("/calls/driver-paid", data={"csrf": token, "rid": [str(rid), str(other)], "next": "/calls"})
    assert "Sam $130.00" in r.text and "Alex $65.00" in r.text
    with db.session() as s:
        assert s.query(DriverPayout).filter_by(voided=False).count() == 2


def test_unpay_refuses_shared_payout(app_env):
    client, app, mock, db = app_env
    _, rid = seed_web(app)
    second = add_call(db, "w3", payout="100.00", when=datetime.now(timezone.utc) - timedelta(days=1))
    token = login(client, "boss")
    client.post("/calls/driver-paid", data={"csrf": token, "rid": [str(rid), str(second)]})
    assert "also covers other calls" in client.post(f"/calls/{rid}/driver-unpaid", data={"csrf": token}).text


def test_payment_box_takes_invoice_number(app_env):
    client, app, mock, db = app_env
    _, rid = seed_web(app)
    token = login(client, "boss")
    r = client.post(f"/calls/{rid}/payments", data={"csrf": token, "invoice_number": "RF-55", "amount": "200", "method": "ach"})
    assert "Payment of $200.00 recorded" in r.text and 'value="RF-55"' in r.text and "Paid" in r.text
    r = client.post(f"/calls/{rid}/invoice", data={"csrf": token, "invoice_number": "RF-56"})
    assert "Invoice RF-56 saved" in r.text


def test_payment_without_invoice_number_counts(db, store):
    rid = add_call(db, "1", payout="80.00")
    with db.session() as s:
        ledger.add_payment(s, rid, date(2026, 11, 10), D("80.00"), "ach", "", "", "t")
    m = money(db, store, rid)
    assert m.invoice_status == "paid" and m.balance == D("0.00")


def test_admin_status_override(app_env):
    client, app, mock, db = app_env
    _, rid = seed_web(app)
    with db.session() as s:
        s.get(Record, rid).status = "towing"
    token = login(client, "boss")
    assert "Mark paid to Sam" not in client.get(f"/calls/{rid}").text
    r = client.post(f"/calls/{rid}/status", data={"csrf": token, "status": "goa"})
    assert "set to GOA" in r.text and "Towbook says Towing" in r.text and "Mark paid to Sam" in r.text
    assert "Cw1" in client.get("/billing").text
    assert "Cw1" in client.get("/calls?status=goa").text
    rep = client.get("/reports?range=all").text
    assert "1 GOA" in rep and "$200.00" in rep
    assert "Unknown status" in client.post(f"/calls/{rid}/status", data={"csrf": token, "status": "deleted"}).text
    r = client.post(f"/calls/{rid}/status", data={"csrf": token, "status": ""})
    assert "follows Towbook" in r.text
    with db.session() as s:
        assert s.get(Record, rid).status == "towing"
    login(client, "driver")
    assert client.post(f"/calls/{rid}/status", data={"csrf": token, "status": "completed"}).status_code == 403


def test_cancelled_call_pays_driver_nothing_unless_set(db, store):
    rid = add_call(db, "1", payout="75.00", status="cancelled")
    m = money(db, store, rid)
    assert m.payout == D("0.00") and m.payout_source == "cancelled"
    assert m.driver_pay == D("0.00") and m.driver_pay_source == "cancelled" and m.company_share == D("0.00")
    assert m.driver_owed == D("0.00") and m.driver_pay_state == "no_pay"
    unpriced = money(db, store, add_call(db, "2", payout=None, status="cancelled"))
    assert unpriced.payout == D("0.00") and unpriced.driver_pay == D("0.00")
    with db.session() as s:
        led = ledger.get_ledger(s, rid)
        led.payout_override = "75.00"
        led.driver_pay_override = "25.00"
    m = money(db, store, rid)
    assert m.payout == D("75.00") and m.driver_pay == D("25.00") and m.driver_owed == D("25.00") and m.company_share == D("50.00")


def test_cancelled_calls_left_out_of_report_money(db, store):
    add_call(db, "1", payout="100.00")
    add_call(db, "2", payout="75.00", status="cancelled")
    with db.session() as s:
        rows = [(r, ledger.load_money(s, [r], store)[r.id]) for r in s.scalars(ledger.calls_query())]
    rep = reports.build(rows, "America/Chicago")
    assert rep.total.gross == D("100.00") and rep.total.average == D("100.00") and rep.total.cancelled == 1 and rep.total.pending == 0


def test_set_driver_pay_on_call_page(app_env):
    client, app, mock, db = app_env
    _, rid = seed_web(app)
    with db.session() as s:
        s.get(Record, rid).status = "cancelled"
    token = login(client, "boss")
    page = client.get(f"/calls/{rid}").text
    assert "Change driver pay" in page and "Mark paid to Sam" not in page
    r = client.post(f"/calls/{rid}/driver-pay", data={"csrf": token, "driver_pay": "30"})
    assert "set to $30.00" in r.text and "Mark paid to Sam" in r.text
    r = client.post(f"/calls/{rid}/books", data={"csrf": token, "driver_pay_override": "30.00", "admin_notes": "kept"})
    assert "Mark paid to Sam" in r.text
    r = client.post(f"/calls/{rid}/driver-pay", data={"csrf": token, "driver_pay": "30.00", "reset": "1"})
    assert "automatic again" in r.text and "Mark paid to Sam" not in r.text


def test_calls_newest_first_undated_last(app_env):
    client, app, mock, db = app_env
    add_call(db, "old", when=datetime.now(timezone.utc) - timedelta(days=5))
    add_call(db, "new", when=datetime.now(timezone.utc) - timedelta(days=1))
    with db.session() as s:
        s.add(Record(kind="call", source_id="nodate", source="t", call_number="Cnodate", status="completed", fingerprint="n",
                     first_seen_at=datetime.now(timezone.utc), last_seen_at=datetime.now(timezone.utc)))
    login(client, "boss")
    html = client.get("/calls?from=&to=").text
    assert html.index("Cnew") < html.index("Cold") < html.index("Cnodate")
    assert "No date" in html


def test_startup_fills_dates_from_stored_data(store, db):
    from ridgeline_dispatch.engine import backfill_call_dates
    store.set("towbook_mapping", {"validated": True, "call": {"fields": {"source_id": "id", "received_at": "createDate"}}})
    with db.session() as s:
        s.add(Record(kind="call", source_id="9", source="towbook", status="completed", fingerprint="x",
                     raw_json='{"id": 9, "createDate": "2026-10-17T20:29:00"}'))
    assert backfill_call_dates(store) == 1
    with db.session() as s:
        assert s.query(Record).one().received_at.strftime("%Y-%m-%d %H:%M") == "2026-10-18 01:29"


def test_driver_picked_from_known_drivers(app_env):
    client, app, mock, db = app_env
    _, rid = seed_web(app)
    add_call(db, "w9", driver="Alex")
    token = login(client, "boss")
    page = client.get(f"/calls/{rid}").text
    assert "<option >Alex</option>" in page or "<option>Alex</option>" in page
    assert "Pick a driver" in client.post(f"/calls/{rid}/books", data={"csrf": token, "driver_override": "Alexx"}).text
    r = client.post(f"/calls/{rid}/books", data={"csrf": token, "driver_override": "Alex"})
    assert "Saved" in r.text and "Mark paid to Alex" in r.text
