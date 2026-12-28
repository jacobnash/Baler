"""Calculations step 6: what the page shows a person. A calc's state in words (a real failure, switched off,
behind), a KPI site's data status (failed, uncertain, good, waiting; where its Explain opens) and goal result apart, a node over its
capacity said once instead of every calc late, POST /calcs/test, the runs, and mute: a fault period muted by an
operator with a reason and an end, not notified until it ends on its own, audited beside the writes."""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

import test_single_kpis as K
from test_single_kpis import _kwh_here_are_hourly_use  # noqa: F401 - autouse: the fixture's kWh is hourly use, not a register

from baler.single import calc_engine, calc_status, calcs, kpis, mutes, notify
from baler.single import history as hist

WHO = K.WHO
U = K.U
FRAGILE = {"name": "Fragile", "targets": 'meter and dis=="S4.M"', "inputs": {"e": "elec and energy"}, "interval": "1h", "fold": "sum",
           "unit": "kWh", "expr": "e if e.max() < 100 else e.nope()"}


@pytest.fixture
def app(tmp_path):
    from baler.haystack_import import import_records
    from baler.single.app import App

    a = App(tmp_path / "data", graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in K.RECS], "site")
    K.write_history(a)
    yield a
    a.close()


def run(app, now=K.NOW):
    return calc_engine.tick(app, int(now.timestamp() * 1000))


def break_it(app, cid):
    """A late reading over 100 kWh: the next pass recomputes that hour and the expression raises."""
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(U + "s4.kwh", 500.0, (K.D0 + timedelta(hours=29)).astimezone(timezone.utc), "kWh")])
    run(app, K.NOW + timedelta(minutes=2))


# ------------------------------------------------------------------ a calc's state, in words

def test_a_calc_that_raises_says_not_computed_since_and_the_error(app):
    cid = calcs.save(app, FRAGILE, WHO)["id"]
    run(app)
    with app.pool.connection() as conn:
        assert calc_status.state(conn, cid)["state"] == "ok"
    break_it(app, cid)
    st = calcs.get(app, cid)["status"]
    assert st["state"] == "failing", st
    assert st["says"].startswith("not computed since ") and "AttributeError" in st["says"] and "nope" in st["says"]
    calcs.switch(app, cid, False, WHO, "testing")
    st = calcs.get(app, cid)["status"]
    assert st["state"] == "off" and "switched off after failing" in st["says"] and "nope" in st["says"]


def test_a_calc_switched_off_by_a_person_or_left_behind_says_so(app):
    cid = calcs.save(app, K.kpi_calc("K"), WHO)["id"]
    with app.pool.connection() as conn:
        assert calc_status.state(conn, cid)["says"].startswith("not computed yet")
    run(app)
    with app.pool.connection() as conn:
        conn.execute("UPDATE calcs SET behind = 1 WHERE id = ?", (cid,))
        st = calc_status.state(conn, cid)
    assert st["state"] == "behind" and st["says"].startswith("catching up: computed to ")
    calcs.switch(app, cid, False, WHO, "not needed")
    assert calcs.get(app, cid)["status"]["says"] == "switched off by a person"


# ------------------------------------------------------------------ a KPI's mark per site

