"""Settings, the command line and the health probe."""

import json
import os
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from evcc_battery_planner import cli, healthcheck
from evcc_battery_planner.controller import STATUS_FILE
from evcc_battery_planner.forecast import quarter_start
from evcc_battery_planner.settings import Settings
from evcc_battery_planner.temperature import HttpTemperature, InfluxTemperature

from .conftest import FakeEvcc, rates

REAL_CLIENT = __import__("httpx2").AsyncClient


def live_fake(**kwargs):
    """A stand-in evcc whose prices start now, for commands that read the real clock."""
    now = quarter_start(datetime.now(UTC))
    return FakeEvcc(
        grid=rates(now, [0.20] * 8 + [0.60] * 8), feedin=rates(now, [0.05] * 16), **kwargs
    )


@pytest.fixture(autouse=True)
def reset_logging():
    """The CLI installs log handlers on the captured streams; remove them after each test."""
    yield
    import logging

    for handler in list(logging.getLogger().handlers):
        logging.getLogger().removeHandler(handler)
        handler.close()


def use_fake(monkeypatch, fake):
    """Make every client the CLI creates talk to ``fake``."""
    monkeypatch.setattr(
        cli.httpx2,
        "AsyncClient",
        lambda *a, **k: REAL_CLIENT(transport=__import__("httpx2").MockTransport(fake.handler)),
    )


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    for key in list(os.environ):
        if key.startswith(
            (
                "TEMPERATURE_",
                "CHARGE_",
                "EVCC_",
                "MODE",
                "PROTECT_",
                "LATITUDE",
                "LONGITUDE",
                "HEARTBEAT",
                "EXPORT_",
            )
        ):
            monkeypatch.delenv(key)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)


def test_defaults_are_shadow_and_plain():
    s = Settings()
    assert s.mode == "shadow" and s.protected() == frozenset()
    assert not s.battery().temperature_aware and not s.parameters().active


def test_protect_and_export(monkeypatch):
    monkeypatch.setenv("PROTECT_LOADPOINTS", "1, 3")
    monkeypatch.setenv("EXPORT_PRICE", "grid")
    monkeypatch.setenv("MODE", "active")
    p = Settings().parameters()
    assert p.protected_loadpoints == {1, 3} and p.export_at_grid_price and p.active
    monkeypatch.setenv("PROTECT_LOADPOINTS", "car")
    with pytest.raises(ValidationError, match="PROTECT_LOADPOINTS"):
        Settings()


def test_charge_curve_needs_a_source_and_a_location(monkeypatch):
    monkeypatch.setenv("CHARGE_CURVE", "5:2,22:10")
    with pytest.raises(ValidationError, match="temperature source"):
        Settings()
    monkeypatch.setenv("TEMPERATURE_URL", "http://ha/api/states/sensor.cell")
    with pytest.raises(ValidationError, match="LATITUDE"):
        Settings()
    monkeypatch.setenv("LATITUDE", "52.0")
    monkeypatch.setenv("LONGITUDE", "4.9")
    s = Settings()
    assert s.battery().charge_curve == ((5.0, 2.0), (22.0, 10.0))
    monkeypatch.setenv("CHARGE_CURVE", "nonsense")
    with pytest.raises(ValidationError):
        Settings()


def with_curve(monkeypatch):
    monkeypatch.setenv("CHARGE_CURVE", "5:2,22:10")
    monkeypatch.setenv("LATITUDE", "52.0")
    monkeypatch.setenv("LONGITUDE", "4.9")


def test_influx_source_needs_all_parts_and_only_one_source(monkeypatch):
    with_curve(monkeypatch)
    monkeypatch.setenv("TEMPERATURE_INFLUX_URL", "http://influx")
    with pytest.raises(ValidationError, match="together"):
        Settings()
    monkeypatch.setenv("TEMPERATURE_INFLUX_DATABASE", "db")
    monkeypatch.setenv("TEMPERATURE_INFLUX_QUERY", "SELECT 1")
    Settings()
    monkeypatch.setenv("TEMPERATURE_URL", "http://t")
    with pytest.raises(ValidationError, match="one temperature source"):
        Settings()


def test_top_soc_and_thermal_settings(monkeypatch):
    monkeypatch.setenv("TOP_SOC", "90")
    monkeypatch.setenv("COOLING_PER_HOUR", "0.3")
    b = Settings().battery()
    assert b.top_soc == pytest.approx(0.9) and b.cooling_per_hour == 0.3


