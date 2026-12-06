# evcc-battery-planner

A controller that plans an evcc home battery against dynamic prices and keeps evcc's battery
mode. See README.md for behaviour and settings.

## Data in the repository

Tests use synthetic data and stand-in services. A deployment's addresses, tokens, push URLs,
coordinates and price, energy or battery data never belong in the repository, in code, tests,
examples or commit messages. The default battery model comes from one fitted battery; it is a
parameter set, not data.

## Writing for readers of this repository

Commit messages, comments and docs describe evcc-battery-planner in its own terms, for someone who
has only this repository, evcc and the public repositories it links to.

## Layout

- `backend/src/evcc_battery_planner/model.py` (the battery) and `optimise.py` (the plan) are pure
  functions; the controller, `once` and the backtest all go through them. Keep evcc and I/O out
  of them.
- `evcc.py` is the only module that talks to evcc's API; `temperature.py` holds the optional
  cell-temperature sources and the outdoor forecast. `forecast.py` shapes their data into the
  optimiser's quarter-hours, as pure functions.
- `docs/ideas/` holds designs that aren't implemented yet.
- `bin/` holds the project's own scripts; lint, versioning and releases come from jmerhar/devtools,
  fetched into `.devtools/` as `devtools.toml` lists.

## jigkit

jigkit is maintained in its own repository (github.com/jmerhar/jigkit). If something is missing
or wrong there, fix it in jigkit and release it, rather than working around it here.

## Checks

`make check` (lint + coverage, gate in `coverage.toml`) must pass before a commit.
