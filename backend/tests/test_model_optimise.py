"""The battery model and the optimiser on small, hand-checkable horizons."""

import numpy as np
import pytest

from evcc_battery_planner.model import Battery, parse_curve
from evcc_battery_planner.optimise import STEP_HOURS, Slot, plan

from .conftest import COLD, PLAIN


def slots(prices, net=1.0, outdoor=15.0):
    return [Slot(p, p, net, outdoor) for p in prices]


def test_parse_curve_sorts_and_validates():
    assert parse_curve("13:4.75, 5:2") == ((5.0, 2.0), (13.0, 4.75))
    for bad in ("5:2", "5-2,6:3", "5:0,6:3", ""):
        with pytest.raises(ValueError):
            parse_curve(bad)


def test_without_a_curve_the_limits_are_fixed():
    assert not PLAIN.temperature_aware
    assert PLAIN.charge_limit(-10.0, 5.0) == pytest.approx(5.0)
    assert PLAIN.charge_limit(np.array([0.0, 30.0]), np.array([1.0, 2.0])).tolist() == [5.0, 5.0]
    assert PLAIN.discharge_limit(np.zeros((2, 3)), 1.0).shape == (2, 3)


def test_charge_limit_follows_the_coldest_cell():
    assert COLD.charge_limit(3.0, 5.0) == pytest.approx(1.96)
    assert COLD.charge_limit(13.0, 5.0) == pytest.approx(4.75)
    assert COLD.charge_limit(30.0, 5.0) == pytest.approx(10.0)
    capped = Battery(capacity_kwh=10, max_charge_kw=4.0, charge_curve=COLD.charge_curve)
    assert capped.charge_limit(30.0, 5.0) == pytest.approx(4.0)


def test_charge_limit_tapers_near_full():
    assert COLD.charge_limit(25.0, 0.95 * COLD.capacity_kwh) == pytest.approx(COLD.top_charge_kw)
    assert COLD.charge_limit(3.0, 0.95 * COLD.capacity_kwh) == pytest.approx(1.96)


def test_cells_warm_while_working_and_cool_towards_outdoors():
    resting = float(COLD.warm(10.0, 0.0, 0.0, outdoor_c=0.0, hours=1.0))
    charging = float(COLD.warm(10.0, 5.0, 0.0, outdoor_c=0.0, hours=1.0))
    discharging = float(COLD.warm(10.0, 0.0, 5.0, outdoor_c=0.0, hours=1.0))
    assert resting < 10.0 < discharging < charging
    assert float(COLD.warm(0.0, 0.0, 0.0, outdoor_c=0.0, hours=1.0)) == pytest.approx(
        COLD.heat_offset
    )


def test_charges_just_enough_when_cheap_and_covers_the_house_when_expensive():
    # The expensive half needs 1 kW for 2 h, about 2.1 kWh stored. A charging quarter-hour runs at
    # the limit, so the plan buys enough quarter-hours for that, never a full battery.
    steps = plan(
        PLAIN,
        slots([0.20] * 8 + [0.60] * 8),
        stored_kwh=PLAIN.min_kwh,
        cell_c=20.0,
        terminal_price=0.0,
    )
    assert all(s.action != "charge" for s in steps[8:])
    assert all(s.action == "normal" and s.battery_kw < 0 for s in steps[8:])
    charged = steps[8].stored_kwh - PLAIN.min_kwh
    assert 2.0 / PLAIN.efficiency - 0.1 <= charged <= 3.5


def test_never_exports_from_the_battery():
    steps = plan(
        COLD, slots([0.20] * 8 + [0.60] * 8, net=0.5), COLD.min_kwh, 20.0, terminal_price=0.0
    )
    for s in steps:
        if s.battery_kw < 0:
            assert s.grid_kw >= -1e-9


def test_does_not_charge_when_the_spread_cannot_pay_for_the_losses():
    # 0.95 x 0.95 round trip: buying at 0.50 to save 0.52 loses money.
    steps = plan(PLAIN, slots([0.50] * 4 + [0.52] * 4), PLAIN.min_kwh, 20.0, terminal_price=0.0)
    assert all(s.action != "charge" for s in steps)


def test_holds_through_a_cheap_hour_to_cover_the_peak():
    # Enough stored for the 0.40 hour and the 0.70 peak, not for the 0.30 hour as well.
    prices = [0.40] * 4 + [0.30] * 4 + [0.70] * 4
    steps = plan(COLD, slots(prices, net=8.0), COLD.capacity_kwh, 20.0, terminal_price=0.0)
    assert [s.action for s in steps] == ["normal"] * 4 + ["hold"] * 4 + ["normal"] * 4


def test_a_cold_battery_charges_more_quarter_hours_for_the_same_need():
    prices = [0.25] * 4 + [0.20] * 8 + [0.60] * 8
    warm = plan(COLD, slots(prices, outdoor=20.0), COLD.min_kwh, 20.0, terminal_price=0.0)
    cold = plan(COLD, slots(prices, outdoor=0.0), COLD.min_kwh, 2.0, terminal_price=0.0)

    def count(steps):
        return sum(1 for s in steps if s.action == "charge")

    assert count(cold) > count(warm) >= 1


def test_a_cold_charge_is_not_rounded_away():
    # One quarter-hour at about 2 kW stores about 0.47 kWh; the plan must reflect it.
    prices = [Slot(0.10, 0.10, 0.0, 0.0), Slot(0.90, 0.90, 4.0, 0.0)]
    steps = plan(COLD, prices, COLD.min_kwh, 3.0, terminal_price=0.0)
    assert steps[0].action == "charge"
    assert steps[1].stored_kwh - steps[0].stored_kwh == pytest.approx(
        1.96 * 0.95 * STEP_HOURS, rel=0.02
    )


def test_charging_stops_at_the_maximum_charge_level():
    capped = Battery(capacity_kwh=10.0, max_soc=0.8, max_charge_kw=5.0)
    steps = plan(capped, slots([0.05] * 12 + [0.90] * 4, net=0.0), 1.0, 20.0, terminal_price=0.9)
    assert max(s.stored_kwh for s in steps) <= 8.0 + 1e-6


def test_terminal_price_keeps_energy_for_after_the_horizon():
    flat = slots([0.30] * 4)
    kept = plan(PLAIN, flat, 6.0, 20.0, terminal_price=0.80)
    spent = plan(PLAIN, flat, 6.0, 20.0, terminal_price=0.0)
    assert all(s.action != "normal" for s in kept)
    assert all(s.action == "normal" for s in spent)


def test_solar_surplus_charges_the_battery_in_normal_and_hold():
    steps = plan(PLAIN, [Slot(0.30, 0.05, -2.0, 15.0)] * 4, PLAIN.min_kwh, 20.0, terminal_price=0.3)
    assert all(
        s.battery_kw == pytest.approx(2.0) and s.grid_kw == pytest.approx(0.0) for s in steps
    )


def test_empty_horizon_gives_an_empty_plan():
    assert plan(PLAIN, [], 5.0, 20.0, 0.3) == []


def test_state_outside_the_grid_is_clamped():
    steps = plan(COLD, slots([0.3, 0.3]), stored_kwh=0.0, cell_c=-20.0, terminal_price=0.3)
    assert len(steps) == 2 and np.isfinite(steps[0].cost)
