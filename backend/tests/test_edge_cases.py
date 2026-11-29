"""Edge cases: what evcc may report, failures on the way, evcc's watchdog, and timing."""

import json
import math
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx2
import pytest
from jigkit.influx.sink import Influx3Sink

from evcc_battery_planner import cli, forecast
from evcc_battery_planner.controller import (
    CALL_GAP,
    DECISIONS_FILE,
    REARM_WAIT,
    STATUS_FILE,
    Controller,
    Parameters,
    PlanError,
)
from evcc_battery_planner.evcc import Evcc, Rate
from evcc_battery_planner.model import Battery, parse_curve
from evcc_battery_planner.optimise import Slot, plan
from evcc_battery_planner.temperature import HttpTemperature, InfluxTemperature, SourceError

from .conftest import NOW, PLAIN, QUARTER, START, Clock, FakeEvcc


def make(fake, tmp_path, active=False, protect=frozenset({1}), **params):
    return Controller(
        Evcc(fake.client(), "http://evcc"),
        PLAIN,
        Parameters(active=active, protected_loadpoints=protect, **params),
        tmp_path,
        clock=Clock(),
    )


# --- what evcc reports about the battery -------------------------------------------------------


async def test_an_unset_maximum_charge_level_means_100(fake, tmp_path):
    fake.max_soc = 0  # evcc's "not configured"
    plan_ = await make(fake, tmp_path).make_plan()
    assert plan_.steps


async def test_minimum_at_or_above_maximum_is_a_plan_error(fake, tmp_path):
    fake.min_soc, fake.max_soc = 60, 50
    with pytest.raises(PlanError, match="below maximum"):
        await make(fake, tmp_path).make_plan()


async def test_unreported_minimum_needs_a_setting(fake, tmp_path):
    fake.min_soc = 0
    with pytest.raises(PlanError, match="MIN_SOC"):
        await make(fake, tmp_path).make_plan()
    plan_ = await make(fake, tmp_path, min_soc=20.0).make_plan()
    assert min(s.stored_kwh for s in plan_.steps) >= 2.0 - 1e-6


async def test_unreported_capacity_needs_a_setting(fake, tmp_path):
    fake.capacity = 0
    with pytest.raises(PlanError, match="CAPACITY_KWH"):
        await make(fake, tmp_path).make_plan()
    plan_ = await make(fake, tmp_path, capacity_kwh=12.0, min_soc=10.0).make_plan()
    assert max(s.stored_kwh for s in plan_.steps) <= 12.0 + 1e-6


async def test_a_count_of_batteries_is_not_a_capacity(fake, tmp_path):
    fake.capacity = 1.0  # what evcc reports for one battery without a capacity
    with pytest.raises(PlanError, match="CAPACITY_KWH"):
        await make(fake, tmp_path).make_plan()


async def test_settings_override_the_reported_charge_levels(fake, tmp_path):
    fake.soc = 50
    plan_ = await make(fake, tmp_path, max_soc=60.0).make_plan()
    assert max(s.stored_kwh for s in plan_.steps) <= 6.0 + 1e-6


async def test_several_batteries_combine():
    def handler(request):
        body = {
            "battery": {
                "soc": 40,
                "capacity": 15,
                "devices": [
                    {
                        "capacity": 10,
                        "minSoc": 10,
                        "maxSoc": 90,
                        "controllable": True,
                        "modes": ["normal", "holddischarge", "charge"],
                    },
                    {
                        "capacity": 5,
                        "minSoc": 20,
                        "maxSoc": 0,
                        "controllable": True,
                        "modes": ["normal", "holddischarge"],
                    },
                    {
                        "capacity": 3,
                        "minSoc": 0,
                        "maxSoc": 95,
                        "controllable": True,
                        "modes": ["normal", "holddischarge", "charge"],
                    },
                ],
            },
            "loadpoints": [],
        }
        return httpx2.Response(200, text=json.dumps(body))

    state = await Evcc(
        httpx2.AsyncClient(transport=httpx2.MockTransport(handler)), "http://e"
    ).state()
    b = state.battery
    assert (b.capacity_kwh, b.min_soc, b.max_soc) == (18.0, 20.0, 90.0)
    assert b.modes == {"normal", "holddischarge"}


async def test_active_mode_needs_a_controllable_battery(fake, tmp_path):
    fake.controllable = False
    with pytest.raises(PlanError, match="can't set"):
        await make(fake, tmp_path, active=True).make_plan()
    await make(fake, tmp_path).make_plan()  # shadow mode plans anyway
    fake.controllable, fake.modes_offered = True, ["normal", "holddischarge"]
    with pytest.raises(PlanError, match="can't set"):
        await make(fake, tmp_path, active=True).make_plan()


# --- protected charging points -----------------------------------------------------------------


