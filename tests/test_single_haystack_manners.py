"""QA C4-C10, the Haystack API's manners, through the real single-node server.

C4  an error reaches every format: CSV and trio (no grid meta) get an HTTP error with the
    message as text; zinc and JSON keep the error grid at 200 (the Haystack convention);
    every format names it in X-Haystack-Error.
C5  any valid Ref is answered: an unknown one is "unknown rec" (it was an internal
    SyntaxError from the graph store), and SkySpark-style ids (`@p:demo:r:2a4f...`)
    round-trip through read, hisRead, filters and watches.
C7  ops has name and summary; Accept honours `application/json;v=3` and q-values.
C8  site, equip and point agree on tz; hisStart/hisEnd are in the record's zone (mod stays
    UTC, as Haxall has it); a zero offset is written Z.
C9  401 and 404 are error grids (WWW-Authenticate kept); HEAD works; an empty hisRead range,
    a bad limit and an unknown navId are errors; a range may be written `a..b`.
Plus an enum point with Str history (the QA fixtures list).

Where Haxall 4.0.6 answers differently it is noted on the test (probed 2026-12-22 against
the local sn-haxall): it, too, loses errors in CSV/trio, ignores limit=abc and q-values,
has no name/summary on ops and answers HEAD 501.
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

import pytest

oh = pytest.importorskip("openhay")
requests = pytest.importorskip("requests")

PW = "manners-password-1"
SKY = "p:demo:r:2a4f"  # SkySpark's id shape: colons in the id itself


def _recs():
    m = oh.MARKER
    return [
        {"id": oh.Ref("site-ny"), "site": m, "dis": "NY Site", "tz": "New_York"},
        {"id": oh.Ref("site-utc"), "site": m, "dis": "UTC Site", "tz": "UTC"},
        {"id": oh.Ref(f"{SKY}0001"), "equip": m, "ahu": m, "dis": "AHU-1", "siteRef": oh.Ref("site-ny")},
        {"id": oh.Ref(f"{SKY}0002"), "point": m, "his": m, "temp": m, "sensor": m, "air": m, "discharge": m,
         "kind": "Number", "unit": "°F", "dis": "DAT", "equipRef": oh.Ref(f"{SKY}0001"),
         "siteRef": oh.Ref("site-ny"), "tz": "New_York"},
        {"id": oh.Ref(f"{SKY}0003"), "point": m, "his": m, "kind": "Str", "enum": "off,heat,cool",
         "dis": "Mode", "equipRef": oh.Ref(f"{SKY}0001"), "siteRef": oh.Ref("site-ny")},
        {"id": oh.Ref("wx"), "equip": m, "dis": "Weather", "siteRef": oh.Ref("site-utc")},
        {"id": oh.Ref("wx-oat"), "point": m, "his": m, "temp": m, "sensor": m, "air": m, "outside": m,
         "kind": "Number", "unit": "°F", "dis": "OAT", "equipRef": oh.Ref("wx"), "siteRef": oh.Ref("site-utc")},
    ]


@pytest.fixture(scope="module")
def srv(tmp_path_factory):
    from baler.haystack_import import import_records
    from baler.single.app import App, make_server

    app = App(tmp_path_factory.mktemp("manners"), graph_in_memory=True)
    import_records(app.store, _recs(), "sky")
    app.accounts.create_user("admin@example.com", PW, "admin")
    server = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    tok = requests.post(base + "/auth/login", json={"email": "admin@example.com", "password": PW}).json()["token"]
    s = requests.Session()
    s.headers["Authorization"] = f"Bearer {tok}"
    ids = {str(r["dis"]): r["id"].id for r in oh.decode_grid(s.get(base + "/api/read?filter=dis",
                                                                    headers={"Accept": "text/zinc"}).text).rows}
    # history: two days of the DAT and the mode, and an hour of the UTC weather point
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    for name, vals in (("DAT", [55.0, 56.5, 57.25]), ("Mode", ["off", "heat", "cool"]), ("OAT", [30.0, 31.0, 32.0])):
        rows = [{"ts": now - timedelta(hours=30 - 12 * i), "val": oh.Number(v, "°F") if isinstance(v, float) else v}
                for i, v in enumerate(vals)]
        g = oh.Grid(meta={"id": oh.Ref(ids[name])}, cols=[oh.Col("ts"), oh.Col("val")], rows=rows)
        r = s.post(base + "/api/hisWrite", data=oh.encode_grid(g, "zinc").encode(),
                   headers={"Content-Type": "text/zinc", "Accept": "text/zinc"})
        assert r.status_code == 200 and " err" not in r.text.split("\n")[0], r.text[:300]
    yield base, s, ids
    server.shutdown()
    app.close()


def _zinc(s, url, **kw):
    r = s.get(url, headers={"Accept": "text/zinc", **kw.pop("headers", {})}, **kw)
    return r, oh.decode_grid(r.text) if r.headers.get("Content-Type", "").startswith("text/zinc") else None


# --------------------------------------------------------------------------- C4


@pytest.mark.parametrize(("accept", "status", "ctype"), [
    ("text/zinc", 200, "text/zinc"), ("application/json", 200, "application/json"),
    ("text/csv", 400, "text/plain"), ("text/trio", 400, "text/plain"),
])
def test_c4_a_filter_error_reaches_every_format(srv, accept, status, ctype):
    base, s, _ = srv
    r = s.get(base + "/api/read?filter=a%3D%3D", headers={"Accept": accept})
    assert r.status_code == status and r.headers["Content-Type"].startswith(ctype), (r.status_code, r.text[:200])
    assert "filter" in r.headers["X-Haystack-Error"]
    if status == 200:
        assert oh.decode_grid(r.text).is_error
    else:
        assert r.text.startswith("error: filter") and r.text != "empty\n"


def test_c4_a_good_csv_read_has_no_error_header(srv):
    base, s, _ = srv
    r = s.get(base + "/api/read?filter=site", headers={"Accept": "text/csv"})
    assert r.status_code == 200 and "X-Haystack-Error" not in r.headers and "NY Site" in r.text


# --------------------------------------------------------------------------- C5


@pytest.mark.parametrize("ref", ["@nope", "@p:demo:r:2a4f", "@a.b-c~2D:x", "@urn:point:nowhere"])
def test_c5_any_valid_ref_is_unknown_rec_not_an_internal_error(srv, ref):
    base, s, _ = srv
    for path in (f"hisRead?id={ref}&range=today", f"nav?navId={ref}"):
        _, g = _zinc(s, f"{base}/api/{path}")
        assert g.is_error and g.meta["dis"] == f"unknown rec: {ref}", (path, g.meta)
    _, g = _zinc(s, f"{base}/api/read?id={ref}")
    assert not g.is_error and g.rows[0].get("id") is None  # read by id: a null row, as Haxall
    _, g = _zinc(s, f"{base}/api/read", params={"filter": f"equipRef=={ref}"})
    assert not g.is_error and not g.rows
    r, g = _zinc(s, f"{base}/api/watchSub?id={ref}&watchDis=c5")
    assert r.status_code == 200 and not g.is_error


def test_c5_skyspark_ids_round_trip(srv):
    base, s, ids = srv
    dat, ahu = ids["DAT"], ids["AHU-1"]
    assert SKY in dat and SKY in ahu
    _, g = _zinc(s, f"{base}/api/read?id=@{dat}")
    assert g.rows[0]["id"].id == dat
    _, g = _zinc(s, f"{base}/api/read", params={"filter": f"equipRef==@{ahu}"})
    assert {r["id"].id for r in g.rows} == {dat, ids["Mode"]}
    _, g = _zinc(s, f"{base}/api/hisRead", params={"id": f"@{dat}", "range": "pastWeek"})
    assert not g.is_error and len(g.rows) == 3 and g.meta["id"].id == dat
    _, g = _zinc(s, f"{base}/api/nav", params={"navId": f"@{ahu}"})
    assert dat in {r["id"].id for r in g.rows}
    sub = oh.Grid(meta={"watchDis": "sky"}, cols=[oh.Col("id")], rows=[{"id": oh.Ref(dat)}])
    r = s.post(base + "/api/watchSub", data=oh.encode_grid(sub, "zinc").encode(),
               headers={"Content-Type": "text/zinc", "Accept": "text/zinc"})
    g = oh.decode_grid(r.text)
    assert [x["id"].id for x in g.rows] == [dat]


def test_c5_multi_id_his_read(srv):
    base, s, ids = srv
    def batch(names, **meta):
        req = oh.Grid(meta={"range": "pastWeek", **meta}, cols=[oh.Col("id")],
                      rows=[{"id": oh.Ref(ids[n])} for n in names])
        r = s.post(base + "/api/hisRead", data=oh.encode_grid(req, "zinc").encode(),
                   headers={"Content-Type": "text/zinc", "Accept": "text/zinc"})
        return oh.decode_grid(r.text)

    g = batch(["DAT", "Mode"])
    assert not g.is_error and [c.name for c in g.cols] == ["ts", "v0", "v1"], g.meta
    assert [c.meta["id"].id for c in g.cols[1:]] == [ids["DAT"], ids["Mode"]]
    # New_York and UTC points together: the zone to read them in is the caller's to name
    assert "timezone" in batch(["DAT", "OAT"]).meta["dis"]
    assert not batch(["DAT", "OAT"], tz="UTC").is_error


# --------------------------------------------------------------------------- C7


def test_c7_ops_has_name_and_summary(srv):
    base, s, _ = srv
    _, g = _zinc(s, base + "/api/ops")
    assert [c.name for c in g.cols][:2] == ["name", "summary"]
    by = {r["name"]: r for r in g.rows}
    assert {"about", "read", "hisRead", "watchSub"} <= set(by)
    assert by["read"]["summary"] and "\n" not in by["read"]["summary"]


@pytest.mark.parametrize(("accept", "want"), [
    ("application/json;v=3", "json3"), ("application/json; v=4", "hayson"),
    ("text/csv;q=0.5, text/zinc", "zinc"), ("text/zinc;q=0.2, application/json", "hayson"),
    ("application/json;q=0, text/zinc;q=0.1", "zinc"), ("text/html, */*;q=0.8", "zinc"),
])
def test_c7_accept_versions_and_q_values(srv, accept, want):
    base, s, _ = srv
    r = s.get(base + "/api/read?filter=site", headers={"Accept": accept})
    assert r.status_code == 200, r.text[:200]
    got = "zinc" if r.text.startswith("ver:") else oh.sniff(r.text)
    assert got == want, (accept, r.text[:120])


def test_c7_an_accept_it_cant_produce_is_406(srv):
    base, s, _ = srv
    r = s.get(base + "/api/read?filter=site", headers={"Accept": "image/png"})
    assert r.status_code == 406 and "X-Haystack-Error" in r.headers


# --------------------------------------------------------------------------- C8


def test_c8_site_equip_and_point_agree_on_tz(srv):
    base, s, _ = srv
    _, g = _zinc(s, base + "/api/read?filter=dis")
    tz = {r["dis"]: r["tz"] for r in g.rows}
    # AHU-1 and Mode carry no tz of their own: they take the site's (an equip read as UTC)
    assert tz == {"NY Site": "New_York", "AHU-1": "New_York", "DAT": "New_York", "Mode": "New_York",
                  "UTC Site": "UTC", "Weather": "UTC", "OAT": "UTC"}


def test_tz12_an_equip_on_its_site_by_a_siteref_tag_and_its_points_take_the_sites_tz(tmp_path):
    """QA tz 12: the demo's controller equip was on its site by a stored siteRef tag, not the graph
    link, so it and its points read in UTC while the site was New_York; the points had no siteRef.
    The tag counts for tz, and a point takes its equip's site for both."""
    from rdflib import URIRef

    from baler import haystack_api as ha
    from baler import ingest, record_edit
    from baler.haystack_import import import_records
    from baler.single.app import App

    app = App(tmp_path, graph_in_memory=True)
    try:
        import_records(app.store, [{"id": oh.Ref("chi"), "site": oh.MARKER, "dis": "Chicago Office", "tz": "Chicago"}],
                       "t")
        site = app.backend.read_filter("site", None)[0]
        equip, point = "urn:equip:fbf/ctl/ahu", "urn:point:fbf/ctl/ahu/sp"
        record_edit.create_record(app.store, "equip", equip, {"dis": "Controller AHU", "tags": {"ahu": True}})
        record_edit.create_record(app.store, "point", point, {"dis": "SP", "tags": {"sp": True, "kind": "Number"}},
                                  equip)
        app.store.add_many(ingest.tag_triples(URIRef(equip), {"siteRef": site["id"]}))
        got = {r["dis"]: r for r in app.backend.read_ids([oh.Ref(ha.uri_to_ref(u)) for u in (equip, point)])}
        assert got["Controller AHU"]["tz"] == "Chicago" and got["Controller AHU"]["siteRef"].id == site["id"].id
        assert got["SP"]["tz"] == "Chicago" and got["SP"]["siteRef"].id == site["id"].id
        # read by a filter too (no equip in the same batch), and filtered by its site
        sp = app.backend.read_filter("sp", None)[0]
        assert sp["tz"] == "Chicago" and sp["siteRef"].id == site["id"].id
        # an equip on no site stays in the default
        record_edit.create_record(app.store, "equip", "urn:equip:fbf/ctl/lone", {"dis": "Lone"})
        assert app.backend.read_filter('dis=="Lone"', None)[0]["tz"] == "UTC"
    finally:
        app.close()


