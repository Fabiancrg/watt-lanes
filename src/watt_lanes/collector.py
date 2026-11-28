"""The collector: reads the data sources every few seconds and turns the readings into minute samples.

Each round reads, per source, every sensor of the active devices; sources that push their changes (Home Assistant's
subscription) also give every change since the previous round. Each sensor's value, converted to the metric's unit
(inverted ones negated), holds until the next one: a minute's power, voltage or current is the time-weighted mean of
what each sensor showed during it, counters and levels keep their last value. A device's metric is the sum of its
sensors; a minute is written once it is over (when every sensor of the metric had a value in it), and the quarters
it belongs to are rolled up again. The last value of each sensor is kept on it (live view).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from . import energy, i18n, timeseries
from .config import CONFIG
from .connectors import ConnectorError, make_connector
from .i18n import msg
from .models import DataSource, Device, Sensor
from .secretbox import SecretError, decrypt_json

logger = logging.getLogger(__name__)
STALE_SECONDS = 300  # a sensor not read for this long is not shown live
HOLD_SECONDS = 900  # a reading counts until the next one, for at most this long


@dataclass
class _Minute:
    seconds: float = 0.0  # how long the sensor had a value in the minute
    integral: float = 0.0  # value × seconds
    last: float | None = None

    def value(self, metric: str) -> float | None:
        if energy.METRICS[metric][2] == "power":
            return self.integral / self.seconds if self.seconds > 0 else None
        return self.last


@dataclass
class _Track:
    """One sensor's readings: its value holds from one reading to the next, spread over the minutes it covers."""

    device_id: int
    metric: str
    invert: bool
    value: float | None = None
    since: float = 0.0  # held up to here
    seen: float = 0.0  # when the value was read
    minutes: dict[int, _Minute] = field(default_factory=dict)

    def hold(self, until: float) -> None:
        end = min(until, self.seen + HOLD_SECONDS)
        t = self.since
        if self.value is not None:
            while t < end:
                minute = timeseries.minute_of(t)
                stop = min(end, minute + 60)
                acc = self.minutes.setdefault(minute, _Minute())
                acc.seconds += stop - t
                acc.integral += self.value * (stop - t)
                acc.last = self.value
                t = stop
        self.since = max(self.since, until)

    def observe(self, t: float, value: float | None) -> None:
        """A reading at time t (in the metric's unit, not inverted; None: no value)."""
        t = max(t, self.since)
        self.hold(t)
        self.value = None if value is None else (-value if self.invert else value)
        self.seen = t
        if self.value is not None:
            self.minutes.setdefault(timeseries.minute_of(t), _Minute()).last = self.value

    def take(self, before: float) -> dict[int, _Minute]:
        """The minutes that start before `before`, removed from the track."""
        done = {m: acc for m, acc in self.minutes.items() if m < before}
        for m in done:
            del self.minutes[m]
        return done


