"""#533: one page per unit with its past faults and repairs, newest first, with what the technician found and did
and whether it held; a repeat fault says how often it came and the most days in a row it was on. Read from what the
findings store (GET /findings/by-unit), scoped as findings are."""

from __future__ import annotations

import pytest
from test_single_findings import (  # noqa: F401 - fixtures
    EQ,
    NOW,
    OPERATOR,
    PW,
    SITE,
    D,
    H,
    alarm,
    app,
    only,
    served,
    write,
)

requests = pytest.importorskip("requests")

from baler import haystack_api as ha
from baler.scope import EVERYTHING
from baler.single import findings as fx

AHU1 = ("alpha.ahu1.hv", "alpha.ahu1.dat", "alpha.ahu1.datsp", "alpha.ahu1.cv")


@pytest.fixture(autouse=True)
def _readings(app):  # noqa: F811 - fixtures
    """AHU-1's readings over the days these faults are on (a period is judged on readings, fault_validity)."""
    for p in AHU1:
        write(app, p, NOW - 11 * D, NOW - 3 * D)


def _ref(equip):
    return "@" + ha.uri_to_ref(EQ[equip])


def _fixed_then_back(app):  # noqa: F811 - fixtures
    """AHU-1: a fault, repaired; it came back, and was repaired again."""
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 10 * D, NOW - 10 * D + 2 * H)
    fx.sync(app, NOW - 10 * D + 3 * H)
    fid = only(app, subject=EQ["alpha.ahu1"])["id"]
    fx.act(app, fid, "fixed", {"found": "heating valve stuck at 40%", "done": "replaced the actuator"}, OPERATOR,
           now=NOW - 9 * D)
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 3 * D, NOW - 3 * D + H)
    fx.sync(app, NOW - 3 * D + 2 * H)
    assert fx.load(app, fid)["state"] == "recurred"
    fx.act(app, fid, "fixed", {"done": "retuned the heating loop"}, OPERATOR, now=NOW - 2 * D)
    return fid


def test_a_units_page_lists_its_faults_and_repairs_newest_first_with_what_was_found_and_done(app):  # noqa: F811
    fid = _fixed_then_back(app)
    got = fx.unit_past(app, EVERYTHING, _ref("alpha.ahu1"), NOW)
    assert got["dis"] == "AHU-1" and got["equip"] == EQ["alpha.ahu1"]
    ents = got["entries"]
    assert [e["kind"] for e in ents] == ["repair", "fault", "repair", "fault"], ents
    assert [e["at"] for e in ents] == sorted((e["at"] for e in ents), reverse=True)
    last, _back, first, _fault = ents
    assert last["says"] == [["What was done", "retuned the heating loop"]] and last["held"] is None
    assert last["held_words"] == "Not confirmed yet" and last["by"] == "Olive Operator"
    assert first["says"] == [["What was found", "heating valve stuck at 40%"], ["What was done", "replaced the actuator"]]
    assert first["held"] is False and first["held_words"].startswith("Came back 2026-12-20 ")
    assert all(e["finding"] == fid and e["ref"] == "F-1" and e["at_local"].endswith(("EST", "EDT")) for e in ents)
    # another unit's findings are not this one's
    assert fx.unit_past(app, EVERYTHING, _ref("alpha.ahu2"), NOW)["entries"] == []


def test_a_repair_confirmed_held_says_so(app):  # noqa: F811 - fixtures
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 10 * D, NOW - 10 * D + 2 * H)
    fx.sync(app, NOW - 10 * D + 3 * H)
    fid = only(app, subject=EQ["alpha.ahu1"])["id"]
    fx.act(app, fid, "fixed", {"done": "replaced the actuator"}, OPERATOR, now=NOW - 9 * D)
    with app.pool.connection() as conn:  # confirmed, as the verify step records it
        fx.event(conn, fid, OPERATOR, "verified", "fixed", "verified", now=NOW - D)
    (rep,) = [e for e in fx.unit_past(app, EVERYTHING, _ref("alpha.ahu1"), NOW)["entries"] if e["kind"] == "repair"]
    assert rep["held"] is True and rep["held_words"].startswith("Held: confirmed 2026-12-22 ")


