"""What belongs to a building: who to call (#565), a copy of it (#573), saved groups and types (#559), and the register
of inspections (#518). Each with a person limited to one site."""

from __future__ import annotations

import datetime as dt
import threading

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
requests = pytest.importorskip("requests")

from test_single_site_access import PW, _point, _rec, call

from baler import haystack_api as ha
from baler.single import inspections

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


def test_a_group_shows_each_person_their_own_sites(env):
    both = {"name": "All of ours", "sites": [REF["alpha"], REF["zulu"]], "shared": True}
    assert call(env, "operator", "POST", "/site-groups", both).status_code == 404
    assert call(env, "viewer", "POST", "/site-groups", {**both, "sites": [REF["alpha"]]}).status_code == 403  # sharing
    made = call(env, "admin", "POST", "/site-groups", both).json()
    assert len(made["sites"]) == 2
    call(env, "admin", "POST", "/site-groups", {"name": "Labs only", "sites": [REF["zulu"]], "shared": True})
    got = call(env, "viewer", "GET", "/site-groups").json()
    assert [(g["name"], g["sites"], g["can_change"]) for g in got] == [("All of ours", [REF["alpha"].lstrip("@")], False)]
    assert call(env, "operator", "DELETE", f"/site-groups/{made['id']}").status_code == 404
    mine = call(env, "viewer", "POST", "/site-groups", {"name": "Mine", "sites": [REF["alpha"]]}).json()
    assert "Mine" not in call(env, "admin", "GET", "/site-groups").text
    assert call(env, "viewer", "DELETE", f"/site-groups/{mine['id']}").status_code == 200
    types = {s["dis"]: s["type"] for s in call(env, "viewer", "GET", "/dashboards/_/choices").json()["sites"]}
    assert types == {"Alpha Store": "Retail Store"}


def test_a_copy_carries_the_units_and_nothing_of_the_old_sites_own(env):
    app = env["app"]
    body = {"from": REF["alpha"], "dis": "Store 301", "tz": "Chicago", "dry_run": True}
    assert call(env, "operator", "POST", "/records/copy-site", body).status_code == 403  # limited to some sites
    assert call(env, "admin", "POST", "/records/copy-site", {**body, "tz": ""}).status_code == 400
    assert call(env, "admin", "POST", "/records/copy-site", {**body, "tz": "Nowhere"}).status_code == 400
    plan = call(env, "admin", "POST", "/records/copy-site", body).json()
    assert plan["equips"] == ["Store 301 RTU-1", "VAV-1"] and plan["points"] == 2 and plan["points_not_commandable"] == 1
    assert plan["tariff"] and plan["calendar_entries"] == 1
    assert len(app.backend.read_filter("site", None)) == 2  # a preview makes nothing
    wide = call(env, "wide", "POST", "/records/copy-site", body).json()
    assert not wide["tariff"] and wide["admin_sets"] == ["tariff"]
    made = call(env, "admin", "POST", "/records/copy-site", {**body, "dry_run": False})
    assert made.status_code == 201, made.text
    new = ha.uri_to_ref(made.json()["id"])
    site = app.backend.read_filter(f"id==@{new}", 1)[0]
    assert (site["tz"], site["primaryFunction"]) == ("Chicago", "Retail Store") and not {"geoCity", "geoCountry", "area"} & set(site)
    recs = {str(r["dis"]): r for r in app.backend.read_filter(f"siteRef==@{new}", None)}
    assert set(recs) == {"Store 301 RTU-1", "VAV-1", "Store 301 RTU-1 DAT", "Store 301 RTU-1 SP"}
    rtu, sp = recs["Store 301 RTU-1"], recs["Store 301 RTU-1 SP"]
    assert "rtu" in rtu and rtu["capacity"].val == 5 and recs["VAV-1"]["airRef"].id == rtu["id"].id
    assert not {"serialNumber", "bacnetDeviceId", "windrowSite", "password", "apiToken"} & set(rtu)
    assert not {"writable", "maxVal", "bacnetObj"} & set(sp) and sp["equipRef"].id == rtu["id"].id and sp["tz"] == "Chicago"
    assert "hisEnd" not in recs["Store 301 RTU-1 DAT"]
    got = call(env, "admin", "GET", "/records/summary?id=@" + new).json()
    assert (got["points"], got["with_readings"]) == (2, 0)
    assert [e["label"] for e in call(env, "admin", "GET", "/calendar?site=" + new).json()] == ["Christmas"]
    assert call(env, "operator", "GET", "/records/summary?id=@" + new).status_code == 404  # it is given to nobody
    assert call(env, "admin", "POST", "/records/copy-site", {**body, "dry_run": False}).status_code == 409


def test_inspections_come_due_and_stay_on_their_site(env):
    def add(who, site, **more):
        return call(env, who, "POST", "/inspections", {"site": REF[site], "kind": f"{site} ventilation", "interval_months": 12,
                                                       "source": "HTM 03-01 Part A", **more})

    assert add("viewer", "alpha").status_code == 403 and add("operator", "zulu").status_code == 404
    assert add("operator", "alpha", source="").status_code == 400
    assert add("operator", "alpha", record="@" + ha.uri_to_ref("urn:equip:haystack:site:zulu.ahu1")).status_code == 404
    a, z = add("operator", "alpha").json(), add("admin", "zulu").json()
    assert a["state"] == "never" and a["due"] is None
    day = dt.date.today() - dt.timedelta(days=400)
    done = {"date": day.isoformat(), "result": "passed", "certificate": "C-1"}
    assert call(env, "operator", "POST", f"/inspections/{z['id']}/done", done).status_code == 404
    assert call(env, "operator", "POST", f"/inspections/{a['id']}/done", {**done, "date": "2999-01-01"}).status_code == 400
    got = call(env, "operator", "POST", f"/inspections/{a['id']}/done", done).json()
    assert got["state"] == "overdue" and got["due"] == inspections.add_months(day, 12).isoformat()
    late = dt.date.today() - dt.timedelta(days=2)
    got = call(env, "operator", "POST", f"/inspections/{a['id']}/done", {**done, "date": late.isoformat()}).json()
    assert got["state"] == "later" and len(got["results"]) == 2
    seen = call(env, "viewer", "GET", "/inspections").json()
    assert [r["kind"] for r in seen] == ["alpha ventilation"] and "by" not in seen[0]["results"][0]
    assert call(env, "operator", "DELETE", f"/inspections/{a['id']}").status_code == 403
    assert call(env, "admin", "DELETE", f"/inspections/{a['id']}").status_code == 200


def test_months_end_on_a_day_there_is():
    assert inspections.add_months(dt.date(2027, 1, 31), 1) == dt.date(2027, 2, 28)
    assert inspections.add_months(dt.date(2026, 11, 30), 1) == dt.date(2026, 12, 30)
    assert inspections.add_months(dt.date(2028, 2, 29), 36) == dt.date(2031, 2, 28)
