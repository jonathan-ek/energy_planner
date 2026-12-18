# Main fuse and peak guard

The battery plan keeps each quarter's mean import below `main_fuse` × 3 × 230 V, as if
the load were even over the phases. It is not: at the owner's parents (35 A, Oct
2026) the battery charged from the grid at 20 kW with the phases at 25, 27 and 35 A
(most of the house is on L3). So a guard (`planner/fuse.py`, glue `fuse_guard.py`)
works on the live import per phase, with the two loads that can be controlled, both
three-phase and balanced: the car charger's current and the battery's grid charging
(the inverter's peak shaving max usable grid power, a limit on the total import).

- House load per phase = the phase's import − the inverter's draw / 3 − the car's
  current; the room per phase = (`main_fuse` − `fuse_margin`) × 230 V − that, the
  busiest phase sets it (the sensor's state, A).
- The car comes first while `ev_action` is `charge`: its current (`ev_current_a`) is
  raised to the room up to the charger's highest (`ev_charger_max_power` / 690,
  rounded: 16 A), and lowered only while a phase is over and the battery can not take
  enough off, by the excess; below 6 A it is 0 (the automation pauses the car).
  Zaptec reports the car's current about once a minute and the meter every 10-20 s,
  so a car that just started looks like house load; lowering only on a real excess
  keeps that from cutting the car. While the car should not charge, or has finished
  (the car status ends in `finished`, Zaptec, or `complete`, the car's own Tesla BLE
  state while the charger has not seen the plug-in), no room is kept for it and its
  setting is left alone.
- **Car circuit fuse** (`number.energy_planner_ev_circuit_fuse`, 0 = none): a smaller
  fuse the house and the car share while the battery is on the main fuse's side
  (Kidde: house + car 16 A, connection 35 A). With `ev_circuit_load_sensors` (the
  circuit's load per phase, the car included) the car's room is also the circuit's,
  (fuse − margin) × 230 V − its load without the car on the busiest phase, and a
  circuit phase over it lowers the car by the excess (the battery can not take load
  off that fuse), also while the car should not charge; a car whose current is not
  reported yet (below 6 A) is lowered from its setting, not stopped. The battery's
  limit is unchanged. A missing or silent (2 min) circuit phase holds the car at 6 A
  and leaves the battery's limit live; the sensors are only read while the circuit
  fuse is set. It uses `fuse_margin` too (Kidde: 0), assumes a balanced three-phase
  car and one sensor per phase. Attribute `circuit_room_a` (the circuit's own room).
- The battery gets the rest: `grid_limit_kw` = house + car + the room left per phase
  (after the car's setting) × 3. Above it the inverter's peak shaving covers the load
  from the battery, so it also shaves house peaks in `charge` and `hold`. With
  `inverter_grid_power_sensor` (the import the inverter's own meter sees) the limit
  is shifted by what that meter misses (the parents': about 1.3 kW,
  `inverter_meter_offset_kw`).
- `fuse.smooth`: lower values apply at once (the grid limit 0.2 kW lower, so small
  rises do not write again), higher ones once a step higher (0.5 kW, 1 A) and the last
  change is 1 min (grid) / 15 min (charger, Zaptec's cloud API is rate limited) old.
- Updated on every change of the configured sensors (at most every 5 s) and at
  second 0 of every minute right after the actions (never held back by the 5 s).
  Room is kept for the car while it is plugged in, has not finished and its
  published action is `charge`; plugged in since the action was published (or
  without actions), the car action's rule decides now (`ev.ev_action`). A missing
  phase, or a meter silent for 2 min, keeps the last result for up to 2 min (any of
  its phase sensors counts, since MQTT does not write an unchanged value).
  `sensor.energy_planner_fuse_guard`: state the room (A, none without a fuse), attributes
  `grid_limit_kw`, `ev_current_a` (None without `ev_charger_current_number`), `phase_a`,
  `house_a`, `over_a`, `updated`, and the peak guard's below.
- `examples/battery/follow_battery_action.py` limits the import to the lowest of the
  import target and `grid_limit_kw` (a guard older than 2 min gives its `peak_budget_kw`, the hour's budget rate, less `inverter_meter_offset_kw` as `grid_limit_kw` is, while it was computed in the current hour: a guard hung in a night hour would cap the day at the night's 4.45 kW against 1.77; else, or without a peak part, nothing) and its automation triggers on it; `follow_ev_action_automation.yml` sets
  the charger's current and pauses at 0. With Remote Dispatch: the plan's `charge`
  and manual `charge` slots get it as `import_limit_watts` (a manual charge is
  guarded too, the owner's choice, 2026-11-29) and, since `battery_charge` never
  discharges, switch to `grid_import` at it (without grid charging, down to the
  shutdown SOC) while the house is above it, as a hold does, so a surprise load is
  covered from the battery; a `sell` switches to `grid_import` at it while the house
  is above the sell power plus it (`battery_discharge` covers nothing beyond its
  power, so a sauna while selling was imported); a `pause` without a target (or one
  above `HOLD_IMPORT_MAX`) sends `grid_import` at it while the house is above it
  (`SHAVE_MIN_POWER` of hysteresis, back to `battery_hold` once the battery covers
  nothing, and not started at the shutdown SOC, where it would flip with
  `battery_hold` every minute); the trickle charge below the shutdown SOC is capped at
  the limit too. Without it the guard applies only where there is an import target
  (peak shaving at the lower of the two): the peak shaving numbers are written to
  flash and the guard's limit changes often, so a `pause` without a target keeps its
  charge window at 0 A and a manual charge slot its charge window, both unguarded;
  the reserve without a plan (a `pause` with `reserve` and no target, rare) peak
  shaves at the guard's limit as a hold does, or nothing would shave there. Not covered: `self_use`/`discharge` (the battery
  already covers the load). Peak shaving does not limit the S6-EH3P's grid charging
  (see `docs/battery-plan.md`), so the cap only works with the script's Remote
  Dispatch, which the parents' firmware lacks so far.

## Peak guard

The plan's import targets are only as good as its forecast: load it does not expect
raises the month's power charge peak. On 2026-11-29 the sauna ran past the calendar's
20:00, the plan expected 1.3 kW and published 9.66 kW, only the fuse guard limited the
grid (8.9 kW) and the hour headed for a 9 kW day peak (about 125 kr) until a manual
`discharge` slot. So the guard also holds the hour's import to the planned peak live
(`fuse.peak_budget`, `fuse.peak_limit`), whenever the tariff has an import power
charge, with or without a fuse:

- Budget (`peak_budget_kw`, kWh for the hour): for the import power charges whose
  period contains now, the plan's `planned_kw` (`Plan.peaks`, matched by its `charge`
  index and month; at least the reached peak, the raised one where the plan raised
  it), the lowest of them, less `PEAK_MARGIN_KW`. Without a plan covering now: the
  month's reached peak from the hourly import statistics (fetched once an hour), and
  that reached peak also when it is above the plan's (an old plan after a failed
  replan). A charge with neither, no plan and no hour of this month in its period
  known yet (the month's first hours, the statistics not fetched or failed, last
  month's history just after the rollover), has no peak limit rather than 0.
- Hour import so far (`hour_import_kwh`): per `grid_import_sensor` counter (kWh or Wh;
  one or a list), its live value minus its value at the hour's start (UTC), and of
  those the highest (a lagging or silent meter under-counts, and live that is the
  optimistic side). A counter counts while it was reported within 2 min, or while
  the phase sensors are and their net import is below 0.1 kW
  (`battery_plan.trusted_counters`: MQTT does not write an unchanged value, so a HAN
  counter that stands still because nothing is imported looks old while the meter
  reports; one that stands still while the phases import is broken, and would give
  the hour as empty, 2-4 × the budget's rate). Left out: a meter below its start (reset), and
  one above 1.5 × the main fuse's power over the time so far (a meter that stood
  still and resumed: on 2026-12-18 the HAN counter came back 69 kWh higher and the
  guard took the hour as spent, limit 0). A meter's start is its first reading in
  the hour when its last hour's reading is under 2 min old; after a restart or a
  silent counter it is the `state` of the 5-minute statistics row before the hour
  (the counter's last value before it), fetched again at most once a minute for the
  meters without one. Until any meter counts, the peak limit is the budget's own
  rate (`peak_budget_kw`, no `hour_import_kwh`): on 2026-12-16 the HAN reader went
  silent for two days, the guard had no limit and the plan, its "hour so far" also
  0, reached a 3.4 kW day peak against 1.77 and 7.2 at night against 4.45 (see
  `docs/battery-plan.md`). A second, independent counter (an `integration` helper
  on the inverter meter's grid power, import side) keeps the hour known while the
  HAN reader is down. The fuse and peak parts run on their own: a missing
  fuse reading keeps the fuse's last values for 2 min (`MAX_AGE`) while the peak part
  goes on, after that the guard is peak-only (no `room_a`; `ev_current_a` keeps its
  last value with a charger, so a fuse pause stays 0, else None), so an old fuse
  limit does not cap the battery, and an error in either part leaves the other
  working. Peak-only with `inverter_grid_power_sensor`, `grid_kw` is that meter plus
  the last offset to it, and the limit is shifted by that offset when positive (the
  inverter's meter reading lower), so the heat pump can still be shed; that shift is
  published as `inverter_meter_offset_kw` (the follow script's stale-guard budget
  subtracts it, as `grid_limit_kw` has it). While the
  fuse's last values are kept, their `grid_kw` is not: frozen above the limit it
  would add up to a false `over` within a minute; the inverter's meter (plus the
  offset when positive) gives it instead, if configured.
- `peak_limit_kw` = what is left of the budget / the hours left in the hour, but at
  least a quarter (0 once over it): in the last quarter the limit is what is left x 4
  kW, still safe (the rest of the hour at it imports less than what is left) but no
  longer growing towards the hour's end (3600 kW at :59:59 before), which made homes
  without dispatch write the peak shaving numbers every minute. `grid_limit_kw` = the
  lower of it and the fuse's limit, shifted by the inverter meter's offset and
  smoothed (`fuse.smooth`) as above, starting afresh at each hour so a tight hour's
  near-0 limit does not need a minute to rise in the next. On 2026-11-29: 2.2
  kWh by 20:15 of 6.16 leaves 5.3 kW for the rest of the hour.
- Car: with a charger current setting, `ev_current_a` is also kept within what
  `peak_limit_kw` plus the PV (`forecast_pv_sensor`) leaves after the house
  (`house_a`, without the car and the inverter), paused below 6 A: the fuse part
  raises the car to the fuse's room and the peak limit only capped the battery, which
  then fed the car until empty (a car the plan does not see, its need unknown,
  charges at full power, Dec 2026 audit). The battery is not counted on for a car
  the plan does not have (no fresh plan, or none for the car); while a fresh plan
  covers now, the room is at least the plan's car power for the quarter
  (`EvPlan.power_kw`), since the plan has the battery cover the rest: capped to the
  peak limit, the battery idled and an 11 kW car planned at a 6 kW peak got about
  half its energy. Not for the rest of the hour once the peak has been at risk
  (`peak_at_risk`, below; kept as the heat pump's `heat_pump_off_until`): then the
  battery the plan counted on does not hold (more house load or less SOC than
  planned) and the plan's car would take the grid above the limit, so the car is
  capped to the plain room (dropped only while `peak_at_risk` lasted, the netted
  `over` cleared minutes after the cap and the car was raised over the limit again,
  up to 4 times an hour). A car whose current is not reported yet (below 6 A) is taken to
  draw its setting (attribute `ev_unreported_a`, what `house_a` then counts as the
  house's): else a car that just started looked like house load for about a minute
  and was paused at once, to resume 15 minutes later (`fuse.smooth`). Not while the
  guard's last `ev_current_a` was 0: the paused car draws nothing (the automation
  turns the switch off and leaves the setting at 16 A), so the house's load was
  taken as the car's, and every 15 minutes the car was raised to 16 A and drew
  11 kW for a minute or two before it paused again, `over` each time.
- Peak at risk (`peak_at_risk`): `over` once the grid (`grid_kw`) has imported
  0.02 kWh above `peak_limit_kw` this hour, net of what it stayed below it since and
  floored at 0 (1 kW over for 1.2 minutes; summed, so a grid swinging persistently
  above the limit still counts; netted, since with the battery holding the grid
  just under the limit each load step is one 10 s reading over, about 0.007 kWh at
  2.5 kW, and three oven cycles took the heat pump off for the hour), i.e. the
  battery does not hold it (empty, or the load beyond its power); `battery` once the
  house (`house_a`) less the PV above the limit until the hour ends, plus the plan's
  car above the room it leaves while the car gets the plan's power, per quarter left
  in the hour (an 11 kW car at a 6 kW limit and 3 kW of house needs 6 kWh for 45
  minutes, unwarned before; planned for the current quarter only, 2 kWh, where the
  quarter's power over the whole hour warned falsely), has
  needed more than the battery has above its shutdown SOC for 3 minutes (a heat pump's or an
  oven's start is a moment: on one reading the heat pump starting each hour turned
  itself off). Then `sensor.energy_planner_heat_pump_action` turns a run `off`
  (source `peak`) until the hour ends (attribute `heat_pump_off_until`); an hour off
  costs little against 45 kr/kW (the owner's choice, 2026-12-18), and
  `examples/battery/peak_at_risk_alert_automation.yml` notifies the phone (a sauna
  is not shed; at most once an hour, and again at hh:00:30 while the risk lasts
  into the new hour, for which the heat pump is turned off again; only while the
  guard's `updated` is under 2 minutes old, so a frozen guard does not warn every
  hour). `grid_kw` comes from the phases, or the inverter's meter while they
  are silent. A home without the fuse part (no `main_fuse` or no phase sensors) has
  no `grid_kw` or `house_a`, so no `peak_at_risk`, no heat pump shedding and no car
  cap: the peak limit then only caps the battery. The hour's risk state
  (`peak_heat_pump_off`, the excess sum, the battery-short timer) is in memory only:
  a restart in an hour at risk turns the heat pump and the plan's car floor back on
  until the risk is seen again.
- Limits: in the last minutes the limit can swing to 0 after a heavy start (right
  while the battery can cover). Charges on the mean of several peaks or one per day
  are approximate (`planned_kw` is a mean, not a per-hour threshold); exact for
  Tekniska verken. Export peaks are not guarded. Without a plan early in the month the
  reached peak is low (but no limit before the period's first hour is known), so the
  guard then holds the import near that low peak.
- The parents: phases `sensor.l{1,2,3}_aktiv_effekt_uttag_momentan_effekt` /
  `_inmatning_` (HAN, kW), inverter `sensor.solis_s6_solis_ac_grid_port_power` (W,
  negative while charging) and `sensor.solis_s6_eh3p_grid_power_net` (W), car `sensor.garaget_current_phase_{1,2,3}`, setting
  `number.garaget_charger_max_current` (the installation's available current is
  unavailable to their account).
- Kidde: no HAN port; the phases are the Solis meter's (`meter_active_power_{a,b,c}`,
  negative on import), flipped by template sensors `sensor.grid_import_l{1,2,3}`. Both
  inverters are on the 35 A side, so the circuit load per phase
  (`sensor.car_circuit_load_l{1,2,3}`) = import + the hybrid's output on the phase
  (`ac_grid_port_active_power_phase_*`) + the second inverter / 3. Nothing measures
  the second inverter (19 kWp): estimated as 2 × the hybrid's PV, or the export the
  meter sees beyond the hybrid if higher. The hourly means Apr-Sep 2026 put it at 1.2-1.4
  × at midday (a lower bound: what the house uses is not seen); too high only slows
  the car in sun, too low risks the fuse. The car's current is the Easee's power / 690
  (`sensor.easee_current_a`), its setting `sensor.1_dynamic_charger_limit`, applied by
  the "Follow car charging action" automation from `ev_current_a`.
