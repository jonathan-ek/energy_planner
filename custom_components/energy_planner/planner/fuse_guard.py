"""HA glue for the main fuse guard (fuse.py): live readings in, limits out.

Config store only (no defaults: without them there is no guard):
`grid_phase_import_sensors` and optionally `grid_phase_export_sensors` (one per
phase, W or kW, e.g. the HAN port's `sensor.l1_aktiv_effekt_uttag_momentan_effekt`),
`inverter_ac_power_sensor` (W or kW, positive while the inverter delivers power to
the house, e.g. Solis `ac_grid_port_power`), `inverter_grid_power_sensor` (W or kW,
the grid import as the inverter's own meter sees it, which its peak shaving limits;
at the owner's parents it reads about 1.3 kW less than the electricity meter, so the
grid limit is shifted by the difference), `ev_phase_current_sensors` (the
charger's current per phase, A) and `ev_charger_current_number` (its current
setting, A), and for a car circuit fuse (`number.energy_planner_ev_circuit_fuse`)
`ev_circuit_load_sensors` (its load per phase, the car included, W or kW). The fuse
is `number.energy_planner_main_fuse`, the margin `number.energy_planner_fuse_margin`.

The peak guard (`fuse.peak_budget`, `fuse.peak_limit`) runs whenever the tariff has
an import power charge, with or without a fuse: the hour's import so far is the
live `grid_import_sensor` counter (kWh; of a list of meters the highest trusted
one) minus its value at the hour's start, taken at the first reading of each hour
(UTC). After a restart or a silent counter that value comes from the 5-minute
statistics instead (`_async_hour_start`), together with the month's hourly import
for when there is no plan (`battery_plan._hourly_import`); until then the peak
limit is the budget's own rate (`_hour_import`, `_peak`).

The result is in `hass.data[DOMAIN]["fuse_guard"]` (None without a guard), published
by `sensor.energy_planner_fuse_guard`; the inverter script and the car automation
apply it.
"""

import datetime as dt
import logging
import math
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_utils

from ..const import DOMAIN
from . import ev, fuse, settings
from .battery_plan import _hourly_import, actions_now, car_status, trusted_counters
from .tariff import fuse_power
from .timeline import hour_start
from .utils import get_tariff

_LOGGER = logging.getLogger(__name__)

# Readings older than this are not used (the meter reports every 10-20 s)
MAX_AGE = dt.timedelta(seconds=120)
# How often the hour's start is fetched again while it is not known
HOUR_START_RETRY = dt.timedelta(minutes=1)
# kWh imported above the peak limit in the hour, less what the grid stayed below it
# since (the battery does not hold it), for the peak at risk: 1 kW over for 1.2
# minutes, more than the inverter script's minute of lag at a small step
PEAK_OVER_KWH = 0.02
# How long the battery must be short for the hour before the peak is at risk: a
# heat pump's or an oven's start is a moment, not the rest of the hour
PEAK_BATTERY_PERSIST = dt.timedelta(minutes=3)


def _fresh(hass: HomeAssistant, entity_ids: list[str], now) -> bool:
    """Return whether any of the entities reported within `MAX_AGE`.

    MQTT sensors (the parents' HAN port) do not write an unchanged value, so a phase
    that stays at 0 looks old; the meter is alive while any of its sensors reports.
    """
    return any(
        (state := hass.states.get(entity_id)) is not None
        and now - state.last_reported <= MAX_AGE
        for entity_id in entity_ids
    )


def config_entities(config: dict) -> list[str]:
    """Return the entities whose changes update the guard.

    Also while `main_fuse` is 0: the listeners are set up once, and a fuse set later
    should get the live readings without a reload.
    """
    return [
        *(settings.get(config, "grid_phase_import_sensors") or []),
        *(settings.get(config, "grid_phase_export_sensors") or []),
        *(
            entity_id
            for key in ("inverter_ac_power_sensor", "inverter_grid_power_sensor")
            if (entity_id := settings.get(config, key))
        ),
        *(settings.get(config, "ev_phase_current_sensors") or []),
        *(settings.get(config, "ev_circuit_load_sensors") or []),
        # The peak guard's counter, also without a fuse
        *_meters(config),
    ]


def _meters(config: dict) -> list[str]:
    """Return the grid import counters (`grid_import_sensor`: one or a list)."""
    meters = settings.get(config, "grid_import_sensor") or []
    return [meters] if isinstance(meters, str) else list(meters)