def test_each_site_has_a_data_status_and_apart_from_it_a_goal_result(app):
    cid = calcs.save(app, K.kpi_calc("Daily kWh", kpi={"goal": {"value": 40, "band": 25}}), WHO)["id"]
    run(app)
    k = K.get(app, "Daily kWh")
    rows = {K.short(r["site"]): r for r in k["sites"]}
    assert {s: (r["data_status"], r["goal_result"]) for s, r in rows.items()} == {
        "s1": ("uncertain", "outside"), "s2": ("good", "within"), "s3": ("good", "near")}
    # an uncertain site still shows its goal result; the words say each axis apart
    assert rows["s1"]["data_says"] == "1 partial day left out" and rows["s1"]["goal_says"].startswith("outside its goal: 72")
    assert rows["s2"]["data_says"].startswith("computed on full data") and rows["s2"]["goal_says"].startswith("within its goal")
    assert "mark" not in rows["s1"] and "says" not in rows["s1"]  # the combined field is gone
    assert k["portfolio"]["says"] == "all 3 sites computed (1 of them uncertain), 1 outside goal, 1 near, 1 within"
    assert k["portfolio"]["by_data_status"] == {"failed": 0, "uncertain": 1, "good": 2, "waiting": 0}
    # one click from Explain: the site's last whole day, at its local noon
    ex = rows["s2"]["explain"]
    assert ex["calc"] == cid and ex["target"].endswith(":s2") and ex["day"] == "2026-06-04"
    assert datetime.fromtimestamp(ex["at"] / 1000, K.Z).hour == 12
    # the calc failing: every site failed, and none has a goal result, not even s1's "outside"
    with app.pool.connection() as conn:
        conn.execute("UPDATE calcs SET failures = 2, last_error = 'ZeroDivisionError: boom' WHERE id = ?", (cid,))
    k = K.get(app, "Daily kWh")
    rows = {K.short(r["site"]): r for r in k["sites"]}
    assert {(r["data_status"], r["goal_result"], r["status"]) for r in rows.values()} == {("failed", None, None)}
    assert rows["s1"]["data_says"].startswith("the calc is failing: Daily kWh: not computed since")
    assert re.search(r"since (\w+ \d+ )?\d\d:\d\d E[SD]T", rows["s1"]["data_says"])  # in the sites' zone (#407)
    assert rows["s1"]["goal_says"] == "not judged: there is no trustworthy figure"
    assert k["portfolio"]["says"] == "3 of 3 sites not computed (3 failed)" and k["portfolio"]["marks"] == {"not judged": 3}
    # behind its refresh with days computed: uncertain (stale), its goal result kept
    with app.pool.connection() as conn:
        conn.execute("UPDATE calcs SET failures = 0, last_error = NULL, behind = 1 WHERE id = ?", (cid,))
    rows = {K.short(r["site"]): r for r in K.get(app, "Daily kWh")["sites"]}
    assert {r["data_status"] for r in rows.values()} == {"uncertain"} and "stale, Daily kWh: catching up" in rows["s2"]["data_says"]
    assert rows["s2"]["goal_result"] == "within"


def test_one_targets_failure_marks_only_its_site_failed(app):
    """A KPI over every site and a late bad reading at S4 only: S4 is failed, the calc's words; the others stay as
    their figures say (review: all four were marked failed)."""
    calcs.save(app, K.kpi_calc("All kWh", targets="site", expr="e if e.max() < 100 else e.nope()"), WHO)
    run(app)
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(U + "s4.kwh", 500.0, (K.D0 + timedelta(hours=29)).astimezone(timezone.utc), "kWh")])
    run(app, K.NOW + timedelta(minutes=2))
    k = K.get(app, "All kWh")
    rows = {K.short(r["site"]): r for r in k["sites"]}
    assert {s: r["data_status"] for s, r in rows.items()} == {"s1": "uncertain", "s2": "good", "s3": "good", "s4": "failed"}
    assert rows["s4"]["data_says"].startswith("the calc is failing") and "s4: AttributeError" in rows["s4"]["data_says"]
    assert "failing" not in rows["s2"]["data_says"]
    assert k["portfolio"]["says"] == "1 of 4 sites not computed (1 failed); of the 3 computed (1 of them uncertain)"


def test_absolute_temperatures_are_not_summed():
    t = {"name": "T", "shape": "kpi", "targets": "site", "inputs": {"t": "zone and temp"}, "expr": "t", "unit": "°F"}
    for bad in ({**t, "fold": "sum", "kpi": {"rollup": "mean"}}, {**t, "fold": "mean", "kpi": {"rollup": "sum"}}):
        with pytest.raises(calcs.CalcError, match=r"sum adds °F .*which means nothing: °F figures are absolute "
                                                  r"temperatures.*\(a change in temperature, Δ°F, adds\)\. Use mean"):
            calcs.parse(bad)
    calcs.parse({**t, "fold": "mean", "kpi": {"rollup": "mean"}})
    calcs.parse({**t, "unit": "Δ°F", "fold": "sum", "kpi": {"rollup": "sum"}})  # a difference adds
    calcs.parse({**t, "unit": "kWh", "fold": "sum"})
    assert calcs.parse(t)["kpi"]["rollup"] == "mean"  # not given: a temperature's sites are averaged
    assert calcs.parse({**t, "unit": "kWh"})["kpi"]["rollup"] == "sum"


def test_an_inferred_absolute_temperature_is_not_summed_at_save(app):
    with pytest.raises(calcs.CalcError, match=r"fold sum adds figures with no unit .*which means nothing: .*give the "
                                              r"input a unit \(e\.g\. kWh\) to add it up"):
        calcs.save(app, {"name": "T", "targets": 'meter and dis=="S4.M"', "inputs": {"t": "zone and temp"}, "expr": "t",
                         "interval": "1h", "fold": "sum"}, WHO)


