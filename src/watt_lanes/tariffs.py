"""Electricity prices of a house: the contract (Tariff) of each day, the price of each quarter of an hour,
and the cost of its energy.

- fixed: import_price / export_price per kWh.
- tou: the first period that matches the quarter (its days of the week and its hours, local time) gives its
  prices; outside every period, import_price / export_price.
- dynamic: the day-ahead market price of the house's zone (EUR/MWh → per kWh) × factor + adder (import_price /
  export_price). Without a market price for the quarter, its cost is unknown.
- Per month: fixed_per_month, and the capacity price (per kW per year, so / 12) on the month's highest
  quarter-hour average import, at least capacity_min_kw.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import House, MarketPrice, Tariff

KINDS = {"fixed": "Fixed price", "tou": "Time of use (day / night…)", "dynamic": "Dynamic (day-ahead market)"}


def contract_on(tariffs: list[Tariff], day: date) -> Tariff | None:
    """The contract valid that day (the most recent start when several overlap)."""
    valid = [t for t in tariffs if t.valid_from <= day and (t.valid_to is None or day <= t.valid_to)]
    return max(valid, key=lambda t: t.valid_from) if valid else None


def _hhmm(text: str | None, default: time) -> time:
    try:
        h, m = str(text).split(":")[:2]
        return time(int(h) % 24, int(m))
    except (TypeError, ValueError):
        return default


def period_at(tariff: Tariff, local: datetime) -> dict | None:
    """The time-of-use period of a moment (a period ending before it starts goes over midnight)."""
    t = local.time()
    for p in tariff.period_list:
        days = p.get("days")
        if days and local.weekday() not in days:
            continue
        start, end = _hhmm(p.get("start"), time(0)), _hhmm(p.get("end"), time(0))
        inside = (start <= t < end) if start < end else (t >= start or t < end)
        if start == end:
            inside = True  # all day
        if inside:
            return p
    return None


@dataclass
class QuarterPrice:
    import_price: float | None
    export_price: float | None
    market: float | None = None  # per kWh
    period: str | None = None


class PriceBook:
    """Prices of a house's quarters over a period (loads its contracts and the market prices once)."""

    def __init__(self, db: Session, house: House, start: int, end: int) -> None:
        self.house = house
        self.tz = ZoneInfo(house.timezone or "UTC")
        self.tariffs = list(house.tariffs)
        self.market: dict[int, float] = {}
        if house.price_zone and any(t.kind == "dynamic" for t in self.tariffs):
            rows = db.scalars(select(MarketPrice).where(MarketPrice.zone == house.price_zone, MarketPrice.ts >= start - 3600, MarketPrice.ts < end))
            for r in rows:
                for k in range(0, r.seconds, 900):  # an hourly price applies to its four quarters
                    self.market.setdefault(r.ts + k, r.price / 1000.0)

    def at(self, ts: int) -> QuarterPrice:
        local = datetime.fromtimestamp(ts, self.tz)
        t = contract_on(self.tariffs, local.date())
        if t is None:
            return QuarterPrice(None, None)
        if t.kind == "dynamic":
            m = self.market.get(ts - ts % 900)
            if m is None:
                return QuarterPrice(None, None)
            return QuarterPrice(m * t.import_factor + (t.import_price or 0.0), m * t.export_factor + (t.export_price or 0.0), m)
        if t.kind == "tou":
            p = period_at(t, local)
            if p is not None:
                imp, exp = p.get("import"), p.get("export")
                return QuarterPrice(t.import_price if imp is None else float(imp), t.export_price if exp is None else float(exp), period=p.get("name"))
        return QuarterPrice(t.import_price, t.export_price)

    def month_fixed(self, month_start: date, peak_kw: float | None) -> tuple[float, float]:
        """(subscription, capacity cost) of a month, from the contract of its first day (or its last day)."""
        t = contract_on(self.tariffs, month_start)
        if t is None:
            return 0.0, 0.0
        capacity = 0.0
        if t.capacity_price:
            capacity = t.capacity_price / 12 * max(peak_kw or 0.0, t.capacity_min_kw or 0.0)
        return t.fixed_per_month or 0.0, capacity
