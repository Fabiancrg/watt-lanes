"""Measurements API: power over time (total and per phase), energy and costs per day, month, year.

Times are ISO 8601 (with an offset, or the house's local time without one). step "auto" picks minutes for up
to two days (while the minute samples are kept), quarters up to two weeks, hours beyond.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from .. import energy, timeseries
from ..auth import Principal, current_user
from ..config import CONFIG
from ..database import get_db
from ..i18n import msg
from ..models import House
from ..tariffs import PriceBook
from .houses import get_house

router = APIRouter(prefix="/api/houses", tags=["measurements"])
MAX_BUCKETS = 6000


def _period(h: House, start: str | None, end: str | None) -> tuple[datetime, datetime, ZoneInfo]:
    tz = ZoneInfo(h.timezone or "UTC")

    def parse(text: str) -> datetime:
        try:
            dt = datetime.fromisoformat(text)
        except ValueError as exc:
            raise HTTPException(422, msg("Not a date and time: {value}", value=text)) from exc
        return dt if dt.tzinfo else dt.replace(tzinfo=tz)

    today = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    a = parse(start) if start else today
    z = parse(end) if end else a + timedelta(days=1)
    if z <= a:
        raise HTTPException(422, msg("The end must be after the start"))
    return a, z, tz


def _iso(ts: int, tz: ZoneInfo) -> str:
    return datetime.fromtimestamp(ts, tz).isoformat()


@router.get("/{house_id}/power")
def house_power(
    house_id: int,
    start: str | None = None,
    end: str | None = None,
    step: str = Query("auto", pattern="^(auto|1m|15m|1h)$"),
    me: Principal = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Mean power per bucket (W): the house's flows, per phase, per device; the grid's voltage and current."""
    h = get_house(db, me, house_id)
    a, z, tz = _period(h, start, end)
    span = z - a
    if step == "auto":
        raw_ok = CONFIG.raw_retention_days <= 0 or a > datetime.now(UTC) - timedelta(days=CONFIG.raw_retention_days)
        step = "1m" if span <= timedelta(days=2) and raw_ok else "15m" if span <= timedelta(days=14) else "1h"
    starts = timeseries.bucket_starts(a, z, step, tz)
    if len(starts) > MAX_BUCKETS:
        raise HTTPException(422, msg("Too many points: choose a shorter period or a longer step"))
    devices = [d for d in h.devices if d.active]
    data = timeseries.device_series(db, devices, starts, int(z.timestamp()), raw=step == "1m")
    nb = len(starts)
    grid = next((d for d in devices if d.kind == "grid"), None)
    voltage = energy.GRID_TYPES[h.grid_type][2]
    return {
        "step": step, "ts": [_iso(t, tz) for t in starts], "phases": list(energy.phases_of(h.grid_type)),
        "series": timeseries.house_power(h, devices, data, nb),
        "devices": [
            {"id": d.id, "kind": d.kind, "name": d.name, "phase": d.phase, "power": data[d.id].power, "soc": data[d.id].values.get("soc")}
            for d in devices if d.id in data and (any(v is not None for v in data[d.id].power) or "soc" in data[d.id].values)
        ],
        "grid_values": data[grid.id].values if grid and grid.id in data else {},
        "limit_w": h.main_fuse_a * voltage if h.main_fuse_a else None,
    }  # fmt: skip


