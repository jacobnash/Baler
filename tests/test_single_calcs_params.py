"""Calculations step 3: parameters (calc_params). Each case worked by hand: an override at each scope and which
one wins, the tuning table's values, sources and statuses, an override that recomputes only the targets whose
value it changes (a series calc and a rule), clearing it, the audit, and what is refused."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

from baler.single import calc_engine, calc_params, calcs
from baler.single import history as hist
from baler.single.calcs import CalcError

T0 = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
M = timedelta(minutes=1)
Q = timedelta(minutes=15)
WHO = "admin@example.com"


def _rec(i, **tags):
    out = {"id": {"_kind": "ref", "val": i}, "dis": i.upper()}
    for k, v in tags.items():
        out[k] = {"_kind": "marker"} if v is True else {"_kind": "ref", "val": v[1:]} if str(v).startswith("@") else v
    return out


def _point(i, equip, site, unit, *markers):
    return _rec(i, point=True, his=True, kind="Number", unit=unit, equipRef="@" + equip, siteRef="@" + site,
                tz="Toronto", **dict.fromkeys(markers, True))


RECS = [_rec("s1", site=True, tz="Toronto"), _rec("s2", site=True, tz="Toronto"),
        _rec("s1.ahu1", equip=True, ahu=True, siteRef="@s1"), _rec("s1.ahu2", equip=True, ahu=True, siteRef="@s1"),
        _rec("s2.ahu1", equip=True, ahu=True, siteRef="@s2"),
        *[_point(f"{e}.dat", e, e[:2], "°F", "discharge", "air", "temp", "sensor") for e in ("s1.ahu1", "s1.ahu2", "s2.ahu1")],
        _rec("s1.vav1", equip=True, vav=True, siteRef="@s1"), _rec("s1.vav2", equip=True, vav=True, siteRef="@s1"),
        _rec("s1.fcu1", equip=True, fcu=True, siteRef="@s1"),
        *[_point(f"{e}.zat", e, "s1", "°F", "zone", "air", "temp", "sensor") for e in ("s1.vav1", "s1.vav2", "s1.fcu1")]]
OFFSET = {"name": "Offset", "targets": "ahu and equip", "inputs": {"dat": {"filter": "discharge and air and temp and sensor"}},
          "expr": "dat * gain", "precision": 2,
          "params": {"gain": {"type": "number", "default": 1, "min": 0, "max": 10, "doc": "scales the reading"}}}
WARM = {"name": "Zone too warm", "shape": "periods", "targets": "zone and air and temp and sensor",
        "expr": "his > limit", "lookback_min": 60, "step": 900, "severity": "warning",
        "params": {"limit": {"type": "number", "unit": "°F", "default": 75, "min": 50, "max": 95}}}


def uri(i):
    return f"urn:point:haystack/site/{i}"


@pytest.fixture
def app(tmp_path):
    from baler.haystack_import import import_records
    from baler.single.app import App

    a = App(tmp_path / "data", graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in RECS], "site")
    yield a
    a.close()


def write(app, i, samples):
    """The test's readings, as the test's setup writes them (conftest), also from a thread the test starts: a new
    thread's context has no writer, and a write under none is refused (review 4 of c20b640, M1)."""
    from contextlib import nullcontext

    with (nullcontext() if hist.WRITER.get() else hist.writer("engine", "test setup")), app.pool.connection() as conn:
        hist.write_point_values(conn, [(uri(i), v, t, None) for t, v in samples])


def values(app, cid, equip):
    with app.pool.connection() as conn:
        _ts, vals = hist.read_arrays(conn, calcs.output_uri(cid, f"urn:equip:haystack:site:{equip}"))
    return [float(v) for v in vals]


def ms(k, step=M, extra=0):
    return int((T0 + k * step).timestamp() * 1000) + extra * 1000


def spans(app, cid):
    with app.pool.connection() as conn:
        return dict(conn.execute("SELECT target, params_hash FROM calc_spans WHERE calc_id = ?", (cid,)).fetchall())


