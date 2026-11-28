import os
import tempfile

import pytest

# Isolated database per test session, set before watt_lanes is imported
_tmp = tempfile.mkdtemp(prefix="watt-lanes-test-")
os.environ["DATABASE_URL"] = f"sqlite:///{_tmp}/test.db"
os.environ["CONFIG_FILE"] = os.path.join(_tmp, "missing-config.json")
os.environ["COLLECTOR"] = "0"  # tests poll explicitly
os.environ["PRICE_DOWNLOAD"] = "0"
os.environ["WATT_LANES_SECRET_KEY"] = "kNh0yW8wq1t6zJxH3o0m6l9Yv8G2cQZ3B6s4m1E9dXo="  # a fixed Fernet key

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from watt_lanes import auth  # noqa: E402
from watt_lanes.database import Base, SessionLocal, engine, init_db  # noqa: E402
from watt_lanes.main import app  # noqa: E402
from watt_lanes.models import Role  # noqa: E402
from watt_lanes.permissions import ensure_builtin_roles, ensure_default_group  # noqa: E402

init_db()

ADMIN_PASSWORD = "admin-password"


def _empty_tables():
    with engine.begin() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            conn.execute(table.delete())
    with SessionLocal() as db:
        ensure_builtin_roles(db)  # back to the installed roles
        ensure_default_group(db)
    auth._FAILS.clear()


def role_id(name):
    with SessionLocal() as db:
        return db.scalar(select(Role.id).where(Role.name == name))


@pytest.fixture()
def anon():
    """A client that is not signed in, on an empty database (setup not done)."""
    _empty_tables()
    with TestClient(app) as c:
        yield c
    _empty_tables()


@pytest.fixture()
def client(anon):
    """Signed in as the first administrator."""
    r = anon.post("/api/auth/setup", json={"username": "admin", "full_name": "Ada Admin", "password": ADMIN_PASSWORD})
    assert r.status_code == 201, r.text
    return anon


@pytest.fixture()
def make_driver(client):
    """Create a user with a role on the given houses and return a client signed in as that user."""
    opened = []

    def make(house_ids, username="dave", role="Owner", global_role=None):
        grants = [{"house_id": c, "role_id": role_id(role)} for c in house_ids]
        body = {"username": username, "full_name": "Dave Driver", "role_id": role_id(global_role) if global_role else None, "password": "driver-password", "grants": grants}
        r = client.post("/api/users", json=body)
        assert r.status_code == 201, r.text
        c = TestClient(app)
        opened.append(c)
        assert c.post("/api/auth/login", json={"username": username, "password": "driver-password"}).status_code == 200
        return c

    yield make
    for c in opened:
        c.close()


@pytest.fixture()
def house(client):
    r = client.post("/api/houses", json={"name": "Gaspard 16", "grid_type": "tri_n", "main_fuse_a": 40, "timezone": "Europe/Brussels"})
    assert r.status_code == 201, r.text
    return r.json()


class Mailbox:
    """The e-mails Watt-lanes sent (a local SMTP server), decoded."""

    def __init__(self):
        self.raw = []

    async def handle_DATA(self, server, session, envelope):  # noqa: N802
        self.raw.append((envelope.rcpt_tos, envelope.content))
        return "250 OK"

    @property
    def messages(self):
        """(recipient, subject, text) of each e-mail, oldest first."""
        import email
        from email import policy

        out = []
        for to, content in self.raw:
            msg = email.message_from_bytes(content, policy=policy.default)
            out.append((to[0], msg["Subject"], msg.get_body(preferencelist=("plain",)).get_content()))
        return out

    def link(self, to=None):
        """The link of the last e-mail (sent to that address)."""
        import re

        to_, _subject, text = [m for m in self.messages if to is None or m[0] == to][-1]
        return re.search(r"https?://\S+", text).group(0)

    def token(self, to=None):
        return self.link(to).split("token=")[1]


@pytest.fixture()
def mailbox(client):
    """E-mail set up and enabled, towards a local SMTP server whose messages can be read."""
    import socket

    from aiosmtpd.controller import Controller

    with socket.socket() as s:  # a free port (the controller can't wait on port 0)
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    box = Mailbox()
    controller = Controller(box, hostname="127.0.0.1", port=port)
    controller.start()
    r = client.put(
        "/api/settings/email", json={"enabled": True, "host": "127.0.0.1", "port": port, "security": "none", "from_address": "wl@example.com", "from_name": "Watt-lanes"}
    )
    assert r.status_code == 200, r.text
    yield box
    controller.stop()


class FakeHA:
    """A Home Assistant in memory: states (entity → (value, unit)), statistics, Energy dashboard."""

    label = "Home Assistant"
    fields = (("url", "Home Assistant URL (e.g. http://homeassistant.local:8123)", False, True), ("token", "Long-lived access token", True, True))
    states: dict = {}
    stats: dict = {}
    prefs: dict | None = None
    fail: str | None = None
    pushed: dict = {}  # entity → [(time, value, unit)]: the changes a subscription would have pushed

    def __init__(self, config):
        from watt_lanes.connectors import ConnectorError

        if not config.get("url") or not config.get("token"):
            raise ConnectorError("Enter: url, token")
        self.config = config

    def _check(self):
        from watt_lanes.connectors import ConnectorError

        if FakeHA.fail:
            raise ConnectorError(FakeHA.fail)

    async def describe(self):
        self._check()
        return {"name": "Test home", "version": "2026.11.0"}

    async def read(self, entity_ids):
        from watt_lanes.connectors import Reading

        self._check()
        out = {}
        for e in entity_ids:
            if e in FakeHA.states:
                value, unit = FakeHA.states[e]
                out[e] = Reading(e, value, unit, history=FakeHA.pushed.pop(e, []))
            else:
                out[e] = Reading(e, None, error=f"no entity {e}")
        return out

    async def entities(self):
        from watt_lanes.connectors import Entity

        self._check()
        return [Entity(e, e.split(".")[1], unit, None, "measurement", str(v)) for e, (v, unit) in sorted(FakeHA.states.items())]

    async def statistics(self, entity_ids, start, end, period):
        self._check()
        return {e: [p for p in FakeHA.stats.get((e, period), []) if start <= p.start < end] for e in entity_ids}

    async def energy_prefs(self):
        self._check()
        return FakeHA.prefs

    async def close(self):
        pass


@pytest.fixture()
def fake_ha(monkeypatch):
    from watt_lanes.collector import COLLECTOR
    from watt_lanes.connectors import registry

    FakeHA.states, FakeHA.stats, FakeHA.prefs, FakeHA.fail, FakeHA.pushed = {}, {}, None, None, {}
    monkeypatch.setitem(registry.CONNECTORS, "homeassistant", FakeHA)
    COLLECTOR._connectors.clear()
    COLLECTOR._tracks.clear()
    yield FakeHA
    COLLECTOR._connectors.clear()
    COLLECTOR._tracks.clear()


@pytest.fixture()
def source(client, fake_ha):
    r = client.post("/api/sources", json={"name": "HA", "config": {"url": "http://ha.local:8123", "token": "secret-token"}})
    assert r.status_code == 201, r.text
    return r.json()
