"""Pydantic request/response models."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from . import energy


def _blank_to_none(value: Any) -> Any:
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return value


# ── Houses and their devices ───────────────────────────────────────────────────


class HouseIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    group_id: int | None = None  # empty on creation: the group of who creates it
    address: str | None = Field(default=None, max_length=300)
    timezone: str = Field(default="Europe/Brussels", max_length=50)
    grid_type: Literal["mono", "tri_n", "tri"] = "mono"
    main_fuse_a: float | None = Field(default=None, gt=0, le=1000)
    price_zone: str | None = Field(default="BE", max_length=20)
    active: bool = True
    notes: str | None = None

    _strip = field_validator("name", "address", "price_zone", "notes", "group_id", "main_fuse_a", mode="before")(_blank_to_none)

    @field_validator("timezone", mode="after")
    @classmethod
    def _known_zone(cls, value: str) -> str:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown time zone {value!r}") from exc
        return value


class HouseOut(HouseIn):
    id: int
    group_name: str | None = None
    color_index: int = 0  # position among all houses (by id): a house keeps its colour for every user
    phases: list[str] = []
    devices: int = 0
    sensors: int = 0
    access: list[str] = []  # who has a role on it: "Name (Role)"
    last_sample_at: datetime | None = None


class DeviceIn(BaseModel):
    kind: Literal["grid", "production", "battery", "ev_charger", "ev", "consumer"]
    subtype: str | None = Field(default=None, max_length=30)
    name: str = Field(min_length=1, max_length=100)
    phase: Literal["L1", "L2", "L3", "3P"] = "L1"
    brand: str | None = Field(default=None, max_length=100)
    model: str | None = Field(default=None, max_length=100)
    nominal_power_w: float | None = Field(default=None, ge=0, le=1e7)
    capacity_kwh: float | None = Field(default=None, ge=0, le=10000)
    bidirectional: bool = False
    controllable: bool = False
    linked_device_id: int | None = None
    active: bool = True
    sort_order: int = 0
    notes: str | None = None

    _strip = field_validator("subtype", "name", "brand", "model", "notes", "nominal_power_w", "capacity_kwh", "linked_device_id", mode="before")(_blank_to_none)

    @model_validator(mode="after")
    def _subtype_fits(self) -> DeviceIn:
        if self.subtype and self.subtype not in energy.KINDS[self.kind][2]:
            raise ValueError(f"subtype {self.subtype!r} doesn't fit a {self.kind}")
        return self


class SensorIn(BaseModel):
    source_id: int
    metric: str
    entity_id: str = Field(min_length=3, max_length=255)
    invert: bool = False

    @field_validator("entity_id", mode="after")
    @classmethod
    def _trim(cls, value: str) -> str:
        return value.strip()

    @field_validator("metric", mode="after")
    @classmethod
    def _metric(cls, value: str) -> str:
        if value not in energy.METRICS:
            raise ValueError(f"unknown metric {value!r}")
        return value


class SensorOut(SensorIn):
    id: int
    device_id: int
    source_name: str | None = None
    unit: str | None = None
    last_value: float | None = None
    last_at: datetime | None = None
    last_error: str | None = None


class DeviceOut(DeviceIn):
    id: int
    house_id: int
    sensors: list[SensorOut] = []


class SourceIn(BaseModel):
    kind: Literal["homeassistant"] = "homeassistant"
    name: str = Field(min_length=1, max_length=100)
    group_id: int | None = None
    enabled: bool = True
    config: dict[str, Any] = {}  # the connector's fields; a secret left empty on update: unchanged

    _strip = field_validator("name", "group_id", mode="before")(_blank_to_none)


class SourceOut(BaseModel):
    id: int
    kind: str
    name: str
    group_id: int | None
    group_name: str | None = None
    enabled: bool
    config: dict[str, Any] = {}  # without the secrets
    sensors: int = 0
    last_poll_at: datetime | None = None
    last_error: str | None = None


class SourceTest(BaseModel):
    kind: Literal["homeassistant"] = "homeassistant"
    source_id: int | None = None  # its stored secrets fill what is left empty
    config: dict[str, Any] = {}


class BackfillIn(BaseModel):
    days: int = Field(default=10, ge=1, le=3660)  # 5-minute statistics for the last 10 days, hourly before


class EnergyImport(BaseModel):
    source_id: int
    power_suggestions: bool = True  # also look for a power sensor next to each energy counter


# ── Tariffs ────────────────────────────────────────────────────────────────────


class TouPeriod(BaseModel):
    name: str = Field(min_length=1, max_length=50)
    days: list[int] = Field(default=[0, 1, 2, 3, 4, 5, 6])  # 0 = Monday
    start: str = Field(pattern=r"^\d{1,2}:\d{2}$")
    end: str = Field(pattern=r"^\d{1,2}:\d{2}$")
    import_: float | None = Field(default=None, alias="import", ge=-5, le=10)
    export: float | None = Field(default=None, ge=-5, le=10)

    model_config = {"populate_by_name": True}


class TariffIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    kind: Literal["fixed", "tou", "dynamic"] = "fixed"
    valid_from: date
    valid_to: date | None = None
    import_price: float | None = Field(default=None, ge=-5, le=10)
    export_price: float | None = Field(default=None, ge=-5, le=10)
    import_factor: float = Field(default=1.0, ge=0, le=10)
    export_factor: float = Field(default=1.0, ge=0, le=10)
    periods: list[TouPeriod] = Field(default=[], max_length=20)
    fixed_per_month: float | None = Field(default=None, ge=0, le=10000)
    capacity_price: float | None = Field(default=None, ge=0, le=10000)
    capacity_min_kw: float | None = Field(default=None, ge=0, le=1000)
    notes: str | None = None

    _strip = field_validator("name", "notes", "valid_to", "import_price", "export_price", "fixed_per_month", "capacity_price", "capacity_min_kw", mode="before")(_blank_to_none)

    @model_validator(mode="after")
    def _check(self) -> TariffIn:
        if self.valid_to and self.valid_to < self.valid_from:
            raise ValueError("the end date is before the start date")
        if self.kind == "fixed" and self.import_price is None:
            raise ValueError("a fixed tariff needs an import price")
        if self.kind == "tou" and not self.periods and self.import_price is None:
            raise ValueError("a time-of-use tariff needs periods or a default import price")
        return self


class TariffOut(TariffIn):
    id: int
    house_id: int


class PriceDownload(BaseModel):
    zone: str = Field(min_length=2, max_length=20)
    start: date
    end: date


# ── Users, roles, tokens, sign-in ──────────────────────────────────────────────


class HouseGrantIO(BaseModel):
    house_id: int
    role_id: int


class UserIn(BaseModel):
    username: str = Field(min_length=2, max_length=50, pattern=r"^[A-Za-z0-9._@-]+$")
    full_name: str | None = Field(default=None, max_length=100)
    email: str | None = Field(default=None, max_length=200)
    role_id: int | None = None  # global role (None: no global permission, only the houses below)
    active: bool = True
    grants: list[HouseGrantIO] = []  # a role on each house
    password: str | None = Field(default=None, max_length=200)  # empty on update: unchanged; may stay empty for single sign-on users
    group_id: int | None = None  # empty on creation: the group of who creates the user
    group_manager: bool = False  # manages the houses and members of the group (set by administrators)

    _strip = field_validator("full_name", "email", "password", "role_id", "group_id", mode="before")(_blank_to_none)

    @field_validator("username", mode="after")
    @classmethod
    def _lower(cls, value: str) -> str:
        return value.strip().lower()


class UserOut(BaseModel):
    id: int
    username: str
    full_name: str | None
    email: str | None
    role_id: int | None
    role_name: str | None
    active: bool
    grants: list[HouseGrantIO] = []
    has_password: bool
    sso: bool  # linked to a single sign-on account
    created_at: datetime
    last_login: datetime | None
    group_id: int | None = None
    group_name: str | None = None
    group_manager: bool = False
    language: str | None = None  # of the interface; empty: the browser's


class Me(UserOut):
    display_name: str
    permissions: list[str]  # global permissions
    all_houses: list[str]  # house permissions on every house
    house_permissions: dict[int, list[str]]  # house permissions per house
    via_token: bool = False
    manages_group: bool = False  # a group manager: adds houses and members to their group


class RoleIn(BaseModel):
    name: str = Field(min_length=1, max_length=50)
    description: str | None = Field(default=None, max_length=300)
    permissions: list[str] = Field(default=[], max_length=50)
    all_houses: bool = False

    _strip = field_validator("name", "description", mode="before")(_blank_to_none)


class RoleOut(RoleIn):
    id: int
    builtin: bool
    users: int = 0  # users with this global role
    house_grants: int = 0  # house roles given with it


class TokenIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=300)
    role_id: int | None = None  # the access of this role…
    permissions: list[str] = Field(default=[], max_length=50)  # …or these permissions
    house_ids: list[int] | None = None  # None: all houses
    expires_days: int | None = Field(default=None, ge=1, le=3650)  # on creation; None: never

    _strip = field_validator("description", mode="before")(_blank_to_none)


class TokenUpdate(BaseModel):
    """Change a token's access without changing its secret."""

    name: str = Field(min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=300)
    role_id: int | None = None
    permissions: list[str] = Field(default=[], max_length=50)
    house_ids: list[int] | None = None

    _strip = field_validator("description", mode="before")(_blank_to_none)


