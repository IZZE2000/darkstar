"""EV start penalty: keep charging in blocks instead of chasing single cheap slots."""

from __future__ import annotations

from datetime import datetime, timedelta
from itertools import pairwise
from unittest.mock import AsyncMock, patch

import pytest
from pytz import timezone as pytz_timezone

from backend.core.ha_client import get_initial_state
from planner.solver.adapter import build_ev_charger_inputs
from planner.solver.kepler import KeplerSolver
from planner.solver.types import EVChargerInput, KeplerConfig, KeplerInput, KeplerInputSlot

START = pytz_timezone("Europe/Stockholm").localize(datetime(2026, 12, 19, 0, 0))


def _solve(
    prices: list[float],
    *,
    required_kwh: float,
    penalty: float,
    charging_now: bool = False,
    control_type: str = "current",
) -> list[float]:
    slots = [
        KeplerInputSlot(
            start_time=START + timedelta(minutes=15 * i),
            end_time=START + timedelta(minutes=15 * (i + 1)),
            load_kwh=0.0,
            pv_kwh=0.0,
            import_price_sek_kwh=price,
            export_price_sek_kwh=0.0,
        )
        for i, price in enumerate(prices)
    ]
    charger = EVChargerInput(
        id="ev1",
        max_power_kw=8.0,
        min_power_kw=4.0,
        battery_capacity_kwh=77.0,
        current_soc_percent=50.0,
        plugged_in=True,
        deadline=slots[-1].end_time,
        required_kwh=required_kwh,
        control_type=control_type,
        charging_now=charging_now,
    )
    config = KeplerConfig(
        capacity_kwh=0.0,
        min_soc_percent=0.0,
        max_soc_percent=100.0,
        max_charge_power_kw=0.0,
        max_discharge_power_kw=0.0,
        charge_efficiency=1.0,
        discharge_efficiency=1.0,
        wear_cost_sek_per_kwh=0.0,
        ev_chargers=[charger],
        ev_start_penalty_sek=penalty,
    )
    result = KeplerSolver().solve(KeplerInput(slots=slots, initial_soc_kwh=0.0), config)
    assert result.is_optimal
    return [s.ev_charge_kw for s in result.slots]


def _starts(plan: list[float], charging_now: bool = False) -> int:
    on = [charging_now] + [kw > 0.1 for kw in plan]
    return sum(b and not a for a, b in pairwise(on))


SAWTOOTH = [1.70, 1.80, 1.70, 1.80, 1.70, 1.80]


@pytest.mark.parametrize("control_type", ["current", "binary"])
def test_penalty_merges_small_price_differences_into_one_block(control_type):
    without = _solve(SAWTOOTH, required_kwh=6.0, penalty=0.0, control_type=control_type)
    with_penalty = _solve(SAWTOOTH, required_kwh=6.0, penalty=0.5, control_type=control_type)

    assert _starts(without) == 3
    assert _starts(with_penalty) == 1
    assert sum(with_penalty) * 0.25 == pytest.approx(6.0, abs=1e-3)


def test_large_price_difference_still_splits_charging():
    plan = _solve([1.0, 5.0, 5.0, 1.0], required_kwh=4.0, penalty=0.5)
    assert [kw > 0.1 for kw in plan] == [True, False, False, True]


def test_ongoing_session_continues_rather_than_restarting_later():
    prices = [1.80, 1.80, 1.70, 1.70]
    idle = _solve(prices, required_kwh=4.0, penalty=0.5)
    charging = _solve(prices, required_kwh=4.0, penalty=0.5, charging_now=True)

    assert [kw > 0.1 for kw in idle] == [False, False, True, True]
    assert charging[0] > 0.1
    assert _starts(charging, charging_now=True) == 0


def test_adapter_passes_charging_state():
    cfg = [{"id": "ev1", "type": "current", "max_power_kw": 11.0, "min_current_a": 6}]
    on = build_ev_charger_inputs(cfg, [{"id": "ev1", "plugged_in": True, "charging_now": True}])
    unknown = build_ev_charger_inputs(cfg, [{"id": "ev1", "plugged_in": True}])
    assert on[0].charging_now is True
    assert unknown[0].charging_now is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("charger", "amps", "switch_on", "expected"),
    [
        ({"type": "current", "current_entity": "input_number.amps"}, 10.0, False, True),
        ({"type": "current", "current_entity": "input_number.amps"}, 0.0, False, False),
        ({"type": "current", "current_entity": "input_number.amps"}, None, False, False),
        ({"type": "binary", "switch_entity": "switch.ev"}, None, True, True),
        ({"type": "binary", "switch_entity": "switch.ev"}, None, False, False),
        ({"type": "current"}, None, True, False),
    ],
)
async def test_initial_state_reports_commanded_charging(charger, amps, switch_on, expected):
    config = {
        "system": {"battery": {"capacity_kwh": 10.0}, "has_ev_charger": True},
        "ev_chargers": [{"id": "ev1", "enabled": True, **charger}],
        "input_sensors": {"battery_soc": "sensor.batt_soc"},
    }
    values = {"sensor.batt_soc": 75.0, "input_number.amps": amps}
    with (
        patch("backend.core.secrets.load_yaml", return_value=config),
        patch("backend.core.ha_client.get_ha_sensor_float", AsyncMock(side_effect=values.get)),
        patch("backend.core.ha_client.get_ha_bool", AsyncMock(return_value=switch_on)),
        patch("backend.core.secrets.load_home_assistant_config", return_value={}),
    ):
        state = await get_initial_state()
    assert state["ev_charger_states"][0]["charging_now"] is expected