async def _async_hour_start(
    hass: HomeAssistant, meters: list[str], hour: dt.datetime, *, counters: bool
) -> None:
    """Fetch the month's hourly import and, with `counters`, the counters at `hour`.

    The counters from the 5-minute statistics' row before the hour: its `state` is
    the counter's last value before the hour (summing the hour's rows, as
    `_hourly_import` does, stops at the last quarter start). Only meters without a
    start yet get one; a meter without the row stays without.
    """
    data = hass.data[DOMAIN]
    month_start = dt_utils.start_of_local_day(
        dt_utils.as_local(hour).date().replace(day=1)
    )
    history = await _hourly_import(
        hass,
        meters,
        month_start,
        hour,
        fuse_power(settings.number(data["config"], "main_fuse")),
    )
    starts = {}
    if counters:
        before = hour - dt.timedelta(minutes=5)
        stats = await get_instance(hass).async_add_executor_job(
            statistics_during_period,
            hass,
            before,
            hour,
            set(meters),
            "5minute",
            {"energy": "kWh"},
            {"state"},
        )
        for meter in meters:
            value = next(
                (
                    row.get("state")
                    for row in stats.get(meter, [])
                    if row["start"] == before.timestamp()
                ),
                None,
            )
            if value is not None:
                starts[meter] = value
    state = data.get("peak_hour")
    if state is None or state["hour"] != hour:
        return
    data["peak_history"] = history
    for meter, value in starts.items():
        state["starts"].setdefault(meter, value)


def _counters(hass: HomeAssistant, meters: list[str], now) -> dict[str, float]:
    """Return the trusted meters' counters in kWh (`trusted_counters`)."""
    return {
        meter: value
        for meter in trusted_counters(hass, meters, now, MAX_AGE)
        if (value := settings.reading(hass, meter, unit="kWh")) is not None
    }


def _hour_import(hass: HomeAssistant, meters: list[str], now) -> float | None:
    """Return the kWh imported this hour so far, None while it is not known.

    Per meter: its value at the hour's start is taken at its first reading in the
    hour, if its last hour's reading is recent (else a gap's import would be lost);
    otherwise, and after a restart, from the statistics (`_async_hour_start`, tried
    again every `HOUR_START_RETRY` while a meter has no start). The highest import
    of the meters with a start and a trusted counter (`_counters`) counts: a lagging
    or silent meter under-counts, and live that is the optimistic side. A meter
    below its start (reset) or above the main fuse's power over the time so far (a
    meter that stood still and resumed: 2026-12-18 the HAN counter jumped 69 kWh)
    is left out.
    """
    data = hass.data[DOMAIN]
    if not meters:
        return None
    counters = _counters(hass, meters, now)
    hour = hour_start(now)
    state: dict[str, Any] | None = data.get("peak_hour")
    if state is None or state["hour"] != hour:
        seen = state["seen"] if state is not None else {}
        continued = state is not None and state["hour"] == hour - dt.timedelta(hours=1)
        state = {
            "hour": hour,
            "starts": {
                meter: value
                for meter, value in counters.items()
                if continued and now - seen.get(meter, hour) <= MAX_AGE
            },
            "tried": now,
            "seen": {},
        }
        data["peak_hour"] = state
        hass.async_create_task(
            _async_hour_start(
                hass, meters, hour, counters=len(state["starts"]) < len(meters)
            )
        )
    elif (
        len(state["starts"]) < len(meters) and now - state["tried"] >= HOUR_START_RETRY
    ):
        state["tried"] = now
        hass.async_create_task(_async_hour_start(hass, meters, hour, counters=True))
    for meter in counters:
        state["seen"][meter] = now
    fuse_kw = fuse_power(settings.number(data["config"], "main_fuse"))
    elapsed_h = (now - hour).total_seconds() / 3600
    deltas = [
        delta
        for meter, value in counters.items()
        if meter in state["starts"]
        and (delta := value - state["starts"][meter]) >= 0
        # A fuse carries 1.5 times its rating for a while; 0.05 kWh for the
        # counters' resolution and the first seconds of the hour
        and (not fuse_kw or delta <= 1.5 * fuse_kw * elapsed_h + 0.05)
    ]
    return max(deltas, default=None)


