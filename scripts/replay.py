"""Replay the battery plan over past days with variants of the optimizer.

uv run python scripts/replay.py --start 2026-10-01 --end 2026-11-10 \
    --tariff tekniska_verken_alternativ --variant peak_days=none,7 [--forecast]

Two ways to plan:

- Perfect forecast (default): each day at --plan-hour (the next day's prices are out)
  up to the end of the known prices, with the actual load and PV as the forecast
  (hourly means spread over the quarters). The battery then does what the plan says,
  so the grid flows are the plan's.
- --forecast: the planner's own forecast (`forecast.build_forecast`), rebuilt each
  day from the load and PV history before it and Open-Meteo's day-before PV forecast
  (previous-runs API, the --planes, calibrated as the planner does). Replanned every
  --replan minutes (default 60; the planner replans every quarter) with the actual
  SOC and the month's actual peaks. Each quarter runs the planned mode against the
  actual load and PV with the optimizer's own model of a mode (`_step`): `charge`
  and `sell` to the SOC the plan reaches at the end of their run, `hold` at the
  plan's import target, and at the reserve the action's rule (self-use, sell-excess
  and hold become hold at the power charge level, discharging down to the shutdown
  SOC). The calendar's planned loads and away, the heat pump and the car are not
  forecast (the actual load has them). --plan-sauna adds the sessions found in the
  load history (`sauna_sessions`) as planned loads, as if they had been in the
  calendar, with their measured energy.

Each month is replayed on its own from the SOC the recorder has at its start, so the
months run in parallel. Per variant and month: energy (bought minus sold, fees
incl.), battery wear, the power charges at their full price on the month's replayed
peaks, and the total with the energy left in the battery at each month's end valued
as the optimizer does (its end price). Left out: the car, the heat pump schedule (its
actual draw is in the load), manual slots, the full charge and the export power
charges.

Data: the home's recorder over the websocket API (hourly statistics of the load, PV,
SOC and battery voltage; the planner's settings from its number entities; the home's
location), Nord Pool's data portal for the prices (SEK/MWh excl. VAT) and Open-Meteo.
The portal only serves about the last 60 days: older days use the recorder's hourly
statistics of --price-sensor (the price at the end of each hour; exact while prices
were hourly, before 2025-10-01). Everything is cached in .tmp/replay/.

--set key=value overrides one of the planner's settings (repeatable).

--variant name=v1,v2 runs one plan per value of an `optimize` keyword argument
("none" is None); several --variant flags give every combination.
"""

from __future__ import annotations

import argparse
import asyncio
import bisect
import concurrent.futures
import dataclasses
import datetime as dt
import itertools
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict, deque
from pathlib import Path
from statistics import median
from zoneinfo import ZoneInfo

import aiohttp
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from custom_components.energy_planner.planner import forecast  # noqa: E402
from custom_components.energy_planner.planner.battery_optimizer import (  # noqa: E402
    END_WINDOW,
    QUARTER_HOURS,
    Battery,
    Limit,
    _Inputs,
    _step,
    optimize,
)
from custom_components.energy_planner.planner.tariff import (  # noqa: E402
    TARIFF_PRESETS,
    Tariff,
    fuse_power,
    tariff_from_dict,
)

CACHE = ROOT / ".tmp" / "replay"
QUARTER = dt.timedelta(minutes=15)
HOUR = dt.timedelta(hours=1)
PORTAL = (
    "https://dataportal-api.nordpoolgroup.com/api/DayAheadPrices"
    "?date={date}&market=DayAhead&deliveryArea={area}&currency=SEK"
)
# Nord Pool's data portal serves about 60 days back without a login
PORTAL_DAYS = 58
# Quarters without a price that repeat the one before; a longer gap stops the replay
MAX_PRICE_GAP = 16
# Days of history before the replay for the forecast (the planner reads 35)
HISTORY_DAYS = 36
# A sauna session: evening hours this far above the hour's median of the 14 days before
SAUNA_HOUR_EXCESS_KWH = 1.5
SAUNA_MIN_KWH = 3.5
SAUNA_MAX_HOURS = 3
SAUNA_START_HOURS = range(15, 22)
OPEN_METEO = "https://previous-runs-api.open-meteo.com/v1/forecast"
PV_GLITCH_W = 25000  # PV statistics above it are glitches (docs/forecast.md)


