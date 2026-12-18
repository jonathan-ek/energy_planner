"""Battery plan: gathers its inputs from HA and runs `planning.build_plan`.

The plan (a `plan.Plan`) is published in `hass.data[DOMAIN]["plan"]` (shown by
`sensor.energy_planner_battery_plan`). It controls nothing by itself:
`sensor.energy_planner_battery_action` follows it while
`switch.energy_planner_enabled` is on, and manual slots override it (see
actions.py); an inverter script follows that sensor.
"""

import asyncio
import dataclasses
import datetime as dt
import functools
import logging

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_utils

from ..const import DOMAIN, NUMBER_ENTITIES, PLAN_SENSORS
from . import ev, manual, planning, settings
from .actions import Actions, Situation, resolve
from .battery_optimizer import Limit
from .forecast import Forecast
from .prices import async_update_prices, spot_at
from .timeline import hour_start, quarter_start
from .tariff import fuse_power
from .utils import get_tariff

_LOGGER = logging.getLogger(__name__)

# SOC % that counts as a full charge (planning.full_charge): the BMS may stop at 99
FULL_SOC = 99


# A meter counter not reported for this long is taken to stand still
METER_MAX_AGE = dt.timedelta(minutes=5)


# kW of net import on the phases below which a counter may stand still: above it a
# kWh counter with 3 decimals moves within seconds
STILL_IMPORT_KW = 0.1


def trusted_counters(
    hass: HomeAssistant, meters: list[str], now: dt.datetime, max_age: dt.timedelta
) -> list[str]:
    """Return the meter counters whose live value can be trusted now.

    A counter last reported within `max_age`, or any counter while the phase
    sensors (`grid_phase_import_sensors` / `_export_sensors`, the same meter's
    telegrams, e.g. the HAN port's) are and show no net import (below
    `STILL_IMPORT_KW`): MQTT does not write an unchanged value, so a counter that
    stands still because nothing is imported looks old while its meter is alive,
    but one that stands still while the phases import is broken (it would read
    the hour as empty). shortcut: assumes the phases and the counters come from
    one meter; a second counter that freezes alone while nothing is imported is
    still trusted, which only under-counts it, and the highest counts live.
    """
    config = hass.data[DOMAIN]["config"]
    imports = settings.get(config, "grid_phase_import_sensors") or []
    exports = settings.get(config, "grid_phase_export_sensors") or []
    idle = any(
        (state := hass.states.get(entity_id)) is not None
        and now - state.last_reported <= max_age
        for entity_id in (*imports, *exports)
    )
    if idle:
        readings = [
            settings.reading(hass, entity_id, unit="kW") for entity_id in imports
        ]
        net_kw = sum(kw or 0.0 for kw in readings) - sum(
            settings.reading(hass, entity_id, unit="kW") or 0.0 for entity_id in exports
        )
        idle = None not in readings and net_kw < STILL_IMPORT_KW
    return [
        meter
        for meter in meters
        if settings.reading(hass, meter) is not None
        and (
            idle or settings.reading(hass, meter, max_age=max_age, now=now) is not None
        )
    ]