@router.get("/{house_id}/energy")
def house_energy(
    house_id: int,
    start: str | None = None,
    end: str | None = None,
    step: str = Query("1h", pattern="^(15m|1h|1d|1M)$"),
    me: Principal = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Energy per bucket (Wh): imported, exported, produced, battery, chargers, consumers, house load; per device;
    the grid per phase; costs (import, export, subscription and capacity per month) and the peaks."""
    h = get_house(db, me, house_id)
    a, z, tz = _period(h, start, end)
    starts = timeseries.bucket_starts(a, z, step, tz)
    if len(starts) > MAX_BUCKETS:
        raise HTTPException(422, msg("Too many points: choose a shorter period or a longer step"))
    end_ts = int(z.timestamp())
    devices = [d for d in h.devices if d.active]
    nb = len(starts)
    data = timeseries.device_series(db, devices, starts, end_ts)
    flows = timeseries.house_flows(h, devices, data, nb)

    # Costs: quarter by quarter (the price of each quarter), then per bucket
    grid = next((d for d in devices if d.kind == "grid"), None)
    quarters = timeseries.bucket_starts(a, z, "15m", tz)
    cost_import: list[float | None] = [0.0] * nb
    cost_export: list[float | None] = [0.0] * nb
    unknown = [False] * nb
    peaks: dict[str, dict] = {}
    covered: dict[str, int] = {}  # quarters of the period in each month: the month's fixed costs are shared
    phase_import: dict[str, list[float]] = {}
    if grid is not None and quarters:
        q = timeseries.device_series(db, [grid], quarters, end_ts)[grid.id]
        book = PriceBook(db, h, quarters[0], end_ts)
        b = 0
        for i, ts in enumerate(quarters):
            while b + 1 < nb and ts >= starts[b + 1]:
                b += 1
            imp, exp = q.energy_in[i], q.energy_out[i]
            month = datetime.fromtimestamp(ts, tz).strftime("%Y-%m")
            covered[month] = covered.get(month, 0) + 1
            kw = imp * 4 / 1000
            if kw > peaks.get(month, {}).get("kw", -1):
                peaks[month] = {"month": month, "kw": round(kw, 3), "at": _iso(ts, tz)}
            if not imp and not exp:
                continue
            price = book.at(ts)
            if (imp and price.import_price is None) or (exp and price.export_price is None):
                unknown[b] = True
                continue
            cost_import[b] += imp / 1000 * (price.import_price or 0.0)  # type: ignore[operator]
            cost_export[b] += exp / 1000 * (price.export_price or 0.0)  # type: ignore[operator]
        # The grid per phase: from the phase powers (imported and exported per phase are their positive and negative parts)
        for p in energy.phases_of(h.grid_type):
            metric = f"power_{p.lower()}"
            if any(sn.metric == metric for sn in grid.sensors):
                phase_import[p] = []
        if phase_import:
            per = timeseries._aggregate(db, [grid.id], starts, end_ts, raw=False)
            sums = {p: ([0.0] * nb, [0.0] * nb) for p in phase_import}
            for _d, metric, bi, _t, _c, pos, neg in per:
                p = metric[-2:].upper()
                if metric.startswith("power_l") and p in sums and 0 <= int(bi) < nb:
                    sums[p][0][int(bi)] += pos or 0.0
                    sums[p][1][int(bi)] += neg or 0.0
            phase_import = {p: {"import": v[0], "export": v[1]} for p, v in sums.items()}  # type: ignore[misc]
        months: dict[str, dict] = {}
        for month, peak in peaks.items():
            first = date(int(month[:4]), int(month[5:]), 1)
            days = (date(first.year + first.month // 12, first.month % 12 + 1, 1) - first).days
            share = min(1.0, covered.get(month, 0) / (days * 96))
            fixed, capacity = book.month_fixed(first, peak["kw"])
            months[month] = {"fixed": round(fixed * share, 2), "capacity": round(capacity * share, 2), "share": round(share, 4), "peak_kw": peak["kw"], "peak_at": peak["at"]}
    else:
        months = {}
    total = {k: (sum(v for v in vals if v is not None) if any(v is not None for v in vals) else None) for k, vals in flows.items()}
    total_import_cost = sum(c for c in cost_import if c is not None)
    total_export_cost = sum(c for c in cost_export if c is not None)
    return {
        "step": step, "ts": [_iso(t, tz) for t in starts], "phases": list(energy.phases_of(h.grid_type)), "flows": flows,
        "costs": {"import": cost_import, "export": cost_export, "unknown": unknown},
        "devices": [
            {"id": d.id, "kind": d.kind, "subtype": d.subtype, "name": d.name, "in": data[d.id].energy_in, "out": data[d.id].energy_out}
            for d in devices if d.id in data and d.kind != "ev"
        ],
        "grid_phases": phase_import,
        "months": months,
        "totals": {
            **total, "cost_import": round(total_import_cost, 2), "cost_export": round(total_export_cost, 2),
            "cost_fixed": round(sum(m["fixed"] + m["capacity"] for m in months.values()), 2), "cost_unknown": any(unknown),
            "self_sufficiency": (1 - total["import"] / total["load"]) if total.get("load") else None,
            "self_consumption_rate": (total["self_consumption"] / total["production"]) if total.get("production") else None,
        },
    }  # fmt: skip