@dataclasses.dataclass
class Home:
    """What a replay needs from the home; quarters and hours are UTC starts."""

    load: dict[dt.datetime, float]  # kWh per quarter
    pv: dict[dt.datetime, float]  # kWh per quarter
    load_hourly: dict[dt.datetime, float]  # kW, from HISTORY_DAYS before the start
    pv_hourly: dict[dt.datetime, float]  # kW
    soc_hourly: dict[dt.datetime, float]  # %
    prices: dict[dt.datetime, float]  # SEK/MWh excl. VAT
    voltage: float  # V, the mean
    settings: dict[str, float]
    # Open-Meteo's (forecast, day-before forecast, temperature) for build_forecast
    open_meteo: tuple[dict, dict, dict] | None = None
    # (start, end, kWh, summary) as the calendar's planned loads
    planned: tuple[tuple[dt.datetime, dt.datetime, float, str], ...] = ()


@dataclasses.dataclass
class Month:
    """What a replayed month came to."""

    energy: float = 0.0
    wear: float = 0.0
    power: float = 0.0
    end_value: float = 0.0  # the energy left in the battery at the month's end
    hourly: dict[dt.datetime, float] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass(frozen=True)
class Options:
    """How a replay plans."""

    tariff: str
    tz: str
    plan_hour: int
    forecast: bool
    replan: dt.timedelta | None  # None: daily at plan_hour
    load_model: str
    pv_calibration: str


