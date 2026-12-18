"""Tests for the main fuse guard."""

import dataclasses
import datetime as dt
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from custom_components.energy_planner.const import DOMAIN
from custom_components.energy_planner.planner import fuse, fuse_guard, tariff

from .plans import make_plan

TZ = ZoneInfo("Europe/Stockholm")
NOW = dt.datetime(2026, 10, 11, 11, 47, tzinfo=TZ)
# The owner's parents at 11:47: the battery charging from the grid at 17 kW, most
# of the house's load on L3
CHARGING = (5.832, 6.119, 8.035)
CAR_KW = 16 * 230 / 1000


def per_phase(limits, inverter_kw, ev_a, house_a):
    """Return the phase currents when the inverter imports `grid_limit_kw`."""
    house_w = sum(house_a) * fuse.VOLTAGE
    inverter_w = limits["grid_limit_kw"] * 1000 - house_w - 3 * ev_a * fuse.VOLTAGE
    inverter_w = min(inverter_w, inverter_kw * 1000)
    return [a + ev_a + inverter_w / 3 / fuse.VOLTAGE for a in house_a]


def test_battery_charging_is_limited_by_the_busiest_phase():
    """Test that the grid limit keeps L3 at the fuse minus the margin."""
    limits = fuse.limits(
        fuse.Reading(CHARGING, inverter_kw=17.17), 35, 2, 16, ev_wanted=False
    )
    assert limits["over_a"] == pytest.approx(1.9, abs=0.05)
    assert limits["grid_limit_kw"] < sum(CHARGING)
    currents = per_phase(limits, 17.17, 0, limits["house_a"])
    assert max(currents) == pytest.approx(33.0, abs=0.1)
    # The car is left alone while it should not charge
    assert limits["ev_current_a"] == 16


def test_the_car_comes_first():
    """Test that the car keeps its current and the battery gets the rest."""
    phases = tuple(kw + CAR_KW for kw in CHARGING)
    reading = fuse.Reading(phases, inverter_kw=17.17, ev_a=16, ev_setting_a=16)
    limits = fuse.limits(reading, 35, 2, 16, ev_wanted=True)
    assert limits["ev_current_a"] == 16
    currents = per_phase(limits, 17.17, 16, limits["house_a"])
    assert max(currents) == pytest.approx(33.0, abs=0.1)


def test_the_car_is_lowered_when_the_battery_can_not_help():
    """Test that a large house load on one phase lowers or stops the car."""
    reading = fuse.Reading((0.5 + CAR_KW, 0.6 + CAR_KW, 5.5 + CAR_KW), 0.0, 16, 16)
    limits = fuse.limits(reading, 35, 2, 16, ev_wanted=True)
    # L3: 23.9 A house + 16 A car, 6.9 A over: the car down to 9 A
    assert limits["ev_current_a"] == 9
    reading = fuse.Reading((0.5 + CAR_KW, 0.6 + CAR_KW, 7.5 + CAR_KW), 0.0, 16, 16)
    assert fuse.limits(reading, 35, 2, 16, ev_wanted=True)["ev_current_a"] == 0


def test_a_late_car_reading_does_not_lower_the_car():
    """Test that the car's draw counted as the house's does not lower its setting."""
    phases = tuple(kw + CAR_KW for kw in CHARGING)
    # The car charges at 16 A, but the charger still reports 0 A
    reading = fuse.Reading(phases, inverter_kw=17.17, ev_a=0, ev_setting_a=16)
    limits = fuse.limits(reading, 35, 2, 16, ev_wanted=True)
    assert limits["ev_current_a"] == 16
    # The battery takes it all off, more than needed until the car is reported
    assert limits["grid_limit_kw"] < 18.0


def test_the_car_is_raised_to_its_share():
    """Test that a lowered car gets the room back, up to the charger's highest."""
    reading = fuse.Reading((1.0, 1.0, 2.0), ev_a=8, ev_setting_a=8)
    assert fuse.limits(reading, 35, 2, 16, ev_wanted=True)["ev_current_a"] == 16
    reading = fuse.Reading((1.0, 1.0, 6.0), ev_a=8, ev_setting_a=8)
    # L3: 26.1 A - 8 A car = 18.1 A house: 14.9 A left
    assert fuse.limits(reading, 35, 2, 16, ev_wanted=True)["ev_current_a"] == 14


def test_smooth_lowers_at_once_and_raises_slowly():
    """Test the hysteresis for the devices."""
    minute = dt.timedelta(minutes=1)
    value = fuse.smooth(None, 10.0, NOW, 1.0, 15 * minute)
    assert value == (10.0, NOW)
    lower = fuse.smooth(value, 8.0, NOW + minute, 1.0, 15 * minute, 0.5)
    assert lower == (7.5, NOW + minute)
    # Up by less than a step, or too soon: kept
    assert fuse.smooth(lower, 8.0, NOW + 30 * minute, 1.0, 15 * minute) == lower
    assert fuse.smooth(lower, 12.0, NOW + 5 * minute, 1.0, 15 * minute) == lower
    raised = fuse.smooth(lower, 12.0, NOW + 20 * minute, 1.0, 15 * minute)
    assert raised == (12.0, NOW + 20 * minute)


def state(value, unit=None, reported=NOW):
    """Return a state, fresh by default."""
    return SimpleNamespace(
        state=str(value),
        attributes={"unit_of_measurement": unit} if unit else {},
        last_reported=reported,
    )


