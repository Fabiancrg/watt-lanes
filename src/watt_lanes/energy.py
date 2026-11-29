"""The vocabulary of a house's electricity: grid types, device kinds, metrics, units and sign conventions,
and the balance of a house (who produces, who consumes, on which phase).

Sign conventions (what a stored power means, whatever the source reports: a sensor's `invert` fixes it):

- grid: > 0 imported from the grid, < 0 exported (injected);
- production: > 0 produced;
- battery: > 0 charging, < 0 discharging;
- ev_charger: > 0 charging the car, < 0 giving back to the house (V2H / V2G);
- consumer: > 0 consumed;
- ev: a car only has a battery level (soc); its power is that of its charger.

So the house's load (everything consumed, the cars included, the battery excluded) is
grid + production − battery, and what no consumer measures is that load − chargers − consumers.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

PHASES = ("L1", "L2", "L3")

# code: (label, number of phases, phase voltage)
GRID_TYPES: dict[str, tuple[str, int, float]] = {
    "mono": ("Single phase 230 V", 1, 230.0),
    "tri_n": ("Three phases 3 × 400 V + N", 3, 230.0),
    "tri": ("Three phases 3 × 230 V (no neutral)", 3, 133.0),  # phase-to-"star point" voltage: 230 / √3
}

# code: (label, icon, subtypes)
KINDS: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "grid": ("Grid connection", "🔌", ()),
    "production": ("Production", "☀", ("pv", "wind", "chp", "other")),
    "battery": ("Battery", "🔋", ()),
    "ev_charger": ("EV charger", "🚗", ()),
    "ev": ("Electric car", "🚙", ()),
    "consumer": ("Consumer", "💡", ("heat_pump", "boiler", "hvac", "cooking", "appliance", "lighting", "other")),
}
SUBTYPES: dict[str, str] = {
    "pv": "Solar panels",
    "wind": "Wind turbine",
    "chp": "Cogeneration",
    "heat_pump": "Heat pump",
    "boiler": "Water heater",
    "hvac": "Air conditioning",
    "cooking": "Cooking",
    "appliance": "Appliance",
    "lighting": "Lighting",
    "other": "Other",
}

# code: (label, unit, kind of value). "power": averaged; "counter": an increasing kWh meter; "level": last value
METRICS: dict[str, tuple[str, str, str]] = {
    "power": ("Power", "W", "power"),
    "power_l1": ("Power L1", "W", "power"),
    "power_l2": ("Power L2", "W", "power"),
    "power_l3": ("Power L3", "W", "power"),
    "energy_in": ("Energy counter in", "kWh", "counter"),
    "energy_out": ("Energy counter out", "kWh", "counter"),
    "voltage_l1": ("Voltage L1", "V", "power"),
    "voltage_l2": ("Voltage L2", "V", "power"),
    "voltage_l3": ("Voltage L3", "V", "power"),
    "current_l1": ("Current L1", "A", "power"),
    "current_l2": ("Current L2", "A", "power"),
    "current_l3": ("Current L3", "A", "power"),
    "soc": ("Battery level", "%", "level"),
}
POWER_METRICS = ("power", "power_l1", "power_l2", "power_l3")

# What each kind may measure, and what its counters mean
KIND_METRICS: dict[str, tuple[str, ...]] = {
    "grid": tuple(METRICS),
    "production": ("power", "power_l1", "power_l2", "power_l3", "energy_in", "voltage_l1", "voltage_l2", "voltage_l3", "current_l1", "current_l2", "current_l3"),
    "battery": ("power", "power_l1", "power_l2", "power_l3", "energy_in", "energy_out", "soc"),
    "ev_charger": ("power", "power_l1", "power_l2", "power_l3", "energy_in", "energy_out", "current_l1", "current_l2", "current_l3", "soc"),
    "ev": ("soc", "power"),
    "consumer": ("power", "power_l1", "power_l2", "power_l3", "energy_in", "current_l1", "current_l2", "current_l3"),
}
# The meaning of power > 0 and of the counters, per kind (shown in the sensor form)
CONVENTIONS: dict[str, dict[str, str]] = {
    "grid": {"power": "positive when you import from the grid, negative when you export to it", "energy_in": "Imported (all tariff counters add up)", "energy_out": "Exported"},
    "production": {"power": "always positive while it produces", "energy_in": "Produced"},
    "battery": {"power": "positive while it charges, negative while it discharges", "energy_in": "Charged", "energy_out": "Discharged"},
    "ev_charger": {"power": "positive while it charges the car, negative while it gives back to the house", "energy_in": "Charged", "energy_out": "Given back"},
    "ev": {"power": "positive while it charges"},
    "consumer": {"power": "positive while it consumes", "energy_in": "Consumed"},
}
# When a power sensor must be inverted, per kind (shown next to the "Inverted" box)
INVERT_HINTS: dict[str, str] = {
    "grid": (
        "Tick it if your meter shows a negative power while you import (e.g. at night), "
        "or for a sensor that only measures the export: it is then subtracted from the import sensor."
    ),
    "production": "The production is always positive here. Tick it if your inverter reports it as a negative number.",
    "battery": "Tick it if your battery shows a negative power while it charges.",
    "ev_charger": "Tick it if your charger shows a negative power while it charges the car.",
    "ev": "Tick it if the car shows a negative power while it charges.",
    "consumer": "Tick it if the device reports its consumption as a negative number.",
}
# What a recorded power means, per kind: (> 0, < 0). None: a negative power is unexpected (likely to be inverted)
POWER_MEANINGS: dict[str, tuple[str, str | None]] = {
    "grid": ("importing from the grid", "exporting to the grid"),
    "production": ("producing", None),
    "battery": ("charging", "discharging"),
    "ev_charger": ("charging the car", "giving back to the house"),
    "ev": ("charging", None),
    "consumer": ("consuming", None),
}

# Units accepted from a source, and the factor to the metric's unit
UNITS: dict[str, dict[str, float]] = {
    "W": {"W": 1.0, "kW": 1000.0, "MW": 1e6},
    "kWh": {"kWh": 1.0, "Wh": 0.001, "MWh": 1000.0},
    "V": {"V": 1.0, "kV": 1000.0, "mV": 0.001},
    "A": {"A": 1.0, "mA": 0.001},
    "%": {"%": 1.0},
}


def convert(value: float, unit: str | None, metric: str) -> float | None:
    """The value in the metric's unit; None when the unit doesn't fit the metric. No unit: taken as the metric's."""
    target = METRICS[metric][1]
    if not unit:
        return value
    factor = UNITS[target].get(unit.strip())
    return None if factor is None else value * factor