def test_a_repeat_fault_says_how_often_and_how_many_days_in_a_row(app):  # noqa: F811 - fixtures
    # on three days: two in a row, a day off, then one more (Toronto noon each day)
    for day in (6, 5, 3):
        alarm(app, "r-hc", "alpha.ahu1.hv", NOW - day * D, NOW - day * D + H)
        fx.sync(app, NOW - day * D + 2 * H)
    (f,) = fx.unit_past(app, EVERYTHING, _ref("alpha.ahu1"), NOW)["faults"]
    assert (f["count"], f["days"], f["days_in_a_row"], f["repeat"]) == (3, 3, 2, True), f
    assert f["words"] == "3 times, 3.0 h; on 3 days, at most 2 in a row", f["words"]
    assert [e["kind"] for e in fx.unit_past(app, EVERYTHING, _ref("alpha.ahu1"), NOW)["entries"]] == ["fault"] * 3


def test_a_fault_across_midnight_counts_both_days_in_a_row():
    tz = "America/Toronto"
    start = NOW + 10 * H  # 22:00 in Toronto
    assert fx._fault_days([{"start": start, "end": start + 4 * H}], tz, NOW) == (2, 2)
    assert fx._fault_days([{"start": start, "end": None}], tz, start + 3 * D) == (4, 4)  # on now: up to today


def test_a_reader_limited_to_some_sites_sees_only_their_units_and_the_findings_they_could_open(app, served):  # noqa: F811
    base, h = served
    _fixed_then_back(app)
    alarm(app, "r-hc", "zulu.ahu1.dat", NOW - 5 * H)
    fx.sync(app, NOW)
    get = lambda who, equip: requests.get(f"{base}/findings/by-unit", params={"equip": equip}, headers=h[who],
                                          timeout=30)
    mine = get("operator", _ref("alpha.ahu1"))
    assert mine.status_code == 200 and len(mine.json()["faults"]) == 1, mine.text
    # another site's unit reads as one that doesn't exist, in the same words
    other, none = get("operator", _ref("zulu.ahu1")), get("operator", "@nothing.here")
    assert other.status_code == none.status_code == 404
    assert other.json()["error"].replace(_ref("zulu.ahu1"), "X") == none.json()["error"].replace("@nothing.here", "X")
    assert get("admin", _ref("zulu.ahu1")).json()["faults"][0]["ref"] == "F-1"
    # a unit they reach whose finding is on another site (a unit moved since): the unit, never that finding, nor
    # counted
    from baler.single import access

    alpha = (SITE["alpha"],)
    moved = access.SiteScope(prefixes=(), sites=alpha, members=access._members(app, alpha) | {EQ["zulu.ahu1"]})
    got = fx.unit_past(app, moved, _ref("zulu.ahu1"), NOW)
    assert got["faults"] == got["entries"] == [], got
    assert [f["ref"] for f in fx.unit_past(app, EVERYTHING, _ref("zulu.ahu1"), NOW)["faults"]] == ["F-1"]
    # a viewer reads it; without equip: said
    assert get("viewer", _ref("alpha.ahu1")).status_code == 200
    assert requests.get(f"{base}/findings/by-unit", headers=h["admin"], timeout=30).status_code == 400


def test_a_units_past_faults_and_repairs_in_a_browser(app, served):  # noqa: F811 - fixtures
    """tests/e2e/single_ui_unit_past.js"""
    import os
    import subprocess
    from pathlib import Path

    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    base, _h = served
    _fixed_then_back(app)
    script = Path(__file__).resolve().parent / "e2e" / "single_ui_unit_past.js"
    r = subprocess.run(["node", str(script)], env={**os.environ, "BASE": base, "PASS": PW},
                       capture_output=True, text=True, timeout=240, check=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 6, r.stdout