def test_update_guard_reads_the_sensors():
    """Test the guard from HA states, with W and kW and a missing reading."""
    states = {
        "sensor.l1": state(5.832, "kW"),
        "sensor.l2": state(6119, "W"),
        "sensor.l3": state(8.035, "kW"),
        "sensor.inverter": state(-17170, "W"),
        "sensor.ev1": state(0.0, "A"),
        "number.ev": state(16.0, "A"),
    }
    hass = MagicMock()
    hass.states.get = states.get
    data: dict[str, Any] = {
        DOMAIN: {
            "config": {
                "main_fuse": 35,
                "fuse_margin": 2,
                "grid_phase_import_sensors": ["sensor.l1", "sensor.l2", "sensor.l3"],
                "inverter_ac_power_sensor": "sensor.inverter",
                "ev_phase_current_sensors": ["sensor.ev1"],
                "ev_charger_current_number": "number.ev",
            }
        }
    }
    hass.data = data
    with patch.object(fuse_guard.dt_utils, "now", return_value=NOW):
        fuse_guard.update_guard(hass)
    guard = hass.data[DOMAIN]["fuse_guard"]
    assert guard["phase_a"] == [25.4, 26.6, 34.9]
    assert guard["grid_limit_kw"] == pytest.approx(18.6, abs=0.05)
    assert guard["ev_current_a"] == 16
    # The inverter's own meter reads 1.3 kW less: its limit is 1.3 kW lower
    states["sensor.meter"] = state(18705, "W")
    hass.data[DOMAIN]["config"]["inverter_grid_power_sensor"] = "sensor.meter"
    # (a fresh start: lowering it would also take the smoothing margin off)
    del hass.data[DOMAIN]["fuse_guard_smoothing"]
    with patch.object(fuse_guard.dt_utils, "now", return_value=NOW):
        fuse_guard.update_guard(hass)
    guard = hass.data[DOMAIN]["fuse_guard"]
    assert guard["inverter_meter_offset_kw"] == pytest.approx(1.28, abs=0.01)
    assert guard["grid_limit_kw"] == pytest.approx(18.65 - 1.28, abs=0.06)
    # While the published car action is to charge, room is kept for the car,
    # unless it has finished
    states["sensor.charger"] = state("connected_charging")
    hass.data[DOMAIN]["config"]["ev_charger_status_sensor"] = "sensor.charger"
    hass.data[DOMAIN]["actions"] = SimpleNamespace(car={"state": "charge"})
    del hass.data[DOMAIN]["fuse_guard_smoothing"]
    with patch.object(fuse_guard.dt_utils, "now", return_value=NOW):
        fuse_guard.update_guard(hass)
        guard = hass.data[DOMAIN]["fuse_guard"]
        # 16 A per phase kept for the car
        assert guard["grid_limit_kw"] == pytest.approx(
            18.65 - 1.28 - 3 * CAR_KW, abs=0.06
        )
        states["sensor.charger"] = state("connected_finished")
        del hass.data[DOMAIN]["fuse_guard_smoothing"]
        fuse_guard.update_guard(hass)
    guard = hass.data[DOMAIN]["fuse_guard"]
    assert guard["grid_limit_kw"] == pytest.approx(18.65 - 1.28, abs=0.06)
    # An unchanged phase is not reported again (MQTT): used while the meter reports
    states["sensor.l1"] = state(5.832, "kW", NOW - dt.timedelta(minutes=10))
    with patch.object(fuse_guard.dt_utils, "now", return_value=NOW):
        fuse_guard.update_guard(hass)
    assert hass.data[DOMAIN]["fuse_guard"] is not guard
    guard = hass.data[DOMAIN]["fuse_guard"]
    # A silent meter keeps the last guard
    later = NOW + dt.timedelta(minutes=5)
    with patch.object(fuse_guard.dt_utils, "now", return_value=later):
        fuse_guard.update_guard(hass)
    assert hass.data[DOMAIN]["fuse_guard"] is guard
    # A missing phase keeps the last guard
    states["sensor.l2"] = state("unavailable")
    with patch.object(fuse_guard.dt_utils, "now", return_value=NOW):
        fuse_guard.update_guard(hass)
    assert hass.data[DOMAIN]["fuse_guard"] is guard
    # Without a fuse there is no guard
    hass.data[DOMAIN]["config"]["main_fuse"] = 0
    fuse_guard.update_guard(hass)
    assert hass.data[DOMAIN]["fuse_guard"] is None


def test_the_sensors_are_tracked_before_a_fuse_is_set():
    """Test that main_fuse 0 still lists the sensors, so a fuse set later is live."""
    config = {
        "main_fuse": 0,
        "grid_phase_import_sensors": ["sensor.l1", "sensor.l2", "sensor.l3"],
        "inverter_ac_power_sensor": "sensor.inverter",
        "inverter_grid_power_sensor": "",
        "grid_import_sensor": ["sensor.counter", "sensor.tibber"],
    }
    assert fuse_guard.config_entities(config) == [
        "sensor.l1",
        "sensor.l2",
        "sensor.l3",
        "sensor.inverter",
        # The peak guard's counters, also without a fuse
        "sensor.counter",
        "sensor.tibber",
    ]
    assert fuse_guard.config_entities({}) == [
        "sensor.matarstallning_aktiv_energi_uttag"
    ]


@pytest.mark.parametrize(
    ("status", "published", "wanted"),
    [
        ("disconnected", "charge", False),
        ("connected_charging", "charge", True),
        ("connected_charging", "wait", False),
        # Plugged in since the action was published: charges as without the planner
        ("connected_requesting", None, True),
        # No actions (resolving failed): the same
        ("connected_requesting", "none", True),
        # A car that has finished draws nothing
        ("connected_finished", "charge", False),
        # The car's own state (Tesla BLE) while the charger lags: full
        ("Complete", "charge", False),
    ],
)
def test_car_wanted_from_the_published_action_and_the_live_charger(
    status, published, wanted
):
    """Test that room is kept for a car that may charge now."""
    hass = MagicMock()
    hass.states.get = {"sensor.charger": state(status)}.get
    actions = None if published == "none" else SimpleNamespace(car={"state": published})
    data: dict[str, Any] = {
        DOMAIN: {
            "config": {"ev_charger_status_sensor": "sensor.charger"},
            "actions": actions,
        }
    }
    hass.data = data
    assert fuse_guard._car_wanted(hass, NOW) is wanted


def test_the_car_circuit_fuse_limits_the_car_not_the_battery():
    """Test Kidde's 16 A house and car circuit, the battery on the 35 A side."""
    # House 8 A on L1 (circuit and grid), the car at 0 A, the battery idle
    circuit = (8 * 0.23, 2 * 0.23, 2 * 0.23)
    reading = fuse.Reading(circuit, ev_a=0, ev_setting_a=0, circuit_kw=circuit)
    limits = fuse.limits(reading, 35, 2, 10, ev_wanted=True, circuit_a=16)
    # 16 - 2 margin - 8 A: the car gets 6 A, not its highest 10 A
    assert limits["ev_current_a"] == 6
    assert limits["circuit_room_a"] == 6.0
    # The battery still gets the main fuse's room: (33 - 8 - 6 car) A x 3 + house
    assert limits["grid_limit_kw"] == pytest.approx((19 * 3 + 12) * 0.23, abs=0.01)
    # Without a circuit fuse: unchanged
    assert fuse.limits(reading, 35, 2, 10, ev_wanted=True)["ev_current_a"] == 10


def test_an_overloaded_car_circuit_lowers_the_car():
    """Test that a circuit phase over its fuse lowers the car, battery or not."""
    # L1: 9 A house + 10 A car = 19 A, 5 A over 16 - 2; the battery charges 9 kW
    circuit = (19 * 0.23, 12 * 0.23, 12 * 0.23)
    phases = tuple(kw + 3.0 for kw in circuit)
    reading = fuse.Reading(phases, 9.0, 10, 10, circuit_kw=circuit)
    limits = fuse.limits(reading, 35, 2, 10, ev_wanted=True, circuit_a=16)
    assert limits["ev_current_a"] == 0  # 10 - 5 = 5 A is below the car's 6 A
    circuit = (17 * 0.23, 12 * 0.23, 12 * 0.23)
    reading = fuse.Reading(phases, 9.0, 10, 10, circuit_kw=circuit)
    assert (
        fuse.limits(reading, 35, 2, 10, ev_wanted=True, circuit_a=16)["ev_current_a"]
        == 7
    )


