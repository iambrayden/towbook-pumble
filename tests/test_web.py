import asyncio
import re

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from ridgeline_dispatch.adapters.mock import MockAdapter
from ridgeline_dispatch.config import Settings
from ridgeline_dispatch.crypto import SecretBox
from ridgeline_dispatch.db import Database
from ridgeline_dispatch.models import Secret
from ridgeline_dispatch.security import create_user
from ridgeline_dispatch.web.app import create_app

PW = "correct-horse-battery"


@pytest.fixture
def app_env(tmp_path):
    settings = Settings(data_dir=tmp_path, start_workers=False)
    db = Database(f"sqlite:///{tmp_path / 'web.db'}")
    box = SecretBox(Fernet.generate_key())
    mock = MockAdapter(seed=3)
    app = create_app(settings, db=db, box=box, adapter_override=mock)
    with TestClient(app, base_url="http://testserver") as client:
        create_user(db, "boss", PW, "admin")
        create_user(db, "driver", PW, "viewer")
        yield client, app, mock, db


def sync(app, mock):
    app.state.services.engine.process(asyncio.run(mock.fetch_snapshot()))


def login(client, user):
    r = client.post("/login", data={"username": user, "password": PW}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    return csrf_of(client)


def csrf_of(client):
    html = client.get("/account").text
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def test_health_endpoints(app_env):
    client, *_ = app_env
    assert client.get("/healthz").json() == {"status": "ok"}
    r = client.get("/readyz")
    assert r.status_code == 200 and r.json()["database"] == "ok"


def test_pages_require_login(app_env):
    client, *_ = app_env
    for path in ("/", "/calls", "/settings", "/integration", "/users", "/api/overview"):
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login"


def test_bad_login_and_throttle(app_env):
    client, *_ = app_env
    for _ in range(5):
        r = client.post("/login", data={"username": "boss", "password": "wrong-password!!"})
        assert "Invalid username or password" in r.text
    r = client.post("/login", data={"username": "boss", "password": PW})
    assert "Too many attempts" in r.text


def test_viewer_cannot_see_financials_or_admin_pages(app_env):
    client, app, mock, db = app_env
    sync(app, mock)
    mock.add_offer(payout="321.00")
    sync(app, mock)
    login(client, "driver")
    html = client.get("/calls?view=offers").text
    assert "$208.65" in html
    assert "$321.00" not in html and "$112.35" not in html and "Company" not in html
    assert client.get("/settings").status_code == 403
    assert client.get("/integration").status_code == 403
    assert client.get("/events").status_code == 403
    rid = re.search(r'href="/calls/(\d+)"', html).group(1)
    detail = client.get(f"/calls/{rid}").text
    assert "$321.00" not in detail and "Raw Towbook data" not in detail
    assert "completed_payout_today" not in client.get("/api/overview").json()


def test_admin_sees_financials(app_env):
    client, app, mock, db = app_env
    sync(app, mock)
    mock.add_offer(payout="321.00")
    sync(app, mock)
    login(client, "boss")
    html = client.get("/calls?view=offers").text
    assert "$321.00" in html and "$112.35" in html
    assert "completed_payout_today" in client.get("/api/overview").json()


def test_csrf_required(app_env):
    client, *_ = app_env
    login(client, "boss")
    r = client.post("/settings", data={"driver_commission_percent": "70"})
    assert r.status_code == 403


def test_cross_origin_post_refused(app_env):
    client, *_ = app_env
    token = login(client, "boss")
    r = client.post("/settings", data={"csrf": token}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403


def test_settings_validation_and_save(app_env):
    client, app, *_ = app_env
    token = login(client, "boss")
    base = {"csrf": token, "timezone": "America/Chicago", "poll_interval_seconds": "10", "retention_days": "90",
            "raw_retention_days": "14", "initial_sync_post_window_minutes": "0", "max_send_attempts": "8",
            "send_interval_seconds": "1", "pumble_text_field": "text"}
    r = client.post("/settings", data={**base, "driver_commission_percent": "150"})
    assert "between 0 and 100" in r.text
    r = client.post("/settings", data={**base, "driver_commission_percent": "65", "poll_interval_seconds": "2"})
    assert "between 5 and 15" in r.text
    r = client.post("/settings", data={**base, "driver_commission_percent": "62.5"})
    assert "Settings saved" in r.text
    assert app.state.services.store.get("driver_commission_percent") == "62.5"


def test_webhooks_stored_encrypted_and_never_shown(app_env):
    client, app, mock, db = app_env
    token = login(client, "boss")
    url = "https://api.example.test/incoming/hook-secret-123"
    r = client.post("/settings/webhooks", data={"csrf": token, "webhook_dispatch": url})
    assert "Webhooks saved" in r.text and "hook-secret-123" not in r.text
    assert "hook-secret-123" not in client.get("/settings").text
    with db.session() as s:
        stored = s.get(Secret, "webhook:dispatch").ciphertext
    assert "hook-secret-123" not in stored
    assert app.state.services.store.get_secret("webhook:dispatch") == url
    r = client.post("/settings/webhooks", data={"csrf": token, "webhook_dispatch": "http://insecure"})
    assert "https" in r.text


def test_integration_rejects_write_paths(app_env):
    client, *_ = app_env
    token = login(client, "boss")
    r = client.post("/integration", data={"csrf": token, "adapter": "towbook_session",
                                          "towbook_offer_paths": "/api/callRequests/5/accept", "towbook_call_paths": ""})
    assert "allowlist" in r.text


def test_session_invalidated_after_password_reset(app_env):
    client, app, mock, db = app_env
    login(client, "driver")
    from ridgeline_dispatch.models import User
    with db.session() as s:
        u = s.query(User).filter_by(username="driver").one()
        u.session_version += 1
    assert client.get("/", follow_redirects=False).status_code == 303


def test_security_headers(app_env):
    client, *_ = app_env
    r = client.get("/login")
    assert r.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]


def test_probe_results_are_shown(app_env):
    client, *_ = app_env
    token = login(client, "boss")
    r = client.post("/integration/probe", data={"csrf": token})
    assert "Probe finished" in r.text
    assert "Last probe (keys and types only)" in r.text
    assert "synthetic SourceRecord list" in r.text


def test_history_import_from_dashboard(app_env):
    client, app, mock, db = app_env
    sync(app, mock)
    app.state.services.store.set("history_pause_seconds", 0)
    token = login(client, "boss")
    assert "Import call history" in client.get("/integration").text
    r = client.post("/integration/history/start", data={"csrf": token, "history_start": "2026-05-01", "history_end": "2026-05-02",
                                                        "history_date_format": "%m/%d/%Y", "history_window_days": "7",
                                                        "history_split_threshold": "100"})
    assert "History import started" in r.text
    import time
    for _ in range(100):
        if app.state.services.history.state()["status"] == "finished":
            break
        time.sleep(0.02)
    page = client.get("/calls?imported=only&from=&to=").text
    assert "6 matches" in page and "Imported from history" in page
    bad = client.post("/integration/history/start", data={"csrf": token, "history_start": "2026-05-02", "history_end": "2026-05-01"})
    assert "before start" in bad.text


def test_integration_page_shows_captured_offer(app_env):
    client, app, *_ = app_env
    login(client, "boss")
    assert "offer list has been empty" in client.get("/integration").text
    app.state.services.store.set("offer_capture", {
        "at": "2026-12-16T17:50:30+00:00", "endpoint": "/api/callRequests/", "items": 1, "mapped": 0,
        "shape": {"id": "int"}, "sample": {"id": 77, "serviceNeeded": "Tire Change - Has Spare"}})
    html = client.get("/integration").text
    assert "Last time Towbook listed an offer" in html and "Tire Change - Has Spare" in html
