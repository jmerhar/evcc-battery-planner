# evcc-battery-planner

Plans an [evcc](https://evcc.io) home battery against dynamic electricity prices and the house's
expected use, and keeps evcc's battery mode in step with the plan. Optionally it also knows that a
battery's charge limit falls in the cold, which matters for batteries installed outdoors.

Just after every quarter-hour starts it plans the battery up to the end of the published prices
(the rest of today, and tomorrow once its prices are out). For each quarter-hour it picks one of evcc's three battery modes:

| Plan | evcc mode | What the battery does |
|---|---|---|
| cover the house | `normal` | the inverter's own self-consumption: the battery covers the house and stores solar surplus, never exporting |
| keep the charge | `holddischarge` | no discharging; solar surplus may still charge it |
| buy | `charge` | charges from the grid at its limit, up to the maximum charge level |

The plan is the cheapest sequence of these over the whole horizon, including the round-trip losses
and the cost of running empty before a later peak. It charges only as much as the expensive hours
need, keeps a full battery through a cheap hour when the peak still needs it, and buys nothing when
the price spread doesn't pay for the losses.

## Requirements

- evcc 0.320 or newer, with a home battery evcc can control: the battery's page in evcc lists modes,
  and `/api/state` shows `"controllable": true` for it.
- A dynamic grid tariff in evcc. A feed-in tariff, or net metering (see `EXPORT_PRICE`), for what
  exports are worth.
- A solar forecast in evcc is used when there is one.

## How it controls the battery

It uses evcc's external battery mode, `POST /api/batterymode/{normal|holddischarge|charge}`, renewed
every 30 seconds. evcc drops an external mode about a minute after the last call, so a planner that
stops, crashes or loses its plan leaves the battery in evcc's normal operation. While an external
mode is set it takes precedence over evcc's own battery settings (grid charging below a price,
discharge control while a car charges).

evcc starts that watchdog only when a mode is set while its watchdog timer is clear, and it clears
the timer one control cycle after the watchdog fires. So at start-up, and after any gap of more
than 50 seconds between successful calls, the planner first hands the battery back to evcc
(`DELETE /api/batterymode`) and waits 75 seconds before setting a mode again. During that time the
battery runs in evcc's normal operation.

In active mode the planner refuses to plan for a battery evcc reports as not controllable, or
without all three modes.

**Only one thing may control the battery.** Before switching to `active`, turn off anything else
that does: a supplier's or manufacturer's app that steers the battery, Home Assistant automations,
or a second copy of this planner.

## Shadow mode first

The default `MODE=shadow` plans and logs what it would do and writes nothing to evcc. Run it like
that for some days, alongside whatever controls the battery now, and read its decisions
(`decisions.jsonl`, see below) against what happened. Set `MODE=active` when you trust them.

## Quick start

Add the service to the compose file evcc runs in (`docker-compose.yml` in this repository is a
complete example):

```yaml
  evcc-battery-planner:
    image: ghcr.io/jmerhar/evcc-battery-planner:0.1
    restart: unless-stopped
    environment:
      EVCC_URL: http://evcc:7070
      TZ: Europe/Amsterdam
      MODE: shadow
      PROTECT_LOADPOINTS: "1"
    volumes:
      - battery-planner-data:/data
```