def test_a_late_car_reading_trims_the_car_on_the_circuit():
    """Test that a car not reported yet is lowered from its setting, not stopped."""
    # Raised to 8 A, it draws, the circuit reads 14.3 A while the car reads 0 A
    circuit = (14.3 * 0.23, 10 * 0.23, 10 * 0.23)
    reading = fuse.Reading(circuit, ev_a=0, ev_setting_a=8, circuit_kw=circuit)
    limits = fuse.limits(reading, 35, 0, 10, ev_wanted=True, circuit_a=14)
    assert limits["ev_current_a"] == 7


def test_an_overloaded_circuit_lowers_a_car_that_should_not_charge():
    """Test that a car charging by hand is lowered when the circuit is over."""
    circuit = (20 * 0.23, 12 * 0.23, 12 * 0.23)
    reading = fuse.Reading(circuit, ev_a=10, ev_setting_a=10, circuit_kw=circuit)
    assert (
        fuse.limits(reading, 35, 0, 10, ev_wanted=False, circuit_a=16)["ev_current_a"]
        == 6
    )
    # Not over: left alone
    circuit = (14 * 0.23, 12 * 0.23, 12 * 0.23)
    reading = fuse.Reading(circuit, ev_a=10, ev_setting_a=10, circuit_kw=circuit)
    limits = fuse.limits(reading, 35, 0, 10, ev_wanted=False, circuit_a=16)
    assert limits["ev_current_a"] == 10
    assert limits["circuit_room_a"] == 12.0


def test_a_missing_circuit_reading_holds_the_car_at_its_lowest():
    """Test that without the circuit's load the car gets 6 A, the battery its room."""
    phases = (1.0, 1.0, 1.0)
    reading = fuse.Reading(phases, ev_a=10, ev_setting_a=10, circuit_kw=None)
    limits = fuse.limits(reading, 35, 0, 10, ev_wanted=True, circuit_a=16)
    assert limits["ev_current_a"] == fuse.EV_MIN_A
    assert "circuit_room_a" not in limits
    assert limits["grid_limit_kw"] > 0
    # Without a circuit fuse the same reading is unchanged
    assert fuse.limits(reading, 35, 0, 10, ev_wanted=True) == fuse.limits(
        fuse.Reading(phases, ev_a=10, ev_setting_a=10), 35, 0, 10, ev_wanted=True
    )


def test_update_guard_reads_the_circuit_only_with_its_fuse():
    """Test the circuit sensors from HA states: W, missing, and off at 0 A."""
    states = {
        "sensor.l1": state(1.0, "kW"),
        "sensor.l2": state(1.0, "kW"),
        "sensor.l3": state(1.0, "kW"),
        "sensor.c1": state(3220, "W"),
        "sensor.c2": state(1.0, "kW"),
        "sensor.c3": state(1.0, "kW"),
        "sensor.ev1": state(0.0, "A"),
        "sensor.ev": state(0.0, "A"),
    }
    hass = MagicMock()
    hass.states.get = states.get
    hass.data = {
        DOMAIN: {
            "config": {
                "main_fuse": 35,
                "fuse_margin": 0,
                "ev_charger_max_power": 6900,
                "ev_circuit_fuse": 16,
                "grid_phase_import_sensors": ["sensor.l1", "sensor.l2", "sensor.l3"],
                "ev_phase_current_sensors": ["sensor.ev1"],
                "ev_charger_current_number": "sensor.ev",
                "ev_circuit_load_sensors": ["sensor.c1", "sensor.c2", "sensor.c3"],
            }
        }
    }
    with (
        patch.object(fuse_guard.dt_utils, "now", return_value=NOW),
        patch.object(fuse_guard, "_car_wanted", return_value=True),
    ):
        fuse_guard.update_guard(hass)
        # L1: 3.22 kW = 14 A, 2 A left: too little for the car
        assert hass.data[DOMAIN]["fuse_guard"]["circuit_room_a"] == 2.0
        assert hass.data[DOMAIN]["fuse_guard"]["ev_current_a"] == 0
        del states["sensor.c3"]
        fuse_guard.update_guard(hass)
        assert "circuit_room_a" not in hass.data[DOMAIN]["fuse_guard"]
        # Off: the missing sensor is not read
        hass.data[DOMAIN]["config"]["ev_circuit_fuse"] = 0
        hass.data[DOMAIN].pop("fuse_guard_smoothing")
        fuse_guard.update_guard(hass)
        assert hass.data[DOMAIN]["fuse_guard"]["ev_current_a"] == 10


# Tekniska verken's day and night power charges (Nov 2026)
PEAK_TARIFF = tariff.Tariff(
    power_charges=(
        tariff.PowerCharge(81.25, tariff.Period(start_hour=6, end_hour=23)),
        tariff.PowerCharge(40.0, tariff.Period(start_hour=23, end_hour=6)),
    )
)
SAUNA = dt.datetime(2026, 11, 29, 20, 15, tzinfo=TZ)
# The plan's peaks that day: the day peak 6.21 kW (22 Nov 06-07), the night's 3.0
PEAKS = (
    {"charge": 0, "month": "2026-11", "reached_kw": 6.21, "planned_kw": 6.21},
    {"charge": 1, "month": "2026-11", "reached_kw": 3.0, "planned_kw": 3.0},
)


def test_peak_guard_keeps_the_hour_at_the_planned_peak():
    """Test the 2026-11-29 sauna: 2.2 kWh by 20:15 leaves 3.96 kWh for 45 minutes."""
    budget = fuse.peak_budget(PEAK_TARIFF, SAUNA, PEAKS, None)
    assert budget is not None
    assert budget == pytest.approx(6.16)
    assert fuse.peak_limit(budget, 2.2, SAUNA) == pytest.approx(3.96 / 0.75)
    # Over the budget already: nothing more from the grid
    assert fuse.peak_limit(budget, 6.5, SAUNA) == 0.0
    # Nothing imported at the hour's start: the whole budget
    assert fuse.peak_limit(budget, 0.0, SAUNA.replace(minute=0)) == pytest.approx(6.16)
    # The last quarter: spread over a quarter, not growing towards the hour's end
    end = SAUNA.replace(minute=59, second=59)
    assert fuse.peak_limit(3.0, 0.0, end) == pytest.approx(12.0)
    assert fuse.peak_limit(3.0, 0.0, SAUNA.replace(minute=50)) == pytest.approx(12.0)