def test_the_two_axes_on_their_own():
    ok = ("K", {"state": "ok", "says": "ok"})
    row = {"days_counted": 4, "value": 30, "status": "within", "goal": {"judged": 30, "value": 40, "band": 25}, "excluded": {}}

    def two(r, st=(ok,)):
        x = calc_status.kpi_status(r, list(st))
        return x["data_status"], x["goal_result"]

    assert two(row) == ("good", "within")
    assert two({**row, "excluded": {"in progress": ["d"]}}) == ("good", "within")
    assert two({**row, "excluded": {"partial": ["d"]}}) == ("uncertain", "within")
    assert two({**row, "partial_days_included": 1, "status": "near"}) == ("uncertain", "near")
    assert two({**row, "refused": [{"reason": "°F doesn't convert"}], "status": "outside"}) == ("uncertain", "outside")
    assert two({**row, "status": "near"}) == ("good", "near")  # near the goal is a result, not doubt about the figure
    assert two({**row, "status": None}) == ("good", None)  # no goal set
    assert two({**row, "days_counted": 0, "status": None}) == ("waiting", None)
    assert two({**row, "days_counted": 0, "excluded": {"partial": ["d"]}, "status": None}) == ("failed", None)
    # switched off (review 7 of 12b4e6d, HIGH-A): what it stored counts for the days it covers, so a site whose
    # range it covered is computed, uncertain; past the freshness budget (switched_off_stale) it is failed
    for s, d in (("off", "uncertain"), ("failing", "failed"), ("waiting", "waiting"), ("behind", "uncertain"),
                 ("suspect", "uncertain"), ("degraded", "uncertain"), ("slow", "good")):
        assert two(row, [("K", {"state": s, "says": s})])[0] == d, s
    assert two({**row, "switched_off_stale": "calc switched off (stale): K"}, [("K", {"state": "off", "says": "off"})]) \
        == ("failed", None)
    assert two({**row, "days_counted": 0}, [("K", {"state": "behind", "says": "b"})]) == ("waiting", None)
    # every member refused: it never computes, so failed, with the reason (review: it read waiting)
    x = calc_status.kpi_status({**row, "days_counted": 0, "value": None, "status": None,
                                "refused": [{"reason": "°F doesn't convert to kWh"}]}, [ok])
    assert x["data_status"] == "failed" and x["data_says"] == "not computed: its member was refused: °F doesn't convert to kWh"
    # a deleted calc: failed, saying so, and no goal result (review: it read good, within)
    x = calc_status.kpi_status(row, [("K", {"state": "gone", "says": "the calc was deleted"})])
    assert (x["data_status"], x["goal_result"], x["data_says"]) == ("failed", None, "the calc was deleted: K")
    # a failing calc outside its goal: status failed, and no goal result at all
    x = calc_status.kpi_status({**row, "status": "outside"}, [("K", {"state": "failing", "says": "x"})])
    assert (x["data_status"], x["goal_result"]) == ("failed", None) and x["data_says"] == "the calc is failing: K: x"
    assert "outside" not in x["goal_says"]


def test_a_kpi_not_run_yet_is_listed_waiting_one_click_from_explain(app):
    cid = calcs.save(app, K.kpi_calc("Daily kWh", kpi={"goal": {"value": 40, "band": 25}}), WHO)["id"]
    [x] = kpis.every(app, K.RNG)["kpis"]  # nothing computed: no KPI point yet
    assert x["kpi"] == "Daily kWh" and x["not_run"] and x["portfolio"]["says"] == "3 of 3 sites not computed (3 waiting)"
    assert {(m["data_status"], m["goal_result"]) for m in x["site_marks"]} == {("waiting", None)}
    assert all(m["data_says"].startswith("not run yet") and m["explain"]["calc"] == cid for m in x["site_marks"])
    run(app)
    [x] = kpis.every(app, K.RNG)["kpis"]
    assert "not_run" not in x and x["portfolio"]["says"].startswith("all 3 sites computed")


def test_a_kpi_over_equips_not_run_yet_is_listed_by_their_sites(app):
    """Review: a never-run KPI that targets equips was listed with no sites (its targets aren't sites)."""
    calcs.save(app, K.kpi_calc("Meter kWh", targets="meter and equip"), WHO)
    [x] = kpis.every(app, K.RNG)["kpis"]
    assert x["not_run"] and x["sites"] == 4 and x["portfolio"]["says"] == "4 of 4 sites not computed (4 waiting)"
    assert sorted(m["dis"] for m in x["site_marks"]) == ["S1", "S2", "S3", "S4"]
    assert all(m["data_status"] == "waiting" and m["explain"]["target"].endswith(".m") for m in x["site_marks"])


