"""
Where code runs, and the names it has there: THE one table (#503, #504).

Code a person writes runs in a few places, each with its own names. A name that doesn't exist in a place gives an
error naming the names it has and where that name works (name_error), from this table, which reads the frame
helpers from the rule engine's own source and the console's names from its reference, so the words can't drift
from the code.

    PLACES      {place: what it is, in the page's words}
    names(p)    the names code has in place p (sorted)
    where(n)    the places name n works in, in words
    name_error(place, error, own)   an error text, with the place's names when it is a NameError
"""

from __future__ import annotations

import re

PLACES = {
    "console": "the Console, a scheduled job and a dashboard's function tile",
    "rule_window": "a rule on a window of recent data (Alarms, or a rule-shaped calculation in that form)",
    "rule_frame": "a rule on the whole period (frame: Alarms, or a rule-shaped calculation)",
    "series": "a computed point or KPI calculation (series, kpi) and its test",
}
RULES = ("rule_window", "rule_frame")


def _frame_helpers() -> tuple[str, ...]:
    """The helpers a frame rule's code has: the public functions alarms.FRAME_HELPERS defines (read from it)."""
    from baler.single import alarms

    return tuple(sorted(set(re.findall(r"^def ([a-z]\w*)\(", alarms.FRAME_HELPERS, re.MULTILINE))))


def _console() -> tuple[str, ...]:
    from baler.single import console_ref

    return tuple(n for n in console_ref.NAMES if n != "fn")


def table() -> dict[str, frozenset]:
    """{name: the places it works in}, for every name whose places differ (pd and np work everywhere)."""
    out: dict[str, set] = {}

    def add(names, *places):
        for n in names:
            out.setdefault(n, set()).update(places)
    add(_console(), "console", *RULES)
    # saved functions and held work everywhere (#504); in a computed point a saved function is defined again with
    # that place's names as its globals (calc_engine._CALC)
    add(("fn", "held"), *PLACES)
    add(("points", "his"), *RULES)
    add(("latest", "window_start"), "rule_window")
    add(("raw",), "rule_frame")
    add(_frame_helpers(), "rule_frame")
    add(("rise_days",), "series")
    return {k: frozenset(v) for k, v in out.items()}


# Where a name does not work although its place has it, and why (the code's reason): shown with the table
NOT_THERE = {
    "fn": "The health and safety check runs a rule offline, on a made-up site with no saved functions "
          "(health_safety: no data call and nothing saved reaches it), so a rule that calls fn is undecided there.",
}


EVERYWHERE = ("pd", "np")

# The examples the Calculations form shows for each shape (GET /calcs/hints): each one runs in its shape as it
# stands, on an estate with air handlers (tests/test_single_rule_authoring.py tests and saves every one).
HINTS = {
    "series": {
        "targets": "ahu and equip",
        "inputs": "dat = discharge and air and temp and sensor\nsp = discharge and air and temp and sp",
        "expr": "(dat - sp) * gain",
        "params": '{"gain": {"type": "number", "default": 1}}',
    },
    "kpi": {
        "targets": "ahu and equip",
        "inputs": "dat = discharge and air and temp and sensor",
        "expr": "(dat > limit).astype(float) * 100",
        "params": '{"limit": {"type": "number", "unit": "°F", "default": 70}}',
        "interval": "1day", "fold": "mean", "unit": "%",
    },
    "periods": {
        "targets": "discharge and air and temp and sensor and equipRef->ahu",
        "expr": "held(his > sib('discharge and air and temp and sp') + band, 30)",
        "params": '{"band": {"type": "number", "unit": "°F", "default": 5}}',
        "unit": "°F",
    },
}


def names(place: str) -> list[str]:
    # each name once (pd and np are in the console's names as well as everywhere)
    return list(dict.fromkeys(sorted([n for n, ps in table().items() if place in ps] + list(EVERYWHERE))))


def where(name: str) -> list[str]:
    return [PLACES[p] for p in PLACES if p in table().get(name, ())]


_NAME = re.compile(r"NameError: name '(\w+)' is not defined")


def name_error(place: str, error: str | None, own: dict | None = None) -> str:
    """`error` as the page says it: a NameError in `place` names what the code there has (`own`: {"inputs": [...],
    "parameters": [...]}, the calc's or rule's own names) and, for a name that works elsewhere, where."""
    text = str(error or "failed")
    m = _NAME.search(text)
    if not m or place not in PLACES:
        return text
    bad = m.group(1)
    own = own or {}
    mine = []
    for k in ("inputs", "parameters"):
        if own.get(k):
            mine.append(f"its {k} ({', '.join(sorted(own[k]))})")
    hint = ""
    if place in RULES:
        hint = (" A rule has no named inputs: it reads its own points as his, and another point of the same unit "
                "with sib('<filter>')" + (" (frame form)" if place == "rule_window" else "") + ".")
    elsewhere = [p for p in where(bad) if p != PLACES[place]]
    return (f"{text}. In {PLACES[place]} the names are: " + "; ".join(mine + [", ".join(names(place))]) + "."
            + (f" {bad} works in {' and in '.join(elsewhere)}." if elsewhere else "") + hint)
