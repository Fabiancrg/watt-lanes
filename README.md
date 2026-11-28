# Watt-lanes

Phase-by-phase electricity monitoring of houses: the grid connection, production, batteries, electric cars and their chargers, and the other consumers, live and over time, with the cost of the energy under each house's tariffs. FastAPI + SQLite, one file to deploy.

It is built on the architecture of [EV Charge](https://github.com/Fabiancrg/EV-charge): users, roles, groups, single sign-on, API tokens, audit log, e-mail and sign-up. The modules keep the same names, so a fix in one app can be carried over to the other. The interface is in English and French.

The goal is to act later on the consumers and batteries, to use the energy at the best time given the production and the tariffs. This first version measures and prices; the optimizer comes next.

## How it works

- **House**: a grid connection, mono (230 V) or three-phase (3 × 400 V + N, or 3 × 230 V without neutral), with a main breaker (A per phase), a time zone, and a day-ahead market zone (e.g. `BE`).
- **Devices** of a house: its **grid** connection (one, created with the house), **production** (solar, wind…), **batteries**, **EV chargers** (bidirectional or not), **electric cars** (their battery level), and **consumers** (heat pump, water heater…). Each one sits on a phase (L1, L2, L3) or on all three (`3P`).
- **Data sources**: a Home Assistant (URL + long-lived access token, stored encrypted). A source belongs to a **group**, and every house of the group picks its sensors among its entities, because one Home Assistant often watches several houses. Vendor APIs will plug in as other connectors (`connectors/`).
- **Sensors**: what measures a device, per metric. The metrics are power (total or per phase), energy counters in and out, voltage and current per phase, and battery level. Several sensors of one metric **add up** (an inverted one is subtracted), so a P1 meter's import power minus its export power gives the grid power, and its day and night counters give the import. Units are converted (kW → W, Wh → kWh…).

### Sign conventions

| Device | Power > 0 | Power < 0 | Counter in | Counter out |
|---|---|---|---|---|
| grid | imported | exported | imported | exported |
| production | produced | — | produced | — |
| battery | charging | discharging | charged | discharged |
| EV charger | charging the car | giving back (V2H/V2G) | charged | given back |
| consumer | consumed | — | consumed | — |

House load = grid + production − battery. The part no consumer or charger measures is shown as **Not measured**.

### Measurements

The collector reads every source every `collector_poll_seconds` (10 s). For Home Assistant it also keeps a WebSocket subscription to the sensors (`subscribe_entities`), so Home Assistant pushes every change as it happens. While the subscription is down, the collector reads over the REST API and reconnects in the background. Each reading holds until the next one, for at most 15 minutes. The readings of a minute become one **sample**: the time-weighted average for power, voltage and current, so a 3-second spike counts for 3 seconds, and the last value for counters and levels. Samples are kept `raw_retention_days` (35 days). They are rolled up into **quarter-hours** (average, min, max, energy in and out), which are kept forever. A quarter-hour is also the unit of the capacity tariff and of the day-ahead market. Counters that restart (daily utility meters) are handled: a drop counts as a restart from 0. Where a device has counters, its energy comes from them; otherwise it comes from its power.

**Import the history** fills the quarters before Watt-lanes from Home Assistant's statistics: the 5-minute ones for the last 10 days, the hourly ones before that. Only quarters not yet measured are filled.

**Import from the Energy dashboard** turns the grid, solar, battery and individual devices configured in Home Assistant's Energy dashboard into devices with their counters. It also adds the power sensor next to each counter when there is one (`sensor.boiler_power` next to `sensor.boiler_energy_daily`). Check the phases and signs afterwards.

### Tariffs

Per house, contracts over time, with prices per kWh all-in:

- **fixed**: one import and one export price;
- **time of use**: periods by day of the week and hour (day/night…), with default prices outside them;
- **dynamic**: day-ahead market price × factor + adder, for import and export.

Each contract can also have a monthly fixed cost, and a **capacity price** (per kW per year) applied to the month's highest quarter-hour import, with a minimum. Fixed and capacity costs are pro-rated over the period shown.

Day-ahead prices are downloaded from [Energy-Charts](https://api.energy-charts.info/) (Fraunhofer ISE, free, no key) every 15 minutes for the zones the houses use. Older periods can be downloaded from the **Market prices** page.

## Pages

- **Dashboard**: each house now (grid, per phase, production, battery, EV, load) and its energy and cost today.
- **House**: live tiles, phase loading against the breaker, devices now. The power chart (day/week; total, per phase with the breaker limit, or per device) and the energy chart (day/month/year: from the grid, from production, from the battery, to the grid; cost line), plus costs, energy per device, and grid per phase.
- **House setup**: devices and their sensors (entity picker filtered by unit), the Energy dashboard import, history import, tariffs.
- **Houses**, **Market prices**, **Data sources** (administrators and group managers), and the settings carried over from EV Charge (users, groups, roles, sign-up, SSO, e-mail, API tokens, audit).

## Users, roles, groups

As in EV Charge, with **houses** in place of cars:

- global permissions: `users:manage`, `groups:manage`, `roles:manage`, `settings:manage`, `audit:read`, `tokens:manage`, `houses:manage`, `sources:manage`, `prices:manage`;
- per-house permissions: `house:view`, `house:edit`, `sensors:edit`, `tariffs:edit`;
- built-in roles: **Administrator** (everything), **Owner** (runs the houses given to them), **Viewer**, **Analyst** (sees every house).

A group (a family, an installer and their customers, a company) has its houses, data sources and members; its managers run them.

## Running

```bash
uv sync
uv run watt-lanes --config config.json      # or: python -m watt_lanes
```

Open http://127.0.0.1:8000: the first visit creates the administrator. Then add a house, connect a Home Assistant (**Data sources**), and pick the sensors in the house's **Setup** (or import the Energy dashboard).

### Configuration (`config.json`)

| Key | Default | |
|---|---|---|
| `host`, `port` | `127.0.0.1`, `8000` | |
| `data_dir` | `~/.watt-lanes` | database and `secret.key` (encrypts the data source tokens) |
| `currency` | `EUR` | |
| `collector`, `collector_poll_seconds` | `true`, `10` | reading the data sources (env `COLLECTOR=0` to switch off) |
| `raw_retention_days` | `35` | minute samples (0: forever); quarter-hours are always kept |
| `price_download`, `price_url` | `true`, Energy-Charts | day-ahead prices (env `PRICE_DOWNLOAD=0`) |
| `session_days`, `allow_local_login`, `audit_retention_days`, `ssl_certfile`, `ssl_keyfile` | | as in EV Charge |

### Single-file build and deployment

`./build_shiv.sh` builds `dist/watt_lanes.pyz` (templates, scripts, translations and migrations included). CI (`.github/workflows/build.yml`) tests every push and publishes the builds to the rolling `latest` release. On a server, `deploy/watt-lanes-update.sh` with its systemd timer installs them, as for EV Charge.

## API

Everything the pages do goes through the JSON API, documented at `/docs`. Scripts use API tokens (`Authorization: Bearer wl_…`), each with its own role or permissions on all houses or on chosen ones. The main endpoints:

- `GET /api/houses/{id}/live`: each device now and the house's balance, total and per phase;
- `GET /api/houses/{id}/power?start=&end=&step=auto|1m|15m|1h`: mean power per bucket (house flows, per phase, per device);
- `GET /api/houses/{id}/energy?start=&end=&step=15m|1h|1d|1M`: energy flows, per device, grid per phase, costs, monthly peaks;
- `GET /api/prices?zone=BE&start=&end=`: day-ahead prices.

## Development

```bash
uv run pytest -q
uv run ruff check src tests && uv run ruff format --check src tests
uv run alembic -c src/watt_lanes/alembic.ini revision --autogenerate -m "..."   # a new migration
```

Every text shown is written in English in the code and translated in `src/watt_lanes/locales/fr.json`; a test fails when a text has no French translation, or when a translation is no longer used.