class Collector:
    def __init__(self) -> None:
        self._tracks: dict[int, _Track] = {}  # sensor id → its readings
        self._connectors: dict[int, tuple[str, Any]] = {}  # source id → (fingerprint of its settings, connector)
        self._last_purge = 0.0

    async def _connector(self, source: DataSource) -> Any:
        fingerprint = hashlib.sha256(f"{source.kind}|{source.secret}".encode()).hexdigest()
        known = self._connectors.get(source.id)
        if known and known[0] == fingerprint:
            return known[1]
        if known:  # its settings changed
            with contextlib.suppress(Exception):
                await known[1].close()
        connector = make_connector(source.kind, decrypt_json(source.secret))
        self._connectors[source.id] = (fingerprint, connector)
        return connector

    async def _forget_sources(self, keep: set[int]) -> None:
        for source_id in [i for i in self._connectors if i not in keep]:
            _fp, connector = self._connectors.pop(source_id)
            with contextlib.suppress(Exception):
                await connector.close()

    async def close(self) -> None:
        await self._forget_sources(set())

    def _track(self, s: Sensor) -> _Track:
        track = self._tracks.get(s.id)
        if track is None or (track.device_id, track.metric, track.invert) != (s.device_id, s.metric, s.invert):
            track = self._tracks[s.id] = _Track(s.device_id, s.metric, s.invert)
        return track

    async def poll_once(self, db: Session, now: float | None = None) -> int:
        """Read every enabled source once; returns the number of samples written (minutes that ended)."""
        now = time.time() if now is None else now
        stamp = datetime.fromtimestamp(now, UTC)
        sources = db.scalars(select(DataSource).where(DataSource.enabled.is_(True))).all()
        sensors_by_source: dict[int, list[Sensor]] = defaultdict(list)
        query = select(Sensor).join(Device).where(Device.active.is_(True)).options(selectinload(Sensor.device))
        for s in db.scalars(query):
            sensors_by_source[s.source_id].append(s)
        polled = {source.id for source in sources if sensors_by_source.get(source.id)}
        await self._forget_sources(polled)  # disabled, deleted or without sensors: their subscriptions end
        for source in sources:
            sensors = sensors_by_source.get(source.id, [])
            if not sensors:
                continue
            entity_ids = [s.entity_id for s in sensors]
            try:
                connector = await self._connector(source)
                if hasattr(connector, "watch"):
                    connector.watch(entity_ids)
                readings = await connector.read(entity_ids)
                source.last_error = None
            except (ConnectorError, SecretError) as exc:
                source.last_error = i18n.store(str(exc))
                source.last_poll_at = stamp
                for s in sensors:
                    self._track(s).observe(now, None)  # nothing known from now on
                continue
            source.last_poll_at = stamp
            for s in sensors:
                track = self._track(s)
                r = readings.get(s.entity_id)
                for t, raw, unit in r.history if r is not None else []:
                    track.observe(min(t, now), None if raw is None else energy.convert(raw, unit, s.metric))
                value = None if r is None or r.value is None else energy.convert(r.value, r.unit, s.metric)
                track.observe(now, value)
                if r is not None:
                    s.unit = r.unit
                if value is None:
                    s.last_error = (
                        i18n.store(r.error)
                        if r is not None and r.error
                        else (
                            i18n.store(msg("{entity} is in {unit}: not a unit of {metric}", entity=s.entity_id, unit=r.unit, metric=s.metric))
                            if r is not None and r.value is not None
                            else None
                        )
                    )
                    continue
                s.last_value, s.last_at, s.last_error = value, stamp, None
        current = {s.id for source in sources for s in sensors_by_source.get(source.id, [])}
        written = self._write_minutes(db, current, now, timeseries.minute_of(now))
        db.commit()
        if now - self._last_purge > 3600:
            self._last_purge = now
            if timeseries.purge_samples(db, CONFIG.raw_retention_days, stamp):
                db.commit()
        return written

    def _write_minutes(self, db: Session, current: set[int], now: float, before: float) -> int:
        """Write the minutes that start before `before`: per device and metric, the sum of its sensors."""
        for sensor_id in [i for i in self._tracks if i not in current]:  # removed, or its device inactive
            del self._tracks[sensor_id]
        sensors_per_metric: dict[tuple[int, str], int] = defaultdict(int)
        sums: dict[tuple[int, str, int], float] = defaultdict(float)
        counted: dict[tuple[int, str, int], int] = defaultdict(int)
        for track in self._tracks.values():
            sensors_per_metric[(track.device_id, track.metric)] += 1
            track.hold(now)
            for minute, acc in track.take(before).items():
                value = acc.value(track.metric)
                if value is not None:
                    key = (track.device_id, track.metric, minute)
                    sums[key] += value
                    counted[key] += 1
        # A sensor of the sum without any value in the minute: the sum would be wrong
        done = [(d, m, t, v) for (d, m, t), v in sums.items() if counted[(d, m, t)] == sensors_per_metric[(d, m)]]
        if done:
            timeseries.write_samples(db, done)
            db.flush()
            timeseries.compute_rollups(db, min(t for _d, _m, t, _v in done), max(t for _d, _m, t, _v in done), {d for d, _m, _t, _v in done})
        return len(done)

    def flush(self, db: Session) -> int:
        """Write the minutes in progress (at shutdown)."""
        written = self._write_minutes(db, set(self._tracks), time.time(), float("inf"))
        db.commit()
        return written


COLLECTOR = Collector()


async def poll_loop(session_factory: Any, seconds: int) -> None:
    """Poll forever (started by the app at startup)."""
    try:
        while True:
            started = time.monotonic()
            try:
                with session_factory() as db:
                    await COLLECTOR.poll_once(db)
            except Exception:  # keep polling whatever happens to one round
                logger.exception("Collector round failed")
            await asyncio.sleep(max(1.0, seconds - (time.monotonic() - started)))
    finally:
        with contextlib.suppress(Exception), session_factory() as db:
            COLLECTOR.flush(db)
        await COLLECTOR.close()