def parse_args(argv=None):
    """Return the command line options."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--url", default=os.environ.get("HA_URL", "http://homeassistant.local:8123")
    )
    parser.add_argument(
        "--token-file", default=os.environ.get("HA_TOKEN_FILE", "~/.ha_token")
    )
    parser.add_argument("--start", required=True, help="first day, YYYY-MM-DD (local)")
    parser.add_argument("--end", required=True, help="day after the last, YYYY-MM-DD")
    parser.add_argument("--tz", default="Europe/Stockholm")
    parser.add_argument("--area", default="SE3", help="Nord Pool delivery area")
    parser.add_argument(
        "--tariff", required=True, help="a preset name or a tariff JSON file"
    )
    parser.add_argument("--load", default="sensor.solis_s6_solis_household_load_power")
    parser.add_argument("--pv", default="sensor.solis_s6_solis_total_pv_power")
    parser.add_argument("--soc", default="sensor.solis_s6_solis_battery_soc")
    parser.add_argument("--voltage", default="sensor.solis_s6_solis_battery_voltage")
    parser.add_argument(
        "--price-sensor", default="sensor.nordpool_kwh_se3_sek_3_10_025"
    )
    parser.add_argument(
        "--price-unit",
        choices=["ore", "sek"],
        default="ore",
        help="the price sensor's unit per kWh incl. VAT (öre or SEK)",
    )
    parser.add_argument("--plan-hour", type=int, default=13)
    parser.add_argument(
        "--forecast", action="store_true", help="plan on the planner's forecast"
    )
    parser.add_argument(
        "--replan", type=int, default=60, help="minutes between plans with --forecast"
    )
    parser.add_argument(
        "--planes",
        default="27,75,6;27,256,7;3,345,5",
        help="PV planes for --forecast: tilt,compass azimuth,kWp;...",
    )
    parser.add_argument(
        "--plan-sauna",
        action="store_true",
        help="with --forecast: plan the sauna sessions found in the load history",
    )
    parser.add_argument("--load-model", default="profile", choices=forecast.LOAD_MODELS)
    parser.add_argument(
        "--pv-calibration", default="daily", choices=forecast.PV_CALIBRATIONS
    )
    parser.add_argument(
        "--variant",
        action="append",
        default=[],
        help="name=v1,v2: values of an optimize() keyword argument",
    )
    parser.add_argument(
        "--set",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="override a planner setting, e.g. battery_wear_cost=0",
    )
    parser.add_argument("--workers", type=int, default=os.cpu_count())
    return parser.parse_args(argv)


def load_tariff(name: str) -> Tariff:
    """Return a preset tariff by name, else the tariff in a JSON file."""
    if name in TARIFF_PRESETS:
        return tariff_from_dict(TARIFF_PRESETS[name])
    return tariff_from_dict(json.loads(Path(name).read_text()))


def variants(specs: list[str]) -> list[dict]:
    """Return every combination of the --variant values as optimize() kwargs."""
    axes = []
    for spec in specs:
        name, values = spec.split("=", 1)
        parsed = [None if v == "none" else float(v) for v in values.split(",")]
        axes.append([(name, v) for v in parsed])
    return [dict(combo) for combo in itertools.product(*axes)] or [{}]


async def _ws_call(ws, ident, **msg):
    await ws.send_json({"id": ident, **msg})
    while True:
        reply = await ws.receive_json()
        if reply.get("id") == ident:
            if not reply.get("success"):
                raise RuntimeError(reply)
            return reply["result"]


async def fetch_recorder(args, start: dt.datetime, end: dt.datetime) -> dict:
    """Return the hourly statistics, the planner's settings and the location."""
    token = Path(args.token_file).expanduser().read_text().strip()
    ids = [args.load, args.pv, args.soc, args.voltage, args.price_sensor]
    async with (
        aiohttp.ClientSession() as session,
        session.ws_connect(args.url + "/api/websocket", max_msg_size=0) as ws,
    ):
        await ws.receive_json()
        await ws.send_json({"type": "auth", "access_token": token})
        if (await ws.receive_json())["type"] != "auth_ok":
            raise RuntimeError("authentication failed")
        stats = await _ws_call(
            ws,
            1,
            type="recorder/statistics_during_period",
            period="hour",
            statistic_ids=ids,
            start_time=start.isoformat(),
            end_time=end.isoformat(),
            types=["mean", "state"],
        )
        states = await _ws_call(ws, 2, type="get_states")
        config = await _ws_call(ws, 3, type="get_config")
    settings = {
        s["entity_id"].removeprefix("number.energy_planner_"): float(s["state"])
        for s in states
        if s["entity_id"].startswith("number.energy_planner_")
        and s["state"] not in ("unknown", "unavailable")
    }
    location = [config["latitude"], config["longitude"]]
    return {"stats": stats, "settings": settings, "location": location}


def fetch_prices(area: str, first: dt.date, last: dt.date) -> dict[str, float]:
    """Return SEK/MWh per UTC quarter start (ISO), from the cache or Nord Pool.

    Only the days the portal serves (PORTAL_DAYS back); the others are left out.
    """
    prices: dict[str, float] = {}
    today = dt.datetime.now(dt.UTC).date()
    day = max(first, today - dt.timedelta(days=PORTAL_DAYS))
    while day <= last:
        path = CACHE / f"prices-{area}-{day}.json"
        if path.exists():
            data = json.loads(path.read_text())
        else:
            data = _get_json(PORTAL.format(date=day, area=area), missing=401)
            if data and day < today:
                path.write_text(json.dumps(data))
        for entry in (data or {}).get("multiAreaEntries", []):
            begin = dt.datetime.fromisoformat(entry["deliveryStart"])
            finish = dt.datetime.fromisoformat(entry["deliveryEnd"])
            while begin < finish:
                prices[begin.isoformat()] = entry["entryPerArea"][area]
                begin += QUARTER
        day += dt.timedelta(days=1)
    return prices


