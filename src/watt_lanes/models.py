"""ORM models: houses, their devices (grid connection, production, batteries, EVs and chargers, consumers),
where their measurements come from (data sources, sensors), the measurements themselves, and their tariffs."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime

from sqlalchemy import Boolean, Date, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base


def _now() -> datetime:
    return datetime.now(UTC)


class Role(Base):
    """A named set of permissions (see permissions.py). As a user's global role it gives its app-wide
    permissions, and its house permissions on every house when all_houses is set; given on one house
    (HouseGrant), only its house permissions apply, on that house."""

    __tablename__ = "roles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(50), unique=True)
    description: Mapped[str | None] = mapped_column(String(300))
    permissions: Mapped[str] = mapped_column(Text, default="[]")  # JSON list, wildcards "*" and "house:*"
    all_houses: Mapped[bool] = mapped_column(Boolean, default=False)
    builtin: Mapped[bool] = mapped_column(Boolean, default=False)  # created by the app (can't be deleted)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    @property
    def permission_set(self) -> set[str]:
        try:
            return set(json.loads(self.permissions or "[]"))
        except ValueError:
            return set()


class Group(Base):
    """Who shares houses: a family, an installer and their customers, a company. Its houses and members are
    managed by its group managers (User.group_manager); administrators manage every group."""

    __tablename__ = "groups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    max_members: Mapped[int] = mapped_column(Integer, default=5)  # set by an administrator
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    houses: Mapped[list[House]] = relationship(back_populates="group")
    members: Mapped[list[User]] = relationship(back_populates="group")


class HouseGrant(Base):
    """A user's role on one house."""

    __tablename__ = "user_houses"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    house_id: Mapped[int] = mapped_column(ForeignKey("houses.id", ondelete="CASCADE"), primary_key=True)
    role_id: Mapped[int | None] = mapped_column(ForeignKey("roles.id", ondelete="CASCADE"))

    user: Mapped[User] = relationship(back_populates="grants")
    house: Mapped[House] = relationship(back_populates="grants")
    role: Mapped[Role | None] = relationship()


class House(Base):
    """A connection to the grid and what is behind it. grid_type (see energy.GRID_TYPES): mono (230 V, 1 phase + N),
    tri_n (3 × 400 V + N: four wires, loads between a phase and the neutral) or tri (3 × 230 V, no neutral)."""

    __tablename__ = "houses"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100))  # unique in its group
    group_id: Mapped[int | None] = mapped_column(ForeignKey("groups.id", ondelete="RESTRICT"), index=True)
    address: Mapped[str | None] = mapped_column(String(300))
    timezone: Mapped[str] = mapped_column(String(50), default="Europe/Brussels")  # days, tariff hours and months are local
    grid_type: Mapped[str] = mapped_column(String(10), default="mono")
    main_fuse_a: Mapped[float | None] = mapped_column(Float)  # the main breaker (A per phase): the limit drawn on the phase charts
    price_zone: Mapped[str | None] = mapped_column(String(20), default="BE")  # day-ahead market zone of its dynamic tariffs
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)

    group: Mapped[Group | None] = relationship(back_populates="houses")
    grants: Mapped[list[HouseGrant]] = relationship(back_populates="house", cascade="all, delete-orphan")
    devices: Mapped[list[Device]] = relationship(back_populates="house", cascade="all, delete-orphan", order_by="Device.sort_order, Device.id")
    tariffs: Mapped[list[Tariff]] = relationship(back_populates="house", cascade="all, delete-orphan", order_by="Tariff.valid_from")


