"""The console's function reference: every name console code sees, with a line on what it does, an example
and the Axon it stands in for. The one list: the worker (baler.single.runner) exposes exactly these names,
`help()` prints from it, and the Console's Function reference panel shows it (GET /script/reference).
tests/test_single_console_help.py runs every example on test data.

Each entry: name, call (how it's called), axon (the SkySpark/Axon function it replaces, or None), summary
(one line), example (console code), writes (True when the example writes data: the panel says so).
RULE_REFERENCE lists the functions only a rule's code has, in the same shape with an example in rule code.
tests/test_single_rule_reference.py checks both against the real functions: every one is described, and every
default stated is the function's own.
"""

from __future__ import annotations

REFERENCE: list[dict] = [
    {"name": "read_all", "call": "read_all(filter)", "axon": "readAll",
     "summary": "Records matching a Haystack filter (one quoted string), as a DataFrame: id and dis first, "
                "markers as True.",
     "example": "read_all('ahu and equip')"},
    {"name": "read", "call": "read(filter)", "axon": "read",
     "summary": "The first record matching a Haystack filter, as a dict (None if none).",
     "example": "read('site')"},
    {"name": "his_read", "call": "his_read(points, start, end=None)", "axon": "hisRead",
     "summary": "History as a wide DataFrame: a row per timestamp, a column per point; start is a date, a span "
                "word (today, yesterday, pastWeek, 2026-06) or a datetime.",
     "example": "his_read(read_all('air and temp and sensor and equipRef->ahu'), 'yesterday')"},
    {"name": "rollup", "call": "rollup(df, interval='1h', fold='mean')", "axon": "hisRollup",
     "summary": "Resample history to an interval with a fold: mean, min, max, sum, count, first, last.",
     "example": "rollup(his_read(read_all('air and temp and sensor and equipRef->ahu'), 'pastWeek'), '1D', 'max')"},
    {"name": "convert", "call": "convert(x, to, frm=None)", "axon": "to",
     "summary": "Values in another unit (degC, °F, kW, ...), read-time only: stored history and units are left "
                "as they are. History from his_read knows its units; a plain number needs frm.",
     "example": "convert(his_read(read_all('air and temp and sensor and equipRef->ahu'), 'yesterday'), 'degC')"},
    {"name": "his_write", "call": "his_write(point, series, unit=None)", "axon": "hisWrite",
     "summary": "Write a Series into an existing point's history; returns the rows written.",
     "example": "s = his_read(read('discharge and air and temp and sensor'), 'yesterday')\n"
                "p = derive_once('Example copy of DAT', s, unit='°F')\n"
                "his_write(p, s)",
     "writes": True},
    {"name": "last_before", "call": "last_before(points, t)", "axon": None,
     "summary": "Each point's last reading time before t, or None (for points that report rarely).",
     "example": "last_before(read_all('air and temp and sensor and equipRef->ahu')['id'].tolist(), "
                "pd.Timestamp.now(tz='UTC'))"},
    {"name": "value_before", "call": "value_before(points, t)", "axon": None,
     "summary": "Each point's last reading before t, as (time, value), or None.",
     "example": "value_before(read_all('air and temp and sensor and equipRef->ahu')['id'].tolist(), "
                "pd.Timestamp.now(tz='UTC'))"},
    {"name": "samples_before", "call": "samples_before(points, t, n)", "axon": None,
     "summary": "Each point's last n readings before t, oldest first, as {id: [(epoch ms, value)]}, however long "
                "ago: what a rule's validity measures a point's usual gap from.",
     "example": "samples_before(read_all('air and temp and sensor and equipRef->ahu')['id'].tolist(), "
                "pd.Timestamp.now(tz='UTC'), 5)"},
    {"name": "derive", "call": "derive(name, expr, equip=..., inputs={...}, unit=None)", "axon": None,
     "summary": "A computed point for one equip or site; with an expression and inputs it is a calc that keeps "
                "itself up to date (SkySpark: a computed history).",
     "example": "e = read('ahu and equip')\n"
                "derive('Example DAT spread', 'dat - sp', equip=e, unit='Δ°F',\n"
                "       inputs={'dat': 'discharge and air and temp and sensor', "
                "'sp': 'discharge and air and temp and sp'})",
     "writes": True},
    {"name": "derive_once", "call": "derive_once(name, series, unit=None, equip=None)", "axon": None,
     "summary": "Write a Series once as the history of a snapshot point called name; returns its id.",
     "example": "derive_once('Example snapshot', his_read(read('discharge and air and temp and sensor'), "
                "'yesterday'), unit='°F')",
     "writes": True},
    {"name": "kpi", "call": "kpi(name, expr_or_series, site=..., unit=None, inputs=None)", "axon": None,
     "summary": "A daily KPI point per site (tagged kpi), for the dashboards' KPI tiles.",
     "example": "s = read('site')\nkpi('Example daily kWh', 'kwh', site=s, unit='kWh', inputs={'kwh': {'energy': 'daily'}})",
     "writes": True},
    {"name": "energy", "call": "energy(range='pastMonth', sites=None)", "axon": None,
     "summary": "The Energy page's figures per site (kwh, daily, peak_kw, cost, ...), by the same program.",
     "example": "energy('pastMonth')"},
    {"name": "energy_daily", "call": "energy_daily(site, range='pastYear')", "axon": None,
     "summary": "A site's kWh per whole local day, as the Energy page has it (partial days left out).",
     "example": "energy_daily(read('site'), 'pastMonth')"},
    {"name": "degree_days", "call": "degree_days(temps, base=None, kind='heating', unit=None, country=None)", "axon": None,
     "summary": "Daily heating or cooling degree days from a temperature Series. There is no default base: give "
                "base=, or country= (US, GB) with unit= (the temperatures' unit), or it refuses to run.",
     "example": "oat = his_read(read('outside and air and temp and sensor'), 'pastWeek')\n"
                "degree_days(oat, base=65, kind='heating')"},
    {"name": "hunting", "call": "hunting(point, start='pastWeek', end=None)", "axon": None,
     "summary": "Is this control loop hunting? Episodes with period and amplitude, or why the trend can't tell.",
     "example": "hunting(read('discharge and air and temp and sensor'), 'pastWeek')"},
    {"name": "short_cycling", "call": "short_cycling(point, start='pastWeek', end=None)", "axon": None,
     "summary": "Is this equipment short cycling? Starts per hour and typical on/off times, or why the trend "
                "can't tell.",
     "example": "short_cycling(read('fan and run and sensor'), 'pastWeek')"},
    {"name": "held", "call": "held(cond, minutes)", "axon": None,
     "summary": "True where cond (true/false on a time index) has been true without a break for at least minutes; "
                "unknown counts as false. The same in rules and computed points.",
     "example": "t = pd.date_range('2026-06-01', periods=4, freq='15min', tz='UTC')\n"
                "held(pd.Series([True, True, True, False], index=t), 30)",
     "rule_example": "held(his > 80, 30)"},
    {"name": "fn", "call": "fn.<name>(...)", "axon": None,
     "summary": "Saved functions (Save as function), called as fn.name(...); Axon calls a func record by name.",
     "example": "[n for n in dir(fn) if not n.startswith('_')]"},
    {"name": "help", "call": "help(x=None)", "axon": None,
     "summary": "This list, or one function's description, example and Axon name: help(his_read).",
     "example": "help(his_read)"},
    {"name": "pd", "call": "pd", "axon": None,
     "summary": "pandas, for anything on DataFrames and Series.",
     "example": "pd.Timestamp('2026-06-01', tz='America/New_York')"},
    {"name": "np", "call": "np", "axon": None,
     "summary": "numpy.",
     "example": "np.nanmean([1.0, 2.0, np.nan])"},
]

