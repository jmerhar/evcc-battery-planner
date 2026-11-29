"""Settings, read from the environment (and ``*_FILE`` for secrets)."""

from __future__ import annotations

from typing import Literal, Self

from jigkit.settings import AppSettings
from pydantic import Field, model_validator

from evcc_battery_planner.controller import Parameters
from evcc_battery_planner.model import Battery, parse_curve


class Settings(AppSettings):
    """Everything the planner can be told."""

    #: evcc's address, as this container reaches it.
    evcc_url: str = "http://evcc:7070"
    #: evcc's API key, or EVCC_API_KEY_FILE with a path to it, for an evcc that requires one.
    evcc_api_key: str | None = None
    evcc_api_key_file: str | None = None

    #: shadow plans and logs; active also sets evcc's battery mode.
    mode: Literal["shadow", "active"] = "shadow"
    #: Charging points the battery must not cover, counted from 1, comma-separated.
    protect_loadpoints: str = ""
    #: What an exported kWh is worth: evcc's feed-in tariff, or the grid price (net metering).
    export_price: Literal["feedin", "grid"] = "feedin"

    #: Overrides of what evcc reports: capacity in kWh, minimum and maximum charge level in percent.
    capacity_kwh: float | None = Field(None, gt=0)
    min_soc: float | None = Field(None, ge=0, lt=100)
    max_soc: float | None = Field(None, gt=0, le=100)
    #: The battery's limits.
    max_charge_kw: float = Field(5.0, gt=0)
    max_discharge_kw: float = Field(5.0, gt=0)
    efficiency: float = Field(0.95, gt=0.5, le=1.0)
    #: Coldest-cell temperature against charge limit, "°C:kW,°C:kW,…". Needs a temperature source.
    charge_curve: str | None = None
    #: Above this charge level (percent) charging is tapered to TOP_CHARGE_KW.
    top_soc: float | None = Field(None, ge=50, lt=100)
    top_charge_kw: float = Field(3.0, gt=0)
    #: Thermal model, used with a charge curve (see README.md).
    heat_per_kw: float = Field(0.745, ge=0)
    heat_per_kw2: float = Field(0.044, ge=0)
    cooling_per_hour: float = Field(0.18, gt=0, lt=4)
    heat_offset: float = 0.08

    #: The coldest-cell temperature from a JSON endpoint, at a dotted path in its answer.
    temperature_url: str | None = None
    temperature_json_path: str = "state"
    temperature_token: str | None = None
    temperature_token_file: str | None = None
    #: … or from an InfluxDB 3 query returning one row with one numeric column.
    temperature_influx_url: str | None = None
    temperature_influx_database: str | None = None
    temperature_influx_token: str | None = None
    temperature_influx_token_file: str | None = None
    temperature_influx_query: str | None = None
    #: The battery's location, for the outdoor temperature forecast.
    latitude: float | None = Field(None, ge=-90, le=90)
    longitude: float | None = Field(None, ge=-180, le=180)

    #: A push monitor's URL, called after each successful plan.
    heartbeat_url: str | None = None
    heartbeat_url_file: str | None = None

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        """A charge curve needs one temperature source and a location; sources need their parts."""
        if self.charge_curve:
            parse_curve(self.charge_curve)
        influx = [
            self.temperature_influx_url,
            self.temperature_influx_database,
            self.temperature_influx_query,
        ]
        if any(influx) and not all(influx):
            raise ValueError(
                "set TEMPERATURE_INFLUX_URL, TEMPERATURE_INFLUX_DATABASE and "
                "TEMPERATURE_INFLUX_QUERY together"
            )
        sources = int(bool(self.temperature_url)) + int(all(influx))
        if sources > 1:
            raise ValueError("set one temperature source: TEMPERATURE_URL or TEMPERATURE_INFLUX_*")
        if self.charge_curve and sources == 0:
            raise ValueError(
                "CHARGE_CURVE needs a temperature source: TEMPERATURE_URL or TEMPERATURE_INFLUX_*"
            )
        if sources and not self.charge_curve:
            raise ValueError(
                "a temperature source is set but no CHARGE_CURVE, so it would not be read"
            )
        if self.min_soc is not None and self.max_soc is not None and self.min_soc >= self.max_soc:
            raise ValueError("MIN_SOC must be below MAX_SOC")
        if self.charge_curve and (self.latitude is None or self.longitude is None):
            raise ValueError("CHARGE_CURVE needs LATITUDE and LONGITUDE for the outdoor forecast")
        self.protected()
        return self

    def protected(self) -> frozenset[int]:
        """The protected charging points; raises ValueError for anything but numbers from 1."""
        numbers = [part.strip() for part in self.protect_loadpoints.split(",") if part.strip()]
        if not all(n.isdigit() and int(n) >= 1 for n in numbers):
            raise ValueError(
                "PROTECT_LOADPOINTS must list charging points from 1, "
                f"not {self.protect_loadpoints!r}"
            )
        return frozenset(int(n) for n in numbers)

    def battery(self) -> Battery:
        """The battery these settings describe; evcc fills in capacity and charge-level limits."""
        return Battery(
            capacity_kwh=1.0,
            efficiency=self.efficiency,
            max_charge_kw=self.max_charge_kw,
            max_discharge_kw=self.max_discharge_kw,
            charge_curve=parse_curve(self.charge_curve) if self.charge_curve else None,
            top_soc=self.top_soc / 100 if self.top_soc is not None else None,
            top_charge_kw=self.top_charge_kw,
            heat_per_kw=self.heat_per_kw,
            heat_per_kw2=self.heat_per_kw2,
            cooling_per_hour=self.cooling_per_hour,
            heat_offset=self.heat_offset,
        )

    def parameters(self) -> Parameters:
        """The controller's parameters."""
        return Parameters(
            active=self.mode == "active",
            protected_loadpoints=self.protected(),
            export_at_grid_price=self.export_price == "grid",
            capacity_kwh=self.capacity_kwh,
            min_soc=self.min_soc,
            max_soc=self.max_soc,
            zone=self.zone,
        )
