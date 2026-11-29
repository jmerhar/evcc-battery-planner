"""Plans from a stand-in evcc, and the modes they become, in shadow and active mode."""

import json
from datetime import timedelta

import pytest

from evcc_battery_planner.controller import (
    DECISIONS_FILE,
    PLAN_FILE,
    PLAN_MAX_AGE,
    STATUS_FILE,
    Controller,
    Parameters,
    PlanError,
    describe,
)
from evcc_battery_planner.evcc import Evcc
from evcc_battery_planner.model import Battery
from evcc_battery_planner.temperature import SourceError

from .conftest import COLD, NOW, PLAIN, START, Clock


class Temperature:
    def __init__(self, value=6.0, fail=False):
        self.value, self.fail, self.calls = value, fail, 0

    async def read(self):
        self.calls += 1
        if self.fail:
            raise SourceError("temperature: sensor offline")
        return self.value


class Weather:
    def __init__(self, fail=False):
        self.fail, self.calls = fail, 0

    async def hourly(self):
        self.calls += 1
        if self.fail:
            raise SourceError("Open-Meteo: HTTP 500")
        return [(START + timedelta(hours=h), 2.0) for h in range(-24, 72)]


def armed(ctl):
    """A controller whose last mode call just succeeded, so the next one goes straight to evcc."""
    ctl._call_ok_at = ctl.clock.now
    return ctl


def make(fake, tmp_path, battery=PLAIN, active=False, protect=frozenset({1}), **kwargs):
    return Controller(
        Evcc(fake.client(), "http://evcc"),
        battery,
        Parameters(active=active, protected_loadpoints=protect),
        tmp_path,
        clock=Clock(),
        **kwargs,
    )


async def test_plan_from_evcc(fake, tmp_path):
    ctl = make(fake, tmp_path)
    plan = await ctl.make_plan()
    assert len(plan.steps) == 16 and plan.cell_c is None and plan.soc == 10.0
    assert any(s.action == "charge" for s in plan.steps[:8])
    assert all(s.action == "normal" for s in plan.steps[8:])


async def test_evcc_overrides_the_capacity_and_limits(fake, tmp_path):
    fake.capacity, fake.min_soc, fake.max_soc, fake.soc = 20.0, 20.0, 80.0, 50.0
    plan = await make(fake, tmp_path).make_plan()
    assert plan.steps[0].stored_kwh == pytest.approx(10.0)
    assert max(s.stored_kwh for s in plan.steps) <= 16.0 + 1e-6
    assert min(s.stored_kwh for s in plan.steps) >= 4.0 - 1e-6


async def test_no_capacity_or_prices_is_an_error(fake, tmp_path):
    fake.capacity = 0
    with pytest.raises(PlanError, match="capacity"):
        await make(fake, tmp_path).make_plan()
    fake.capacity, fake.grid = 10.0, []
    with pytest.raises(PlanError, match="grid prices"):
        await make(fake, tmp_path).make_plan()


async def test_temperature_aware_plan(fake, tmp_path):
    temp, weather = Temperature(3.0), Weather()
    plan = await make(fake, tmp_path, COLD, cell_temperature=temp, weather=weather).make_plan()
    assert plan.cell_c == 3.0 and plan.outdoor_c == pytest.approx(2.0)
    assert temp.calls == 1


async def test_temperature_aware_plan_needs_a_reading(fake, tmp_path):
    with pytest.raises(PlanError, match="no cell temperature source"):
        await make(fake, tmp_path, COLD).make_plan()
    with pytest.raises(PlanError, match="sensor offline"):
        await make(fake, tmp_path, COLD, cell_temperature=Temperature(fail=True)).make_plan()


async def test_history_and_weather_are_cached(fake, tmp_path):
    weather = Weather()
    ctl = make(fake, tmp_path, weather=weather)
    await ctl.make_plan()
    await ctl.make_plan()
    history_calls = sum(1 for r in fake.requests if r.url.path == "/api/history/energy")
    assert history_calls == 1 and weather.calls == 1
    ctl.clock.now = NOW + timedelta(hours=4)
    fake.grid = fake.grid + [
        {
            "start": (START + timedelta(hours=4)).isoformat(),
            "end": (START + timedelta(hours=5)).isoformat(),
            "value": 0.3,
        }
    ]
    await ctl.make_plan()
    assert (
        sum(1 for r in fake.requests if r.url.path == "/api/history/energy") == 2
        and weather.calls == 2
    )


async def test_a_failed_forecast_keeps_the_last_one(fake, tmp_path):
    weather = Weather()
    ctl = make(fake, tmp_path, weather=weather)
    await ctl.make_plan()
    weather.fail = True
    ctl.clock.now = NOW + timedelta(hours=4)
    fake.grid = [
        {
            "start": (START + timedelta(hours=4)).isoformat(),
            "end": (START + timedelta(hours=5)).isoformat(),
            "value": 0.3,
        }
    ]
    plan = await ctl.make_plan()
    assert plan.outdoor_c == pytest.approx(2.0)


async def test_protected_charging_point_is_left_out_of_the_load(fake, tmp_path):
    fake.car_kwh = 3.0
    protected = await make(fake, tmp_path).make_plan()
    covered = await make(fake, tmp_path, protect=frozenset()).make_plan()
    assert sum(s.grid_kw for s in covered.steps) > sum(s.grid_kw for s in protected.steps) + 10