`docker compose run --rm evcc-battery-planner once` prints one plan, quarter-hour by quarter-hour,
without writing anything.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `EVCC_URL` | `http://evcc:7070` | evcc's address, as the container reaches it |
| `EVCC_API_KEY` / `_FILE` | | for an evcc (or proxy) that requires a bearer token |
| `MODE` | `shadow` | `shadow` plans and logs; `active` also sets evcc's battery mode |
| `PROTECT_LOADPOINTS` | | charging points the battery should not cover, counted from 1, comma-separated (usually the car; the example compose file sets `1`). Their history is left out of the forecast, and while one draws power the plan's `normal` becomes `holddischarge`, checked every 30 seconds. Each needs a title of its own in evcc, which is how evcc's history names it |
| `EXPORT_PRICE` | `feedin` | what an exported kWh is worth: `feedin` (evcc's feed-in tariff, nothing without one) or `grid` (net metering) |
| `MAX_CHARGE_KW` | `5` | the battery's charge limit |
| `MAX_DISCHARGE_KW` | `5` | the battery's discharge limit |
| `EFFICIENCY` | `0.95` | one-way efficiency, charging and discharging alike |
| `TOP_SOC`, `TOP_CHARGE_KW` | unset, `3` | above `TOP_SOC` percent (50–99) the charge limit is at most `TOP_CHARGE_KW` (many batteries taper near full) |
| `CAPACITY_KWH` | from evcc | the battery's capacity, when evcc doesn't report it for every battery |
| `MIN_SOC`, `MAX_SOC` | from evcc | the lowest and highest charge level to plan with, in percent, when evcc doesn't report them or you want others |
| `HEARTBEAT_URL` / `_FILE` | | a push monitor called after each successful plan; in active mode only while evcc accepts the planner's modes |
| `TZ` | `UTC` | time zone for the log |
| `LOG_LEVEL` | `INFO` | |

The battery's capacity and its minimum and maximum charge levels come from evcc when it reports
them. Without a capacity for every battery, or without a minimum charge level, the planner stops
with a message naming the setting to add (`CAPACITY_KWH`, `MIN_SOC`); the minimum matters because
the battery stops discharging there whatever the plan assumes.

## Batteries that charge slower in the cold

Lithium batteries limit their charge current when the cells are cold, to protect them. A battery
outdoors may charge at a fraction of its rated power on a winter night, so cheap night hours that
would fill it in summer leave it half full. With a charge curve the planner knows this: it plans
more charging quarter-hours in the cold (buying slightly dearer ones rather than running short), and
it counts on the cells warming while the battery works, so one long charge can reach a higher limit
than the same quarter-hours spread out.

It needs three things:

- **`CHARGE_CURVE`**: the coldest cell's temperature against the charge limit, as `°C:kW` pairs,
  interpolated between them and held beyond the ends. Read it from your battery's own data: plot
  the BMS's advertised charge limit (or the charge power on nights it was the limit) against the
  coldest-cell temperature. One outdoor LFP pack gave
  `5:1.96,7:2.36,9:3.1,11:3.88,13:4.75,15:5.49,17:6.37,19:7.2,21:9.64,23:10`.
- **A cell temperature source**, read before every plan. A reading that isn't a plausible
  temperature (between −60 and 100 °C) is refused, and the plan waits for the next one. evcc does not report cell temperatures, so
  it comes from wherever yours are recorded:
  - `TEMPERATURE_URL`: any endpoint answering JSON, with `TEMPERATURE_JSON_PATH` the dotted path to
    the value (`state` for a Home Assistant sensor at `/api/states/sensor.…`; `attributes.min_cell`,
    `cells.0.temp` and so on). `TEMPERATURE_TOKEN` / `_FILE` is sent as a bearer token.
  - or `TEMPERATURE_INFLUX_URL`, `TEMPERATURE_INFLUX_DATABASE`, `TEMPERATURE_INFLUX_TOKEN` / `_FILE`
    and `TEMPERATURE_INFLUX_QUERY`: an InfluxDB 3 SQL query returning one row with one value column
    (and optionally `time`), for example
    `SELECT min_cell_temperature FROM battery WHERE time > now() - INTERVAL '5 minutes' ORDER BY time DESC LIMIT 1`.
- **`LATITUDE` and `LONGITUDE`**: the battery's location, for the outdoor temperature forecast from
  [Open-Meteo](https://open-meteo.com) that the cells cool towards.

The thermal model is simple: the cells warm by `HEAT_PER_KW` °C per hour per kW of battery power
(charging or discharging) plus `HEAT_PER_KW2` per kW² while charging and `HEAT_OFFSET` constantly,
and close `COOLING_PER_HOUR` of the gap to the outdoor temperature per hour. The defaults (0.745,
0.044, 0.08 and 0.18) come from the same outdoor pack, fitted over three weeks of winter data with a
mean error of 0.8 °C. Fit your own from cell temperature, battery power and outdoor temperature if
yours differs.

## Files

In the data volume (`/data`):

- `plan.json`: the latest plan, quarter-hour by quarter-hour: action, stored energy, cell
  temperature, battery and grid power, price and cost.
- `decisions.jsonl`: a line when a quarter-hour starts and whenever its action changes (a
  protected charging point starting, a new plan), with the action sent to evcc or, in shadow mode,
  that would have been. During a watchdog re-arm the action is recorded but not yet sent.
- `status.json`: when the last plan was made, and the last error. The container's health check
  reads it.
- `evcc-battery-planner.log`: the log, rotated at 5 MB (five files).

## Limitations

- The house's use is forecast as the average of the same quarter-hour (by the clock in `TZ`) over
  the last seven days, from evcc's energy history. Unusual days (a party, a holiday) are not
  foreseen. When the history can't be read, the last one read is used.
- Prices are evcc's grid tariff, including any markup configured there.
- Charging always runs at the battery's limit; a quarter-hour that needs less is planned as a full
  one or as none.
- The plan never discharges into the grid, so it never sells stored energy back.
- Keeping the battery from a protected charging point relies on evcc's report that it is
  charging, read every 30 seconds, and on a fresh plan: without one, evcc's own settings apply.
- Solar surplus that a protected charging point takes (solar charging of a car) is planned as if
  the battery could store it.
- Energy left at the end of the horizon is valued at the horizon's median price (never below
  zero).

## Development

`make install` creates the virtualenv, `make test` runs the suite, `make check` runs lint and the
coverage gate. See `CLAUDE.md` for the layout.

## Licence

MIT