async def test_protected_points_must_exist_and_have_their_own_title(fake, tmp_path):
    with pytest.raises(PlanError, match="doesn't have"):
        await make(fake, tmp_path, protect=frozenset({3})).make_plan()
    fake.loadpoints = [{"title": "", "charging": False}]
    with pytest.raises(PlanError, match="no title"):
        await make(fake, tmp_path).make_plan()
    fake.loadpoints = [{"title": "Car"}, {"title": "Car"}]
    with pytest.raises(PlanError, match="share the title"):
        await make(fake, tmp_path).make_plan()


async def test_only_a_protected_point_charging_holds(fake, tmp_path):
    fake.loadpoints = [{"title": "Car", "charging": False}, {"title": "Pump", "charging": True}]
    ctl = make(fake, tmp_path)
    assert not await ctl._protected_charging()
    fake.loadpoints = [{"title": "Car", "chargePower": 1000}, {"title": "Pump"}]
    assert await ctl._protected_charging()
    fake.loadpoints = [{"title": "Car", "chargePower": 200}, {"title": "Pump"}]
    assert not await ctl._protected_charging()


# --- failures on the way -----------------------------------------------------------------------


async def test_history_failure_falls_back_to_the_last_history(fake, tmp_path):
    ctl = make(fake, tmp_path)
    fake.fail = {"/api/history": 400}
    with pytest.raises(PlanError, match="no energy history"):
        await ctl.make_plan()
    fake.fail = {}
    await ctl.make_plan()
    fake.fail = {"/api/history": 400}
    ctl.clock.now = NOW + timedelta(hours=2)
    fake.grid = [
        {
            "start": (START + timedelta(hours=2)).isoformat(),
            "end": (START + timedelta(hours=3)).isoformat(),
            "value": 0.3,
        }
    ]
    assert (await ctl.make_plan()).steps


async def test_history_covers_eight_days(fake, tmp_path):
    await make(fake, tmp_path).make_plan()
    request = next(r for r in fake.requests if r.url.path == "/api/history/energy")
    since = datetime.fromisoformat(request.url.params["from"])
    assert NOW - since >= timedelta(days=8)


async def test_solar_failure_plans_without_solar(fake, tmp_path, caplog):
    fake.fail = {"/api/tariff/solar": 500}
    assert (await make(fake, tmp_path).make_plan()).steps
    assert "without a solar forecast" in caplog.text


async def test_an_unexpected_error_is_recorded_not_raised(fake, tmp_path, monkeypatch):
    ctl = make(fake, tmp_path)

    async def boom():
        raise IndexError("surprise")

    monkeypatch.setattr(ctl, "make_plan", boom)
    assert not await ctl.tick_plan()
    assert "surprise" in json.loads((tmp_path / STATUS_FILE).read_text())["error"]


# --- evcc's watchdog ---------------------------------------------------------------------------


async def test_first_call_hands_the_battery_back_and_waits(fake, tmp_path):
    ctl = make(fake, tmp_path, active=True)
    await ctl.tick_plan()
    await ctl.tick_keep()
    assert fake.released == 1 and fake.modes == []
    ctl.clock.now = NOW + REARM_WAIT - timedelta(seconds=1)
    await ctl.tick_keep()
    assert fake.modes == []
    ctl.clock.now = NOW + REARM_WAIT
    await ctl.tick_keep()
    assert len(fake.modes) == 1 and fake.released == 1
    ctl.clock.now += timedelta(seconds=30)
    await ctl.tick_keep()
    assert len(fake.modes) == 2 and fake.released == 1


async def test_a_gap_between_calls_re_arms_the_watchdog(fake, tmp_path):
    ctl = make(fake, tmp_path, active=True)
    await ctl.tick_plan()
    ctl._call_ok_at = NOW
    ctl.clock.now = NOW + CALL_GAP + timedelta(seconds=1)
    await ctl.tick_keep()
    assert fake.released == 1 and fake.modes == []


async def test_failing_calls_silence_the_heartbeat(fake, tmp_path):
    beats = []
    ctl = make(fake, tmp_path, active=True)
    ctl.on_plan = lambda: beats.append(1)
    await ctl.tick_plan()
    ctl._call_ok_at = ctl.clock.now
    fake.fail = {"/api/batterymode": 500}
    await ctl.tick_keep()
    await ctl.tick_plan()
    assert beats == [1]
    fake.fail = {}
    ctl._call_ok_at = ctl.clock.now
    await ctl.tick_keep()
    await ctl.tick_plan()
    assert beats == [1, 1]


# --- decisions ---------------------------------------------------------------------------------


async def test_a_change_within_a_quarter_is_recorded(fake, tmp_path):
    ctl = make(fake, tmp_path)
    await ctl.tick_plan()
    ctl.current.steps = [ctl.current.steps[8]] * 16  # normal
    await ctl.tick_keep()
    fake.loadpoints = [{"title": "Car", "charging": True}]
    ctl.clock.now += timedelta(seconds=30)
    await ctl.tick_keep()
    await ctl.tick_keep()
    actions = [
        json.loads(line)["action"] for line in (tmp_path / DECISIONS_FILE).read_text().splitlines()
    ]
    assert actions == ["normal", "hold"]