def offset(app):
    for e in ("s1.ahu1", "s1.ahu2", "s2.ahu1"):
        write(app, f"{e}.dat", [(T0 + k * M, 55.0 + k) for k in range(3)])
    cid = calcs.save(app, OFFSET, WHO)["id"]
    calc_engine.tick(app, ms(4))
    assert all(values(app, cid, e) == [55.0, 56.0, 57.0] for e in ("s1.ahu1", "s1.ahu2", "s2.ahu1"))
    return cid


def test_the_most_specific_override_wins_and_the_table_says_where_each_value_came_from(app):
    cid = offset(app)
    calc_params.set_override(app, cid, "gain", "portfolio", None, 5, WHO, "a calibration")
    calc_params.set_override(app, cid, "gain", "site", "s2", 6, WHO)
    calc_params.set_override(app, cid, "gain", "equipType", "ahu", 7, WHO, "all air handlers")
    calc_params.set_override(app, cid, "gain", "equip", "@s1.ahu2", 8, WHO, "night setback")
    t = calc_params.table(app, cid)
    got = {r["dis"]: (r["values"]["gain"]["value"], r["values"]["gain"]["source"].split(",")[0]) for r in t["rows"]}
    # equip beats equip type beats site beats portfolio
    assert got == {"S1.AHU1": (7, "equip type ahu"), "S1.AHU2": (8, "equip S1.AHU2"), "S2.AHU1": (7, "equip type ahu")}
    assert "set by admin@example.com" in t["rows"][1]["values"]["gain"]["source"]
    assert t["rows"][1]["values"]["gain"]["source"].endswith(": night setback")
    calc_params.clear_override(app, cid, "gain", "equipType", "ahu", WHO)
    got = {r["dis"]: r["values"]["gain"]["value"] for r in calc_params.table(app, cid)["rows"]}
    assert got == {"S1.AHU1": 5, "S1.AHU2": 8, "S2.AHU1": 6}
    calc_params.clear_override(app, cid, "gain", "portfolio", None, WHO)
    t = calc_params.table(app, cid)
    assert t["rows"][0]["values"]["gain"] == {"value": 1, "source": "default", "overridden": False}
    assert [p["name"] for p in t["params"]] == ["gain"]


def test_an_override_on_one_equip_recomputes_that_equip_only_and_clearing_it_puts_it_back(app):
    cid = offset(app)
    before = spans(app, cid)
    out = calc_params.set_override(app, cid, "gain", "equip", "s1.ahu2", 2, WHO, "reads half")
    assert (out["targets"], out["before"]) == (1, None)
    t = calc_params.table(app, cid)
    assert t["counts"] == {"ok": 2, "recomputing": 1}
    calc_engine.tick(app, ms(5))
    assert values(app, cid, "s1.ahu2") == [110.0, 112.0, 114.0]
    assert values(app, cid, "s1.ahu1") == [55.0, 56.0, 57.0] and values(app, cid, "s2.ahu1") == [55.0, 56.0, 57.0]
    after = spans(app, cid)
    assert after["urn:equip:haystack:site:s1.ahu2"].startswith("p:")
    # the others were not recomputed: their spans are as they were
    for e in ("s1.ahu1", "s2.ahu1"):
        assert after[f"urn:equip:haystack:site:{e}"] == before[f"urn:equip:haystack:site:{e}"]
    assert calc_params.table(app, cid)["counts"] == {"ok": 3}
    # a new reading on it is computed with the override
    write(app, "s1.ahu2.dat", [(T0 + 3 * M, 60.0)])
    calc_engine.tick(app, ms(6))
    assert values(app, cid, "s1.ahu2") == [110.0, 112.0, 114.0, 120.0]
    calc_params.clear_override(app, cid, "gain", "equip", "s1.ahu2", WHO, "fixed the sensor")
    calc_engine.tick(app, ms(7))
    assert values(app, cid, "s1.ahu2") == [55.0, 56.0, 57.0, 60.0]
    audit = calc_params.audit(app, cid)
    assert [(a["before"], a["after"], a["targets"], a["reason"]) for a in audit] == [
        (2, None, 1, "fixed the sensor"), (None, 2, 1, "reads half")]


def zat(app, e, levels):
    write(app, f"{e}.zat", [(T0 + k * Q, v) for k, v in enumerate(levels)])


