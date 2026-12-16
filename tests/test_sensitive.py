import json
from decimal import Decimal

from ridgeline_dispatch.adapters.base import Kind
from ridgeline_dispatch.adapters.mapping import FieldMapping, payout_text_check, to_record
from ridgeline_dispatch.engine import import_history
from ridgeline_dispatch.logging_utils import redact
from ridgeline_dispatch.migrations import m0004_scrub_card_data
from ridgeline_dispatch.models import Record
from ridgeline_dispatch.sensitive import scrub, scrub_text

NOTE = "CCN: 4111111111111111, Exp: 2031-09-01 00:00:00, CCV: 344, Billing Zip: 37604"

CALL = {
    "id": 900001, "callNumber": 2812, "status": {"id": 5}, "account": {"company": "Allied Dispatch Solutions"},
    "reason": {"name": "Jump Start"}, "invoiceTotal": 41.0, "purchaseOrderNumber": "0010337491",
    "notes": "Coordinates: 38.7386953, -90.37094739999999 call 314-853-0958",
    "attributes": [{"attributeId": 47, "value": NOTE}, {"attributeId": 4, "value": "0010337491"}],
}

MAPPING = FieldMapping.from_dict({
    "validated": True,
    "call": {"fields": {"source_id": "id", "status": "status.id", "payout": ["attributes[attributeId=47].value", "invoiceTotal"]}},
    "call_status": {"5": "completed"}, "payout_from_text": True,
})


def test_card_details_removed():
    out = scrub_text(NOTE)
    assert "4111" not in out and "344" not in out and "2031" not in out
    assert "[card removed]" in out and "Billing Zip: 37604" in out
    assert scrub_text("card 4111 1111 1111 1111 ok") == "card [card removed] ok"
    assert scrub_text("CVV 123") == "CVV [removed]"


def test_ordinary_numbers_kept():
    for text in ("PO 0010337491", "314-853-0958", "38.7386953, -90.37094739999999", "2026-09-22T02:07:06", "Paid $185.00"):
        assert scrub_text(text) == text


def test_scrub_walks_json():
    out = scrub(CALL)
    assert "4111111111111111" not in json.dumps(out)
    assert out["purchaseOrderNumber"] == "0010337491" and out["invoiceTotal"] == 41.0


def test_logs_never_show_card_numbers():
    assert "4111111111111111" not in redact(f"failed parsing {NOTE}")


def test_payout_falls_back_when_billing_note_has_no_amount():
    rec = to_record(Kind.CALL, CALL, MAPPING, "towbook")
    assert rec.payout == Decimal("41.00")
    with_amount = dict(CALL, attributes=[{"attributeId": 47, "value": "Motor club pays $95.00"}])
    assert to_record(Kind.CALL, with_amount, MAPPING, "towbook").payout == Decimal("95.00")
    nothing = dict(CALL, invoiceTotal=0.0)
    assert to_record(Kind.CALL, nothing, MAPPING, "towbook").payout is None
    counts = payout_text_check([CALL, with_amount, nothing], MAPPING.call.fields["payout"])
    assert counts["no_amount"] == 2 and counts["one_amount"] == 1 and counts["amount_with_fallbacks"] == 2


def test_stored_raw_data_has_no_card(engine, db):
    rec = to_record(Kind.CALL, CALL, MAPPING, "towbook")
    import_history(engine, [rec])
    with db.session() as s:
        raw = s.query(Record).one().raw_json
    assert "4111111111111111" not in raw and "0010337491" in raw


def test_import_fills_missing_payout(engine, db):
    no_pay = dict(CALL, invoiceTotal=0.0)
    import_history(engine, [to_record(Kind.CALL, no_pay, MAPPING, "towbook")])
    import_history(engine, [to_record(Kind.CALL, CALL, MAPPING, "towbook")])
    with db.session() as s:
        row = s.query(Record).one()
        assert row.payout == "41.00" and row.driver_pay == "26.65" and row.company_share == "14.35"


def test_migration_scrubs_existing_rows(db):
    with db.session() as s:
        s.add(Record(kind="call", source_id="1", source="t", status="completed", fingerprint="x", raw_json=json.dumps(CALL)))
    with db.engine.begin() as conn:
        m0004_scrub_card_data(conn)
    with db.session() as s:
        assert "4111111111111111" not in s.query(Record).one().raw_json


def test_service_read_from_notes_when_placeholder(engine, db):
    mapping = FieldMapping.from_dict({"validated": True, "payout_from_text": True,
                                      "call": {"fields": {"source_id": "id", "service": "reason.name"}}})
    item = {"id": 5, "reason": {"name": "See Notes..."},
            "notes": "Service Needed: Tire Change - Has Spare\t\t\nBreakdown Reason: Tires"}
    assert to_record(Kind.CALL, item, mapping, "t").service == "Tire Change"
    assert to_record(Kind.CALL, dict(item, notes="nothing here"), mapping, "t").service == "See Notes..."
    assert to_record(Kind.CALL, dict(item, reason={"name": "Jump Start"}), mapping, "t").service == "Jump Start"
    import_history(engine, [to_record(Kind.CALL, dict(item, notes=""), mapping, "t")])
    import_history(engine, [to_record(Kind.CALL, item, mapping, "t")])
    with db.session() as s:
        assert s.query(Record).one().service == "Tire Change"


