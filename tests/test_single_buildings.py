"""What belongs to a building: who to call (#565). Each with a person limited to one site."""

from __future__ import annotations

import threading

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
requests = pytest.importorskip("requests")

from test_single_site_access import PW, _point, _rec, call

from baler import haystack_api as ha

RECS = [_rec("alpha", site=True, tz="New_York", dis="Alpha Store", primaryFunction="Retail Store", geoCity="Boston", geoCountry="US",
             area={"_kind": "number", "val": 1000, "unit": "ft²"}),
        _rec("zulu", site=True, tz="New_York", dis="Zulu Lab", primaryFunction="Laboratory"),
        _rec("alpha.rtu1", equip=True, rtu=True, siteRef="@alpha", dis="Alpha Store RTU-1", serialNumber="SN-1", bacnetDeviceId=1001,
             windrowSite="alpha", password="hunter2", apiToken="abc", capacity={"_kind": "number", "val": 5, "unit": "kW"}),
        _rec("alpha.vav1", equip=True, vav=True, siteRef="@alpha", airRef="@alpha.rtu1", dis="VAV-1"),
        _rec("zulu.ahu1", equip=True, ahu=True, siteRef="@zulu", dis="Zulu AHU-1"),
        _point("alpha.rtu1.dat", "alpha.rtu1", "alpha", "discharge", "air", "temp", "sensor", dis="Alpha Store RTU-1 DAT"),
        _point("alpha.rtu1.sp", "alpha.rtu1", "alpha", "discharge", "air", "temp", "sp", "writable", dis="Alpha Store RTU-1 SP",
               maxVal=90, bacnetObj="AV3")]
SITE = {s: f"urn:equip:haystack:site:{s}" for s in ("alpha", "zulu")}
REF = {s: "@" + ha.uri_to_ref(SITE[s]) for s in SITE}


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    from baler.haystack_import import import_records
    from baler.single import energy, history, site_calendar
    from baler.single.app import App, make_server

    app = App(tmp_path_factory.mktemp("buildings") / "d", graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in RECS], "site")
    with app.pool.connection() as conn:
        history.write_point_values(conn, [("urn:point:haystack/site/alpha.rtu1.dat", 55.0, 1_780_000_000_000, None)])
    old = REF["alpha"].lstrip("@")
    site_calendar.add(app, [{"site": old, "from": "2026-12-25", "kind": "closed", "label": "Christmas"}], "admin")
    energy.assign(app, old, energy.save_tariff(app, {"name": "Flat", "energy_rate": 0.1})["id"])
    app.accounts.create_user("admin@example.com", PW, "admin")
    for role in ("viewer", "operator"):
        app.accounts.create_user(f"{role}@example.com", PW, role, sites=[SITE["alpha"]])
    app.accounts.create_user("wide@example.com", PW, "operator")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    tok = {r: requests.post(base + "/auth/login", json={"email": f"{r}@example.com", "password": PW}, timeout=10).json()["token"]
           for r in ("admin", "viewer", "operator", "wide")}
    tok["key"] = requests.post(base + "/auth/api-keys", headers={"Authorization": f"Bearer {tok['admin']}"}, timeout=10,
                               json={"name": "k", "role": "operator", "user": "wide@example.com"}).json()["key"]
    yield {"app": app, "base": base, "tok": tok}
    srv.shutdown()
    app.close()


def test_contacts_are_for_people_who_reach_the_building(env):
    def add(who, site, **more):
        return call(env, who, "POST", "/contacts", {"site": REF[site], "trade": "HVAC", "name": f"{site} person", "phone": "555 0100", **more})

    assert add("viewer", "alpha").status_code == 403 and add("key", "alpha").status_code == 403
    a, z = add("operator", "alpha").json(), add("admin", "zulu").json()
    assert add("operator", "zulu").status_code == 404
    assert add("operator", "alpha", id=z["id"]).status_code == 404  # another site's, through one of theirs
    assert add("operator", "alpha", phone="").status_code == 400
    assert [c["name"] for c in call(env, "viewer", "GET", "/contacts").json()] == ["alpha person"]
    assert call(env, "viewer", "GET", "/contacts?site=" + REF["zulu"]).status_code == 404
    assert call(env, "key", "GET", "/contacts").status_code == 403
    assert len(call(env, "admin", "GET", "/contacts").json()) == 2
    assert add("operator", "alpha", id=a["id"], name="new person").json()["name"] == "new person"
    assert call(env, "operator", "DELETE", f"/contacts/{z['id']}").status_code == 404
    audit = call(env, "admin", "GET", "/auth/changes").text
    assert "contact changed" in audit and "new person" not in audit and "555 0100" not in audit
    assert call(env, "operator", "DELETE", f"/contacts/{a['id']}").status_code == 200