async def _hourly_import(
    hass: HomeAssistant, statistic_ids, start, end, max_kw: float = 0.0
):
    """Grid import (or export) per hour start (UTC) in kWh (= the hourly mean kW).

    `statistic_ids`: one energy sensor or a list, none: no history. With several, an
    hour is the lowest of them and only counts when all have it: a meter that misses
    an hour and books it in the next (Tibber's counter does) would otherwise set a
    false peak, which makes the plan import up to it for the rest of the month. A
    false peak then needs every source wrong in the same hour; a missing or low hour
    only shaves more.
    An hour also only counts when its source has the hour before: after a gap (HA or
    the meter down) the first hour holds the whole gap's energy, also with one source.
    UTC keys: local ones would make the two hours when DST ends one.
    An hour above `max_kw` (the main fuse's power, 0: none) is left out: a meter
    that stood still and resumed books the whole stop in one hour (the owner's HAN
    reader, 2026-12-18: 69 kWh), which would be the month's peak.
    The hour `end` is in has no hourly row yet: it holds the energy so far, from the
    5-minute statistics up to `end`'s quarter (the plan's first), so a plan made
    mid-hour counts what the hour already took. There the highest meter counts (an
    under-count would leave the rest of the hour too much), of the meters whose
    live counter is trusted (`trusted_counters`: one that stood still reads 0 so
    far, 2026-12-16: 3.4 kW day peak against 1.77), that have the row before the
    hour (a gap) and stay within the fuse's power over the time so far (a stop's
    energy); left out without any, so each quarter only gets its share of the level.
    """
    if not statistic_ids:
        return {}
    ids = [statistic_ids] if isinstance(statistic_ids, str) else list(statistic_ids)
    hour = dt.timedelta(hours=1)
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        start - hour,  # the first hour's previous one
        end,
        set(ids),
        "hour",
        {"energy": "kWh"},
        {"change"},
    )
    sources = [
        {
            dt.datetime.fromtimestamp(row["start"], dt.UTC): change
            for row in stats.get(statistic_id, [])
            if (change := row.get("change")) is not None
        }
        for statistic_id in ids
    ]
    hours = (
        set.intersection(*({h for h in s if h - hour in s} for s in sources))
        if sources
        else set()
    )
    hourly = {h: min(source[h] for source in sources) for h in hours if h >= start}
    current, until = hour_start(end), quarter_start(end)
    live = (
        trusted_counters(hass, ids, end, METER_MAX_AGE)
        if until > current >= start
        else []
    )
    if live:
        step = dt.timedelta(minutes=5)
        short = await get_instance(hass).async_add_executor_job(
            statistics_during_period,
            hass,
            current - step,  # the first row's previous one, as above
            until,
            set(live),
            "5minute",
            {"energy": "kWh"},
            {"change"},
        )
        # Only the row before the hour must be there (else the first row may hold a
        # gap's energy from before it); later ones may lag (compiled after each
        # 5 minutes) or follow a gap within the hour, whose energy is the hour's
        first = (current - step).timestamp()
        elapsed_h = (until - current).total_seconds() / 3600
        sums = []
        for statistic_id in live:
            rows = short.get(statistic_id, [])
            if any(row["start"] == first for row in rows):
                kwh = sum(
                    change
                    for row in rows
                    if row["start"] > first
                    and (change := row.get("change")) is not None
                )
                # Beyond what the fuse carries: a stop's energy (fuse_guard does the
                # same live)
                if not max_kw or kwh <= 1.5 * max_kw * elapsed_h + 0.05:
                    sums.append(kwh)
        if sums:
            hourly[current] = max(sums)
    return {h: kwh for h, kwh in hourly.items() if not max_kw or kwh <= max_kw}


def car_status(hass: HomeAssistant) -> str | None:
    """Return the charger's state, None without a charger status sensor or state.

    The car's own state (`ev_car_status_sensor`) instead while only the car says it
    is plugged in: it may see a plug-in minutes before the charger's cloud does.
    """
    car = settings.car(hass.data[DOMAIN]["config"])
    if car is None:
        return None
    charger = _state(hass, car.status_sensor)
    if not ev.is_plugged(charger) and car.car_status_sensor:
        own = _state(hass, car.car_status_sensor)
        if ev.is_plugged(own):
            return own
    return charger


def _state(hass: HomeAssistant, entity_id: str) -> str | None:
    state = hass.states.get(entity_id)
    return state.state if state is not None else None


def _session_kwh(hass: HomeAssistant, car: settings.CarSettings) -> float | None:
    """Return the session's energy, 0 while only the car says it is plugged in.

    Until the charger has seen the plug-in its session sensor may still hold the
    last session's total, which would be taken off the new need.
    """
    if not ev.is_plugged(_state(hass, car.status_sensor)):
        return 0.0
    return settings.reading(hass, car.session_energy_sensor)


def ev_plugged(hass: HomeAssistant) -> bool:
    """Return whether the car is plugged in (False without a charger status)."""
    return ev.is_plugged(car_status(hass))


def _car(hass: HomeAssistant) -> planning.CarReadings | None:
    """Return the plugged-in car's settings and readings, None if not planned."""
    config = hass.data[DOMAIN]["config"]
    car = settings.car(config)
    if car is None or not ev_plugged(hass):
        return None
    return planning.CarReadings(
        settings=car,
        soc=settings.reading(hass, car.soc_sensor),
        charge_limit=settings.reading(hass, car.charge_limit_sensor),
        delivered_kwh=_session_kwh(hass, car),
        entered_soc=settings.get(config, "ev_soc"),
        entered_at_kwh=settings.get(config, "ev_soc_session_kwh"),
    )


async def _record_full_charge(hass: HomeAssistant, soc: float) -> None:
    """Store now as the last full charge when the SOC is full.

    Also on the first plan without one, so the interval counts from there. Only
    with full charges on, and at most once an hour: a battery kept full would
    otherwise write the store every quarter.
    """
    config = hass.data[DOMAIN]["config"]
    last = config.get("battery_full_at")
    now = dt_utils.utcnow()
    if last is None or (
        soc >= FULL_SOC
        and settings.number(config, "battery_full_charge_days") > 0
        and now - last >= dt.timedelta(hours=1)
    ):
        config["battery_full_at"] = now
        await hass.data[DOMAIN]["save"]()