def faults(app, cid):
    with app.pool.connection() as conn:
        return conn.execute("SELECT id, point_uri, opened_at, cleared_at FROM alarms WHERE calc_id = ? "
                            "ORDER BY point_uri, opened_at", (cid,)).fetchall()


def at(k):
    return (T0 + k * Q).timestamp()


def test_a_rules_override_rejudges_only_the_points_it_moves_over_everything_stored(app):
    # each zone: 72, 78, 78, 72 (over 75 from 1 to 3); vav2 at 80 is never over
    for e in ("s1.vav1", "s1.vav2", "s1.fcu1"):
        zat(app, e, [72.0, 78.0, 78.0, 72.0, 72.0])
    cid = calcs.save(app, WARM, WHO)["id"]
    calc_engine.tick(app, ms(4, Q, 120))
    before = faults(app, cid)
    assert [(u.rsplit("/", 1)[1], o, c) for _i, u, o, c in before] == [
        ("s1.fcu1.zat", at(1), at(3)), ("s1.vav1.zat", at(1), at(3)), ("s1.vav2.zat", at(1), at(3))]
    out = calc_params.set_override(app, cid, "limit", "equip", "s1.vav2", 80, WHO)
    assert out["targets"] == 1
    calc_engine.tick(app, ms(4, Q, 180))
    after = faults(app, cid)
    assert [(u.rsplit("/", 1)[1], o, c) for _i, u, o, c in after] == [
        ("s1.fcu1.zat", at(1), at(3)), ("s1.vav1.zat", at(1), at(3))]
    assert [r[0] for r in after] == [r[0] for r in before if not r[1].endswith("vav2.zat")]  # untouched rows
    # an equip-type override: the fcu at 70 is over from the first reading (72), and still is at 79. Then the
    # live pass carries on for all three: vav1 over 75 again at 79, vav2 not (79 is not over 80)
    calc_params.set_override(app, cid, "limit", "equipType", "fcu", 70, WHO)
    for e in ("s1.fcu1", "s1.vav1", "s1.vav2"):
        write(app, f"{e}.zat", [(T0 + 5 * Q, 79.0)])
    calc_engine.tick(app, ms(6, Q, 120))
    got = [(u.rsplit("/", 1)[1], o, c) for _i, u, o, c in faults(app, cid)]
    assert got == [("s1.fcu1.zat", at(0), None), ("s1.vav1.zat", at(1), at(3)), ("s1.vav1.zat", at(5), None)]
    rows = {r["dis"]: (r["values"]["limit"]["value"], r["status"]) for r in calc_params.table(app, cid)["rows"]}
    assert rows == {"S1.FCU1.ZAT": (70, "in fault"), "S1.VAV1.ZAT": (75, "in fault"), "S1.VAV2.ZAT": (80, "ok")}


def test_a_fault_whose_override_was_cleared_says_it_is_judged_again_and_the_next_pass_ends_it(app):
    # QA B9: a fault outlived its cleared override in /faults with nothing to say why; and the pass that judged
    # it again cut it at the judged edge and kept it open from there until a new reading was judged
    from baler.single import faults as fault_history

    def flags():
        f = fault_history.history(app, "2026-06-01")
        return {r["equip_dis"]: (r["open"], r["rejudging"]) for r in f["rows"]}

    for e in ("s1.vav1", "s1.vav2"):
        zat(app, e, [72.0, 72.0, 72.0, 72.0, 72.0])
    cid = calcs.save(app, WARM, WHO)["id"]
    calc_params.set_override(app, cid, "limit", "equip", "s1.vav2", 70, WHO, reason="sensor reads high")
    calc_engine.tick(app, ms(4, Q, 120))
    assert flags() == {"S1.VAV2": (True, None)}  # in fault at 70 and judged with it: nothing waiting
    calc_params.clear_override(app, cid, "limit", "equip", "s1.vav2", WHO, reason="sensor fixed")
    assert flags() == {"S1.VAV2": (True, "an override changed for 1 of its points: the next pass judges it again")}
    calc_engine.tick(app, ms(4, Q, 180))  # no new reading: the pass judges it again over what it judged
    assert faults(app, cid) == [] and flags() == {}  # at 75 it never was: gone, not left open from the edge


