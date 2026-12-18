"""Main fuse guard: keep the busiest phase below the main fuse, from live readings.

Pure functions, no Home Assistant imports. The battery plan keeps each quarter's
mean import below the fuse (`battery_optimizer.Limit.fuse_kw`), but as if the load
were spread evenly over the phases, and the house's load is not: at the owner's
parents (Oct 2026, 35 A) the battery charged from the grid at 20 kW with the phases
at 25, 27 and 35 A. Only two loads can be controlled, the car charger (its current
per phase) and the battery's grid charging (the inverter's peak shaving max usable
grid power, a limit on the total import); both are three-phase and balanced. So,
from the live import per phase (`limits`):

1. The house's own load per phase is the phase's import minus the inverter's draw
   (spread evenly) and minus the car's current.
2. The room per phase for the controllable loads is (fuse - margin) x voltage minus
   the house's load; the busiest phase sets it (`room_a`).
3. The car comes first while it should charge (`ev_wanted`): its current
   (`ev_current_a`) is raised to the room, up to the charger's highest, and lowered
   only when the battery can not take enough off (see `limits`); below `EV_MIN_A`
   it can not charge, 0.
   With a car circuit fuse (`circuit_a`, a smaller fuse the house and the car share
   while the battery is on the main fuse's side, Kidde's 16 A) the car's room is
   also the circuit's: its fuse minus the margin minus the circuit's load
   (`Reading.circuit_kw`) without the car, per phase. The battery can not take
   load off that fuse, so a circuit phase over it lowers the car by the excess.
4. The battery gets the rest: the inverter's grid limit (`grid_limit_kw`, total
   import) is the house's and the car's load plus the room left per phase (after
   the car's setting, or its draw if higher) times the phases. Above it the inverter's
   peak shaving covers the load from the battery, so the limit also shaves the
   house's peaks while the battery charges or holds.

The peak guard (`peak_budget`, `peak_limit`) holds the hour's import to the power
charge peak the plan allows: the plan's targets are only as good as its forecast,
and load it does not expect (the sauna on later than the calendar said) would set a
new peak. The hour's budget is the plan's planned peak for the charge whose period
contains now, less `PEAK_MARGIN_KW`; what is left of it over the rest of the hour is
the most the grid may give now. The inverter's grid limit is the lower of it and
the fuse's.

`smooth` steadies the values the devices get: a lower value is used at once (with
a margin, so the next small rise does not write again), a higher one only once it
is a step higher and the last change is `interval` old. The charger's current is
a cloud setting, rate limited (`EV_RAISE_INTERVAL`).
"""

from collections.abc import Iterable, Mapping
import dataclasses
import datetime as dt
import math
from typing import Any

from .battery_optimizer import PEAK_MARGIN_KW
from .tariff import Tariff, charged_peak
from .timeline import hour_start

VOLTAGE = 230.0
# The lowest current a charger charges at (IEC 61851)
EV_MIN_A = 6
GRID_STEP_KW = 0.5
GRID_MARGIN_KW = 0.2
GRID_RAISE_INTERVAL = dt.timedelta(minutes=1)
EV_STEP_A = 1.0
EV_RAISE_INTERVAL = dt.timedelta(minutes=15)


@dataclasses.dataclass(frozen=True)
class Reading:
    """Live readings: import per phase (kW, export negative), the controllable loads.

    `inverter_kw` is what the inverter draws from the house's wiring (charging the
    battery from the grid; negative while it delivers power), `ev_a` the car's
    current now (A per phase, the highest phase) and `ev_setting_a` the charger's
    current setting. `circuit_kw` is the load per phase behind the car circuit's
    fuse, the car included (empty: no circuit fuse, None: one is missing).
    """

    phase_kw: tuple[float, ...]
    inverter_kw: float = 0.0
    ev_a: float = 0.0
    ev_setting_a: float | None = None
    circuit_kw: tuple[float, ...] | None = ()