def test_the_rollup_counts_both_axes():
    def site(d, g=None):
        return {"data_status": d, "goal_result": g}

    rows = [site("failed"), site("failed"), site("waiting"), *[site("good", "within")] * 14,
            site("good", "outside"), site("uncertain", "outside"), site("uncertain", "near")]
    r = calc_status.rollup_says(rows)
    assert r["says"] == "3 of 20 sites not computed (2 failed, 1 waiting); of the 17 computed (2 of them uncertain), 2 outside goal, 1 near, 14 within"
    assert r["by_data_status"] == {"failed": 2, "uncertain": 2, "good": 15, "waiting": 1}
    assert r["by_goal_result"] == {"within": 14, "near": 1, "outside": 2, "none": 0}
    assert calc_status.rollup_says([site("good", "within")] * 2)["says"] == "all 2 sites computed, all within goal"
    assert calc_status.rollup_says([site("good")] * 2)["says"] == "all 2 sites computed"
    assert calc_status.rollup_says([site("waiting")])["says"] == "1 of 1 site not computed (1 waiting)"
    # computed sites with no goal result are named apart, never implied within (review)
    r = calc_status.rollup_says([site("good", "within"), site("good")])
    assert r["says"] == "all 2 sites computed, 1 within, 1 with no goal result" and r["by_goal_result"]["none"] == 1
    assert calc_status.rollup_says([site("good", "outside"), site("good"), site("uncertain")])["says"] == \
        "all 3 sites computed (1 of them uncertain), 1 outside goal, 2 with no goal result"


def test_the_dashboard_tile_the_kpi_list_and_the_reports_carry_both_axes(app):
    from baler.single import dashboards

    cid = calcs.save(app, K.kpi_calc("Daily kWh", kpi={"goal": {"value": 40, "band": 25}}), WHO)["id"]
    run(app)
    d = dashboards.save(app, {"name": "Ops", "range": K.RNG, "tiles": [{"type": "kpi", "name": "Daily kWh", "fold": "sum"}]}, WHO)
    tile = dashboards.view(app, d)["tiles"][0]["data"]
    assert {K.short(r["site"]): (r["data_status"], r["goal_result"]) for r in tile["rows"]} == {
        "s1": ("uncertain", "outside"), "s2": ("good", "within"), "s3": ("good", "near")}
    assert all(r["explain"]["calc"] for r in tile["rows"]) and tile["rollup_says"].startswith("all 3 sites computed")
    every = kpis.every(app, K.RNG)
    assert sorted((m["data_status"], m["goal_result"]) for m in every["kpis"][0]["site_marks"]) == [
        ("good", "near"), ("good", "within"), ("uncertain", "outside")]
    assert every["kpis"][0]["portfolio"]["says"].startswith("all 3 sites computed")
    with app.pool.connection() as conn:
        conn.execute("UPDATE calcs SET failures = 2, last_error = 'ZeroDivisionError: boom' WHERE id = ?", (cid,))
    v = dashboards.view(app, d)
    text, page = dashboards.render_text(v), dashboards.render_html(v)
    assert "3 of 3 sites not computed (3 failed)" in text and "[✕ failed]" in text
    assert "outside" not in text and "within" not in text and "near" not in text
    assert "<th>Data</th>" in page and "✕ failed" in page and "outside" not in page


# ------------------------------------------------------------------ the node over its capacity

def test_passes_that_run_out_of_time_say_the_node_is_full_until_one_fits(app):
    ids = [calcs.save(app, K.kpi_calc(f"K{i}"), WHO)["id"] for i in range(4)]
    run(app)
    assert calc_status.capacity(app)["full"] is False  # a pass with no budget records nothing
    for _ in range(2):  # a budget of nothing: every calc after the first is left for the next pass
        calc_engine.tick(app, int(K.NOW.timestamp() * 1000), budget_s=0.0)
    assert calc_status.capacity(app)["full"] is False  # two passes are not yet "the last few"
    calc_engine.tick(app, int(K.NOW.timestamp() * 1000), budget_s=0.0)
    cap = calc_status.capacity(app)
    n = cap["passes"][0]["deferred"]
    assert cap["full"] and n >= len(ids) - 1
    assert cap["says"].startswith(f"Calculations are {n} behind because this node is full: each pass runs out of time")
    assert "every calc's passes" in cap["says"] and cap["lane"] == "all"  # it says which passes it judges
    calc_engine.tick(app, int(K.NOW.timestamp() * 1000), budget_s=60.0)  # a pass that fits
    cap = calc_status.capacity(app)
    assert not cap["full"] and cap["says"] == "" and cap["passes"][0]["deferred"] == 0
    # passes that keep up write nothing: only the end of the backlog was recorded
    with app.pool.connection() as conn:
        n0 = conn.execute("SELECT count(*) FROM calc_passes").fetchone()[0]
    for _ in range(3):
        calc_engine.tick(app, int(K.NOW.timestamp() * 1000), budget_s=60.0)
    with app.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM calc_passes").fetchone()[0] == n0 == 4


