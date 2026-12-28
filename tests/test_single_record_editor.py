"""Record editing for the single node's editor (baler.single.edit): a site
made by hand, an equip stamped onto it from a template with its points,
bulk tag edits by filter, a template saved from an existing equip, and a
record's edit history. Each change shows in reads at once."""

from __future__ import annotations

import json
import threading

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
requests = pytest.importorskip("requests")

import synthetic_dataset as dataset


@pytest.fixture(scope="module")
def srv(tmp_path_factory):
    from baler.haystack_import import import_records
    from baler.single.app import App, make_server

    app = App(tmp_path_factory.mktemp("edit"), graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))],
                   "site")
    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    app.accounts.create_user("viewer@example.com", "correct-horse-9", "viewer")
    s = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{s.server_address[1]}"

    def login(email):
        tok = requests.post(base + "/auth/login", json={"email": email, "password": "correct-horse-9"}).json()["token"]
        return {"Authorization": f"Bearer {tok}"}
    yield app, base, login("admin@example.com"), login("viewer@example.com")
    s.shutdown()
    app.close()


def _read(base, h, flt):
    r = requests.post(base + "/api/read", headers={**h, "Accept": "application/json"}, json={
        "_kind": "grid", "meta": {"ver": "3.0"}, "cols": [{"name": "filter"}], "rows": [{"filter": flt}]})
    assert r.status_code == 200, r.text
    return r.json()["rows"]


def test_a_site_by_hand_and_an_equip_from_a_template(srv):
    _, base, h, _ = srv
    r = requests.post(base + "/records", headers=h, json={"kind": "site", "dis": "Riverside Annex",
                                                          "tags": {"tz": "New_York", "area": {"val": 20000, "unit": "ft²"}}})
    assert r.status_code == 201, r.text
    site = r.json()["id"]
    sites = _read(base, h, 'site and dis=="Riverside Annex"')
    assert len(sites) == 1 and sites[0]["tz"] == "New_York"
    tpls = requests.get(base + "/records/templates", headers=h).json()
    ahu = next(t for t in tpls if t["name"] == "Air handler")
    assert ahu["builtin"] and len(ahu["points"]) == 15
    r = requests.post(base + "/records/from-template", headers=h,
                      json={"template": ahu["id"], "site": site, "dis": "AHU-A1"})
    assert r.status_code == 201, r.text
    assert len(r.json()["points"]) == 15
    eq = _read(base, h, 'equip and dis=="AHU-A1"')
    assert len(eq) == 1 and "ahu" in eq[0] and eq[0]["siteRef"]["val"] == sites[0]["id"]["val"]
    pts = _read(base, h, f'point and equipRef==@{eq[0]["id"]["val"]}')
    assert len(pts) == 15
    dat = next(p for p in pts if p["dis"] == "AHU-A1 Discharge Air Temp")
    assert {"discharge", "air", "temp", "sensor"} <= set(dat) and dat["unit"] == "°F" and dat["tz"] == "New_York"
    # stamping the same name twice is refused, not duplicated
    assert requests.post(base + "/records/from-template", headers=h,
                         json={"template": ahu["id"], "site": site, "dis": "AHU-A1"}).status_code == 409


def test_the_units_a_typed_number_may_be_followed_by_leave_the_tag_names_out(srv):
    _, base, h, _ = srv
    names = set(requests.get(base + "/records/units", headers=h).json())
    assert {"ft²", "ft", "ft2", "m²", "kW", "°F", "%"} <= names
    assert not {"meter", "elec", "ahu"} & names  # `floors:3 meter` is a count and a marker, not three metres


