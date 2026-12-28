"""#478: one function prices a fault for a period (faults.priced, fault history's summarize), and every surface reads
it. A finding's cost is its whole fault's, from its start (fault_dates) to its end or now, said with that period;
for the same period it is the dashboard's and fault history's figure to the cent. "Not costed" is said only for a
true reason, and says which: never "no fault hours in the window" for a fault with hours."""

from __future__ import annotations

import pytest
from test_single_findings import EQ, NOW, OPERATOR, D, H, alarm, app, only, uri  # noqa: F401 - fixtures
from test_single_findings_judgeable import ADMIN

from baler.single import dashboards, faults
from baler.single import findings as fx
from baler.single import findings_export as fe

RANGE_ALL = "2026-12-01..2026-12-23"  # the fault inside it, whole
RANGE_PART = "2026-12-14..2026-12-14"  # one local day of it (Toronto)


def _old_fault(app):  # noqa: F811 - fixtures
    """A fault that began ten days before NOW and ran two days (48 h at the rule's 2.00 an hour): older than the seven
    days a finding's cost used to be read over."""
    aid = alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 10 * D)
    with app.pool.connection() as conn:
        conn.execute("UPDATE alarms SET inputs_valid = 1 WHERE id = ?", (aid,))
    fx.sync(app, NOW - 10 * D + H)  # found an hour in: its creation snapshot is taken then
    with app.pool.connection() as conn:
        conn.execute("UPDATE alarms SET cleared_at = ? WHERE id = ?", (NOW - 8 * D, aid))
    fx.sync(app, NOW)
    return only(app, subject=EQ["alpha.ahu1"])


def _history_row(app, rng):  # noqa: F811 - fixtures
    h = faults.history(app, rng)
    [row] = [r for r in h["rows"] if r["rule_id"] == "r-hc" and r["equip"] == EQ["alpha.ahu1"]]
    return row, (h["start"], h["end"])


def test_a_finding_costs_its_whole_fault_with_its_period_never_no_fault_hours(app):  # noqa: F811 - fixtures
    f = _old_fault(app)
    c = f["cost"]
    assert c["costed"], c
    assert c["cost"] == 96.0 and c["hours"] == 48.0
    assert (c["period"]["start"], c["period"]["end"]) == (NOW - 10 * D, NOW - 8 * D)
    assert c["period"]["words"].startswith("from 2026-12-13") and " to 2026-12-15" in c["period"]["words"]
    assert c["text"].startswith("96.00 ") or c["text"].startswith("96.00 from"), c["text"]
    # its own page says the same (GET /findings/{n} reads the same function)
    assert fx.with_costs(app, [fx.public(app, fx.load(app, f["id"]), None, NOW, full=True)], NOW)[0]["cost"] == c
    # the creation snapshot froze the fault's cost as it was then (its first hour), worked out then, and kept apart
    snap = fx.snapshots(app, f["id"])[0]
    assert snap["cost"]["costed"] and snap["cost"]["cost"] == 2.0, snap["cost"]
    assert f["cost_as_captured"]["cost"] == 2.0
    # a snapshot taken now, more than seven days after the fault began: the whole fault, never "no fault hours"
    fx.act(app, f["id"], "recompute", {}, OPERATOR, now=NOW)
    snap = fx.snapshots(app, f["id"])[-1]
    assert snap["cost"]["costed"] and snap["cost"]["cost"] == 96.0, snap["cost"]
    assert any(a["what"] == "hours priced" and a["value"].startswith("48.000 h from") for a in snap["assumptions"])


@pytest.mark.parametrize("rng", [RANGE_ALL, RANGE_PART])
def test_for_one_period_finding_dashboard_fault_history_and_export_agree_to_the_cent(app, rng):  # noqa: F811 - fixtures
    f = _old_fault(app)
    row, (a, b) = _history_row(app, rng)
    tile = dashboards._faults_tile(app, None, None, rng)
    [trow] = [r for r in tile["rows"] if r["rule"] == row["rule"] and r["equip_dis"] == row["equip_dis"]]
    mine = fx.costs(app, [f], NOW, period=(a, b))[0]
    assert mine["costed"] and mine["cost"] == row["cost"] == trow["cost"], (mine, row, trow)
    assert mine["hours"] == row["hours"]
    if rng == RANGE_ALL:  # the whole fault inside the range: the finding's own figure is the same
        assert f["cost"]["cost"] == row["cost"] == 96.0
        m = fe.model(app, ADMIN, None, "all", NOW)
        [er] = [r for r in m["rows"] if r["full"]["id"] == f["id"]]
        cells = dict(zip([n for n, _w in fe.COLUMNS], er["cells"]))
        assert "= 96.00" in cells["Cost formula"], cells["Cost formula"]
        assert "from 2026-12-13" in cells["Estimated cost per day"], cells["Estimated cost per day"]
    else:  # a part of it: the finding's figure for that period, never its whole one
        assert 0 < row["cost"] < 96.0 and row["hours"] < 48


def test_not_costed_says_which_true_reason(app):  # noqa: F811 - fixtures
    """No cost model, no tariff, not an energy fault: each said; a comfort finding carries none, by its class."""
    with app.pool.connection() as conn:
        conn.execute("UPDATE rules SET cost_per_hour = NULL, pack_rule = NULL WHERE id = 'r-hc'")
    f = _old_fault(app)
    assert not f["cost"]["costed"]
    assert f["cost"]["why"].startswith("no cost model for this rule"), f["cost"]
    with app.pool.connection() as conn:
        conn.execute("UPDATE rules SET pack_rule = 'ahu_heat_cool' WHERE id = 'r-hc'")
    f = only(app, subject=EQ["alpha.ahu1"])
    assert f["cost"]["why"].startswith("no tariff for this site"), f["cost"]
    for x in fx.listing(app, fx_everything(), state="all", now=NOW):
        assert "no fault hours" not in str(x["cost"]), x["cost"]


def fx_everything():
    from baler.scope import EVERYTHING

    return EVERYTHING


def test_a_list_is_priced_in_one_read_of_the_alarms(app, monkeypatch):  # noqa: F811 - fixtures
    """Cost for a list from the stored periods in a few queries, not one per finding."""
    for p in ("alpha.ahu1.hv", "alpha.ahu2.dat", "zulu.ahu1.dat"):
        alarm(app, "r-hc", p, NOW - 10 * D)
    with app.pool.connection() as conn:
        conn.execute("UPDATE alarms SET inputs_valid = 1")
    fx.sync(app, NOW - 10 * D + H)
    with app.pool.connection() as conn:
        conn.execute("UPDATE alarms SET cleared_at = ?", (NOW - 9 * D,))
    fx.sync(app, NOW)
    calls = []
    real = faults.summarize
    monkeypatch.setattr(faults, "summarize", lambda *a, **k: calls.append(1) or real(*a, **k))
    got = fx.listing(app, fx_everything(), state="all", now=NOW)
    assert len([x for x in got if x["cost"].get("costed")]) == 3
    assert len(calls) == 1
