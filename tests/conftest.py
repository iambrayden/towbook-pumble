import json

import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select

from ridgeline_dispatch.adapters.mock import MockAdapter
from ridgeline_dispatch.crypto import SecretBox
from ridgeline_dispatch.db import Database
from ridgeline_dispatch.engine import SyncEngine
from ridgeline_dispatch.migrations import migrate
from ridgeline_dispatch.models import Event, OutboxMessage
from ridgeline_dispatch.notify.pumble import PumbleClient
from ridgeline_dispatch.store import CHANNELS, Store
from ridgeline_dispatch.workers import OutboxSender, Poller

HOOK = "https://hooks.example.test/pumble/{}"


class FakePumble:
    """Records posts; status_for(channel) decides the response."""

    def __init__(self):
        self.posts = []
        self.responses = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.posts.append((str(request.url), body))
        if self.responses:
            status, headers = self.responses.pop(0)
            return httpx.Response(status, headers=headers)
        return httpx.Response(200, text="ok")


@pytest.fixture
def box():
    return SecretBox(Fernet.generate_key())


@pytest.fixture
def db(tmp_path):
    database = Database(f"sqlite:///{tmp_path / 'test.db'}")
    migrate(database.engine)
    yield database
    database.dispose()


@pytest.fixture
def store(db, box):
    s = Store(db, box)
    for c in CHANNELS:
        s.set_secret(f"webhook:{c}", HOOK.format(c))
    s.set("send_interval_seconds", 0)
    return s


@pytest.fixture
def engine(store):
    return SyncEngine(store)


@pytest.fixture
def mock():
    return MockAdapter(seed=1)


@pytest.fixture
def poller(store, engine, mock):
    return Poller(store, engine, adapter_override=mock)


@pytest.fixture
def pumble():
    return FakePumble()


@pytest.fixture
def sender(store, engine, pumble):
    client = PumbleClient(transport=httpx.MockTransport(pumble.handler))
    return OutboxSender(store, engine, client)


def events(db, event_type=None):
    with db.session() as s:
        q = select(Event).order_by(Event.id)
        if event_type:
            q = q.where(Event.event_type == event_type)
        return list(s.scalars(q))


def outbox(db, channel=None):
    with db.session() as s:
        q = select(OutboxMessage).order_by(OutboxMessage.id)
        if channel:
            q = q.where(OutboxMessage.channel == channel)
        return list(s.scalars(q))


async def baseline(poller):
    """Run the initial synchronization against an empty or pre-filled source."""
    await poller.poll_once()
