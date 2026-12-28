"""Testing, running and saving a rule tells the truth (#471, #503, #502, #504); testing code needs the grant to
save it, and writes nothing (#611).

The estate: the bench dataset (SMALL) with three days of 15-minute readings on its air handlers. S1's two AHUs
have a mixed air sensor reading 80 °F for 10 h of each day (a fault for a rule on it); S2's two AHUs have no mixed
air sensor at all. A rule that needs one judges S1's units and can't judge S2's: it says so, by unit, in live
judging's own words, on every page that runs it, and never reads as a pass."""

from __future__ import annotations

import json
import os
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")
requests = pytest.importorskip("requests")

import synthetic_dataset as dataset

UTC = timezone.utc
U = "urn:point:haystack/site/"
PASS = "correct-horse-9"
MISSING = "insufficient points (mixed air temp sensor)"  # rule_packs.can_run's words, as live judging says it
MAT_RULE = {"name": "Mixed air hot", "filter": "discharge and air and temp and sensor and equipRef->ahu",
            "code": "sib('mixed and air and temp and sensor') > 70", "form": "frame", "lookback_min": 60,
            "severity": "warning"}


def _records():
    recs = json.loads(json.dumps(dataset.records(dataset.SMALL)))
    return [r for r in recs if not (r["bid"].startswith("s2.ahu") and r["bid"].endswith(".mat"))]


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    from baler.haystack_import import import_records
    from baler.single import history as hist
    from baler.single.app import App, make_server

    app = App(tmp_path_factory.mktemp("authoring"), graph_in_memory=True)
    recs = _records()
    import_records(app.store, [oh.from_hayson(r) for r in recs], "site")
    app.accounts.create_user("admin@example.com", PASS, "admin")
    app.accounts.create_user("operator@example.com", PASS, "operator")
    now =datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    t0 = now - timedelta(days=3)
    rows = []
    for r in recs:
        if "point" not in r or ".ahu" not in r["bid"] or ".vav" in r["bid"]:
            continue
        for i in range(3 * 96):
            v = True if r.get("kind") == "Bool" else (80.0 if r["bid"].endswith(".mat") and i % 96 < 40 else 55.0)
            rows.append((U + r["bid"], v, t0 + timedelta(minutes=15 * i)))
    with app.pool.connection() as conn:
        hist.write_point_values(conn, rows)
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    tok = requests.post(base + "/auth/login", json={"email": "admin@example.com", "password": PASS}).json()["token"]
    yield app, base, {"Authorization": f"Bearer {tok}"}
    srv.shutdown()
    app.close()


def _names(xs):
    return sorted(x["dis"] for x in xs)


# ------------------------------------------------------------------------------------------------ #471

def test_a_rule_test_lists_units_judged_and_not_judged_in_live_judgings_words(live):
    """Before: "2 equips in fault, 58.5 h", the two units with no mixed air sensor read as passes."""
    _app, base, h = live
    res = requests.post(base + "/rules/history-test", headers=h, json={**MAT_RULE, "days": 3}).json()
    v = res["verdict"]
    assert _names(v["judged"]) == ["S1 AHU-1", "S1 AHU-2"], v
    assert _names(v["not_judged"]) == ["S2 AHU-1", "S2 AHU-2"] and {x["why"] for x in v["not_judged"]} == {MISSING}
    assert v["units"] == 4 and v["in_fault"] == 2 and v["hours"] == pytest.approx(58.5, abs=1)
    assert v["says"][0].startswith("Judged 2 of 4 units: in fault 2 of 2 judged") and "over the 2 judged" in v["says"][0]
    assert v["says"][1] == f"Not judged (2): S2 AHU-1, S2 AHU-2: {MISSING}"
    # live judging says the same of the same unit, from the same source (rule_packs.can_run via unit_health)
    rid = requests.post(base + "/rules", headers=h, json=MAT_RULE).json()["id"]
    try:
        j = requests.get(base + "/faults", headers=h, params={"range": "today"}).json()["judgement"]
        s2 = next(e for e in j["equips"] if e["equip_dis"] == "S2 AHU-1")
        assert any(x["reason"] == MISSING and MAT_RULE["name"] in x["rules"] for x in s2["not_judged"]), s2
    finally:
        requests.delete(base + f"/rules/{rid}", headers=h)