async def _store_ev_settings(hass: HomeAssistant, values: dict) -> None:
    """Store car settings and show them on their entities."""
    hass.data[DOMAIN]["config"].update(values)
    await hass.data[DOMAIN]["save"]()
    for entity in hass.data[DOMAIN].get(NUMBER_ENTITIES, []):
        if entity.id in values:
            entity.update()


async def async_set_ev_soc(
    hass: HomeAssistant, soc: float, charge_limit: float | None = None
) -> None:
    """Enter the car's SOC (%) for this session, and optionally its charge limit.

    Stored with the session's energy now, so what is delivered after it is taken
    off the need (planning.vehicle); entered before plugging in, the session starts
    at 0. The plan follows from the entities' state changes, and is requested here
    when the same SOC is entered again. Raises ValueError outside 0-100 %.
    """
    for value in (soc, charge_limit):
        if value is not None and not 0 <= value <= 100:
            raise ValueError(f"{value} is not a SOC (0-100 %)")
    config = hass.data[DOMAIN]["config"]
    car = settings.car(config)
    plugged = car is not None and ev_plugged(hass)
    session = _session_kwh(hass, car) if plugged else None
    unchanged = settings.get(config, "ev_soc") == soc
    values = {"ev_soc": float(soc), "ev_soc_session_kwh": session or 0.0}
    if charge_limit is not None:
        values["ev_charge_limit"] = float(charge_limit)
    await _store_ev_settings(hass, values)
    if unchanged:
        await async_request_plan(hass, f"car SOC {soc} % entered")


async def async_car_unplugged(hass: HomeAssistant) -> None:
    """Clear the SOC entered for the session that ended."""
    if settings.get(hass.data[DOMAIN]["config"], "ev_soc") is not None:
        await _store_ev_settings(hass, {"ev_soc": None, "ev_soc_session_kwh": None})


def _heat_pump(hass: HomeAssistant) -> planning.HeatPumpReadings:
    """Return the heat pump's settings and the live temperatures."""
    config = settings.heat_pump(hass.data[DOMAIN]["config"])
    return planning.HeatPumpReadings(
        settings=config,
        outdoor=settings.reading(hass, config.outdoor_sensor),
        indoor=settings.reading(hass, config.indoor_sensor),
    )


def manual_slot_attributes(hass: HomeAssistant) -> list[dict]:
    """Return the manual slots as the plan sensor publishes them.

    Local times like the plan's, and the target SOC they run to (None: no target).
    """
    limits = planning.soc_limits(settings.battery(hass.data[DOMAIN]["config"]))
    return [
        {
            "start": dt_utils.as_local(slot.start).isoformat(),
            "end": dt_utils.as_local(slot.end).isoformat(),
            "state": slot.state,
            "soc": manual.target(slot, limits),
        }
        for slot in hass.data[DOMAIN].get("manual_slots", [])
    ]


async def _prune_manual_slots(hass: HomeAssistant, now: dt.datetime) -> None:
    """Drop the manual slots that have ended, and store the rest."""
    slots = hass.data[DOMAIN].get("manual_slots", [])
    kept = manual.current(slots, now)
    if len(kept) != len(slots):
        hass.data[DOMAIN]["manual_slots"] = kept
        await hass.data[DOMAIN]["save"]()


def situation(hass: HomeAssistant, now: dt.datetime) -> Situation:
    """Return the situation at `now` from the stored plan, settings and readings."""
    data = hass.data[DOMAIN]
    config = data["config"]
    battery = settings.battery(config)
    heat_pump = settings.heat_pump(config)
    forecast: Forecast | None = data.get("forecast")
    return Situation(
        now=now,
        plan=data.get("plan"),
        manual_slots=data.get("manual_slots", []),
        enabled=settings.get(config, "enabled"),
        battery=battery,
        heat_pump=heat_pump,
        tariff=get_tariff(hass),
        spot=spot_at(hass, now),
        heat_pump_loss=forecast.heat_pump_loss if forecast is not None else None,
        soc=settings.reading(hass, battery.soc_sensor),
        voltage=settings.reading(hass, battery.voltage_sensor),
        car_status=car_status(hass),
        outdoor=settings.reading(hass, heat_pump.outdoor_sensor),
        indoor=settings.reading(hass, heat_pump.indoor_sensor),
        heat_pump_off_until=data.get("peak_heat_pump_off"),
    )


def actions_now(hass: HomeAssistant) -> Actions | None:
    """Return the actions last resolved, None before the first or after a failure."""
    return hass.data[DOMAIN].get("actions")