def test_the_capacity_message_names_the_fast_lane(app):
    for _ in range(3):
        calc_status.record_pass(app, "fast", 30, 31, 5, 37)
    says = calc_status.capacity(app)["says"]
    assert says.startswith("Calculations are 37 behind because this node is full") and "the fast lane's" in says
    assert "slow lane" in says


# ------------------------------------------------------------------ test, runs

def test_a_test_run_gives_values_and_stores_nothing_or_says_the_error(app):
    got = calc_engine.test_run(app, calcs.parse(FRAGILE), None, None, 7)
    assert got["ok"] and got["target"].endswith("s4.m") and got["values"] > 24 and got["unit"] == "kWh"
    with app.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM calcs").fetchone()[0] == 0
    bad = calc_engine.test_run(app, calcs.parse({**FRAGILE, "expr": "e.nope()"}), None, None, 1)
    assert not bad["ok"] and "AttributeError" in bad["error"]


@pytest.fixture
def server(app):
    requests = pytest.importorskip("requests")
    from baler.single.app import make_server

    for role in ("viewer", "operator", "admin"):
        app.accounts.create_user(f"{role}@example.com", "correct-horse-9", role)
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def hdr(role):
        tok = requests.post(base + "/auth/login", json={"email": f"{role}@example.com", "password": "correct-horse-9"}).json()["token"]
        return {"Authorization": f"Bearer {tok}"}
    yield requests, base, hdr
    srv.shutdown()
    srv.server_close()


def test_the_test_route_the_runs_and_the_capacity_route(server, app):
    requests, base, hdr = server
    a = hdr("admin")
    r = requests.post(base + "/calcs/test", json={**FRAGILE, "days": 2}, headers=a)
    assert r.json()["tz"] == "America/New_York"  # what its chart is drawn in (#473)
    assert r.status_code == 200 and r.json()["ok"] and len(r.json()["t"]) == len(r.json()["v"])
    assert requests.post(base + "/calcs/test", json={**FRAGILE, "days": 30}, headers=a).status_code == 400
    assert requests.post(base + "/calcs/test", json=FRAGILE, headers=hdr("operator")).status_code == 403
    cid = requests.post(base + "/calcs", json=FRAGILE, headers=a).json()["id"]
    run(app)
    runs = requests.get(base + f"/calcs/{cid}/runs", headers=hdr("viewer")).json()
    assert runs[0]["ok"] is True and runs[0]["version"] == 1
    c = requests.get(base + f"/calcs/{cid}", headers=hdr("viewer")).json()
    assert c["status"]["state"] == "ok" and "expr" not in c["definition"]
    assert requests.get(base + "/calcs/capacity", headers=hdr("viewer")).json()["full"] is False


def test_a_viewer_reads_no_expression_from_any_calc_route(server, app):
    """Every GET /calcs* route, as a viewer: the expression and its parameter never appear (review: /calcs/<id>/audit
    gave before and after with them)."""
    requests, base, hdr = server
    secret = {**FRAGILE, "expr": "e * zqxgain", "params": {"zqxgain": {"type": "number", "default": 2}}}
    cid = calcs.save(app, secret, WHO)["id"]
    run(app)
    calcs.save(app, {**secret, "id": cid, "expr": "e * zqxgain * 1.5", "note": "more"}, WHO)
    run(app, K.NOW + timedelta(minutes=1))
    with app.pool.connection() as conn:
        pid = conn.execute("SELECT max(id) FROM alarms").fetchone()[0]
    v = hdr("viewer")
    at = int((K.D0 + timedelta(days=1)).timestamp() * 1000)
    paths = ["/calcs", "/calcs/untracked", "/calcs/storage", "/calcs/deleted", "/calcs/audit", "/calcs/capacity",
             f"/calcs/{cid}", f"/calcs/{cid}/versions", f"/calcs/{cid}/versions/1", f"/calcs/{cid}/versions/2",
             f"/calcs/{cid}/diff?version=2", f"/calcs/{cid}/params", f"/calcs/{cid}/params/audit",
             f"/calcs/{cid}/explain?at={at}", f"/calcs/{cid}/explain?period={pid or 1}", f"/calcs/{cid}/quality",
             f"/calcs/{cid}/audit", f"/calcs/{cid}/runs"]
    got = {}
    for path in paths:
        r = requests.get(base + path, headers=v)
        assert "zqxgain" not in r.text, (path, r.text[:300])
        got[path] = r.status_code
    assert sum(c == 200 for c in got.values()) >= 10, got
    audit = requests.get(base + f"/calcs/{cid}/audit", headers=v).json()
    assert any(x["after"] and x["after"].get("expr") == "(hidden from viewers)" for x in audit)  # what changed, still said
    assert "zqxgain" in requests.get(base + f"/calcs/{cid}/audit", headers=hdr("operator")).text