async def test_net_metering_skips_the_feed_in_tariff(fake, tmp_path):
    fake.feedin = None
    ctl = Controller(
        Evcc(fake.client(), "http://evcc"),
        PLAIN,
        Parameters(export_at_grid_price=True),
        tmp_path,
        clock=Clock(),
    )
    await ctl.make_plan()
    assert not any(r.url.path == "/api/tariff/feedin" for r in fake.requests)


async def test_tick_plan_records_plan_and_status(fake, tmp_path):
    beats = []
    ctl = make(fake, tmp_path, on_plan=lambda: beats.append(1))
    assert await ctl.tick_plan()
    body = json.loads((tmp_path / PLAN_FILE).read_text())
    assert len(body["steps"]) == 16 and body["steps"][0]["at"] == START.isoformat()
    status = json.loads((tmp_path / STATUS_FILE).read_text())
    assert status["planned_at"] == NOW.isoformat() and status["error"] is None
    assert beats == [1]


async def test_tick_plan_failure_is_recorded_not_raised(fake, tmp_path):
    fake.fail = {"/api/state": 500}
    ctl = make(fake, tmp_path)
    assert not await ctl.tick_plan()
    assert "HTTP 500" in json.loads((tmp_path / STATUS_FILE).read_text())["error"]


async def test_shadow_mode_never_writes(fake, tmp_path):
    ctl = make(fake, tmp_path)
    await ctl.tick_plan()
    await ctl.tick_keep()
    assert fake.modes == [] and ctl.last_action is not None
    lines = (tmp_path / DECISIONS_FILE).read_text().splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["mode"] == "shadow"


async def test_active_mode_renews_and_records_once_per_quarter(fake, tmp_path):
    ctl = make(fake, tmp_path, active=True)
    await ctl.tick_plan()
    armed(ctl)
    await ctl.tick_keep()
    await ctl.tick_keep()
    action = ctl.current.steps[0].action
    assert (
        fake.modes
        == [{"normal": "normal", "hold": "holddischarge", "charge": "charge"}[action]] * 2
    )
    assert len((tmp_path / DECISIONS_FILE).read_text().splitlines()) == 1
    ctl.clock.now = NOW + timedelta(minutes=15)
    armed(ctl)
    await ctl.tick_keep()
    assert len((tmp_path / DECISIONS_FILE).read_text().splitlines()) == 2


async def test_normal_becomes_hold_while_a_protected_point_charges(fake, tmp_path):
    fake.loadpoints = [{"title": "Car", "charging": True, "chargePower": 7000}]
    ctl = make(fake, tmp_path, active=True)
    await ctl.tick_plan()
    armed(ctl)
    ctl.current.steps = [ctl.current.steps[8]] * 16  # a normal step
    assert ctl.current.steps[0].action == "normal"
    await ctl.tick_keep()
    assert fake.modes == ["holddischarge"]


async def test_normal_stays_normal_when_nothing_is_protected(fake, tmp_path):
    fake.loadpoints = [{"title": "Car", "charging": True, "chargePower": 7000}]
    ctl = make(fake, tmp_path, active=True, protect=frozenset())
    await ctl.tick_plan()
    armed(ctl)
    ctl.current.steps = [ctl.current.steps[8]] * 16
    await ctl.tick_keep()
    assert fake.modes == ["normal"]


async def test_unknown_charging_state_holds_to_be_safe(fake, tmp_path):
    ctl = make(fake, tmp_path, active=True)
    await ctl.tick_plan()
    armed(ctl)
    ctl.current.steps = [ctl.current.steps[8]] * 16
    fake.fail = {"/api/state": 500}
    await ctl.tick_keep()
    assert fake.modes == ["holddischarge"]


async def test_stale_plan_stops_renewing(fake, tmp_path):
    ctl = make(fake, tmp_path, active=True)
    await ctl.tick_plan()
    ctl.clock.now = NOW + PLAN_MAX_AGE + timedelta(minutes=1)
    await ctl.tick_keep()
    assert fake.modes == [] and ctl.last_action is None


async def test_a_plan_that_does_not_cover_now_has_no_action(fake, tmp_path):
    ctl = make(fake, tmp_path)
    await ctl.tick_plan()
    assert ctl.current_action(NOW - timedelta(minutes=30)) is None
    assert ctl.current_action(NOW + timedelta(hours=5)) is None


async def test_a_failed_mode_write_is_logged(fake, tmp_path, caplog):
    ctl = make(fake, tmp_path, active=True)
    await ctl.tick_plan()
    armed(ctl)
    fake.fail = {"/api/batterymode": 500}
    await ctl.tick_keep()
    assert "setting the battery mode failed" in caplog.text


async def test_release_only_in_active_mode(fake, tmp_path, caplog):
    await make(fake, tmp_path).release()
    assert fake.released == 0
    await make(fake, tmp_path, active=True).release()
    assert fake.released == 1
    fake.fail = {"/api/batterymode": 500}
    await make(fake, tmp_path, active=True).release()
    assert "releasing the battery failed" in caplog.text


async def test_describe(fake, tmp_path):
    plan = await make(
        fake, tmp_path, COLD, cell_temperature=Temperature(3.0), weather=Weather()
    ).make_plan()
    text = describe(plan)
    assert "coldest cell 3 °C" in text and "outside" in text and "quarter-hours" in text
    assert "coldest cell" not in describe(await make(fake, tmp_path).make_plan())


def test_battery_is_frozen():
    with pytest.raises(AttributeError):
        PLAIN.capacity_kwh = 3  # type: ignore[misc]
    assert isinstance(PLAIN, Battery)