def test_the_being_judged_again_flag_counts_every_point_of_a_fault_not_only_the_twenty_listed(app, monkeypatch):
    # review of QA B9: the flag was matched against point_ids, which lists only the first 20
    from types import SimpleNamespace

    from baler.single import faults as fault_history

    pids = [f"urn:point:p{i:02d}" for i in range(25)]
    monkeypatch.setattr(fault_history, "_records", lambda app, ids: {
        i: {"equipRef": SimpleNamespace(id="e1"), "siteRef": SimpleNamespace(id="s1")} for i in ids if i in pids})
    from baler import haystack_api as ha

    rows = [("r1", ha.ref_to_uri(p), at(0), at(1), 0) for p in pids]
    out = fault_history.summarize(app, rows, at(0), at(2), {"r1": {"name": "R", "cost_per_hour": 1.0}},
                                  waiting={"r1": {pids[23]}})
    [r] = out["rows"]
    assert r["points"] == 25 and pids[23] not in r["point_ids"]
    assert r["rejudging"] == "an override changed for 1 of its points: the next pass judges it again"


def test_a_fault_history_load_works_out_what_waits_to_be_judged_again_only_when_something_changed(app, monkeypatch):
    # review of QA B9: every /faults load read every equip for each calc with overrides
    from baler.single import faults as fault_history

    for e in ("s1.vav1", "s1.vav2"):
        zat(app, e, [72.0, 72.0, 72.0, 72.0, 72.0])
    cid = calcs.save(app, WARM, WHO)["id"]
    calc_params.set_override(app, cid, "limit", "equip", "s1.vav2", 70, WHO, reason="sensor reads high")
    calc_engine.tick(app, ms(4, Q, 120))
    calls, real = [], calc_params.values
    monkeypatch.setattr(calc_params, "values", lambda *a: calls.append(1) or real(*a))
    assert fault_history.rejudging(app) == {} and len(calls) == 1
    assert fault_history.rejudging(app) == {} and len(calls) == 1  # nothing changed: not worked out again
    calc_params.clear_override(app, cid, "limit", "equip", "s1.vav2", WHO, reason="sensor fixed")
    assert fault_history.rejudging(app) == {f"calc:{cid}": {"urn:point:haystack~2Fsite~2Fs1.vav2.zat"}}
    assert len(calls) == 2


def test_a_fault_history_load_racing_an_override_change_never_serves_or_keeps_the_older_answer(app, monkeypatch):
    # peer review of the B9 cache: a load that began before an override changed (its values() then reads the
    # new overrides) must not store its mixed answer over the newer one, nor return the older answer
    from baler.single import faults as fault_history

    for e in ("s1.vav1", "s1.vav2"):
        zat(app, e, [72.0, 72.0, 72.0, 72.0, 72.0])
    cid = calcs.save(app, WARM, WHO)["id"]
    calc_params.set_override(app, cid, "limit", "equip", "s1.vav2", 70, WHO, reason="sensor reads high")
    calc_engine.tick(app, ms(4, Q, 120))
    real, newer, raced = calc_params.values, {}, []

    def racing(*a):
        if not raced:  # meanwhile: the override is cleared and a second load works out the newer answer
            raced.append(1)
            calc_params.clear_override(app, cid, "limit", "equip", "s1.vav2", WHO, reason="sensor fixed")
            newer.update(fault_history.rejudging(app))
        return real(*a)

    monkeypatch.setattr(calc_params, "values", racing)
    first = fault_history.rejudging(app)  # the load that began before the change
    want = {f"calc:{cid}": {"urn:point:haystack~2Fsite~2Fs1.vav2.zat"}}
    assert newer == want and first == want  # both answer for the state after the change
    calls = []
    monkeypatch.setattr(calc_params, "values", lambda *a: calls.append(1) or real(*a))
    assert fault_history.rejudging(app) == want and calls == []  # the newer answer kept, not overwritten by the older


