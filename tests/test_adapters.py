import json
import logging

import httpx
import pytest

from ridgeline_dispatch.adapters.base import AuthExpired, Kind, MappingError, SourceUnavailable
from ridgeline_dispatch.adapters.mapping import FieldMapping, describe_shape, to_record
from ridgeline_dispatch.adapters.readonly import ReadOnlyViolation, check_path, check_request
from ridgeline_dispatch.adapters.towbook_browser import guard_decision
from ridgeline_dispatch.adapters.towbook_http import TowbookSessionAdapter
from ridgeline_dispatch.logging_utils import RedactingFilter, redact, register_secret

COOKIE = "ASP.NET_SessionId=abc123secretvalue; .ASPXAUTH=zzzz9999secret"

MAPPING = {
    "validated": True,
    "offer": {"list_keys": ["items"], "fields": {"source_id": ["id"], "status": ["state"], "payout": ["amount"],
                                                  "account": ["club.name"], "received_at": ["created"]}},
    "call": {"list_keys": [], "fields": {"source_id": ["id"], "call_number": ["callNumber"], "status": ["status.name"]}},
    "offer_status": {"Waiting": "pending", "Accepted": "accepted"},
    "call_status": {"Dispatched": "dispatched", "Completed": "completed"},
}


class Recorder:
    def __init__(self, responses):
        self.responses = responses
        self.requests = []

    def __call__(self, request: httpx.Request):
        self.requests.append(request)
        handler = self.responses.get(request.url.path)
        if handler is None:
            return httpx.Response(404)
        return handler(request) if callable(handler) else handler


def adapter(rec, mapping=MAPPING, **kw):
    return TowbookSessionAdapter(cookie=COOKIE, mapping=FieldMapping.from_dict(mapping), transport=httpx.MockTransport(rec), **kw)


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_write_methods_refused(method):
    with pytest.raises(ReadOnlyViolation):
        check_request(method, "https://app.towbook.com/api/calls/")


@pytest.mark.parametrize("path", ["/api/calls/1/uncancel", "/api/callRequests/5/accept", "/api/pusher", "/api/calls/../x", "/Login"])
def test_paths_outside_allowlist_refused(path):
    with pytest.raises(ReadOnlyViolation):
        check_path(path)


def test_other_host_refused():
    with pytest.raises(ReadOnlyViolation):
        check_request("GET", "https://evil.example/api/calls/")


async def test_session_adapter_only_sends_get_and_maps_conservatively():
    rec = Recorder({
        "/api/callRequests/": httpx.Response(200, json={"items": [
            {"id": 11, "state": "Waiting", "amount": "130.00", "club": {"name": "Club"}, "created": "2026-12-16T10:00:00Z"},
            {"id": 12, "state": "Awarded To Us", "amount": None},
            {"id": 13, "state": "Accepted", "created": "2026-12-16 10:00"},
        ]}),
        "/api/calls/": httpx.Response(200, json=[{"id": 99, "callNumber": "C-1", "status": {"name": "Dispatched"}}]),
    })
    a = adapter(rec)
    snap = await a.fetch_snapshot()
    await a.close()
    assert {r.method for r in rec.requests} == {"GET"}
    assert all(r.headers.get("cookie") == COOKIE for r in rec.requests)
    o = {r.source_id: r for r in snap.offers}
    assert o["11"].status == "pending" and str(o["11"].payout) == "130.00" and o["11"].account == "Club"
    assert o["12"].status == "unknown" and o["12"].raw_status == "Awarded To Us"
    assert o["12"].payout is None
    assert o["13"].status == "accepted" and o["13"].received_at is None
    assert snap.calls[0].status == "dispatched" and snap.calls[0].call_number == "C-1"


async def test_unvalidated_mapping_refuses_to_run():
    rec = Recorder({})
    a = adapter(rec, mapping={**MAPPING, "validated": False})
    with pytest.raises(MappingError):
        await a.fetch_snapshot()
    assert rec.requests == []