# ------------------------------------------------------------------ mute

def open_period(app, opened=None):
    with app.pool.connection() as conn:
        # stored as a rules pass stores one: stamped (fault_validity) at insert; an unstamped one is not notifiable
        return conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, inputs_valid, "
                            "inputs_why) VALUES ('r1', ?, 'too warm', 'warning', ?, 1, 'its point was reporting when "
                            "it began') RETURNING id",
                            (U + "s4.t", opened or time.time() - 600)).fetchone()[0]


def test_an_operator_mutes_a_period_with_a_reason_and_an_end(server, app):
    requests, base, hdr = server
    pid = open_period(app)
    until = datetime.now(timezone.utc) + timedelta(hours=2)
    r = requests.post(base + f"/periods/{pid}/mute", json={"reason": "valve replaced Friday", "until": until.isoformat()},
                      headers=hdr("operator"))
    assert r.status_code == 200 and r.json()["who"] == "operator@example.com" and not r.json()["renewed"]
    [al] = requests.get(base + "/alarms", headers=hdr("viewer")).json()
    assert al["muted"]["who"] == "operator@example.com" and al["muted"]["reason"] == "valve replaced Friday"
    assert abs(al["muted"]["until"] - until.timestamp()) < 1
    [row] = requests.get(base + "/faults", params={"range": "pastWeek"}, headers=hdr("viewer")).json()["rows"]
    assert row["muted"]["who"] == "operator@example.com"  # marked in fault history
    # renewed with a new reason
    r = requests.post(base + f"/periods/{pid}/mute", json={"reason": "still waiting for parts", "until": until.isoformat()},
                      headers=hdr("operator"))
    assert r.json()["renewed"] is True
    audit = requests.get(base + "/writes/audit", params={"via": "mute"}, headers=hdr("viewer")).json()
    assert [x["action"] for x in audit] == ["mute-renewed", "mute"]
    assert audit[0]["before"]["reason"] == "valve replaced Friday" and abs(audit[0]["before"]["until"] - until.timestamp()) < 1
    assert audit[0]["before"]["who"] == "operator@example.com" and audit[1]["before"] is None
    assert audit[1]["target"] == U + "s4.t" and audit[1]["value"]["period"] == pid and audit[1]["reason"] == "valve replaced Friday"
    # beside the writes to the same point
    assert len(requests.get(base + "/writes/audit", params={"point": "urn:point:haystack~2Fsite~2Fs4.t"}, headers=hdr("viewer")).json()) == 2


def test_a_closed_period_of_a_muted_rule_and_point_is_not_shown_muted(server, app):
    requests, base, hdr = server
    pid = open_period(app, time.time() - 3 * 86400)
    mutes.mute(app, pid, "op@example.com", "valve replaced Friday", time.time() + 3600)
    with app.pool.connection() as conn:  # that period closes; the mute is still running
        conn.execute("UPDATE alarms SET cleared_at = ? WHERE id = ?", (time.time() - 2 * 86400, pid))
    [row] = requests.get(base + "/faults", params={"range": "pastWeek"}, headers=hdr("viewer")).json()["rows"]
    assert "muted" not in row
    new = open_period(app)  # a new period of the same rule and point, not muted
    [row] = requests.get(base + "/faults", params={"range": "pastWeek"}, headers=hdr("viewer")).json()["rows"]
    assert "muted" not in row and row["open_periods"] == [new]


