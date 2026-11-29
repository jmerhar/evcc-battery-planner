"""From evcc's prices, history and forecasts to the quarter-hours the optimiser plans over.

Pure functions: the controller gathers the inputs, these shape them.
"""

from __future__ import annotations

import statistics
from datetime import datetime, timedelta

from evcc_battery_planner.evcc import Rate
from evcc_battery_planner.optimise import STEP_HOURS, Slot
from evcc_battery_planner.temperature import interpolate

QUARTER = timedelta(minutes=15)
#: Days of history the house's use is forecast from.
HISTORY_DAYS = 7
#: kWh per quarter-hour assumed for a quarter-hour with no history at all.
DEFAULT_LOAD_KWH = 0.1


def quarter_start(at: datetime) -> datetime:
    """The start of the quarter-hour containing ``at``."""
    return at.replace(minute=at.minute - at.minute % 15, second=0, microsecond=0)


def value_at(rates: list[Rate], at: datetime) -> float | None:
    """The value of the rate covering ``at``, None when no rate does."""
    for rate in rates:
        if rate.start <= at < rate.end:
            return rate.value
    return None


def battery_load(
    energy: dict[tuple[str, str], dict[datetime, float]], protected: set[str]
) -> dict[datetime, float]:
    """kWh per quarter-hour the battery may cover: the house and its unprotected charging points."""
    total: dict[datetime, float] = {}
    for (group, title), series in energy.items():
        if group == "home" or (group == "loadpoint" and title not in protected):
            for at, kwh in series.items():
                total[at] = total.get(at, 0.0) + kwh
    return total


def load_forecast(history: dict[datetime, float], now: datetime, at: datetime) -> float:
    """kWh for quarter-hour ``at``: the mean of the same quarter-hour on the last seven days.

    Only quarter-hours before ``now`` count, so a forecast for tomorrow skips today's slot that
    has not happened yet.
    """
    seen = []
    for days in range(1, HISTORY_DAYS + 1):
        past = at - timedelta(days=days)
        while past >= now:
            past -= timedelta(days=HISTORY_DAYS)
        if past in history:
            seen.append(history[past])
    return statistics.fmean(seen) if seen else DEFAULT_LOAD_KWH


def build_slots(
    now: datetime,
    grid: list[Rate],
    feedin: list[Rate],
    solar: list[Rate],
    history: dict[datetime, float],
    weather: list[tuple[datetime, float]],
    outdoor_now: float,
    export_at_grid_price: bool,
) -> list[Slot]:
    """The horizon from the current quarter-hour to the end of the published grid prices.

    Solar rates are average power in W; a quarter-hour without one counts as no solar. Exports are
    worth the grid price under net metering, the feed-in tariff otherwise (nothing without one).
    """
    start = quarter_start(now)
    end = max((r.end for r in grid), default=start)
    slots = []
    at = start
    while at < end:
        buy = value_at(grid, at)
        if buy is None:
            break
        sell = buy if export_at_grid_price else (value_at(feedin, at) or 0.0)
        solar_kw = (value_at(solar, at) or 0.0) / 1000
        net = load_forecast(history, start, at) / STEP_HOURS - solar_kw
        outdoor = interpolate(weather, at + QUARTER / 2)
        slots.append(Slot(buy, sell, net, outdoor if outdoor is not None else outdoor_now))
        at += QUARTER
    return slots


def terminal_price(slots: list[Slot]) -> float:
    """€ per delivered kWh credited for energy left at the end: the horizon's median price."""
    return statistics.median(s.buy for s in slots) if slots else 0.0
