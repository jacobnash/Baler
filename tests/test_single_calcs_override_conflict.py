"""QA B4: when an override was set must never decide which of two wins. Only equipType can hold two that apply
to one target (an equip carries several markers: `ahu` and `rooftop`). Two with different values are a
conflict: refused when set (409, naming the targets), and if one arises later (an equip tagged afterwards),
shown in the tuning table, with neither used and the next level down giving the value."""

from __future__ import annotations

import json
import threading

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
requests = pytest.importorskip("requests")

from test_single_calcs_params import OFFSET, WHO, _point, _rec

from baler.single import calc_params, calcs

RECS = [_rec("s1", site=True, tz="Toronto"),
        _rec("s1.ahu1", equip=True, ahu=True, rooftop=True, siteRef="@s1"),
        _rec("s1.ahu2", equip=True, ahu=True, siteRef="@s1"),
        *[_point(f"{e}.dat", e, "s1", "°F", "discharge", "air", "temp", "sensor") for e in ("s1.ahu1", "s1.ahu2")]]


@pytest.fixture
def app(tmp_path):
    from baler.haystack_import import import_records
    from baler.single.app import App

    a = App(tmp_path / "data", graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in RECS], "site")
    yield a
    a.close()


def gains(app, cid):
    t = calc_params.table(app, cid)
    return {r["dis"]: r["values"]["gain"] for r in t["rows"]}


def test_a_second_equip_type_with_another_value_is_refused_naming_the_targets(app):
    cid = calcs.save(app, OFFSET, WHO)["id"]
    calc_params.set_override(app, cid, "gain", "equipType", "ahu", 2, WHO)
    with pytest.raises(calc_params.OverrideConflict, match=r"1 target.*S1\.AHU1 \(ahu\)"):
        calc_params.set_override(app, cid, "gain", "equipType", "rooftop", 3, WHO)
    calc_params.set_override(app, cid, "gain", "equipType", "rooftop", 2, WHO)  # the same value: no conflict
    g = gains(app, cid)
    assert g["S1.AHU1"]["value"] == 2 and "conflict" not in g["S1.AHU1"]


def test_a_conflict_that_arises_later_is_shown_and_neither_is_used_whatever_the_order(app):
    cid = calcs.save(app, OFFSET, WHO)["id"]
    calc_params.set_override(app, cid, "gain", "site", "s1", 5, WHO)
    # stored directly as two that were set apart before AHU-2 also became a rooftop unit
    with app.pool.connection() as conn:
        for ref, val, at in (("ahu", 2, 100.0), ("rooftop", 3, 200.0)):
            conn.execute("INSERT INTO calc_params (calc_id, param, scope, scope_ref, value, who, at, reason) "
                         "VALUES (?, 'gain', 'equipType', ?, ?, ?, ?, NULL)", (cid, ref, json.dumps(val), WHO, at))
    g = gains(app, cid)
    assert g["S1.AHU1"]["value"] == 5 and g["S1.AHU1"]["source"].startswith("conflict: equip type ahu = 2, "
                                                                             "equip type rooftop = 3")
    assert [c["ref"] for c in g["S1.AHU1"]["conflict"]] == ["ahu", "rooftop"]
    assert g["S1.AHU2"]["value"] == 2 and "conflict" not in g["S1.AHU2"]  # only ahu applies there
    with app.pool.connection() as conn:  # swap when they were set: the answer doesn't move
        conn.execute("UPDATE calc_params SET at = 300.0 - at WHERE calc_id = ? AND scope = 'equipType'", (cid,))
    assert gains(app, cid)["S1.AHU1"]["value"] == 5
    assert "neither is used" in calc_params.table(app, cid)["conflict_rule"]


def test_the_route_answers_a_conflict_with_409(app):
    from baler.single.app import make_server

    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    s = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{s.server_address[1]}"
    try:
        tok = requests.post(base + "/auth/login", json={"email": "admin@example.com",
                                                         "password": "correct-horse-9"}).json()["token"]
        h = {"Authorization": f"Bearer {tok}"}
        cid = calcs.save(app, OFFSET, WHO)["id"]
        ok = requests.post(f"{base}/calcs/{cid}/params", headers=h,
                           json={"param": "gain", "scope": "equipType", "ref": "ahu", "value": 2})
        assert ok.status_code == 200, ok.text
        r = requests.post(f"{base}/calcs/{cid}/params", headers=h,
                          json={"param": "gain", "scope": "equipType", "ref": "rooftop", "value": 3})
        assert r.status_code == 409 and "S1.AHU1" in r.json()["error"]
    finally:
        s.shutdown()