def _peak(hass: HomeAssistant, now: dt.datetime) -> dict | None:
    """Return the peak guard's limit and why, None without an import power charge.

    None while the peak is not known; while the hour's import is not
    (`_hour_import`), the budget's own rate.
    The plan's peaks only while the plan covers now.
    """
    data = hass.data[DOMAIN]
    tariff = get_tariff(hass)
    if not any(not charge.export for charge in tariff.power_charges):
        return None
    meters = _meters(data["config"])
    imported = _hour_import(hass, meters, now)
    if imported is None and not meters:
        return None
    plan = data.get("plan")
    peaks = plan.peaks if plan is not None and plan.index_at(now) is not None else ()
    budget = fuse.peak_budget(
        tariff, dt_utils.as_local(now), peaks, data.get("peak_history")
    )
    if budget is None:
        return None
    if imported is None:
        # The hour so far unknown (a silent counter, or its start not fetched yet):
        # the budget's own rate, which keeps the hour within it whatever came before
        # only if that was within it too; 2026-12-16 the HAN reader went silent and
        # with no limit the hour reached 3.4 kW against 1.77
        return {"peak_limit_kw": round(budget, 2), "peak_budget_kw": round(budget, 2)}
    return {
        "peak_limit_kw": round(fuse.peak_limit(budget, imported, now), 2),
        "peak_budget_kw": round(budget, 2),
        "hour_import_kwh": round(imported, 2),
    }


def _reading(
    hass: HomeAssistant, guard: settings.FuseSettings, now
) -> fuse.Reading | None:
    """Return the live reading, None if a phase is missing or the meter is silent."""
    imports = guard.phase_import_sensors
    exports = guard.phase_export_sensors
    if not _fresh(hass, [*imports, *exports], now):
        return None
    phase_kw = []
    for index, entity_id in enumerate(imports):
        # The meter as a whole is fresh (_fresh): an unchanged phase is not old
        kw = settings.reading(hass, entity_id, unit="kW")
        if kw is None:
            return None
        if index < len(exports):
            kw -= settings.reading(hass, exports[index], unit="kW") or 0.0
        phase_kw.append(kw)
    delivered = settings.reading(
        hass, guard.inverter_ac_power_sensor, unit="kW", max_age=MAX_AGE, now=now
    )
    currents = [
        settings.reading(hass, entity_id, max_age=MAX_AGE, now=now) or 0.0
        for entity_id in guard.ev_phase_current_sensors
    ]
    circuit_kw: tuple[float, ...] | None = ()
    if guard.ev_circuit_fuse_a > 0 and guard.ev_circuit_load_sensors:
        loads = [
            settings.reading(hass, entity_id, unit="kW", max_age=MAX_AGE, now=now)
            for entity_id in guard.ev_circuit_load_sensors
        ]
        # A missing or silent phase: the car is held at its lowest (fuse.limits)
        circuit_kw = (
            None if None in loads else tuple(kw for kw in loads if kw is not None)
        )
    return fuse.Reading(
        tuple(phase_kw),
        -(delivered or 0.0),
        max(currents, default=0.0),
        settings.reading(hass, guard.ev_charger_current_number),
        circuit_kw,
    )


def _car_wanted(hass: HomeAssistant, now: dt.datetime) -> bool:
    """Return whether the car may charge now, so room is kept for it.

    The published car action, so the guard and `sensor.energy_planner_ev_action`
    agree. For a car plugged in since it was published (no state), or without
    published actions, the car action's own rule now from the live charger state.
    A car that has finished draws nothing.
    """
    status = car_status(hass)
    if (
        status is None
        or not ev.is_plugged(status)
        # Zaptec's connected_finished, or the car's own Complete (Tesla BLE)
        or status.lower().endswith(("finished", "complete"))
    ):
        return False
    actions = actions_now(hass)
    car = actions.car if actions is not None else None
    if car is None or car["state"] is None:
        car = ev.ev_action(hass.data[DOMAIN].get("plan"), now, plugged=True)
    return car["state"] == "charge"