def test_a_test_that_judged_no_unit_says_so_and_shows_no_zero(live):
    _app, base, h = live
    for rule in ({**MAT_RULE, "filter": "mixed and air and temp and sensor and equipRef->rtu", "code": "his > 70"},
                 {**MAT_RULE, "filter": "discharge and air and temp and sensor and equipRef->ahu and siteRef==@s2"}):
        v = requests.post(base + "/rules/history-test", headers=h, json={**rule, "days": 3}).json()["verdict"]
        assert v["says"][0].startswith("Judged no unit: "), v
        assert v["in_fault"] is None and v["hours"] is None and v["judged"] == []
        assert not any(" 0 " in f" {s} " or s.startswith("0 ") for s in v["says"]), v["says"]


def test_test_now_and_backfill_answer_the_same_verdict(live):
    _app, base, h = live
    rid = requests.post(base + "/rules", headers=h, json=MAT_RULE).json()["id"]
    try:
        now = requests.post(base + f"/rules/{rid}/test", headers=h).json()
        assert _names(now["verdict"]["not_judged"]) == ["S2 AHU-1", "S2 AHU-2"], now
        b = requests.post(base + f"/rules/{rid}/backfill", headers=h, json={"days": 3}).json()
        assert b["ok"] and _names(b["verdict"]["judged"]) == ["S1 AHU-1", "S1 AHU-2"], b
        assert {x["why"] for x in b["verdict"]["not_judged"]} == {MISSING}
    finally:
        requests.delete(base + f"/rules/{rid}", headers=h)


def test_the_calculations_rule_test_gives_the_same_answer(live):
    _app, base, h = live
    a = requests.post(base + "/rules/history-test", headers=h, json={**MAT_RULE, "days": 3}).json()["verdict"]
    c = requests.post(base + "/calcs/test", headers=h, json={
        "name": MAT_RULE["name"], "shape": "periods", "targets": MAT_RULE["filter"], "expr": MAT_RULE["code"],
        "form": "frame", "lookback_min": 60, "days": 3}).json()
    assert c["ok"], c
    v = c["verdict"]
    for k in ("judged", "not_judged"):
        assert [(x["dis"], x.get("why")) for x in v[k]] == [(x["dis"], x.get("why")) for x in a[k]]
    assert v["in_fault"] == a["in_fault"] and v["hours"] == pytest.approx(a["hours"], abs=1)