@pytest.mark.parametrize("response", [
    httpx.Response(302, headers={"Location": "/Login"}),
    httpx.Response(401),
    httpx.Response(200, text='<html><form action="/login"><input type="password" name="password"></form></html>'),
])
async def test_session_expiry_detected(response):
    a = adapter(Recorder({"/api/callRequests/": response}))
    with pytest.raises(AuthExpired):
        await a.fetch_snapshot()


async def test_server_error_is_unavailable_and_message_has_no_cookie():
    a = adapter(Recorder({"/api/callRequests/": httpx.Response(503)}))
    with pytest.raises(SourceUnavailable) as exc:
        await a.fetch_snapshot()
    assert "secret" not in str(exc.value)


async def test_missing_list_marks_snapshot_incomplete():
    a = adapter(Recorder({"/api/callRequests/": httpx.Response(200, json={"unexpected": True}),
                          "/api/calls/": httpx.Response(200, json=[])}))
    snap = await a.fetch_snapshot()
    assert snap.offers == [] and snap.offers_complete is False and snap.calls_complete is True


async def test_probe_reports_shape_without_values():
    a = adapter(Recorder({"/api/callRequests/": httpx.Response(200, json={"items": [{"id": 1, "state": "Waiting", "phone": "555-0100"}]}),
                          "/api/calls/": httpx.Response(200, json=[])}))
    report = await a.probe()
    text = json.dumps(report)
    assert "555-0100" not in text and "phone" in text
    assert report[0]["status_values"] == ["Waiting"]


def test_status_mapping_rejects_invalid_targets():
    with pytest.raises(ValueError):
        FieldMapping.from_dict({"offer_status": {"x": "won"}})


def test_unknown_record_without_id_is_skipped():
    assert to_record(Kind.OFFER, {"state": "Waiting"}, FieldMapping.from_dict(MAPPING), "t") is None


def test_describe_shape():
    assert describe_shape({"a": [{"b": 1}]}) == {"a": [{"b": "int"}, "... 1 items"]}


@pytest.mark.parametrize("method,url,login,ok", [
    ("GET", "https://app.towbook.com/anything", False, True),
    ("POST", "https://app.towbook.com/api/callRequests/5/accept", False, False),
    ("POST", "https://app.towbook.com/api/calls/5", True, False),
    ("POST", "https://app.towbook.com/Security/Login", True, True),
    ("POST", "https://app.towbook.com/Security/Login", False, False),
    ("PUT", "https://app.towbook.com/Security/Login", True, False),
    ("DELETE", "https://app.towbook.com/api/calls/5", False, False),
])
def test_browser_guard(method, url, login, ok):
    assert guard_decision(method, url, login, "https://app.towbook.com/Security/Login") is ok


def test_redaction_of_known_secrets_and_patterns(caplog):
    register_secret("hunter2-super-secret")
    assert "hunter2" not in redact("password is hunter2-super-secret")
    assert "abc" not in redact("Cookie: session=abc; other=def")
    assert "XYZ" not in redact("posting to https://api.pumble.com/workspaces/1/incomingWebhooks/XYZ")
    logger = logging.getLogger("redaction-test")
    logger.addFilter(RedactingFilter())
    with caplog.at_level(logging.INFO):
        logger.info("token=%s", "tok_abcdef123")
    assert "tok_abcdef123" not in caplog.text


def test_adapter_registers_cookie_for_redaction():
    TowbookSessionAdapter(cookie=COOKIE, mapping=FieldMapping.from_dict(MAPPING))
    assert "abc123secretvalue" not in redact("error near abc123secretvalue")