def _fuse_part(
    hass: HomeAssistant, config: settings.FuseSettings, now: dt.datetime
) -> tuple[dict, float] | None:
    """Return the fuse's limits and the inverter meter's offset, None: no reading."""
    reading = _reading(hass, config, now)
    if reading is None:
        return None
    limits = fuse.limits(
        reading,
        config.main_fuse_a,
        config.margin_a,
        # An 11 kW charger is 16 A
        round(config.charger_max_kw * 1000 / (len(reading.phase_kw) * fuse.VOLTAGE)),
        ev_wanted=_car_wanted(hass, now),
        circuit_a=config.ev_circuit_fuse_a,
    )
    limits["grid_kw"] = round(sum(reading.phase_kw), 2)
    offset = 0.0
    meter_kw = settings.reading(
        hass, config.inverter_grid_power_sensor, unit="kW", max_age=MAX_AGE, now=now
    )
    if meter_kw is not None:
        # The inverter limits its own meter's reading: shift by what it misses
        offset = sum(reading.phase_kw) - meter_kw
        limits["inverter_meter_offset_kw"] = round(offset, 2)
    return limits, offset


def _peak_risk(hass: HomeAssistant, guard: dict, now: dt.datetime) -> str | None:
    """Return why the hour's peak is at risk, None if it is not (or not known).

    - `over`: the grid (`grid_kw`) has imported `PEAK_OVER_KWH` above the peak limit
      this hour, net of what it stayed below it since (floored at 0): the battery
      does not hold it (empty, or the load beyond its power). Summed, so a grid
      swinging persistently above the limit still counts (a 2-minute run over it
      restarted at each reading below, Dec 2026 audit); netted, so the one reading
      over at each load step, with the battery holding the grid just under the
      limit, does not add up over the hour.
    - `battery`: for `PEAK_BATTERY_PERSIST`, the house (`house_a`) less the PV above
      the limit until the hour ends needs more than the battery has above its
      shutdown SOC.
    """
    data = hass.data[DOMAIN]
    limit = guard.get("peak_limit_kw")
    hour = hour_start(now)
    excess: dict[str, Any] | None = data.get("peak_excess")
    if excess is None or excess["hour"] != hour:
        excess = {"hour": hour, "kwh": 0.0, "at": now}
    grid = guard.get("grid_kw")
    if grid is not None and limit is not None:
        step_h = min(now - excess["at"], MAX_AGE).total_seconds() / 3600
        excess["kwh"] = max(excess["kwh"] + (grid - limit) * step_h, 0.0)
    excess["at"] = now
    data["peak_excess"] = excess
    short = limit is not None and _battery_short(hass, guard, limit, now)
    since = (data.get("peak_battery_short") or now) if short else None
    data["peak_battery_short"] = since
    if limit is None:
        return None
    if excess["kwh"] >= PEAK_OVER_KWH:
        return "over"
    if since is not None and now - since >= PEAK_BATTERY_PERSIST:
        return "battery"
    return None


def _battery_short(hass: HomeAssistant, guard: dict, limit: float, now) -> bool:
    """Return whether the battery can not cover the house above `limit` this hour.

    The house (`house_a`) less the PV above the limit until the hour ends, plus the
    plan's car above the room it leaves while the car gets the plan's power, per
    quarter left in the hour (`_plan_car_hour`: the battery covers it; left out, an
    11 kW car at a 6 kW limit emptied the battery unwarned; the current quarter's car
    over the whole hour warned of a car planned for one quarter only), against the
    battery's energy above its shutdown SOC; False while either is not known.
    """
    data = hass.data[DOMAIN]
    config = data["config"]
    battery = settings.battery(config)
    soc = settings.reading(hass, battery.soc_sensor, max_age=MAX_AGE, now=now)
    if "house_a" not in guard or soc is None:
        return False
    pv_kw = settings.reading(
        hass,
        settings.get(config, "forecast_pv_sensor"),
        unit="kW",
        max_age=MAX_AGE,
        now=now,
    )
    house_kw = sum(guard["house_a"]) * fuse.VOLTAGE / 1000
    left_h = (hour_start(now) + dt.timedelta(hours=1) - now).total_seconds() / 3600
    room_kw = limit + (pv_kw or 0.0) - house_kw
    car = _plan_car_hour(data, now) if guard.get("ev_current_a") else []
    car_kwh = sum(max(kw - max(room_kw, 0.0), 0.0) * h for kw, h in car)
    need_kwh = max(-room_kw, 0.0) * left_h + car_kwh
    available_kwh = max(soc - battery.shutdown_soc, 0.0) / 100 * battery.capacity_kwh
    return need_kwh > available_kwh


def _plan_car_kw(data: dict, now: dt.datetime) -> float:
    """Return the fresh plan's car power now, the floor of the car's peak room.

    0 without a fresh plan for the car, and for the rest of the hour once the peak
    has been at risk (`peak_heat_pump_off`, set until the hour ends): the battery the
    plan counted on does not hold. Dropped only while `peak_at_risk` lasted, the
    floor came back minutes after the netted `over` cleared, and the car was raised
    to the plan's power and over the limit again, up to 4 times an hour.
    """
    car = _plan_car_hour(data, now)
    return car[0][0] if car else 0.0