def test_cell_temperature_sources(monkeypatch):
    import httpx2

    client = httpx2.AsyncClient()
    assert cli.cell_temperature(Settings(), client) is None
    with_curve(monkeypatch)
    monkeypatch.setenv("TEMPERATURE_URL", "http://t")
    assert isinstance(cli.cell_temperature(Settings(), client), HttpTemperature)
    monkeypatch.delenv("TEMPERATURE_URL")
    for key, value in (("URL", "http://influx"), ("DATABASE", "db"), ("QUERY", "SELECT 1")):
        monkeypatch.setenv(f"TEMPERATURE_INFLUX_{key}", value)
    assert isinstance(cli.cell_temperature(Settings(), client), InfluxTemperature)


def test_controller_has_weather_only_with_a_location(monkeypatch):
    import httpx2

    client = httpx2.AsyncClient()
    assert cli.controller(Settings(), client).weather is None
    monkeypatch.setenv("LATITUDE", "52")
    monkeypatch.setenv("LONGITUDE", "4.9")
    assert cli.controller(Settings(), client).weather is not None


def test_data_dir_problem(tmp_path):
    (tmp_path / STATUS_FILE).write_text("{}")
    assert cli.data_dir_problem(Settings()) is None
    assert not (tmp_path / STATUS_FILE).exists()
    blocker = tmp_path / "file"
    blocker.write_text("")
    assert "cannot write" in cli.data_dir_problem(Settings(data_dir=blocker / "sub"))


def test_invalid_settings_exit_2(monkeypatch, capsys):
    monkeypatch.setenv("MODE", "auto")
    assert cli.main(["once"]) == 2
    assert "invalid settings" in capsys.readouterr().err


def test_run_refuses_an_unwritable_data_dir(monkeypatch, tmp_path, capsys):
    blocker = tmp_path / "file"
    blocker.write_text("")
    monkeypatch.setenv("DATA_DIR", str(blocker / "sub"))
    assert cli.main(["run"]) == 2
    assert "cannot write" in capsys.readouterr().err


def test_once_prints_the_plan(monkeypatch, capsys):
    fake = live_fake()
    use_fake(monkeypatch, fake)
    assert cli.main(["once"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("plan: ") and out.count("\n") == 17
    assert fake.modes == []


def test_once_reports_failure(monkeypatch, capsys):
    fake = live_fake(fail={"/api/state": 500})
    use_fake(monkeypatch, fake)
    assert cli.main(["once"]) == 1
    assert "cannot plan" in capsys.readouterr().err


async def test_run_plans_keeps_and_releases(monkeypatch):
    import asyncio

    fake = live_fake()
    use_fake(monkeypatch, fake)
    monkeypatch.setenv("MODE", "active")
    monkeypatch.setenv("HEARTBEAT_URL", "http://kuma/push")
    settings = Settings()
    task = asyncio.create_task(cli.run(settings))
    for _ in range(200):
        await asyncio.sleep(0.01)
        if fake.released:
            break
    os.kill(os.getpid(), __import__("signal").SIGTERM)
    await asyncio.wait_for(task, 5)
    # The first keep hands the battery to evcc so its watchdog re-arms; stopping releases it again.
    assert fake.modes == [] and fake.released == 2


def test_healthcheck(tmp_path, capsys):
    assert healthcheck.main() == 1
    (tmp_path / STATUS_FILE).write_text(json.dumps({"at": datetime.now(UTC).isoformat()}))
    assert healthcheck.main() == 0
    old = datetime.now(UTC) - timedelta(hours=2)
    (tmp_path / STATUS_FILE).write_text(json.dumps({"at": old.isoformat()}))
    assert healthcheck.main() == 1
    assert "last status" in capsys.readouterr().err


def test_charge_level_settings(monkeypatch):
    monkeypatch.setenv("TOP_SOC", "0.9")  # a fraction where a percentage is meant
    with pytest.raises(ValidationError):
        Settings()
    monkeypatch.delenv("TOP_SOC")
    monkeypatch.setenv("MIN_SOC", "60")
    monkeypatch.setenv("MAX_SOC", "50")
    with pytest.raises(ValidationError, match="MIN_SOC must be below MAX_SOC"):
        Settings()
    monkeypatch.setenv("MAX_SOC", "90")
    monkeypatch.setenv("CAPACITY_KWH", "12.5")
    p = Settings().parameters()
    assert (p.capacity_kwh, p.min_soc, p.max_soc) == (12.5, 60.0, 90.0)


def test_a_temperature_source_without_a_curve_is_refused(monkeypatch):
    monkeypatch.setenv("TEMPERATURE_URL", "http://t")
    with pytest.raises(ValidationError, match="no CHARGE_CURVE"):
        Settings()


def test_zone_reaches_the_controller(monkeypatch):
    monkeypatch.setenv("TZ", "Europe/Amsterdam")
    assert str(Settings().parameters().zone) == "Europe/Amsterdam"
