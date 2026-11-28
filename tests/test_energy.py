"""Measurements: from the sensors' readings to minute samples, quarter rollups, the house's balance, energy and costs."""

import asyncio
import time
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from watt_lanes import energy, prices, timeseries
from watt_lanes.collector import COLLECTOR
from watt_lanes.connectors import StatPoint
from watt_lanes.database import SessionLocal
from watt_lanes.models import Device, Rollup, Sample
from watt_lanes.routes.sources import plan_energy_import

BXL = ZoneInfo("Europe/Brussels")


def poll(now):
    with SessionLocal() as db:
        return asyncio.run(COLLECTOR.poll_once(db, now))


def devices(client, house):
    return {d["kind"] if d["kind"] == "grid" else d["name"]: d for d in client.get(f"/api/houses/{house['id']}/devices").json()}


def add_sensor(client, device, source, metric, entity, invert=False):
    r = client.post(f"/api/devices/{device['id']}/sensors", json={"source_id": source["id"], "metric": metric, "entity_id": entity, "invert": invert})
    assert r.status_code == 201, r.text
    return r.json()


@pytest.fixture()
def wired(client, house, source, fake_ha):
    """A three-phase house: a P1 meter (import − export, per phase), solar panels on three phases, a boiler on L2, a battery."""
    pv = client.post(f"/api/houses/{house['id']}/devices", json={"kind": "production", "subtype": "pv", "name": "Solar", "phase": "3P", "nominal_power_w": 6000}).json()
    boiler = client.post(f"/api/houses/{house['id']}/devices", json={"kind": "consumer", "subtype": "boiler", "name": "Boiler", "phase": "L2"}).json()
    battery = client.post(f"/api/houses/{house['id']}/devices", json={"kind": "battery", "name": "Battery", "phase": "L1", "capacity_kwh": 10}).json()
    grid = devices(client, house)["grid"]
    add_sensor(client, grid, source, "power", "sensor.p1_import")
    add_sensor(client, grid, source, "power", "sensor.p1_export", invert=True)
    for p in ("l1", "l2", "l3"):
        add_sensor(client, grid, source, f"power_{p}", f"sensor.p1_power_{p}")
    add_sensor(client, pv, source, "power", "sensor.pv_power")
    add_sensor(client, boiler, source, "power", "sensor.boiler_power")
    add_sensor(client, battery, source, "power", "sensor.battery_power")
    add_sensor(client, battery, source, "soc", "sensor.battery_soc")
    return {"grid": grid, "pv": pv, "boiler": boiler, "battery": battery}


def set_states(fake_ha, imp, exp, l1, l2, l3, pv, boiler, battery, soc=50):
    fake_ha.states.update({
        "sensor.p1_import": (imp, "kW"), "sensor.p1_export": (exp, "kW"),
        "sensor.p1_power_l1": (l1, "W"), "sensor.p1_power_l2": (l2, "W"), "sensor.p1_power_l3": (l3, "W"),
        "sensor.pv_power": (pv, "W"), "sensor.boiler_power": (boiler, "W"), "sensor.battery_power": (battery, "W"), "sensor.battery_soc": (soc, "%"),
    })  # fmt: skip


# ── Pure functions ─────────────────────────────────────────────────────────────


def test_counter_increase_handles_resets():
    assert timeseries.counter_increase(10.0, [11.0, 12.0, 0.5, 1.0]) == pytest.approx(3.0)  # the daily meter restarted at midnight
    assert timeseries.counter_increase(None, [5.0, 5.0, 6.0]) == pytest.approx(1.0)


