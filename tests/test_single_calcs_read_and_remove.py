"""#568: a calculation's version read as text and compared with another, a pending version naming the units and
periods it adds and removes, and the words a delete asks with (what goes, what stays, what reads it)."""

from __future__ import annotations

import threading

import pytest

pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

import test_single_calcs_versions as V
from test_single_calcs_versions import SPREAD, WARM, WHO, now_ms, spread

from baler.single import calc_engine, calc_versions, calcs, dashboards

app = V.app


def test_any_version_reads_as_text_and_compares_with_another_line_by_line(app):
    cid = spread(app)
    calcs.save(app, {**SPREAD, "id": cid, "expr": "(dat - sp) * 2\n", "unit": "°F"}, WHO)
    one, two = calc_versions.version_code(app, cid, 1), calc_versions.version_code(app, cid, 2, against=1)
    assert one["state"] == "current" and one["text"].endswith("expr:\ndat - sp\n") and "diff" not in one
    assert "inputs.dat: " in one["text"] and "targets: " in one["text"]
    assert two["state"] == "pending" and two["same"] is False
    assert "-dat - sp" in two["diff"] and "+(dat - sp) * 2" in two["diff"] and '+unit: "°F"' in two["diff"]
    assert calc_versions.version_code(app, cid, 1, against=1)["same"] is True
    with pytest.raises(calc_versions.VersionError, match="no version 9"):
        calc_versions.version_code(app, cid, 9)


def test_a_pending_rule_names_each_unit_and_period_it_adds_changes_or_removes(app):
    V.zat(app, *enumerate([72.0, 76.0, 76.0, 74.5, 72.0, 74.5, 74.5, 72.0]))
    cid = calcs.save(app, WARM, WHO)["id"]
    calc_engine.tick(app, V.ms(7))
    calcs.save(app, {**WARM, "id": cid, "expr": "his > 74"}, WHO)
    calc_engine.tick(app, V.ms(7, 180))
    calc_engine.tick(app, V.ms(7, 240))
    d = calc_versions.diff(app, cid, 2)
    [ad], [ch] = d["added_periods"], d["changed_periods"]
    assert ad["dis"] == ch["dis"] == "S1.VAV1.ZAT"  # the unit's name, not only its id
    calc_versions.reject(app, cid, 2, WHO)
    calcs.save(app, {**WARM, "id": cid, "expr": "his > 99"}, WHO)  # finds nothing: the live period goes
    calc_engine.tick(app, V.ms(7, 300))
    calc_engine.tick(app, V.ms(7, 360))
    [gone] = calc_versions.diff(app, cid, 3)["removed_periods"]
    assert gone["dis"] == "S1.VAV1.ZAT" and gone["start"] and gone["open"] is False


def test_a_pending_series_names_the_unit_it_adds(app):
    from baler.haystack_import import import_records

    one = {**SPREAD, "targets": 'ahu and equip and dis=="S1.AHU1"'}
    cid = spread_of(app, one)
    import_records(app.store, [V.oh.from_hayson(r) for r in (
        V._rec("s1.ahu2", equip=True, ahu=True, siteRef="@s1"),
        V._point("s1.ahu2.dat", "s1.ahu2", "°F", "discharge", "air", "temp", "sensor"),
        V._point("s1.ahu2.datsp", "s1.ahu2", "°F", "discharge", "air", "temp", "sp"))], "site")
    V.write(app, "s1.ahu2.dat", *[(V.T0 + k * V.M, 60.0 + k) for k in range(4)])
    V.write(app, "s1.ahu2.datsp", (V.T0, 55.0))
    calcs.save(app, {**SPREAD, "id": cid}, WHO)  # every unit now
    for k in (6, 7, 8):
        calc_engine.tick(app, now_ms(k))
    d = calc_versions.diff(app, cid, 2)
    assert [t["dis"] for t in d["targets_added"]] == ["S1.AHU2"] and d["targets_dropped_dis"] == []


def spread_of(app, definition):
    V.write(app, "s1.ahu1.dat", *[(V.T0 + k * V.M, 55.0 + k) for k in range(4)])
    V.write(app, "s1.ahu1.datsp", (V.T0, 55.0))
    cid = calcs.save(app, definition, WHO)["id"]
    calc_engine.tick(app, now_ms(5))
    return cid


def test_removal_says_what_goes_what_stays_and_what_reads_it(app):
    cid = spread(app)
    says = calcs.removal(app, cid)
    assert says["versions"] == 1 and says["kept_days"] == 7 and says["blocked"] is None and says["used_by"] == []
    text = " ".join(says["says"])
    assert "put aside for 7 days" in text and "values already in them stay" in text
    dashboards.save(app, {"name": "Ops", "tiles": [{"type": "chart", "title": "Out", "filter": "computed"}]}, WHO)
    assert any('dashboard "Ops" tile "Out"' in x for x in calcs.removal(app, cid)["used_by"])
    other = calcs.save(app, {**SPREAD, "name": "Twice", "inputs": {"o": {"calc": cid}}, "expr": "o * 2"}, WHO)["id"]
    blocked = calcs.removal(app, cid)["blocked"]
    assert f"calc {other} (Twice) reads it" in blocked


def test_the_routes_are_for_operators_and_admins_and_never_for_a_reader_limited_to_some_sites(app):
    import requests

    from baler.single.app import make_server

    cid = spread(app)
    calcs.save(app, {**SPREAD, "id": cid, "expr": "(dat - sp) * 2"}, WHO)
    PW = "correct-horse-9"
    app.accounts.create_user("admin@example.com", PW, "admin")
    app.accounts.create_user("op@example.com", PW, "operator")
    app.accounts.create_user("view@example.com", PW, "viewer")
    app.accounts.create_user("lim@example.com", PW, "operator", sites=["urn:equip:haystack:site:s1"])
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def get(who, path):
        t = requests.post(base + "/auth/login", json={"email": f"{who}@example.com", "password": PW}).json()["token"]
        return requests.get(base + path, headers={"Authorization": "Bearer " + t})
    try:
        code = f"/calcs/{cid}/versions/2/code?against=1"
        for who in ("admin", "op"):
            r = get(who, code)
            assert r.status_code == 200 and "+(dat - sp) * 2" in r.json()["diff"]
        assert get("view", code).status_code == 403  # viewers read outputs, not code
        lim = get("lim", code)
        assert lim.status_code == 403 and "(dat - sp)" not in lim.text  # the whole change trail is refused to them
        assert get("admin", f"/calcs/{cid}/versions/7/code").status_code == 404
        assert get("admin", f"/calcs/{cid}/versions/2/code?against=x").status_code == 400
        assert get("admin", f"/calcs/{cid}/removal").json()["versions"] == 2
        for who in ("op", "view", "lim"):
            assert get(who, f"/calcs/{cid}/removal").status_code == 403
    finally:
        srv.shutdown()


def test_deleting_a_rule_keeps_the_fault_periods_it_found_as_the_box_says(app):
    V.zat(app, *enumerate([72.0, 76.0, 76.0, 74.5, 72.0, 74.5, 74.5, 72.0]))
    cid = calcs.save(app, WARM, WHO)["id"]
    calc_engine.tick(app, V.ms(7))
    assert "stay in the fault history" in " ".join(calcs.removal(app, cid)["says"])

    def n():
        with app.pool.connection() as conn:
            return conn.execute("SELECT count(*) FROM alarms WHERE point_uri = ?", (V.ZAT,)).fetchone()[0]
    before = n()
    assert before and calcs.delete(app, cid, WHO)
    assert n() == before
