"""Data sources and sensors.

- A data source (a Home Assistant) belongs to a group; administrators (sources:manage) and the group's managers
  connect it. Its credentials are stored encrypted and never sent back.
- Who has sensors:edit on a house chooses, for each device, the entities that measure it, among the sources of
  the house's group (or the sources without a group).
- Import from the Energy dashboard: the grid, solar, battery and individual devices configured in Home
  Assistant become devices and sensors (energy counters; a power sensor next to each counter when there is one).
- Backfill: the house's measurements before Watt-lanes, from Home Assistant's statistics (5-minute ones for the
  last 10 days, hourly ones before), for the quarters not measured yet.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from .. import audit, energy, i18n, timeseries
from ..auth import Principal, check_house_access, current_user, house_scope
from ..connectors import CONNECTORS, ConnectorError, make_connector
from ..database import get_db
from ..i18n import msg
from ..models import DataSource, Device, Group, House, Sensor
from ..schemas import BackfillIn, EnergyImport, SensorIn, SensorOut, SourceIn, SourceOut, SourceTest
from ..secretbox import SecretError, decrypt_json, encrypt_json
from .houses import get_device, get_house, sensor_out

router = APIRouter(prefix="/api", tags=["sources"])


def _secret_fields(kind: str) -> set[str]:
    return {f[0] for f in CONNECTORS[kind].fields if f[2]}


def source_out(db: Session, s: DataSource, language: str | None = None) -> SourceOut:
    try:
        config = {k: v for k, v in decrypt_json(s.secret).items() if k not in _secret_fields(s.kind)}
    except SecretError:
        config = {}
    return SourceOut(
        id=s.id, kind=s.kind, name=s.name, group_id=s.group_id, group_name=s.group.name if s.group else None, enabled=s.enabled, config=config,
        sensors=db.scalar(select(func.count()).select_from(Sensor).where(Sensor.source_id == s.id)) or 0,
        last_poll_at=s.last_poll_at, last_error=i18n.stored(language, s.last_error),
    )  # fmt: skip


def visible_groups(db: Session, me: Principal) -> set[int | None] | None:
    """Groups whose sources the caller may see: their own and those of their houses; None: every group."""
    if me.has("sources:manage"):
        return None
    groups: set[int | None] = {None}
    if me.group_id is not None:
        groups.add(me.group_id)
    scope = house_scope(me)
    query = select(House.group_id) if scope is None else select(House.group_id).where(House.id.in_(scope or [-1]))
    groups |= set(db.scalars(query))
    return groups


def get_source(db: Session, me: Principal, source_id: int, manage: bool = False) -> DataSource:
    s = db.get(DataSource, source_id)
    visible = visible_groups(db, me)
    if s is None or (visible is not None and s.group_id not in visible):
        raise HTTPException(404, msg("Data source not found"))
    if manage and not me.manages_group(s.group_id, "sources:manage"):
        raise HTTPException(403, msg("Only an administrator or a manager of its group can change this data source"))
    return s


@router.get("/connectors")
def list_connectors(_: Principal = Depends(current_user)) -> list[dict]:
    return [
        {"kind": k, "label": c.label, "fields": [{"name": f[0], "label": f[1], "secret": f[2], "required": f[3] if len(f) > 3 else True} for f in c.fields]}
        for k, c in CONNECTORS.items()
    ]


@router.get("/sources", response_model=list[SourceOut])
def list_sources(me: Principal = Depends(current_user), db: Session = Depends(get_db)) -> list[SourceOut]:
    query = select(DataSource).order_by(DataSource.name)
    visible = visible_groups(db, me)
    if visible is not None:
        ids = [g for g in visible if g is not None]
        query = query.where(or_(DataSource.group_id.in_(ids or [-1]), DataSource.group_id.is_(None)))
    return [source_out(db, s, me.language) for s in db.scalars(query)]


def _config(body_config: dict, kind: str, previous: dict) -> dict:
    """The connector's settings: the fields it knows, a secret left empty keeps the stored one."""
    out = {}
    for name, _label, secret, *_ in CONNECTORS[kind].fields:
        value = str(body_config.get(name) or "").strip()
        if secret and not value:
            value = previous.get(name, "")
        if value:
            out[name] = value
    return out


async def _check(kind: str, config: dict) -> dict:
    connector = make_connector(kind, config)
    try:
        return await connector.describe()
    finally:
        await connector.close()


@router.post("/sources/test")
async def test_source(body: SourceTest, me: Principal = Depends(current_user), db: Session = Depends(get_db)) -> dict:
    previous = decrypt_json(get_source(db, me, body.source_id, manage=True).secret) if body.source_id else {}
    try:
        return await _check(body.kind, _config(body.config, body.kind, previous))
    except ConnectorError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/sources", response_model=SourceOut, status_code=201)