def _get_json(url: str, missing: int | None = None) -> dict | None:
    """Return a JSON document, None on the `missing` status; retries a 429."""
    request = urllib.request.Request(  # noqa: S310 - fixed https URLs
        url, headers={"User-Agent": "energy-planner-replay"}
    )
    for attempt in range(6):
        time.sleep(0.5)  # the Nord Pool portal answers 429 to a burst
        try:
            with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310
                return json.load(response)
        except urllib.error.HTTPError as err:
            if err.code == missing:
                return None
            if err.code != 429 or attempt == 5:
                raise
            time.sleep(10 * (attempt + 1))
    return None


def fetch_open_meteo(location, planes, first: dt.date, last: dt.date) -> tuple:
    """Return the day-before PV forecast (kW per UTC hour, all planes) and temperature.

    As forecast_update._open_meteo_pv, from the previous-runs API over a date range.
    The day-before run stands for the latest too: at the plan hour the next day's
    forecast was made that morning or the day before.
    """
    previous: dict[dt.datetime, float] = {}
    temperatures: dict[dt.datetime, float] = {}
    for tilt, azimuth, kwp in planes:
        params = {
            "latitude": location[0],
            "longitude": location[1],
            "tilt": tilt,
            "azimuth": forecast.open_meteo_azimuth(azimuth),
            "hourly": "global_tilted_irradiance,global_tilted_irradiance_previous_day1,"
            "temperature_2m,temperature_2m_previous_day1",
            "models": ",".join(forecast.OPEN_METEO_MODELS),
            "start_date": first.isoformat(),
            "end_date": last.isoformat(),
            "timezone": "UTC",
        }
        path = CACHE / f"open-meteo-{tilt}-{azimuth}-{first}-{last}.json"
        if path.exists():
            hourly = json.loads(path.read_text())
        else:
            data = _get_json(OPEN_METEO + "?" + urllib.parse.urlencode(params))
            hourly = (data or {})["hourly"]
            path.write_text(json.dumps(hourly))
        _, plane = forecast.open_meteo_plane_power(hourly, kwp)
        for hour, kw in plane.items():
            previous[hour] = previous.get(hour, 0.0) + kw
        if not temperatures:
            day_before = {
                **hourly,
                **{
                    f"temperature_2m_{m}": hourly.get(
                        f"temperature_2m_previous_day1_{m}"
                    )
                    for m in forecast.OPEN_METEO_MODELS
                },
            }
            temperatures = forecast.open_meteo_temperature(day_before)
    return previous, previous, temperatures