def test_c8_history_extent_in_the_records_zone_and_mod_in_utc(srv):
    base, s, ids = srv
    _, g = _zinc(s, f"{base}/api/read?id=@{ids['DAT']}")
    rec = g.rows[0]
    for k in ("hisStart", "hisEnd"):
        assert rec[k].tzinfo.key == "America/New_York", (k, rec[k])
    assert rec["mod"].utcoffset() == timedelta(0)  # Folio's convention: mod is UTC, in Haxall too
    _, g = _zinc(s, f"{base}/api/hisRead", params={"id": f"@{ids['DAT']}", "range": "pastWeek"})
    assert "New_York" in str(g.meta["hisStart"].tzinfo)


def test_c8_utc_history_is_written_z(srv):
    base, s, ids = srv
    r = s.get(f"{base}/api/hisRead", params={"id": f"@{ids['OAT']}", "range": "pastWeek"},
              headers={"Accept": "text/zinc"})
    rows = r.text.strip().split("\n")[2:]
    assert rows and all(":00Z UTC," in x for x in rows), rows
    r = s.get(f"{base}/api/hisRead", params={"id": f"@{ids['OAT']}", "range": "pastWeek"},
              headers={"Accept": "application/json"})
    assert '"val":"' in r.text and "+00:00" not in r.text, r.text[:300]


