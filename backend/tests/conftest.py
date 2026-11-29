"""A stand-in evcc and battery profiles for the tests."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx2
import pytest

from evcc_battery_planner.model import Battery

#: A fixed "now" just after a quarter-hour boundary.
NOW = datetime(2026, 11, 30, 12, 7, tzinfo=UTC)
START = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
QUARTER = timedelta(minutes=15)

#: An outdoor LFP pack whose charge limit falls in the cold.
COLD_CURVE = (
    (5.0, 1.96),
    (7.0, 2.36),
    (9.0, 3.10),
    (11.0, 3.88),
    (13.0, 4.75),
    (15.0, 5.49),
    (17.0, 6.37),
    (19.0, 7.20),
    (21.0, 9.64),
    (23.0, 10.0),
)
COLD = Battery(
    capacity_kwh=18.6,
    max_charge_kw=10.0,
    max_discharge_kw=10.0,
    charge_curve=COLD_CURVE,
    top_soc=0.9,
)
PLAIN = Battery(capacity_kwh=10.0, max_charge_kw=5.0, max_discharge_kw=5.0)


def rates(start: datetime, values: list[float], length: timedelta = QUARTER) -> list[dict]:
    """evcc tariff rates from ``start``, one per value."""
    return [
        {
            "start": (start + i * length).isoformat(),
            "end": (start + (i + 1) * length).isoformat(),
            "value": v,
        }
        for i, v in enumerate(values)
    ]


@dataclass
class FakeEvcc:
    """Answers the evcc endpoints the planner uses, from editable fields."""

    soc: float = 10.0
    capacity: float = 10.0
    min_soc: float = 10.0
    max_soc: float = 100.0
    loadpoints: list[dict] = field(
        default_factory=lambda: [{"title": "Car", "charging": False, "chargePower": 0}]
    )
    grid: list[dict] = field(default_factory=lambda: rates(START, [0.20] * 8 + [0.60] * 8))
    feedin: list[dict] | None = field(default_factory=lambda: rates(START, [0.05] * 16))
    solar: list[dict] = field(default_factory=list)
    #: kWh per quarter-hour of the house, the same every quarter-hour of the last eight days.
    home_kwh: float = 0.25
    car_kwh: float = 0.0
    has_battery: bool = True
    controllable: bool = True
    modes_offered: list[str] = field(default_factory=lambda: ["normal", "holddischarge", "charge"])
    fail: dict[str, int] = field(default_factory=dict)  # path prefix -> status code
    modes: list[str] = field(default_factory=list)
    released: int = 0
    requests: list[httpx2.Request] = field(default_factory=list)

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        """The MockTransport handler."""
        self.requests.append(request)
        path = request.url.path
        for prefix, status in self.fail.items():
            if path.startswith(prefix):
                return httpx2.Response(status, text="failed")
        if path == "/api/state":
            battery = (
                {
                    "soc": self.soc,
                    "capacity": self.capacity,
                    "devices": [
                        {
                            "capacity": self.capacity,
                            "minSoc": self.min_soc,
                            "maxSoc": self.max_soc,
                            "controllable": self.controllable,
                            "modes": self.modes_offered,
                        }
                    ],
                }
                if self.has_battery
                else {}
            )
            body: object = {"battery": battery, "loadpoints": self.loadpoints, "currency": "EUR"}
        elif path.startswith("/api/tariff/"):
            usage = path.rsplit("/", 1)[1]
            values = {"grid": self.grid, "feedin": self.feedin, "solar": self.solar}[usage]
            if values is None:
                return httpx2.Response(404, text="not found")
            body = {"rates": values}
        elif path == "/api/history/energy":
            since = datetime.fromisoformat(request.url.params["from"])
            until = datetime.fromisoformat(request.url.params["to"])
            slots = []
            at = since
            while at < until:
                slots.append(at)
                at += QUARTER
            body = [
                {
                    "group": "home",
                    "title": "home",
                    "data": [{"start": t.isoformat(), "energy": self.home_kwh} for t in slots],
                },
                {
                    "group": "loadpoint",
                    "title": "Car",
                    "data": [{"start": t.isoformat(), "energy": self.car_kwh} for t in slots],
                },
                {
                    "group": "pv",
                    "title": "Solar",
                    "data": [{"start": t.isoformat(), "energy": 9.0} for t in slots],
                },
            ]
        elif path.startswith("/api/batterymode"):
            if request.method == "DELETE":
                self.released += 1
            else:
                self.modes.append(path.rsplit("/", 1)[1])
            return httpx2.Response(200, text="")
        else:
            return httpx2.Response(404, text="not found")
        return httpx2.Response(200, text=json.dumps(body))

    def client(self) -> httpx2.AsyncClient:
        """An HTTP client wired to this fake."""
        return httpx2.AsyncClient(transport=httpx2.MockTransport(self.handler))


@pytest.fixture
def fake() -> FakeEvcc:
    """An evcc with a 10 kWh battery at its floor, cheap then expensive prices."""
    return FakeEvcc()


class Clock:
    """A settable clock."""

    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now