def test_bulk_tag_edit_by_filter_with_a_dry_run_first(srv):
    _, base, h, _ = srv
    flt = "zone and air and temp and sensor"
    n = len(_read(base, h, flt))
    assert n == 12  # SMALL: 2 sites x 2 AHUs x 3 VAVs
    r = requests.post(base + "/records/bulk", headers=h, json={"filter": flt, "set": {"floor": "2"}, "dry_run": True})
    assert r.json() == {"matched": n, "changed": 0, "dry_run": True}
    assert _read(base, h, 'floor=="2"') == []
    r = requests.post(base + "/records/bulk", headers=h, json={"filter": flt, "set": {"floor": "2", "critical": True},
                                                               "remove": ["temp"]})
    assert r.status_code == 200 and r.json()["changed"] == n, r.text
    got = _read(base, h, 'floor=="2" and critical')
    assert len(got) == n and not any("temp" in g for g in got)
    # a reserved tag fails before anything is written
    r = requests.post(base + "/records/bulk", headers=h, json={"filter": 'floor=="2"', "set": {"equipRef": "x"}})
    assert r.status_code == 400
    assert len(_read(base, h, 'floor=="2"')) == n


def test_a_template_saved_from_an_equip_stamps_the_same_points(srv):
    _, base, h, _ = srv
    vav = _read(base, h, 'bid=="s1.ahu1.vav01"')[0]
    r = requests.post(base + "/records/templates", headers=h, json={"from": "@" + vav["id"]["val"], "name": "Our VAV"})
    assert r.status_code == 201, r.text
    tpl = r.json()
    assert len(tpl["points"]) == 7 and tpl["equip"].get("vav") is True
    site = _read(base, h, 'site and bid=="s2"')[0]
    r = requests.post(base + "/records/from-template", headers=h,
                      json={"template": tpl["id"], "site": "@" + site["id"]["val"], "dis": "VAV-9"})
    assert r.status_code == 201, r.text
    eq = _read(base, h, 'equip and dis=="VAV-9"')[0]
    pts = _read(base, h, f'point and equipRef==@{eq["id"]["val"]}')
    orig = _read(base, h, f'point and equipRef==@{vav["id"]["val"]}')
    markers = lambda p: {k for k, v in p.items() if v == {"_kind": "marker"}} - {"his"}
    assert sorted(map(markers, pts), key=sorted) == sorted(map(markers, orig), key=sorted)
    assert requests.delete(base + f"/records/templates/{tpl['id']}", headers=h).status_code == 200
    assert requests.delete(base + "/records/templates/builtin:air-handler", headers=h).status_code == 404


def test_a_template_leaves_the_units_own_site_time_zone_and_controller_behind(srv):
    """#486: a template made from a Boston unit gave a Portland one New York time; another copied a controller's identity."""
    app, base, h, _ = srv
    vav = _read(base, h, 'bid=="s1.ahu1.vav02"')[0]
    own = {"tz": "New_York", "geoCity": "Boston", "bacnetDeviceName": "RTU-2", "modbusAddress": 7, "serialNumber": "X1",
           "ipAddress": "192.0.2.7", "axSlotPath": "slot:/Drivers/RTU2", "n4HistoryId": "/BOS/RTU2", "stationName": "BOS",
           "hostName": "jace-bos", "host": "192.0.2.8", "uri": "ip:192.0.2.8", "url": "http://192.0.2.8", "busAddress": 4,
           "mstpMac": 12, "networkNumber": 2001, "controllerIp": "192.0.2.9", "device_id": "3456", "timezone": "New_York",
           "password": "not-a-real-one"}
    assert requests.patch(base + "/records", headers=h, json={"id": "@" + vav["id"]["val"], "set": {**own, "stage": 2}}).ok
    tpl = requests.post(base + "/records/templates", headers=h, json={"from": "@" + vav["id"]["val"], "name": "Clean"}).json()
    assert not set(own) & set(tpl["equip"]) and tpl["equip"]["stage"] == 2 and tpl["equip"]["vav"] is True
    assert not {"tz", "curErr"} & {k for p in tpl["points"] for k in p["tags"]}
    # one saved before this, with all of it in the file, is cleaned when it is read
    with app.pool.connection() as conn:
        body = {**tpl, "equip": {**tpl["equip"], **own}, "points": [{**p, "tags": {**p["tags"], **own}} for p in tpl["points"]]}
        conn.execute("UPDATE record_templates SET body = ? WHERE id = ?", (json.dumps(body), tpl["id"]))
    site = requests.post(base + "/records", headers=h, json={"kind": "site", "dis": "Portland", "tags": {"tz": "Los_Angeles"}}).json()
    r = requests.post(base + "/records/from-template", headers=h, json={"template": tpl["id"], "site": "@" + site["id"], "dis": "VAV-P"})
    assert r.status_code == 201, r.text
    eq = _read(base, h, 'equip and dis=="VAV-P"')[0]
    pts = _read(base, h, f'point and equipRef==@{eq["id"]["val"]}')
    assert {x["tz"] for x in [eq, *pts]} == {"Los_Angeles"} and len(pts) == 7
    assert not (set(own) - {"tz"}) & {k for x in [eq, *pts] for k in x}