class Device(Base):
    """Something behind the meter that is measured. kind (see energy.KINDS): grid (the connection, one per house),
    production, battery, ev_charger, ev (a car: its battery level), consumer. phase: where it is connected
    (L1, L2, L3, or 3P for a three-phase device). Power follows one sign convention per kind (energy.py)."""

    __tablename__ = "devices"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    house_id: Mapped[int] = mapped_column(ForeignKey("houses.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(20))
    subtype: Mapped[str | None] = mapped_column(String(30))  # pv, wind, heat_pump, boiler…
    name: Mapped[str] = mapped_column(String(100))
    phase: Mapped[str] = mapped_column(String(3), default="L1")
    brand: Mapped[str | None] = mapped_column(String(100))
    model: Mapped[str | None] = mapped_column(String(100))
    nominal_power_w: Mapped[float | None] = mapped_column(Float)  # peak power of the panels, inverter, charger, battery…
    capacity_kwh: Mapped[float | None] = mapped_column(Float)  # usable capacity of a battery or a car
    bidirectional: Mapped[bool] = mapped_column(Boolean, default=False)  # a charger that can give back (V2H / V2G)
    controllable: Mapped[bool] = mapped_column(Boolean, default=False)  # the optimizer may act on it (later)
    linked_device_id: Mapped[int | None] = mapped_column(ForeignKey("devices.id", ondelete="SET NULL"))  # a car's usual charger
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)

    house: Mapped[House] = relationship(back_populates="devices")
    sensors: Mapped[list[Sensor]] = relationship(back_populates="device", cascade="all, delete-orphan", order_by="Sensor.metric, Sensor.id")


class DataSource(Base):
    """Where measurements are read: a Home Assistant (connectors/), later vendor APIs. It belongs to a group, and
    the sensors of every house of the group may come from it (one Home Assistant often watches several houses)."""

    __tablename__ = "data_sources"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    group_id: Mapped[int | None] = mapped_column(ForeignKey("groups.id", ondelete="RESTRICT"), index=True)
    kind: Mapped[str] = mapped_column(String(30))  # homeassistant
    name: Mapped[str] = mapped_column(String(100))
    secret: Mapped[str | None] = mapped_column(Text)  # encrypted JSON (secretbox): URL, token…
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_poll_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)

    group: Mapped[Group | None] = relationship()


class Sensor(Base):
    """One measurement of a device read from a data source (e.g. an HA entity). Several sensors of the same metric
    add up (invert: subtracted), e.g. a P1 meter's import power minus its export power, or its day and night counters."""

    __tablename__ = "sensors"
    __table_args__ = (UniqueConstraint("device_id", "metric", "entity_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id", ondelete="CASCADE"), index=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("data_sources.id", ondelete="CASCADE"), index=True)
    metric: Mapped[str] = mapped_column(String(20))  # energy.METRICS
    entity_id: Mapped[str] = mapped_column(String(255))
    invert: Mapped[bool] = mapped_column(Boolean, default=False)
    unit: Mapped[str | None] = mapped_column(String(20))  # as reported by the source
    last_value: Mapped[float | None] = mapped_column(Float)  # in the metric's unit (W, kWh, V, A, %)
    last_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)

    device: Mapped[Device] = relationship(back_populates="sensors")
    source: Mapped[DataSource] = relationship()


class Sample(Base):
    """A device's metric over one minute: the average for power, voltage and current; the last reading for
    counters (kWh) and levels (%). ts: Unix time of the minute's start (UTC). Kept CONFIG.raw_retention_days."""

    __tablename__ = "samples"
    __table_args__ = {"sqlite_with_rowid": False}

    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id", ondelete="CASCADE"), primary_key=True)
    metric: Mapped[str] = mapped_column(String(20), primary_key=True)
    ts: Mapped[int] = mapped_column(Integer, primary_key=True)
    value: Mapped[float] = mapped_column(Float)


class Rollup(Base):
    """A device's metric over a quarter of an hour (ts: Unix time of its start), kept forever. pos_wh / neg_wh:
    energy of the positive and negative power (e.g. grid import and export), or a counter's increase."""

    __tablename__ = "rollups"
    __table_args__ = {"sqlite_with_rowid": False}

    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id", ondelete="CASCADE"), primary_key=True)
    metric: Mapped[str] = mapped_column(String(20), primary_key=True)
    ts: Mapped[int] = mapped_column(Integer, primary_key=True)
    avg: Mapped[float | None] = mapped_column(Float)
    min: Mapped[float | None] = mapped_column(Float)
    max: Mapped[float | None] = mapped_column(Float)
    last: Mapped[float | None] = mapped_column(Float)
    pos_wh: Mapped[float] = mapped_column(Float, default=0.0)
    neg_wh: Mapped[float] = mapped_column(Float, default=0.0)
    n: Mapped[int] = mapped_column(Integer, default=0)  # minutes measured (a quarter imported from statistics: 15)


