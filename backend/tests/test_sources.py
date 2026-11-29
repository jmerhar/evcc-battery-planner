"""The evcc client, the temperature sources and the forecast shaping."""

import json
from datetime import UTC, datetime, timedelta

import httpx2
import pytest
from jigkit.influx.sink import Influx3Sink

from evcc_battery_planner import forecast
from evcc_battery_planner.evcc import Evcc, EvccError, Rate
from evcc_battery_planner.temperature import (
    HttpTemperature,
    InfluxTemperature,
    OpenMeteo,
    SourceError,
    interpolate,
    json_path,
)

from .conftest import NOW, QUARTER, START, FakeEvcc


def client_for(handler):
    return httpx2.AsyncClient(transport=httpx2.MockTransport(handler))


def answer(status=200, body=None, text=None):
    return lambda request: httpx2.Response(
        status, text=text if text is not None else json.dumps(body)
    )


async def test_state(fake):
    fake.loadpoints = [
        {"title": "Car", "charging": True, "chargePower": 7400},
        {"chargePower": None},
    ]
    state = await Evcc(fake.client(), "http://evcc/").state()
    assert (state.battery.soc, state.battery.capacity_kwh, state.battery.min_soc) == (
        10.0,
        10.0,
        10.0,
    )
    assert state.battery.controllable and "charge" in state.battery.modes
    assert state.loadpoints[0].charging and state.loadpoints[0].power_kw == pytest.approx(7.4)
    assert state.loadpoints[1].title == "loadpoint 2" and state.loadpoints[1].power_kw == 0.0


async def test_state_without_a_battery_is_an_error(fake):
    fake.has_battery = False
    with pytest.raises(EvccError, match="no home battery"):
        await Evcc(fake.client(), "http://evcc").state()


async def test_state_unexpected_answer():
    with pytest.raises(EvccError, match="unexpected"):
        await Evcc(client_for(answer(body=[])), "http://evcc").state()


async def test_request_errors():
    evcc = Evcc(client_for(answer(500, text="x")), "http://evcc")
    with pytest.raises(EvccError, match="HTTP 500") as info:
        await evcc.state()
    assert info.value.status == 500
    with pytest.raises(EvccError, match="not JSON"):
        await Evcc(client_for(answer(text="<html>")), "http://evcc").state()

    def refuse(request):
        raise httpx2.ConnectError("refused")

    with pytest.raises(EvccError, match="ConnectError"):
        await Evcc(client_for(refuse), "http://evcc").state()


async def test_api_key_header():
    seen = []

    def handler(request):
        seen.append(request.headers.get("authorization"))
        return httpx2.Response(200, text='{"rates": []}')

    await Evcc(client_for(handler), "http://evcc", "key").rates("grid")
    assert seen == ["Bearer key"]


async def test_rates_and_missing_tariff(fake):
    evcc = Evcc(fake.client(), "http://evcc")
    grid = await evcc.rates("grid")
    assert len(grid) == 16 and grid[0].value == 0.20 and grid[0].start == START
    fake.feedin = None
    assert await evcc.rates("feedin") == []
    fake.fail = {"/api/tariff/solar": 500}
    with pytest.raises(EvccError):
        await evcc.rates("solar")
    with pytest.raises(EvccError, match="unexpected"):
        await Evcc(client_for(answer(body={"rates": [{"start": "x"}]})), "http://evcc").rates(
            "grid"
        )


async def test_energy_history(fake):
    energy = await Evcc(fake.client(), "http://evcc").energy(START - timedelta(hours=1), START)
    assert set(energy) == {("home", "home"), ("loadpoint", "Car"), ("pv", "Solar")}
    assert len(energy[("home", "home")]) == 4
    with pytest.raises(EvccError, match="unexpected"):
        await Evcc(client_for(answer(body=[{"data": [{"energy": 1}]}])), "http://evcc").energy(
            START, START
        )


async def test_battery_mode_and_release(fake):
    evcc = Evcc(fake.client(), "http://evcc")
    await evcc.set_battery_mode("hold")
    await evcc.set_battery_mode("charge")
    await evcc.release_battery()
    assert fake.modes == ["holddischarge", "charge"] and fake.released == 1


def test_json_path():
    body = {"state": "7.5", "attributes": {"cells": [{"min": 3}, {"min": 4}]}}
    assert json_path(body, "state") == "7.5"
    assert json_path(body, "attributes.cells.1.min") == 4
    with pytest.raises(KeyError):
        json_path(body, "state.x")


async def test_http_temperature():
    seen = []

    def handler(request):
        seen.append(request.headers.get("authorization"))
        return httpx2.Response(200, text='{"state": "6.5"}')

    assert await HttpTemperature(client_for(handler), "http://t", "state", "tok").read() == 6.5
    assert seen == ["Bearer tok"]
    with pytest.raises(SourceError, match="nothing usable"):
        await HttpTemperature(
            client_for(answer(body={"state": "unavailable"})), "http://t", "state"
        ).read()
    with pytest.raises(SourceError, match="HTTP 503"):
        await HttpTemperature(client_for(answer(503, text="")), "http://t", "state").read()

    def refuse(request):
        raise httpx2.ConnectError("x")

    with pytest.raises(SourceError, match="ConnectError"):
        await HttpTemperature(client_for(refuse), "http://t", "state").read()