def test_peak_guard_budget_per_charge_and_plan():
    """Test the raised peak, the night charge, the history and no import charge."""
    raised = ({**PEAKS[0], "planned_kw": 9.0}, PEAKS[1])
    assert fuse.peak_budget(PEAK_TARIFF, SAUNA, raised, None) == pytest.approx(8.95)
    night = SAUNA.replace(hour=23, minute=30)
    assert fuse.peak_budget(PEAK_TARIFF, night, PEAKS, None) == pytest.approx(2.95)
    # Without a plan: the month's reached peak in the charge's period (UTC hours)
    history = {
        dt.datetime(2026, 11, 22, 5, tzinfo=dt.UTC): 6.21,  # 06-07 local
        dt.datetime(2026, 11, 22, 4, tzinfo=dt.UTC): 7.0,  # 05-06: the night's
        dt.datetime(2026, 10, 30, 12, tzinfo=dt.UTC): 9.0,  # last month
    }
    assert fuse.peak_budget(PEAK_TARIFF, SAUNA, (), history) == pytest.approx(6.16)
    # An old plan below the month's reached peak: the reached peak
    higher = {**history, dt.datetime(2026, 11, 28, 18, tzinfo=dt.UTC): 7.5}
    assert fuse.peak_budget(PEAK_TARIFF, SAUNA, PEAKS, higher) == pytest.approx(7.45)
    # No hour of this month in the period known (none fetched, the month's first
    # hours, last month's history after the rollover): no budget, not 0
    assert fuse.peak_budget(PEAK_TARIFF, SAUNA, (), {}) is None
    night_only = {dt.datetime(2026, 11, 1, 0, tzinfo=dt.UTC): 2.0}
    assert fuse.peak_budget(PEAK_TARIFF, SAUNA, (), night_only) is None
    december = SAUNA.replace(month=12, day=1, hour=7)
    assert fuse.peak_budget(PEAK_TARIFF, december, (), history) is None
    # A plan of last month is not used, nor is anything known without history
    old = ({**PEAKS[0], "month": "2026-10"},)
    assert fuse.peak_budget(PEAK_TARIFF, SAUNA, old, None) is None
    assert fuse.peak_budget(tariff.Tariff(), SAUNA, PEAKS, history) is None
    export = tariff.Tariff(power_charges=(tariff.PowerCharge(10.0, export=True),))
    assert fuse.peak_budget(export, SAUNA, PEAKS, history) is None


def peak_hass(states, config=None, plan=None):
    """Return a hass with the peak guard's counter, the plan and captured tasks."""
    hass = MagicMock()
    hass.states.get = states.get
    hass.data = {
        DOMAIN: {
            "config": {"grid_import_sensor": "sensor.counter", **(config or {})},
            "plan": plan,
        }
    }
    hass.tasks = []
    hass.async_create_task = hass.tasks.append
    return hass


async def run_tasks(hass, counter_at_hour=None):
    """Run the guard's statistics fetches, the 5-minute row's state as given."""
    recorder = MagicMock()
    recorder.async_add_executor_job = AsyncMock(side_effect=lambda fn, *args: fn(*args))

    def statistics(_hass, start, _end, ids, *_):
        if counter_at_hour is None:
            return {}
        return {
            i: [{"start": start.timestamp(), "state": counter_at_hour}] for i in ids
        }

    with (
        patch.object(fuse_guard, "get_instance", return_value=recorder),
        patch.object(fuse_guard, "statistics_during_period", statistics),
        patch.object(fuse_guard, "_hourly_import", AsyncMock(return_value={})),
    ):
        while hass.tasks:
            await hass.tasks.pop(0)


def guard_at(hass, moment):
    """Update the guard at `moment` with the Tekniska verken tariff."""
    with (
        patch.object(fuse_guard.dt_utils, "now", return_value=moment),
        patch.object(fuse_guard, "get_tariff", return_value=PEAK_TARIFF),
    ):
        fuse_guard.update_guard(hass)
    return hass.data[DOMAIN]["fuse_guard"]


def at_budget_rate(guard) -> bool:
    """Return whether the guard holds the budget's rate (the hour so far unknown)."""
    return (
        guard["peak_limit_kw"] == pytest.approx(6.16) and "hour_import_kwh" not in guard
    )


async def test_peak_guard_counts_the_hour_from_the_counter():
    """Test the hour's start at its first reading, and without a fuse."""
    hour = SAUNA.replace(minute=0)
    plan = dataclasses.replace(make_plan(hour, size=8), peaks=PEAKS)
    states = {"sensor.counter": state(1000.0, "kWh", hour - dt.timedelta(seconds=10))}
    hass = peak_hass(states, plan=plan)
    # The hour before: its start is not known (no statistics), no guard
    assert guard_at(hass, hour - dt.timedelta(seconds=10)) is None
    await run_tasks(hass)
    # The first reading of the hour is its start
    states["sensor.counter"] = state(1000.01, "kWh", hour + dt.timedelta(seconds=5))
    guard = guard_at(hass, hour + dt.timedelta(seconds=5))
    assert guard["hour_import_kwh"] == 0.0
    await run_tasks(hass)
    states["sensor.counter"] = state(1002210, "Wh", SAUNA)
    guard = guard_at(hass, SAUNA)
    assert guard["hour_import_kwh"] == pytest.approx(2.2)
    assert guard["peak_budget_kw"] == pytest.approx(6.16)
    assert guard["peak_limit_kw"] == pytest.approx(3.96 / 0.75, abs=0.01)
    assert guard["grid_limit_kw"] == pytest.approx(5.1, abs=0.06)  # less the margin
    assert guard["ev_current_a"] is None
    assert "room_a" not in guard
    # A silent counter: the budget's own rate (the hour so far unknown)
    assert at_budget_rate(guard_at(hass, SAUNA + dt.timedelta(minutes=5)))


async def test_peak_guard_after_a_restart_uses_the_statistics():
    """Test the hour's start from the 5-minute row before it, after a restart."""
    hour = SAUNA.replace(minute=0)
    plan = dataclasses.replace(make_plan(hour, size=8), peaks=PEAKS)
    hass = peak_hass({"sensor.counter": state(1002.2, "kWh", SAUNA)}, plan=plan)
    assert at_budget_rate(guard_at(hass, SAUNA))
    await run_tasks(hass, counter_at_hour=1000.0)
    guard = guard_at(hass, SAUNA)
    assert guard["hour_import_kwh"] == pytest.approx(2.2)
    # A missing row leaves the hour at the budget's rate
    hass = peak_hass({"sensor.counter": state(1002.2, "kWh", SAUNA)}, plan=plan)
    guard_at(hass, SAUNA)
    await run_tasks(hass)
    assert at_budget_rate(guard_at(hass, SAUNA))


async def test_peak_guard_and_fuse_take_the_lower_limit():
    """Test the fuse and the peak limit together, and the fuse without a counter."""
    hour = SAUNA.replace(minute=0)
    plan = dataclasses.replace(make_plan(hour, size=8), peaks=PEAKS)
    states = {
        "sensor.l1": state(1.5, "kW", SAUNA),
        "sensor.l2": state(1.5, "kW", SAUNA),
        "sensor.l3": state(1.5, "kW", SAUNA),
        "sensor.counter": state(1002.2, "kWh", SAUNA),
    }
    config = {
        "main_fuse": 20,
        "fuse_margin": 0,
        "grid_phase_import_sensors": ["sensor.l1", "sensor.l2", "sensor.l3"],
    }
    hass = peak_hass(states, config, plan)
    guard_at(hass, SAUNA)
    await run_tasks(hass, counter_at_hour=1000.0)
    guard = guard_at(hass, SAUNA)
    # The fuse allows 13.8 kW, the hour 5.28
    assert guard["room_a"] == pytest.approx(13.5, abs=0.05)
    assert guard["grid_limit_kw"] == pytest.approx(5.1, abs=0.06)
    # A fuse lower than the peak guard: 6 A allows 4.14 kW
    hass.data[DOMAIN]["config"]["main_fuse"] = 6
    del hass.data[DOMAIN]["fuse_guard_smoothing"]
    assert guard_at(hass, SAUNA)["grid_limit_kw"] == pytest.approx(4.1, abs=0.06)
    # Without the counter the fuse part still works
    del states["sensor.counter"]
    del hass.data[DOMAIN]["fuse_guard_smoothing"]
    guard = guard_at(hass, SAUNA)
    assert at_budget_rate(guard)
    assert guard["grid_limit_kw"] == pytest.approx(4.1, abs=0.06)


