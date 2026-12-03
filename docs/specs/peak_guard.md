# Spec: a live peak guard

Drafted 2026-11-29, from the owner's Sunday sauna. Implemented 2026-11-29 (all three
changes; see `docs/main-fuse.md` "Peak guard" and `docs/battery-plan.md`); the deployed
follow script copies are not regenerated yet.

## Problem

The battery shaves peaks only to the import target the plan published
(`import_target_kw`), and that target is only as good as the plan's forecast. Load
the plan does not expect raises the month's power charge peak.

Seen on 2026-11-29: the day peak was 6.21 kW (22 Nov 06-07). The calendar's Bastu
ran 19:15-20:00, but the sauna came on at 19:49 and was still on after 20:00. The
plan expected about 1.3 kW from 20:00 and published a target of 9.66 kW. Only the
fuse guard limited the grid: phase B at 18.8 A against the 20 A main fuse gave
`grid_limit_kw` 8.9, and the owner's `follow_battery_action_dispatch.py` sent
`grid_import` 8900 W. Import was 8.8 kW at 20:00-20:05, heading for a new day peak
of about 9 kW (about 125 kr). A manual `discharge` slot at 20:03 stopped it.

Two weaknesses together:

1. **No live budget.** Nothing counts the hour's actual import against the peak
   between replans, and a replan only helps when the forecast knows about the load.
2. **Loose targets.** The optimizer caps each *quarter* at the searched level, but
   its cost counts only the *hourly mean* it plans (`peaks`, `after`). The search
   can therefore raise a level at no cost while the planned hours stay under the
   paid peak. That day the day level was 7.66 kW in every day quarter (9.66 later),
   against a 6.16 kW budget.

## Change 1: peak guard (the main change)

A live limit next to the fuse guard, published in the same sensor, so the follow
scripts take the lowest of it, the fuse limit and the plan's target, as they
already do for the fuse.

**Where:** `planner/fuse_guard.py` (glue) and a pure function next to `fuse.limits`
(in `fuse.py`, or a new `peak.py` if it grows). It runs in `update_guard`, which
runs on every meter update (about every 10 s).

**The limit, for the power charge whose period contains now (import charges only):**

- `budget_kwh` = the plan's `planned_kw` for that charge (`Plan.peaks`, which is at
  least `reached_kw`) − `PEAK_MARGIN_KW`, as kWh for one hour. Without a plan or an
  old one: `reached_kw` from the month's import history. When the plan deliberately
  raised the peak (car, cheap charging), the guard allows that raised peak.
- `imported_kwh` = the hour's import so far: the live energy counter
  (`grid_import_sensor`) now, minus its value at the start of the hour. The value at
  the hour's start is stored at the first reading of each hour (UTC hour,
  `timeline.hour_start`). After a restart mid-hour, take the started hour's import
  from the 5-minute statistics, as `battery_plan` already does for the plan. With a
  list of meters: the lowest, as in the history.
- `peak_limit_kw = max(budget_kwh − imported_kwh, 0) / hours left in the hour`, capped
  at the fuse limit: `grid_limit_kw = min(fuse limit, peak_limit_kw)`.
- Published as attribute `peak_limit_kw` with `peak_budget_kw` and `hour_import_kwh`,
  so a dashboard shows why the limit is what it is.
- Smoothing: `fuse.smooth` as for the grid limit (lowered at once, raised in steps),
  so homes without Remote Dispatch (peak shaving numbers written to flash) don't
  write every 10 s.

On 2026-11-29 this would have given about 6.2 kW from 20:00. The battery covers the
rest of the 9 kW in about a minute (the 20:03 slot ramped 6.6 → 1.4 kW in 7 min
through self-use; `grid_import` follows faster).

**Guard runs without a fuse too:** today `update_guard` stops when no fuse is
configured (`settings.fuse` is None). The peak guard should run whenever the tariff
has an import power charge, with the fuse part left out.

## Change 2: the follow script applies the guard in every state