class Tariff(Base):
    """A house's electricity contract over a period. kind (tariffs.KINDS): fixed (one price), tou (prices by
    time of day, `periods`), dynamic (the day-ahead market price × factor + adder). Prices per kWh, all in
    (energy, grid fees, taxes); the capacity price applies to the month's highest quarter-hour average."""

    __tablename__ = "tariffs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    house_id: Mapped[int] = mapped_column(ForeignKey("houses.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(100))  # e.g. the supplier and product
    kind: Mapped[str] = mapped_column(String(10), default="fixed")
    valid_from: Mapped[date] = mapped_column(Date, index=True)
    valid_to: Mapped[date | None] = mapped_column(Date)  # inclusive; empty: until further notice
    import_price: Mapped[float | None] = mapped_column(Float)  # fixed: the price; tou: outside the periods; dynamic: the adder
    export_price: Mapped[float | None] = mapped_column(Float)  # what injection pays (the same three meanings)
    import_factor: Mapped[float] = mapped_column(Float, default=1.0)  # dynamic: × the market price
    export_factor: Mapped[float] = mapped_column(Float, default=1.0)
    periods: Mapped[str | None] = mapped_column(Text)  # tou: JSON [{"name", "days": [0-6], "start": "07:00", "end": "22:00", "import", "export"}]
    fixed_per_month: Mapped[float | None] = mapped_column(Float)  # subscription, meter rental…
    capacity_price: Mapped[float | None] = mapped_column(Float)  # per kW per year, on the monthly peak
    capacity_min_kw: Mapped[float | None] = mapped_column(Float)  # the peak billed is at least this (2.5 kW in Flanders)
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)

    house: Mapped[House] = relationship(back_populates="tariffs")

    @property
    def period_list(self) -> list[dict]:
        try:
            return list(json.loads(self.periods or "[]"))
        except ValueError:
            return []


class MarketPrice(Base):
    """The day-ahead market price of a zone (EUR/MWh) from ts (Unix time) for `seconds` (900 or 3600)."""

    __tablename__ = "market_prices"
    __table_args__ = {"sqlite_with_rowid": False}

    zone: Mapped[str] = mapped_column(String(20), primary_key=True)
    ts: Mapped[int] = mapped_column(Integer, primary_key=True)
    seconds: Mapped[int] = mapped_column(Integer, default=900)
    price: Mapped[float] = mapped_column(Float)
    source: Mapped[str | None] = mapped_column(String(30))


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(50), unique=True)  # stored lower case
    full_name: Mapped[str | None] = mapped_column(String(100))
    email: Mapped[str | None] = mapped_column(String(200))
    role_id: Mapped[int | None] = mapped_column(ForeignKey("roles.id", ondelete="SET NULL"))
    password_hash: Mapped[str] = mapped_column(String(300))  # "!" = no local password (single sign-on only)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    last_login: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Single sign-on (OpenID Connect): the account at the identity provider
    oidc_issuer: Mapped[str | None] = mapped_column(String(300))
    oidc_subject: Mapped[str | None] = mapped_column(String(300), index=True)
    # The group the user belongs to; a group manager has every house permission on the houses of the group,
    # and manages its houses and members
    group_id: Mapped[int | None] = mapped_column(ForeignKey("groups.id", ondelete="SET NULL"), index=True)
    group_manager: Mapped[bool] = mapped_column(Boolean, default=False)
    language: Mapped[str | None] = mapped_column(String(5))  # of the interface and of their e-mails (i18n.LANGUAGES); empty: the browser's

    role: Mapped[Role | None] = relationship()
    group: Mapped[Group | None] = relationship(back_populates="members")
    grants: Mapped[list[HouseGrant]] = relationship(back_populates="user", cascade="all, delete-orphan")

    @property
    def has_password(self) -> bool:
        return bool(self.password_hash) and self.password_hash != "!"