def test_phase_split_and_balance():
    phases = ("L1", "L2", "L3")
    assert energy.split_phases(3000, {}, "3P", phases) == (3000, {"L1": 1000, "L2": 1000, "L3": 1000})
    assert energy.split_phases(2000, {}, "L2", phases) == (2000, {"L2": 2000})
    assert energy.split_phases(2000, {}, "L2", ("L1",)) == (2000, {"L1": 2000})  # a single-phase house: everything on L1
    # Two phases measured on a three-phase device: the third gets the rest
    assert energy.split_phases(3000, {"L1": 1200, "L2": 1000, "L3": None}, "3P", phases) == (3000, {"L1": 1200, "L2": 1000, "L3": 800})
    grid = energy.DevicePower(1, "grid", "Grid", -1000, {"L1": -1500, "L2": 1000, "L3": -500})
    pv = energy.DevicePower(2, "production", "PV", 4000, {"L1": 4000 / 3, "L2": 4000 / 3, "L3": 4000 / 3})
    battery = energy.DevicePower(3, "battery", "Battery", 500, {"L1": 500})
    boiler = energy.DevicePower(4, "consumer", "Boiler", 2000, {"L2": 2000})
    b = energy.balance([grid, pv, battery, boiler], phases)
    assert (b.grid, b.production, b.battery, b.load, b.other) == (-1000, 4000, 500, 2500, 500)
    assert b.self_consumption == 3000
    assert b.phases["L2"]["load"] == pytest.approx(1000 + 4000 / 3) and b.phases["L2"]["consumers"] == 2000


def test_unit_conversion():
    assert energy.convert(1.5, "kW", "power") == 1500 and energy.convert(1500, "Wh", "energy_in") == 1.5
    assert energy.convert(230, "V", "voltage_l1") == 230 and energy.convert(5, "kWh", "power") is None
    assert energy.convert(42, None, "soc") == 42


def test_energy_charts_prices_are_parsed():
    body = {"unix_seconds": [1795734000, 1795734900, 1795735800], "price": [235.43, None, 236.85], "unit": "EUR / MWh"}
    assert prices.parse(body) == [(1795734000, 900, 235.43), (1795735800, 900, 236.85)]


# ── The collector ──────────────────────────────────────────────────────────────


def test_collector_averages_minutes_and_rolls_quarters(client, house, wired, fake_ha):
    t0 = datetime(2026, 11, 2, 10, 0, tzinfo=BXL).timestamp()  # a Monday morning
    set_states(fake_ha, 1.2, 0, 600, 300, 300, 0, 0, 0)
    assert poll(t0) == 0
    set_states(fake_ha, 0, 0.6, -400, -100, -100, 2400, 1800, 0)
    assert poll(t0 + 30) == 0
    set_states(fake_ha, 0.3, 0, 100, 100, 100, 1200, 1500, -500)
    assert poll(t0 + 60) > 0  # the first minute is over: written

    grid, pv, battery = wired["grid"]["id"], wired["pv"]["id"], wired["battery"]["id"]
    with SessionLocal() as db:
        s = {(x.device_id, x.metric): x.value for x in db.scalars(select(Sample).where(Sample.ts == int(t0)))}
        assert s[(grid, "power")] == pytest.approx(300)  # (1200 − 600) / 2: import minus the inverted export, averaged
        assert s[(grid, "power_l1")] == pytest.approx(100) and s[(pv, "power")] == pytest.approx(1200)
        assert s[(battery, "soc")] == 50  # a level: the last reading
        q = db.get(Rollup, (grid, "power", int(t0)))
        assert q.n == 1 and q.pos_wh == pytest.approx(300 * 0.25) and q.neg_wh == 0

    # The same quarter, then the next ones
    for minute in range(2, 20):
        set_states(fake_ha, 0, 1.0, -400, -300, -300, 3000, 2000, 0)
        poll(t0 + minute * 60)
    with SessionLocal() as db:
        first, second = db.get(Rollup, (grid, "power", int(t0))), db.get(Rollup, (grid, "power", int(t0) + 900))
        assert first.n == 15 and second.n >= 3
        # minute 0: 300 W (mixed), minute 1: 300 W import, then 13 minutes of −1000 W
        assert first.pos_wh == pytest.approx((300 + 300) / 15 * 0.25) and first.neg_wh == pytest.approx(13 * 1000 / 15 * 0.25)

    # Power per minute for the day, and the energy of the day per hour
    day = client.get(f"/api/houses/{house['id']}/power?start=2026-11-02T00:00&end=2026-11-03T00:00").json()
    assert day["step"] == "1m" and len(day["ts"]) == 1440 and day["phases"] == ["L1", "L2", "L3"]
    i = day["ts"].index("2026-11-02T10:05:00+01:00")
    assert day["series"]["grid"][i] == pytest.approx(-1000) and day["series"]["production"][i] == pytest.approx(3000)
    assert day["series"]["load"][i] == pytest.approx(2000) and day["series"]["other"][i] == pytest.approx(0)
    assert day["series"]["grid_l1"][i] == pytest.approx(-400) and day["limit_w"] == pytest.approx(40 * 230)
    e = client.get(f"/api/houses/{house['id']}/energy?start=2026-11-02T00:00&end=2026-11-03T00:00&step=1h").json()
    h10 = e["ts"].index("2026-11-02T10:00:00+01:00")
    assert e["flows"]["export"][h10] == pytest.approx(first.neg_wh + second.neg_wh, rel=1e-6)
    assert e["flows"]["production"][h10] > 0 and e["totals"]["production"] == pytest.approx(sum(v or 0 for v in e["flows"]["production"]))
    assert set(e["grid_phases"]) == {"L1", "L2", "L3"} and sum(e["grid_phases"]["L1"]["export"]) > 0


