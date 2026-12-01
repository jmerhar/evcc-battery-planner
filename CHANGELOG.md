# Changelog

Notable changes to evcc-battery-planner. The format follows [Keep a Changelog](https://keepachangelog.com/),
and versions follow [Semantic Versioning](https://semver.org/).

## Unreleased

### Changed

- The README describes how long evcc keeps an external battery mode in versions after 0.320, which
  check the expiry in their control loop
  ([evcc#36740](https://github.com/evcc-io/evcc/pull/36740)); the planner's hand-back after a gap
  in its calls works on both.

## 0.1.0 — 2026-11-29

### Added

- Plans the home battery just after every quarter-hour starts over evcc's published grid prices,
  with a dynamic programme choosing evcc's `normal`, `holddischarge` or `charge` mode for each
  quarter-hour.
- `MODE=shadow` (the default) plans and logs only; `MODE=active` renews evcc's external battery
  mode every 30 seconds.
- Forecasts the house's use from evcc's energy history, leaving out the charging points in
  `PROTECT_LOADPOINTS`, which the battery also never covers while they charge.
- Optional temperature-aware planning: `CHARGE_CURVE`, a cell temperature from a JSON endpoint or
  an InfluxDB 3 query, and an outdoor forecast from Open-Meteo.
- `once` prints one plan without writing anything.
- `CAPACITY_KWH`, `MIN_SOC` and `MAX_SOC` for what evcc doesn't report; planning stops with a
  message naming the setting when evcc reports no capacity or minimum charge level.
- In active mode, the battery is handed back to evcc for 75 seconds at start-up and after any gap
  in the mode calls, so that evcc's watchdog is armed again before a mode is set.
