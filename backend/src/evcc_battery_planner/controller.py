"""Plan every quarter-hour, and keep evcc's battery mode in step with the plan every 30 seconds.

In ``shadow`` mode nothing is written to evcc: each plan and each decision are logged and
recorded, so the planner can run beside another controller and be judged before it takes over.
In ``active`` mode the current quarter-hour's mode is sent to evcc every 30 seconds. evcc drops an
external mode a minute (plus up to one control cycle) after the last call, so a planner that stops
leaves the battery in evcc's normal operation.

evcc 0.320 and earlier start that watchdog only when an external mode is set while its timer is
clear, and clear the timer one control cycle after the watchdog fires; a call landing in between
leaves the battery without a watchdog (evcc#36730, fixed upstream by checking the expiry in the
control loop). So after any gap in the calls, the planner first hands the battery back to evcc and
waits longer than a control cycle before setting a mode again, which works on either.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path

from evcc_battery_planner import forecast
from evcc_battery_planner.evcc import MODES, Evcc, EvccError, State
from evcc_battery_planner.model import Battery
from evcc_battery_planner.optimise import Step, plan
from evcc_battery_planner.temperature import CellTemperature, OpenMeteo, SourceError

logger = logging.getLogger(__name__)

#: Seconds between plans: one per quarter-hour price slot, made just after each quarter-hour starts.
PLAN_SECONDS = 900
#: Seconds between renewals of evcc's battery mode; evcc drops it a minute after the last.
KEEP_SECONDS = 30
#: A plan older than this is not acted on; in active mode evcc then falls back to normal.
PLAN_MAX_AGE = timedelta(minutes=35)
#: A gap between successful mode calls longer than this may have let evcc's watchdog fire.
CALL_GAP = timedelta(seconds=50)
#: How long to leave the battery to evcc after handing it back, so that evcc's control cycle
#: (30 s by default) clears its watchdog timer before the next mode is set.
REARM_WAIT = timedelta(seconds=75)
HISTORY_MAX_AGE = timedelta(hours=1)
WEATHER_MAX_AGE = timedelta(hours=3)
#: kW a protected charging point must draw to count as charging.
CHARGING_KW = 0.3
#: Capacity below which evcc's figure is taken to be a count of batteries without a capacity.
MIN_CAPACITY_KWH = 1.5

LOG_FILE = "evcc-battery-planner.log"
#: The latest plan in full.
PLAN_FILE = "plan.json"
#: One line per quarter-hour and per change of action, for judging the planner afterwards.
DECISIONS_FILE = "decisions.jsonl"
#: Written after every plan and every failed attempt; the health probe checks its age.
STATUS_FILE = "status.json"


class PlanError(RuntimeError):
    """A plan could not be made."""


@dataclass(frozen=True)
class Parameters:
    """How the planner behaves, apart from the battery's limits and thermal model."""

    active: bool = False
    #: Charging points (counted from 1) the battery must not cover.
    protected_loadpoints: frozenset[int] = frozenset()
    #: Exports are worth the grid price (net metering) instead of the feed-in tariff.
    export_at_grid_price: bool = False
    #: Overrides of what evcc reports: capacity in kWh, charge levels in percent.
    capacity_kwh: float | None = None
    min_soc: float | None = None
    max_soc: float | None = None
    #: The zone whose clock the house's daily rhythm follows.
    zone: tzinfo = UTC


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


def resolve_battery(base: Battery, state: State, params: Parameters) -> Battery:
    """The battery with capacity and charge levels from the settings or evcc; PlanError if unset."""
    capacity = params.capacity_kwh or state.battery.capacity_kwh
    if capacity is None or capacity < MIN_CAPACITY_KWH:
        raise PlanError("evcc doesn't report the battery's capacity; set CAPACITY_KWH")
    min_soc = params.min_soc if params.min_soc is not None else state.battery.min_soc
    if min_soc is None:
        raise PlanError("evcc doesn't report the battery's minimum charge level; set MIN_SOC")
    max_soc = params.max_soc if params.max_soc is not None else state.battery.max_soc
    if not 0 <= min_soc < max_soc <= 100:
        raise PlanError(f"minimum charge level {min_soc:g}% must be below maximum {max_soc:g}%")
    return replace(base, capacity_kwh=capacity, min_soc=min_soc / 100, max_soc=max_soc / 100)