def test_live_view_and_sensor_errors(client, house, wired, fake_ha):
    set_states(fake_ha, 0, 1.5, -900, 100, -700, 4000, 2000, 500, soc=80)
    fake_ha.states["sensor.boiler_power"] = (2.0, "kWh")  # not a power
    poll(time.time())
    live = client.get(f"/api/houses/{house['id']}/live").json()
    b = live["balance"]
    assert b["grid"] == pytest.approx(-1500) and b["production"] == 4000 and b["battery"] == 500
    assert b["load"] == pytest.approx(2000) and b["consumers"] == 0  # the boiler's reading was refused
    l1 = next(p for p in live["phases"] if p["phase"] == "L1")
    assert l1["grid"] == -900 and l1["limit_a"] == 40
    batt = next(d for d in live["devices"] if d["kind"] == "battery")
    assert batt["soc"] == 80 and batt["phases"] == {"L1": 500}
    boiler = next(d for d in client.get(f"/api/houses/{house['id']}/devices").json() if d["name"] == "Boiler")
    assert "not a unit of power" in boiler["sensors"][0]["last_error"]
    # A source that can't be reached: its error is kept, the samples of the minute are skipped
    fake_ha.fail = "Cannot reach Home Assistant"
    poll(time.time() + 61)
    assert client.get("/api/sources").json()[0]["last_error"] == "Cannot reach Home Assistant"


def test_counters_take_precedence_and_survive_resets(client, house, source, fake_ha):
    grid = devices(client, house)["grid"]
    add_sensor(client, grid, source, "energy_in", "sensor.import_day")
    add_sensor(client, grid, source, "energy_in", "sensor.import_night")  # two tariff counters add up
    add_sensor(client, grid, source, "power", "sensor.p1_power")
    t0 = datetime(2026, 11, 2, 23, 45, tzinfo=BXL).timestamp()
    readings = [(10.0, 5.0), (10.1, 5.0), (10.2, 5.0), (0.05, 0.0), (0.1, 0.0)]  # midnight: both daily counters restart
    for i, (day, night) in enumerate(readings):
        fake_ha.states.update({"sensor.import_day": (day, "kWh"), "sensor.import_night": (night * 1000, "Wh"), "sensor.p1_power": (99999, "W")})
        poll(t0 + i * 600)  # one reading every 10 minutes
    poll(t0 + len(readings) * 600)  # the minute of the last reading ends
    with SessionLocal() as db:
        rows = {r.ts: r for r in db.scalars(select(Rollup).where(Rollup.device_id == grid["id"], Rollup.metric == "energy_in"))}
    assert sum(r.pos_wh for r in rows.values()) == pytest.approx(200 + 50 + 50)  # 0.1 + 0.1 kWh, then the restarts (0.05 + 0.05)
    e = client.get(f"/api/houses/{house['id']}/energy?start=2026-11-02T23:00&end=2026-11-03T02:00&step=1h").json()
    assert sum(v or 0 for v in e["flows"]["import"]) == pytest.approx(300)  # from the counters, not from the (absurd) power


# ── Costs ──────────────────────────────────────────────────────────────────────