def test_the_fault_history_page_says_a_fault_is_being_judged_again_in_a_browser(app):
    """tests/e2e/single_ui_fault_rejudging.js"""
    import os
    import subprocess
    import threading
    from pathlib import Path

    from baler.single.app import make_server

    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    for e in ("s1.vav1", "s1.vav2"):
        zat(app, e, [72.0, 72.0, 72.0, 72.0, 72.0])
    cid = calcs.save(app, WARM, WHO)["id"]
    calc_params.set_override(app, cid, "limit", "equip", "s1.vav2", 70, WHO, reason="sensor reads high")
    calc_engine.tick(app, ms(4, Q, 120))
    calc_params.clear_override(app, cid, "limit", "equip", "s1.vav2", WHO, reason="sensor fixed")
    app.accounts.create_user("admin@example.com", "rejudge-pass-1", "admin")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    script = Path(__file__).resolve().parent / "e2e" / "single_ui_fault_rejudging.js"
    proc = subprocess.Popen(["node", str(script)], env={**os.environ, "BASE": f"http://127.0.0.1:{srv.server_address[1]}",
                                                        "PASS": "rejudge-pass-1", "SHOTS": os.environ.get("BALER_UI_SHOTS", "")},
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        lines = []
        for line in proc.stdout:
            lines.append(line)
            if line.startswith("PASS1"):
                break
        assert lines and lines[-1].startswith("PASS1"), "".join(lines) + proc.stderr.read()
        calc_engine.tick(app, ms(4, Q, 180))
        proc.stdin.write("next\n")
        proc.stdin.flush()
        out, err = proc.communicate(timeout=120)
        lines.append(out)
        assert proc.returncode == 0, "".join(lines) + err
        assert sum(x.startswith("ok ") for x in "".join(lines).splitlines()) == 4, "".join(lines)
    finally:
        if proc.poll() is None:
            proc.kill()
        srv.shutdown()


def test_the_table_lists_the_calc_wide_settings_with_their_source(app):
    cid = calcs.save(app, {**WARM, "step": 300, "lag_s": 30}, WHO)["id"]
    s = {x["name"]: (x["value"], x["source"]) for x in calc_params.table(app, cid)["settings"]}
    assert s["step"] == (300, "calc") and s["lag_s"] == (30, "calc") and s["lookback_min"] == (60, "default")
    assert s["severity"] == ("warning", "default")


def test_what_an_override_refuses(app):
    cid = offset(app)
    with pytest.raises(CalcError, match="no parameter 'offset': it has gain"):
        calc_params.set_override(app, cid, "offset", "site", "s1", 1, WHO)
    with pytest.raises(CalcError, match="scope is one of equip, equipType, site, portfolio"):
        calc_params.set_override(app, cid, "gain", "floor", "s1", 1, WHO)
    with pytest.raises(CalcError, match="outside"):
        calc_params.set_override(app, cid, "gain", "site", "s1", 99, WHO)
    with pytest.raises(CalcError, match="is a number"):
        calc_params.set_override(app, cid, "gain", "site", "s1", "warm", WHO)
    with pytest.raises(CalcError, match="names the site"):
        calc_params.set_override(app, cid, "gain", "site", "", 1, WHO)
    assert calc_params.audit(app, cid) == []


def test_the_routes_for_versions_diff_and_params_keep_to_roles(app):
    import threading

    import requests

    from baler.single.app import make_server

    cid = offset(app)
    for role in ("admin", "viewer"):
        app.accounts.create_user(f"{role}@example.com", "correct-horse-9", role)
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        def hdr(who):
            t = requests.post(base + "/auth/login", json={"email": who, "password": "correct-horse-9"}).json()["token"]
            return {"Authorization": "Bearer " + t}
        a, v = hdr("admin@example.com"), hdr("viewer@example.com")
        body = {"param": "gain", "scope": "equip", "ref": "s1.ahu2", "value": 2, "reason": "reads half"}
        assert requests.post(f"{base}/calcs/{cid}/params", headers=v, json=body).status_code == 403
        r = requests.post(f"{base}/calcs/{cid}/params", headers=a, json=body)
        assert r.status_code == 200 and r.json()["targets"] == 1
        r = requests.post(f"{base}/calcs/{cid}/params", headers=a, json={**body, "value": 99})
        assert r.status_code == 400 and "outside" in r.json()["error"]
        assert requests.get(f"{base}/calcs/{cid}/params", headers=v).status_code == 403  # as a calc's params
        t = requests.get(f"{base}/calcs/{cid}/params", headers=a).json()
        assert t["counts"] == {"ok": 2, "recomputing": 1}
        assert requests.get(f"{base}/calcs/{cid}/params/audit", headers=a).json()[0]["after"] == 2
        # a change to the logic: pending, computed, diffed, accepted
        assert requests.post(f"{base}/calcs", headers=a, json={**OFFSET, "id": cid, "expr": "dat * gain + 1"}).json()[
            "state"] == "pending"
        calc_engine.tick(app, ms(5))
        calc_engine.tick(app, ms(6))
        vs = requests.get(f"{base}/calcs/{cid}/versions", headers=a).json()
        assert [(x["version"], x["state"]) for x in vs] == [(1, "current"), (2, "pending")]
        assert vs[1]["progress"]["state"] == "ready"
        assert requests.get(f"{base}/calcs/{cid}/diff?version=2", headers=v).status_code == 403
        d = requests.get(f"{base}/calcs/{cid}/diff?version=2", headers=a).json()
        assert (d["targets"], d["targets_changed"]) == (3, 3)
        assert requests.post(f"{base}/calcs/{cid}/versions/2/accept", headers=v, json={}).status_code == 403
        assert requests.post(f"{base}/calcs/{cid}/versions/2/accept", headers=a, json={}).status_code == 400  # no reason
        assert requests.post(f"{base}/calcs/{cid}/versions/2/accept", headers=a,
                             json={"reason": "checked"}).json()["state"] == "current"
        r = requests.post(f"{base}/calcs/{cid}/versions/2/accept", headers=a, json={"reason": "again"})
        assert r.status_code == 409 and "isn't ready" in r.json()["error"]
        # the override carried into the new version: s1.ahu2 at gain 2, plus 1
        assert values(app, cid, "s1.ahu2") == [111.0, 113.0, 115.0]
        assert values(app, cid, "s1.ahu1") == [56.0, 57.0, 58.0]
        assert requests.get(f"{base}/calcs/storage", headers=a).status_code == 200
    finally:
        srv.shutdown()


def test_a_shorter_step_alarms_within_a_minute_or_two_where_15_minutes_would_wait(app):
    # vav1 (the others have no readings): 72 then 78 from 12:01; judged a lag (60 s) after each moment. At 12:04 a 1-minute step has judged 12:01 to
    # 12:03 and opened the fault at 12:01; a 15-minute step's next moment is 12:15, so nothing yet
    write(app, "s1.vav1.zat", [(T0, 72.0), *[(T0 + k * M, 78.0) for k in range(1, 4)]])
    quick = calcs.save(app, {**WARM, "name": "quick", "step": 60, "params": {}, "expr": "his > 75"}, WHO)["id"]
    slow = calcs.save(app, {**WARM, "name": "slow", "params": {}, "expr": "his > 75"}, WHO)["id"]
    calc_engine.tick(app, ms(1, M, 1))  # the first pass: the history so far (12:00, nothing over)
    calc_engine.tick(app, ms(4, M, 1))
    assert [(o, c) for _i, _u, o, c in faults(app, quick)] == [((T0 + M).timestamp(), None)]
    assert faults(app, slow) == []
    calc_engine.tick(app, ms(16, M, 1))
    assert [(o, c) for _i, _u, o, c in faults(app, slow)] == [(T0.timestamp() + 900, None)]  # first seen at 12:15


def test_the_quick_pack_rules_keep_their_shorter_step_when_moved_to_calcs():
    from baler.single import calc_periods, rule_packs

    steps = {k: r["step"] for k, r in rule_packs.RULES.items() if r["step"] != 900}
    assert steps == {"ahu_fan_mismatch": 60, "chiller_mismatch": 60, "meter_voltage": 300, "sensor_stale": 300}
    for k in ("ahu_fan_mismatch", "sensor_stale", "ahu_dat_sp"):
        r = rule_packs.RULES[k]
        rule = {"id": 1, "name": r["name"], "filter": r["filter"], "code": r["code"], "severity": r["severity"],
                "form": "frame", "lookback_min": r["lookback_min"], "pack_rule": k}
        assert calc_periods._from_rule(rule)["step"] == r["step"]
        assert calc_periods._from_rule({**rule, "code": r["code"] + " & True"})["step"] == 900  # edited: the default
