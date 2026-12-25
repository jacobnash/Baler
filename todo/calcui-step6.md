# Calculations step 6: the UI (notes)

What step 6 built and what it decided where the design left it open. The design is `calculations-design.md`
item 3, A (mute), B–F and H.

## The area

- **Calculations** is a tab for every role, with three views: Computed points (series), KPIs, Rules and faults
  (periods). They share one editor (`static/calcs.js`), opened from any view's list.
- The editor: name, targets, inputs (one a line: `name = filter`, `@ref`, `calc:<id>`, or JSON), expression,
  interval, fold, unit, decimals, parameters (JSON), and for a KPI its roll-up, better, goal, band and partial rule.
  Fields it doesn't show are kept from the current definition.
- **Test** is `POST /calcs/test` (new): the expression over the last day or 7 days of one target, stored nowhere,
  drawn as a chart, or the error in words. A rule gives its sample run (`dry_run`).
- **Save** is `POST /calcs`. A failed sample offers "Save anyway" (override and a reason); a pending version in the
  way offers "Replace the pending version".
- **Versions**: each with its state and progress; Diff (series, KPI or periods), Accept, Reject, Roll back to. Each
  asks for a reason (required where the site requires one: `reason_required`).
- **Parameters**: the effective value of each parameter per target, with its source; admins set an override.
- **Explain**: for a sample (target and time), a KPI day, or a period. A KPI site's data status opens it in one click.
- **Runs** (`GET /calcs/<id>/runs`, new): the last 50, with their errors.
- **Roles, in the page as in the API**: viewers see each calc's state, targets, unit and versions, not its
  expression or parameters (the API already leaves them out); "New calc", the form and every action are admin
  only; operators also see parameters and diffs.
- The Rules and faults view lists the periods calcs and the rules not yet moved to calcs (still edited on the
  Alarms tab). Alarms and fault history stay on the Alarms tab. The rule form was not moved: existing e2e tests use
  it there, and moving it is a step of its own.

## A calc's state, in words (`calc_status.state`)

In this order, the first that holds:

| state | when | says |
|---|---|---|
| off | switched off | "switched off after failing; not computed since 14:02 UTC: <error>", or "switched off by a person" |
| failing | its last run failed (failures > 0) | "not computed since 14:02 UTC: <error>" (or "never computed: …") |
| suspect | its last run went over its time limit | "suspect: … tried once more after the other calcs" |
| waiting | nothing computed for a target yet | "not computed yet" |
| behind | a pass left it behind (`calcs.behind`) | "catching up: computed to 04:00 UTC, more on the next pass" |
| degraded | steps not computed (calc_failed errors) | "N step(s) not computed: <error>" |
| slow | it runs in the slow lane | "slow: a refresh takes over 5 s …" |
| ok | | "ok; last computed 14:02 UTC" |

