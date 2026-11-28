"""Pushed readings: Home Assistant's subscription, and the collector's time-weighted minutes."""

import asyncio
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from aiohttp import web
from sqlalchemy import select

from watt_lanes.collector import COLLECTOR
from watt_lanes.connectors.homeassistant import HomeAssistantConnector
from watt_lanes.database import SessionLocal
from watt_lanes.models import Sample

BXL = ZoneInfo("Europe/Brussels")


def poll(now):
    with SessionLocal() as db:
        return asyncio.run(COLLECTOR.poll_once(db, now))


def test_a_short_spike_counts_for_its_duration(client, house, source, fake_ha):
    kettle = client.post(f"/api/houses/{house['id']}/devices", json={"kind": "consumer", "subtype": "other", "name": "Kettle", "phase": "L1"}).json()
    assert client.post(f"/api/devices/{kettle['id']}/sensors", json={"source_id": source["id"], "metric": "power", "entity_id": "sensor.kettle"}).status_code == 201
    t0 = datetime(2026, 11, 2, 10, 0, tzinfo=BXL).timestamp()
    fake_ha.states["sensor.kettle"] = (0, "W")
    poll(t0)
    # Between two rounds the kettle ran 3 s at 2.1 kW: seen only through the pushed changes
    fake_ha.pushed["sensor.kettle"] = [(t0 + 12, 2.1, "kW"), (t0 + 15, 0, "kW")]
    poll(t0 + 20)
    poll(t0 + 60)
    with SessionLocal() as db:
        value = db.scalar(select(Sample.value).where(Sample.device_id == kettle["id"], Sample.ts == int(t0)))
    assert value == pytest.approx(2100 * 3 / 60)  # 105 W: what a snapshot every 10 s would have missed


class FakeServer:
    """Home Assistant's WebSocket API: auth, then subscribe_entities."""

    def __init__(self):
        self.sockets = []
        self.subscribed = []

    async def handle(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({"type": "auth_required"})
        auth = await ws.receive_json()
        if auth.get("access_token") != "token":
            await ws.send_json({"type": "auth_invalid"})
            return ws
        await ws.send_json({"type": "auth_ok"})
        sub = await ws.receive_json()
        self.subscribed.append(sub["entity_ids"])
        await ws.send_json({"id": sub["id"], "type": "result", "success": True, "result": None})
        states = {"sensor.solar": {"s": "1200", "a": {"unit_of_measurement": "W"}, "lc": 1.0}}
        await ws.send_json({"id": sub["id"], "type": "event", "event": {"a": {e: s for e, s in states.items() if e in sub["entity_ids"]}}})
        self.sockets.append(ws)
        async for _ in ws:
            pass
        return ws

    async def push(self, event):
        await self.sockets[-1].send_str(json.dumps({"id": 1, "type": "event", "event": event}))


async def until(condition, seconds=5.0):
    for _ in range(int(seconds / 0.02)):
        if condition():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("timed out")


def test_home_assistant_subscription(monkeypatch):
    monkeypatch.setattr("watt_lanes.connectors.homeassistant.RECONNECT_SECONDS", (0.05,))

    async def scenario():
        server = FakeServer()
        app = web.Application()
        app.router.add_get("/api/websocket", server.handle)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        ha = HomeAssistantConnector({"url": f"http://127.0.0.1:{port}", "token": "token"})
        try:
            ha.watch(["sensor.solar", "sensor.missing"])
            await until(lambda: ha._live_ready)
            assert server.subscribed == [["sensor.missing", "sensor.solar"]]
            first = await ha.read(["sensor.solar", "sensor.missing"])  # from memory: no HTTP request
            assert first["sensor.solar"].value == 1200 and first["sensor.solar"].unit == "W"
            assert [v for _t, v, _u in first["sensor.solar"].history] == [1200]
            assert first["sensor.missing"].value is None and first["sensor.missing"].error

            await server.push({"c": {"sensor.solar": {"+": {"s": "2.5", "a": {"unit_of_measurement": "kW"}, "lc": 2.0}}}})
            await server.push({"c": {"sensor.solar": {"+": {"s": "unavailable", "lc": 3.0}}}})
            await until(lambda: len(ha._history.get("sensor.solar", [])) == 2)
            second = (await ha.read(["sensor.solar"]))["sensor.solar"]
            assert second.value is None and [(v, u) for _t, v, u in second.history] == [(2.5, "kW"), (None, "kW")]
            assert (await ha.read(["sensor.solar"]))["sensor.solar"].history == []  # each change given once

            ha.watch(["sensor.solar", "sensor.missing"])  # the same sensors: the same subscription
            assert len(server.subscribed) == 1
            await server.sockets[-1].close()  # Home Assistant restarts: subscribed again
            await until(lambda: len(server.subscribed) == 2 and ha._live_ready)
            assert (await ha.read(["sensor.solar"]))["sensor.solar"].value == 1200
        finally:
            await ha.close()
            await runner.cleanup()
        assert ha._task is None and not ha._live_ready

    asyncio.run(scenario())