def gather(args, start: dt.datetime, end: dt.datetime) -> Home:
    """Return the home's data for [start, end), history before it, prices after."""
    CACHE.mkdir(parents=True, exist_ok=True)
    first = start - dt.timedelta(days=HISTORY_DAYS)
    host = args.url.split("//")[-1].replace(":", "_").replace("/", "_")
    path = CACHE / f"recorder-{host}-{first.date()}-{end.date()}.json"
    if path.exists():
        recorder = json.loads(path.read_text())
    else:
        recorder = asyncio.run(fetch_recorder(args, first, end))
        path.write_text(json.dumps(recorder))
    stats = recorder["stats"]

    def hourly(entity_id, limit=math.inf):
        return {
            dt.datetime.fromtimestamp(row["start"] / 1000, dt.UTC): row["mean"]
            for row in stats.get(entity_id, [])
            if row.get("mean") is not None and row["mean"] <= limit
        }

    def per_quarter(by_hour):
        # W hourly means to kWh per quarter; a missing hour repeats the one before
        out, last = {}, 0.0
        moment = start.astimezone(dt.UTC)
        while moment < end:
            hour = moment.replace(minute=0)
            last = by_hour.get(hour, last)
            out[moment] = max(last, 0.0) / 1000 * QUARTER_HOURS
            moment += QUARTER
        return out

    load, pv = hourly(args.load), hourly(args.pv, PV_GLITCH_W)
    volts = [r["mean"] for r in stats.get(args.voltage, []) if r.get("mean")]
    prices = {
        dt.datetime.fromisoformat(k): v
        for k, v in fetch_prices(
            args.area,
            start.date() - dt.timedelta(days=1),
            end.date() + dt.timedelta(days=1),
        ).items()
    }
    # Where the portal has none: the hour's last price from the recorder, incl. VAT
    to_sek_mwh = (10 if args.price_unit == "ore" else 1000) / 1.25
    for hour, row in (
        (dt.datetime.fromtimestamp(r["start"] / 1000, dt.UTC), r)
        for r in stats.get(args.price_sensor, [])
        if r.get("state") is not None
    ):
        for quarter in range(4):
            prices.setdefault(hour + quarter * QUARTER, row["state"] * to_sek_mwh)
    # A gap of a few hours (the sensor was down) repeats the price before it
    filled, run = 0, 0
    moment = start.astimezone(dt.UTC)
    while moment < end:
        if moment in prices:
            run = 0
        elif run < MAX_PRICE_GAP and moment - QUARTER in prices:
            prices[moment] = prices[moment - QUARTER]
            filled, run = filled + 1, run + 1
        moment += QUARTER
    if filled:
        sys.stderr.write(f"{filled} quarters without a price repeat the one before\n")
    open_meteo = None
    if args.forecast:
        planes = [tuple(float(v) for v in p.split(",")) for p in args.planes.split(";")]
        open_meteo = fetch_open_meteo(
            recorder["location"],
            planes,
            first.date(),
            min(end.date() + dt.timedelta(days=2), dt.datetime.now(dt.UTC).date()),
        )
    load_kw = {h: w / 1000 for h, w in load.items()}
    return Home(
        load=per_quarter(load),
        pv=per_quarter(pv),
        load_hourly=load_kw,
        pv_hourly={h: max(w, 0.0) / 1000 for h, w in pv.items()},
        soc_hourly=hourly(args.soc),
        prices=prices,
        voltage=sum(volts) / len(volts) if volts else 500.0,
        settings=recorder["settings"],
        open_meteo=open_meteo,
        planned=tuple(sauna_sessions(load_kw, ZoneInfo(args.tz)))
        if args.plan_sauna
        else (),
    )


def sauna_sessions(load: dict[dt.datetime, float], tz) -> list[tuple]:
    """Return the sauna sessions in hourly `load` (kW by UTC hour) as planned loads.

    An hour belongs to a session when it is SAUNA_HOUR_EXCESS_KWH above the median of
    the same hour on the 14 days before (at least 7 of them known); consecutive such
    hours form a run. A run is a session when it starts in SAUNA_START_HOURS (local),
    lasts at most SAUNA_MAX_HOURS and its excess adds up to SAUNA_MIN_KWH (one
    session is about 4.6 kWh, docs/households.md); longer runs are the car, other
    hours other loads. The session's energy is its excess.
    """

    def excess(hour):
        local = hour.astimezone(tz)
        days = ((local - dt.timedelta(days=i)).astimezone(dt.UTC) for i in range(1, 15))
        refs = [load[day] for day in days if day in load]
        return load[hour] - median(refs) if len(refs) >= 7 else 0.0

    runs: list[list[tuple[dt.datetime, float]]] = []
    for hour in sorted(load):
        kwh = excess(hour)
        if kwh <= SAUNA_HOUR_EXCESS_KWH:
            continue
        if runs and runs[-1][-1][0] == hour - dt.timedelta(hours=1):
            runs[-1].append((hour, kwh))
        else:
            runs.append([(hour, kwh)])
    return [
        (run[0][0], run[-1][0] + dt.timedelta(hours=1), total, "bastu")
        for run in runs
        if run[0][0].astimezone(tz).hour in SAUNA_START_HOURS
        and len(run) <= SAUNA_MAX_HOURS
        and (total := sum(kwh for _, kwh in run)) >= SAUNA_MIN_KWH
    ]