def _put_quarters(device_id, start, wh_in, wh_out=0.0, metric="energy_in"):
    with SessionLocal() as db:
        for i, wh in enumerate(wh_in):
            db.merge(Rollup(device_id=device_id, metric=metric, ts=int(start.timestamp()) + i * 900, avg=0, pos_wh=wh, neg_wh=0, n=15))
        if wh_out:
            for i in range(len(wh_in)):
                db.merge(Rollup(device_id=device_id, metric="energy_out", ts=int(start.timestamp()) + i * 900, avg=0, pos_wh=wh_out, neg_wh=0, n=15))
        db.commit()


def test_costs_of_fixed_time_of_use_and_dynamic_tariffs(client, house):
    grid = devices(client, house)["grid"]
    # 1 kWh imported per quarter from 06:00 to 08:00 (8 quarters), 0.5 kWh exported per quarter
    _put_quarters(grid["id"], datetime(2026, 11, 2, 6, 0, tzinfo=BXL), [1000.0] * 8, wh_out=500.0)
    url = f"/api/houses/{house['id']}/energy?start=2026-11-02T00:00&end=2026-11-03T00:00&step=1h"
    assert client.get(url).json()["totals"]["cost_unknown"] is True  # no tariff yet

    fixed = client.post(
        f"/api/houses/{house['id']}/tariffs", json={"name": "Fixed", "valid_from": "2026-01-01", "valid_to": "2026-10-31", "import_price": 0.30, "export_price": 0.05}
    )
    assert fixed.status_code == 201, fixed.text
    tou = {"name": "Day / night", "kind": "tou", "valid_from": "2026-11-01", "import_price": 0.20, "export_price": 0.04,
           "fixed_per_month": 30.0, "capacity_price": 48.0, "capacity_min_kw": 2.5,
           "periods": [{"name": "Day", "days": [0, 1, 2, 3, 4], "start": "07:00", "end": "22:00", "import": 0.36, "export": 0.04}]}  # fmt: skip
    r = client.post(f"/api/houses/{house['id']}/tariffs", json=tou)
    assert r.status_code == 201 and r.json()["periods"][0]["import"] == 0.36, r.text
    e = client.get(url).json()
    t = e["totals"]
    assert t["cost_unknown"] is False and t["import"] == pytest.approx(8000) and t["export"] == pytest.approx(4000)
    assert t["cost_import"] == pytest.approx(4 * 0.20 + 4 * 0.36)  # 06:00–07:00 at night, 07:00–08:00 by day
    assert t["cost_export"] == pytest.approx(8 * 0.5 * 0.04)
    month = e["months"]["2026-11"]
    assert month["peak_kw"] == pytest.approx(4.0) and month["share"] == pytest.approx(1 / 30, rel=1e-3)
    assert month["fixed"] == pytest.approx(30 / 30, abs=0.01) and month["capacity"] == pytest.approx(48 / 12 * 4 / 30, abs=0.01)
    assert e["costs"]["import"][e["ts"].index("2026-11-02T07:00:00+01:00")] == pytest.approx(4 * 0.36)

    # Dynamic: the market price × factor + adder; a quarter without a price leaves the cost incomplete
    dyn = client.post(
        f"/api/houses/{house['id']}/tariffs",
        json={"name": "Dynamic", "kind": "dynamic", "valid_from": "2026-11-02", "import_price": 0.12, "import_factor": 1.1, "export_price": -0.01, "export_factor": 1.0},
    )
    assert dyn.status_code == 201
    with SessionLocal() as db:
        seven = int(datetime(2026, 11, 2, 7, 0, tzinfo=BXL).timestamp())
        rows = [(int(datetime(2026, 11, 2, 6, 0, tzinfo=BXL).timestamp()), 3600, 100.0)] + [(seven + k * 900, 900, 200.0) for k in range(3)]
        prices.store(db, "BE", rows)
        db.commit()
    t = client.get(url).json()["totals"]
    assert t["cost_unknown"] is True  # 07:45 has no price
    assert t["cost_import"] == pytest.approx(4 * (0.1 * 1.1 + 0.12) + 3 * (0.2 * 1.1 + 0.12), abs=0.006)  # totals are in cents
    assert t["cost_export"] == pytest.approx(4 * 0.5 * (0.1 - 0.01) + 3 * 0.5 * (0.2 - 0.01), abs=0.006)
    assert client.get("/api/prices?zone=BE&start=2026-11-02&end=2026-11-02").json()["points"][0]["price"] == 100.0
    assert next(z for z in client.get("/api/prices/zones").json() if z["zone"] == "BE")["used"] is True

    bad = client.post(f"/api/houses/{house['id']}/tariffs", json={"name": "x", "valid_from": "2026-01-02", "valid_to": "2026-01-01", "import_price": 0.1})
    assert bad.status_code == 422