async def create_source(body: SourceIn, request: Request, me: Principal = Depends(current_user), db: Session = Depends(get_db)) -> SourceOut:
    group_id = body.group_id if body.group_id is not None else me.group_id
    if group_id is not None and db.get(Group, group_id) is None:
        raise HTTPException(422, msg("Unknown group"))
    if not me.manages_group(group_id, "sources:manage"):
        raise HTTPException(403, msg("Only an administrator or a manager of its group can connect a data source"))
    config = _config(body.config, body.kind, {})
    try:
        await _check(body.kind, config)
    except ConnectorError as exc:
        raise HTTPException(422, str(exc)) from exc
    s = DataSource(kind=body.kind, name=body.name, group_id=group_id, enabled=body.enabled, secret=encrypt_json(config))
    db.add(s)
    db.flush()
    audit.record(db, request, "source.created", target=f"source:{s.id}", details={"name": s.name, "kind": s.kind, "group_id": group_id})
    db.commit()
    return source_out(db, s, me.language)


@router.put("/sources/{source_id}", response_model=SourceOut)
async def update_source(source_id: int, body: SourceIn, request: Request, me: Principal = Depends(current_user), db: Session = Depends(get_db)) -> SourceOut:
    s = get_source(db, me, source_id, manage=True)
    if body.group_id is not None and body.group_id != s.group_id:
        if not me.has("sources:manage"):
            raise HTTPException(403, msg("Only an administrator can move a data source to another group"))
        if db.get(Group, body.group_id) is None:
            raise HTTPException(422, msg("Unknown group"))
        s.group_id = body.group_id
    try:
        previous = decrypt_json(s.secret)
    except SecretError:
        previous = {}
    config = _config(body.config, body.kind, previous)
    if config != previous:
        try:
            await _check(body.kind, config)
        except ConnectorError as exc:
            raise HTTPException(422, str(exc)) from exc
        s.secret = encrypt_json(config)
    s.name, s.enabled, s.kind = body.name, body.enabled, body.kind
    s.last_error = None
    audit.record(db, request, "source.updated", target=f"source:{s.id}", details={"name": s.name, "enabled": s.enabled})
    db.commit()
    return source_out(db, s, me.language)


@router.delete("/sources/{source_id}", status_code=204)
def delete_source(source_id: int, request: Request, me: Principal = Depends(current_user), db: Session = Depends(get_db)) -> Response:
    s = get_source(db, me, source_id, manage=True)
    audit.record(db, request, "source.deleted", target=f"source:{s.id}", details={"name": s.name})
    db.delete(s)  # its sensors go with it; the measurements stay
    db.commit()
    return Response(status_code=204)


@router.get("/sources/{source_id}/entities")
async def source_entities(source_id: int, me: Principal = Depends(current_user), db: Session = Depends(get_db)) -> list[dict]:
    """The source's entities with a unit Watt-lanes can use (for the sensor picker)."""
    s = get_source(db, me, source_id)
    try:
        connector = make_connector(s.kind, decrypt_json(s.secret))
        try:
            entities = await connector.entities()
        finally:
            await connector.close()
    except (ConnectorError, SecretError) as exc:
        raise HTTPException(422, str(exc)) from exc
    units = {u for table in energy.UNITS.values() for u in table}
    return [vars(e) for e in entities if (e.unit or "").strip() in units]


# ── Sensors ────────────────────────────────────────────────────────────────────


def _usable_source(db: Session, me: Principal, house: House, source_id: int) -> DataSource:
    s = get_source(db, me, source_id)
    if s.group_id is not None and s.group_id != house.group_id:
        raise HTTPException(422, msg("This data source belongs to another group than the house"))
    return s


def _check_metric(device: Device, metric: str) -> None:
    if metric not in energy.KIND_METRICS[device.kind]:
        raise HTTPException(422, msg("This kind of device ({kind}) doesn't measure {metric}", kind=device.kind, metric=metric))


@router.post("/devices/{device_id}/sensors", response_model=SensorOut, status_code=201)
def add_sensor(device_id: int, body: SensorIn, request: Request, me: Principal = Depends(current_user), db: Session = Depends(get_db)) -> SensorOut:
    d = get_device(db, me, device_id, "sensors:edit")
    _usable_source(db, me, d.house, body.source_id)
    _check_metric(d, body.metric)
    if db.scalar(select(Sensor.id).where(Sensor.device_id == d.id, Sensor.metric == body.metric, Sensor.entity_id == body.entity_id)):
        raise HTTPException(409, msg("{entity} already measures this", entity=body.entity_id))
    s = Sensor(device_id=d.id, **body.model_dump())
    db.add(s)
    db.flush()
    audit.record(db, request, "sensor.created", target=f"device:{d.id}", details=body.model_dump())
    db.commit()
    db.refresh(s)
    return sensor_out(s, me.language)


