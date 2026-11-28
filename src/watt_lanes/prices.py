"""Day-ahead market prices (the dynamic tariffs), downloaded from Energy-Charts (Fraunhofer ISE: free, no key).

GET {price_url}?bzn=BE&start=YYYY-MM-DD&end=YYYY-MM-DD → {"unix_seconds": [...], "price": [...], "unit": "EUR / MWh"};
the price of a slot lasts until the next one (15 minutes since the market moved to quarter hours in October 2025,
hourly before). Every hour the app downloads the zones its houses use, from the last price known (or 7 days
back) to the end of tomorrow (every 15 minutes, so a new house gets its prices soon); older periods can be downloaded from the Prices page.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, date, datetime, timedelta
from typing import Any

import aiohttp
from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from .config import CONFIG
from .i18n import msg
from .models import House, MarketPrice

logger = logging.getLogger(__name__)
TIMEOUT = aiohttp.ClientTimeout(total=60)
ZONES = ("BE", "NL", "FR", "DE-LU", "AT", "CH", "DK1", "DK2", "NO1", "NO2", "SE3", "SE4", "PL", "CZ", "IT-North", "ES", "PT")


class PriceError(Exception):
    pass


def parse(body: Any, source: str = "energy-charts") -> list[tuple[int, int, float]]:
    """(ts, seconds, EUR/MWh) from an Energy-Charts answer."""
    if not isinstance(body, dict):
        raise PriceError(msg("Unexpected answer from the price service"))
    stamps, values = body.get("unix_seconds") or [], body.get("price") or []
    out = []
    for i, (ts, price) in enumerate(zip(stamps, values, strict=False)):
        if price is None:
            continue
        nxt = stamps[i + 1] if i + 1 < len(stamps) else None
        seconds = int(nxt - ts) if nxt else (int(ts - stamps[i - 1]) if i else 3600)
        out.append((int(ts), seconds if seconds in (900, 1800, 3600) else 3600, float(price)))
    return out


def store(db: Session, zone: str, rows: list[tuple[int, int, float]], source: str = "energy-charts") -> int:
    if not rows:
        return 0
    values = [{"zone": zone, "ts": ts, "seconds": s, "price": p, "source": source} for ts, s, p in rows]
    for i in range(0, len(values), 500):
        stmt = insert(MarketPrice).values(values[i : i + 500])
        db.execute(stmt.on_conflict_do_update(index_elements=["zone", "ts"], set_={"price": stmt.excluded.price, "seconds": stmt.excluded.seconds, "source": stmt.excluded.source}))
    return len(values)


async def fetch(zone: str, start: date, end: date) -> list[tuple[int, int, float]]:
    params = {"bzn": zone, "start": start.isoformat(), "end": end.isoformat()}
    try:
        async with aiohttp.ClientSession(timeout=TIMEOUT, trust_env=True) as http, http.get(CONFIG.price_url, params=params) as resp:
            if resp.status != 200:
                raise PriceError(msg("The price service answered HTTP {status} for {zone}", status=resp.status, zone=zone))
            return parse(await resp.json(content_type=None))
    except (aiohttp.ClientError, TimeoutError) as exc:
        raise PriceError(msg("Cannot reach the price service ({error})", error=exc)) from exc


async def download(db: Session, zone: str, start: date, end: date) -> int:
    """Download and store a zone's prices, a month at a time."""
    total, day = 0, start
    while day <= end:
        until = min(end, day + timedelta(days=30))
        total += store(db, zone, await fetch(zone, day, until))
        db.commit()
        day = until + timedelta(days=1)
    return total


def zones_in_use(db: Session) -> list[str]:
    return sorted({z for z in db.scalars(select(House.price_zone).where(House.active.is_(True))) if z})


async def refresh(db: Session, today: date | None = None) -> dict[str, int]:
    today = today or datetime.now(UTC).date()
    out = {}
    for zone in zones_in_use(db):
        last = db.scalar(select(func.max(MarketPrice.ts)).where(MarketPrice.zone == zone))
        start = datetime.fromtimestamp(last, UTC).date() if last else today - timedelta(days=7)
        try:
            out[zone] = await download(db, zone, start, today + timedelta(days=1))
        except PriceError as exc:
            logger.warning("Prices of %s: %s", zone, exc)
    return out


async def price_loop(session_factory: Any) -> None:
    while True:
        try:
            with session_factory() as db:
                await refresh(db)
        except Exception:
            logger.exception("Price download failed")
        await asyncio.sleep(900)  # cheap: only what is newer than the last price is fetched
