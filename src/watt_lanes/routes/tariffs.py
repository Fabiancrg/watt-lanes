"""Tariffs API: a house's electricity contracts (tariffs:edit on the house), and the day-ahead market prices
(everyone signed in reads them; prices:manage downloads them)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import audit, prices
from ..auth import Principal, current_user, require
from ..database import get_db
from ..i18n import msg
from ..models import MarketPrice, Tariff
from ..schemas import PriceDownload, TariffIn, TariffOut
from .houses import get_house

router = APIRouter(prefix="/api", tags=["tariffs"])


def tariff_out(t: Tariff) -> TariffOut:
    data = {k: getattr(t, k) for k in TariffIn.model_fields if k != "periods"}
    return TariffOut.model_validate({**data, "periods": t.period_list, "id": t.id, "house_id": t.house_id})


def _apply(t: Tariff, body: TariffIn) -> None:
    for k, v in body.model_dump(exclude={"periods"}).items():
        setattr(t, k, v)
    t.periods = json.dumps([p.model_dump(by_alias=True) for p in body.periods]) if body.periods else None


def _get(db: Session, me: Principal, tariff_id: int) -> Tariff:
    t = db.get(Tariff, tariff_id)
    if t is None or not me.can("house:view", t.house_id):
        raise HTTPException(404, msg("Tariff not found"))
    get_house(db, me, t.house_id, "tariffs:edit")
    return t


@router.get("/houses/{house_id}/tariffs", response_model=list[TariffOut])
def list_tariffs(house_id: int, me: Principal = Depends(current_user), db: Session = Depends(get_db)) -> list[TariffOut]:
    return [tariff_out(t) for t in get_house(db, me, house_id).tariffs]


@router.post("/houses/{house_id}/tariffs", response_model=TariffOut, status_code=201)
def create_tariff(house_id: int, body: TariffIn, request: Request, me: Principal = Depends(current_user), db: Session = Depends(get_db)) -> TariffOut:
    h = get_house(db, me, house_id, "tariffs:edit")
    t = Tariff(house_id=h.id)
    _apply(t, body)
    db.add(t)
    db.flush()
    audit.record(db, request, "tariff.created", target=f"house:{h.id}", details={"name": t.name, "kind": t.kind, "valid_from": str(t.valid_from)})
    db.commit()
    return tariff_out(t)


@router.put("/tariffs/{tariff_id}", response_model=TariffOut)
def update_tariff(tariff_id: int, body: TariffIn, request: Request, me: Principal = Depends(current_user), db: Session = Depends(get_db)) -> TariffOut:
    t = _get(db, me, tariff_id)
    _apply(t, body)
    audit.record(db, request, "tariff.updated", target=f"house:{t.house_id}", details={"name": t.name, "kind": t.kind})
    db.commit()
    return tariff_out(t)


@router.delete("/tariffs/{tariff_id}", status_code=204)
def delete_tariff(tariff_id: int, request: Request, me: Principal = Depends(current_user), db: Session = Depends(get_db)) -> Response:
    t = _get(db, me, tariff_id)
    audit.record(db, request, "tariff.deleted", target=f"house:{t.house_id}", details={"name": t.name})
    db.delete(t)
    db.commit()
    return Response(status_code=204)


# ── Market prices ──────────────────────────────────────────────────────────────


@router.get("/prices")
def market_prices(
    zone: str = Query("BE", max_length=20),
    start: date | None = None,
    end: date | None = None,
    _: Principal = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    """A zone's prices (EUR/MWh) from start to end (inclusive; default: today and tomorrow, UTC days)."""
    a = start or datetime.now(UTC).date()
    z = (end or a + timedelta(days=1)) + timedelta(days=1)
    lo, hi = int(datetime(a.year, a.month, a.day, tzinfo=UTC).timestamp()), int(datetime(z.year, z.month, z.day, tzinfo=UTC).timestamp())
    if hi - lo > 400 * 86400:
        raise HTTPException(422, msg("Too many points: choose a shorter period or a longer step"))
    rows = db.scalars(select(MarketPrice).where(MarketPrice.zone == zone, MarketPrice.ts >= lo - 43200, MarketPrice.ts < hi + 43200).order_by(MarketPrice.ts))
    return {"zone": zone, "points": [{"ts": datetime.fromtimestamp(r.ts, UTC).isoformat(), "seconds": r.seconds, "price": r.price} for r in rows]}


@router.get("/prices/zones")
def price_zones(_: Principal = Depends(current_user), db: Session = Depends(get_db)) -> list[dict]:
    """The zones known, those the houses use, and the period of prices stored for each."""
    stored = {z: (a, b, n) for z, a, b, n in db.execute(select(MarketPrice.zone, func.min(MarketPrice.ts), func.max(MarketPrice.ts), func.count()).group_by(MarketPrice.zone))}
    used = set(prices.zones_in_use(db))
    out = []
    for zone in sorted(set(prices.ZONES) | used | set(stored)):
        a, b, n = stored.get(zone, (None, None, 0))
        out.append({
            "zone": zone, "used": zone in used, "count": n,
            "first": datetime.fromtimestamp(a, UTC).isoformat() if a else None, "last": datetime.fromtimestamp(b, UTC).isoformat() if b else None,
        })  # fmt: skip
    return out


@router.post("/prices/download")
async def download_prices(body: PriceDownload, request: Request, _: Principal = Depends(require("prices:manage")), db: Session = Depends(get_db)) -> dict:
    if body.end < body.start or (body.end - body.start).days > 3660:
        raise HTTPException(422, msg("Choose a period of at most 10 years, its end after its start"))
    try:
        count = await prices.download(db, body.zone, body.start, body.end)
    except prices.PriceError as exc:
        raise HTTPException(502, str(exc)) from exc
    audit.record(db, request, "prices.downloaded", target=f"zone:{body.zone}", details={"start": str(body.start), "end": str(body.end), "count": count})
    db.commit()
    return {"count": count}