# --------------------------------------------------------------------------- C9


@pytest.mark.parametrize(("accept", "kind"), [("text/zinc", "zinc"), ("application/json", "json"), ("text/csv", "text")])
def test_c9_401_and_404_are_error_grids(srv, accept, kind):
    base, s, _ = srv
    r = requests.get(base + "/api/read?filter=site", headers={"Accept": accept})
    assert r.status_code == 401 and "Bearer" in r.headers["WWW-Authenticate"]
    r2 = s.get(base + "/api/nosuchop", headers={"Accept": accept})
    assert r2.status_code == 404
    for resp, says in ((r, "sign in"), (r2, "unknown op: nosuchop")):
        assert says in resp.headers["X-Haystack-Error"]
        if kind == "text":
            assert resp.headers["Content-Type"].startswith("text/plain") and says in resp.text
        else:
            g = oh.decode_grid(resp.text)
            assert g.is_error and says in g.meta["dis"]


@pytest.mark.parametrize("path", ["/api/about", "/api/read?filter=site", "/ui/"])
def test_c9_head_answers_like_get_without_a_body(srv, path):
    base, s, _ = srv
    r = s.head(base + path, headers={"Accept": "text/zinc"})
    g = s.get(base + path, headers={"Accept": "text/zinc"})
    assert r.status_code == 200 == g.status_code and r.content == b""
    assert r.headers["Content-Type"] == g.headers["Content-Type"]