@router.put("/sensors/{sensor_id}", response_model=SensorOut)
def update_sensor(sensor_id: int, body: SensorIn, request: Request, me: Principal = Depends(current_user), db: Session = Depends(get_db)) -> SensorOut:
    s = db.get(Sensor, sensor_id)
    if s is None:
        raise HTTPException(404, msg("Sensor not found"))
    d = get_device(db, me, s.device_id, "sensors:edit")
    _usable_source(db, me, d.house, body.source_id)
    _check_metric(d, body.metric)
    changed = (s.source_id, s.metric, s.entity_id) != (body.source_id, body.metric, body.entity_id)
    for k, v in body.model_dump().items():
        setattr(s, k, v)
    if changed:
        s.last_value = s.last_at = s.unit = s.last_error = None
    audit.record(db, request, "sensor.updated", target=f"device:{d.id}", details=body.model_dump())
    db.commit()
    return sensor_out(s, me.language)


@router.delete("/sensors/{sensor_id}", status_code=204)
def delete_sensor(sensor_id: int, request: Request, me: Principal = Depends(current_user), db: Session = Depends(get_db)) -> Response:
    s = db.get(Sensor, sensor_id)
    if s is None:
        raise HTTPException(404, msg("Sensor not found"))
    d = get_device(db, me, s.device_id, "sensors:edit")
    audit.record(db, request, "sensor.deleted", target=f"device:{d.id}", details={"metric": s.metric, "entity_id": s.entity_id})
    db.delete(s)
    db.commit()
    return Response(status_code=204)


# ── Import from Home Assistant's Energy dashboard ──────────────────────────────