async def test_peak_guard_turns_the_heat_pump_off():
    """Test the peak at risk and the heat pump off for the hour."""
    hour = SAUNA.replace(minute=0)
    plan = dataclasses.replace(make_plan(hour, size=8), peaks=PEAKS)
    states = {
        "sensor.l1": state(2.5, "kW", SAUNA),
        "sensor.l2": state(2.5, "kW", SAUNA),
        "sensor.l3": state(2.5, "kW", SAUNA),
        "sensor.counter": state(1002.2, "kWh", SAUNA),
    }
    config = {
        "main_fuse": 20,
        "fuse_margin": 0,
        "grid_phase_import_sensors": ["sensor.l1", "sensor.l2", "sensor.l3"],
    }
    hass = peak_hass(states, config, plan)
    guard_at(hass, SAUNA)
    await run_tasks(hass, counter_at_hour=1000.0)
    # 7.5 kW against the 5.28 kW limit: not at once, after 2 minutes (0.07 kWh)
    assert "heat_pump_off_until" not in guard_at(hass, SAUNA)
    later = SAUNA + dt.timedelta(minutes=2)
    for entity_id in ("sensor.l1", "sensor.l2", "sensor.l3"):
        states[entity_id] = state(2.5, "kW", later)
    states["sensor.counter"] = state(1002.4, "kWh", later)
    guard = guard_at(hass, later)
    end = hour + dt.timedelta(hours=1)
    assert guard["peak_at_risk"] == "over"
    assert guard["heat_pump_off_until"] == end.isoformat()
    assert hass.data[DOMAIN]["peak_heat_pump_off"] == end
    # Kept for the hour while the battery holds the limit again
    states["sensor.l1"] = state(0.5, "kW", later)
    assert guard_at(hass, later)["heat_pump_off_until"] == end.isoformat()


async def test_peak_at_risk_when_the_battery_will_not_last():
    """Test the warning when the house above the limit needs more than the battery."""
    hour = SAUNA.replace(minute=0)
    plan = dataclasses.replace(make_plan(hour, size=8), peaks=PEAKS)
    # The house at 8 kW, the battery covering 2.7 kW above the 5.28 kW limit
    states = {
        "sensor.l1": state(1.76, "kW", SAUNA),
        "sensor.l2": state(1.76, "kW", SAUNA),
        "sensor.l3": state(1.76, "kW", SAUNA),
        "sensor.inverter": state(2720, "W", SAUNA),
        "sensor.counter": state(1002.2, "kWh", SAUNA),
        "sensor.soc": state(15.0, "%", SAUNA),
    }
    config = {
        "main_fuse": 20,
        "fuse_margin": 0,
        "grid_phase_import_sensors": ["sensor.l1", "sensor.l2", "sensor.l3"],
        "inverter_ac_power_sensor": "sensor.inverter",
        "battery_soc_sensor": "sensor.soc",
        "battery_capacity": 25600,
        "battery_shutdown_soc": 10,
    }
    hass = peak_hass(states, config, plan)
    guard_at(hass, SAUNA)
    await run_tasks(hass, counter_at_hour=1000.0)
    # 2.7 kW for 45 minutes = 2.0 kWh, 1.28 kWh above the shutdown SOC: at risk
    # once it lasts (a heat pump's start is a moment)
    assert "peak_at_risk" not in guard_at(hass, SAUNA)

    def at(moment, soc=15.0):
        for entity_id, item in list(states.items()):
            states[entity_id] = state(
                item.state, item.attributes.get("unit_of_measurement"), moment
            )
        states["sensor.soc"] = state(soc, "%", moment)
        return guard_at(hass, moment)

    minute = dt.timedelta(minutes=1)
    assert "peak_at_risk" not in at(SAUNA + 2 * minute)
    assert at(SAUNA + 3 * minute)["peak_at_risk"] == "battery"
    assert "peak_at_risk" not in at(SAUNA + 4 * minute, soc=30.0)
    # Short again (the limit rises as the hour goes on): it must last again
    assert "peak_at_risk" not in at(SAUNA + 5 * minute, soc=13.0)
    assert "peak_at_risk" not in at(SAUNA + 7 * minute, soc=13.0)
    assert at(SAUNA + 8 * minute, soc=13.0)["peak_at_risk"] == "battery"


def test_peak_over_nets_the_time_below_the_limit():
    """Test that a reading over at each load step does not add up over the hour."""
    hass = peak_hass({})
    second = dt.timedelta(seconds=1)
    moment = SAUNA

    def risk(grid_kw, seconds):
        nonlocal moment
        moment += seconds * second
        guard = {"peak_limit_kw": 5.0, "grid_kw": grid_kw}
        return fuse_guard._peak_risk(hass, guard, moment)

    risk(4.8, 0)
    for _ in range(5):
        # An oven element: one 10 s reading 2.5 kW over before the battery follows
        assert risk(7.5, 10) is None
        for _ in range(3):
            assert risk(4.8, 60) is None
    # Persistently above: at risk
    assert risk(6.0, 60) is None
    assert risk(6.0, 60) == "over"


async def test_peak_guard_retries_the_hour_start():
    """Test that a missing 5-minute row is fetched again, at most once a minute."""
    hour = SAUNA.replace(minute=0)
    plan = dataclasses.replace(make_plan(hour, size=8), peaks=PEAKS)
    states = {"sensor.counter": state(1002.2, "kWh", SAUNA)}
    hass = peak_hass(states, plan=plan)
    guard_at(hass, SAUNA)
    await run_tasks(hass)
    assert at_budget_rate(guard_at(hass, SAUNA + dt.timedelta(seconds=30)))
    assert not hass.tasks
    assert at_budget_rate(guard_at(hass, SAUNA + dt.timedelta(minutes=1)))
    assert len(hass.tasks) == 1
    await run_tasks(hass, counter_at_hour=1000.0)
    guard = guard_at(hass, SAUNA + dt.timedelta(minutes=1))
    assert guard["hour_import_kwh"] == pytest.approx(2.2)