def protected_titles(state: State, numbers: frozenset[int]) -> set[str]:
    """The titles of the protected charging points; PlanError when one cannot be told apart.

    evcc's energy history names charging points by title, so a protected point needs a title of
    its own.
    """
    by_number = {lp.number: lp for lp in state.loadpoints}
    titles = set()
    for number in sorted(numbers):
        lp = by_number.get(number)
        if lp is None:
            raise PlanError(
                f"PROTECT_LOADPOINTS names charging point {number}, which evcc doesn't have"
            )
        if not lp.title:
            raise PlanError(
                f"charging point {number} has no title in evcc; give it one to protect it"
            )
        if sum(1 for other in state.loadpoints if other.title == lp.title) > 1:
            raise PlanError(f"charging points share the title {lp.title!r}; give each its own")
        titles.add(lp.title)
    return titles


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
    #: Called after a plan while evcc accepts the planner's modes (always in shadow mode).
    on_plan: Callable[[], None] = lambda: None
    current: Plan | None = None
    last_action: str | None = None
    _recorded: tuple[datetime, str] | None = None
    _history: dict[datetime, float] | None = None
    _history_at: datetime | None = None
    _forecast: list[tuple[datetime, float]] = field(default_factory=list)
    _forecast_at: datetime | None = None
    _call_ok_at: datetime | None = None
    _call_failed: bool = False
    _rearm_until: datetime | None = None

    async def _load_history(self, now: datetime, protected: set[str]) -> dict[datetime, float]:
        """The battery's share of the house's use per quarter-hour, refreshed hourly.

        When evcc's history can't be read, the last one read is used; without one, PlanError.
        """
        if (
            self._history is None
            or self._history_at is None
            or now - self._history_at > HISTORY_MAX_AGE
        ):
            since = forecast.quarter_start(now) - timedelta(days=forecast.HISTORY_DAYS + 1)
            try:
                energy = await self.evcc.energy(since, now)
            except EvccError as error:
                if self._history is None:
                    raise PlanError(f"no energy history: {error}") from error
                logger.warning("%s; using the energy history read before", error)
            else:
                self._history = forecast.battery_load(energy, protected)
                self._history_at = now
        return self._history

    async def _load_weather(self, now: datetime) -> list[tuple[datetime, float]]:
        """The outdoor forecast, refreshed every few hours; the last one when it fails."""
        stale = self._forecast_at is None or now - self._forecast_at > WEATHER_MAX_AGE
        if self.weather is not None and stale:
            try:
                self._forecast = await self.weather.hourly()
                self._forecast_at = now
            except SourceError as error:
                logger.warning("%s; keeping the previous outdoor forecast", error)
        return self._forecast

    async def _solar(self) -> list:
        """evcc's solar forecast; none when it can't be read, since solar is optional."""
        try:
            return await self.evcc.rates("solar")
        except EvccError as error:
            logger.warning("%s; planning without a solar forecast", error)
            return []

    async def make_plan(self) -> Plan:
        """Gather the inputs and plan; raises PlanError or EvccError when it cannot."""
        now = self.clock()
        state = await self.evcc.state()
        battery = resolve_battery(self.battery, state, self.params)
        if self.params.active:
            missing = set(MODES.values()) - state.battery.modes
            if not state.battery.controllable or missing:
                raise PlanError(
                    "evcc can't set this battery's modes (normal, holddischarge, charge)"
                )
        protected = protected_titles(state, self.params.protected_loadpoints)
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
        history = await self._load_history(now, protected)
        grid = await self.evcc.rates("grid")
        feedin = [] if self.params.export_at_grid_price else await self.evcc.rates("feedin")
        solar = await self._solar()
        fallback_outdoor = cell_c if cell_c is not None else 10.0
        slots = forecast.build_slots(
            now,
            grid,
            feedin,
            solar,
            history,
            weather,
            outdoor_now if outdoor_now is not None else fallback_outdoor,
            self.params.export_at_grid_price,
            self.params.zone,
        )
        if not slots:
            raise PlanError("evcc has no grid prices from now on")
        stored = min(
            max(state.battery.soc / 100 * battery.capacity_kwh, battery.min_kwh), battery.max_kwh
        )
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
        """Make and record a plan; any failure is logged and recorded, never raised."""
        try:
            self.current = await self.make_plan()
        except (PlanError, EvccError) as error:
            logger.error("planning failed: %s", error)
            self._write_status(str(error))
            return False
        except Exception as error:  # a plan must never take the service down
            logger.exception("planning failed unexpectedly")
            self._write_status(f"unexpected: {error!r}")
            return False
        self._record_plan(self.current)
        logger.info("%s", describe(self.current))
        if not (self.params.active and self._call_failed):
            self.on_plan()
        return True

    def current_action(self, now: datetime) -> str | None:
        """The plan's action for this quarter-hour, None without a fresh plan covering it."""
        plan_ = self.current
        if plan_ is None or now - plan_.made_at > PLAN_MAX_AGE:
            return None
        index = int((forecast.quarter_start(now) - plan_.start) / forecast.QUARTER)
        return plan_.steps[index].action if 0 <= index < len(plan_.steps) else None

    async def _protected_charging(self) -> bool:
        """Whether a protected charging point draws power; True when evcc can't say."""
        try:
            state = await self.evcc.state()
        except EvccError as error:
            logger.warning("%s; holding the battery to be safe", error)
            return True
        return any(
            lp.number in self.params.protected_loadpoints
            and (lp.charging or lp.power_kw > CHARGING_KW)
            for lp in state.loadpoints
        )

    async def tick_keep(self) -> None:
        """Turn this quarter-hour's action into a battery mode, and send or log it."""
        now = self.clock()
        action = self.current_action(now)
        if (
            action == "normal"
            and self.params.protected_loadpoints
            and await self._protected_charging()
        ):
            action = "hold"
        if action != self.last_action:
            verb = "battery mode" if self.params.active else "would set battery mode"
            logger.info("%s %s", verb, action or "evcc's own (no fresh plan)")
            self.last_action = action
        if action is not None:
            self._record_decision(now, action)
        if self.params.active and action is not None:
            await self._call(now, action)

    async def _call(self, now: datetime, action: str) -> None:
        """Send ``action`` to evcc, handing the battery back first after a gap in the calls."""
        gap = self._call_ok_at is None or now - self._call_ok_at > CALL_GAP
        if gap and self._rearm_until is None:
            logger.info(
                "handing the battery to evcc for %ds so its watchdog re-arms", REARM_WAIT.seconds
            )
            try:
                await self.evcc.release_battery()
            except EvccError as error:
                logger.warning("handing the battery back failed: %s", error)
            self._rearm_until = now + REARM_WAIT
            return
        if self._rearm_until is not None:
            if now < self._rearm_until:
                return
            self._rearm_until = None
        try:
            await self.evcc.set_battery_mode(action)
        except EvccError as error:
            logger.error("setting the battery mode failed: %s", error)
            self._call_failed = True
            return
        self._call_ok_at = now
        self._call_failed = False

    async def release(self) -> None:
        """In active mode, hand the battery back to evcc at once."""
        if not self.params.active:
            return
        try:
            await self.evcc.release_battery()
            logger.info("released the battery to evcc")
        except EvccError as error:
            logger.warning(
                "releasing the battery failed (evcc drops it within a minute): %s", error
            )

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
        """Append to decisions.jsonl when a quarter-hour starts or its action changes."""
        quarter = forecast.quarter_start(now)
        if self._recorded == (quarter, action):
            return
        self._recorded = (quarter, action)
        plan_ = self.current
        line = {
            "at": now.isoformat(),
            "quarter": quarter.isoformat(),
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