# The functions a rule's code has and the console does not (the helpers alarms.FRAME_HELPERS defines), each with
# what it does and an example: rule code, on a point with history (`his`). Not console names (NAMES stays the
# console's), but help('sib') and the reference find them; held is above, with a rule_example.
RULE_REFERENCE: list[dict] = [
    {"name": "sib", "call": "sib(filter)", "axon": None, "rule": True,
     "summary": "The same equip's point matching a filter, lined up with his: another point of the same unit to "
                "compare with, such as a setpoint. Unknown where the equip has none or its reading is not valid.",
     "example": "his > sib('discharge and air and temp and sp') + 5"},
    {"name": "upstream", "call": "upstream(filter)", "axon": None, "rule": True,
     "summary": "The point matching a filter on the equip that supplies this point's equip with air (a VAV's air "
                "handler), lined up with his.",
     "example": "his > upstream('discharge and air and temp and sensor') + 5"},
    {"name": "site_oat", "call": "site_oat()", "axon": None, "rule": True,
     "summary": "Outside air temperature for each point's site: an outside air sensor, else the site's weather.",
     "example": "his - site_oat() > 40"},
    {"name": "running", "call": "running(filter, air=False)", "axon": None, "rule": True,
     "summary": "True where the run status matching a filter reads on: the equip's own, or with air=True its air "
                "handler's. Unknown (no such point, or no valid reading) is false, and the point shows as not "
                "judged there.",
     "example": "(his > 80) & running('discharge and air and fan and run and sensor')"},
    {"name": "occupied", "call": "occupied()", "axon": None, "rule": True,
     "summary": "True where the equip is occupied: its occupancy sensor, else its air handler running. False on "
                "the site calendar's closed days and where neither is known.",
     "example": "(his > 75) & occupied()"},
    {"name": "local_hour", "call": "local_hour()", "axon": None, "rule": True,
     "summary": "Each row's hour of the day (0 to 23), in each point's own time zone.",
     "example": "(his > 75) & local_hour().lt(5)"},
    {"name": "covered", "call": "covered(days)", "axon": None, "rule": True,
     "summary": "True where the point already has that many days of stored history before the row, so a rule "
                "that compares with the past gives no verdict while its window fills.",
     "example": "his.gt(1.2 * raw.shift(1).rolling('7D').max()) & covered(7)"},
    {"name": "stale", "call": "stale(minutes)", "axon": None, "rule": True,
     "summary": "True where a point has no stored reading in the last minutes. For a source that delivers in "
                "batches, make minutes longer than its batch interval.",
     "example": "stale(120)"},
    {"name": "silent", "call": "silent(minutes=None, factor=None, q=None)", "axon": None, "rule": True,
     "summary": "True where a point's own reading is no longer valid: no reading for longer than its usual gap "
                "allows. minutes sets the smallest wait, factor the multiple of the usual gap; q is not used.",
     "example": "silent(30)"},
    {"name": "reversals", "call": "reversals(minutes, deadband=1.0)", "axon": None, "rule": True,
     "summary": "How many times the value changed direction by more than deadband in the last minutes.",
     "example": "reversals(60, 2) > 6"},
    {"name": "changes", "call": "changes(minutes)", "axon": None, "rule": True,
     "summary": "How many times an on/off point changed state in the last minutes.",
     "example": "changes(60) > 4"},
    {"name": "hunting_frame", "call": "hunting_frame(deadband=None, setpoint=None, outputs=())", "axon": None,
     "rule": True,
     "summary": "Each point's hunting episodes, worded. Give setpoint and the loop's outputs (filters on the same "
                "equip) to leave out swings the setpoint or a disturbance caused.",
     "example": "hunting_frame(setpoint='discharge and air and temp and sp')"},
    {"name": "short_cycles", "call": "short_cycles(min_on=600, min_off=300, per_hour=3, analog=False)",
     "axon": None, "rule": True,
     "summary": "Each point's short-cycling episodes from its equip's run status (seconds on and off; with "
                "analog=True, from kW or speed where there is no run status).",
     "example": "short_cycles(min_on=600, min_off=300)"},
    {"name": "ventilation_required", "call": "ventilation_required()", "axon": None, "rule": True,
     "summary": "True for points whose equip or site has airflow set by code (marked criticalVentilation, or a "
                "hospital, laboratory or surgical site), where running it is not waste.",
     "example": "held(his.gt(70) & ~ventilation_required(), 30)"},
]