async def test_peak_guard_takes_the_highest_meter():
    """Test a lagging meter and one that reset with a list of meters."""
    hour = SAUNA.replace(minute=0)
    plan = dataclasses.replace(make_plan(hour, size=8), peaks=PEAKS)
    states = {
        "sensor.counter": state(1002.2, "kWh", SAUNA),
        "sensor.tibber": state(1001.0, "kWh", SAUNA),
    }
    config = {"grid_import_sensor": ["sensor.counter", "sensor.tibber"]}
    hass = peak_hass(states, config, plan)
    guard_at(hass, SAUNA)
    await run_tasks(hass, counter_at_hour=1000.0)
    assert guard_at(hass, SAUNA)["hour_import_kwh"] == pytest.approx(2.2)
    states["sensor.tibber"] = state(3.0, "kWh", SAUNA)
    states["sensor.counter"] = state(1001.0, "kWh", SAUNA)
    assert guard_at(hass, SAUNA)["hour_import_kwh"] == pytest.approx(1.0)


async def test_peak_guard_leaves_out_a_jumped_meter():
    """Test a meter that resumes with a stop's energy (2026-12-18: +69 kWh)."""
    hour = SAUNA.replace(minute=0)
    plan = dataclasses.replace(make_plan(hour, size=8), peaks=PEAKS)
    states = {
        "sensor.counter": state(1069.0, "kWh", SAUNA),
        "sensor.solis": state(502.2, "kWh", SAUNA),
    }
    config = {"main_fuse": 20, "grid_import_sensor": ["sensor.counter", "sensor.solis"]}
    hass = peak_hass(states, config, plan)
    guard_at(hass, SAUNA)
    await run_tasks(hass, counter_at_hour=1000.0)
    # The 5-minute rows: the HAN counter frozen at 1000 before the hour, Solis at 500
    hass.data[DOMAIN]["peak_hour"]["starts"] = {
        "sensor.counter": 1000.0,
        "sensor.solis": 500.0,
    }
    assert guard_at(hass, SAUNA)["hour_import_kwh"] == pytest.approx(2.2)
    # Only the jumped meter: the hour so far unknown, the budget's own rate
    del states["sensor.solis"]
    assert at_budget_rate(guard_at(hass, SAUNA))


async def test_peak_guard_trusts_a_still_counter_while_its_meter_reports():
    """Test a counter that MQTT does not rewrite while nothing is imported."""
    hour = SAUNA.replace(minute=0)
    plan = dataclasses.replace(make_plan(hour, size=8), peaks=PEAKS)
    late = SAUNA + dt.timedelta(minutes=10)
    states = {
        "sensor.l1": state(0.0, "kW", late),
        "sensor.counter": state(1002.2, "kWh", SAUNA),
    }
    config = {"grid_phase_import_sensors": ["sensor.l1"]}
    hass = peak_hass(states, config, plan)
    guard_at(hass, SAUNA)
    await run_tasks(hass, counter_at_hour=1000.0)
    guard = guard_at(hass, late)
    assert guard["hour_import_kwh"] == pytest.approx(2.2)
    # Still while the phases import: the counter is broken, not trusted
    states["sensor.l1"] = state(2.0, "kW", late)
    assert at_budget_rate(guard_at(hass, late))
    # The phases silent too: the counter is not trusted
    states["sensor.l1"] = state(0.0, "kW", SAUNA)
    assert at_budget_rate(guard_at(hass, late))


async def test_peak_guard_falls_back_to_the_inverter_meter():
    """Test the grid and the offset from the inverter's meter once the phases go."""
    hour = SAUNA.replace(minute=0)
    plan = dataclasses.replace(make_plan(hour, size=8), peaks=PEAKS)
    states = {
        "sensor.l1": state(1.5, "kW", SAUNA),
        "sensor.l2": state(1.5, "kW", SAUNA),
        "sensor.l3": state(1.5, "kW", SAUNA),
        "sensor.inverter_meter": state(4000, "W", SAUNA),
        "sensor.counter": state(1002.2, "kWh", SAUNA),
    }
    config = {
        "main_fuse": 20,
        "fuse_margin": 0,
        "grid_phase_import_sensors": ["sensor.l1", "sensor.l2", "sensor.l3"],
        "inverter_grid_power_sensor": "sensor.inverter_meter",
    }
    hass = peak_hass(states, config, plan)
    guard_at(hass, SAUNA)
    await run_tasks(hass, counter_at_hour=1000.0)
    assert guard_at(hass, SAUNA)["inverter_meter_offset_kw"] == pytest.approx(0.5)
    # The HAN meter silent for 5 minutes: the inverter's meter plus the last offset
    later = SAUNA + dt.timedelta(minutes=5)
    states["sensor.inverter_meter"] = state(6000, "W", later)
    del hass.data[DOMAIN]["fuse_guard_smoothing"]
    guard = guard_at(hass, later)
    assert "room_a" not in guard
    assert guard["grid_kw"] == pytest.approx(6.5)
    assert at_budget_rate(guard)
    assert guard["grid_limit_kw"] == pytest.approx(6.16 - 0.5, abs=0.06)
    # Published for the follow script's stale-guard budget
    assert guard["inverter_meter_offset_kw"] == pytest.approx(0.5)


async def test_peak_guard_lowers_the_car():
    """Test the car's current within what the peak limit leaves after the house."""
    hour = SAUNA.replace(minute=0)
    plan = dataclasses.replace(make_plan(hour, size=8), peaks=PEAKS)
    states = {
        **{f"sensor.l{n}": state(1.5 + CAR_KW, "kW", SAUNA) for n in (1, 2, 3)},
        **{f"sensor.ev{n}": state(16.0, "A", SAUNA) for n in (1, 2, 3)},
        "sensor.counter": state(1002.2, "kWh", SAUNA),
        "number.ev": state(16.0, "A", SAUNA),
        "sensor.pv": state(0.0, "kW", SAUNA),
    }
    config = {
        "main_fuse": 25,
        "fuse_margin": 0,
        "grid_phase_import_sensors": ["sensor.l1", "sensor.l2", "sensor.l3"],
        "ev_phase_current_sensors": ["sensor.ev1", "sensor.ev2", "sensor.ev3"],
        "ev_charger_current_number": "number.ev",
        "forecast_pv_sensor": "sensor.pv",
    }
    hass = peak_hass(states, config, plan)
    guard_at(hass, SAUNA)
    await run_tasks(hass, counter_at_hour=1000.0)
    # 5.28 kW for the rest of the hour, 4.5 for the house: 1.1 A, the car paused
    assert guard_at(hass, SAUNA)["ev_current_a"] == 0
    # 5 kW of PV: 8.4 A
    states["sensor.pv"] = state(5.0, "kW", SAUNA)
    del hass.data[DOMAIN]["fuse_guard_smoothing"]
    assert guard_at(hass, SAUNA)["ev_current_a"] == 8