@pytest.mark.parametrize(("path", "says"), [
    ("hisRead?id=@{DAT}&range=", "range is empty"),
    ("read?filter=point&limit=abc", "limit must be a whole number above zero"),
    ("read?filter=point&limit=0", "limit must be a whole number above zero"),
    ("read?filter=point&limit=1.5", "limit must be a whole number above zero"),
    ("ops?limit=abc", "limit must be"),
    ("defs?limit=-1", "limit must be"),
])
def test_c9_bad_arguments_are_errors_not_defaults(srv, path, says):
    base, s, ids = srv
    _, g = _zinc(s, f"{base}/api/" + path.format(DAT=ids["DAT"]))
    assert g.is_error and says in g.meta["dis"], g.meta


def test_c9_a_range_may_use_two_dots(srv):
    base, s, ids = srv
    today = datetime.now(timezone.utc).date()
    a, b = today - timedelta(days=3), today + timedelta(days=1)
    want = None
    for rng in (f"{a},{b}", f"{a}..{b}",
                f"{a}T00:00:00Z UTC,{b}T00:00:00Z UTC", f"{a}T00:00:00Z UTC..{b}T00:00:00Z UTC"):
        _, g = _zinc(s, f"{base}/api/hisRead", params={"id": f"@{ids['DAT']}", "range": rng})
        assert not g.is_error, (rng, g.meta)
        want = want or len(g.rows)
        assert len(g.rows) == want == 3, rng


# --------------------------------------------------------------------------- fixtures: enum + Str history


def test_enum_point_with_str_history(srv):
    base, s, ids = srv
    _, g = _zinc(s, base + "/api/read", params={"filter": "enum"})
    assert [r["enum"] for r in g.rows] == ["off,heat,cool"] and g.rows[0]["kind"] == "Str"
    _, g = _zinc(s, f"{base}/api/hisRead", params={"id": f"@{ids['Mode']}", "range": "pastWeek"})
    assert [r["val"] for r in g.rows] == ["off", "heat", "cool"]
    _, g = _zinc(s, f"{base}/api/read?id=@{ids['Mode']}")
    assert g.rows[0]["curVal"] == "cool"