Shown in each view's list (with a count of calcs not computing), on the editor, on the output point's page ("Computed
by S2 doubled (calc 5): …"), and through the KPI data status on the dashboard tiles, the KPI view and the Energy page.

## A KPI site on two axes (`calc_status.kpi_status`)

"The calc is failing" and "the site is outside its goal" are opposite situations: the first means there is no
trustworthy number (fix the calculation), the second a good number with bad news (fix the building). So each site
has two fields, each with its words, and they never share a mark or a colour.

### Data status (`data_status`, `data_says`): is there a trustworthy figure?

The first rule that holds:

| status | shape | when | the words start |
|---|---|---|---|
| failed | ✕ | a calc feeding the site was deleted | "the calc was deleted: <calc>" |
| failed | ✕ | a calc feeding the site is failing (for this site's target) or switched off | "the calc is failing: <calc>: <its state>" |
| failed | ✕ | every member refused (no value): it never computes until that is fixed | "not computed: its member was refused: <reason>" |
| waiting | ○ | a calc feeding it has not run for this target yet | "not run yet: <calc>: …" |
| waiting | ○ | no day counted in the range, and the calc is behind or suspect | "catching up for the first time: …" |
| failed | ✕ | no day counted, and days were left out (other than the day in progress): not computed | "not computed: every day in range was left out (…)" |
| waiting | ○ | no day counted otherwise (only the day in progress) | "no whole day in this range yet" |
| uncertain | ◐ | partial days left out (not the day in progress); partial days counted as they are; prorated days; a member refused; part not computed (degraded); stale (behind its refresh, or suspect) | the list |
| good | ● | none of the above | "computed on full data: every day in range counted" |

- Neutral colours (greys, a dark fill for failed; dashed and dotted borders for uncertain and waiting), never the
  goal's red, amber and green; the shape and the word carry it, so it reads without colour.
- "Low coverage" is the partial days: a day under `min_coverage` is partial, left out or counted as it is.
- A KPI calc that has never run has no KPI point yet; `/kpis` lists it anyway (`not_run: true`), each site it
  binds waiting (an equip target counts under its siteRef, one row per site).
- Each status is a button to Explain: the site's first calc, its target, and the last day in the range that isn't
  in progress, at local noon (`#calcs/explain?calc=&target=&at=&day=`). For failed, Explain shows the error.

### Goal result (`goal_result`, `goal_says`): within, near or outside

- Only when the data status is good or uncertain. Failed or waiting: `goal_result` is null, the row's `status` is
  cleared (`status_reason` "not judged: failed"), and nothing says within, near or outside.
- An uncertain site keeps its goal result: S1 "◐ uncertain" beside "outside".
- Shown as a red/amber/green band beside the value, and as the value's own colour in the KPI view. The words:
  "outside its goal: 72.0 against a goal of 40 ± 25"; no goal: "no goal set".
- The portfolio's own goal result is cleared while any site is failed or waiting.

### The roll-up (`portfolio.says`, `by_data_status`, `by_goal_result`)

"3 of 20 sites not computed (2 failed, 1 waiting); of the 17 computed (2 of them uncertain), 2 outside goal,
1 near, 13 within, 1 with no goal result". Every computed site is counted on the goal axis, so none is implied
within: "with no goal result" (`by_goal_result.none`) is a computed site with no goal, no value to judge, or members
that disagree. "all within goal" only when every computed site is within; nothing about goals when none has a result.

### Where they show

- KPI view (Calculations, KPIs): per KPI a head row with its roll-up, then a row per site: value (in its goal's
  colour), data status, goal result, and the words of each. Filter by data status and by goal result ("no goal
  result" too), each on its own; sort by site, by data status (failed, waiting, uncertain, good) or by goal result
  (outside, near, within, none).
- Dashboard KPI tiles: the roll-up, Site / Value / Data / Goal, and the sites not good in words. (No sort or filter
  on tiles.)
- Energy page, KPIs: the portfolio's goal and roll-up, and each site's data status then goal result.
- Text and HTML reports: the roll-up; the text writes "S1: 216 [◐ uncertain] (outside)"; the HTML table has Data
  and Goal columns.
- The combined `mark`/`says` fields are gone (nothing outside this UI read them).

## The node over its capacity

- Every budgeted pass of the engine (the fast lane, `budget_s`) is a row in `calc_passes`: when, the lane, the
  budget, how long it took, how many calcs ran and how many it deferred (`{"deferred": True}` in `tick()`). The last
  200 are kept. The ordering code is not touched.
- **Full** while each of the last 3 budgeted passes deferred some calc. One pass that fits ends it.
- The Calculations area and the Jobs page say it once (`GET /calcs/capacity`): "Calculations are 37 behind because
  this node is full: each pass runs out of time (30 s) before every calc has had its turn. …". There is no home or
  status page; Jobs is the nearest.

## Mute (A)

- `POST /periods/<id>/mute {reason, until}` (operator): an open period (an alarm row). The reason is required; the
  end is in the future and at most 30 days ahead. Muting a muted period renews it, with the new reason.
- It ends on its own: a mute is in force only while `until` is ahead, so nothing has to run for it to end. The notify
  dispatcher's sweep marks it ended and audits it ("the clock").
- While muted: not notified (open or escalation). When it ends and the fault is still open: a fault never notified
  is sent as it would have been; one notified before is sent once more, "Still open after its mute ended".
- The audit is the write audit: `write_audit` rows with `via = 'mute'` (mute, mute-renewed, mute-ended) against the
  period's point, so they show beside that point's writes. `GET /writes/audit?via=mute` lists them; the Alarms tab
  shows them under "Mute audit".
- The Alarms tab: a Mute (or Renew mute) button on each open fault, the count of muted faults with who muted each
  and until when, and the muted fault marked in fault history.

## The simple case (H)

- On an equip's page (admins): "New computed point". The equip's points are offered by short name (from `dis`, less
  the equip's name). One line of expression and a unit; "Preview 7 days" is `/calcs/test` over 7 days, drawn, nothing
  stored; Save makes a series calc with target `id==@<equip>` and the named points as `@ref` inputs. The engine
  backfills it on its next pass.
- Then "Use on every similar equip": the targets are the equip's markers, each input its point's markers, with "fits
  N equips here" from `/calcs/bind`; "Make it a calc for all of them" saves that as a new version of the calc.

## Left out

- A periods calc's cost shown apart while muted (design A): the fault row is marked muted; its cost is not split.
- Moving the rule form from Alarms into Calculations.
- "Make a calc from this" on untracked derived points: they are listed; the console code that made them isn't
  stored with them.
- Opening the new point straight after a simple-case save: the point exists only after the first pass.

## After review

- A calc failing for one target marks only that target's site failed (calc_failed per target, current version).
- `sum` as fold or KPI rollup is refused for an absolute temperature (declared or inferred); Δ°F adds. A
  temperature KPI with no rollup given averages its sites.
- GET /calcs/{n}/audit hides expr and params from viewers, as the other calc routes do.
- "Still open" after a mute is keyed on the latest ended mute: sent once however many ended before a dispatch.
- The capacity message names the lane it judges; a pass with nothing deferred after one with nothing deferred
  writes no calc_passes row.
- A fault row is "muted" only when one of its open periods is (period ids, not rule and point).
- A mute renewal records the mute it replaced as `before` in the write audit.
