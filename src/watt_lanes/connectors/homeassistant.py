"""Home Assistant: the states of its sensors (REST API), its statistics and its Energy dashboard (WebSocket API),
with a long-lived access token (HA profile → Security).

- watch(): a WebSocket subscription to the sensors' changes (subscribe_entities): Home Assistant pushes every
  change as it happens; reconnected with a growing delay when the connection drops.
- read(): the current state of each sensor. While the subscription is live: from memory, with the changes since the
  previous read (Reading.history). Otherwise from the REST API: a single GET /api/states is cheaper than one call
  per sensor when many are read, so it is used above a few sensors.
- statistics(): the 5-minute (about 10 days kept) or hourly (kept forever) statistics of the sensors with a state
  class: mean/min/max of a measurement, change of a counter (resets are handled by HA).
- energy_prefs(): the grid, solar and battery sources and the individual devices of the Energy dashboard.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import aiohttp

from ..i18n import msg as _msg
from .base import ConnectorError, Entity, Reading, StatPoint

logger = logging.getLogger(__name__)
TIMEOUT = aiohttp.ClientTimeout(total=30)
RECONNECT_SECONDS = (2, 5, 15, 30, 60)  # waits before reconnecting the subscription, then 60 s
HISTORY_MAX = 5000  # changes kept per sensor between two reads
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
        # The subscription: the sensors watched, their states as pushed, and their changes since the last read
        self._watched: frozenset[str] = frozenset()
        self._task: asyncio.Task[None] | None = None
        self._live: dict[str, dict[str, Any]] = {}
        self._history: dict[str, list[tuple[float, float | None, str | None]]] = {}
        self._live_ready = False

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

    def _ws_url(self) -> str:
        return ("wss://" if self._url.startswith("https://") else "ws://") + self._url.split("://", 1)[1] + "/api/websocket"

    async def _auth(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        await ws.receive_json()  # auth_required
        await ws.send_json({"type": "auth", "access_token": self._token})
        auth = await ws.receive_json()
        if auth.get("type") != "auth_ok":
            raise ConnectorError(_msg("Home Assistant refused the access token"))

    async def _ws(self, command: dict[str, Any]) -> Any:
        """One command on the WebSocket API; its result."""
        try:
            async with self._http().ws_connect(self._ws_url(), max_msg_size=64 * 1024 * 1024, heartbeat=30) as ws:
                await self._auth(ws)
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

    # ── Push: the subscription ────────────────────────────────────────────
    def watch(self, entity_ids: list[str]) -> None:
        """Keep a subscription to these sensors' changes (started again when the list changes)."""
        wanted = frozenset(entity_ids)
        if wanted == self._watched and self._task is not None and not self._task.done():
            return
        self._stop_watching()
        self._watched = wanted
        if wanted:
            self._task = asyncio.create_task(self._subscription(sorted(wanted)), name=f"Home Assistant subscription {self._url}")

    def _stop_watching(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None
        self._watched = frozenset()
        self._dropped()

    def _dropped(self) -> None:
        """The subscription is down: read() goes back to the REST API until it is up again."""
        self._live_ready = False
        self._live.clear()
        self._history.clear()

    async def _subscription(self, entity_ids: list[str]) -> None:
        failures, last_problem = 0, None
        while True:
            try:
                await self._listen(entity_ids)
                problem = "the connection was closed"
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # whatever the cause, try again later (read() polls meanwhile)
                problem = str(exc) or type(exc).__name__
            if self._live_ready:
                failures = 0  # it worked for a while: start the delays again
            self._dropped()
            if problem != last_problem:
                logger.warning("Home Assistant subscription at %s: %s; polling until it is back", self._url, problem)
                last_problem = problem
            await asyncio.sleep(RECONNECT_SECONDS[min(failures, len(RECONNECT_SECONDS) - 1)])
            failures += 1

    async def _listen(self, entity_ids: list[str]) -> None:
        """Subscribe and apply the pushed changes until the connection ends."""
        async with self._http().ws_connect(self._ws_url(), max_msg_size=64 * 1024 * 1024, heartbeat=30) as ws:
            await self._auth(ws)
            await ws.send_json({"id": 1, "type": "subscribe_entities", "entity_ids": entity_ids})
            async for message in ws:
                if message.type != aiohttp.WSMsgType.TEXT:
                    break
                data = json.loads(message.data)
                for m in data if isinstance(data, list) else [data]:
                    if m.get("id") != 1:
                        continue
                    if m.get("type") == "result" and not m.get("success"):
                        raise ConnectorError(_msg("Home Assistant refused {command}: {error}", command="subscribe_entities", error=(m.get("error") or {}).get("message", "?")))
                    if m.get("type") == "event":
                        self._apply(m.get("event") or {}, time.time())

    def _apply(self, event: dict[str, Any], now: float) -> None:
        """A pushed event (compressed states): a = whole states, c = changes (+ set, - removed attributes), r = removed."""
        for entity_id, state in (event.get("a") or {}).items():
            self._live[entity_id] = {"s": state.get("s"), "a": dict(state.get("a") or {}), "lc": state.get("lc"), "lu": state.get("lu")}
            self._record(entity_id, now)
        for entity_id, diff in (event.get("c") or {}).items():
            state = self._live.setdefault(entity_id, {"s": None, "a": {}, "lc": None, "lu": None})
            plus = diff.get("+") or {}
            for key in ("s", "lc", "lu"):
                if key in plus:
                    state[key] = plus[key]
            state["a"].update(plus.get("a") or {})
            for key in (diff.get("-") or {}).get("a") or []:
                state["a"].pop(key, None)
            self._record(entity_id, now)
        for entity_id in event.get("r") or []:
            self._live.pop(entity_id, None)
            self._record(entity_id, now)
        if "a" in event:
            self._live_ready = True  # the first event holds every watched state

    def _live_reading(self, entity_id: str) -> Reading:
        state = self._live.get(entity_id)
        if state is None:
            return _reading(entity_id, None)
        return Reading(entity_id, _float(state["s"]), state["a"].get("unit_of_measurement"), _when(state["lc"] or state["lu"]))

    def _record(self, entity_id: str, now: float) -> None:
        r = self._live_reading(entity_id)
        changes = self._history.setdefault(entity_id, [])
        changes.append((now, r.value, r.unit))
        del changes[:-HISTORY_MAX]

    # ── Connector interface ───────────────────────────────────────────────
    async def describe(self) -> dict[str, Any]:
        config = await self._get("config")
        config = config if isinstance(config, dict) else {}
        return {"name": config.get("location_name") or "Home Assistant", "version": config.get("version")}

    async def read(self, entity_ids: list[str]) -> dict[str, Reading]:
        wanted = list(dict.fromkeys(entity_ids))
        if self._live_ready and self._watched.issuperset(wanted):
            out = {}
            for e in wanted:
                out[e] = self._live_reading(e)
                out[e].history = self._history.pop(e, [])
            return out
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
        task = self._task
        self._stop_watching()
        if task is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if self._session is not None:
            await self._session.close()
            self._session = None