NAMES: list[str] = [e["name"] for e in REFERENCE]
BY_NAME: dict[str, dict] = {e["name"]: e for e in [*RULE_REFERENCE, *REFERENCE]}


def find(word: str) -> dict | None:
    """An entry by its console name or its Axon name (help('hisRead'))."""
    return BY_NAME.get(word) or next((e for e in REFERENCE if e["axon"] == word), None)


def entry_text(e: dict) -> str:
    axon = f"  (Axon: {e['axon']})" if e["axon"] else ""
    ex = "\n".join("    " + line for line in e["example"].splitlines())
    where = "\n  Works in a rule's code, not in the console." if e.get("rule") else ""
    rule = ("\n  In a rule:\n" + "\n".join("    " + line for line in e["rule_example"].splitlines())
            if e.get("rule_example") else "")
    return (f"{e['call']}{axon}\n  {e['summary']}{where}\n  Example{' (writes data)' if e.get('writes') else ''}:\n{ex}"
            + rule)


def overview() -> str:
    width = max(len(n) for n in NAMES)
    lines = ["Console functions (with examples: the Function reference beside the editor, or help(name)):", ""]
    for e in REFERENCE:
        axon = f"  [Axon: {e['axon']}]" if e["axon"] else ""
        lines.append(f"  {e['name']:<{width}}  {e['summary']}{axon}")
    lines += ["", "In a rule's code (help('name') says more): " + ", ".join(e["name"] for e in RULE_REFERENCE) + ", held."]
    lines += ["", "Haystack filters go inside quotes: read_all('ahu and equip').",
              "The last expression is what is shown (or a variable called result)."]
    return "\n".join(lines)