# --- the plan's timing -------------------------------------------------------------------------


def test_the_first_step_lasts_to_the_end_of_its_quarter():
    grid = [Rate(START + i * QUARTER, START + (i + 1) * QUARTER, 0.3) for i in range(3)]
    slots = forecast.build_slots(NOW, grid, [], [], {}, [], 9.0, True)
    assert slots[0].hours == pytest.approx(8 / 60) and slots[1].hours == pytest.approx(0.25)


def test_a_short_first_step_charges_less():
    full = plan(PLAIN, [Slot(0.1, 0.1, 0.0, 15.0), Slot(0.9, 0.9, 10.0, 15.0)], 1.0, 20.0, 0.0)
    short = plan(
        PLAIN, [Slot(0.1, 0.1, 0.0, 15.0, hours=0.05), Slot(0.9, 0.9, 10.0, 15.0)], 1.0, 20.0, 0.0
    )
    assert full[1].stored_kwh - 1.0 == pytest.approx(5 * 0.95 * 0.25)
    assert short[1].stored_kwh - 1.0 == pytest.approx(5 * 0.95 * 0.05)


def test_planning_waits_for_the_next_quarter_hour():
    at = datetime(2026, 11, 30, 12, 7, 30, tzinfo=UTC)
    assert cli.seconds_to_next_plan(at) == pytest.approx(7.5 * 60 + 20)
    assert cli.seconds_to_next_plan(datetime(2026, 11, 30, 12, 0, tzinfo=UTC)) == pytest.approx(920)


def test_load_forecast_keeps_clock_time_across_daylight_saving():
    zone = ZoneInfo("Europe/Amsterdam")
    # 26 Oct 2026, 07:00 local (CET, UTC+1); a week earlier 07:00 local was CEST (UTC+2).
    at = datetime(2026, 10, 26, 6, 0, tzinfo=UTC)
    week_ago_same_clock = datetime(2026, 10, 19, 5, 0, tzinfo=UTC)
    history = {week_ago_same_clock: 7.0, at - timedelta(days=7): 99.0}
    assert forecast.load_forecast(history, at, at, zone) == pytest.approx(7.0)


def test_load_forecast_skips_the_quarter_hour_now_itself():
    history = {START: 99.0, START - timedelta(days=1): 1.0}
    assert forecast.load_forecast(history, START, START + timedelta(days=1)) == pytest.approx(1.0)


def test_terminal_price_is_never_negative():
    slots = [Slot(p, p, 0, 0) for p in (-0.2, -0.1, 0.3)]
    assert forecast.terminal_price(slots) == 0.0
    assert forecast.terminal_price([Slot(p, p, 0, 0) for p in (0.1, 0.2, 0.9)]) == 0.2


def test_energy_grid_ends_at_the_maximum():
    battery = Battery(capacity_kwh=18.6, min_soc=0.05, max_soc=0.9, max_charge_kw=10)
    steps = plan(
        battery, [Slot(0.01, 0.01, 0.0, 15.0)] * 12 + [Slot(0.9, 0.9, 1.0, 15.0)], 1.0, 20.0, 0.9
    )
    assert max(s.stored_kwh for s in steps) <= 18.6 * 0.9 + 1e-6
    with pytest.raises(ValueError, match="above its minimum"):
        plan(Battery(capacity_kwh=10, min_soc=0.5, max_soc=0.5), [Slot(0.1, 0.1, 0, 0)], 5, 20, 0)


# --- inputs that look like numbers -------------------------------------------------------------


def test_curve_rejects_repeats_and_non_finite():
    for bad in ("5:2,5:3", "nan:2,6:3", "5:inf,6:3"):
        with pytest.raises(ValueError):
            parse_curve(bad)


async def test_temperatures_must_be_finite_and_plausible():
    for value in ("nan", "inf", 250):
        client = httpx2.AsyncClient(
            transport=httpx2.MockTransport(
                lambda r, v=value: httpx2.Response(200, text=json.dumps({"state": v}))
            )
        )
        with pytest.raises(SourceError):
            await HttpTemperature(client, "http://t", "state").read()


async def test_influx_temperature_needs_exactly_one_value_column():
    def sink(text):
        client = httpx2.AsyncClient(
            transport=httpx2.MockTransport(lambda r: httpx2.Response(200, text=text))
        )
        return Influx3Sink("http://influx", "db", "t", client=client)

    with pytest.raises(SourceError, match="one value column"):
        await InfluxTemperature(sink(json.dumps([{"a": 1.0, "b": 2.0}])), "q").read()
    with pytest.raises(SourceError):
        await InfluxTemperature(sink("not json"), "q").read()
    with pytest.raises(SourceError, match="no row"):
        await InfluxTemperature(sink(json.dumps(["x"])), "q").read()


def test_fake_capacity_default_is_consistent():
    assert FakeEvcc().capacity == PLAIN.capacity_kwh and not math.isnan(PLAIN.efficiency)