async def test_probe_lists_status_numbers_with_examples_and_candidates():
    mapping = {**MAPPING, "call": {"list_keys": [], "fields": {"source_id": ["id"], "call_number": ["callNumber"], "status": ["status.id"]}}}
    calls = [{"id": i, "callNumber": 500 + i, "status": {"id": 3 if i < 4 else 7}} for i in range(6)]
    rec = Recorder({
        "/api/callRequests/": httpx.Response(200, json={"items": []}),
        "/api/calls/": httpx.Response(200, json=calls),
        "/api/calls/completed": httpx.Response(200, json=calls[:2]),
        "/api/calls/cancelled": httpx.Response(200, json=[]),
        "/api/calls/Current": httpx.Response(404),
        "/api/companydispatchstatuses": httpx.Response(200, json=[]),
    })
    report = await adapter(rec, mapping=mapping).probe()
    board = report[1]
    assert board["status_samples"][0] == {"status": "3", "count": 4, "examples": ["500", "501", "502"]}
    assert {r["endpoint"] for r in report if r["kind"].startswith("candidate")} == {
        "/api/calls/completed", "/api/calls/cancelled", "/api/calls/Current", "/api/companydispatchstatuses"}
    assert next(r for r in report if r["endpoint"] == "/api/calls/Current")["ok"] is False
    assert {r.method for r in rec.requests} == {"GET"}


def test_zero_payout_is_treated_as_missing_by_default():
    m = FieldMapping.from_dict(MAPPING)
    assert to_record(Kind.OFFER, {"id": 1, "amount": 0.0}, m, "t").payout is None
    m2 = FieldMapping.from_dict({**MAPPING, "payout_zero_is_missing": False})
    assert str(to_record(Kind.OFFER, {"id": 1, "amount": 0}, m2, "t").payout) == "0.00"


BILLING = {**MAPPING, "payout_from_text": True,
           "call": {"list_keys": [], "fields": {"source_id": ["id"], "status": ["status.id"],
                                                "payout": ["attributes[attributeId=47].value"]}}}


def _call(note):
    attrs = [{"attributeId": 12, "value": "x"}]
    if note is not None:
        attrs.append({"attributeId": 47, "value": note})
    return {"id": 1, "status": {"id": 3}, "attributes": attrs}


@pytest.mark.parametrize("note,expected", [
    ("Agero PO 55 - $85", "85.00"),
    ("pay $1,250.50 per club", "1250.50"),
    ("$85 confirmed, $85 again", "85.00"),
    ("$ 92.5", "92.50"),
    ("no amount yet", None),
    ("$85 or $95 if winch", None),
    ("", None),
    (None, None),
])
def test_payout_from_billing_notes(note, expected):
    rec = to_record(Kind.CALL, _call(note), FieldMapping.from_dict(BILLING), "t")
    assert (str(rec.payout) if rec.payout is not None else None) == expected


async def test_probe_reports_attribute_ids_and_billing_note_counts():
    calls = [dict(_call(n), id=i) for i, n in enumerate(["$85", "none", "$5 or $6", None])]
    rec = Recorder({"/api/callRequests/": httpx.Response(200, json=[]), "/api/calls/": httpx.Response(200, json=calls)})
    report = await adapter(rec, mapping=BILLING).probe()
    board = report[1]
    ids = {a["attributeId"]: a["calls"] for a in board["attribute_ids"]}
    assert ids == {"12": 4, "47": 3}
    assert board["payout_text_check"] == {"field_missing": 1, "no_amount": 1, "one_amount": 1, "several_amounts": 1}
    assert "$85" not in json.dumps(report)


def test_template_fields_join_existing_parts():
    m = FieldMapping.from_dict({"call": {"fields": {"source_id": ["id"],
        "vehicle": ["fmt:{assets.0.year} {assets.0.make} {assets.0.model}"],
        "driver": ["assets.0.driver.name", "assets.0.drivers.0.driver.name"]}}})
    rec = to_record(Kind.CALL, {"id": 1, "assets": [{"year": 2018, "make": "Ford", "model": "", "drivers": [{"driver": {"name": "Sam"}}]}]}, m, "t")
    assert rec.vehicle == "2018 Ford" and rec.driver == "Sam"
    assert to_record(Kind.CALL, {"id": 2, "assets": []}, m, "t").vehicle is None


def test_status_labels():
    from ridgeline_dispatch.notify.format import status_label
    assert status_label("completed", "5") == "Completed"
    assert status_label("unknown", "3") == "Towbook status 3 (not mapped yet)"
    assert status_label("unknown", "Hold") == "Hold"
