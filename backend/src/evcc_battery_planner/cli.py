"""The ``evcc-battery-planner`` command: ``run`` and ``once``."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import signal
import sys
from collections.abc import Sequence
from datetime import datetime, timedelta

import httpx2
from jigkit.heartbeat import Heartbeat
from jigkit.influx.sink import Influx3Sink
from jigkit.logging import configure_logging
from jigkit.scheduler import TickLoop
from pydantic import ValidationError

from evcc_battery_planner.controller import (
    KEEP_SECONDS,
    LOG_FILE,
    PLAN_SECONDS,
    STATUS_FILE,
    Controller,
    describe,
)
from evcc_battery_planner.evcc import Evcc
from evcc_battery_planner.forecast import QUARTER, quarter_start
from evcc_battery_planner.settings import Settings
from evcc_battery_planner.temperature import (
    CellTemperature,
    HttpTemperature,
    InfluxTemperature,
    OpenMeteo,
)

logger = logging.getLogger("evcc_battery_planner")

#: How long after a quarter-hour starts to plan, so evcc has read the new quarter-hour's values.
PLAN_DELAY = timedelta(seconds=20)


def data_dir_problem(settings: Settings) -> str | None:
    """Why the data directory cannot hold the planner's files, or None when it can.

    A status file left by an earlier run is removed, so the health probe waits for this run's
    first plan.
    """
    probe = settings.data_dir / ".write-test"
    try:
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        probe.write_text("", encoding="utf-8")
        probe.unlink()
        (settings.data_dir / STATUS_FILE).unlink(missing_ok=True)
    except OSError as error:
        return (
            f"cannot write to {settings.data_dir}: {error.strerror}. Give the container's user "
            f"(uid {os.getuid()}) write access to the data volume."
        )
    return None


def cell_temperature(settings: Settings, client: httpx2.AsyncClient) -> CellTemperature | None:
    """The configured cell-temperature source, or None."""
    if settings.temperature_url:
        return HttpTemperature(
            client,
            settings.temperature_url,
            settings.temperature_json_path,
            settings.temperature_token,
        )
    if (
        settings.temperature_influx_url
        and settings.temperature_influx_database
        and settings.temperature_influx_query
    ):
        sink = Influx3Sink(
            settings.temperature_influx_url,
            settings.temperature_influx_database,
            settings.temperature_influx_token or "",
            client=client,
        )
        return InfluxTemperature(sink, settings.temperature_influx_query)
    return None


def controller(settings: Settings, client: httpx2.AsyncClient, **kwargs: object) -> Controller:
    """A controller for the configured evcc, battery and sources."""
    weather = None
    if settings.latitude is not None and settings.longitude is not None:
        weather = OpenMeteo(client, settings.latitude, settings.longitude)
    return Controller(
        Evcc(client, settings.evcc_url, settings.evcc_api_key),
        settings.battery(),
        settings.parameters(),
        settings.data_dir,
        cell_temperature=cell_temperature(settings, client),
        weather=weather,
        **kwargs,  # type: ignore[arg-type]
    )


def seconds_to_next_plan(now: datetime) -> float:
    """Seconds until PLAN_DELAY after the next quarter-hour starts."""
    start = quarter_start(now) + QUARTER + PLAN_DELAY
    return (start - now).total_seconds()


async def plan_loop(ctl: Controller, stop: asyncio.Event) -> None:
    """Plan now, then just after every quarter-hour starts, until ``stop`` is set.

    Planning at the start of each quarter-hour means the plan's first step covers that whole
    quarter-hour from a fresh reading of the battery.
    """
    while not stop.is_set():
        await ctl.tick_plan()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), seconds_to_next_plan(ctl.clock()))


async def run(settings: Settings) -> None:
    """Plan every PLAN_SECONDS and keep the mode every KEEP_SECONDS until SIGTERM or SIGINT."""
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    async with httpx2.AsyncClient() as client:
        heartbeat = None
        beat_task = None
        if settings.heartbeat_url:
            heartbeat = Heartbeat(client, settings.heartbeat_url, interval_seconds=PLAN_SECONDS / 2)
            beat_task = asyncio.create_task(heartbeat.run(), name="heartbeat")
        ctl = controller(settings, client, on_plan=heartbeat.beat if heartbeat else lambda: None)

        keeper = TickLoop(ctl.tick_keep, KEEP_SECONDS, name="keeper")
        logger.info(
            "planning the battery behind %s in %s mode%s",
            settings.evcc_url,
            settings.mode,
            " (nothing is written to evcc)" if settings.mode == "shadow" else "",
        )
        planner = asyncio.create_task(plan_loop(ctl, stop), name="planner")
        keeper.start()
        await stop.wait()
        await keeper.stop()
        await planner
        await ctl.release()
        if beat_task:
            beat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await beat_task
    logger.info("stopped")


async def once(settings: Settings) -> int:
    """Plan once and print the plan, writing nothing to evcc."""
    async with httpx2.AsyncClient() as client:
        ctl = controller(settings, client)
        try:
            plan = await ctl.make_plan()
        except Exception as error:  # noqa: BLE001 - one line for the person running the command
            print(f"cannot plan: {error}", file=sys.stderr)
            return 1
    print(describe(plan))
    for k, step in enumerate(plan.steps):
        start = (plan.start + k * QUARTER).astimezone()
        print(
            f"{start:%a %H:%M}  {step.action:6}  {plan.prices[k]:7.4f}"
            f"  stored {step.stored_kwh:5.1f} kWh"
            f"  battery {step.battery_kw:+5.1f} kW  grid {step.grid_kw:+5.1f} kW"
        )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Parse the command line and run the chosen command."""
    parser = argparse.ArgumentParser(prog="evcc-battery-planner", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "run", help="plan every 15 minutes and keep evcc's battery mode until stopped"
    )
    commands.add_parser("once", help="plan once and print the plan (writes nothing)")
    args = parser.parse_args(argv)

    try:
        settings = Settings()
    except ValidationError as error:
        print(f"invalid settings:\n{error}", file=sys.stderr)
        return 2
    # The service keeps its own log in the data volume, so the history survives a container being
    # recreated; the container log is removed with the container.
    log_file = settings.data_dir / LOG_FILE if args.command == "run" else None
    configure_logging(settings.log_level, log_file=log_file)

    if args.command == "run":
        problem = data_dir_problem(settings)
        if problem:
            print(problem, file=sys.stderr)
            return 2
        asyncio.run(run(settings))
        return 0
    return asyncio.run(once(settings))
