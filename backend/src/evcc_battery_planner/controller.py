"""Plan every 15 minutes, and keep evcc's battery mode in step with the plan every 30 seconds.

In ``shadow`` mode nothing is written to evcc: each plan and each decision are logged and
recorded, so the planner can run beside another controller and be judged before it takes over.
In ``active`` mode the current quarter-hour's mode is sent to evcc every 30 seconds; evcc drops an
external mode 60 seconds after the last call, so a planner that stops or fails leaves the battery
in evcc's normal operation within a minute.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from evcc_battery_planner import forecast
from evcc_battery_planner.evcc import Evcc, EvccError, State
from evcc_battery_planner.model import Battery
from evcc_battery_planner.optimise import Step, plan
from evcc_battery_planner.temperature import CellTemperature, OpenMeteo, SourceError

logger = logging.getLogger(__name__)

#: Seconds between plans: one per quarter-hour price slot.
PLAN_SECONDS = 900
#: Seconds between renewals of evcc's battery mode; evcc drops it after 60.
KEEP_SECONDS = 30
#: A plan older than this is not acted on; in active mode evcc then falls back to normal.
PLAN_MAX_AGE = timedelta(minutes=35)
HISTORY_MAX_AGE = timedelta(hours=1)
WEATHER_MAX_AGE = timedelta(hours=3)
#: kW a protected charging point must draw to count as charging.
CHARGING_KW = 0.3

LOG_FILE = "evcc-battery-planner.log"
#: The latest plan in full.
PLAN_FILE = "plan.json"
#: One line per quarter-hour's decision, for judging the planner afterwards.
DECISIONS_FILE = "decisions.jsonl"
#: Written after every plan and every failed attempt; the health probe checks its age.
STATUS_FILE = "status.json"


class PlanError(RuntimeError):
    """A plan could not be made."""


@dataclass(frozen=True)
class Parameters:
    """How the planner behaves, apart from the battery itself."""

    active: bool = False
    #: Charging points (counted from 1) the battery must not cover.
    protected_loadpoints: frozenset[int] = frozenset()
    #: Exports are worth the grid price (net metering) instead of the feed-in tariff.
    export_at_grid_price: bool = False


@dataclass
class Plan:
    """One plan and what it was made from."""

    made_at: datetime
    start: datetime
    steps: list[Step]
    soc: float
    cell_c: float | None
    outdoor_c: float | None
    prices: list[float]


@dataclass
class Controller:
    """Makes plans and turns them into evcc battery modes."""

    evcc: Evcc
    battery: Battery
    params: Parameters
    data_dir: Path
    cell_temperature: CellTemperature | None = None
    weather: OpenMeteo | None = None
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    on_plan: Callable[[], None] = lambda: None
    current: Plan | None = None
    last_action: str | None = None
    last_quarter: datetime | None = None
    _history: dict[datetime, float] = field(default_factory=dict)
    _history_at: datetime | None = None
    _forecast: list[tuple[datetime, float]] = field(default_factory=list)
    _forecast_at: datetime | None = None

    async def _load_history(self, now: datetime, state: State) -> dict[datetime, float]:
        """The battery's share of the house's use per quarter-hour, refreshed hourly."""
        if self._history_at is None or now - self._history_at > HISTORY_MAX_AGE:
            since = forecast.quarter_start(now) - timedelta(days=forecast.HISTORY_DAYS + 1)
            energy = await self.evcc.energy(since, now)
            protected = {
                lp.title for lp in state.loadpoints if lp.number in self.params.protected_loadpoints
            }
            self._history = forecast.battery_load(energy, protected)
            self._history_at = now
        return self._history

    async def _load_weather(self, now: datetime) -> list[tuple[datetime, float]]:
        """The outdoor forecast, refreshed every few hours; the last one when it fails."""
        if self.weather is not None and (
            self._forecast_at is None or now - self._forecast_at > WEATHER_MAX_AGE
        ):
            try:
                self._forecast = await self.weather.hourly()
                self._forecast_at = now
            except SourceError as error:
                logger.warning("%s; keeping the previous outdoor forecast", error)
        return self._forecast

    async def make_plan(self) -> Plan:
        """Gather the inputs and plan; raises PlanError or EvccError when it cannot."""
        now = self.clock()
        state = await self.evcc.state()
        if state.battery.capacity_kwh <= 0:
            raise PlanError("evcc reports no battery capacity")
        battery = replace(
            self.battery,
            capacity_kwh=state.battery.capacity_kwh,
            min_soc=state.battery.min_soc / 100,
            max_soc=state.battery.max_soc / 100,
        )
        cell_c = None
        if battery.temperature_aware:
            if self.cell_temperature is None:
                raise PlanError("a charge curve is set but no cell temperature source")
            try:
                cell_c = await self.cell_temperature.read()
            except SourceError as error:
                raise PlanError(str(error)) from error
        weather = await self._load_weather(now)
        outdoor_now = forecast.interpolate(weather, now)
        history = await self._load_history(now, state)
        grid = await self.evcc.rates("grid")
        feedin = [] if self.params.export_at_grid_price else await self.evcc.rates("feedin")
        solar = await self.evcc.rates("solar")
        slots = forecast.build_slots(
            now,
            grid,
            feedin,
            solar,
            history,
            weather,
            outdoor_now if outdoor_now is not None else (cell_c if cell_c is not None else 10.0),
            self.params.export_at_grid_price,
        )
        if not slots:
            raise PlanError("evcc has no grid prices from now on")
        stored = max(state.battery.soc / 100 * battery.capacity_kwh, battery.min_kwh)
        steps = plan(
            battery,
            slots,
            stored,
            cell_c if cell_c is not None else 15.0,
            forecast.terminal_price(slots),
        )
        return Plan(
            now,
            forecast.quarter_start(now),
            steps,
            state.battery.soc,
            cell_c,
            outdoor_now,
            [s.buy for s in slots],
        )

    async def tick_plan(self) -> bool:
        """Make and record a plan; a failure is logged and recorded, never raised."""
        try:
            self.current = await self.make_plan()
        except (PlanError, EvccError) as error:
            logger.error("planning failed: %s", error)
            self._write_status(str(error))
            return False
        self._record_plan(self.current)
        logger.info("%s", describe(self.current))
        self.on_plan()
        return True

    def current_action(self, now: datetime) -> str | None:
        """The plan's action for this quarter-hour, None without a fresh plan covering it."""
        plan_ = self.current
        if plan_ is None or now - plan_.made_at > PLAN_MAX_AGE:
            return None
        index = int((forecast.quarter_start(now) - plan_.start) / forecast.QUARTER)
        return plan_.steps[index].action if 0 <= index < len(plan_.steps) else None

    async def tick_keep(self) -> None:
        """Turn this quarter-hour's action into a battery mode, and send or log it."""
        now = self.clock()
        action = self.current_action(now)
        if action == "normal" and self.params.protected_loadpoints:
            try:
                state = await self.evcc.state()
            except EvccError as error:
                logger.warning("%s; holding the battery to be safe", error)
                action = "hold"
            else:
                if any(
                    lp.number in self.params.protected_loadpoints
                    and (lp.charging or lp.power_kw > CHARGING_KW)
                    for lp in state.loadpoints
                ):
                    action = "hold"
        quarter = forecast.quarter_start(now)
        if action != self.last_action:
            verb = "battery mode" if self.params.active else "would set battery mode"
            logger.info("%s %s", verb, action or "evcc's own (no fresh plan)")
            self.last_action = action
        if quarter != self.last_quarter and action is not None:
            self._record_decision(now, action)
            self.last_quarter = quarter
        if self.params.active and action is not None:
            try:
                await self.evcc.set_battery_mode(action)
            except EvccError as error:
                logger.error("setting the battery mode failed: %s", error)

    async def release(self) -> None:
        """In active mode, hand the battery back to evcc at once."""
        if not self.params.active:
            return
        try:
            await self.evcc.release_battery()
            logger.info("released the battery to evcc")
        except EvccError as error:
            logger.warning("releasing the battery failed (evcc drops it within 60 s): %s", error)

    def _record_plan(self, plan_: Plan) -> None:
        """Overwrite plan.json with the plan, and the status file."""
        body = {
            "made_at": plan_.made_at.isoformat(),
            "soc": plan_.soc,
            "cell_c": plan_.cell_c,
            "outdoor_c": plan_.outdoor_c,
            "steps": [
                {
                    "at": (plan_.start + forecast.QUARTER * k).isoformat(),
                    "action": s.action,
                    "stored_kwh": round(s.stored_kwh, 2),
                    "cell_c": round(s.cell_c, 1),
                    "battery_kw": round(s.battery_kw, 2),
                    "grid_kw": round(s.grid_kw, 2),
                    "price": price,
                    "cost": round(s.cost, 4),
                }
                for k, (s, price) in enumerate(zip(plan_.steps, plan_.prices, strict=True))
            ],
        }
        self._write(PLAN_FILE, json.dumps(body))
        self._write_status(None)

    def _record_decision(self, now: datetime, action: str) -> None:
        """Append this quarter-hour's decision to decisions.jsonl."""
        plan_ = self.current
        line = {
            "at": forecast.quarter_start(now).isoformat(),
            "action": action,
            "mode": "active" if self.params.active else "shadow",
            "plan_made_at": plan_.made_at.isoformat() if plan_ else None,
            "soc": plan_.soc if plan_ else None,
            "cell_c": plan_.cell_c if plan_ else None,
        }
        self.data_dir.mkdir(parents=True, exist_ok=True)
        with (self.data_dir / DECISIONS_FILE).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(line) + "\n")

    def _write_status(self, error: str | None) -> None:
        """The status file: when the last plan was made, and the last error."""
        status = {
            "at": self.clock().isoformat(),
            "planned_at": self.current.made_at.isoformat() if self.current else None,
            "error": error,
        }
        self._write(STATUS_FILE, json.dumps(status))

    def _write(self, name: str, text: str) -> None:
        """Write a file in the data directory atomically."""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.data_dir / f"{name}.tmp"
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(self.data_dir / name)


def describe(plan_: Plan) -> str:
    """One log line for a plan."""
    first = plan_.steps[0]
    end = plan_.start + forecast.QUARTER * len(plan_.steps)
    charging = sum(1 for s in plan_.steps if s.action == "charge")
    cell = f", coldest cell {plan_.cell_c:.0f} °C" if plan_.cell_c is not None else ""
    outdoor = f", {plan_.outdoor_c:.1f} °C outside" if plan_.outdoor_c is not None else ""
    return (
        f"plan: {first.action} now (charge level {plan_.soc:.0f}%{cell}{outdoor}); "
        f"{len(plan_.steps)} quarter-hours to {end.astimezone():%d %b %H:%M}, {charging} charging, "
        f"expected cost {sum(s.cost for s in plan_.steps):.2f}"
    )