def test_short_expiry_removed():
    assert scrub_text("Amount: $56.14, CCN: 4111111111111111, Exp: 1226, CCV: 376") == \
        "Amount: $56.14, CCN: [card removed], Exp: [removed], CCV: [removed]"


def test_towbook_local_times_use_company_timezone(store):
    from ridgeline_dispatch.workers import build_adapter
    store.set("adapter", "towbook_session")
    store.set_secret("towbook_cookie", "session=test")
    store.set("towbook_mapping", {"validated": True, "call": {"fields": {"source_id": "id", "received_at": "createDate"}}})
    adapter = build_adapter(store, {})
    rec = to_record(Kind.CALL, {"id": 1, "createDate": "2026-10-17T20:29:00"}, adapter.mapping, "t")
    assert rec.received_at.isoformat() == "2026-10-18T01:29:00+00:00"


def test_import_fills_missing_call_date(engine, db):
    mapping = FieldMapping.from_dict({"validated": True, "naive_time_zone": "America/Chicago",
                                      "call": {"fields": {"source_id": "id", "received_at": "createDate"}}})
    import_history(engine, [to_record(Kind.CALL, {"id": 7}, mapping, "t")])
    import_history(engine, [to_record(Kind.CALL, {"id": 7, "createDate": "2026-10-17T20:29:00"}, mapping, "t")])
    with db.session() as s:
        assert s.query(Record).one().received_at.strftime("%Y-%m-%d %H:%M") == "2026-10-18 01:29"


def test_offer_list_is_captured_when_towbook_shows_one(tmp_path):
    import asyncio
    import httpx
    from ridgeline_dispatch.adapters.mapping import FieldMapping
    from ridgeline_dispatch.adapters.towbook_http import TowbookSessionAdapter

    offer = {"id": 991, "provider": "Roadside Protect", "card": "4111111111111111"}

    def handler(request):
        if request.url.path == "/api/callRequests/":
            return httpx.Response(200, json=[offer])
        return httpx.Response(200, json=[])

    mapping = FieldMapping.from_dict({"validated": True, "offer": {"fields": {"source_id": ["id"]}}, "call": {"fields": {"source_id": ["id"]}}})
    adapter = TowbookSessionAdapter("a=b", mapping, transport=httpx.MockTransport(handler))
    snap = asyncio.run(adapter.fetch_snapshot())
    assert len(snap.offers) == 1
    cap = adapter.offer_capture
    assert cap["items"] == 1 and cap["mapped"] == 1 and cap["endpoint"] == "/api/callRequests/"
    assert cap["sample"]["provider"] == "Roadside Protect"
    assert "4111111111111111" not in str(cap)


def test_empty_offer_list_is_not_captured():
    import asyncio
    import httpx
    from ridgeline_dispatch.adapters.mapping import FieldMapping
    from ridgeline_dispatch.adapters.towbook_http import TowbookSessionAdapter

    mapping = FieldMapping.from_dict({"validated": True, "offer": {"fields": {"source_id": ["id"]}}, "call": {"fields": {"source_id": ["id"]}}})
    adapter = TowbookSessionAdapter("a=b", mapping, transport=httpx.MockTransport(lambda r: httpx.Response(200, json=[])))
    asyncio.run(adapter.fetch_snapshot())
    assert adapter.offer_capture is None


def test_template_reads_a_real_towbook_offer():
    import json
    from pathlib import Path
    from ridgeline_dispatch.adapters.base import Kind
    from ridgeline_dispatch.adapters.mapping import FieldMapping, to_record

    data = json.loads((Path(__file__).resolve().parents[1] / "ridgeline_dispatch/adapters/mapping_template.json").read_text())
    data["validated"] = True
    mapping = FieldMapping.from_dict(data)
    item = {"callRequestId": 346528989, "accountName": "Urgent.ly", "offerAmount": 0.0, "startingLocation": "123 Test St, Anytown",
            "reason": "TEST digital dispatch", "serviceNeeded": "Tow", "vehicle": "2021 Toyota Camry (TEST DISPATCH)",
            "purchaseOrderNumber": "TEST-20261216174100007", "towDestination": "456 Dropoff Ave, Anytown", "maxEta": 180,
            "expirationDate": "2026-12-16T17:11:00.007", "requestDate": "2026-12-16T16:41:00.007",
            "expirationDateUtc": "2026-12-16T23:11:00.007Z", "requestDateUtc": "2026-12-16T22:41:00.007Z", "status": 0}
    rec = to_record(Kind.OFFER, item, mapping, "test")
    assert rec.source_id == "346528989" and rec.status == "pending" and rec.account == "Urgent.ly"
    assert rec.service == "Tow" and rec.payout is None
    assert rec.received_at.isoformat().startswith("2026-12-16T22:41")