def battery_of(settings: dict[str, float], soc_kwh: float, voltage: float) -> Battery:
    """Return the optimizer's battery from the planner's settings (as planning.py)."""
    capacity = settings["battery_capacity"] / 1000
    return Battery(
        min_kwh=capacity * settings["battery_shutdown_soc"] / 100,
        max_kwh=capacity * settings["battery_max_soc"] / 100,
        soc_kwh=soc_kwh,
        max_grid_charge_kw=settings["max_charge_current"] * voltage / 1000,
        max_power_kw=settings["max_discharge_current"] * voltage / 1000,
        efficiency=settings["battery_efficiency"] / 100,
        wear_cost=settings["battery_wear_cost"] / 100,
        reserve_kwh=capacity * settings["battery_reserve_soc"] / 100,
    )


def _before(series: dict[dt.datetime, float], keys: list, moment: dt.datetime):
    """Return the entries of `series` (sorted `keys`) before `moment`."""
    return {k: series[k] for k in keys[: bisect.bisect_left(keys, moment)]}


def build_forecast(home: Home, options: Options, midnight: dt.datetime, keys):
    """Return the planner's forecast as it was made at local `midnight`."""
    settings = home.settings
    return forecast.build_forecast(
        forecast.ForecastInputs(
            now=midnight,
            tz=ZoneInfo(options.tz),
            load=_before(home.load_hourly, keys[0], midnight),
            pv=_before(home.pv_hourly, keys[1], midnight),
            ev={},
            indoor={},
            outdoor={},
            heating_shares={},
            planned_loads=home.planned,
            away_periods=(),
            open_meteo=home.open_meteo,
            forecast_solar=(),
            load_model=options.load_model,
            pv_calibration=options.pv_calibration,
            weekend_reserve_kwh=settings.get("forecast_weekend_reserve", 0.0),
            reserve_start=int(settings.get("forecast_reserve_start", 18)),
            reserve_end=int(settings.get("forecast_reserve_end", 22)),
            heat_pump_power_kw=0.0,
            cop_curve=(),
        )
    )


def execute(plan, index: int, soc: float, net: float, battery: Battery):
    """Return (soc, import, export) of running the plan's quarter against `net`.

    As the action and the inverter scripts run it (see the module docstring).
    """
    mode = plan.modes[index]
    target = plan.targets[index]
    target_kwh = math.inf if target is None else target * QUARTER_HOURS
    forced = None
    if mode in ("charge", "sell"):
        end = index
        while end + 1 < len(plan.modes) and plan.modes[end + 1] == mode:
            end += 1
        forced = plan.soc[end]
    elif soc <= battery.reserve_kwh + 1e-6 and mode in (
        "self_use",
        "sell_excess",
        "hold",
    ):
        mode = "hold"
        level = plan.peak_levels[index]
        target_kwh = math.inf if level is None else level * QUARTER_HOURS
        battery = dataclasses.replace(battery, reserve_kwh=0.0)
    inputs = _Inputs(
        starts=plan.starts[index : index + 1],
        net=np.array([net]),
        buy=np.zeros(1),
        sell=np.zeros(1),
        limit=np.array([math.inf]),
        battery=battery,
        end_price=0.0,
        forced=(None,),
        current_mode=None,
        probe_kwh=0.0,
        forced_soc=(forced,),
    )
    after, imported, exported = _step(inputs, 0, mode, np.array([soc]), target_kwh)
    return float(after[0]), float(imported[0]), float(exported[0])