def test_edit_history_and_roles(srv):
    _, base, h, viewer = srv
    p = _read(base, h, 'bid=="s1.ahu1.dat"')[0]
    assert requests.patch(base + "/records", headers=h, json={"id": "@" + p["id"]["val"], "dis": "Supply Temp"}).ok
    hist = requests.get(base + "/records/edits", headers=h, params={"id": "@" + p["id"]["val"]}).json()
    assert hist[0]["action"] == "edit" and hist[0]["by"] == "admin@example.com"
    assert hist[0]["detail"]["set"] == {"dis": "Supply Temp"}
    assert requests.patch(base + "/records", headers=viewer, json={"id": "@" + p["id"]["val"], "dis": "x"}).status_code == 403
    assert requests.post(base + "/records/bulk", headers=viewer, json={"filter": "point", "set": {"a": "b"}}).status_code == 403


def _refs_in(v):
    """The ids a tag value points at: a Ref, or Refs in a list (Hayson)."""
    vals = v if isinstance(v, list) else [v]
    return {x["val"] for x in vals if isinstance(x, dict) and x.get("_kind") == "ref"}


def test_deleting_an_equip_with_points_leaves_nothing_pointing_at_them(srv):
    app, base, h, _ = srv
    from baler import haystack_api as ha

    site = requests.post(base + "/records", headers=h, json={"kind": "site", "dis": "Doomed Wing", "tags": {"tz": "UTC"}})
    site_id = site.json()["id"]
    tpl = next(t for t in requests.get(base + "/records/templates", headers=h).json() if t["name"] == "Air handler")
    r = requests.post(base + "/records/from-template", headers=h, json={"template": tpl["id"], "site": site_id, "dis": "AHU-X"})
    assert r.status_code == 201, r.text
    equip = _read(base, h, 'equip and dis=="AHU-X"')[0]["id"]["val"]
    points = [p["id"]["val"] for p in _read(base, h, f"point and equipRef==@{equip}")]
    assert len(points) == 15
    gone_refs = {equip, *points}
    gone = {ha.ref_to_uri(x) for x in gone_refs}
    # the site lists the equip as a part; things outside the graph name them by id
    assert equip in _refs_in(_read(base, h, 'site and dis=="Doomed Wing"')[0]["brickHasPart"])
    p0 = ha.ref_to_uri(points[0])
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO dashboards (id, name, scope, tiles, range, created_at, updated_at) VALUES "
                     "('d-doom', 'doom', ?, '[]', 'today', 0, 0)", (json.dumps({"sites": [], "equips": ["@" + equip]}),))
        conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at) VALUES ('r', ?, 'm', 'warning', 1)", (p0,))
        conn.execute("INSERT INTO haystack_pull_checkpoint (point_uri, last_pulled_ts) VALUES (?, 1)", (p0,))

    q = {"id": "@" + equip}
    assert requests.delete(base + "/records", headers=h, params={**q, "dry": "1"}).json()["children"] == 15
    refused = requests.delete(base + "/records", headers=h, params=q)
    assert refused.status_code == 409 and refused.json()["children"] == 15
    assert len(_read(base, h, f"point and equipRef==@{equip}")) == 15  # nothing went
    r = requests.delete(base + "/records", headers=h, params={**q, "cascade": "1"})
    assert r.status_code == 200 and r.json()["children"] == 15

    # the graph: no triple names a deleted id, either way round
    values = " ".join(f"<{u}>" for u in gone)
    left = list(app.store.iter_tsv(f"SELECT ?s WHERE {{ VALUES ?x {{ {values} }} {{ ?x ?p ?o }} UNION {{ ?s ?p ?x }} }}"))
    assert left == []
    # the index: no record is a deleted one, and no record's tags point at one
    every = _read(base, h, "id")
    assert not {r["id"]["val"] for r in every} & gone_refs
    for rec in every:
        for k, v in rec.items():
            if k != "id":
                assert not {ha.ref_to_uri(x) for x in _refs_in(v)} & gone, (rec["id"], k)
    assert "brickHasPart" not in _read(base, h, 'site and dis=="Doomed Wing"')[0]
    # by id outside the graph
    with app.pool.connection() as conn:
        assert json.loads(conn.execute("SELECT scope FROM dashboards WHERE id = 'd-doom'").fetchone()[0])["equips"] == []
        assert conn.execute("SELECT cleared_at FROM alarms WHERE point_uri = ?", (p0,)).fetchone()[0] is not None
        assert conn.execute("SELECT 1 FROM haystack_pull_checkpoint WHERE point_uri = ?", (p0,)).fetchone() is None
    # the edit log says who deleted each, and why the points went
    log = requests.get(base + "/records/edits", headers=h, params={"id": "@" + points[0]}).json()
    assert log[0]["action"] == "delete" and log[0]["detail"]["with"] == ha.ref_to_uri(equip)

    # a site's tariff and weather assignments go with it
    s_uri = ha.ref_to_uri(site_id)
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO tariffs (id, body, created_at) VALUES ('t-doom', '{}', 0)")
        conn.execute("INSERT INTO site_tariffs (site_ref, tariff_id) VALUES (?, 't-doom')", ("@" + ha.uri_to_ref(s_uri),))
        conn.execute("INSERT INTO weather_sites (site_uri, lat, lon, units) VALUES (?, 1, 1, 'si')", (s_uri,))
    assert requests.delete(base + "/records", headers=h, params={"id": site_id}).status_code == 200
    with app.pool.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM site_tariffs").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM weather_sites WHERE site_uri = ?", (s_uri,)).fetchone()[0] == 0



@pytest.mark.parametrize("how", ["patch", "delete", "bulk", "create"])
def test_a_crafted_record_id_cannot_reach_beyond_its_record(srv, how):
    """An id is pasted into SPARQL, and `~3E` decodes to '>'. A crafted id
    must be refused, and every triple must stay in place."""
    app, base, h, _ = srv
    before = len(app.store)
    pt = _read(base, h, "point")[0]["id"]["val"]
    evil = "@" + pt + "~3E ?p ?o . ?s ?q ?w . #~0A~3C" + pt
    if how == "patch":
        r = requests.patch(base + "/records", headers=h, json={"id": evil, "remove": ["sensor"]})
    elif how == "delete":
        r = requests.delete(base + "/records", headers=h, params={"id": evil})
    elif how == "bulk":
        r = requests.post(base + "/records/bulk", headers=h, json={"ids": [evil], "remove": ["sensor"]})
    else:
        r = requests.post(base + "/records", headers=h, json={"kind": "point", "dis": "x", "equip": evil})
    assert r.status_code in (400, 404) or (how == "bulk" and r.json().get("changed") == 0), r.text
    assert len(app.store) == before
