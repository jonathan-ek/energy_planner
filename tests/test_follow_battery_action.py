"""Tests for the example inverter script (examples/battery/follow_battery_action.py)."""

import datetime as dt
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

from homeassistant.util import dt as dt_utils

SCRIPT = Path(__file__).parent.parent / "examples/battery/follow_battery_action.py"
NOW = dt.datetime(2026, 12, 18, 7, 5, tzinfo=ZoneInfo("Europe/Stockholm"))
PEAK_GRID_POWER = "number.solis_s6_eh1p_peak_max_usable_grid_power"
PEAK_BASELINE_SOC = "number.solis_s6_eh1p_peak_baseline_soc"


def run(action: dict, guard: dict, **entities: str) -> dict:
    """Run the script (without DISPATCH) and return the numbers it set.

    `entities`: other states by entity id with `__` for the dot.
    """
    states = {
        "sensor.energy_planner_battery_action": SimpleNamespace(
            state=action.pop("state"), attributes=action
        ),
        "sensor.energy_planner_fuse_guard": SimpleNamespace(
            state="10", attributes=guard
        ),
        "sensor.solis_s6_solis_battery_soc": SimpleNamespace(state="50", attributes={}),
    }
    for key, value in entities.items():
        states[key.replace("__", ".")] = SimpleNamespace(state=value, attributes={})
    hass = MagicMock()
    # Every other entity: a time window off, a switch off, a number unknown
    hass.states.get = lambda entity_id: states.get(
        entity_id, SimpleNamespace(state="00:00", attributes={})
    )
    code = SCRIPT.read_text().split("Start of the actual code")[1].split("\n", 1)[1]
    utils = SimpleNamespace(
        now=lambda: NOW,
        parse_datetime=dt_utils.parse_datetime,
        as_local=dt_utils.as_local,
    )
    # The script is a python_script: HA execs it with these globals, so does this
    exec(code, {"hass": hass, "logger": MagicMock(), "dt_util": utils})  # noqa: S102
    return {
        call.args[2]["entity_id"]: call.args[2]["value"]
        for call in hass.services.call.call_args_list
        if call.args[:2] == ("number", "set_value")
    }


def test_an_old_guard_gives_its_budget_only_in_its_hour():
    """Test a stale guard's budget, shifted by the inverter meter's offset."""
    guard = {
        "grid_limit_kw": 4.0,
        "peak_budget_kw": 4.45,
        "inverter_meter_offset_kw": 1.3,
        "updated": (NOW - dt.timedelta(minutes=4)).isoformat(),
    }
    action = {"state": "pause", "soc": 50, "import_target_kw": 6.0}
    assert run(dict(action), dict(guard))[PEAK_GRID_POWER] == 3100
    # Computed in the night hour before: not the day's budget
    guard["updated"] = (NOW - dt.timedelta(minutes=6)).isoformat()
    assert run(dict(action), guard)[PEAK_GRID_POWER] == 6000


def test_the_reserve_without_a_plan_shaves_at_the_guard_limit():
    """Test the no-plan reserve (a pause without a target) peak shaving."""
    guard = {"grid_limit_kw": 3.0, "updated": NOW.isoformat()}
    action = {"state": "pause", "soc": 30, "reserve": True}
    assert run(action, guard)[PEAK_GRID_POWER] == 3000


def test_the_reserve_keeps_its_baseline_without_a_soc():
    """Test that a missing SOC (read as 0) does not lower the baseline to empty."""
    guard = {"grid_limit_kw": 3.0, "updated": NOW.isoformat()}
    action = {"state": "pause", "soc": 30, "reserve": True}
    numbers = run(
        action,
        guard,
        number__solis_s6_eh1p_peak_baseline_soc="40",
        sensor__solis_s6_solis_battery_soc="unavailable",
    )
    assert PEAK_BASELINE_SOC not in numbers
    assert numbers[PEAK_GRID_POWER] == 3000