async def test_influx_temperature():
    def rows(body):
        return client_for(answer(body=body))

    sink = Influx3Sink(
        "http://influx", "db", "tok", client=rows([{"time": "2026-11-30T12:00:00", "t": 4.0}])
    )
    assert await InfluxTemperature(sink, "SELECT …").read() == 4.0
    for body, message in (([], "no row"), ([{"t": "x"}], "not a number")):
        sink = Influx3Sink("http://influx", "db", "tok", client=rows(body))
        with pytest.raises(SourceError, match=message):
            await InfluxTemperature(sink, "SELECT …").read()
    sink = Influx3Sink("http://influx", "db", "tok", client=client_for(answer(500, text="boom")))
    with pytest.raises(SourceError):
        await InfluxTemperature(sink, "SELECT …").read()


async def test_open_meteo():
    body = {
        "hourly": {"time": ["2026-11-30T12:00", "2026-11-30T13:00"], "temperature_2m": [4.0, None]}
    }
    weather = OpenMeteo(client_for(answer(body=body)), 52.0, 4.9)
    assert await weather.hourly() == [(datetime(2026, 11, 30, 12, tzinfo=UTC), 4.0)]
    with pytest.raises(SourceError, match="HTTP 500"):
        await OpenMeteo(client_for(answer(500, text="")), 52.0, 4.9).hourly()
    with pytest.raises(SourceError, match="unexpected"):
        await OpenMeteo(client_for(answer(body={})), 52.0, 4.9).hourly()

    def refuse(request):
        raise httpx2.ConnectError("x")

    with pytest.raises(SourceError, match="ConnectError"):
        await OpenMeteo(client_for(refuse), 52.0, 4.9).hourly()


def test_interpolate():
    points = [(START, 0.0), (START + timedelta(hours=1), 4.0)]
    assert interpolate(points, START + timedelta(minutes=30)) == pytest.approx(2.0)
    assert interpolate(points, START - timedelta(hours=1)) == 0.0
    assert interpolate(points, START + timedelta(hours=3)) == 4.0
    assert interpolate([], START) is None


def test_quarter_start_and_value_at():
    assert forecast.quarter_start(NOW) == START
    rates = [Rate(START, START + timedelta(hours=1), 0.3)]
    assert forecast.value_at(rates, START + timedelta(minutes=59)) == 0.3
    assert forecast.value_at(rates, START + timedelta(hours=1)) is None


def test_battery_load_adds_unprotected_charging_points():
    t = START
    energy = {
        ("home", "home"): {t: 0.3},
        ("loadpoint", "Car"): {t: 2.0},
        ("loadpoint", "Heat pump"): {t: 0.4},
        ("pv", "Solar"): {t: 1.0},
    }
    assert forecast.battery_load(energy, {"Car"}) == {t: pytest.approx(0.7)}
    assert forecast.battery_load(energy, set()) == {t: pytest.approx(2.7)}


def test_load_forecast_averages_the_last_week_and_never_uses_the_future():
    at = START + QUARTER
    history = {at - timedelta(days=d): float(d) for d in range(1, 8)}
    assert forecast.load_forecast(history, START, at) == pytest.approx(4.0)
    tomorrow = START + timedelta(days=1, minutes=15)
    history = {tomorrow - timedelta(days=d): 1.0 for d in range(2, 9)} | {
        tomorrow - timedelta(days=1): 99.0
    }
    assert forecast.load_forecast(history, START, tomorrow) == pytest.approx(1.0)
    assert forecast.load_forecast({}, START, at) == forecast.DEFAULT_LOAD_KWH


def test_build_slots():
    grid = [Rate(START + i * QUARTER, START + (i + 1) * QUARTER, 0.3 + i / 100) for i in range(4)]
    hourly_feedin = [Rate(START, START + timedelta(hours=1), 0.07)]
    solar = [Rate(START, START + QUARTER, 2000.0)]
    history = {START - timedelta(days=d): 0.5 for d in range(1, 8)}
    weather = [(START, 0.0), (START + timedelta(hours=1), 4.0)]
    slots = forecast.build_slots(NOW, grid, hourly_feedin, solar, history, weather, 9.0, False)
    assert [s.buy for s in slots] == pytest.approx([0.3, 0.31, 0.32, 0.33])
    assert all(s.sell == 0.07 for s in slots)
    assert slots[0].net_kw == pytest.approx(0.5 / 0.25 - 2.0)
    assert slots[1].net_kw == pytest.approx(forecast.DEFAULT_LOAD_KWH / 0.25)
    assert slots[0].outdoor_c == pytest.approx(0.5)
    net_metering = forecast.build_slots(NOW, grid, [], [], {}, [], 9.0, True)
    assert [s.sell for s in net_metering] == [s.buy for s in net_metering]
    assert all(s.outdoor_c == 9.0 for s in net_metering)
    no_feedin = forecast.build_slots(NOW, grid, [], [], {}, [], 9.0, False)
    assert all(s.sell == 0.0 for s in no_feedin)


def test_build_slots_stops_at_a_gap_in_the_prices():
    grid = [Rate(START, START + QUARTER, 0.3), Rate(START + 2 * QUARTER, START + 3 * QUARTER, 0.3)]
    assert len(forecast.build_slots(NOW, grid, [], [], {}, [], 9.0, True)) == 1
    assert forecast.build_slots(NOW, [], [], [], {}, [], 9.0, True) == []


def test_terminal_price():
    assert forecast.terminal_price([]) == 0.0


def test_fake_has_no_unknown_paths(fake: FakeEvcc):
    assert fake.handler(httpx2.Request("GET", "http://evcc/api/other")).status_code == 404