def _plan_car_hour(data: dict, now: dt.datetime) -> list[tuple[float, float]]:
    """Return the fresh plan's car power (kW) and its hours left, per quarter.

    From `now` to the hour's end, the first quarter from `now` on; empty when
    `_plan_car_kw` gives 0.
    """
    off = data.get("peak_heat_pump_off")
    plan = data.get("plan")
    if (
        (off is not None and now < off)
        or plan is None
        or plan.ev is None
        or plan.is_stale(now)
        or (index := plan.index_at(now)) is None
    ):
        return []
    end = hour_start(now) + dt.timedelta(hours=1)
    car = []
    start = now
    while start < end and index < len(plan.ev.power_kw):
        stop = min(plan.timeline.quarter_end(index), end)
        car.append(
            (plan.ev.power_kw[index] or 0.0, (stop - start).total_seconds() / 3600)
        )
        start, index = stop, index + 1
    return car


def _heat_pump_off(data: dict, guard: dict, now: dt.datetime) -> None:
    """Turn the heat pump off for the rest of the hour while the peak is at risk.

    At risk: `peak_at_risk` (`_peak_risk`). Kept in `peak_heat_pump_off` (read by
    the heat pump action) and published as `heat_pump_off_until`.
    """
    off = data.get("peak_heat_pump_off")
    if off is not None and now >= off:
        off = None
    if guard.get("peak_at_risk"):
        off = hour_start(now) + dt.timedelta(hours=1)
    data["peak_heat_pump_off"] = off
    if off is not None:
        guard["heat_pump_off_until"] = off.astimezone(now.tzinfo).isoformat()


def _car_within_peak(hass: HomeAssistant, guard: dict, now: dt.datetime) -> None:
    """Lower the car's current to what the peak limit leaves after the house.

    The fuse part raises the car to the fuse's room; the peak limit only capped the
    battery, which then fed the car until empty (a car the plan did not see charges
    at full power: about 10 kW from the grid after, Dec 2026 audit). The room is the
    peak limit plus the PV (`forecast_pv_sensor`) less the house (`house_a`, without
    the car and the inverter); the battery is not counted on for a car the plan does
    not have, but while a fresh plan covers now the room is at least the plan's car
    power this quarter (the plan has the battery cover it: capped, the battery idled
    and the car got about half its energy), unless the peak has been at risk this
    hour (`_plan_car_kw`: more house or less battery than planned, so the plan's car
    would take the grid above the limit). Below the charger's lowest current the
    car pauses (0). The charger reports its current about once a minute and the
    meter every 10-20 s, so a car that just started looks like house load: its
    setting not reported yet (`ev_unreported_a`) is taken as the car's, or it would
    pause at once and wait 15 minutes to resume; not while the guard's last current
    was 0 (paused, the car draws nothing and the house's load was taken as the car's,
    so every 15 minutes the car was raised and drew 11 kW until paused again).
    """
    current = guard.get("ev_current_a")
    if current is None or "house_a" not in guard or "peak_limit_kw" not in guard:
        return
    data = hass.data[DOMAIN]
    config = data["config"]
    pv_kw = settings.reading(
        hass,
        settings.get(config, "forecast_pv_sensor"),
        unit="kW",
        max_age=MAX_AGE,
        now=now,
    )
    phases = len(guard["house_a"])
    paused = (data.get("fuse_guard") or {}).get("ev_current_a") == 0
    unreported_a = 0.0 if paused else guard.get("ev_unreported_a", 0.0)
    house_w = (sum(guard["house_a"]) - phases * unreported_a) * fuse.VOLTAGE
    room_w = (guard["peak_limit_kw"] + (pv_kw or 0.0)) * 1000 - house_w
    room_w = max(room_w, _plan_car_kw(data, now) * 1000)
    room_a = math.floor(room_w / (phases * fuse.VOLTAGE) + 1e-9)
    if room_a < current:
        guard["ev_current_a"] = room_a if room_a >= fuse.EV_MIN_A else 0