class TokenOut(BaseModel):
    id: int
    name: str
    description: str | None
    prefix: str
    role_id: int | None
    role_name: str | None
    permissions: list[str]  # the effective permissions (the role's, or the chosen ones)
    house_ids: list[int] | None
    created_by: str
    created_at: datetime
    expires_at: datetime | None
    last_used_at: datetime | None
    revoked: bool


class TokenCreated(TokenOut):
    token: str  # shown once


class SessionInfo(BaseModel):
    id: str
    created_at: datetime
    last_seen_at: datetime | None
    expires_at: datetime
    ip: str | None
    user_agent: str | None
    method: str | None
    current: bool


class LoginIn(BaseModel):
    username: str = Field(max_length=50)
    password: str = Field(max_length=200)


class SetupIn(BaseModel):
    username: str = Field(min_length=2, max_length=50, pattern=r"^[A-Za-z0-9._@-]+$")
    full_name: str | None = Field(default=None, max_length=100)
    password: str = Field(max_length=200)


class PasswordChange(BaseModel):
    current_password: str = Field(max_length=200)
    new_password: str = Field(max_length=200)


class GroupIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    max_members: int = Field(default=5, ge=1, le=1000)
    notes: str | None = None

    _strip = field_validator("name", "notes", mode="before")(_blank_to_none)


class GroupOut(GroupIn):
    id: int
    members: int = 0  # active members
    managers: list[str] = []
    houses: int = 0
    sources: int = 0