def _plan_quarters(home, now, horizon, fc):
    """Return the quarters from `now` with their load and PV (forecast or actual)."""
    quarters, load, pv = [], [], []
    moment = now
    while moment < horizon and moment in home.prices:
        if fc is None:
            if moment not in home.load:
                break
            load.append(home.load[moment])
            pv.append(home.pv[moment])
        else:
            i = fc.timeline.index_at(moment)
            if (
                i is None
                or fc.load[i] is None
                or (fc.pv is not None and fc.pv[i] is None)
            ):
                break
            load.append(fc.load[i] + fc.planned[i] + fc.reserve[i])
            pv.append(fc.pv[i] if fc.pv is not None else 0.0)
        quarters.append(moment)
        moment += QUARTER
    return quarters, load, pv


def replay(job) -> tuple[dict, str, Month]:
    """Run one variant over one month; return the variant, the month and its result."""
    home, options, kwargs, start, end = job
    tariff = load_tariff(options.tariff)
    tz = ZoneInfo(options.tz)
    settings = home.settings
    capacity = settings["battery_capacity"] / 1000
    limit = Limit(
        settings.get("grid_import_limit", 0.0),
        int(settings.get("grid_import_limit_start", 6)),
        int(settings.get("grid_import_limit_end", 23)),
        fuse_power(settings.get("main_fuse", 0.0)),
    )
    soc = capacity * home.soc_hourly.get(start, 50.0) / 100
    month = Month()
    keys = (sorted(home.load_hourly), sorted(home.pv_hourly))
    forecasts: dict[dt.date, object] = {}
    mode = None  # the running plan's mode when the next one is made
    now = start
    last_buys: deque[float] = deque(maxlen=END_WINDOW)
    while now < end:
        local = now.astimezone(tz)
        if options.replan is not None:
            replan = min(now + options.replan, end)
        else:
            # The next plan: today's plan hour, else tomorrow's
            replan = local.replace(hour=options.plan_hour, minute=0, second=0)
            if replan <= local:
                replan = (local + dt.timedelta(days=1)).replace(
                    hour=options.plan_hour, minute=0
                )
            replan = min(replan.astimezone(dt.UTC), end)
        # Up to the end of the prices known at `now`: tomorrow's after the plan hour
        days = 2 if local.hour >= options.plan_hour else 1
        horizon = (local + dt.timedelta(days=days)).replace(hour=0, minute=0)
        fc = None
        if options.forecast:
            if local.date() not in forecasts:
                midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
                forecasts[local.date()] = build_forecast(home, options, midnight, keys)
            fc = forecasts[local.date()]
        quarters, load, pv = _plan_quarters(home, now, horizon.astimezone(dt.UTC), fc)
        if not quarters or quarters[-1] + QUARTER < replan:
            missing = quarters[-1] + QUARTER if quarters else now
            raise RuntimeError(
                f"no price, load or forecast at {missing}: replay a shorter period"
            )
        battery = battery_of(settings, soc, home.voltage)
        plan = optimize(
            [q.astimezone(tz) for q in quarters],
            [home.prices[q] for q in quarters],
            load,
            pv,
            battery,
            tariff,
            limit=limit,
            # With the current hour so far (a shorter --replan): the plan adds to it
            history=dict(month.hourly),
            current_mode=mode,
            **kwargs,
        )
        for index, quarter in enumerate(quarters):
            mode = plan.modes[index]
            if quarter >= replan:
                break
            local_q = quarter.astimezone(tz)
            price = home.prices[quarter]
            buy = (
                price * 1.25 * tariff.spot_factor(local_q) / 1000
                + tariff.buy_fee(local_q) / 100
            )
            last_buys.append(buy)
            sell = price / 1000 + tariff.sell_fee(local_q) / 100
            if fc is None:
                after = plan.soc[index]
                imported, exported = plan.grid_import[index], plan.grid_export[index]
            else:
                net = home.load[quarter] - home.pv[quarter]
                after, imported, exported = execute(
                    plan, index, soc, net, dataclasses.replace(battery, soc_kwh=soc)
                )
            month.energy += imported * buy - exported * sell
            month.wear += max(soc - after, 0.0) * battery.wear_cost
            hour = quarter.replace(minute=0)
            month.hourly[hour] = month.hourly.get(hour, 0.0) + imported
            soc = after
        now = replan
    # The power charges at their full price on the replayed month's peaks
    month.power = tariff.power_cost(
        (hour.astimezone(tz), kw) for hour, kw in month.hourly.items()
    )
    # As the optimizer's end price: the last day's cheapest buy, minus the wear
    battery = battery_of(settings, soc, home.voltage)
    end_price = min(last_buys, default=0.0) * math.sqrt(battery.efficiency)
    month.end_value = soc * max(end_price - battery.wear_cost, 0.0)
    return kwargs, start.astimezone(tz).strftime("%Y-%m"), month


