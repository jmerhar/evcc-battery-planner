"""Where the battery's coldest-cell temperature comes from, and the outdoor forecast.

evcc does not report cell temperatures, so a temperature-aware plan needs a source of its own:
any HTTP endpoint answering JSON (a Home Assistant sensor, an MQTT bridge, a small script), or an
InfluxDB 3 query over data already being recorded.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any, Protocol

import httpx2
from jigkit.influx.sink import Influx3Sink, QueryError

TIMEOUT_SECONDS = 20.0
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"


class SourceError(RuntimeError):
    """A temperature could not be read."""


def _celsius(value: Any) -> float:
    """``value`` as a finite temperature; raises ValueError otherwise."""
    number = float(value)
    if not math.isfinite(number) or not -60.0 <= number <= 100.0:
        raise ValueError(f"{value!r} is not a cell temperature")
    return number


class CellTemperature(Protocol):
    """Reads the coldest cell's temperature in °C."""

    async def read(self) -> float:
        """The current temperature; raises SourceError when it cannot be read."""
        ...


def json_path(body: Any, path: str) -> Any:
    """The value at a dotted ``path`` in JSON: ``state``, ``attributes.temp``, ``cells.0.min``."""
    value = body
    for key in filter(None, path.split(".")):
        if isinstance(value, list) and key.lstrip("-").isdigit():
            value = value[int(key)]
        elif isinstance(value, dict):
            value = value[key]
        else:
            raise KeyError(key)
    return value


class HttpTemperature:
    """A temperature from a JSON endpoint, at a dotted path in its answer."""

    def __init__(
        self, client: httpx2.AsyncClient, url: str, path: str, token: str | None = None
    ) -> None:
        self._client = client
        self._url = url
        self._path = path
        self._headers = {"Authorization": f"Bearer {token}"} if token else {}

    async def read(self) -> float:
        """The value at the path, as a number."""
        try:
            response = await self._client.get(
                self._url, headers=self._headers, timeout=TIMEOUT_SECONDS
            )
        except httpx2.RequestError as error:
            raise SourceError(f"temperature: {type(error).__name__}") from error
        if not response.is_success:
            raise SourceError(f"temperature: HTTP {response.status_code}")
        try:
            return _celsius(json_path(response.json(), self._path))
        except (KeyError, IndexError, TypeError, ValueError) as error:
            raise SourceError(f"temperature: nothing usable at {self._path!r} ({error})") from error


class InfluxTemperature:
    """A temperature from an InfluxDB 3 SQL query returning one row with one value column.

    A ``time`` column may come along; any other column besides the value is refused, so a query
    whose intended column is empty fails instead of reading a neighbour.
    """

    def __init__(self, sink: Influx3Sink, sql: str) -> None:
        self._sink = sink
        self._sql = sql

    async def read(self) -> float:
        """The value column of the first row."""
        try:
            rows = await self._sink.query(self._sql)
        except (QueryError, ValueError) as error:
            raise SourceError(f"temperature: {error}") from error
        if not rows or not isinstance(rows[0], dict):
            raise SourceError("temperature: the query returned no row")
        values = [v for k, v in rows[0].items() if k != "time"]
        if len(values) != 1:
            count = len(values)
            raise SourceError(f"temperature: the query must return one value column, not {count}")
        try:
            return _celsius(values[0])
        except (TypeError, ValueError) as error:
            raise SourceError(f"temperature: not a number ({values[0]!r})") from error


class OpenMeteo:
    """Hourly outdoor temperature forecast for a location."""

    def __init__(
        self,
        client: httpx2.AsyncClient,
        latitude: float,
        longitude: float,
        url: str = OPEN_METEO_URL,
    ) -> None:
        self._client = client
        self._params = {
            "latitude": latitude,
            "longitude": longitude,
            "hourly": "temperature_2m",
            "forecast_days": 3,
            "past_days": 1,
            "timezone": "UTC",
        }
        self._url = url

    async def hourly(self) -> list[tuple[datetime, float]]:
        """(UTC hour, °C) from yesterday to three days ahead."""
        try:
            response = await self._client.get(
                self._url, params=self._params, timeout=TIMEOUT_SECONDS
            )
        except httpx2.RequestError as error:
            raise SourceError(f"Open-Meteo: {type(error).__name__}") from error
        if not response.is_success:
            raise SourceError(f"Open-Meteo: HTTP {response.status_code}")
        try:
            hourly = response.json()["hourly"]
            return [
                (datetime.fromisoformat(t).replace(tzinfo=UTC), float(v))
                for t, v in zip(hourly["time"], hourly["temperature_2m"], strict=True)
                if v is not None
            ]
        except (KeyError, TypeError, ValueError) as error:
            raise SourceError(f"Open-Meteo: unexpected answer ({error})") from error


def interpolate(points: list[tuple[datetime, float]], at: datetime) -> float | None:
    """The value at ``at`` between hourly points; the nearest end outside them; None without any."""
    if not points:
        return None
    if at <= points[0][0]:
        return points[0][1]
    for (t0, v0), (t1, v1) in zip(points, points[1:], strict=False):
        if t0 <= at <= t1:
            return v0 + (v1 - v0) * ((at - t0) / (t1 - t0))
    return points[-1][1]
