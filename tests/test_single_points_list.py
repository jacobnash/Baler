"""Points made from a points list before any controller is connected (#539): what each row must say, what is made, the
match to a controller's objects, nothing healthy while it waits, and one site's list hidden from another's people."""

from __future__ import annotations

import time

import pytest

pytest.importorskip("pyoxigraph")
oh = pytest.importorskip("openhay")
requests = pytest.importorskip("requests")

from test_single_history_load import PW, node  # noqa: F401 - the fixture

HEAD = "equip,point,function,kind,unit,object,tags\n"
HQ = "@urn:site:test~2Fhq"


def test_a_points_list_makes_points_that_wait_for_a_controller(node):  # noqa: F811
    from baler.single import history, unit_health

    app, base, hdr = node
    app.accounts.create_user("hqop@example.com", PW, "operator", sites=["urn:site:test/hq"])
    post = lambda csv, who="operator", site=HQ, **k: requests.post(base + "/points/list", headers=hdr(who), json={
        "file": "points.csv", "csv": csv, "site": site, "dry_run": False, **k})
    csv = HEAD + ("AHU-2,Supply Temp,sensor,Number,degF,AI3,discharge air temp\n"  # 2
                  "AHU-2,Fan,cmd,Bool,,BO-1,fan run\n"
                  "AHU-2,Two,sensor cmd,Bool,,,\n"  # 4: exactly one function
                  "AHU-2,No Unit,sensor,Number,,,\n"
                  "AHU-2,Odd,sensor,Number,zorks,,\n"
                  "AHU-2,Commanded,cmd,Bool,,,writable\n"  # 7: nothing from a file makes a point commandable
                  "AHU-2,Supply-Temp,sensor,Number,°F,,\n"
                  "AHU-1,Fan 2,sensor,Bool,,,\n"  # 9: on the site already, not from a list
                  "AHU-2,Power Factor,sensor,Number,none,,\n")
    pv = post(csv, dry_run=True).json()
    assert [x["row"] for x in pv["not_imported"]] == [4, 5, 6, 7, 8, 9] and pv["made"] == 0, pv["not_imported"]
    assert app.backend.read_filter('equip and dis=="AHU-2"', None) == []
    settings = app.windrow.settings
    app.windrow.settings = lambda: {**settings(), "site": "h\u00f4pital"}
    assert post(csv).status_code == 400 and "BACnet site id" in post(csv).json()["error"]
    app.windrow.settings = settings
    assert post(csv, "viewer").status_code == 403 and post(csv, "hqop", "@urn:site:test~2Fpier").status_code == 404
    assert post(csv).json()["made"] == 3 and post(csv).json()["made"] == 0  # sent again: nothing twice
    # #628: a tag the graph makes is refused in its own row, and nothing else is stopped by it
    for tag in ("siteRef", "equipRef", "curVal"):
        pv = post(HEAD + f"AHU-3,Return Temp,sensor,Number,degF,,{tag}\nAHU-3,Mixed Temp,sensor,Number,degF,,\n", dry_run=True).json()
        assert [(x["row"], tag in x["why"]) for x in pv["not_imported"]] == [(2, True)], pv

    pts = {r["dis"]: r for r in app.backend.read_filter('point and equipRef->dis=="AHU-2"', None)}
    sat = pts["Supply Temp"]
    assert (sat["kind"], sat["unit"], sat["tz"], sat["siteRef"].id) == ("Number", "°F", "New_York", HQ[1:]) and {"sensor", "discharge"} <= set(sat)
    assert "writable" not in str(pts) and "curStatus" not in sat
    # waiting for data is never healthy
    unit = next(u for u in unit_health.site_units(app, "urn:site:test/hq", time.time()) if u["dis"] == "AHU-2")
    assert unit["state"] != "healthy", unit

    see = lambda who, q="": requests.get(base + "/points/list" + q, headers=hdr(who)).json()
    assert {(r["dis"], r["object"], r["connected"], r["who"]) for r in see("operator")} == {
        ("Supply Temp", "analog-input,3", False, "operator@example.com"), ("Fan", "binary-output,1", False, "operator@example.com"),
        ("Power Factor", None, False, "operator@example.com")}
    assert see("pier") == [] and {r["who"] for r in see("hq")} == {None}

    # old history loaded onto one doesn't connect it: it still waits for its controller, and is matched below
    r = requests.post(base + "/history/loads", headers=hdr("admin"), json={"file": "old.csv", "site": HQ, "dry_run": False,
                      "csv": "ts,AHU-2 Supply Temp\n2025-06-01T00:00:00,55\n2025-06-01T00:15:00.123,56\n"})
    assert r.json()["loaded"] == 2, r.text
    assert not any(r["connected"] for r in see("operator"))

    # a controller's objects: by the object given, else by name; another unit or kind is said, not matched
    equip = see("operator")[0]["equip_id"]
    objs = [{"object_identifier": "analog-input,3", "name": "SAT", "units": "degrees-celsius"}, {"object_identifier": "binary-output,1", "name": "x"},
            {"object_identifier": "analog-value,8", "name": "POWER_FACTOR", "units": "no-units"}]
    match = lambda who="operator": requests.post(base + "/points/list/match", headers=hdr(who), json={"equip": equip, "objects": objs})
    got = {m["dis"]: (m["object"], m["why"]) for m in match().json()}
    assert got["Fan"] == ("binary-output,1", None) and got["Power Factor"] == ("analog-value,8", None)
    assert got["Supply Temp"][0] is None and "°C" in got["Supply Temp"][1]
    objs[0]["units"] = "degrees-fahrenheit"
    assert {m["dis"]: m["object"] for m in match().json()}["Supply Temp"] == "analog-input,3"
    app.accounts.create_user("pierop@example.com", PW, "operator", sites=["urn:site:test/pier"])
    assert match("pierop").status_code == 404

    # its first reading connects it
    with app.pool.connection() as conn, history.writer("machine", "test"):
        history.write_point_values(conn, [("urn:point:" + see("operator")[0]["prefix"] + "/supply-temp", 55.0, int(time.time() * 1000), "°F")])
    assert [r["dis"] for r in see("operator") if r["connected"]] == ["Supply Temp"]

    # #628: deleting the unit takes its plan and its points' history loads with it
    assert requests.delete(base + "/records", headers=hdr("admin"), params={"id": equip, "cascade": "1"}).status_code == 200
    assert see("operator") == [] and see("admin") == []
    with app.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM planned_points").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM history_loads").fetchone()[0] == 0
    assert requests.get(base + "/history/loads", headers=hdr("admin")).json() == []
