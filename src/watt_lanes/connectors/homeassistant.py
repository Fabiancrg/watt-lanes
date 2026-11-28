"""Home Assistant: the states of its sensors (REST API), its statistics and its Energy dashboard (WebSocket API),
with a long-lived access token (HA profile → Security).

- read(): the current state of each sensor; a single GET /api/states is cheaper than one call per sensor when
  many are read, so it is used above a few sensors.
- statistics(): the 5-minute (about 10 days kept) or hourly (kept forever) statistics of the sensors with a state
  class: mean/min/max of a measurement, change of a counter (resets are handled by HA).
- energy_prefs(): the grid, solar and battery sources and the individual devices of the Energy dashboard.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import aiohttp

from ..i18n import msg as _msg
from .base import ConnectorError, Entity, Reading, StatPoint

TIMEOUT = aiohttp.ClientTimeout(total=30)
BAD_STATES = {"unavailable", "unknown", "none", ""}
FEW = 8  # up to this many sensors: one request each; more: all the states at once
# The statistics' units asked for: those of the metrics (energy.METRICS)
STAT_UNITS = {"power": "W", "energy": "kWh", "voltage": "V", "electric_current": "A"}


def _float(value: Any) -> float | None:
    if value is None or str(value).strip().lower() in BAD_STATES:
        return None
    try:
        return float(str(value).replace(",", "."))
    except ValueError:
        return None


def _when(stamp: Any) -> datetime | None:
    """HA times: ISO strings with an offset, or Unix seconds / milliseconds → aware UTC datetime."""
    if stamp is None:
        return None
    if isinstance(stamp, int | float):
        return datetime.fromtimestamp(stamp / 1000 if stamp > 1e11 else stamp, UTC)
    try:
        dt = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _reading(entity_id: str, state: dict[str, Any] | None) -> Reading:
    if state is None:
        return Reading(entity_id, None, error=_msg("Home Assistant has no entity {entity}", entity=entity_id))
    attrs = state.get("attributes") or {}
    return Reading(entity_id, _float(state.get("state")), attrs.get("unit_of_measurement"), _when(state.get("last_changed") or state.get("last_updated")))


class HomeAssistantConnector:
    label = "Home Assistant"
    fields = (
        ("url", "Home Assistant URL (e.g. http://homeassistant.local:8123)", False, True),
        ("token", "Long-lived access token", True, True),
    )

    def __init__(self, config: dict[str, Any]) -> None:
        missing = [label for name, label, _secret, required in self.fields if required and not str(config.get(name) or "").strip()]
        if missing:
            raise ConnectorError(_msg("Enter: {missing}", missing=[_msg(label) for label in missing]))
        url = str(config["url"]).strip().rstrip("/")
        if url.endswith("/api"):
            url = url[:-4]
        if not url.startswith(("http://", "https://")):
            raise ConnectorError(_msg("The Home Assistant URL must start with http:// or https://"))
        self._url = url
        self._token = str(config["token"]).strip()
        self._session: aiohttp.ClientSession | None = None

    # ── HTTP ──────────────────────────────────────────────────────────────
    def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=TIMEOUT, trust_env=True)
        return self._session

    async def _get(self, path: str, missing_ok: bool = False) -> Any:
        headers = {"Authorization": f"Bearer {self._token}", "Accept": "application/json"}
        try:
            async with self._http().get(f"{self._url}/api/{path}", headers=headers) as resp:
                if resp.status == 401:
                    raise ConnectorError(_msg("Home Assistant refused the access token"))
                if resp.status == 404 and missing_ok:
                    return None
                if resp.status != 200:
                    raise ConnectorError(_msg("Home Assistant: /api/{path} answered HTTP {status}", path=path, status=resp.status))
                return await resp.json(content_type=None)
        except aiohttp.ClientError as exc:
            raise ConnectorError(_msg("Cannot reach Home Assistant at {url} ({error})", url=self._url, error=exc)) from exc
        except TimeoutError as exc:
            raise ConnectorError(_msg("Home Assistant at {url} did not answer in time", url=self._url)) from exc

    async def _ws(self, command: dict[str, Any]) -> Any:
        """One command on the WebSocket API; its result."""
        ws_url = ("wss://" if self._url.startswith("https://") else "ws://") + self._url.split("://", 1)[1] + "/api/websocket"
        try:
            async with self._http().ws_connect(ws_url, max_msg_size=64 * 1024 * 1024, heartbeat=30) as ws:
                await ws.receive_json()  # auth_required
                await ws.send_json({"type": "auth", "access_token": self._token})
                auth = await ws.receive_json()
                if auth.get("type") != "auth_ok":
                    raise ConnectorError(_msg("Home Assistant refused the access token"))
                await ws.send_json({"id": 1, **command})
                while True:
                    answer = await ws.receive_json()
                    if answer.get("id") == 1 and answer.get("type") == "result":
                        break
        except (aiohttp.ClientError, TimeoutError, TypeError, ValueError) as exc:
            raise ConnectorError(_msg("Cannot reach Home Assistant at {url} ({error})", url=self._url, error=exc)) from exc
        if not answer.get("success"):
            raise ConnectorError(_msg("Home Assistant refused {command}: {error}", command=command["type"], error=(answer.get("error") or {}).get("message", "?")))
        return answer.get("result")

    # ── Connector interface ───────────────────────────────────────────────
    async def describe(self) -> dict[str, Any]:
        config = await self._get("config")
        config = config if isinstance(config, dict) else {}
        return {"name": config.get("location_name") or "Home Assistant", "version": config.get("version")}

    async def read(self, entity_ids: list[str]) -> dict[str, Reading]:
        wanted = list(dict.fromkeys(entity_ids))
        if len(wanted) <= FEW:
            states = await asyncio.gather(*(self._get(f"states/{quote(e)}", missing_ok=True) for e in wanted))
            return {e: _reading(e, s) for e, s in zip(wanted, states, strict=True)}
        every = {s.get("entity_id"): s for s in (await self._get("states") or [])}
        return {e: _reading(e, every.get(e)) for e in wanted}

    async def entities(self) -> list[Entity]:
        out = []
        for s in await self._get("states") or []:
            entity_id = s.get("entity_id") or ""
            if not entity_id.startswith(("sensor.", "number.", "input_number.")):
                continue
            attrs = s.get("attributes") or {}
            out.append(
                Entity(entity_id, attrs.get("friendly_name") or entity_id, attrs.get("unit_of_measurement"), attrs.get("device_class"), attrs.get("state_class"), s.get("state"))
            )
        return sorted(out, key=lambda e: e.entity_id)

    async def statistics(self, entity_ids: list[str], start: datetime, end: datetime, period: str) -> dict[str, list[StatPoint]]:
        result = await self._ws({
            "type": "recorder/statistics_during_period", "statistic_ids": list(entity_ids), "period": period,
            "start_time": start.astimezone(UTC).isoformat(), "end_time": end.astimezone(UTC).isoformat(),
            "types": ["mean", "min", "max", "change"], "units": STAT_UNITS,
        })  # fmt: skip
        seconds = 300 if period == "5minute" else 3600
        out: dict[str, list[StatPoint]] = {}
        for entity_id, rows in (result or {}).items():
            points = []
            for row in rows:
                begin = _when(row.get("start"))
                if begin is None:
                    continue
                points.append(StatPoint(begin, seconds, _float(row.get("mean")), _float(row.get("min")), _float(row.get("max")), _float(row.get("change"))))
            out[entity_id] = sorted(points, key=lambda p: p.start)
        return out

    async def energy_prefs(self) -> dict[str, Any] | None:
        prefs = await self._ws({"type": "energy/get_prefs"})
        return prefs if isinstance(prefs, dict) else None

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None
