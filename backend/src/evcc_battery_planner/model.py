"""The home battery as the planner sees it: capacity, BMS limits and how its cells warm and cool.

Without a charge curve the battery charges and discharges at fixed limits whatever its
temperature. With one, the charge limit follows the coldest cell's temperature, and the cells warm
while the battery works and cool towards the outdoor temperature at rest. The thermal defaults
come from one fitted battery (an outdoor LFP pack) and are a starting point for others.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np


def parse_curve(text: str) -> tuple[tuple[float, float], ...]:
    """A charge curve from ``"5:2.0,13:4.75,22:10"`` (°C:kW pairs), sorted by temperature.

    Raises ValueError for anything else: fewer than two points, a repeated temperature, a power of
    0 kW or less, or a value that is not a finite number.
    """
    points = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        temp, sep, kw = part.partition(":")
        if not sep:
            raise ValueError(f"charge curve point {part!r} is not °C:kW")
        points.append((float(temp), float(kw)))
    if len(points) < 2:
        raise ValueError("a charge curve needs at least two °C:kW points")
    if not all(math.isfinite(t) and math.isfinite(kw) for t, kw in points):
        raise ValueError("charge curve values must be finite numbers")
    if any(kw <= 0 for _, kw in points):
        raise ValueError("charge curve powers must be above 0 kW")
    if len({t for t, _ in points}) != len(points):
        raise ValueError("charge curve temperatures must differ")
    return tuple(sorted(points))


@dataclass(frozen=True)
class Battery:
    """Capacity, efficiency, limits and thermal behaviour of the battery."""

    capacity_kwh: float
    #: The lowest state of charge the house may use (the battery's discharge reserve).
    min_soc: float = 0.10
    #: The highest state of charge to charge to.
    max_soc: float = 1.0
    #: One-way efficiency, charging and discharging alike.
    efficiency: float = 0.95
    max_charge_kw: float = 5.0
    max_discharge_kw: float = 5.0
    #: Coldest-cell temperature against charge limit, as (°C, kW) points; None: no such effect.
    charge_curve: tuple[tuple[float, float], ...] | None = None
    #: Above this state of charge, charging is tapered to at most ``top_charge_kw`` (None: never).
    top_soc: float | None = None
    top_charge_kw: float = 3.0
    #: Warming in °C per hour per kW of battery power, charging or discharging.
    heat_per_kw: float = 0.745
    #: Extra warming in °C per hour per kW² while charging.
    heat_per_kw2: float = 0.044
    #: Share of the gap to the outdoor temperature that closes per hour.
    cooling_per_hour: float = 0.18
    #: Constant warming in °C per hour (the BMS and inverter's own heat).
    heat_offset: float = 0.08

    @property
    def min_kwh(self) -> float:
        """The stored energy at the discharge reserve."""
        return self.capacity_kwh * self.min_soc

    @property
    def max_kwh(self) -> float:
        """The stored energy charging stops at."""
        return self.capacity_kwh * self.max_soc

    @property
    def temperature_aware(self) -> bool:
        """Whether the charge limit depends on the cells' temperature."""
        return self.charge_curve is not None

    def charge_limit(
        self, cell_c: np.ndarray | float, stored_kwh: np.ndarray | float
    ) -> np.ndarray:
        """The charge limit in kW for the coldest-cell temperature and stored energy."""
        shape = np.broadcast(np.asarray(cell_c), np.asarray(stored_kwh)).shape
        if self.charge_curve is None:
            limit = np.full(shape, self.max_charge_kw)
        else:
            temps, kws = zip(*self.charge_curve, strict=True)
            curve = np.minimum(np.interp(cell_c, temps, kws), self.max_charge_kw)
            limit = np.broadcast_to(curve, shape).astype(float)
        if self.top_soc is not None:
            top = np.asarray(stored_kwh) >= self.capacity_kwh * self.top_soc
            limit = np.where(top, np.minimum(limit, self.top_charge_kw), limit)
        return limit

    def discharge_limit(
        self, cell_c: np.ndarray | float, stored_kwh: np.ndarray | float
    ) -> np.ndarray:
        """The discharge limit in kW."""
        return np.full(
            np.broadcast(np.asarray(cell_c), np.asarray(stored_kwh)).shape, self.max_discharge_kw
        )

    def warm(
        self,
        cell_c: np.ndarray | float,
        charge_kw: np.ndarray | float,
        discharge_kw: np.ndarray | float,
        outdoor_c: float,
        hours: float,
    ) -> np.ndarray:
        """The coldest-cell temperature after ``hours`` at the given battery power."""
        charge = np.asarray(charge_kw)
        rate = (
            self.heat_per_kw * (charge + np.asarray(discharge_kw))
            + self.heat_per_kw2 * charge * charge
            - self.cooling_per_hour * (np.asarray(cell_c) - outdoor_c)
            + self.heat_offset
        )
        return np.asarray(cell_c) + rate * hours