@pytest.mark.parametrize("body, code, says", [
    ({"until": "2099-01-01T00:00:00Z"}, 400, "needs a reason"),
    ({"reason": "x"}, 400, "until is when the mute ends"),
    ({"reason": "x", "until": "2001-01-01T00:00:00Z"}, 400, "that time has already passed: choose a later one"),
    ({"reason": "x", "until": "2099-01-01T00:00:00Z"}, 400, "30 days at most"),
])
def test_a_mute_is_refused_without_a_reason_or_a_sound_end(server, app, body, code, says):
    requests, base, hdr = server
    pid = open_period(app)
    r = requests.post(base + f"/periods/{pid}/mute", json=body, headers=hdr("operator"))
    assert r.status_code == code and says in r.json()["error"]


def test_who_may_mute_and_what(server, app):
    requests, base, hdr = server
    pid = open_period(app)
    ok = {"reason": "x", "until": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}
    assert requests.post(base + f"/periods/{pid}/mute", json=ok, headers=hdr("viewer")).status_code == 403
    assert requests.post(base + "/periods/99999/mute", json=ok, headers=hdr("operator")).status_code == 404
    with app.pool.connection() as conn:
        conn.execute("UPDATE alarms SET cleared_at = ? WHERE id = ?", (time.time(), pid))
    assert requests.post(base + f"/periods/{pid}/mute", json=ok, headers=hdr("operator")).status_code == 409


def test_a_muted_fault_is_not_notified_and_when_its_mute_ends_it_notifies_again(app):
    notify.save(app, {"name": "on-call", "kind": "webhook", "target": "http://127.0.0.1:9/x"})
    pid = open_period(app, time.time() + 1)  # opened after the target was made
    now = time.time() + 5
    mutes.mute(app, pid, "op@example.com", "contractor on site", now + 3600, now=now)
    assert [e for _t, e, a in notify.owed(app, now) if a["id"] == pid] == []
    # its end time comes: it ends on its own, and the fault, still open, is sent
    later = now + 3601
    assert mutes.active(app, later) == {}
    assert [e for _t, e, a in notify.owed(app, later) if a["id"] == pid] == ["open"]
    # a fault notified before its mute: sent again once, as still open
    with app.pool.connection() as conn:
        tid = conn.execute("SELECT id FROM notify_targets").fetchone()[0]
        conn.execute("INSERT INTO notify_log (alarm_id, target_id, event, at, ok) VALUES (?, ?, 'open', ?, 1)", (pid, tid, now))
    [(_t, ev, a)] = [x for x in notify.owed(app, later) if x[2]["id"] == pid]
    assert ev.startswith("still-open:") and notify._subject_body(ev, a)[0].startswith("[Baler] Still open after its mute ended")
    assert mutes.sweep(app, later) == 1 and mutes.sweep(app, later) == 0
    with app.pool.connection() as conn:
        acts = [r[0] for r in conn.execute("SELECT action FROM write_audit WHERE via = 'mute' ORDER BY id")]
    assert acts == ["mute", "mute-ended"]


def test_two_mutes_that_ended_before_a_dispatch_send_still_open_once(app):
    notify.save(app, {"name": "on-call", "kind": "webhook", "target": "http://127.0.0.1:9/x"})
    pid = open_period(app, time.time() + 1)
    now = time.time() + 5
    with app.pool.connection() as conn:
        tid = conn.execute("SELECT id FROM notify_targets").fetchone()[0]
        conn.execute("INSERT INTO notify_log (alarm_id, target_id, event, at, ok) VALUES (?, ?, 'open', ?, 1)", (pid, tid, now))
    mutes.mute(app, pid, "op@example.com", "first", now + 60, now=now)
    mutes.mute(app, pid, "op@example.com", "second", now + 200, now=now + 100)  # after the first ended
    later = now + 300
    owed = [(t, ev) for t, ev, a in notify.owed(app, later) if a["id"] == pid]
    assert [ev.split(":")[0] for _t, ev in owed] == ["still-open"]
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO notify_log (alarm_id, target_id, event, at, ok) VALUES (?, ?, ?, ?, 1)", (pid, tid, owed[0][1], later))
    assert [a for _t, _e, a in notify.owed(app, later) if a["id"] == pid] == []


# ------------------------------------------------------------------ in a real browser

