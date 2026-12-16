import asyncio
from datetime import date, timedelta

import httpx
from sqlalchemy import create_engine, inspect, text

from ridgeline_dispatch.adapters.base import CallStatus
from ridgeline_dispatch.adapters.mapping import FieldMapping
from ridgeline_dispatch.adapters.towbook_http import TowbookSessionAdapter
from ridgeline_dispatch.history import HistoryImporter, plan_windows
from ridgeline_dispatch.migrations import MIGRATIONS, latest_version, migrate
from ridgeline_dispatch.models import Record
from ridgeline_dispatch.workers import run_retention

from .conftest import baseline, events, outbox


async def wait_done(imp):
    for _ in range(200):
        if not imp.running:
            return imp.state()
        await asyncio.sleep(0.01)
    raise AssertionError("import did not finish")


def test_windows_overlap_and_cover_range():
    w = plan_windows(date(2026, 1, 1), date(2026, 1, 20), 7)
    assert w == [["2026-01-01", "2026-01-08"], ["2026-01-08", "2026-01-15"], ["2026-01-15", "2026-01-20"]]
    assert plan_windows(date(2026, 1, 1), date(2026, 1, 1), 7) == [["2026-01-01", "2026-01-01"]]


async def test_import_is_silent_and_deduplicated(poller, mock, db, store, engine):
    store.set("history_pause_seconds", 0)
    await baseline(poller)
    live = mock.add_call(manual=True, status=CallStatus.ENROUTE)
    await poller.poll_once()
    posts_before = len(outbox(db))
    imp = HistoryImporter(store, engine, poller)
    imp.start(date(2026, 3, 1), date(2026, 3, 10))
    st = await wait_done(imp)
    assert st["status"] == "finished"
    assert st["inserted"] == 30
    assert len(outbox(db)) == posts_before
    assert [e.event_type for e in events(db)][-1] == "manual_call_created"
    with db.session() as s:
        rows = s.query(Record).filter_by(imported=True).all()
        assert len(rows) == 30 and all(not r.listed and r.received_at for r in rows)
        assert s.query(Record).filter_by(source_id=live.source_id).one().imported is False
    imp.start(date(2026, 3, 1), date(2026, 3, 10))
    st = await wait_done(imp)
    assert st["inserted"] == 0 and st["skipped"] > 0
    await poller.poll_once()
    assert len(outbox(db)) == posts_before


async def test_import_splits_full_windows(poller, mock, store, engine):
    store.set("history_pause_seconds", 0)
    store.set("history_split_threshold", 10)
    mock.history_per_day = 4
    await baseline(poller)
    imp = HistoryImporter(store, engine, poller)
    imp.start(date(2026, 2, 1), date(2026, 2, 8))
    st = await wait_done(imp)
    assert st["status"] == "finished" and st["splits"] > 0 and st["inserted"] == 32


async def test_import_pauses_on_auth_and_resumes(poller, mock, store, engine):
    store.set("history_pause_seconds", 0)
    await baseline(poller)
    mock.fail_auth = True
    imp = HistoryImporter(store, engine, poller)
    imp.start(date(2026, 4, 1), date(2026, 4, 3))
    st = await wait_done(imp)
    assert st["status"] == "paused" and "sign-in" in st["message"]
    mock.fail_auth = False
    imp.resume()
    st = await wait_done(imp)
    assert st["status"] == "finished" and st["inserted"] == 9


async def test_restart_marks_running_import_interrupted(store, engine, poller):
    store.set_checkpoint("history_import", '{"status": "running", "pending": [["2026-01-01", "2026-01-02"]]}')
    imp = HistoryImporter(store, engine, poller)
    imp.mark_interrupted()
    assert imp.state()["status"] == "interrupted"


async def test_retention_keeps_imported_calls(poller, mock, store, engine, db):
    store.set("history_pause_seconds", 0)
    await baseline(poller)
    imp = HistoryImporter(store, engine, poller)
    imp.start(date(2024, 1, 1), date(2024, 1, 2))
    await wait_done(imp)
    from datetime import datetime, timezone
    run_retention(store, now=datetime.now(timezone.utc) + timedelta(days=4000))
    with db.session() as s:
        assert s.query(Record).filter_by(imported=True).count() == 6


async def test_session_search_uses_get_with_dates():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=[{"id": 5, "callNumber": 77, "status": {"id": 3}, "createDate": "2026-01-02T09:30:00"}])

    mapping = FieldMapping.from_dict({"validated": True, "naive_time_zone": "America/Chicago", "call": {
        "fields": {"source_id": ["id"], "call_number": ["callNumber"], "status": ["status.id"], "received_at": ["createDate"]}}})
    a = TowbookSessionAdapter(cookie="sess=abcdefgh123", mapping=mapping, transport=httpx.MockTransport(handler))
    records, count = await a.search_calls(date(2026, 1, 1), date(2026, 1, 8))
    assert count == 1 and records[0].call_number == "77"
    assert records[0].received_at.isoformat() == "2026-01-02T15:30:00+00:00"
    req = seen[0]
    assert req.method == "GET" and req.url.path == "/api/calls/search"
    assert req.url.params["startDate"] == "01/01/2026" and req.url.params["endDate"] == "01/08/2026"


def test_naive_times_ignored_without_zone():
    from ridgeline_dispatch.adapters.base import Kind
    from ridgeline_dispatch.adapters.mapping import to_record
    m = FieldMapping.from_dict({"call": {"fields": {"source_id": ["id"], "received_at": ["createDate"]}}})
    assert to_record(Kind.CALL, {"id": 1, "createDate": "2026-01-02T09:30:00"}, m, "t").received_at is None


def test_migration_from_version_1(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with eng.begin() as conn:
        from ridgeline_dispatch.models import SchemaVersion
        SchemaVersion.__table__.create(conn)
        MIGRATIONS[0][2](conn)
        conn.execute(text("ALTER TABLE records DROP COLUMN imported"))
        conn.execute(SchemaVersion.__table__.insert().values(version=1))
    assert migrate(eng) == latest_version()
    assert "imported" in {c["name"] for c in inspect(eng).get_columns("records")}
