"""Houses API: the houses one may see, their devices, and what they do right now (live).

A house is added by an administrator (houses:manage) or a manager of its group, and gets its grid connection
device. Who has house:edit on it edits it and its devices; the sensors are chosen with sensors:edit (sources.py).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import audit, energy, i18n
from ..auth import Principal, check_group_manager, check_house_access, current_user, house_scope, target_group
from ..collector import STALE_SECONDS
from ..database import get_db
from ..i18n import msg
from ..models import Device, House, Sample, Sensor
from ..schemas import DeviceIn, DeviceOut, HouseIn, HouseOut, SensorOut

router = APIRouter(prefix="/api", tags=["houses"])


def house_out(db: Session, h: House) -> HouseOut:
    out = HouseOut.model_validate({**{k: getattr(h, k) for k in HouseIn.model_fields}, "id": h.id})
    out.group_name = h.group.name if h.group else None
    out.color_index = db.scalar(select(func.count()).select_from(House).where(House.id < h.id)) or 0
    out.phases = list(energy.phases_of(h.grid_type))
    out.devices = len(h.devices)
    out.sensors = sum(len(d.sensors) for d in h.devices)
    out.access = sorted(f"{g.user.full_name or g.user.username} ({g.role.name})" for g in h.grants if g.role is not None)
    ids = [d.id for d in h.devices]
    last = db.scalar(select(func.max(Sample.ts)).where(Sample.device_id.in_(ids))) if ids else None
    out.last_sample_at = datetime.fromtimestamp(last, UTC) if last else None
    return out


def sensor_out(s: Sensor, language: str | None = None) -> SensorOut:
    return SensorOut(
        id=s.id, device_id=s.device_id, source_id=s.source_id, source_name=s.source.name if s.source else None, metric=s.metric, entity_id=s.entity_id,
        invert=s.invert, unit=s.unit, last_value=s.last_value, last_at=s.last_at, last_error=i18n.stored(language, s.last_error),
    )  # fmt: skip


def device_out(d: Device, language: str | None = None) -> DeviceOut:
    out = DeviceOut.model_validate({**{k: getattr(d, k) for k in DeviceIn.model_fields}, "id": d.id, "house_id": d.house_id})
    out.sensors = [sensor_out(s, language) for s in d.sensors]
    return out


def get_house(db: Session, principal: Principal, house_id: int, permission: str = "house:view") -> House:
    h = db.get(House, house_id)
    if h is None or not principal.can("house:view", house_id):
        raise HTTPException(404, msg("House not found"))
    check_house_access(principal, house_id, permission)
    return h


def get_device(db: Session, principal: Principal, device_id: int, permission: str = "house:view") -> Device:
    d = db.get(Device, device_id)
    if d is None or not principal.can("house:view", d.house_id):
        raise HTTPException(404, msg("Device not found"))
    check_house_access(principal, d.house_id, permission)
    return d


# ── Houses ─────────────────────────────────────────────────────────────────────


@router.get("/houses", response_model=list[HouseOut])
def list_houses(me: Principal = Depends(current_user), db: Session = Depends(get_db)) -> list[HouseOut]:
    query = select(House).order_by(House.name)
    scope = house_scope(me)
    if scope is not None:
        query = query.where(House.id.in_(scope or [-1]))
    return [house_out(db, h) for h in db.scalars(query)]


@router.get("/houses/{house_id}", response_model=HouseOut)
def read_house(house_id: int, me: Principal = Depends(current_user), db: Session = Depends(get_db)) -> HouseOut:
    return house_out(db, get_house(db, me, house_id))


def _check_name(db: Session, h: House, name: str, group_id: int | None) -> None:
    clash = db.scalar(
        select(House.id).where(func.lower(House.name) == name.lower(), House.group_id.is_(group_id) if group_id is None else House.group_id == group_id, House.id != (h.id or -1))
    )
    if clash:
        raise HTTPException(409, msg("A house named '{name}' already exists in this group", name=name))


@router.post("/houses", response_model=HouseOut, status_code=201)
def create_house(body: HouseIn, request: Request, me: Principal = Depends(current_user), db: Session = Depends(get_db)) -> HouseOut:
    group_id = target_group(db, me, body.group_id, "houses:manage")
    h = House(group_id=group_id)
    _check_name(db, h, body.name, group_id)
    for k, v in body.model_dump(exclude={"group_id"}).items():
        setattr(h, k, v)
    h.devices.append(Device(kind="grid", name=i18n.translate(me.language, "Grid connection"), phase="3P" if h.grid_type != "mono" else "L1"))
    db.add(h)
    db.flush()
    audit.record(db, request, "house.created", target=f"house:{h.id}", details={"name": h.name, "group_id": group_id})
    db.commit()
    return house_out(db, h)


@router.put("/houses/{house_id}", response_model=HouseOut)
def update_house(house_id: int, body: HouseIn, request: Request, me: Principal = Depends(current_user), db: Session = Depends(get_db)) -> HouseOut:
    h = get_house(db, me, house_id, "house:edit")
    group_id = h.group_id
    if body.group_id is not None and body.group_id != h.group_id:
        check_group_manager(me, None, "houses:manage")  # moving a house to another group: administrators
        group_id = target_group(db, me, body.group_id, "houses:manage")
    _check_name(db, h, body.name, group_id)
    before = {"name": h.name, "grid_type": h.grid_type, "group_id": h.group_id}
    for k, v in body.model_dump(exclude={"group_id"}).items():
        setattr(h, k, v)
    h.group_id = group_id
    if h.grid_type == "mono":  # one phase left: devices on L2 / L3 move to L1
        for d in h.devices:
            if d.phase != "L1":
                d.phase = "L1"
    audit.record(db, request, "house.updated", target=f"house:{h.id}", details={"before": before, "after": {"name": h.name, "grid_type": h.grid_type, "group_id": h.group_id}})
    db.commit()
    db.refresh(h)
    return house_out(db, h)


@router.delete("/houses/{house_id}", status_code=204)
def delete_house(house_id: int, request: Request, me: Principal = Depends(current_user), db: Session = Depends(get_db)) -> Response:
    h = get_house(db, me, house_id)
    check_group_manager(me, h.group_id, "houses:manage")
    name = h.name
    db.delete(h)  # its devices, measurements and tariffs go with it
    audit.record(db, request, "house.deleted", target=f"house:{house_id}", details={"name": name})
    db.commit()
    return Response(status_code=204)


# ── Devices ────────────────────────────────────────────────────────────────────


@router.get("/houses/{house_id}/devices", response_model=list[DeviceOut])
def list_devices(house_id: int, me: Principal = Depends(current_user), db: Session = Depends(get_db)) -> list[DeviceOut]:
    return [device_out(d, me.language) for d in get_house(db, me, house_id).devices]


def _apply_device(db: Session, h: House, d: Device, body: DeviceIn) -> None:
    if body.kind == "grid" and any(x.kind == "grid" and x.id != d.id for x in h.devices):
        raise HTTPException(409, msg("A house has one grid connection"))
    if d.id is not None and d.kind == "grid" and body.kind != "grid":
        raise HTTPException(409, msg("The grid connection can't become another kind of device"))
    phase = body.phase
    if phase in ("L2", "L3") and h.grid_type == "mono":
        raise HTTPException(422, msg("A single phase house only has L1"))
    if body.linked_device_id is not None:
        linked = db.get(Device, body.linked_device_id)
        if linked is None or linked.house_id != h.id or linked.id == d.id:
            raise HTTPException(422, msg("Unknown device"))
    for k, v in body.model_dump().items():
        setattr(d, k, v)


@router.post("/houses/{house_id}/devices", response_model=DeviceOut, status_code=201)
def create_device(house_id: int, body: DeviceIn, request: Request, me: Principal = Depends(current_user), db: Session = Depends(get_db)) -> DeviceOut:
    h = get_house(db, me, house_id, "house:edit")
    d = Device(house_id=h.id)
    _apply_device(db, h, d, body)
    if not body.sort_order:
        d.sort_order = max((x.sort_order for x in h.devices), default=0) + 1
    db.add(d)
    db.flush()
    audit.record(db, request, "device.created", target=f"device:{d.id}", details={"house_id": h.id, "kind": d.kind, "name": d.name})
    db.commit()
    db.refresh(d)
    return device_out(d, me.language)


@router.put("/devices/{device_id}", response_model=DeviceOut)
def update_device(device_id: int, body: DeviceIn, request: Request, me: Principal = Depends(current_user), db: Session = Depends(get_db)) -> DeviceOut:
    d = get_device(db, me, device_id, "house:edit")
    _apply_device(db, d.house, d, body)
    audit.record(db, request, "device.updated", target=f"device:{d.id}", details={"house_id": d.house_id, "name": d.name})
    db.commit()
    db.refresh(d)
    return device_out(d, me.language)


@router.delete("/devices/{device_id}", status_code=204)
def delete_device(device_id: int, request: Request, me: Principal = Depends(current_user), db: Session = Depends(get_db)) -> Response:
    d = get_device(db, me, device_id, "house:edit")
    if d.kind == "grid":
        raise HTTPException(409, msg("The grid connection can't be deleted"))
    audit.record(db, request, "device.deleted", target=f"device:{d.id}", details={"house_id": d.house_id, "name": d.name})
    db.delete(d)
    db.commit()
    return Response(status_code=204)


# ── Live ───────────────────────────────────────────────────────────────────────


def live_state(h: House, now: datetime | None = None) -> dict:
    """What each device does now (its sensors' last readings, if recent) and the balance of the house."""
    now = now or datetime.now(UTC)
    phases = energy.phases_of(h.grid_type)
    voltage = energy.GRID_TYPES[h.grid_type][2]
    devices, powers = [], []
    newest: datetime | None = None
    for d in h.devices:
        if not d.active:
            continue
        values: dict[str, float] = {}
        missing: set[str] = set()
        for s in d.sensors:
            at = s.last_at.replace(tzinfo=UTC) if s.last_at and s.last_at.tzinfo is None else s.last_at
            if s.last_value is None or at is None or now - at > timedelta(seconds=STALE_SECONDS):
                missing.add(s.metric)
                continue
            newest = at if newest is None or at > newest else newest
            values[s.metric] = values.get(s.metric, 0.0) + (-s.last_value if s.invert else s.last_value)
        values = {k: v for k, v in values.items() if k not in missing}
        total, per = energy.split_phases(values.get("power"), {p: values.get(f"power_{p.lower()}") for p in energy.PHASES}, d.phase, phases)
        dp = energy.DevicePower(d.id, d.kind, d.name, total, per, values.get("soc"))
        powers.append(dp)
        devices.append({
            "id": d.id, "kind": d.kind, "subtype": d.subtype, "name": d.name, "phase": d.phase, "power": total, "phases": per, "soc": values.get("soc"),
            "capacity_kwh": d.capacity_kwh, "nominal_power_w": d.nominal_power_w, "measured": bool(d.sensors), "values": values,
        })  # fmt: skip
    b = energy.balance(powers, phases)
    grid = next((x for x in devices if x["kind"] == "grid"), None)
    limit_w = h.main_fuse_a * voltage if h.main_fuse_a else None
    per_phase = []
    for p in phases:
        v = b.phases.get(p, {})
        gv = (grid or {}).get("values", {})
        per_phase.append({
            "phase": p, **v, "voltage": gv.get(f"voltage_{p.lower()}"), "current": gv.get(f"current_{p.lower()}"), "limit_w": limit_w,
            "limit_a": h.main_fuse_a,
        })  # fmt: skip
    return {
        "house_id": h.id, "at": newest.isoformat() if newest else None, "devices": devices, "phases": per_phase,
        "balance": {k: getattr(b, k) for k in ("grid", "production", "battery", "chargers", "consumers", "load", "other", "self_consumption")},
    }  # fmt: skip


@router.get("/houses/{house_id}/live")
def house_live(house_id: int, me: Principal = Depends(current_user), db: Session = Depends(get_db)) -> dict:
    return live_state(get_house(db, me, house_id))


@router.get("/catalogue")
def catalogue(_: Principal = Depends(current_user)) -> dict:
    """The vocabulary of the forms: grid types, device kinds and subtypes, metrics, sign conventions, tariff kinds."""
    from ..tariffs import KINDS as TARIFF_KINDS

    return {
        "grid_types": [{"code": k, "label": v[0], "phases": v[1], "voltage": v[2]} for k, v in energy.GRID_TYPES.items()],
        "kinds": [
            {"code": k, "label": v[0], "icon": v[1], "subtypes": [{"code": s, "label": energy.SUBTYPES[s]} for s in v[2]], "metrics": list(energy.KIND_METRICS[k])}
            for k, v in energy.KINDS.items()
        ],
        "metrics": [{"code": k, "label": v[0], "unit": v[1], "type": v[2]} for k, v in energy.METRICS.items()],
        "conventions": energy.CONVENTIONS,
        "invert_hints": energy.INVERT_HINTS,
        "power_meanings": energy.POWER_MEANINGS,
        "tariff_kinds": [{"code": k, "label": v} for k, v in TARIFF_KINDS.items()],
    }
