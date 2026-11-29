"""The cheapest battery schedule over the known prices, by dynamic programming.

The state is the stored energy and the coldest-cell temperature, because the charge limit depends
on the temperature and charging warms the cells: in the cold, one long charge reaches a higher
limit than the same quarter-hours spread out. Each quarter-hour the battery does one of three
things, matching evcc's battery modes:

- ``normal``: the inverter's own self-consumption. The battery covers the house's net load and
  stores solar surplus, and never exports.
- ``hold``: the battery doesn't discharge; solar surplus may still charge it.
- ``charge``: the battery charges at its limit from the grid (and solar), up to full.

The value of each state is computed backwards from the end of the horizon on a grid, and read
between grid points by interpolation, so a small charge in a cold quarter-hour is not rounded away.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from evcc_battery_planner.model import Battery

ACTIONS = ("normal", "hold", "charge")
STEP_HOURS = 0.25
#: The largest step between the stored energies the value function is computed at.
ENERGY_STEP_KWH = 0.1
#: Cell temperatures the value function is computed at, for a temperature-aware battery; outside
#: them a temperature is read at the nearest end.
TEMP_GRID_C = np.arange(-20.0, 46.0, 1.0)
#: Without a temperature effect the temperature is irrelevant; two points keep the interpolation
#: uniform at a twentieth of the work.
FLAT_GRID_C = np.array([0.0, 1.0])


@dataclass(frozen=True)
class Slot:
    """One quarter-hour of the horizon as forecast at planning time.

    ``hours`` is the time the step lasts: a quarter-hour, or less for the first step of a plan made
    part-way through one.
    """

    buy: float  #: €/kWh paid for grid import
    sell: float  #: €/kWh received for export
    net_kw: float  #: house load minus solar, average kW (negative: solar surplus)
    outdoor_c: float  #: outdoor temperature
    hours: float = STEP_HOURS


@dataclass(frozen=True)
class Step:
    """One step of a plan."""

    action: str
    stored_kwh: float  #: stored energy at the start of the quarter-hour
    cell_c: float  #: coldest-cell temperature at the start
    battery_kw: float  #: positive charging, negative discharging
    grid_kw: float  #: positive import, negative export
    cost: float  #: € for the step


def _transition(
    battery: Battery, slot: Slot, action: str, stored: np.ndarray, cell: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Next stored energy, next cell temperature, battery kW and grid kW for one action."""
    eff, h = battery.efficiency, slot.hours
    room_kw = np.maximum(battery.max_kwh - stored, 0.0) / (eff * h)
    avail_kw = np.maximum(stored - battery.min_kwh, 0.0) * eff / h
    climit = battery.charge_limit(cell, stored)
    surplus = max(-slot.net_kw, 0.0)
    if action == "charge":
        charge = np.minimum(climit, room_kw)
        discharge = np.zeros_like(stored)
    elif action == "hold":
        charge = np.minimum(np.minimum(climit, room_kw), surplus)
        discharge = np.zeros_like(stored)
    else:  # normal
        charge = np.minimum(np.minimum(climit, room_kw), surplus)
        need = max(slot.net_kw, 0.0)
        discharge = np.minimum(np.minimum(battery.discharge_limit(cell, stored), avail_kw), need)
    nxt = stored + charge * eff * h - discharge / eff * h
    warm = battery.warm(cell, charge, discharge, slot.outdoor_c, h)
    battery_kw = charge - discharge
    grid = slot.net_kw + battery_kw
    return nxt, warm, battery_kw, grid


def _cost(slot: Slot, grid_kw: np.ndarray) -> np.ndarray:
    """€ for a step at the given grid power."""
    return np.where(grid_kw > 0, grid_kw * slot.buy, grid_kw * slot.sell) * slot.hours


def _interp2(
    values: np.ndarray, energy: np.ndarray, temp: np.ndarray, e_grid: np.ndarray, t_grid: np.ndarray
) -> np.ndarray:
    """Bilinear interpolation of ``values`` (energy × temperature grid) at the given points."""
    ei = np.clip((energy - e_grid[0]) / (e_grid[1] - e_grid[0]), 0, len(e_grid) - 1 - 1e-9)
    ti = np.clip((temp - t_grid[0]) / (t_grid[1] - t_grid[0]), 0, len(t_grid) - 1 - 1e-9)
    e0, t0 = ei.astype(int), ti.astype(int)
    fe, ft = ei - e0, ti - t0
    v00 = values[e0, t0]
    v10 = values[e0 + 1, t0]
    v01 = values[e0, t0 + 1]
    v11 = values[e0 + 1, t0 + 1]
    return (v00 * (1 - fe) + v10 * fe) * (1 - ft) + (v01 * (1 - fe) + v11 * fe) * ft


def plan(
    battery: Battery,
    slots: list[Slot],
    stored_kwh: float,
    cell_c: float,
    terminal_price: float,
) -> list[Step]:
    """The cheapest schedule for ``slots`` from the current state.

    Energy left at the end of the horizon is credited at ``terminal_price`` per kWh it can deliver
    to the house, so the plan neither empties the battery for nothing nor hoards energy.
    """
    if not slots:
        return []
    if battery.max_kwh <= battery.min_kwh:
        raise ValueError("the battery's maximum charge level must be above its minimum")
    points = int(np.ceil((battery.max_kwh - battery.min_kwh) / ENERGY_STEP_KWH)) + 1
    e_grid = np.linspace(battery.min_kwh, battery.max_kwh, max(points, 2))
    t_grid = TEMP_GRID_C if battery.temperature_aware else FLAT_GRID_C
    stored, cell = np.meshgrid(e_grid, t_grid, indexing="ij")
    values = [np.empty(0)] * (len(slots) + 1)
    values[-1] = -(stored - battery.min_kwh) * battery.efficiency * terminal_price
    for k in range(len(slots) - 1, -1, -1):
        totals = [
            _cost(slots[k], grid) + _interp2(values[k + 1], nxt, warm, e_grid, t_grid)
            for nxt, warm, _, grid in (
                _transition(battery, slots[k], action, stored, cell) for action in ACTIONS
            )
        ]
        values[k] = np.minimum.reduce(totals)
    steps = []
    e, t = np.array(float(stored_kwh)), np.array(float(cell_c))
    for k, slot in enumerate(slots):
        options = []
        for action in ACTIONS:
            nxt, warm, bkw, grid = _transition(battery, slot, action, e, t)
            total = float(_cost(slot, grid) + _interp2(values[k + 1], nxt, warm, e_grid, t_grid))
            options.append((total, action, nxt, warm, bkw, grid))
        # min keeps the first of equal options, so ties go to normal, then hold, then charge.
        total, action, nxt, warm, bkw, grid = min(options, key=lambda o: o[0])
        steps.append(
            Step(action, float(e), float(t), float(bkw), float(grid), float(_cost(slot, grid)))
        )
        e, t = nxt, warm
    return steps
