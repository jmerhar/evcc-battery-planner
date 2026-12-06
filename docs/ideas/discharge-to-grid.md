# Idea: discharge to the grid on price spikes

Status: idea, not implemented.

## The gap

The planner chooses between three of evcc's battery modes: `normal`, `holddischarge` and
`charge`. None of them exports stored energy. `normal` covers the house and stops there, so on a
day with a short, very high price peak the planner covers the house through the peak but leaves
the rest of the battery unsold, while a controller that feeds the battery into the grid during
the peak earns the difference between the export price and what the energy cost to store.

Where exports are paid at the import price (net metering), or where the feed-in tariff follows the
market price, a peak several times the usual price makes that difference large. On ordinary days
it is zero or negative after the round-trip losses, so this only matters on peak days.

## evcc already has the mode

evcc's battery modes include `discharge`, a forced discharge into the grid
(`api.BatteryDischarge`), accepted on `POST /api/batterymode/discharge` like the others. A battery
offers it when its meter implements it; `/api/state` lists each battery's `modes`. Several meter
templates implement it (Fronius GEN24, Huawei, SolarEdge, Kostal, SofarSolar and others).

## Planner changes

1. **A fourth action, `discharge`.** The battery discharges at `MAX_DISCHARGE_KW`, or at
   `MAX_FEED_IN_KW` plus the house's net load if that is lower, down to the minimum charge level.
   Everything beyond the house's load goes to the grid at the export price of that quarter-hour.
2. **Only when offered and allowed.** A setting, `DISCHARGE_TO_GRID` (off by default), adds the
   action to the optimiser, and only if evcc lists `discharge` among the battery's modes. Without
   it the plan is the same as today. In shadow mode the action is planned and logged whether or not
   evcc offers the mode, so its value can be judged before the hardware supports it.
3. **`MAX_FEED_IN_KW`** (default: no limit): the most the connection or inverter may export. It
   caps the discharge, so the plan doesn't count on exports that the inverter would curtail.
4. **No other change to the optimiser.** It already prices exports at the feed-in tariff (or the
   grid price with `EXPORT_PRICE=grid`) and accounts for the losses both ways and for the energy
   the house will need later. A discharge is chosen only when selling now beats every later use of
   that energy, which in practice means a peak.
5. **Protected charging points.** While one draws power, `discharge` stays allowed: it feeds the
   grid, and the protected load is taken from the grid as before. Only `normal` turns into
   `holddischarge`.
6. **Tests:** a peak day where a full battery discharges into the peak and keeps what the evening
   still needs; a flat day where it never discharges; the feed-in cap; the setting off or the mode
   missing gives today's plan exactly.

## Risks

- **Cycling.** Every export is a cycle. The losses in the optimiser already price the energy, not
  the wear; a small per-kWh wear cost could be added if peak-day exports turn out frequent.
- **Feed-in limits and grid-operator rules.** Some connections may not export at full power; the
  cap covers that.
- **Feed-in costs.** Some suppliers charge per exported kWh. evcc's feed-in tariff should include
  them, and the plan then accounts for them.

## Battery support

A battery needs a meter that implements `discharge` in evcc. For AlphaESS SMILE systems that is a
change to evcc's `alpha-ess-smile` template: the same dispatch registers it uses for `charge`, with
a discharge setpoint (active power above the 32000 offset) and the minimum charge level as the SoC
target.