def _ui(script: str, base: str, expect: int):
    """Run a browser check (tests/e2e/<script>); skipped only where node has no Playwright."""
    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    path = Path(__file__).resolve().parent / "e2e" / script
    r = subprocess.run(["node", str(path)], env={**os.environ, "BASE": base, "PASS": PASS,
                                                 "SHOTS": os.environ.get("BALER_UI_SHOTS", "")},
                       capture_output=True, text=True, timeout=300, check=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == expect, r.stdout


def test_the_alarms_rule_form_in_a_browser(live):
    """tests/e2e/single_ui_rule_authoring.js: the rule form's test over 30 days and its test now list units judged
    and not judged with why, and no answer (whatever the server leaves out) prints null, undefined, None or NaN."""
    _ui("single_ui_rule_authoring.js", live[1], 10)


# ------------------------------------------------------------------------------------------------ #503

def _calc(shape: str, hint: dict, name: str) -> dict:
    """A calc definition from the form's examples for `shape`, as calcs.js sends what the form holds."""
    d = {"name": name, "shape": shape, "targets": hint["targets"], "expr": hint["expr"],
         "params": json.loads(hint["params"]) if hint.get("params") else {}}
    if shape != "periods":
        d["inputs"] = dict(x.split(" = ", 1) for x in hint["inputs"].splitlines())
    for k in ("unit", "interval", "fold"):
        if hint.get(k):
            d[k] = hint[k]
    return d


def test_the_calculations_test_covers_the_days_chosen_and_every_unit(live):
    """Before: a rule's Test ran 6 hours on the one point with the newest reading, whatever days were chosen."""
    _app, base, h = live
    c = requests.post(base + "/calcs/test", headers=h, json={
        "name": "t", "shape": "periods", "targets": MAT_RULE["filter"], "expr": MAT_RULE["code"], "days": 3}).json()
    cov = c["covered"]
    assert (cov["days"], cov["asked_days"], cov["units"], cov["points"]) == (3, 3, 4, 4), cov
    assert cov["steps"] == 3 * 86400 // (cov["step_min"] * 60)
    # the site's clock, by the shared formatter (findings.local: "YYYY-MM-DD HH:MM <zone>")
    assert cov["start"].endswith((" EST", " EDT", " CST", " CDT")) and cov["says"].startswith("Covered " + cov["start"])
    assert "short" not in cov


def test_a_calculations_test_over_its_limit_says_what_it_covered_and_how_to_see_the_rest(live, monkeypatch):
    """A real limit, too short for any worker call: the 3 days go over it, the test tries the last day (and goes over
    again), and says so with the test's time limit, never a setting's name. Before: _judge's own words for a time
    limit were not taken for one, so the last day was never tried."""
    from baler.single import calc_engine

    _app, base, h = live
    monkeypatch.setattr(calc_engine, "TEST_CALL_S", 0.001)
    c = requests.post(base + "/calcs/test", headers=h, json={
        "name": "t", "shape": "periods", "targets": MAT_RULE["filter"], "expr": MAT_RULE["code"], "days": 3}).json()
    assert not c["ok"] and c["covered"]["days"] == 1 and c["covered"]["asked_days"] == 3, c
    assert c["error"] == "stopped: it went over the test's time limit of 0.001 s", c["error"]
    assert "BALER_" not in json.dumps(c)


def test_a_calculations_test_takes_the_days_the_form_offers_for_its_shape(live):
    """The form offers a rule 30 days (from GET /calcs/hints); the route took 7 at most and refused it."""
    _app, base, h = live
    most = requests.get(base + "/calcs/hints", headers=h).json()["test_days"]
    assert most == {"series": 7, "kpi": 7, "periods": 30}
    c = requests.post(base + "/calcs/test", headers=h, json={
        "name": "t", "shape": "periods", "targets": MAT_RULE["filter"], "expr": MAT_RULE["code"], "days": 30}).json()
    assert c["ok"] and c["covered"]["days"] == 30, c
    r = requests.post(base + "/calcs/test", headers=h, json={**_calc("series", requests.get(
        base + "/calcs/hints", headers=h).json()["hints"]["series"], "t"), "days": 30})
    assert r.status_code == 400 and "7 at most for this shape" in r.json()["error"]


def test_every_example_the_form_shows_runs_in_its_shape(live):
    """The form's examples per shape (GET /calcs/hints) each test and save in that shape. Before: every shape showed
    a computed point's examples (flow = ..., flow / sp * 100), and a rule written from them failed: name 'flow'."""
    _app, base, h = live
    got = requests.get(base + "/calcs/hints", headers=h).json()
    assert set(got["hints"]) == {"series", "kpi", "periods"}
    for shape, hint in got["hints"].items():
        d = _calc(shape, hint, f"example {shape}")
        t = requests.post(base + "/calcs/test", headers=h, json={**d, "days": 1}).json()
        assert t.get("ok"), (shape, t)
        r = requests.post(base + "/calcs", headers=h, json=d)
        assert r.status_code == 200, (shape, r.text)
        requests.delete(base + f"/calcs/{r.json()['id']}", headers=h, params={"reason": "example checked"})


@pytest.mark.parametrize(("shape", "expr", "says"), [
    ("periods", "ccv > 50", ["NameError: name 'ccv' is not defined", "In a rule on the whole period", "his",
                             "sib", "held", "A rule has no named inputs"]),
    ("series", "dat - nope", ["NameError: name 'nope' is not defined", "its inputs (dat, sp)", "rise_days"]),
    ("series", "dat - sib", ["name 'sib' is not defined", "sib works in", "a rule on the whole period"]),
])
def test_a_name_the_code_does_not_have_says_the_names_it_has(live, shape, expr, says):
    """Before: "name 'ccv' is not defined", and nothing to say a rule has no named inputs."""
    _app, base, h = live
    hint = requests.get(base + "/calcs/hints", headers=h).json()["hints"][shape]
    t = requests.post(base + "/calcs/test", headers=h, json={**_calc(shape, hint, "names"), "expr": expr}).json()
    assert not t["ok"]
    for s in says:
        assert s in t["error"], (s, t["error"])


def test_what_test_and_save_say_names_only_what_the_form_shows(live):
    """Every refusal the Calculations and Alarms forms can get, in the form's words: no request field ("override":
    true, lookback_min, expr), no internal name."""
    _app, base, h = live
    hint = requests.get(base + "/calcs/hints", headers=h).json()["hints"]
    series = _calc("series", hint["series"], "words")
    bad_calcs = [{**series, "name": ""}, {**series, "expr": "dat -"}, {**series, "expr": "x = dat\ny = 2"},
                 {**series, "inputs": {}}, {**series, "params": {"dat": {"type": "number", "default": 1}}},
                 {**series, "interval": "2h"}, {**series, "shape": "kpi", "interval": "1h"}, {**series, "fold": "median"},
                 {**series, "precision": 9}, {**series, "params": "x"},
                 {**_calc("periods", hint["periods"], "words"), "inputs": {"a": "b"}},
                 {**series, "expr": "dat - nope"}]
    internal = ("override", "lookback_min", "left_out", "cost_per_hour", "expr:", "kpi:", "{name: filter}")
    said = []
    for d in bad_calcs:
        for path in ("/calcs/test", "/calcs"):
            r = requests.post(base + path, headers=h, json=d)
            body = r.json()
            assert r.status_code == 400 or body.get("ok") is False, (path, d, body)
            said.append((path, d, body["error"]))
    rule = {**MAT_RULE, "name": "words"}
    for d in ({**rule, "name": ""}, {**rule, "code": "his >"}, {**rule, "cost_per_hour": -1},
              {**rule, "lookback_min": -5}, {**rule, "code": "held(his > 1, 120)"}, {**rule, "code": "ccv > 1"}):
        body = requests.post(base + "/rules/history-test", headers=h, json={**d, "days": 1}).json()
        said.append(("/rules/history-test", d, body.get("error") or body.get("first_error")))
    for path, d, s in said:
        assert s and not any(x in s for x in internal), (path, d, s)
    said = [s for _p, _d, s in said]
    assert any("make Lookback (min) at least 120" in s for s in said)
    assert any("In a rule on the whole period" in s and "sib" in s for s in said)


def test_a_calc_target_with_its_own_tz_tag_is_bucketed_in_its_sites_zone(live):
    """calc_engine._site_tz: a day is the site's day, whatever tz tag the target carries (a derived point can hold
    the install's). Before: the target's own tz tag came first."""
    from baler.single import calc_engine, ranges

    app, _base, _h = live
    site = "urn:equip:haystack:site:s1"
    sites = {site: "Chicago"}
    assert calc_engine._site_tz(app, U + "s1.ahu1.dat", {"tz": "Los_Angeles", "site": site}, sites) == "America/Chicago"
    from baler import haystack_api as ha

    rec = app.backend.read_ids([oh.Ref(ha.uri_to_ref(U + "s1.ahu1.dat"))])[0]
    assert rec is not None
    assert calc_engine._site_tz(app, U + "s1.ahu1.dat") == ranges.record_zone(app, rec)


# ------------------------------------------------------------------------------------------------ #502

def test_run_now_says_what_it_opened_cleared_and_judged_from_the_tests_answer(live):
    """Before: Run now answered the matches and the page said nothing at all."""
    _app, base, h = live
    rid = requests.post(base + "/rules", headers=h, json={**MAT_RULE, "name": "run now"}).json()["id"]
    try:
        t = requests.post(base + f"/rules/{rid}/test", headers=h).json()
        r = requests.post(base + f"/rules/{rid}/run", headers=h).json()
        assert r["says"][0] in ("Run now: nothing changed, no fault opened or cleared",) or \
            r["says"][0].startswith("Run now: opened "), r["says"]
        assert r["says"][1:] == t["verdict"]["says"] and r["says"][1].startswith("Judged 2 of 4 units"), r["says"]
        assert r["applied"] == {"opened": 0, "cleared": 0}  # S1's mixed air is 55 °F now: nothing on
        again = requests.post(base + f"/rules/{rid}/run", headers=h).json()
        assert again["says"][0] == "Run now: nothing changed, no fault opened or cleared"
    finally:
        requests.delete(base + f"/rules/{rid}", headers=h)


def test_run_now_of_a_rule_moved_to_a_calculation_says_what_it_did_too(live):
    """Before: {"ok": true, "calc": [...]}, the engine's pass, and the page said nothing."""
    _app, base, h = live
    rid = requests.post(base + "/rules", headers=h, json={**MAT_RULE, "name": "moved run"}).json()["id"]
    try:
        moved = requests.post(base + "/rules/to-calcs", headers=h, json={"ids": [rid]}).json()
        assert rid in moved["moved"], moved
        r = requests.post(base + f"/rules/{rid}/run", headers=h).json()
        assert r["says"][0].startswith("Run now: "), r
        assert any(s.startswith("Not judged (2): S2 AHU-1, S2 AHU-2") for s in r["says"]), r["says"]
    finally:
        requests.delete(base + f"/rules/{rid}", headers=h)


def _marks(base, h, name):
    rows = requests.get(base + "/faults", headers=h, params={"range": "pastWeek"}).json()["rows"]
    mine = [r for r in rows if r["rule"] == name]
    assert mine, rows
    return [(r["equip_dis"], (r.get("previous_version") or {}).get("says")) for r in sorted(mine, key=lambda r: r["equip_dis"])]


def test_an_edit_marks_the_history_found_before_it_until_it_is_judged_again(live):
    """30 -> 60 -> 30 minutes of lookback: after each edit the history found before it is the previous version's,
    said so; a backfill judges it again with the rule as it is. It ends on the 30-minute answer, or the mark.
    Before: the history of a rule edited since was shown as its answer, unmarked."""
    from baler.single import fault_dates

    app, base, h = live
    rule = {**MAT_RULE, "name": "edited", "code": "held(sib('mixed and air and temp and sensor') > 70, 30)",
            "lookback_min": 30}
    rid = requests.post(base + "/rules", headers=h, json=rule).json()["id"]
    try:
        assert requests.post(base + f"/rules/{rid}/backfill", headers=h, json={"days": 3}).json()["ok"]
        first = _marks(base, h, "edited")
        assert first == [("S1 AHU-1", None), ("S1 AHU-2", None)], first
        for look in (60, 30):
            requests.post(base + "/rules", headers=h, json={**rule, "id": rid, "lookback_min": look})
            with app.pool.connection() as conn:
                when = fault_dates.changed_at(conn, rid)[0]
            marked = _marks(base, h, "edited")
            assert all(s and s.startswith("from the previous version: rule changed ") and s.endswith(
                "; not re-checked since") for _e, s in marked), marked
            assert all(r.get("previous_version", {}).get("at") == pytest.approx(when) for r in requests.get(
                base + "/faults", headers=h, params={"range": "pastWeek"}).json()["rows"] if r["rule"] == "edited")
            assert requests.post(base + f"/rules/{rid}/backfill", headers=h, json={"days": 3}).json()["ok"]
            assert _marks(base, h, "edited") == first  # judged again, as it is now: unmarked
        with app.pool.connection() as conn:  # nothing stored was rewritten for the mark: its alarms are the backfill's
            assert conn.execute("SELECT count(*) FROM alarms WHERE rule_id = ? AND backfilled = 0", (rid,)).fetchone()[0] == 0
    finally:
        requests.delete(base + f"/rules/{rid}", headers=h)


def test_only_an_admin_is_offered_recalculate_on_a_marked_fault(live):
    """tests/e2e/single_ui_recalculate.js: the previous-version mark shows to an operator too, its Recalculate
    button only to an admin (the backfill route answers an operator 403). Before: offered to everyone."""
    _app, base, h = live
    rule = {**MAT_RULE, "name": "marked", "code": "held(sib('mixed and air and temp and sensor') > 70, 30)",
            "lookback_min": 30}
    rid = requests.post(base + "/rules", headers=h, json=rule).json()["id"]
    try:
        assert requests.post(base + f"/rules/{rid}/backfill", headers=h, json={"days": 3}).json()["ok"]
        requests.post(base + "/rules", headers=h, json={**rule, "id": rid, "lookback_min": 60})
        assert all(s for _e, s in _marks(base, h, "marked"))
        op = requests.post(base + "/auth/login", json={"email": "operator@example.com", "password": PASS}).json()["token"]
        assert requests.post(base + f"/rules/{rid}/backfill", headers={"Authorization": f"Bearer {op}"},
                             json={"days": 30}).status_code == 403
        _ui("single_ui_recalculate.js", base, 2)
    finally:
        requests.delete(base + f"/rules/{rid}", headers=h)


def test_a_new_rules_undecided_health_check_says_what_it_waits_for(live):
    _app, base, h = live
    rid = requests.post(base + "/rules", headers=h, json={**MAT_RULE, "name": "hs wait"}).json()["id"]
    try:
        r = next(x for x in requests.get(base + "/rules", headers=h).json() if x["id"] == rid)
        says = (r.get("health_safety") or {}).get("says")
        if says is not None:  # undecided: never a bare "not checked yet"
            assert "not checked yet" not in says or "it waits for the background check" in says, says
    finally:
        requests.delete(base + f"/rules/{rid}", headers=h)


def test_the_calculations_rule_form_in_a_browser(live):
    """tests/e2e/single_ui_calc_authoring.js: each shape's own examples, and a rule's Test over the days chosen."""
    _ui("single_ui_calc_authoring.js", live[1], 9)


@pytest.fixture(scope="module")
def fifteen(tmp_path_factory):
    """15 air handlers (3 sites of 5) with 30 days of 15-minute readings on their temperatures."""
    from baler.haystack_import import import_records
    from baler.single import history as hist
    from baler.single.app import App

    app = App(tmp_path_factory.mktemp("fifteen"), graph_in_memory=True)
    recs = json.loads(json.dumps(dataset.records(dataset.Shape(ahus=5, vavs_per_ahu=1, chillers=0, pumps=0,
                                                               boilers=0, meters=0, sites=3))))
    import_records(app.store, [oh.from_hayson(r) for r in recs], "site")
    t0 = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - timedelta(days=30)
    rows = [(U + r["bid"], 80.0 if r["bid"].endswith(".mat") and i % 96 < 40 else 55.0, t0 + timedelta(minutes=15 * i))
            for r in recs if "point" in r and r["bid"].endswith((".dat", ".mat", ".datsp")) and ".vav" not in r["bid"]
            for i in range(30 * 96)]
    with app.pool.connection() as conn:
        hist.write_point_values(conn, rows)
    yield app
    app.close()


def test_the_calculations_test_of_a_rule_takes_at_most_twice_the_alarms_test(fifteen):
    """15 AHUs x 30 days: the Alarms test (POST /rules/history-test, hourly steps) and the Calculations test of the
    same rule (its own step) on the same data; the second within twice the first (and a second's slack)."""
    import time

    from baler.single import alarms, calc_engine, rule_verdict

    app = fifteen
    rule = {**alarms.parse_rule(app, {**MAT_RULE}), "id": "test"}
    t0 = time.perf_counter()
    end = time.time()
    res = alarms.replay(app, rule, end - 30 * 86400, end, step_s=3600)
    v = rule_verdict.verdict(app, rule, res, end - 30 * 86400, end)
    alarms.history_verdict(app, rule, res["intervals"], v, end - 30 * 86400, end)
    a = time.perf_counter() - t0
    t0 = time.perf_counter()
    c = calc_engine.test_run(app, {"name": "t", "shape": "periods", "targets": MAT_RULE["filter"],
                                   "expr": MAT_RULE["code"], "params": {}, "inputs": {}}, None, days=30)
    b = time.perf_counter() - t0
    print(f"alarms test {a:.2f} s, calculations test {b:.2f} s, {c['covered']['says']}")
    assert c["ok"] and c["covered"]["units"] == 15 and c["covered"]["days"] == 30, c
    assert c["verdict"]["in_fault"] == v["in_fault"] if v.get("in_fault") else True
    assert b <= 2 * a + 1, (a, b)


# ------------------------------------------------------------------------------------------------ #504

FNS = {"double": "def double(x):\n    return x * 2\n"}


@pytest.fixture(scope="module")
def saved(live):
    _app, base, h = live
    for name, code in FNS.items():
        r = requests.post(base + "/script/functions", headers=h, json={"name": name, "code": code, "doc": ""})
        assert r.status_code == 200, r.text
    yield live
    for name in FNS:
        requests.delete(base + f"/script/functions/{name}", headers=h)


def _in(place: str, code: str, base: str, h: dict, days: float = 0.1) -> tuple[dict, str]:
    """Run `code` where `place` runs code: (the answer, its error text, "" for none)."""
    hint = {"targets": "ahu and equip", "inputs": "dat = discharge and air and temp and sensor", "expr": "",
            "params": ""}
    if place == "console":
        r = requests.post(base + "/script/run", headers=h, json={"code": code}).json()
    elif place in ("rule_window", "rule_frame"):
        r = requests.post(base + "/rules/history-test", headers=h, json={
            **MAT_RULE, "code": code, "form": "frame" if place == "rule_frame" else "window", "days": days}).json()
    else:
        r = requests.post(base + "/calcs/test", headers=h, json={**_calc("series", hint, "walk"), "expr": code,
                                                                "days": days}).json()
    return r, str(r.get("error") or "") + " " + str(r.get("first_error") or "")


def _use(place: str, name: str) -> str:
    """Code that names `name` in `place` and fails only if the name isn't there."""
    have = f"({name} is not None)"
    return {"console": have, "rule_window": f"(his > 1e9) & {have}", "rule_frame": f"(his > 1e9) & {have}",
            "series": f"dat * 0 + (1 if {have} else 0)"}[place]


def test_every_name_works_in_every_place_the_table_says_and_only_there(saved):
    """code_places.table() is what the reference and the errors say; this walks every (place, name) pair through
    the place's own runtime. Before: fn and held did not exist in a computed point, held not in the console or a
    window rule, and nothing said where each worked."""
    from baler.single import code_places

    _app, base, h = saved
    table = code_places.table()
    wrong = []
    import builtins

    # a name Python itself has (help) is there in every place: what the table says of it is the console's own
    for name in sorted(n for n in [*table, *code_places.EVERYWHERE] if not hasattr(builtins, n)):
        for place in code_places.PLACES:
            _r, err = _in(place, _use(place, name), base, h)
            works = f"name '{name}' is not defined" not in err
            said = name in code_places.EVERYWHERE or place in table[name]
            if works != said:
                wrong.append((name, place, works, err[:200]))
    assert not wrong, wrong


def test_saved_functions_and_held_mean_the_same_in_every_place(saved):
    _app, base, h = saved
    # fn.double: twice its argument, everywhere
    assert requests.post(base + "/script/run", headers=h, json={"code": "fn.double(21)"}).json()["value"] == 42
    hint = {"targets": "ahu and equip", "inputs": "dat = discharge and air and temp and sensor", "expr": "", "params": ""}
    c = requests.post(base + "/calcs/test", headers=h, json={**_calc("series", hint, "fn"), "expr": "fn.double(dat)",
                                                            "days": 1}).json()
    assert c["ok"] and {v for v in c["v"] if v is not None} == {110.0}, c
    for place, last in (("rule_window", ".iloc[-1]"), ("rule_frame", "")):  # a window rule answers per point now
        r, err = _in(place, f"(fn.double(his) > 100){last}", base, h, days=1)  # 55 °F doubled: every unit in fault
        assert r.get("ok") and not err.strip() and r["verdict"]["in_fault"] == 4, (place, r)
        r, err = _in(place, f"held(his > 50, 30){last}", base, h, days=1)
        assert r.get("ok") and not err.strip() and r["verdict"]["in_fault"] == 4, (place, r)
    # held: true after 30 minutes without a break, in the console and a computed point alike
    ex = "t = pd.date_range('2026-06-01', periods=4, freq='15min', tz='UTC')\nheld(pd.Series([True, True, True, False], index=t), 30).tolist()"
    assert requests.post(base + "/script/run", headers=h, json={"code": ex}).json()["value"] == [False, False, True, False]
    c = requests.post(base + "/calcs/test", headers=h, json={**_calc("series", hint, "held"),
                                                            "expr": "held(dat > 50, 30).astype(float)", "days": 1}).json()
    vals = [v for v in c["v"] if v is not None]
    assert c["ok"] and vals[0] == 0.0 and vals[-1] == 1.0 and set(vals) == {0.0, 1.0}, c  # false until held 30 min


def test_each_place_names_each_name_once():
    from baler.single import code_places

    for place in code_places.PLACES:
        got = code_places.names(place)
        assert len(got) == len(set(got)) and got == sorted(got), (place, got)
        assert "np" in got and "pd" in got


def test_the_reference_and_the_save_dialog_say_where_each_name_works(saved):
    from baler.single import code_places

    _app, base, h = saved
    ref = {e["name"]: e for e in requests.get(base + "/script/reference", headers=h).json()}
    for name in ("fn", "held", "his_read"):
        assert ref[name]["where"] == code_places.where(name), name
    assert len(ref["fn"]["where"]) == len(code_places.PLACES) and "offline" in ref["fn"]["not_there"]
    _ui("single_ui_fn_places.js", base, 2)


# ------------------------------------------------------------------------------------------------ #611

def _token(base: str, email: str) -> dict:
    tok = requests.post(base + "/auth/login", json={"email": email, "password": PASS}).json()["token"]
    return {"Authorization": f"Bearer {tok}"}


TESTS_OF_CODE = {  # each route that runs code from the request without saving it, with a body that works
    "/rules/history-test": {**MAT_RULE, "days": 1},
    "/calcs/test": {"name": "grant", "shape": "periods", "targets": MAT_RULE["filter"], "expr": MAT_RULE["code"],
                    "form": "frame", "lookback_min": 60, "days": 1},
}


def test_testing_code_not_saved_needs_the_grant_to_save_code(live):
    """An admin without the code grant (a new admin: whoever else holds it is left as is) is refused each test of
    unsaved code, in words a person can read; one with it is answered; an operator and a viewer are refused as before.
    Before: any admin could run any code through a test."""
    app, base, h = live
    for email, role in (("nogrant@example.com", "admin"), ("viewer611@example.com", "viewer")):
        if not any(u["email"] == email for u in app.accounts.list_users()):
            app.accounts.create_user(email, PASS, role)
    me = requests.get(base + "/auth/me", headers=_token(base, "nogrant@example.com")).json()
    assert me["may_save_code"] is False
    for path, body in TESTS_OF_CODE.items():
        r = requests.post(base + path, headers=_token(base, "nogrant@example.com"), json=body)
        assert r.status_code == 403, (path, r.text)
        assert r.json()["error"].startswith("Testing code needs the permission to save code: this account may not "
                                            "save code"), r.json()
        for email in ("operator@example.com", "viewer611@example.com"):
            assert requests.post(base + path, headers=_token(base, email), json=body).status_code == 403, (path, email)
        ok = requests.post(base + path, headers=h, json=body)
        assert ok.status_code == 200 and ok.json()["ok"], (path, ok.text)
    _ui("single_ui_test_grant.js", base, 3)  # the forms' Test buttons are off for this admin, and say why


def test_a_test_of_a_rule_writes_no_history(live):
    """Rule code has his_write (code_places): run as a test (over history, by the calculations form, or Test now),
    every write it asks for is refused and nothing is stored. Before: a test wrote history."""
    from baler import haystack_api as ha
    from baler.single import history as hist

    app, base, h = live
    sp = app.backend.read_filter("discharge and air and temp and sp", None)[0]
    uri, ref = ha.ref_to_uri(str(sp["id"].id)), str(sp["id"].id)
    write = (f"(len([his_write('{ref}', pd.Series([611.0], index=[pd.Timestamp.now(tz='UTC').floor('min')]))]) >= 0)")
    code = f"(his > 1e9) & {write}"

    def wrote() -> int:
        with app.pool.connection() as conn:
            _ts, vals = hist.read_arrays(conn, uri, 0, 2**62)
        return sum(1 for v in vals if v == 611.0)

    rid = requests.post(base + "/rules", headers=h, json={**MAT_RULE, "name": "writes", "code": code}).json()["id"]
    try:
        answers = [
            requests.post(base + "/rules/history-test", headers=h, json={**MAT_RULE, "code": code, "days": 1}).json(),
            requests.post(base + "/rules/history-test", headers=h,
                          json={**MAT_RULE, "code": f"((his > 1e9) & {write}).iloc[-1]", "form": "window",
                                "days": 1}).json(),
            requests.post(base + "/calcs/test", headers=h, json={**TESTS_OF_CODE["/calcs/test"], "expr": code}).json(),
            requests.post(base + f"/rules/{rid}/test", headers=h).json()]
        said = json.dumps(answers)
        assert wrote() == 0, said
        assert said.count("a test writes nothing") >= len(answers), said
    finally:
        requests.delete(base + f"/rules/{rid}", headers=h)
