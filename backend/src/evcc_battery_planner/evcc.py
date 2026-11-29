"""The parts of evcc's REST API the planner uses."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx2

TIMEOUT_SECONDS = 20.0

#: The battery modes evcc accepts from outside, by the planner's action names.
MODES = {"normal": "normal", "hold": "holddischarge", "charge": "charge"}


class EvccError(RuntimeError):
    """evcc answered with something the planner cannot use."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        #: The HTTP status, when evcc answered with an error.
        self.status = status


@dataclass(frozen=True)
class BatteryState:
    """The home battery as evcc reports it (all batteries together)."""

    soc: float  #: percent
    #: kWh, None unless every battery reports its capacity (evcc otherwise sums what it has)
    capacity_kwh: float | None
    #: percent, the highest discharge reserve any battery reports; None when none reports one
    min_soc: float | None
    #: percent, the lowest charge limit any battery reports; 100 when none reports one
    max_soc: float
    controllable: bool
    #: the modes every battery accepts
    modes: frozenset[str]


@dataclass(frozen=True)
class LoadpointState:
    """One charging point, counted from 1."""

    number: int
    #: as evcc reports it; evcc's energy history names a charging point by this title
    title: str
    charging: bool
    power_kw: float


@dataclass(frozen=True)
class State:
    """What one plan needs from evcc's state."""

    battery: BatteryState
    loadpoints: tuple[LoadpointState, ...]
    currency: str | None


@dataclass(frozen=True)
class Rate:
    """One forecast slot."""

    start: datetime
    end: datetime
    value: float


def _float(value: Any, default: float = 0.0) -> float:
    """``value`` as a float, ``default`` when it is missing or empty."""
    return float(value) if value not in (None, "") else default


class Evcc:
    """A client for one evcc instance.

    The API key, when given, goes in an ``Authorization: Bearer`` header, for an evcc (or a proxy
    in front of it) that requires it.
    """

    def __init__(self, client: httpx2.AsyncClient, url: str, api_key: str | None = None) -> None:
        self._client = client
        self._url = url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        """Send a request; its JSON body, None when empty. Raises EvccError on any failure."""
        try:
            response = await self._client.request(
                method, self._url + path, headers=self._headers, timeout=TIMEOUT_SECONDS, **kwargs
            )
        except httpx2.RequestError as error:
            raise EvccError(f"{method} {path}: {type(error).__name__}") from error
        if not response.is_success:
            raise EvccError(f"{method} {path}: HTTP {response.status_code}", response.status_code)
        if not response.content.strip():
            return None
        try:
            return response.json()
        except ValueError as error:
            raise EvccError(f"{method} {path}: not JSON") from error

    async def state(self) -> State:
        """The battery, the charging points and the currency."""
        body = await self._request("GET", "/api/state")
        try:
            battery = body.get("battery") or {}
            devices = battery.get("devices") or []
            if not devices:
                raise EvccError("evcc has no home battery")
            loadpoints = tuple(
                LoadpointState(
                    number=i + 1,
                    title=str(lp.get("title") or ""),
                    charging=bool(lp.get("charging")),
                    power_kw=_float(lp.get("chargePower")) / 1000,
                )
                for i, lp in enumerate(body.get("loadpoints") or [])
            )
            reserves = [float(d["minSoc"]) for d in devices if _float(d.get("minSoc")) > 0]
            # evcc reports 0 for a limit that isn't configured.
            limits = [float(d["maxSoc"]) for d in devices if _float(d.get("maxSoc")) > 0]
            known = all(_float(d.get("capacity")) > 0 for d in devices)
            capacity = sum(_float(d.get("capacity")) for d in devices) if known else None
            modes = frozenset.intersection(*(frozenset(d.get("modes") or ()) for d in devices))
            return State(
                battery=BatteryState(
                    soc=_float(battery.get("soc")),
                    capacity_kwh=capacity,
                    min_soc=max(reserves) if reserves else None,
                    max_soc=min(limits) if limits else 100.0,
                    controllable=all(bool(d.get("controllable")) for d in devices),
                    modes=modes,
                ),
                loadpoints=loadpoints,
                currency=body.get("currency") or None,
            )
        except (AttributeError, TypeError, ValueError) as error:
            raise EvccError(f"GET /api/state: unexpected answer ({error})") from error

    async def rates(self, usage: str) -> list[Rate]:
        """evcc's forecast for ``usage`` (grid, feedin or solar); empty when evcc has none."""
        try:
            body = await self._request("GET", f"/api/tariff/{usage}")
        except EvccError as error:
            if error.status == 404:
                return []
            raise
        try:
            return [
                Rate(
                    datetime.fromisoformat(r["start"]),
                    datetime.fromisoformat(r["end"]),
                    float(r["value"]),
                )
                for r in (body or {}).get("rates") or []
            ]
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise EvccError(f"GET /api/tariff/{usage}: unexpected answer ({error})") from error

    async def energy(
        self, since: datetime, until: datetime
    ) -> dict[tuple[str, str], dict[datetime, float]]:
        """kWh per 15-minute slot, by (group, title), from evcc's energy history.

        The groups include ``home`` (the house without its charging points), ``loadpoint`` (one
        series per charging point, titled as in evcc), ``pv``, ``battery`` and ``grid``.
        """
        body = await self._request(
            "GET",
            "/api/history/energy",
            params={"from": since.isoformat(), "to": until.isoformat(), "aggregate": "15m"},
        )
        series: dict[tuple[str, str], dict[datetime, float]] = defaultdict(dict)
        try:
            for item in body or []:
                key = (str(item.get("group")), str(item.get("title")))
                for point in item.get("data") or []:
                    series[key][datetime.fromisoformat(point["start"])] = _float(
                        point.get("energy")
                    )
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise EvccError(f"GET /api/history/energy: unexpected answer ({error})") from error
        return dict(series)

    async def set_battery_mode(self, action: str) -> None:
        """Ask evcc for the battery mode of ``action``; evcc drops it 60 s after the last call."""
        await self._request("POST", f"/api/batterymode/{MODES[action]}")

    async def release_battery(self) -> None:
        """End external battery control, handing the battery back to evcc."""
        await self._request("DELETE", "/api/batterymode")
