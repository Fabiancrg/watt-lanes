"""The collector: reads the data sources every few seconds and turns the readings into minute samples.

Each poll reads, per source, every sensor of the active devices; a device's metric is the sum of its sensors
(inverted ones subtracted), converted to the metric's unit. The readings of a minute are averaged (power,
voltage, current) or the last one kept (counters, levels); a minute is written once it is over, and the
quarters it belongs to are rolled up again. The last value of each sensor is kept on it (live view).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import time
from collections import defaultdict
from dataclasses import dataclass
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


@dataclass
class _Minute:
    minute: int
    total: float = 0.0
    n: int = 0
    last: float = 0.0

    def add(self, value: float) -> None:
        self.total += value
        self.n += 1
        self.last = value

    def value(self, metric: str) -> float:
        return self.total / self.n if energy.METRICS[metric][2] == "power" else self.last


class Collector:
    def __init__(self) -> None:
        self._minutes: dict[tuple[int, str], _Minute] = {}
        self._connectors: dict[int, tuple[str, Any]] = {}  # source id → (fingerprint of its settings, connector)
        self._last_purge = 0.0

    def _connector(self, source: DataSource) -> Any:
        fingerprint = hashlib.sha256(f"{source.kind}|{source.secret}".encode()).hexdigest()
        known = self._connectors.get(source.id)
        if known and known[0] == fingerprint:
            return known[1]
        connector = make_connector(source.kind, decrypt_json(source.secret))
        self._connectors[source.id] = (fingerprint, connector)
        return connector

    async def close(self) -> None:
        for _fp, connector in self._connectors.values():
            with contextlib.suppress(Exception):
                await connector.close()
        self._connectors.clear()

    async def poll_once(self, db: Session, now: float | None = None) -> int:
        """Read every enabled source once; returns the number of samples written (minutes that ended)."""
        now = time.time() if now is None else now
        stamp = datetime.fromtimestamp(now, UTC)
        sources = db.scalars(select(DataSource).where(DataSource.enabled.is_(True))).all()
        sensors_by_source: dict[int, list[Sensor]] = defaultdict(list)
        query = select(Sensor).join(Device).where(Device.active.is_(True)).options(selectinload(Sensor.device))
        for s in db.scalars(query):
            sensors_by_source[s.source_id].append(s)
        values: dict[tuple[int, str], float] = {}
        incomplete: set[tuple[int, str]] = set()
        for source in sources:
            sensors = sensors_by_source.get(source.id, [])
            if not sensors:
                continue
            try:
                readings = await self._connector(source).read([s.entity_id for s in sensors])
                source.last_error = None
            except (ConnectorError, SecretError) as exc:
                source.last_error = i18n.store(str(exc))
                source.last_poll_at = stamp
                incomplete |= {(s.device_id, s.metric) for s in sensors}
                continue
            source.last_poll_at = stamp
            for s in sensors:
                key = (s.device_id, s.metric)
                r = readings.get(s.entity_id)
                value = None if r is None or r.value is None else energy.convert(r.value, r.unit, s.metric)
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
                    incomplete.add(key)
                    continue
                s.last_value, s.last_at, s.last_error = value, stamp, None
                values[key] = values.get(key, 0.0) + (-value if s.invert else value)
        written = self._accumulate(db, values, incomplete, now)
        db.commit()
        if now - self._last_purge > 3600:
            self._last_purge = now
            if timeseries.purge_samples(db, CONFIG.raw_retention_days, stamp):
                db.commit()
        return written

    def _accumulate(self, db: Session, values: dict[tuple[int, str], float], incomplete: set[tuple[int, str]], now: float) -> int:
        minute = timeseries.minute_of(now)
        done: list[tuple[int, str, int, float]] = []
        for key, acc in list(self._minutes.items()):
            if acc.minute < minute:
                done.append((key[0], key[1], acc.minute, acc.value(key[1])))
                del self._minutes[key]
        for key, value in values.items():
            if key in incomplete:  # a sensor of the sum is missing: the sum would be wrong
                continue
            self._minutes.setdefault(key, _Minute(minute)).add(value)
        if done:
            timeseries.write_samples(db, done)
            db.flush()
            first = min(t for _d, _m, t, _v in done)
            timeseries.compute_rollups(db, first, minute, {d for d, _m, _t, _v in done})
        return len(done)

    def flush(self, db: Session) -> int:
        """Write the minutes in progress (at shutdown)."""
        rows = [(k[0], k[1], a.minute, a.value(k[1])) for k, a in self._minutes.items()]
        self._minutes.clear()
        if rows:
            timeseries.write_samples(db, rows)
            db.flush()
            timeseries.compute_rollups(db, min(r[2] for r in rows), max(r[2] for r in rows), {r[0] for r in rows})
            db.commit()
        return len(rows)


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