async def test_peak_guard_keeps_a_car_not_reported_yet():
    """Test a car that has started but whose current the charger has not reported."""
    hour = SAUNA.replace(minute=0)
    plan = dataclasses.replace(make_plan(hour, size=8), peaks=PEAKS)
    # 0.3 kW of house and the car at 6 A per phase: 5.04 kW under the 5.28 kW limit
    car_kw = 6 * fuse.VOLTAGE / 1000
    states = {
        **{f"sensor.l{n}": state(0.3 + car_kw, "kW", SAUNA) for n in (1, 2, 3)},
        **{f"sensor.ev{n}": state(0.0, "A", SAUNA) for n in (1, 2, 3)},
        "sensor.counter": state(1002.2, "kWh", SAUNA),
        "number.ev": state(6.0, "A", SAUNA),
    }
    config = {
        "main_fuse": 25,
        "fuse_margin": 0,
        "grid_phase_import_sensors": ["sensor.l1", "sensor.l2", "sensor.l3"],
        "ev_phase_current_sensors": ["sensor.ev1", "sensor.ev2", "sensor.ev3"],
        "ev_charger_current_number": "number.ev",
    }
    hass = peak_hass(states, config, plan)
    guard_at(hass, SAUNA)
    await run_tasks(hass, counter_at_hour=1000.0)
    guard = guard_at(hass, SAUNA)
    assert guard["ev_unreported_a"] == 6
    assert guard["ev_current_a"] == 6
    # Still not reported a moment later (the guard's last current 6, not a pause)
    assert guard_at(hass, SAUNA)["ev_current_a"] == 6
    # Reported: the same
    for n in (1, 2, 3):
        states[f"sensor.ev{n}"] = state(6.0, "A", SAUNA)
    assert guard_at(hass, SAUNA)["ev_current_a"] == 6


def car_hass(plan, **readings):
    """Return a hass with a 1 kW house, a 16 A charger and the car, and its states."""
    config = {
        "main_fuse": 25,
        "fuse_margin": 0,
        "grid_phase_import_sensors": ["sensor.l1", "sensor.l2", "sensor.l3"],
        "ev_phase_current_sensors": ["sensor.ev1", "sensor.ev2", "sensor.ev3"],
        "ev_charger_current_number": "number.ev",
        "forecast_pv_sensor": "sensor.pv",
    }
    states: dict[str, Any] = {}
    set_car(states, SAUNA, **readings)
    return peak_hass(states, config, plan), states


def set_car(states, moment, *, car_a, imported):
    """Set the 1 kW house plus the car at `car_a` and the hour's import at `moment`."""
    for n in (1, 2, 3):
        states[f"sensor.l{n}"] = state(
            1 / 3 + car_a * fuse.VOLTAGE / 1000, "kW", moment
        )
        states[f"sensor.ev{n}"] = state(float(car_a), "A", moment)
    states["sensor.counter"] = state(1000.0 + imported, "kWh", moment)
    states["number.ev"] = state(16.0, "A", moment)
    states["sensor.pv"] = state(0.0, "kW", moment)


# The owner's 1.77 kW day peak: a 1.77 kW limit at the planned rate all hour
TIGHT = ({**PEAKS[0], "planned_kw": 1.82}, PEAKS[1])


def tight_import(moment):
    """Return the kWh imported by `moment` at the tight hour's 1.77 kW."""
    return 1.77 * (moment - SAUNA.replace(minute=0)).total_seconds() / 3600


async def test_peak_guard_keeps_a_paused_car_paused():
    """Test that a car the guard paused is not taken to draw its setting.

    Paused, the charger's switch is off and its setting stays 16 A: the house's
    1 kW was taken as the car's, room 17 A, and every 15 minutes the car got 16 A.
    """
    hour = SAUNA.replace(minute=0)
    plan = dataclasses.replace(make_plan(hour, size=8), peaks=TIGHT)
    hass, states = car_hass(plan, car_a=16, imported=tight_import(SAUNA))
    guard_at(hass, SAUNA)
    await run_tasks(hass, counter_at_hour=1000.0)
    assert guard_at(hass, SAUNA)["ev_current_a"] == 0
    for minutes in (1, 16, 31):
        moment = SAUNA + dt.timedelta(minutes=minutes)
        set_car(states, moment, car_a=0, imported=tight_import(moment))
        guard = guard_at(hass, moment)
        assert guard["ev_unreported_a"] == 16
        assert guard["ev_current_a"] == 0


async def test_peak_guard_gives_the_car_the_plans_power():
    """Test the car at the plan's power (the battery covering it), and only then."""
    hour = SAUNA.replace(minute=0)
    car = dataclasses.replace(
        make_plan(hour, size=8, ev_power_kw=[3 * CAR_KW] * 8), peaks=TIGHT
    )
    hass, _ = car_hass(car, car_a=16, imported=tight_import(SAUNA))
    guard_at(hass, SAUNA)
    await run_tasks(hass, counter_at_hour=1000.0)
    assert guard_at(hass, SAUNA)["ev_current_a"] == 16
    # The peak at risk (the battery not holding): capped to the peak limit, paused
    for risk in ("over", "battery"):
        del hass.data[DOMAIN]["fuse_guard_smoothing"]
        with patch.object(fuse_guard, "_peak_risk", return_value=risk):
            assert guard_at(hass, SAUNA)["ev_current_a"] == 0
    # A plan without the car, or a stale one: capped to the peak limit, paused
    stale = dataclasses.replace(car, finished=hour - dt.timedelta(minutes=20))
    no_car = dataclasses.replace(make_plan(hour, size=8), peaks=TIGHT)
    for plan in (no_car, stale):
        hass.data[DOMAIN]["plan"] = plan
        del hass.data[DOMAIN]["fuse_guard_smoothing"]
        assert guard_at(hass, SAUNA)["ev_current_a"] == 0


async def test_peak_guard_keeps_the_car_capped_for_the_hour_at_risk():
    """Test the plan's car power dropped for the rest of the hour once at risk.

    Dropped only while `peak_at_risk` lasted, the netted `over` cleared minutes after
    the cap and the car was raised to 16 A and over the limit again.
    """
    hour = SAUNA.replace(minute=0)
    car = dataclasses.replace(
        make_plan(
            hour,
            size=8,
            ev_power_kw=[3 * CAR_KW] * 8,
            finished=hour + dt.timedelta(hours=1),
        ),
        peaks=TIGHT,
    )
    hass, states = car_hass(car, car_a=16, imported=tight_import(SAUNA))
    guard_at(hass, SAUNA)
    await run_tasks(hass, counter_at_hour=1000.0)
    with patch.object(fuse_guard, "_peak_risk", return_value="over"):
        assert guard_at(hass, SAUNA)["ev_current_a"] == 0
    # The risk cleared: still capped to the plain room for the hour
    later = SAUNA + dt.timedelta(minutes=5)
    set_car(states, later, car_a=0, imported=tight_import(later))
    del hass.data[DOMAIN]["fuse_guard_smoothing"]
    guard = guard_at(hass, later)
    assert "peak_at_risk" not in guard
    assert guard["ev_current_a"] == 0
    # The next hour: the plan's power again
    nxt = hour + dt.timedelta(hours=1, minutes=5)
    set_car(states, nxt, car_a=0, imported=tight_import(nxt))
    guard_at(hass, nxt)
    await run_tasks(hass, counter_at_hour=1000.0 + tight_import(nxt.replace(minute=0)))
    del hass.data[DOMAIN]["fuse_guard_smoothing"]
    assert guard_at(hass, nxt)["ev_current_a"] == 16