def limits(
    reading: Reading,
    fuse_a: float,
    margin_a: float,
    ev_max_a: float,
    *,
    ev_wanted: bool,
    circuit_a: float = 0.0,
) -> dict:
    """Return the room on the busiest phase and the limits for the car and battery.

    See the module docstring. `ev_current_a` is the charger's current to set (whole
    A, 0: it can not charge), `grid_limit_kw` the inverter's max usable grid power;
    `phase_a` and `house_a` are the currents per phase now, all and without the
    controllable loads, `over_a` how far the busiest phase is above the fuse minus
    the margin, `ev_unreported_a` what the car may draw that `house_a` counts as the
    house's (its setting while its current is below `EV_MIN_A`). With a car circuit
    fuse (`circuit_a` and `reading.circuit_kw`) `circuit_room_a` is the room left on
    its busiest phase for the car; a circuit phase over it lowers the car whether
    it should charge or not (nothing else relieves that fuse), and without its
    readings the car gets at most `EV_MIN_A`.

    The car's current is reported about once a minute and the meter more often, so
    just after the car starts its draw looks like the house's. Its setting is
    therefore only lowered while a phase is over and the battery can not take
    enough off (by the excess), and raised to its share of the room; while it
    should not charge, it is left alone.
    """
    phases = len(reading.phase_kw)
    allowed_w = (fuse_a - margin_a) * VOLTAGE
    inverter_w = reading.inverter_kw * 1000 / phases
    car_w = reading.ev_a * VOLTAGE
    house_w = [kw * 1000 - inverter_w - car_w for kw in reading.phase_kw]
    room_w = min(allowed_w - w for w in house_w)
    over_w = max(kw * 1000 for kw in reading.phase_kw) - allowed_w
    ev_room_w = room_w
    circuit_room_w = None
    circuit_over_w = 0.0
    if circuit_a > 0 and reading.circuit_kw:
        circuit_allowed_w = (circuit_a - margin_a) * VOLTAGE
        circuit_room_w = min(
            circuit_allowed_w - (kw * 1000 - car_w) for kw in reading.circuit_kw
        )
        circuit_over_w = max(kw * 1000 for kw in reading.circuit_kw) - circuit_allowed_w
        ev_room_w = min(room_w, circuit_room_w)
    setting = min(
        reading.ev_setting_a if reading.ev_setting_a is not None else ev_max_a,
        ev_max_a,
    )
    # A car not reported yet (below the lowest current) draws what looks like the
    # house's load: its setting is what it draws
    drawn_a = min(setting, reading.ev_a) if reading.ev_a >= EV_MIN_A else setting
    # Only a setting read can be drawn unseen (no charger: none)
    unreported_a = max(drawn_a - reading.ev_a, 0.0) if reading.ev_setting_a else 0.0
    ev_a = setting
    if ev_wanted:
        excess_w = over_w - max(inverter_w, 0.0)
        if excess_w > 0:
            ev_a = min(setting, reading.ev_a) - excess_w / VOLTAGE
        elif circuit_over_w <= 0:
            ev_a = max(setting, min(ev_room_w / VOLTAGE, ev_max_a))
    if circuit_over_w > 0:
        ev_a = min(ev_a, drawn_a - circuit_over_w / VOLTAGE)
    if circuit_a > 0 and reading.circuit_kw is None:
        ev_a = min(ev_a, EV_MIN_A)
    ev_a = math.floor(ev_a + 1e-9)
    if ev_a < EV_MIN_A:
        ev_a = 0
    # The car may draw up to its setting while it should charge
    reserved_w = max(ev_a * VOLTAGE if ev_wanted else 0.0, car_w)
    grid_w = sum(house_w) + phases * (car_w + room_w - reserved_w)
    result = {
        "phase_a": [round(kw * 1000 / VOLTAGE, 1) for kw in reading.phase_kw],
        "house_a": [round(w / VOLTAGE, 1) for w in house_w],
        "room_a": round(room_w / VOLTAGE, 1),
        "over_a": round(over_w / VOLTAGE, 1),
        "ev_current_a": ev_a,
        "ev_unreported_a": round(unreported_a, 1),
        "grid_limit_kw": round(max(grid_w, 0.0) / 1000, 2),
    }
    if circuit_room_w is not None:
        result["circuit_room_a"] = round(circuit_room_w / VOLTAGE, 1)
    return result


def smooth(
    previous: tuple[float, dt.datetime] | None,
    value: float,
    now: dt.datetime,
    step: float,
    interval: dt.timedelta,
    margin: float = 0.0,
) -> tuple[float, dt.datetime]:
    """Return the (value, changed at) to use, given the last one and a new value.

    A lower value is used at once, `margin` lower so the next small rise does not
    change it again; a higher one once it is at least a step higher and the last
    change is `interval` old.
    """
    if previous is None:
        return value, now
    last, changed = previous
    if value < last:
        return max(value - margin, 0.0), now
    if value >= last + step and now - changed >= interval:
        return value, now
    return previous


def peak_budget(
    tariff: Tariff,
    now: dt.datetime,
    peaks: Iterable[Mapping[str, Any]],
    history: Mapping[dt.datetime, float] | None,
) -> float | None:
    """Return the kWh the hour of `now` may import, None without an import charge now.

    Per import power charge whose period contains `now` (local): the plan's
    `planned_kw` for it this month (`Plan.peaks`, matched by `charge` and `month`;
    at least `reached_kw`, and the raised peak when the plan raised it), and the
    month's reached peak from `history` (hourly kWh by UTC hour start, None: not
    known), the higher of the two: an old plan (a failed replan) may predate a
    higher peak. A charge with neither (no plan and no hour of this month in its
    period known yet, e.g. right after the month's start) has no budget: 0 would
    make the battery cover the whole house. The lowest of them, less
    `PEAK_MARGIN_KW` as the plan keeps. Approximate for charges on the mean of
    several peaks: their `planned_kw` is a mean, not a per-hour threshold.
    """
    month = f"{now.year}-{now.month:02d}"
    peaks = list(peaks)
    local = [
        (hour.astimezone(now.tzinfo), kwh) for hour, kwh in (history or {}).items()
    ]
    this_month = [
        (h, kwh) for h, kwh in local if (h.year, h.month) == (now.year, now.month)
    ]
    budgets = []
    for index, charge in enumerate(tariff.power_charges):
        if charge.export or not charge.period.contains(now):
            continue
        known = [
            peak["planned_kw"]
            for peak in peaks
            if peak.get("charge") == index and peak.get("month") == month
        ][:1]
        if any(charge.period.contains(h) for h, _ in this_month):
            known.append(charged_peak(charge, this_month))
        if known:
            budgets.append(max(known))
    if not budgets:
        return None
    return max(min(budgets) - PEAK_MARGIN_KW, 0.0)


def peak_limit(budget_kwh: float, imported_kwh: float, now: dt.datetime) -> float:
    """Return the kW the grid may give for the rest of the hour to keep the budget.

    What is left of the hour's budget after `imported_kwh`, spread over the time
    left; 0 once the hour is over it.
    """
    left_h = (hour_start(now) + dt.timedelta(hours=1) - now).total_seconds() / 3600
    # Spread over at least a quarter: the bound stays safe (the rest of the hour at
    # it imports less than what is left) but no longer grows towards the hour's end,
    # so the inverter does not get a new number every minute
    return max(budget_kwh - imported_kwh, 0.0) / max(left_h, 0.25)