def _power_twin(counter: str, powers: dict[str, str]) -> str | None:
    """The power sensor next to an energy counter: sensor.boiler_energy_daily → sensor.boiler_power."""
    base = counter
    for suffix in ("_energy_daily", "_energy_today", "_energy_total", "_daily_energy", "_total_energy", "_energy", "_kwh", "_daily"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
            break
    for candidate in (f"{base}_power", f"{base}_power_w", f"{base}_active_power"):
        if candidate in powers:
            return candidate
    return None


def _rates(entry: dict) -> list[str]:
    """The power sensors of an Energy dashboard entry (stat_rate, in recent Home Assistant releases)."""
    found = []
    for key, value in entry.items():
        if key == "stat_rate" and isinstance(value, str):
            found.append(value)
        elif isinstance(value, dict):
            found += _rates(value)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    found += _rates(item)
    return found


def plan_energy_import(prefs: dict, powers: dict[str, str], suggest: bool = True) -> list[dict]:
    """The devices to create (or the grid to complete) from HA's Energy dashboard: [{kind, name, sensors: [(metric, entity, invert)]}]."""
    plan: list[dict] = []
    grid: dict = {"kind": "grid", "name": None, "sensors": []}
    for source in prefs.get("energy_sources") or []:
        kind = source.get("type")
        if kind == "grid":
            imports = [source.get("stat_energy_from")] + [f.get("stat_energy_from") for f in source.get("flow_from") or []]
            exports = [source.get("stat_energy_to")] + [f.get("stat_energy_to") for f in source.get("flow_to") or []]
            grid["sensors"] += [("energy_in", e, False) for e in imports if e] + [("energy_out", e, False) for e in exports if e]
            rates = _rates(source)
            grid["sensors"] += [("power", r, False) for r in rates]
            if suggest and not rates:
                grid["sensors"] += [("power", p, False) for e in imports if e and (p := _power_twin(e, powers))]
                grid["sensors"] += [("power", p, True) for e in exports if e and (p := _power_twin(e, powers))]
        elif kind == "solar" and source.get("stat_energy_from"):
            e = source["stat_energy_from"]
            rates = _rates(source) or ([p] if suggest and (p := _power_twin(e, powers)) else [])
            plan.append(
                {
                    "kind": "production",
                    "subtype": "pv",
                    "name": powers.get(f"name:{e}") or e.split(".", 1)[-1],
                    "sensors": [("energy_in", e, False)] + [("power", r, False) for r in rates],
                }
            )
        elif kind == "battery":
            sensors = []
            if source.get("stat_energy_to"):
                sensors.append(("energy_in", source["stat_energy_to"], False))  # into the battery: charged
            if source.get("stat_energy_from"):
                sensors.append(("energy_out", source["stat_energy_from"], False))
            sensors += [("power", r, False) for r in _rates(source)]
            if sensors:
                plan.append({"kind": "battery", "subtype": None, "name": "Battery", "sensors": sensors})
    for device in prefs.get("device_consumption") or []:
        e = device.get("stat_consumption")
        if not e:
            continue
        rates = _rates(device) or ([p] if suggest and (p := _power_twin(e, powers)) else [])
        plan.append(
            {
                "kind": "consumer",
                "subtype": None,
                "name": device.get("name") or powers.get(f"name:{e}") or e.split(".", 1)[-1],
                "sensors": [("energy_in", e, False)] + [("power", r, False) for r in rates],
            }
        )
    if grid["sensors"]:
        plan.insert(0, grid)
    return plan


@router.post("/houses/{house_id}/import-energy")
async def import_energy_dashboard(house_id: int, body: EnergyImport, request: Request, me: Principal = Depends(current_user), db: Session = Depends(get_db)) -> dict:
    h = get_house(db, me, house_id, "sensors:edit")
    check_house_access(me, h.id, "house:edit")
    s = _usable_source(db, me, h, body.source_id)
    try:
        connector = make_connector(s.kind, decrypt_json(s.secret))
        try:
            prefs = await connector.energy_prefs()
            entities = await connector.entities() if body.power_suggestions else []
        finally:
            await connector.close()
    except (ConnectorError, SecretError) as exc:
        raise HTTPException(422, str(exc)) from exc
    if not prefs:
        raise HTTPException(422, msg("Home Assistant's Energy dashboard is not configured"))
    powers = {e.entity_id: e.unit or "" for e in entities if (e.unit or "") in energy.UNITS["W"]}
    powers |= {f"name:{e.entity_id}": e.name for e in entities}
    plan = plan_energy_import(prefs, powers, body.power_suggestions)
    known = {(sn.metric, sn.entity_id) for d in h.devices for sn in d.sensors}
    created_devices = created_sensors = 0
    order = max((d.sort_order for d in h.devices), default=0)
    for item in plan:
        sensors = [(m, e, inv) for m, e, inv in item["sensors"] if (m, e) not in known]
        if not sensors:
            continue
        if item["kind"] == "grid":
            device = next(d for d in h.devices if d.kind == "grid")
        else:
            order += 1
            device = Device(
                house_id=h.id,
                kind=item["kind"],
                subtype=item.get("subtype"),
                name=item["name"][:100],
                phase="3P" if item["kind"] == "production" and h.grid_type != "mono" else "L1",
                sort_order=order,
            )
            h.devices.append(device)
            created_devices += 1
        for metric, entity_id, invert in sensors:
            device.sensors.append(Sensor(source_id=s.id, metric=metric, entity_id=entity_id, invert=invert))
            known.add((metric, entity_id))
            created_sensors += 1
    audit.record(db, request, "house.energy_imported", target=f"house:{h.id}", details={"source_id": s.id, "devices": created_devices, "sensors": created_sensors})
    db.commit()
    return {"devices": created_devices, "sensors": created_sensors}


# ── Backfill from the statistics ───────────────────────────────────────────────


@router.post("/houses/{house_id}/backfill")
async def backfill(house_id: int, body: BackfillIn, request: Request, me: Principal = Depends(current_user), db: Session = Depends(get_db)) -> dict:
    h = get_house(db, me, house_id, "sensors:edit")
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    now -= timedelta(minutes=now.minute % 15)
    start = now - timedelta(days=body.days)
    recent = max(start, now - timedelta(days=10))
    by_source: dict[int, list[Sensor]] = {}
    for d in h.devices:
        for sn in d.sensors:
            by_source.setdefault(sn.source_id, []).append(sn)
    stats: dict[tuple[int, str], dict] = {}  # (source, entity) → points (5 minutes then hourly)
    errors = []
    for source_id, sensors in by_source.items():
        source = db.get(DataSource, source_id)
        if source is None:
            continue
        entities = sorted({sn.entity_id for sn in sensors})
        try:
            connector = make_connector(source.kind, decrypt_json(source.secret))
            try:
                fine = await connector.statistics(entities, recent, now, "5minute")
                coarse = await connector.statistics(entities, start, recent, "hour") if recent > start else {}
            finally:
                await connector.close()
        except (ConnectorError, SecretError) as exc:
            errors.append(f"{source.name}: {exc}")
            continue
        for e in entities:
            stats[(source_id, e)] = {"points": coarse.get(e, []) + fine.get(e, [])}
    quarters = 0
    for d in h.devices:
        metrics: dict[str, list[Sensor]] = {}
        for sn in d.sensors:
            metrics.setdefault(sn.metric, []).append(sn)
        for metric, sensors in metrics.items():
            parts = [(stats.get((sn.source_id, sn.entity_id), {}).get("points", []), sn.invert) for sn in sensors]
            if all(points for points, _inv in parts):
                quarters += timeseries.import_statistics(db, d.id, metric, parts)
    audit.record(db, request, "house.backfilled", target=f"house:{h.id}", details={"days": body.days, "quarters": quarters})
    db.commit()
    return {"quarters": quarters, "errors": errors}