`examples/battery/follow_battery_action.py` today applies a grid limit only when the
action has an import target (`grid_limit = None if target is None`). New:

- The limit is `min(import target, guard limit)` when there is a target, else the
  guard limit alone.
- `pause` without a target (`battery_hold`), and `pause` with a target above
  `HOLD_IMPORT_MAX`: send `grid_import` at the guard limit while the house is above
  it, with the same hysteresis as the daylight hold (`SHAVE_MIN_POWER`, back to
  `battery_hold` when the battery no longer covers anything).
- `discharge` (inverter self-use): nothing; the battery already covers up to its
  ~10 kW.
- `charge` from the plan: `import_limit_watts` caps the grid charging, but
  `battery_charge` never discharges, so while the house is above the limit (same
  hysteresis) send `grid_import` at it without grid charging, as the hold does.
- A manual `charge` slot: **open question for the owner**, since a manual charge
  may be meant to ignore cost. Default: also limited by the guard.
- Without DISPATCH: the same through the peak shaving numbers
  (`PEAK_SHAVING_HOLD`).
- Regenerate the deployed copies (owner's `follow_battery_action_dispatch.py`,
  Oscar's, the parents', Kidde's) from the repo version with their entity ids.

## Change 3: tighten the plan's published targets (smaller, optional)

With a live guard the loose targets matter much less. What still benefits is the
planned grid charging, which today may charge up to the loose level. Run once on the
chosen plan (at the end of `optimize`, next to the probe step), for each import power
charge and each quarter it covers:

- `budget = max(after − PEAK_MARGIN_KW, planned_hour)`, minus `history[hour]` when
  the hour started before the plan.
- `slack = max(budget − Σ planned import in that hour's plan quarters, 0)`.
- `targets[i] = min(targets[i], planned_q + slack)`, and the same for `peak_levels`.

The modes, SOC, imports and objective stay the same, so replay costs are identical.

## Tests

- Peak guard (pure function): the 2026-11-29 case (budget 6.16 kWh, 2.2 kWh imported
  by 20:15 gives (6.16 − 2.2) / 0.75 ≈ 5.3 kW); an hour already over budget gives 0;
  an hour with no import yet gives the budget; a plan that raised the peak gives the
  raised budget; the night period uses the night charge; no import power charge
  gives no limit; it combines with the fuse limit as the lower of the two.
- Glue: the counter at the hour's start is taken at the first reading of the hour
  and from the 5-minute statistics after a restart; a missing or old counter leaves
  the guard without a peak limit (the fuse part still works).
- Change 3: for every quarter, its target plus the hour's other planned import stays
  at or under the budget; a started hour subtracts its import; a quarter without a
  power charge is unchanged.

## Docs

- `docs/main-fuse.md`: rename or split into a "guards" doc (fuse and peak), with the
  attributes.
- `docs/battery-plan.md`: power charges paragraph: the plan's targets are not the
  only limit; the guard holds the hour to the planned peak live.
- `docs/architecture.md`: the guard's module and when it runs.

## Deploy and check

Owner's HA first (backup, copy the changed files and the regenerated follow script,
restart). On the next sauna Sunday, watch `peak_limit_kw`, the dispatch command and
the hour's import; the hour should end at or under the day peak with no slot.

## Known limits

- The last minutes of an hour: the limit can swing to 0 after a heavy start. That is
  right while the battery can cover; at the shutdown SOC the peak goes up anyway.
- Charges on the mean of several peaks or one peak per day (`peaks > 1`,
  `one_per_day`): `planned_kw` is a mean, not a per-hour threshold, so the guard is
  approximate there. Exact for Tekniska verken (one peak per period).
- Export peaks are not guarded (exporting less is done by `sell` itself).
- The inverter's reaction time (seconds with dispatch, longer through the peak
  shaving numbers) and the meter's 10-20 s updates leave a small overshoot;
  `PEAK_MARGIN_KW` covers part of it.
