import json
import re

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from ridgeline_dispatch.adapters.mock import MockAdapter
from ridgeline_dispatch.config import Settings
from ridgeline_dispatch.crypto import SecretBox
from ridgeline_dispatch.db import Database
from ridgeline_dispatch.security import create_user
from ridgeline_dispatch.web.app import create_app

PW = "correct-horse-battery"


@pytest.fixture
def env(tmp_path):
    upd = tmp_path / "update"
    settings = Settings(data_dir=tmp_path / "data", update_dir=upd, start_workers=False)
    settings.data_dir.mkdir()
    db = Database(f"sqlite:///{tmp_path / 'web.db'}")
    app = create_app(settings, db=db, box=SecretBox(Fernet.generate_key()), adapter_override=MockAdapter(seed=1))
    with TestClient(app, base_url="http://testserver") as client:
        create_user(db, "boss", PW, "admin")
        create_user(db, "driver", PW, "viewer")
        yield client, settings


def login(client, user):
    client.post("/login", data={"username": user, "password": PW}, follow_redirects=False)
    return re.search(r'name="csrf" value="([^"]+)"', client.get("/account").text).group(1)


def write_status(settings, **data):
    settings.update_dir.mkdir(exist_ok=True)
    base = {"state": "checked", "message": "Checked GitHub.", "at": "2026-12-16T12:00:00-0600",
            "commit": "abc1234", "subject": "Mobile layout", "checked_at": "2026-12-16T12:00:00-0600", "pending": []}
    base.update(data)
    (settings.update_dir / "status.json").write_text(json.dumps(base))


def test_not_installed_shows_setup_steps(env):
    client, _ = env
    login(client, "boss")
    html = client.get("/updates").text
    assert "update service isn" in html and "./deploy/install.sh" in html


def test_viewer_cannot_use_updates(env):
    client, settings = env
    token = login(client, "driver")
    assert client.get("/updates").status_code == 403
    assert client.post("/updates/install", data={"csrf": token}).status_code == 403
    assert not (settings.data_dir / "update-request").exists()


def test_shows_pending_updates_and_nav_badge(env):
    client, settings = env
    write_status(settings, pending=[{"commit": "def5678", "date": "2026-12-16T11:00:00-06:00", "subject": "Offer recorder"}])
    login(client, "boss")
    html = client.get("/updates").text
    assert "Offer recorder" in html and "1 update available" in html and "Install update" in html
    assert "1 new" in client.get("/").text


def test_up_to_date_has_no_install_button(env):
    client, settings = env
    write_status(settings)
    login(client, "boss")
    html = client.get("/updates").text
    assert "Up to date" in html and "/updates/install" not in html


def test_check_writes_request_once(env):
    client, settings = env
    write_status(settings)
    token = login(client, "boss")
    r = client.post("/updates/check", data={"csrf": token}, follow_redirects=False)
    assert r.status_code == 303 and "msg=" in r.headers["location"]
    assert (settings.data_dir / "update-request").read_text() == "check"
    r = client.post("/updates/install", data={"csrf": token}, follow_redirects=False)
    assert "err=" in r.headers["location"]
    assert (settings.data_dir / "update-request").read_text() == "check"


def test_install_refused_while_running_and_bad_csrf(env):
    client, settings = env
    write_status(settings, state="updating", at="2099-01-01T00:00:00+0000")
    token = login(client, "boss")
    assert client.post("/updates/install", data={"csrf": "nope"}).status_code == 403
    r = client.post("/updates/install", data={"csrf": token}, follow_redirects=False)
    assert "err=" in r.headers["location"]
    assert not (settings.data_dir / "update-request").exists()
    assert 'data-autorefresh="5"' in client.get("/updates").text


def test_install_writes_update_request(env):
    client, settings = env
    write_status(settings, pending=[{"commit": "def5678", "date": "", "subject": "x"}])
    token = login(client, "boss")
    client.post("/updates/install", data={"csrf": token}, follow_redirects=False)
    assert (settings.data_dir / "update-request").read_text() == "update"
