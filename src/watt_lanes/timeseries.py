"""Measurements over time: minute samples, 15-minute rollups, and what the pages ask of them.

- Samples: one value per device, metric and minute (energy.METRICS: power averaged, counters and levels last).
- Rollups: per quarter of an hour, from the samples (recomputed while the quarter is recent) or imported from
  the source's statistics (backfill). pos_wh / neg_wh are the energy of the positive / negative power, or the
  increase of a counter (a counter going down restarted from 0: daily utility meters do that at midnight).
- Energy of a device in a quarter: its counters when it has them for that quarter, else its power.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import delete, select, text
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from . import energy
from .connectors.base import StatPoint
from .models import Device, House, Rollup, Sample

QUARTER = 900
MINUTE = 60


def quarter_of(ts: int) -> int:
    return ts - ts % QUARTER


def minute_of(ts: float) -> int:
    return int(ts) - int(ts) % MINUTE


# ── Writing ────────────────────────────────────────────────────────────────────


def write_samples(db: Session, rows: Iterable[tuple[int, str, int, float]]) -> int:
    """(device_id, metric, minute ts, value) → samples (a minute written again replaces the old value)."""
    values = [{"device_id": d, "metric": m, "ts": t, "value": v} for d, m, t, v in rows]
    if not values:
        return 0
    stmt = insert(Sample).values(values)
    db.execute(stmt.on_conflict_do_update(index_elements=["device_id", "metric", "ts"], set_={"value": stmt.excluded.value}))
    return len(values)


def counter_increase(previous: float | None, values: Iterable[float]) -> float:
    """How much a counter went up over consecutive readings; a drop is a reset (it restarted from 0)."""
    total = 0.0
    prev = previous
    for v in values:
        if prev is not None:
            total += v - prev if v >= prev else v
        prev = v
    return total


def _rollup_row(device_id: int, metric: str, q: int, values: list[float], previous: float | None) -> dict:
    kind = energy.METRICS[metric][2]
    row = {"device_id": device_id, "metric": metric, "ts": q, "avg": sum(values) / len(values), "min": min(values), "max": max(values), "last": values[-1], "n": len(values)}
    pos = neg = 0.0
    if kind == "counter":
        pos = counter_increase(previous, values) * 1000.0  # kWh → Wh
    elif metric in energy.POWER_METRICS:
        # The mean of the measured minutes over the whole quarter (a missing minute is like the others)
        pos = sum(max(v, 0.0) for v in values) / len(values) * QUARTER / 3600
        neg = sum(max(-v, 0.0) for v in values) / len(values) * QUARTER / 3600
    return row | {"pos_wh": pos, "neg_wh": neg}


def compute_rollups(db: Session, since: int, until: int, device_ids: Iterable[int] | None = None) -> int:
    """Recompute the quarters from `since` to `until` (Unix times) from the samples."""
    start, end = quarter_of(since), quarter_of(until) + QUARTER
    query = select(Sample).where(Sample.ts >= start - QUARTER, Sample.ts < end).order_by(Sample.device_id, Sample.metric, Sample.ts)
    if device_ids is not None:
        query = query.where(Sample.device_id.in_(list(device_ids)))
    series: dict[tuple[int, str], list[tuple[int, float]]] = defaultdict(list)
    for s in db.scalars(query):
        series[(s.device_id, s.metric)].append((s.ts, s.value))
    rows = []
    for (device_id, metric), points in series.items():
        by_quarter: dict[int, list[float]] = defaultdict(list)
        previous: dict[int, float | None] = {}
        last_before: float | None = None
        for ts, v in points:
            q = quarter_of(ts)
            if q < start:
                last_before = v
                continue
            if q not in by_quarter:
                previous[q] = last_before
            by_quarter[q].append(v)
            last_before = v
        rows += [_rollup_row(device_id, metric, q, vs, previous[q]) for q, vs in by_quarter.items()]
    if rows:
        stmt = insert(Rollup).values(rows)
        cols = ("avg", "min", "max", "last", "pos_wh", "neg_wh", "n")
        db.execute(stmt.on_conflict_do_update(index_elements=["device_id", "metric", "ts"], set_={c: getattr(stmt.excluded, c) for c in cols}))
    return len(rows)


def purge_samples(db: Session, keep_days: int, now: datetime | None = None) -> int:
    if keep_days <= 0:
        return 0
    limit = int(((now or datetime.now(UTC)) - timedelta(days=keep_days)).timestamp())
    return db.execute(delete(Sample).where(Sample.ts < limit)).rowcount or 0


def import_statistics(db: Session, device_id: int, metric: str, parts: list[tuple[list[StatPoint], bool]]) -> int:
    """Rollups from a source's statistics, for the quarters that have none yet (measured ones are kept).
    parts: the statistics of each sensor of the metric, and whether it is inverted; they add up per period."""
    kind = energy.METRICS[metric][2]
    periods: dict[tuple[int, int], list[StatPoint | None]] = defaultdict(lambda: [None] * len(parts))
    for i, (points, _invert) in enumerate(parts):
        for p in points:
            periods[(int(p.start.timestamp()), p.seconds)][i] = p
    by_quarter: dict[int, dict] = {}
    for (start, seconds), points in sorted(periods.items()):
        if any(p is None for p in points):  # a sensor of the sum is missing for this period
            continue
        sign = [(-1.0 if invert else 1.0) for _points, invert in parts]
        if kind == "counter":
            change = sum(s * (p.change or 0.0) for s, p in zip(sign, points, strict=True))  # type: ignore[union-attr]
            mean = lo = hi = None
        else:
            if any(p.mean is None for p in points):  # type: ignore[union-attr]
                continue
            mean = sum(s * p.mean for s, p in zip(sign, points, strict=True))  # type: ignore[union-attr,operator]
            lo = sum(s * (p.min if s > 0 else p.max) for s, p in zip(sign, points, strict=True) if p.min is not None and p.max is not None)  # type: ignore[union-attr,operator]
            hi = sum(s * (p.max if s > 0 else p.min) for s, p in zip(sign, points, strict=True) if p.min is not None and p.max is not None)  # type: ignore[union-attr,operator]
            change = None
        quarters = [start + k * QUARTER for k in range(max(1, seconds // QUARTER))] if seconds >= QUARTER else [quarter_of(start)]
        share = QUARTER / seconds if seconds >= QUARTER else 1.0
        for q in quarters:
            acc = by_quarter.setdefault(q, {"means": [], "min": None, "max": None, "pos": 0.0, "neg": 0.0, "minutes": 0})
            acc["minutes"] += min(seconds, QUARTER) // 60
            if kind == "counter":
                acc["pos"] += max(change, 0.0) * 1000.0 * share  # type: ignore[arg-type]
            else:
                acc["means"].append(mean)
                acc["min"] = lo if acc["min"] is None or (lo is not None and lo < acc["min"]) else acc["min"]
                acc["max"] = hi if acc["max"] is None or (hi is not None and hi > acc["max"]) else acc["max"]
    rows = []
    for q, acc in by_quarter.items():
        avg = sum(acc["means"]) / len(acc["means"]) if acc["means"] else None
        pos, neg = acc["pos"], acc["neg"]
        if metric in energy.POWER_METRICS and avg is not None:
            pos, neg = max(avg, 0.0) * QUARTER / 3600, max(-avg, 0.0) * QUARTER / 3600
        rows.append({"device_id": device_id, "metric": metric, "ts": q, "avg": avg, "min": acc["min"], "max": acc["max"], "last": None, "pos_wh": pos, "neg_wh": neg, "n": 15})
    for i in range(0, len(rows), 500):
        db.execute(insert(Rollup).values(rows[i : i + 500]).on_conflict_do_nothing(index_elements=["device_id", "metric", "ts"]))
    return len(rows)


# ── Reading ────────────────────────────────────────────────────────────────────

STEPS = {"1m": 60, "15m": QUARTER, "1h": 3600, "1d": 86400, "1M": 0}  # 1d and 1M follow the house's calendar


def bucket_starts(start: datetime, end: datetime, step: str, tz: ZoneInfo) -> list[int]:
    """The start (Unix time) of each bucket between two times; days and months are those of the house."""
    if step in ("1m", "15m", "1h"):
        size = STEPS[step]
        first = int(start.timestamp()) - int(start.timestamp()) % size
        return list(range(first, int(end.timestamp()), size))
    local = start.astimezone(tz)
    day = date(local.year, local.month, 1 if step == "1M" else local.day)
    out = []
    while True:
        t = int(datetime(day.year, day.month, day.day, tzinfo=tz).timestamp())
        if t >= end.timestamp():
            break
        out.append(t)
        day = (day + timedelta(days=1)) if step == "1d" else date(day.year + day.month // 12, day.month % 12 + 1, 1)
    return out


@dataclass
class DeviceEnergy:
    """Per bucket: energy in / out (Wh) and mean power (W) of a device, mean power per phase, levels."""

    energy_in: list[float]
    energy_out: list[float]
    power: list[float | None]
    phases: dict[str, list[float | None]] = field(default_factory=dict)
    values: dict[str, list[float | None]] = field(default_factory=dict)  # voltage, current, soc: their mean


def _aggregate(db: Session, ids: list[int], starts: list[int], end: int, raw: bool) -> list[tuple]:
    """(device_id, metric, bucket, sum of values, number of values, sum pos_wh, sum neg_wh), computed by SQLite."""
    table, value = ("samples", "value") if raw else ("rollups", "avg")
    energy_cols = "0, 0" if raw else "SUM(pos_wh), SUM(neg_wh)"
    id_list = ",".join(str(int(i)) for i in ids)
    sizes = {starts[i + 1] - starts[i] for i in range(len(starts) - 1)}
    where = f"device_id IN ({id_list}) AND ts >= :a AND ts < :z"
    if len(sizes) <= 1:  # equal buckets: the bucket is arithmetic
        size = sizes.pop() if sizes else max(end - starts[0], 1)
        bucket = f"(ts - {starts[0]}) / {size}"
        sql = f"SELECT device_id, metric, {bucket} AS b, SUM({value}), COUNT({value}), {energy_cols} FROM {table} WHERE {where} GROUP BY device_id, metric, b"
    else:  # days and months of the house's calendar: a small table of bounds
        bounds = ",".join(f"({i}, {a}, {z})" for i, (a, z) in enumerate(zip(starts, [*starts[1:], end], strict=True)))
        sql = (
            f"WITH bk(i, s, e) AS (VALUES {bounds}) SELECT device_id, metric, bk.i, SUM({value}), COUNT({value}), {energy_cols} "
            f"FROM {table} JOIN bk ON ts >= bk.s AND ts < bk.e WHERE {where} GROUP BY device_id, metric, bk.i"
        )
    return list(db.execute(text(sql), {"a": starts[0], "z": end}))


def device_series(db: Session, devices: list[Device], starts: list[int], end: int, raw: bool = False) -> dict[int, DeviceEnergy]:
    """Each device's energy and power per bucket. raw: from the minute samples (short periods), else from rollups."""
    out: dict[int, DeviceEnergy] = {}
    if not starts or not devices:
        return out
    nb = len(starts)
    sums: dict[tuple[int, str], dict[str, list[float]]] = {}
    for device_id, metric, b, total, count, pos, neg in _aggregate(db, [d.id for d in devices], starts, end, raw):
        b = int(b)
        if b < 0 or b >= nb:
            continue
        acc = sums.setdefault((device_id, metric), {"sum": [0.0] * nb, "n": [0.0] * nb, "pos": [0.0] * nb, "neg": [0.0] * nb})
        acc["sum"][b] += total or 0.0
        acc["n"][b] += count or 0
        acc["pos"][b] += pos or 0.0
        acc["neg"][b] += neg or 0.0
    seconds = [(starts[i + 1] if i + 1 < nb else end) - starts[i] for i in range(nb)]

    def mean(device_id: int, metric: str) -> list[float | None]:
        acc = sums.get((device_id, metric))
        if acc is None:
            return [None] * nb
        return [acc["sum"][i] / acc["n"][i] if acc["n"][i] else None for i in range(nb)]

    for d in devices:
        e = DeviceEnergy([0.0] * nb, [0.0] * nb, mean(d.id, "power"))
        power_acc, in_acc, out_acc = sums.get((d.id, "power")), sums.get((d.id, "energy_in")), sums.get((d.id, "energy_out"))
        if raw:
            for i, p in enumerate(e.power):
                if p is not None:
                    e.energy_in[i] = max(p, 0.0) * seconds[i] / 3600
                    e.energy_out[i] = max(-p, 0.0) * seconds[i] / 3600
        else:
            # Counters in the buckets where they were read, else the power
            for i in range(nb):
                has_counter = (in_acc and in_acc["n"][i]) or (out_acc and out_acc["n"][i])
                if has_counter:
                    e.energy_in[i] = in_acc["pos"][i] if in_acc else 0.0
                    e.energy_out[i] = out_acc["pos"][i] if out_acc else 0.0
                elif power_acc is not None:
                    e.energy_in[i] = power_acc["pos"][i]
                    e.energy_out[i] = power_acc["neg"][i]
                if e.power[i] is None and has_counter and seconds[i]:
                    e.power[i] = (e.energy_in[i] - e.energy_out[i]) * 3600 / seconds[i]
        for p in energy.PHASES:
            series = mean(d.id, f"power_{p.lower()}")
            if any(v is not None for v in series):
                e.phases[p] = series
        for metric in ("voltage_l1", "voltage_l2", "voltage_l3", "current_l1", "current_l2", "current_l3", "soc"):
            series = mean(d.id, metric)
            if any(v is not None for v in series):
                e.values[metric] = series
        out[d.id] = e
    return out


