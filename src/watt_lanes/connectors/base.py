"""Connector interface. A connector reads measurements from one data source (a Home Assistant, a vendor's API)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol


class ConnectorError(Exception):
    """The source can't be reached or refused the request (message shown to the user)."""


@dataclass
class Reading:
    """The current value of one entity, as the source reports it (unit not converted)."""

    entity_id: str
    value: float | None  # None: unavailable, unknown, not a number
    unit: str | None = None
    at: datetime | None = None  # when the source last saw it change (UTC)
    error: str | None = None
    # Pushed sources: each change since the previous read, oldest first: (Unix time received, value, unit)
    history: list[tuple[float, float | None, str | None]] = field(default_factory=list)


@dataclass
class Entity:
    """An entity the source offers, for the sensor picker."""

    entity_id: str
    name: str
    unit: str | None
    device_class: str | None
    state_class: str | None
    state: str | None


@dataclass
class StatPoint:
    """A period of the source's statistics (UTC): the mean, min and max of a measurement, or a counter's change."""

    start: datetime
    seconds: int
    mean: float | None = None
    min: float | None = None
    max: float | None = None
    change: float | None = None


class Connector(Protocol):
    async def describe(self) -> dict[str, Any]:
        """Connect and return the source's identity: {"name": ..., "version": ...}."""

    async def read(self, entity_ids: list[str]) -> dict[str, Reading]: ...

    # Optional, for sources that push their changes: def watch(self, entity_ids: list[str]) -> None
    # keeps a subscription to these entities; read() then also returns the changes since the previous read.

    async def entities(self) -> list[Entity]: ...

    async def statistics(self, entity_ids: list[str], start: datetime, end: datetime, period: str) -> dict[str, list[StatPoint]]:
        """period: 5minute or hour. Units: those of the entities' statistics (see the unit of read())."""

    async def energy_prefs(self) -> dict[str, Any] | None:
        """The source's own description of the house's energy flows (HA's Energy dashboard), when it has one."""

    async def close(self) -> None: ...