def resolve_actions(hass: HomeAssistant, now: dt.datetime | None = None) -> None:
    """Resolve the actions at `now` (default: now) into `hass.data[DOMAIN]["actions"]`.

    An action that fails is None until it works again, its sensor unavailable, so
    its device does what it does without the planner rather than follow an old
    action; the situation failing makes them all None. Each failing part is logged
    once while it keeps failing (`actions_failing`).
    """
    data = hass.data[DOMAIN]
    moment = dt_utils.as_local(now) if now is not None else dt_utils.now()
    try:
        actions = resolve(situation(hass, moment))
        errors = dict(actions.errors)
    except Exception as err:
        actions, errors = None, {"situation": err}
    failing: set[str] = data.setdefault("actions_failing", set())
    for name, err in errors.items():
        if name not in failing:
            _LOGGER.error("Failed to resolve %s", name, exc_info=err)
    failing.clear()
    failing.update(errors)
    data["actions"] = actions


def write_plan_sensors(hass: HomeAssistant, now: dt.datetime | None = None) -> None:
    """Resolve the actions at `now` once, and write the plan and action sensors.

    Never raises: a sensor that fails to write is logged and the others are written.
    """
    resolve_actions(hass, now)
    for sensor in hass.data[DOMAIN].get(PLAN_SENSORS, []):
        # Not a disabled sensor (never added)
        if sensor.hass is None:
            continue
        try:
            sensor.async_write_ha_state()
        except Exception:
            _LOGGER.exception("Failed to write %s", sensor.entity_id)


async def async_request_plan(hass: HomeAssistant, reason: str) -> None:
    """Recalculate the plan now, or once more after a running calculation."""
    data = hass.data[DOMAIN]
    lock = data.setdefault("plan_lock", asyncio.Lock())
    if lock.locked():
        # The running calculation runs it next
        data["plan_pending"] = reason
        return
    async with lock:
        while reason:
            data["plan_pending"] = None
            _LOGGER.debug("Updating the battery plan: %s", reason)
            try:
                await async_update_plan(hass)
            except Exception:
                _LOGGER.exception("Failed to update the battery plan")
            reason = data.get("plan_pending")


async def async_update_plan(hass: HomeAssistant) -> None:
    """Optimize the battery from the current quarter to the last known price."""
    # Also when the plan can not be made
    await _prune_manual_slots(hass, dt_utils.now())
    data = hass.data[DOMAIN]
    config = data["config"]
    forecast: Forecast | None = data.get("forecast")
    battery = settings.battery(config)
    soc = settings.reading(hass, battery.soc_sensor)
    voltage = settings.reading(hass, battery.voltage_sensor)
    plannable = forecast is not None and soc is not None and bool(voltage)
    # The published prices also without a plan: the heat pump sensors read them
    spot = await async_update_prices(hass, dt_utils.now(), estimate=plannable)
    if forecast is None or soc is None or not voltage:
        _LOGGER.info("No forecast or battery state, skipping the battery plan")
        return
    await _record_full_charge(hass, soc)
    battery = settings.battery(config)
    # After the prices, whose first estimate of the day can take a while
    now = dt_utils.now()
    month_start = dt_utils.start_of_local_day(now.date().replace(day=1))
    inputs = planning.PlanInputs(
        now=now,
        forecast=forecast,
        published=spot.published,
        estimated=spot.estimated,
        battery=battery,
        soc=soc,
        voltage=voltage,
        tariff=get_tariff(hass),
        limit=Limit(
            settings.number(config, "grid_import_limit"),
            int(settings.number(config, "grid_import_limit_start")),
            int(settings.number(config, "grid_import_limit_end")),
            fuse_power(settings.number(config, "main_fuse")),
        ),
        import_history=await _hourly_import(
            hass,
            settings.get(config, "grid_import_sensor"),
            month_start,
            now,
            fuse_power(settings.number(config, "main_fuse")),
        ),
        manual_slots=tuple(data.get("manual_slots", [])),
        last_plan=data.get("plan"),
        car=_car(hass),
        heat_pump=_heat_pump(hass),
        export_history=await _hourly_import(
            hass,
            settings.get(config, "grid_export_sensor"),
            month_start,
            now,
            fuse_power(settings.number(config, "main_fuse")),
        ),
        peak_days=settings.number(config, "power_charge_days"),
    )
    plan = await hass.async_add_executor_job(
        functools.partial(planning.build_plan, inputs)
    )
    if plan is None:
        _LOGGER.info(
            "No prices for the forecast or no room in the battery, "
            "skipping the battery plan"
        )
        return
    plan = dataclasses.replace(plan, finished=dt_utils.now())
    data["plan"] = plan
    _LOGGER.info(
        "Battery plan until %s: %s now, energy %.2f SEK, wear %.2f SEK, "
        "power charge +%.2f SEK, heat pump on %d of %d quarters, %d estimated prices",
        plan.timeline.local(len(plan.timeline) - 1).isoformat(),
        plan.modes[0],
        plan.energy_cost,
        plan.wear_cost,
        plan.power_cost,
        sum(plan.heat_pump),
        len(plan.heat_pump),
        sum(plan.estimated),
    )
    write_plan_sensors(hass)