def test_month_and_year_buckets_follow_the_house_calendar(client, house):
    grid = devices(client, house)["grid"]
    # The last quarter of March 29 (summer time starts that night) and the first of March 30
    _put_quarters(grid["id"], datetime(2026, 3, 29, 23, 45, tzinfo=BXL), [100.0, 200.0])
    month = client.get(f"/api/houses/{house['id']}/energy?start=2026-03-01T00:00&end=2026-04-01T00:00&step=1d").json()
    assert len(month["ts"]) == 31
    assert month["flows"]["import"][28] == pytest.approx(100) and month["flows"]["import"][29] == pytest.approx(200)
    year = client.get(f"/api/houses/{house['id']}/energy?start=2026-01-01T00:00&end=2027-01-01T00:00&step=1M").json()
    assert len(year["ts"]) == 12 and year["flows"]["import"][2] == pytest.approx(300)


# ── Setting up a house from Home Assistant ─────────────────────────────────────

WAVRE_PREFS = {
    "energy_sources": [
        {"type": "grid", "stat_energy_from": "sensor.g16_grid_import_energy_daily", "stat_energy_to": "sensor.g16_grid_export_energy_daily"},
        {"type": "solar", "stat_energy_from": "sensor.g16_pv_5050_energy_daily"},
        {"type": "battery", "stat_energy_from": "sensor.batt_out", "stat_energy_to": "sensor.batt_in", "stat_rate": "sensor.batt_power"},
    ],
    "device_consumption": [
        {"name": "Chauffe-eau", "stat_consumption": "sensor.g16_load_boiler_energy_daily"},
        {"name": "Four", "stat_consumption": "sensor.g16_load_oven_energy_daily"},
    ],
}


def test_energy_dashboard_plan():
    powers = {"sensor.g16_grid_import_power": "W", "sensor.g16_grid_export_power": "W", "sensor.g16_load_boiler_power": "W", "sensor.g16_pv_5050_power": "kW"}
    plan = plan_energy_import(WAVRE_PREFS, powers)
    grid = plan[0]
    assert grid["kind"] == "grid" and set(grid["sensors"]) == {
        ("energy_in", "sensor.g16_grid_import_energy_daily", False), ("energy_out", "sensor.g16_grid_export_energy_daily", False),
        ("power", "sensor.g16_grid_import_power", False), ("power", "sensor.g16_grid_export_power", True),
    }  # fmt: skip
    by_name = {p["name"]: p for p in plan[1:]}
    assert by_name["Chauffe-eau"]["sensors"] == [("energy_in", "sensor.g16_load_boiler_energy_daily", False), ("power", "sensor.g16_load_boiler_power", False)]
    assert by_name["Four"]["sensors"] == [("energy_in", "sensor.g16_load_oven_energy_daily", False)]  # no power twin
    battery = next(p for p in plan if p["kind"] == "battery")
    assert ("energy_in", "sensor.batt_in", False) in battery["sensors"] and ("power", "sensor.batt_power", False) in battery["sensors"]


def test_import_from_the_energy_dashboard(client, house, source, fake_ha):
    fake_ha.prefs = WAVRE_PREFS
    fake_ha.states.update({"sensor.g16_grid_import_power": (500, "W"), "sensor.g16_load_boiler_power": (0, "W"), "sensor.g16_load_boiler_energy_daily": (1.2, "kWh")})
    r = client.post(f"/api/houses/{house['id']}/import-energy", json={"source_id": source["id"]})
    assert r.status_code == 200 and r.json() == {"devices": 4, "sensors": 10}, r.text  # the power twins Home Assistant has: grid import, boiler
    kinds = sorted(d["kind"] for d in client.get(f"/api/houses/{house['id']}/devices").json())
    assert kinds == ["battery", "consumer", "consumer", "grid", "production"]
    assert client.post(f"/api/houses/{house['id']}/import-energy", json={"source_id": source["id"]}).json() == {"devices": 0, "sensors": 0}  # nothing twice
    entities = client.get(f"/api/sources/{source['id']}/entities").json()
    assert {e["entity_id"] for e in entities} == {"sensor.g16_grid_import_power", "sensor.g16_load_boiler_power", "sensor.g16_load_boiler_energy_daily"}


