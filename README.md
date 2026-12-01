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
every 30 seconds. evcc drops an external mode a minute (plus up to one control cycle) after the
last call, so a planner that stops, crashes or loses its plan leaves the battery in evcc's normal
operation. While an external mode is set it takes precedence over evcc's own battery settings (grid
charging below a price, discharge control while a car charges).

In evcc 0.320 and earlier that watchdog is only started when a mode is set while its timer is
clear, and the timer is cleared one control cycle after the watchdog fires
([evcc#36730](https://github.com/evcc-io/evcc/issues/36730)). So at start-up, and after any gap of
more than 50 seconds between successful calls, the planner first hands the battery back to evcc
(`DELETE /api/batterymode`) and waits 75 seconds before setting a mode again. During that time the
battery runs in evcc's normal operation. Later evcc versions check the expiry in their control loop
instead, so a mode lapses on the first control cycle after the minute; the planner's hand-back
works the same way there.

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

All settings are environment variables. Most installations only need the first group; the
battery's capacity and charge levels come from evcc.

**Essential**

| Variable | Default | What it does |
|---|---|---|
| `EVCC_URL` | `http://evcc:7070` | Where this container reaches evcc. |
| `TZ` | `UTC` | Your time zone, for the log and for the house's daily rhythm in the forecast. |
| `MODE` | `shadow` | `shadow` plans and logs without changing evcc; `active` also sets evcc's battery mode. See [Shadow mode first](#shadow-mode-first). |
| `PROTECT_LOADPOINTS` | none | Charging points the battery should not cover, counted from 1 in the order evcc's main page shows them, comma-separated: usually the car, `1`. See [Protected charging points](#protected-charging-points). |
| `EXPORT_PRICE` | `feedin` | What an exported kWh is worth: `feedin` (evcc's feed-in tariff, nothing without one) or `grid` (net metering). |

**Often used**

| Variable | Default | What it does |
|---|---|---|
| `MAX_CHARGE_KW`, `MAX_DISCHARGE_KW` | `5`, `5` | The battery's charge and discharge limits, from its datasheet. |
| `HEARTBEAT_URL` | none | A push monitor (e.g. Uptime Kuma or healthchecks.io), called after each successful plan; in active mode only while evcc accepts the planner's modes. Or `HEARTBEAT_URL_FILE`. |
| `CAPACITY_KWH` | from evcc | The battery's usable capacity, if evcc doesn't report it for every battery. |
| `MIN_SOC`, `MAX_SOC` | from evcc | The lowest and highest charge level to plan with, in percent, if evcc doesn't report them or you want others. |

Without a capacity for every battery, or without a minimum charge level, the planner stops with a
message naming the setting to add. The minimum matters because the battery stops discharging there
whatever the plan assumes.

**Advanced**

| Variable | Default | What it does |
|---|---|---|
| `EFFICIENCY` | `0.95` | One-way efficiency, charging and discharging alike. |
| `TOP_SOC`, `TOP_CHARGE_KW` | off, `3` | Above `TOP_SOC` percent (50–99) the charge limit is at most `TOP_CHARGE_KW`, for a battery that tapers near full. |
| `EVCC_API_KEY` | none | evcc's API key, only for an evcc that requires one. Or `EVCC_API_KEY_FILE`. |
| `LOG_LEVEL` | `INFO` | `DEBUG` for more detail. |

The settings for a battery whose charge limit falls in the cold are in
[their own section](#batteries-that-charge-slower-in-the-cold).

### Protected charging points

The battery covers the house and any charging point that isn't protected, such as a heat pump
evcc reports as a charging point. A protected charging point's history is left out of the house's
forecast, and while it draws power (checked every 30 seconds) the plan's `normal` becomes
`holddischarge`, so the battery doesn't empty into the car. Each protected charging point needs a
title of its own in evcc, because that is how evcc's energy history names it.

## Batteries that charge slower in the cold

Lithium batteries limit their charge current when the cells are cold, to protect them. A battery
outdoors may charge at a fraction of its rated power on a winter night, so cheap night hours that
would fill it in summer leave it half full. With a charge curve the planner knows this: it plans
more charging quarter-hours in the cold (buying slightly dearer ones rather than running short), and
it counts on the cells warming while the battery works, so one long charge can reach a higher limit
than the same quarter-hours spread out.

It needs a charge curve, the cells' temperature and the battery's location:

| Variable | Default | What it does |
|---|---|---|
| `CHARGE_CURVE` | off | The coldest cell's temperature against the charge limit, as `°C:kW` pairs, e.g. `5:2,13:4.75,22:10`. Interpolated between the points and held beyond the ends. |
| `TEMPERATURE_URL` | none | A JSON endpoint answering the coldest cell's temperature, such as a Home Assistant sensor (`/api/states/sensor.…`). |
| `TEMPERATURE_JSON_PATH` | `state` | The dotted path to the value in that answer: `state`, `attributes.min_cell`, `cells.0.temp` and so on. |
| `TEMPERATURE_TOKEN` | none | Sent as a bearer token to `TEMPERATURE_URL`. Or `TEMPERATURE_TOKEN_FILE`. |
| `TEMPERATURE_INFLUX_URL`, `TEMPERATURE_INFLUX_DATABASE`, `TEMPERATURE_INFLUX_QUERY` | none | Instead of `TEMPERATURE_URL`: an InfluxDB 3 SQL query returning one row with one value column (and optionally `time`). |
| `TEMPERATURE_INFLUX_TOKEN` | none | The InfluxDB token, read access is enough. Or `TEMPERATURE_INFLUX_TOKEN_FILE`. |
| `LATITUDE`, `LONGITUDE` | none | The battery's location, for the outdoor temperature forecast from [Open-Meteo](https://open-meteo.com) that the cells cool towards. |
| `HEAT_PER_KW`, `HEAT_PER_KW2`, `HEAT_OFFSET`, `COOLING_PER_HOUR` | `0.745`, `0.044`, `0.08`, `0.18` | The thermal model, below. |

**The charge curve.** Read it from your battery's own data: plot the BMS's advertised charge limit
(or the charge power on nights when that was the limit) against the coldest-cell temperature. One
outdoor LFP pack gave
`5:1.96,7:2.36,9:3.1,11:3.88,13:4.75,15:5.49,17:6.37,19:7.2,21:9.64,23:10`.

**The cells' temperature** is read before every plan, from `TEMPERATURE_URL` or the InfluxDB query
(set one of them). evcc doesn't report cell temperatures, so it comes from wherever yours are
recorded. For example, with InfluxDB:
`SELECT min_cell_temperature FROM battery WHERE time > now() - INTERVAL '5 minutes' ORDER BY time DESC LIMIT 1`.
A reading that isn't a plausible temperature (between −60 and 100 °C) is refused, and the plan
waits for the next one.

**The thermal model** is simple: the cells warm by `HEAT_PER_KW` °C per hour per kW of battery
power (charging or discharging), plus `HEAT_PER_KW2` per kW² while charging and `HEAT_OFFSET`
constantly, and close `COOLING_PER_HOUR` of the gap to the outdoor temperature per hour. The
defaults come from the same outdoor pack, fitted over three weeks of winter data with a mean error
of 0.8 °C. Fit your own from cell temperature, battery power and outdoor temperature if yours
differs.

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
