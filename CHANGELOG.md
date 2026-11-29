# Changelog

Notable changes to evcc-battery-planner. The format follows [Keep a Changelog](https://keepachangelog.com/),
and versions follow [Semantic Versioning](https://semver.org/).

## Unreleased

### Added

- Plans the home battery every 15 minutes over evcc's published grid prices, with a dynamic
  programme choosing evcc's `normal`, `holddischarge` or `charge` mode for each quarter-hour.
- `MODE=shadow` (the default) plans and logs only; `MODE=active` renews evcc's external battery
  mode every 30 seconds.
- Forecasts the house's use from evcc's energy history, leaving out the charging points in
  `PROTECT_LOADPOINTS`, which the battery also never covers while they charge.
- Optional temperature-aware planning: `CHARGE_CURVE`, a cell temperature from a JSON endpoint or
  an InfluxDB 3 query, and an outdoor forecast from Open-Meteo.
- `once` prints one plan without writing anything.