def test_peak_battery_short_counts_the_plans_car():
    """Test the battery covering the plan's car above the room it leaves.

    An 11 kW car at a 6 kW limit, 3 kW of house, 45 minutes left: (3 + 11 - 6) kW
    for 0.75 h = 6 kWh against 5.5 above the shutdown SOC.
    """
    hour = SAUNA.replace(minute=0)
    car = make_plan(
        hour, size=8, ev_power_kw=[11.0] * 8, finished=hour + dt.timedelta(hours=1)
    )
    config = {
        "battery_soc_sensor": "sensor.soc",
        "battery_capacity": 10000,
        "battery_shutdown_soc": 10,
    }
    hass = peak_hass({"sensor.soc": state(65.0, "%", SAUNA)}, config, car)
    guard = {"house_a": [1000 / fuse.VOLTAGE] * 3, "ev_current_a": 16}
    assert fuse_guard._battery_short(hass, guard, 6.0, SAUNA)
    # No car charging, or the plan's power dropped for the hour at risk: enough
    assert not fuse_guard._battery_short(hass, {**guard, "ev_current_a": 0}, 6.0, SAUNA)
    hass.data[DOMAIN]["peak_heat_pump_off"] = hour + dt.timedelta(hours=1)
    assert not fuse_guard._battery_short(hass, guard, 6.0, SAUNA)
    # The car planned for this quarter only: (11 - 3) kW for 0.25 h = 2 kWh, enough
    del hass.data[DOMAIN]["peak_heat_pump_off"]
    one = [0.0, 11.0] + [0.0] * 6
    hass.data[DOMAIN]["plan"] = make_plan(
        hour, ev_power_kw=one, finished=hour + dt.timedelta(hours=1)
    )
    assert not fuse_guard._battery_short(hass, guard, 6.0, SAUNA)


async def test_peak_guard_does_not_add_up_a_reused_grid():
    """Test that the fuse's last values within MAX_AGE do not count a frozen grid."""
    hour = SAUNA.replace(minute=0)
    plan = dataclasses.replace(make_plan(hour, size=8), peaks=PEAKS)
    states = {
        **{f"sensor.l{n}": state(2.5, "kW", SAUNA) for n in (1, 2, 3)},
        "sensor.counter": state(1002.2, "kWh", SAUNA),
    }
    config = {
        "main_fuse": 25,
        "fuse_margin": 0,
        "grid_phase_import_sensors": ["sensor.l1", "sensor.l2", "sensor.l3"],
    }
    hass = peak_hass(states, config, plan)
    guard_at(hass, SAUNA)
    await run_tasks(hass, counter_at_hour=1000.0)
    assert guard_at(hass, SAUNA)["grid_kw"] == pytest.approx(7.5)
    # The HAN meter gone: 7.5 kW against 5.28 would be `over` within a minute
    minute = SAUNA + dt.timedelta(minutes=1)
    states["sensor.l2"] = state("unavailable", reported=minute)
    states["sensor.counter"] = state(1002.3, "kWh", minute)
    guard = guard_at(hass, minute)
    assert "room_a" in guard
    assert "grid_kw" not in guard
    assert "peak_at_risk" not in guard


async def test_peak_guard_starts_each_hour_afresh():
    """Test that a tight hour's limit does not carry over into the next."""
    hour = SAUNA.replace(minute=0)
    plan = dataclasses.replace(make_plan(hour, size=8), peaks=PEAKS)
    late = hour.replace(minute=59, second=50)
    states = {"sensor.counter": state(1006.5, "kWh", late)}
    hass = peak_hass(states, plan=plan)
    guard_at(hass, late)
    await run_tasks(hass, counter_at_hour=1000.0)
    assert guard_at(hass, late)["grid_limit_kw"] == 0.0
    # 15 s later in the next hour: the whole budget at once, not after a minute
    nxt = hour + dt.timedelta(hours=1, seconds=5)
    states["sensor.counter"] = state(1006.5, "kWh", nxt)
    assert guard_at(hass, nxt)["grid_limit_kw"] == pytest.approx(6.2)  # 6.16
    await run_tasks(hass)


async def test_peak_guard_and_fuse_run_on_their_own():
    """Test a missing fuse reading and a failing part."""
    hour = SAUNA.replace(minute=0)
    plan = dataclasses.replace(make_plan(hour, size=8), peaks=PEAKS)
    states = {
        "sensor.l1": state(1.5, "kW", SAUNA),
        "sensor.l2": state(1.5, "kW", SAUNA),
        "sensor.l3": state(1.5, "kW", SAUNA),
        "sensor.counter": state(1002.2, "kWh", SAUNA),
    }
    config = {
        # 6 A of room; the counters are checked against the 20 A fuse's power
        "main_fuse": 20,
        "fuse_margin": 14,
        "grid_phase_import_sensors": ["sensor.l1", "sensor.l2", "sensor.l3"],
    }
    hass = peak_hass(states, config, plan)
    guard_at(hass, SAUNA)
    await run_tasks(hass, counter_at_hour=1000.0)
    assert guard_at(hass, SAUNA)["grid_limit_kw"] == pytest.approx(4.1, abs=0.06)
    # A missing phase: the fuse's last values within MAX_AGE, the peak part goes on
    minute = SAUNA + dt.timedelta(minutes=1)
    states["sensor.l2"] = state("unavailable", reported=minute)
    states["sensor.counter"] = state(1002.5, "kWh", minute)
    guard = guard_at(hass, minute)
    assert guard["room_a"] == pytest.approx(-0.5, abs=0.05)
    assert guard["hour_import_kwh"] == pytest.approx(2.5)
    # A failing part leaves the other working
    with patch.object(fuse_guard, "_peak", side_effect=RuntimeError):
        assert "room_a" in guard_at(hass, minute)
    with patch.object(fuse_guard, "_fuse_part", side_effect=RuntimeError):
        guard = guard_at(hass, minute)
    assert guard["room_a"] == pytest.approx(-0.5, abs=0.05)
    assert guard["hour_import_kwh"] == pytest.approx(2.5)
    # Beyond MAX_AGE the fuse's values are dropped: a peak-only guard
    states["sensor.counter"] = state(1005.5, "kWh", SAUNA + dt.timedelta(minutes=30))
    guard = guard_at(hass, SAUNA + dt.timedelta(minutes=30))
    assert "room_a" not in guard
    assert guard["ev_current_a"] is None
    assert guard["hour_import_kwh"] == pytest.approx(5.5)
    # 0.66 kWh left for the last quarter, less the smoothing margin
    assert guard["grid_limit_kw"] == pytest.approx(0.66 / 0.25 - 0.2, abs=0.06)
    # With a charger the car keeps its last current (a fuse pause stays 0), not None
    hass.data[DOMAIN]["config"]["ev_charger_current_number"] = "number.charger"
    hass.data[DOMAIN]["fuse_guard"]["ev_current_a"] = 0
    later = SAUNA + dt.timedelta(minutes=31)
    states["sensor.counter"] = state(1005.6, "kWh", later)
    assert guard_at(hass, later)["ev_current_a"] == 0