FLOW_KEYS = ("import", "export", "production", "battery_in", "battery_out", "chargers_in", "chargers_out", "consumers", "load", "other", "self_consumption")


def house_flows(house: House, devices: list[Device], data: dict[int, DeviceEnergy], nb: int) -> dict[str, list[float | None]]:
    """The energy flows of the house per bucket (Wh)."""
    flows: dict[str, list[float | None]] = {k: [0.0] * nb for k in FLOW_KEYS}
    has_grid = [False] * nb
    for d in devices:
        e = data.get(d.id)
        if e is None or d.kind == "ev":
            continue
        for i in range(nb):
            a, b = e.energy_in[i], e.energy_out[i]
            if d.kind == "grid":
                flows["import"][i] += a  # type: ignore[operator]
                flows["export"][i] += b  # type: ignore[operator]
                has_grid[i] = has_grid[i] or bool(a or b) or e.power[i] is not None
            elif d.kind == "production":
                flows["production"][i] += a - b  # type: ignore[operator]
            elif d.kind == "battery":
                flows["battery_in"][i] += a  # type: ignore[operator]
                flows["battery_out"][i] += b  # type: ignore[operator]
            elif d.kind == "ev_charger":
                flows["chargers_in"][i] += a  # type: ignore[operator]
                flows["chargers_out"][i] += b  # type: ignore[operator]
            elif d.kind == "consumer":
                flows["consumers"][i] += a  # type: ignore[operator]
    for i in range(nb):
        if not has_grid[i]:
            flows["load"][i] = flows["other"][i] = flows["self_consumption"][i] = None
            continue
        load = flows["import"][i] - flows["export"][i] + flows["production"][i] - flows["battery_in"][i] + flows["battery_out"][i]  # type: ignore[operator]
        flows["load"][i] = max(load, 0.0)
        flows["other"][i] = load - (flows["chargers_in"][i] - flows["chargers_out"][i]) - flows["consumers"][i]  # type: ignore[operator]
        flows["self_consumption"][i] = max(flows["production"][i] - flows["export"][i], 0.0)  # type: ignore[operator]
    return flows