def test_backfill_from_the_statistics(client, house, source, fake_ha):
    grid = devices(client, house)["grid"]
    add_sensor(client, grid, source, "power", "sensor.p1_power")
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    start = now - timedelta(minutes=now.minute % 15) - timedelta(hours=2)
    fake_ha.stats[("sensor.p1_power", "5minute")] = [StatPoint(start + timedelta(minutes=5 * k), 300, mean=1200.0, min=0.0, max=3000.0) for k in range(6)]
    old = start - timedelta(days=20)
    fake_ha.stats[("sensor.p1_power", "hour")] = [StatPoint(old, 3600, mean=-800.0, min=-900.0, max=-700.0)]
    with SessionLocal() as db:  # a quarter already measured is kept
        db.add(Rollup(device_id=grid["id"], metric="power", ts=int(start.timestamp()), avg=10.0, pos_wh=2.5, neg_wh=0.0, n=15))
        db.commit()
    r = client.post(f"/api/houses/{house['id']}/backfill", json={"days": 30})
    assert r.status_code == 200 and r.json()["errors"] == [], r.text
    with SessionLocal() as db:
        kept = db.get(Rollup, (grid["id"], "power", int(start.timestamp())))
        filled = db.get(Rollup, (grid["id"], "power", int(start.timestamp()) + 900))
        hourly = [db.get(Rollup, (grid["id"], "power", int(old.timestamp()) + k * 900)) for k in range(4)]
    assert kept.avg == 10.0 and filled.avg == 1200.0 and filled.pos_wh == pytest.approx(300.0)
    assert all(q is not None and q.avg == -800.0 and q.neg_wh == pytest.approx(200.0) for q in hourly)  # the hour shared by its quarters


# ── Devices and sensors ────────────────────────────────────────────────────────


def test_device_and_sensor_rules(client, house, source, fake_ha):
    grid = devices(client, house)["grid"]
    url = f"/api/houses/{house['id']}/devices"
    assert client.post(url, json={"kind": "grid", "name": "Second meter"}).status_code == 409
    assert client.delete(f"/api/devices/{grid['id']}").status_code == 409
    assert client.post(url, json={"kind": "consumer", "subtype": "pv", "name": "Odd"}).status_code == 422  # not a subtype of consumers
    car = client.post(url, json={"kind": "ev", "name": "Ioniq 5", "capacity_kwh": 74}).json()
    assert client.post(f"/api/devices/{car['id']}/sensors", json={"source_id": source["id"], "metric": "energy_out", "entity_id": "sensor.x"}).status_code == 422
    assert client.post(f"/api/devices/{car['id']}/sensors", json={"source_id": source["id"], "metric": "soc", "entity_id": "sensor.ioniq_soc"}).status_code == 201
    assert client.post(f"/api/devices/{car['id']}/sensors", json={"source_id": source["id"], "metric": "soc", "entity_id": "sensor.ioniq_soc"}).status_code == 409
    mono = client.post("/api/houses", json={"name": "Flat", "grid_type": "mono"}).json()
    assert client.post(f"/api/houses/{mono['id']}/devices", json={"kind": "consumer", "name": "Oven", "phase": "L2"}).status_code == 422
    assert client.post("/api/houses", json={"name": "Nowhere", "timezone": "Mars/Olympus"}).status_code == 422
    assert client.get(f"/api/houses/{house['id']}/energy?start=2026-01-01T00:00&end=2027-01-01T00:00&step=15m").status_code == 422  # too many points
    # Deleting a house takes its devices and measurements with it
    poll(time.time())
    assert client.delete(f"/api/houses/{house['id']}").status_code == 204
    with SessionLocal() as db:
        assert db.scalar(select(Device.id).where(Device.house_id == house["id"])) is None
