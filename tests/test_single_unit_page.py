"""A unit's own page: readings beside their setpoints and what feeds it (#400), where and what it is (#532). Each for a person limited to one site: the other site's units read as missing."""

from __future__ import annotations

import threading
import time

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
requests = pytest.importorskip("requests")

from test_single_site_access import PW, _point, _rec, call

from baler import haystack_api as ha
from baler.single import unit_page

RECS = [_rec("alpha", site=True, tz="New_York", dis="Alpha Campus", geoAddr="1 Main St"), _rec("zulu", site=True, tz="New_York", dis="Zulu Campus"),
        _rec("alpha.ahu1", equip=True, ahu=True, siteRef="@alpha", dis="Alpha AHU-1"),
        _rec("zulu.ahu1", equip=True, ahu=True, siteRef="@zulu", dis="Zulu AHU-1"),
        _rec("alpha.vav1", equip=True, vav=True, siteRef="@alpha", airRef="@alpha.ahu1", dis="VAV-1"),
        _point("alpha.ahu1.dat", "alpha.ahu1", "alpha", "discharge", "air", "temp", "sensor", dis="AHU-1 DAT"),
        _point("alpha.ahu1.datsp", "alpha.ahu1", "alpha", "discharge", "air", "temp", "sp", dis="AHU-1 DAT SP"),
        _point("alpha.vav1.zat", "alpha.vav1", "alpha", "zone", "air", "temp", "sensor", dis="VAV-1 Zone Temp"),
        _point("alpha.vav1.dat", "alpha.vav1", "alpha", "discharge", "air", "temp", "sensor", dis="VAV-1 DAT"),
        _point("alpha.vav1.zsp", "alpha.vav1", "alpha", "zone", "air", "temp", "occ", "cooling", "sp", dis="VAV-1 Cooling SP"),
        _point("alpha.vav1.zmax", "alpha.vav1", "alpha", "zone", "air", "temp", "max", "sp", dis="VAV-1 Highest SP")]
RECS.append({**_point("alpha.ahu1.run", "alpha.ahu1", "alpha", "discharge", "fan", "run", "sensor", dis="AHU-1 Fan"), "kind": "Bool"})
RECS[-1].pop("unit")


def uri(name, kind="point"):
    return f"urn:point:haystack/site/{name}" if kind == "point" else f"urn:equip:haystack:site:{name}"


def ref(name):
    return "@" + ha.uri_to_ref(uri(name, "equip"))


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    from baler.haystack_import import import_records
    from baler.single import history
    from baler.single.app import App, make_server

    app = App(tmp_path_factory.mktemp("unit") / "d", graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in RECS], "site")
    now = int(time.time() * 1000)
    with app.pool.connection() as conn:
        history.write_point_values(conn, [(uri(n), v, now - 60_000, None) for n, v in (
            ("alpha.ahu1.dat", 61.0), ("alpha.ahu1.datsp", 55.0), ("alpha.vav1.zat", 78.5), ("alpha.vav1.zsp", 72.0),
            ("alpha.vav1.zmax", 80.0), ("alpha.ahu1.run", True))])
    app.accounts.create_user("admin@example.com", PW, "admin")
    for role in ("viewer", "operator"):
        app.accounts.create_user(f"{role}@example.com", PW, role, sites=[uri("alpha", "equip")])
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    tok = {r: requests.post(base + "/auth/login", json={"email": f"{r}@example.com", "password": PW}, timeout=10).json()["token"]
           for r in ("admin", "viewer", "operator")}
    yield {"app": app, "base": base, "tok": tok}
    srv.shutdown()
    app.close()


def test_a_hot_room_is_answered_from_the_units_page(env):
    got = call(env, "viewer", "GET", "/records/summary?id=" + ref("alpha.vav1")).json()
    zone = got["readings"][0]
    assert zone["dis"] == "VAV-1 Zone Temp" and zone["val"] == 78.5 and zone["unit"] == "°F" and zone["at"]
    assert [(s["dis"], s["val"]) for s in zone["setpoints"]] == [("VAV-1 Cooling SP", 72.0)]  # not the highest one
    other = next(r for r in got["readings"] if r["dis"] == "VAV-1 DAT")
    assert other["setpoints"] == [] and other["val"] is None  # a zone's setpoint is not the discharge's
    up = got["upstream"]
    assert [u["dis"] for u in up] == ["Alpha AHU-1"] and up[0]["running"]["val"] is True
    assert [(r["val"], r["setpoints"][0]["val"]) for r in up[0]["readings"]] == [(61.0, 55.0)]


def test_a_unit_elsewhere_reads_as_missing(env):
    for path in ("/records/summary?id=",):
        assert call(env, "admin", "GET", path + ref("zulu.ahu1")).status_code == 200
        elsewhere, nowhere = (call(env, "viewer", "GET", path + ref(n)) for n in ("zulu.ahu1", "alpha.none"))
        assert elsewhere.status_code == nowhere.status_code == 404 and elsewhere.text == nowhere.text


def test_where_and_what_a_unit_is_through_the_editor_and_the_file(env):
    from baler.single import edit, tagtable

    app, vav = env["app"], ref("alpha.vav1")
    body = {"id": vav, "set": {"floor": "2", "room": "203", "make": "Acme", "model": "V8", "serialNumber": "SN-9"}}
    assert call(env, "viewer", "PATCH", "/records", body).status_code == 403
    assert call(env, "operator", "PATCH", "/records", {**body, "id": ref("zulu.ahu1")}).status_code == 404
    assert call(env, "operator", "PATCH", "/records", body).status_code == 200
    got = call(env, "viewer", "GET", "/records/summary?id=" + vav).json()
    assert got["place"] == body["set"] and got["site"]["geoAddr"] == "1 Main St"
    assert call(env, "operator", "GET", "/records/edits?id=" + vav).json()[0]["detail"]["set"]["serialNumber"] == "SN-9"
    # the room finds it, though no name says it
    assert [r["dis"] for r in call(env, "viewer", "GET", "/records/search?q=room 203").json()["rows"]] == ["VAV-1"]
    # a template made from it is not that one unit
    tpl = edit.template_from_equip(app, uri("alpha.vav1", "equip"), "t")
    assert not set(tpl["equip"]) & set(body["set"])
    # a file may set them on a unit that never had them
    assert all(tagtable.value_tag_ok(t, set()) is None for t in unit_page.PLACE)