def metric_fits_unit(metric: str, unit: str | None) -> bool:
    return not unit or unit.strip() in UNITS[METRICS[metric][1]]


def phases_of(grid_type: str) -> tuple[str, ...]:
    return PHASES[: GRID_TYPES.get(grid_type, GRID_TYPES["mono"])[1]]


# ── The balance of a house ─────────────────────────────────────────────────────


@dataclass
class DevicePower:
    """A device's power now (or averaged over a period), in the device's convention, and split by phase."""

    id: int
    kind: str
    name: str
    power: float | None  # W
    phases: dict[str, float] = field(default_factory=dict)  # W per phase
    soc: float | None = None


def split_phases(power: float | None, per_phase: dict[str, float | None], phase: str, house_phases: tuple[str, ...]) -> tuple[float | None, dict[str, float]]:
    """A device's total power and its power per phase: measured per phase when it can, else all on its phase,
    or evenly over the phases when it is a three-phase device."""
    measured = {p: v for p, v in per_phase.items() if v is not None and p in house_phases}
    if measured:
        total = power if power is not None else sum(measured.values())
        missing = [p for p in house_phases if p not in measured] if phase == "3P" else []
        if missing and power is not None:  # the phases not measured share the rest
            rest = (power - sum(measured.values())) / len(missing)
            measured |= {p: rest for p in missing}
        return total, measured
    if power is None:
        return None, {}
    if phase == "3P" and len(house_phases) > 1:
        return power, {p: power / len(house_phases) for p in house_phases}
    return power, {phase if phase in house_phases else house_phases[0]: power}


@dataclass
class Balance:
    """Where the power of a house goes, in total and per phase (W)."""

    grid: float | None = None  # > 0 import
    production: float = 0.0
    battery: float = 0.0  # > 0 charging
    chargers: float = 0.0  # > 0 charging the cars
    consumers: float = 0.0
    load: float | None = None  # everything consumed (cars included, battery excluded)
    other: float | None = None  # load not measured by any consumer or charger
    self_consumption: float | None = None  # production used in the house (not exported)
    phases: dict[str, dict[str, float | None]] = field(default_factory=dict)  # phase → {"grid", "production", …}


def balance(devices: Iterable[DevicePower], house_phases: tuple[str, ...]) -> Balance:
    b = Balance()
    per: dict[str, dict[str, float]] = {p: {"grid": 0.0, "production": 0.0, "battery": 0.0, "chargers": 0.0, "consumers": 0.0} for p in house_phases}
    grid_seen = {p: False for p in house_phases}
    for d in devices:
        if d.power is None or d.kind == "ev":
            continue
        key = {"grid": "grid", "production": "production", "battery": "battery", "ev_charger": "chargers", "consumer": "consumers"}.get(d.kind)
        if key is None:
            continue
        if key == "grid":
            b.grid = (b.grid or 0.0) + d.power
        else:
            setattr(b, key, getattr(b, key) + d.power)
        for p, v in d.phases.items():
            if p in per:
                per[p][key] += v
                if key == "grid":
                    grid_seen[p] = True
    if b.grid is not None:
        b.load = b.grid + b.production - b.battery
        b.other = b.load - b.chargers - b.consumers
        b.self_consumption = b.production - max(-b.grid, 0.0) if b.production else 0.0
    for p, v in per.items():
        load = v["grid"] + v["production"] - v["battery"] if grid_seen[p] else None
        b.phases[p] = {**v, "grid": v["grid"] if grid_seen[p] else None, "load": load, "other": None if load is None else load - v["chargers"] - v["consumers"]}
    return b
