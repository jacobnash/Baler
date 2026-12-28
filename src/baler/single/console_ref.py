"""The console's function reference: every name console code sees, with a line on what it does, an example
and the Axon it stands in for. The one list: the worker (baler.single.runner) exposes exactly these names,
`help()` prints from it, and the Console's Function reference panel shows it (GET /script/reference).
tests/test_single_console_help.py runs every example on test data.

Each entry: name, call (how it's called), axon (the SkySpark/Axon function it replaces, or None), summary
(one line), example (console code), writes (True when the example writes data: the panel says so).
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
    {"name": "degree_days", "call": "degree_days(temps, base=18.0, kind='heating')", "axon": None,
     "summary": "Daily heating or cooling degree days from a temperature Series.",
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
                "held(pd.Series([True, True, True, False], index=t), 30)"},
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

NAMES: list[str] = [e["name"] for e in REFERENCE]
BY_NAME: dict[str, dict] = {e["name"]: e for e in REFERENCE}


def find(word: str) -> dict | None:
    """An entry by its console name or its Axon name (help('hisRead'))."""
    return BY_NAME.get(word) or next((e for e in REFERENCE if e["axon"] == word), None)


def entry_text(e: dict) -> str:
    axon = f"  (Axon: {e['axon']})" if e["axon"] else ""
    ex = "\n".join("    " + line for line in e["example"].splitlines())
    return f"{e['call']}{axon}\n  {e['summary']}\n  Example{' (writes data)' if e.get('writes') else ''}:\n{ex}"


def overview() -> str:
    width = max(len(n) for n in NAMES)
    lines = ["Console functions (with examples: the Function reference beside the editor, or help(name)):", ""]
    for e in REFERENCE:
        axon = f"  [Axon: {e['axon']}]" if e["axon"] else ""
        lines.append(f"  {e['name']:<{width}}  {e['summary']}{axon}")
    lines += ["", "Haystack filters go inside quotes: read_all('ahu and equip').",
              "The last expression is what is shown (or a variable called result)."]
    return "\n".join(lines)