def test_the_calculations_area_in_a_browser(tmp_path):
    """tests/e2e/single_ui_calcs.js: create, test, save and see the output; a failing calc in words in its list
    and on its point; versions accepted and rolled back; a KPI site's data status (four states, each one click
    from Explain) and its goal result apart, filtered, sorted and rolled up; the node
    full; mute with a reason and its end; a viewer who can't see expressions."""
    from baler.haystack_import import import_records
    from baler.single import dashboards
    from baler.single.app import App, make_server

    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    a = App(tmp_path / "d", graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in K.RECS], "site")
    today = datetime.now(K.Z).replace(hour=0, minute=0, second=0, microsecond=0)
    K.write_history(a, today - timedelta(days=K.DAYS))
    for role in ("viewer", "operator", "admin"):
        a.accounts.create_user(f"{role}@example.com", "correct-horse-9", role)
    calcs.save(a, K.kpi_calc("Daily kWh", kpi={"goal": {"value": 40, "band": 25}}), WHO)
    goal = {"goal": {"value": 40, "band": 25}}
    raises = "e if e.max() < 100 else e.nope()"
    calcs.save(a, K.kpi_calc("S4 kWh", targets='site and dis=="S4"', expr=raises, kpi=goal), WHO)
    calcs.save(a, K.kpi_calc("All kWh", targets="site", expr=raises, kpi=goal), WHO)  # S4 fails, the others don't
    fragile = calcs.save(a, FRAGILE, WHO)["id"]
    calc_engine.tick(a)
    with a.pool.connection() as conn:  # a late 500 kWh reading: the S4 calcs raise on their next pass
        hist.write_point_values(conn, [(U + "s4.kwh", 500.0, (today - timedelta(hours=20)).astimezone(timezone.utc), "kWh")])
    calc_engine.tick(a)
    late = calcs.save(a, K.kpi_calc("S4 temp", rollup="mean", targets='site and dis=="S4"', kpi=goal,
                                    inputs={"t": "zone and temp"}, expr="t", unit="°F", fold="mean"), WHO)["id"]
    for _ in range(3):  # passes that run out of time: "S4 temp" is never run (waiting), the node full
        calc_engine.tick(a, only=late, budget_s=0.0)
    dashboards.save(a, {"name": "Ops", "range": "pastWeek", "tiles": [{"type": "kpi", "name": "Daily kWh", "fold": "sum"},
                                                                     {"type": "kpi", "name": "S4 kWh", "fold": "sum"}]}, WHO)
    pid = open_period(a)
    first_new = max(fragile, late) + 1
    stop = threading.Event()

    def engine():  # the calcs the browser makes, computed as the engine would (the ones above stay as set up)
        while not stop.wait(1):
            with a.pool.connection() as conn:
                new = [r[0] for r in conn.execute("SELECT id FROM calcs WHERE id >= ?", (first_new,))]
            for cid in new:
                calc_engine.tick(a, only=cid)

    threading.Thread(target=engine, daemon=True).start()
    srv = make_server(a, "127.0.0.1", int(os.environ.get("BALER_CALCUI_E2E_PORT", "18301")))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        script = Path(__file__).resolve().parent / "e2e" / "single_ui_calcs.js"
        r = subprocess.run(["node", str(script)], env={**os.environ, "BASE": f"http://127.0.0.1:{srv.server_address[1]}",
                                                       "PASS": "correct-horse-9", "PERIOD": str(pid),
                                                       "SHOTS": os.environ.get("BALER_UI_SHOTS", "")},
                           capture_output=True, text=True, timeout=300, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 48, r.stdout  # 47, and the no-unit refusal (review 4, H2)
    finally:
        stop.set()
        srv.shutdown()
        srv.server_close()
        a.close()


def test_with_the_real_energy_check_the_tile_list_and_report_say_doubtful(app, monkeypatch):
    """The rest of this file runs with the energy check off (its kWh is hourly use, which the Energy view reads as
    a falling register). Here it is on, as installed: the Energy view calls every site doubtful, and the dashboard
    tile, the KPI list and the report say the KPI's data is uncertain, with why, never good."""
    from baler.single import dashboards

    monkeypatch.setattr(kpis, "_doubtful_energy", K._REAL_DOUBTFUL_ENERGY)
    calcs.save(app, K.kpi_calc("Daily kWh"), WHO)
    run(app)
    d = dashboards.save(app, {"name": "Ops", "range": K.RNG, "tiles": [{"type": "kpi", "name": "Daily kWh"}]}, WHO)
    v = dashboards.view(app, d)
    rows = v["tiles"][0]["data"]["rows"]
    assert {r["data_status"] for r in rows} == {"uncertain"}, rows
    assert all("energy data doubtful" in r["data_says"] for r in rows), rows
    marks = kpis.every(app, K.RNG)["kpis"][0]["site_marks"]
    assert {m["data_status"] for m in marks} == {"uncertain"}, marks
    assert "energy data doubtful" in dashboards.render_text(v) and "PROVISIONAL" in dashboards.render_html(v)