def house_power(house: House, devices: list[Device], data: dict[int, DeviceEnergy], nb: int) -> dict[str, list[float | None]]:
    """Mean power of the house's flows per bucket (W), in total and per phase (energy.balance of each bucket)."""
    phases = energy.phases_of(house.grid_type)
    keys = ("grid", "production", "battery", "chargers", "consumers", "load", "other")
    out: dict[str, list[float | None]] = {k: [None] * nb for k in keys}
    for p in phases:
        for k in ("grid", "load", "production"):
            out[f"{k}_{p.lower()}"] = [None] * nb
    for i in range(nb):
        powers = []
        for d in devices:
            e = data.get(d.id)
            if e is None:
                continue
            total, per = energy.split_phases(e.power[i], {p: s[i] for p, s in e.phases.items()}, d.phase, phases)
            powers.append(energy.DevicePower(d.id, d.kind, d.name, total, per))
        b = energy.balance(powers, phases)
        if b.grid is None and not any(p.power is not None for p in powers):
            continue
        out["grid"][i], out["load"][i], out["other"][i] = b.grid, b.load, b.other
        out["production"][i], out["battery"][i], out["chargers"][i], out["consumers"][i] = b.production, b.battery, b.chargers, b.consumers
        for p, v in b.phases.items():
            out[f"grid_{p.lower()}"][i] = v["grid"]
            out[f"load_{p.lower()}"][i] = v["load"]
            out[f"production_{p.lower()}"][i] = v["production"]
    return out


def latest_ts(db: Session, device_ids: list[int]) -> int | None:
    if not device_ids:
        return None
    return db.scalar(select(Sample.ts).where(Sample.device_id.in_(device_ids)).order_by(Sample.ts.desc()).limit(1))