class AuthSession(Base):
    """A signed-in browser. The cookie holds a random token; only its SHA-256 is stored."""

    __tablename__ = "auth_sessions"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ip: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(String(300))
    method: Mapped[str | None] = mapped_column(String(20))  # password | sso

    user: Mapped[User] = relationship()


class ApiToken(Base):
    """An API token (Authorization: Bearer wl_…), managed in Settings → API tokens. It has its own access:
    a role, or chosen permissions, on all houses or on chosen houses. user_id is who created it (it stops working
    when that user is disabled; what it changes is recorded in their name)."""

    __tablename__ = "api_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    prefix: Mapped[str] = mapped_column(String(16))  # shown to recognise the token
    description: Mapped[str | None] = mapped_column(String(300))
    role_id: Mapped[int | None] = mapped_column(ForeignKey("roles.id", ondelete="SET NULL"))  # access of a role…
    permissions: Mapped[str] = mapped_column(Text, default="[]")  # …or these permissions (JSON list), when no role
    house_ids: Mapped[str | None] = mapped_column(Text)  # JSON list of the houses it may access; NULL: all houses
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)

    user: Mapped[User] = relationship()
    role: Mapped[Role | None] = relationship()

    @property
    def permission_set(self) -> set[str]:
        if self.role is not None:
            return self.role.permission_set
        try:
            return set(json.loads(self.permissions or "[]"))
        except ValueError:
            return set()

    @property
    def house_list(self) -> list[int] | None:
        try:
            return None if self.house_ids is None else [int(c) for c in json.loads(self.house_ids)]
        except ValueError:
            return []


class SignupRequest(Base):
    """Someone asking for a group of their own: they confirm their e-mail address, then an administrator
    approves (the group and its first manager are created) or rejects."""

    __tablename__ = "signup_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    full_name: Mapped[str] = mapped_column(String(100))
    email: Mapped[str] = mapped_column(String(200), index=True)  # stored lower case
    group_name: Mapped[str] = mapped_column(String(100))  # the name wished for the group
    message: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="unverified")  # unverified | pending | approved | rejected
    token_hash: Mapped[str | None] = mapped_column(String(64), index=True)  # of the e-mail verification link
    ip: Mapped[str | None] = mapped_column(String(64))
    language: Mapped[str | None] = mapped_column(String(5))  # of the page the request was made on: its e-mails follow
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_by: Mapped[str | None] = mapped_column(String(100))
    user_id: Mapped[int | None] = mapped_column(Integer)  # the account created on approval


class Invitation(Base):
    """A link sent by e-mail to join a group: to a new member (they choose a username and a password), or to
    the account just created for an approved sign-up request (user_id: they only set a password)."""

    __tablename__ = "invitations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("groups.id", ondelete="CASCADE"), index=True)
    email: Mapped[str] = mapped_column(String(200))
    full_name: Mapped[str | None] = mapped_column(String(100))
    grants: Mapped[str | None] = mapped_column(Text)  # JSON [{"house_id": 1, "role_id": 2}]: the member's roles on the group's houses
    token_hash: Mapped[str] = mapped_column(String(64), index=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    invited_by: Mapped[str | None] = mapped_column(String(100))
    language: Mapped[str | None] = mapped_column(String(5))  # of its e-mail: the inviter's, or the requester's
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    group: Mapped[Group] = relationship()


class AuditEvent(Base):
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, index=True)
    user_id: Mapped[int | None] = mapped_column(Integer, index=True)  # no foreign key: the log outlives users
    username: Mapped[str | None] = mapped_column(String(100))
    action: Mapped[str] = mapped_column(String(50), index=True)
    target: Mapped[str | None] = mapped_column(String(200))  # e.g. "user:3", "house:1"
    details: Mapped[str | None] = mapped_column(Text)  # JSON
    ip: Mapped[str | None] = mapped_column(String(64))


class Setting(Base):
    """Application settings as JSON values (e.g. creg_region)."""

    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(50), primary_key=True)
    value: Mapped[str] = mapped_column(Text)  # JSON