def update_guard(hass: HomeAssistant) -> None:
    """Recalculate the guard from the live readings (kept while a reading is missing).

    The fuse part needs a fuse and its phase sensors, the peak part an import power
    charge (`_peak`); `grid_limit_kw` is the lower of the two. Each part runs on its
    own: a missing fuse reading keeps the fuse's last values for `MAX_AGE` (and the
    whole last guard without a peak part), after that the guard is peak-only, and a
    failing part leaves the other working. The
    grid limit and the charger's current are smoothed (`fuse.smooth`), so the
    inverter and the charger's cloud API only get real changes; at a new hour the
    grid limit starts afresh, so a tight hour's limit does not carry over.
    """
    data = hass.data[DOMAIN]
    config = settings.fuse(data["config"])
    now = dt_utils.now()
    part = None
    if config is not None:
        try:
            part = _fuse_part(hass, config, now)
        except Exception:
            _LOGGER.exception("Fuse guard failed")
        if part is not None:
            data["fuse_guard_fuse"] = (part, now)
    try:
        peak = _peak(hass, now)
    except Exception:
        _LOGGER.exception("Peak guard failed")
        peak = None
    reused = False
    if config is not None and part is None:
        if peak is None:
            return
        saved = data.get("fuse_guard_fuse")
        part = saved[0] if saved and now - saved[1] <= MAX_AGE else None
        reused = part is not None
    guard, offset = (dict(part[0]), part[1]) if part is not None else ({}, 0.0)
    if config is not None and (part is None or reused):
        # No fuse reading (the HAN meter gone): the inverter's own meter, shifted by
        # the last offset to it, for the grid (the heat pump's shedding) and, once
        # the fuse's last values are dropped, for its limit. A reused part's grid is
        # dropped: frozen above the limit, `_peak_risk` would add it up to a false
        # `over`. shortcut: a snapshot of a noisy offset (-1.1 to +0.8 kW at the
        # owner's), only applied when the inverter's meter reads lower, so the
        # limit errs low; upgrade to a mean offset if it sheds too eagerly.
        saved = data.get("fuse_guard_fuse")
        shift = max(saved[0][1], 0.0) if saved else 0.0
        if part is None:
            offset = shift
            guard["inverter_meter_offset_kw"] = round(shift, 2)
        guard.pop("grid_kw", None)
        meter_kw = settings.reading(
            hass, config.inverter_grid_power_sensor, unit="kW", max_age=MAX_AGE, now=now
        )
        if meter_kw is not None:
            guard["grid_kw"] = round(meter_kw + shift, 2)
    if peak is not None:
        guard.update(peak)
        guard["grid_limit_kw"] = min(
            guard.get("grid_limit_kw", peak["peak_limit_kw"]), peak["peak_limit_kw"]
        )
    if (risk := _peak_risk(hass, guard, now)) is not None:
        guard["peak_at_risk"] = risk
    _heat_pump_off(data, guard, now)
    _car_within_peak(hass, guard, now)
    if not guard:
        data["fuse_guard"] = None
        return
    guard["grid_limit_kw"] = max(guard["grid_limit_kw"] - offset, 0.0)
    smoothing = data.setdefault("fuse_guard_smoothing", {})
    if smoothing.get("hour") != hour_start(now):
        smoothing["hour"] = hour_start(now)
        smoothing.pop("grid", None)
    smoothing["grid"] = fuse.smooth(
        smoothing.get("grid"),
        guard["grid_limit_kw"],
        now,
        fuse.GRID_STEP_KW,
        fuse.GRID_RAISE_INTERVAL,
        fuse.GRID_MARGIN_KW,
    )
    guard["grid_limit_kw"] = round(smoothing["grid"][0], 1)
    # No "ev_current_a" before the fuse's first reading
    if (
        config is not None
        and config.ev_charger_current_number
        and "ev_current_a" in guard
    ):
        smoothing["ev"] = fuse.smooth(
            smoothing.get("ev"),
            guard["ev_current_a"],
            now,
            fuse.EV_STEP_A,
            fuse.EV_RAISE_INTERVAL,
        )
        guard["ev_current_a"] = int(smoothing["ev"][0])
    elif config is not None and config.ev_charger_current_number:
        # Peak-only while the fuse has no fresh reading: keep the car's last current
        # (a pause stays 0); None would let the car automation resume unchecked
        guard["ev_current_a"] = (data.get("fuse_guard") or {}).get("ev_current_a")
    else:
        guard["ev_current_a"] = None
    guard["updated"] = now.isoformat()
    data["fuse_guard"] = guard