def months_of(start: dt.datetime, end: dt.datetime, tz) -> list[tuple]:
    """Return [start, end) cut at the local month starts, as UTC pairs."""
    pieces, begin = [], start
    while begin < end:
        local = begin.astimezone(tz)
        year, month = divmod(local.month, 12)
        following = local.replace(
            year=local.year + year, month=month + 1, day=1, hour=0, minute=0
        )
        finish = min(following.astimezone(dt.UTC), end)
        pieces.append((begin, finish))
        begin = finish
    return pieces


def main(argv=None):
    """Run the replay and print the comparison."""
    args = parse_args(argv)
    tz = ZoneInfo(args.tz)
    start = dt.datetime.fromisoformat(args.start).replace(tzinfo=tz)
    end = dt.datetime.fromisoformat(args.end).replace(tzinfo=tz)
    home = gather(args, start, end)
    for item in args.set:
        key, _, value = item.partition("=")
        if key not in home.settings:
            sys.exit(f"--set: unknown setting {key}")
        home.settings[key] = float(value)
    options = Options(
        tariff=args.tariff,
        tz=args.tz,
        plan_hour=args.plan_hour,
        forecast=args.forecast,
        replan=dt.timedelta(minutes=args.replan) if args.forecast else None,
        load_model=args.load_model,
        pv_calibration=args.pv_calibration,
    )
    combos = variants(args.variant)
    jobs = [
        (home, options, kwargs, begin, finish)
        for kwargs in combos
        for begin, finish in months_of(
            start.astimezone(dt.UTC), end.astimezone(dt.UTC), tz
        )
    ]
    with concurrent.futures.ProcessPoolExecutor(args.workers) as pool:
        results = list(pool.map(replay, jobs))
    by_variant: dict[str, dict[str, Month]] = defaultdict(dict)
    for kwargs, name, month in results:
        label = ", ".join(f"{k}={v}" for k, v in kwargs.items()) or "as is"
        by_variant[label][name] = month
    base_total = None
    for label, months in by_variant.items():
        total = sum(m.energy + m.wear + m.power - m.end_value for m in months.values())
        base_total = total if base_total is None else base_total
        sys.stdout.write(
            f"\n{label}: total {total:.0f} kr ({total - base_total:+.0f})\n"
        )
        for name, m in sorted(months.items()):
            peaks = []
            for charge in load_tariff(args.tariff).power_charges:
                inside = [
                    kw
                    for h, kw in m.hourly.items()
                    if charge.period.contains(h.astimezone(tz))
                ]
                if inside:
                    period = charge.period
                    hours = f"{period.start_hour:02d}-{period.end_hour:02d}"
                    peaks.append(f"{hours} {max(inside):.2f}")
            total = m.energy + m.wear + m.power - m.end_value
            sys.stdout.write(
                f"  {name}: energy {m.energy:7.0f}  wear {m.wear:5.0f}"
                f"  power {m.power:5.0f}  sum {total:7.0f}"
                f"  peaks kW {', '.join(peaks)}\n"
            )


if __name__ == "__main__":
    main()
