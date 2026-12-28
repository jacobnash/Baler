"""Item 8a, part 2: per-site access. A viewer or operator limited to site alpha never reads, changes or learns of
site zulu: a zulu record is a 404 or left out of a list, never a 403 that names it. Every route a viewer or operator
can call is in access.ROUTES (scoped, global or refused), and a walk of all of them with a two-site install finds
no zulu in any answer and no change made through a zulu id."""

from __future__ import annotations

import hashlib
import threading
import time
from urllib.parse import quote

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
requests = pytest.importorskip("requests")

from test_single_routes import ACCESS, _examples

from baler import haystack_api as ha
from baler.single import access

PW = "correct horse battery staple"
T0 = 1_780_000_000_000  # ms


def _rec(i, **tags):
    out = {"id": {"_kind": "ref", "val": i}, "dis": tags.pop("dis", i.upper())}
    for k, v in tags.items():
        out[k] = {"_kind": "marker"} if v is True else {"_kind": "ref", "val": v[1:]} if str(v).startswith("@") else v
    return out


def _point(i, equip, site, *markers, **tags):
    return _rec(i, point=True, his=True, kind="Number", unit="°F", equipRef="@" + equip, siteRef="@" + site,
                tz="Toronto", **dict.fromkeys(markers, True), **tags)


RECS = [_rec("alpha", site=True, tz="Toronto", dis="Alpha Campus", area={"_kind": "number", "val": 1000, "unit": "ft²"}),
        _rec("zulu", site=True, tz="Toronto", dis="Zulu Campus", area={"_kind": "number", "val": 1000, "unit": "ft²"}),
        _rec("alpha.ahu1", equip=True, ahu=True, siteRef="@alpha", dis="Alpha AHU-1"),
        _rec("zulu.ahu1", equip=True, ahu=True, siteRef="@zulu", dis="Zulu AHU-1"),
        _point("alpha.ahu1.dat", "alpha.ahu1", "alpha", "discharge", "air", "temp", "sensor", dis="Alpha AHU-1 DAT"),
        _point("zulu.ahu1.dat", "zulu.ahu1", "zulu", "discharge", "air", "temp", "sensor", dis="Zulu AHU-1 DAT"),
        _point("zulu.ahu1.sp", "zulu.ahu1", "zulu", "discharge", "air", "temp", "sp", "writable", dis="Zulu AHU-1 SP")]
SITE = {s: f"urn:equip:haystack:site:{s}" for s in ("alpha", "zulu")}
EQUIP = {s: f"urn:equip:haystack:site:{s}.ahu1" for s in ("alpha", "zulu")}
POINT = {s: f"urn:point:haystack/site/{s}.ahu1.dat" for s in ("alpha", "zulu")}
TOPIC = {s: f"haystack/site/{s}.ahu1.dat" for s in ("alpha", "zulu")}
REF = {s: "@" + ha.uri_to_ref(POINT[s]) for s in POINT}
OFFSET = {"name": "Offset", "targets": "ahu and equip", "inputs": {"dat": {"filter": "discharge and air and temp and sensor"}},
          "expr": "dat * 1", "precision": 2}


def _snapshot(app) -> str:
    """Everything stored except the audit trails (a refusal is recorded there, as it should be)."""
    h = hashlib.sha256()
    with app.pool.connection() as conn:
        names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
        for n in names:
            # sessions: when a session was last used is restamped every so often, whatever the request did
            if n in ("auth_audit", "write_audit", "access_audit", "connector_audit", "calc_passes", "calc_runs", "sessions"):
                continue
            for row in conn.execute(f'SELECT * FROM "{n}"').fetchall():
                h.update(repr((n, tuple(row))).encode())
    return h.hexdigest() + f":{app.store.generation}"


@pytest.fixture(scope="module")
def two(tmp_path_factory):
    from baler.haystack_import import import_records
    from baler.single import calcs, dashboards, energy, site_calendar
    from baler.single import history as hist
    from baler.single.app import App, make_server

    app = App(tmp_path_factory.mktemp("sites") / "d", graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in RECS], "site")
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(POINT[s], 70.0 + k, T0 + k * 60_000, None) for s in POINT for k in range(30)])
        conn.execute("INSERT INTO rules (id, name, filter, code, created_at) VALUES ('r1', 'too warm', 'point', 'False', 0)")
        for s in ("alpha", "zulu"):
            conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at) VALUES (?,?,?,?,?)",
                         ("r1", POINT[s], f"{s} too warm", "warning", time.time() - 3600))
        alarm = {s: conn.execute("SELECT id FROM alarms WHERE point_uri = ?", (POINT[s],)).fetchone()[0] for s in POINT}
    from baler.single import findings

    findings.sync(app)  # a finding on each site, from the alarms above (alpha's first)
    with app.pool.connection() as conn:
        found = {s: conn.execute("SELECT id FROM findings WHERE site = ?", (SITE[s],)).fetchone()[0] for s in SITE}
    from baler.single import findings_handoff, findings_morning

    link = {s: findings_handoff.issue(app, found[s], f"{s} tech", f"tech@{s}.example", "admin")[1]["id"] for s in SITE}
    note = {s: findings_morning.add_note(app, {"role": "admin", "sub": "admin@example.com"}, SITE[s],
                                         f"{s} note: check the chiller")["id"] for s in SITE}
    site_calendar.add(app, [{"site": SITE[s], "from": "2026-12-25", "kind": "closed", "label": f"{s} holiday"}
                            for s in SITE], "admin")
    for s, name in (("alpha", "Flat"), ("zulu", "Zulu rate card")):
        energy.assign(app, SITE[s], energy.save_tariff(app, {"name": name, "energy_rate": 0.1})["id"])
    calc = calcs.save(app, OFFSET, "admin@example.com")["id"]
    boards = {s: dashboards.save(app, {"name": f"{s} board", "scope": {"sites": [SITE[s]]},
                                       "tiles": [{"type": "table", "filter": "point", "columns": "dis, siteRef"}]},
                                 "admin")["id"] for s in SITE}
    boards["all"] = dashboards.save(app, {"name": "Every site", "tiles": [{"type": "table", "filter": "point",
                                                                         "columns": "dis, siteRef"}]}, "admin")["id"]
    app.writes.audit("admin@example.com", "write", POINT["zulu"], 8, value=1, reason="zulu test")
    app.accounts.create_user("admin@example.com", PW, "admin")
    for role in ("viewer", "operator"):
        app.accounts.create_user(f"{role}@example.com", PW, role, sites=[SITE["alpha"]])
    app.accounts.create_user("wide@example.com", PW, "operator")  # not limited: every site, as before
    app.accounts.throttle.wait_why = lambda keys: (0.0, "")  # thousands of refusals from one address
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    tok = {r: requests.post(base + "/auth/login", json={"email": f"{r}@example.com", "password": PW},
                            timeout=10).json()["token"] for r in ("admin", "viewer", "operator", "wide")}
    admin = {"Authorization": f"Bearer {tok['admin']}"}
    tok["operator key"] = requests.post(base + "/auth/api-keys", headers=admin, timeout=10, json={
        "name": "alpha key", "role": "operator", "user": "operator@example.com"}).json()["key"]
    yield {"app": app, "base": base, "tok": tok, "alarm": alarm, "calc": calc, "boards": boards, "finding": found,
           "link": link, "note": note}
    srv.shutdown()
    app.close()


def call(env, who, method, path, body=None, raw=None):
    h = {"Authorization": f"Bearer {env['tok'][who]}", "Accept": "application/json"}
    if raw is not None:
        h["Content-Type"] = "application/json"
        return requests.request(method, env["base"] + path, headers=h, data=raw, timeout=60)
    return requests.request(method, env["base"] + path, headers=h, json=body, timeout=60)


LIMITED = ("viewer", "operator", "operator key")


# ------------------------------------------------------------------ the table and the walk

def test_every_viewer_or_operator_route_has_a_site_decision():
    """A new route a viewer or operator can call fails here until access.ROUTES says how it is scoped."""
    reachable = {k for k, least in ACCESS.items() if least not in ("admin", "code", "never")}
    assert sorted(reachable - set(access.ROUTES)) == [], "add these to access.ROUTES: scoped, global or refused"
    assert sorted(set(access.ROUTES) - set(ACCESS)) == [], "no longer routes: take them out of access.ROUTES"
    assert sorted(k for k in access.ROUTES if ACCESS[k] in ("admin", "code", "never")) == [], "admin routes need no decision"
    assert set(access.ROUTES.values()) <= {access.SCOPED, access.GLOBAL, access.REFUSED_KIND}


def _paths(env, template):
    """Concrete paths for a route template, with the ids of real zulu things where it takes one."""
    out = set()
    for p in _examples(template):
        out.add(p)
        if template.startswith("/calcs/{n}"):
            out.add(p.replace("/2", f"/{env['calc']}", 1))
        if template.startswith("/dashboards/{id}"):
            for b in (env["boards"]["zulu"], env["boards"]["all"]):  # alpha's may be deleted: it's theirs
                out.add(p.replace("x2", b))
        if template in ("/alarms/{n}/ack", "/periods/{n}/mute"):
            out.add(p.replace("2", str(env["alarm"]["zulu"])))
        if template.startswith("/findings/{n}"):
            out.add(p.replace("/2", f"/{env['finding']['zulu']}", 1))
        if template == "/findings/{n}/links/{n}/revoke":  # zulu's own link, and alpha's finding with zulu's link
            out.add(f"/findings/{env['finding']['zulu']}/links/{env['link']['zulu']}/revoke")
            out.add(f"/findings/{env['finding']['alpha']}/links/{env['link']['zulu']}/revoke")
        if template == "/morning/notes/{n}/dismiss":
            out.add(f"/morning/notes/{env['note']['zulu']}/dismiss")
    return sorted(out)


# query params naming zulu things, as each route family names them
ZULU_QUERY = (f"?point={quote(TOPIC['zulu'])}&id={quote(REF['zulu'])}&site={quote(SITE['zulu'])}"
              f"&sites={quote(SITE['zulu'])}&equip={quote('@' + EQUIP['zulu'])}&equips={quote(EQUIP['zulu'])}"
              f"&target={quote(EQUIP['zulu'])}&ts=2026-01-01T00:00:00Z&calc=1&range=pastYear")
ZULU_BODY = {"point": REF["zulu"], "id": REF["zulu"], "site": SITE["zulu"], "equip": "@" + EQUIP["zulu"],
             "sites": [SITE["zulu"]], "from": EQUIP["zulu"], "parent": SITE["zulu"], "kind": "point", "dis": "x",
             "value": 1, "reason": "x", "markers": ["temp"], "match": "*", "template": "x", "name": "x",
             "ops": [{"op": "tags", "id": POINT["zulu"], "set": {"zuluTest": True}}],
             "set": {"zuluTest": True}, "ids": [REF["zulu"]], "scope": {"sites": [SITE["zulu"]]}, "tiles": [],
             "until": "2099-01-01T00:00:00Z", "object": "schedule,1", "dry_run": False}


def test_the_walk_no_zulu_in_any_answer_and_no_change_through_a_zulu_id(two):
    env, app = two, two["app"]
    leaks, wrong = [], []
    for (m, t), kind in sorted(access.ROUTES.items()):
        if t in ("/auth/logout", "/auth/password", "/auth/setup", "/auth/login") or t.startswith("/ui"):
            continue
        for path in _paths(env, t):
            for who in LIMITED:
                if RANK[who] < RANK[ACCESS[(m, t)]]:
                    continue
                for q, body in (("", {}), (ZULU_QUERY, ZULU_BODY)):
                    before = _snapshot(app) if m != "GET" else None
                    r = call(env, who, m, path + q, body)
                    text = r.text.lower()
                    # a 404, or a 400 saying "no such ...", may name what was asked for, as for one that doesn't exist
                    if "zulu" in text and not (r.status_code == 404 or (r.status_code == 400 and '"no such' in text)):
                        leaks.append(f"{m} {path}{q[:30]} as {who}: {r.status_code} {r.text[:160]}")
                    if kind == access.REFUSED_KIND and (r.status_code != 403 or "limited to some sites" not in text):
                        wrong.append(f"{m} {path} as {who}: {r.status_code}, not the plain refusal")
                    if r.status_code == 403 and "zulu" in text:
                        wrong.append(f"{m} {path} as {who}: a 403 that names zulu")
                    if before is not None and body is ZULU_BODY and _snapshot(app) != before:
                        wrong.append(f"{m} {path} as {who}: something changed through a zulu id ({r.status_code})")
    assert not leaks, "\n".join(leaks)
    assert not wrong, "\n".join(wrong)


RANK = {"viewer": 0, "operator": 1, "operator key": 1, "public": -1}


def test_the_same_walk_lets_an_unlimited_user_see_zulu(two):
    """The other side: the fixture holds zulu where the walk looks, so its silence means something."""
    env = two
    seen = {p: "zulu" in call(env, "wide", "GET", p).text.lower()
            for p in ("/alarms", "/findings?state=all", f"/morning?site={quote(SITE['zulu'])}",
                      f"/morning/notes?site={quote(SITE['zulu'])}",
                      "/calendar", "/faults?range=pastYear", "/dashboards", "/tagging/sites", "/writes/audit",
                      f"/dashboards/{env['boards']['zulu']}", "/energy/tariffs", "/dashboards/_/choices")}
    assert all(seen.values()), seen


# ------------------------------------------------------------------ per route family

def test_haystack_read_nav_his_and_watch(two):
    env = two
    for who in LIMITED:
        r = call(env, who, "GET", "/api/read?filter=point")
        ids = [row["id"]["val"] for row in r.json()["rows"]]
        assert ids and all("alpha" in i for i in ids), (who, ids)
        assert "zulu" not in call(env, who, "GET", "/api/read?filter=site").text.lower()
        # a filter can't test zulu's tags through a path hop
        assert call(env, who, "GET", "/api/read?filter=" + quote('point and siteRef->dis=="Zulu Campus"')).json()["rows"] == []
        # by id: a zulu record reads as missing, as an unknown one does
        got = call(env, who, "GET", f"/api/read?id={quote(REF['zulu'])}").json()
        unknown = call(env, who, "GET", f"/api/read?id={quote('@urn:point:nope')}").json()
        assert got["rows"] == unknown["rows"] and "zulu" not in str(got).lower()
        nav = call(env, who, "GET", "/api/nav").text.lower()
        assert "alpha" in nav and "zulu" not in nav
        his = call(env, who, "GET", f"/api/hisRead?id={quote(REF['zulu'])}&range=pastYear")
        assert "zulu" not in his.text.lower() or his.json()["meta"].get("err")
        assert not his.json().get("rows")
        sub = call(env, who, "POST", "/api/watchSub", {"_kind": "grid", "meta": {"ver": "3.0", "watchDis": "w"},
                                                       "cols": [{"name": "id"}],
                                                       "rows": [{"id": {"_kind": "ref", "val": REF["zulu"][1:]}}]})
        assert "zulu" not in sub.text.lower()
    for op in ("hisWrite", "pointWrite"):
        grid = {"_kind": "grid", "meta": {"ver": "3.0", "id": {"_kind": "ref", "val": REF["zulu"][1:]}},
                "cols": [{"name": "ts"}, {"name": "val"}, {"name": "id"}, {"name": "level"}],
                "rows": [{"ts": {"_kind": "dateTime", "val": "2026-06-01T00:00:00Z", "tz": "UTC"},
                          "val": {"_kind": "number", "val": 1}, "id": {"_kind": "ref", "val": REF["zulu"][1:]},
                          "level": {"_kind": "number", "val": 8}}]}
        before = _snapshot(env["app"])
        r = call(env, "operator", "POST", f"/api/{op}", grid)
        assert r.json()["meta"].get("err"), (op, r.text[:200])
        assert _snapshot(env["app"]) == before


def test_alarms_ack_and_mute(two):
    env = two
    rows = call(env, "viewer", "GET", "/alarms?state=all").json()
    assert [r["message"] for r in rows] == ["alpha too warm"]
    z = env["alarm"]["zulu"]
    for who in ("operator", "operator key"):
        assert call(env, who, "POST", f"/alarms/{z}/ack").status_code == 404
        assert call(env, who, "POST", f"/periods/{z}/mute", {"reason": "x", "until": "2099-01-01T00:00:00Z"}).status_code == 404
    with env["app"].pool.connection() as conn:
        assert conn.execute("SELECT acked_at FROM alarms WHERE id = ?", (z,)).fetchone()[0] is None
    assert len(call(env, "wide", "GET", "/alarms?state=all").json()) == 2


def test_faults_kpis_energy_and_the_portfolio(two):
    env = two
    for path in ("/faults?sites=", "/energy?sites=", "/kpis?sites=", "/kpis/peak?sites="):
        r = call(env, "viewer", "GET", path + quote(SITE["zulu"]))
        assert r.status_code == 404, (path, r.text)
        unknown = call(env, "viewer", "GET", path + "nowhere")
        assert unknown.status_code in (400, 404)
    r = call(env, "viewer", "GET", "/kpis?sites=zulu")  # the end of an id, as KPIs read one: not another site's
    assert r.status_code == 404
    for path in ("/faults?range=pastYear", "/energy", "/kpis", "/kpis/peak", "/energy/tariffs", "/calendar", "/weather"):
        r = call(env, "viewer", "GET", path)
        assert r.status_code == 200 and "zulu" not in r.text.lower(), (path, r.text[:300])
    assert call(env, "viewer", "GET", "/calendar?site=" + quote(SITE["zulu"])).status_code == 404
    assert call(env, "viewer", "GET", "/energy/baseline?site=" + quote(SITE["zulu"])).status_code == 404
    tariffs = call(env, "viewer", "GET", "/energy/tariffs").json()
    assert [(t["name"], t["sites"]) for t in tariffs] == [("Flat", [SITE["alpha"]])]


def test_a_limited_user_reads_only_the_tariffs_that_price_their_sites(two):
    """#594: not another site's tariff, nor a default none of their sites is on; and changing one is an admin's."""
    from baler.single import energy

    env, app = two, two["app"]
    ids = {t["name"]: t["id"] for t in call(env, "admin", "GET", "/energy/tariffs").json()}

    def names(who):
        return {t["name"] for t in call(env, who, "GET", "/energy/tariffs").json()}

    std = energy.save_tariff(app, {"name": "Standard", "energy_rate": 0.2, "default": True})["id"]
    try:
        for who in LIMITED:
            assert names(who) == {"Flat"}, who  # alpha has its own, so the default prices none of theirs
            for m, path, body in (("POST", "/energy/tariffs", {"id": ids["Zulu rate card"], "name": "x"}),
                                  ("POST", "/energy/sites", {"site": SITE["zulu"], "tariff_id": None}),
                                  ("DELETE", "/energy/tariffs/" + ids["Zulu rate card"], None)):
                assert call(env, who, m, path, body).status_code == 403, (who, m, path)
        assert names("admin") == names("wide") == {"Flat", "Zulu rate card", "Standard"}
        energy.assign(app, SITE["alpha"], None)  # alpha is on the default now
        assert names("viewer") == {"Standard"}
        energy.assign(app, SITE["alpha"], ids["Zulu rate card"])  # shared: theirs to read, without the other site
        got = call(env, "viewer", "GET", "/energy/tariffs").json()
        assert [(t["name"], t["sites"]) for t in got] == [("Zulu rate card", [SITE["alpha"]])]
    finally:
        energy.assign(app, SITE["alpha"], ids["Flat"])
        assert call(env, "admin", "DELETE", "/energy/tariffs/" + std).status_code == 200


def test_dashboards_and_reports(two):
    env = two
    b = env["boards"]
    names = [d["name"] for d in call(env, "viewer", "GET", "/dashboards").json()]
    assert sorted(names) == ["Every site", "alpha board"]
    for p in (f"/dashboards/{b['zulu']}", f"/dashboards/{b['zulu']}/data", f"/dashboards/{b['zulu']}/report"):
        assert call(env, "viewer", "GET", p).status_code == 404, p
    assert call(env, "operator", "DELETE", f"/dashboards/{b['zulu']}").status_code == 404
    assert call(env, "operator", "POST", f"/dashboards/{b['zulu']}/send").status_code == 404
    assert call(env, "operator", "DELETE", f"/dashboards/{b['all']}").status_code == 404  # a portfolio one: read only
    # saved: only for their sites, never over another's, never a function tile
    assert call(env, "operator", "POST", "/dashboards", {"id": b["zulu"], "name": "mine now", "scope": {"sites": [SITE["alpha"]]},
                                                         "tiles": []}).status_code == 404
    assert call(env, "operator", "POST", "/dashboards", {"name": "z", "scope": {"sites": [SITE["zulu"]]}, "tiles": []}).status_code == 404
    assert call(env, "operator", "POST", "/dashboards", {"name": "all", "tiles": []}).status_code == 400
    assert call(env, "operator", "POST", "/dashboards", {"name": "f", "scope": {"sites": [SITE["alpha"]]},
                                                         "tiles": [{"type": "function", "fn": "x"}]}).status_code == 403
    ok = call(env, "operator", "POST", "/dashboards", {"name": "alpha 2", "scope": {"sites": [SITE["alpha"]]}, "tiles": []})
    assert ok.status_code == 200
    choices = call(env, "viewer", "GET", "/dashboards/_/choices").json()
    assert [s["dis"] for s in choices["sites"]] == ["Alpha Campus"] and "zulu" not in str(choices).lower()
    # the portfolio dashboard's data: alpha's points only, for the limited caller
    data = call(env, "viewer", "GET", f"/dashboards/{b['all']}/data")
    assert data.status_code == 200 and "zulu" not in data.text.lower() and "alpha" in data.text.lower(), data.text[:400]
    assert call(env, "viewer", "GET", f"/dashboards/{b['all']}/data?sites=" + quote(SITE["zulu"])).status_code == 404
    assert "zulu" in call(env, "wide", "GET", f"/dashboards/{b['all']}/data").text.lower()


def test_calcs_outputs_and_explain(two):
    env = two
    cid = env["calc"]
    r = call(env, "operator", "GET", f"/calcs/{cid}/explain?target={quote(EQUIP['zulu'])}&at={T0 + 600_000}")
    assert r.status_code == 404
    r = call(env, "operator", "GET", f"/calcs/{cid}/quality?target={quote(EQUIP['zulu'])}")
    assert r.status_code == 404
    # no target: the one target of theirs
    r = call(env, "operator", "GET", f"/calcs/{cid}/explain?at={T0 + 600_000}")
    assert r.status_code == 200 and "zulu" not in r.text.lower() and r.json()["target"] == EQUIP["alpha"], r.text[:300]
    params = call(env, "operator", "GET", f"/calcs/{cid}/params").json()
    assert [x["target"] for x in params["rows"]] == [EQUIP["alpha"]]
    for p in (f"/calcs/{cid}/audit", f"/calcs/{cid}/versions", f"/calcs/{cid}/diff?version=1", "/calcs/audit", "/calcs/deleted"):
        r = call(env, "operator", "GET", p)
        assert r.status_code == 403 and "zulu" not in r.text.lower(), p
    # a failed run's error names each failing target, any site's: not for a limited user (review finding)
    with env["app"].pool.connection() as conn:
        conn.execute("INSERT INTO calc_runs (calc_id, version, started_at, seconds, targets, rows, ok, error)"
                     " VALUES (?, 1, ?, 0.1, 2, 0, 0, ?)", (cid, T0 / 1000, f"{EQUIP['zulu']}: no data"))
    try:
        assert "zulu" in call(env, "wide", "GET", f"/calcs/{cid}/runs").text.lower()  # the control: it is there
        for who in LIMITED:
            r = call(env, who, "GET", f"/calcs/{cid}/runs")
            assert r.status_code == 200 and "zulu" not in r.text.lower(), (who, r.text[:300])
            assert r.json()[0]["error"] == "failed" and r.json()[0]["targets"] is None
    finally:
        with env["app"].pool.connection() as conn:
            conn.execute("DELETE FROM calc_runs WHERE error LIKE '%zulu%'")


def test_a_limited_user_whose_sites_are_unreadable_reaches_nothing(two):
    """Fail closed: users.sites that can't be read (or a list emptied outside the API) is no site, not every
    site (review finding: a list narrowed to nothing was read as no filter)."""
    env, app = two, two["app"]
    app.accounts.create_user("broken@example.com", PW, "viewer", sites=[SITE["alpha"]])
    with app.pool.connection() as conn:
        conn.execute("UPDATE users SET sites = '[]' WHERE email = 'broken@example.com'")
    env["tok"]["broken"] = requests.post(env["base"] + "/auth/login", json={"email": "broken@example.com",
                                                                            "password": PW}, timeout=10).json()["token"]
    for p in ("/faults", "/energy", f"/dashboards/{env['boards']['all']}/data", "/api/read?filter=site",
              "/alarms?state=all"):
        r = call(env, "broken", "GET", p)
        assert "alpha" not in r.text.lower() and "zulu" not in r.text.lower(), (p, r.status_code, r.text[:200])
    for p in ("/kpis", "/kpis/peak"):  # no KPI here to show a leak by: the empty list itself is refused
        assert call(env, "broken", "GET", p).status_code == 404, p


def test_records_edits_and_ingest(two):
    env, app = two, two["app"]
    before = _snapshot(app)
    for m, p, b in (("PATCH", "/records", {"id": REF["zulu"], "set": {"x": True}}),
                    ("POST", "/records/bulk", {"ids": [REF["zulu"]], "set": {"x": True}}),
                    ("POST", "/records", {"kind": "point", "key": "haystack/site/new1", "equip": "@" + EQUIP["zulu"], "dis": "new"}),
                    ("POST", "/records/templates", {"from": "@" + EQUIP["zulu"], "name": "copy"}),
                    ("POST", "/records/from-template", {"template": "x", "site": SITE["zulu"], "dis": "x"}),
                    ("POST", "/ingest", [{"point": TOPIC["zulu"], "value": 1}])):
        r = call(env, "operator", m, p, b)
        assert r.status_code == 404, (m, p, r.status_code, r.text[:200])
    assert call(env, "operator", "POST", "/records", {"kind": "site", "dis": "new site"}).status_code == 403
    # deleting a reading is admin-only (review of 65a6f5f): refused to an operator before any site is looked at
    assert call(env, "operator", "DELETE", f"/ingest/history?point={quote(TOPIC['zulu'])}&ts={(T0 // 1000)}&reason=x").status_code == 403
    # deleting a record is admin-only (2026-12-24): an operator is refused outright, on any site
    for ref in (REF["zulu"], REF["alpha"]):
        assert call(env, "operator", "DELETE", "/records?id=" + quote(ref)).status_code == 403
    assert _snapshot(app) == before
    # a bulk edit by filter reaches alpha's records only
    r = call(env, "operator", "POST", "/records/bulk", {"filter": "point", "set": {"x": True}, "dry_run": True})
    assert r.json()["matched"] == 1
    assert call(env, "viewer", "GET", "/records/edits?id=" + quote(REF["zulu"])).json() == []
    # the search (#410): alpha's records, and an empty answer that names and counts alpha's only
    got = call(env, "viewer", "GET", "/records/search?q=dat").json()
    assert [r["dis"] for r in got["rows"]] == ["Alpha AHU-1 DAT"]
    got = call(env, "viewer", "GET", "/records/search?q=zulu").json()
    assert got["rows"] == [] and "Nothing on Alpha Campus" in got["none"] and "Zulu Campus" not in got["none"]
    assert len(call(env, "wide", "GET", "/records/search?q=zulu").json()["rows"]) == 4
    assert call(env, "viewer", "GET", f"/ingest/history?point={quote(TOPIC['zulu'])}").status_code == 404
    assert len(call(env, "viewer", "GET", f"/ingest/history?point={quote(TOPIC['alpha'])}&start=0").json()) == 30


def test_writes_and_schedules(two):
    env = two
    r = call(env, "operator", "POST", "/writes", {"point": REF["zulu"], "value": 1, "reason": "x"})
    unknown = call(env, "operator", "POST", "/writes", {"point": "@urn:point:nope", "value": 1, "reason": "x"})
    assert (r.status_code, r.json()["error"].split(":")[0]) == (unknown.status_code, unknown.json()["error"].split(":")[0])
    assert call(env, "viewer", "GET", "/writes?point=" + quote(REF["zulu"])).status_code == 404
    assert "zulu" not in call(env, "viewer", "GET", "/writes/audit").text.lower()
    assert "zulu" in call(env, "wide", "GET", "/writes/audit").text.lower()
    r = call(env, "operator", "POST", "/schedules", {"equip": "@" + EQUIP["zulu"], "object": "schedule,1", "reason": "x",
                                                     "weekly": []})
    assert r.status_code in (400, 404) and "no such equipment" in r.json()["error"]


def test_tagging(two):
    env, app = two, two["app"]
    rows = call(env, "viewer", "GET", "/tagging/sites").json()
    assert [r["dis"] for r in rows] == ["Alpha Campus"]
    for p in ("/tagging/equips", "/tagging/csv", "/tagging/validate", "/tagging/export-model", "/tagging/point?id=x"):
        assert call(env, "viewer", "GET", p + ("&" if "?" in p else "?") + "site=" + quote(SITE["zulu"])).status_code == 404, p
        assert call(env, "viewer", "GET", p).status_code == 404, p  # no site: the whole model, not theirs
    model = call(env, "viewer", "GET", "/tagging/export-model?site=" + quote(SITE["alpha"]))
    assert model.status_code == 200 and "zulu" not in model.text.lower() and "alpha" in model.text.lower()
    before = _snapshot(app)
    ops = [{"op": "tags", "id": POINT["zulu"], "set": {"zuluTest": True}}]
    assert call(env, "viewer", "POST", "/tagging/preview", {"ops": ops}).status_code == 404
    assert call(env, "operator", "POST", "/tagging/apply", {"ops": ops}).status_code == 404
    assert call(env, "operator", "POST", "/tagging/apply", {"ops": [{"op": "move", "id": POINT["alpha"],
                                                                     "equip": EQUIP["zulu"]}]}).status_code == 404
    assert call(env, "operator", "POST", "/tagging/apply", {"ops": [{"op": "site", "id": EQUIP["alpha"],
                                                                     "site": SITE["zulu"]}]}).status_code == 404
    assert call(env, "operator", "POST", "/tagging/pattern", {"site": SITE["zulu"], "match": "*", "markers": ["temp"],
                                                              "dry_run": False}).status_code == 404
    assert _snapshot(app) == before
    ok = call(env, "operator", "POST", "/tagging/preview", {"ops": [{"op": "tags", "id": POINT["alpha"], "set": {"t1": True}}]})
    assert ok.status_code == 200


def test_refused_routes_say_nothing_about_any_site(two):
    env = two
    for p in ("/jobs", "/connectors", "/tagging/changes", "/tagging/import-report", "/rules/packs"):
        r = call(env, "operator", "GET", p)
        assert r.status_code == 403 and r.json() == {"error": access.REFUSED_MESSAGE}, p
        assert call(env, "wide", "GET", p).status_code not in (401, 403), p  # unlimited: as before


# ------------------------------------------------------------------ users, keys, admins

def test_an_admin_is_never_limited_and_sites_are_checked(two):
    env, app = two, two["app"]
    me = app.accounts.get_user_by_email("admin@example.com")["id"]
    for sites, code in (([SITE["alpha"]], 400), ([], 400), (None, 400), (["urn:equip:nope"], 400), ("alpha", 400)):
        assert call(env, "admin", "PATCH", f"/auth/users/{me}", {"sites": sites}).status_code == code, sites
    assert "zulu" in call(env, "admin", "GET", "/api/read?filter=site").text.lower()
    r = call(env, "admin", "POST", "/auth/users", {"email": "dev@example.com", "password": PW, "role": "device",
                                                   "sites": [SITE["alpha"]]})
    assert r.status_code == 400


def test_a_scope_change_ends_sessions_and_narrows_the_users_keys_at_once(two):
    env, app = two, two["app"]
    base = env["base"]
    app.accounts.create_user("mover@example.com", PW, "operator", sites=[SITE["alpha"], SITE["zulu"]])
    uid = app.accounts.get_user_by_email("mover@example.com")["id"]
    t = requests.post(base + "/auth/login", json={"email": "mover@example.com", "password": PW}, timeout=10).json()["token"]
    key = call(env, "admin", "POST", "/auth/api-keys", {"name": "mover", "role": "viewer", "user": uid}).json()["key"]
    env["tok"]["mover"], env["tok"]["mover key"] = t, key
    assert "zulu" in call(env, "mover key", "GET", "/api/read?filter=site").text.lower()
    assert call(env, "admin", "PATCH", f"/auth/users/{uid}", {"sites": [SITE["alpha"]]}).status_code == 200
    assert call(env, "mover", "GET", "/auth/me").status_code == 401  # the session ended
    assert "zulu" not in call(env, "mover key", "GET", "/api/read?filter=site").text.lower()  # the key narrowed
    me = call(env, "mover key", "GET", "/auth/me").json()
    assert me["sites"] == [SITE["alpha"]]
    # the scope change is in the audit, before and after, with who made it
    audit = next(c for c in call(env, "admin", "GET", "/auth/changes").json() if c["target"] == "mover@example.com")
    assert audit["event"] == "sites changed" and audit["actor"] == "admin@example.com"
    assert audit["before"] == {"sites": sorted([SITE["alpha"], SITE["zulu"]])} and audit["after"] == {"sites": [SITE["alpha"]]}
    # promoted to admin: every site is theirs, and the key has the sites it was given, no more (#596)
    assert call(env, "admin", "PATCH", f"/auth/users/{uid}", {"role": "admin"}).status_code == 200
    assert call(env, "mover key", "GET", "/auth/me").json()["sites"] == sorted([SITE["alpha"], SITE["zulu"]])
    # a key can't have more than its user's role, and stops when the user is disabled or deleted
    assert call(env, "admin", "PATCH", f"/auth/users/{uid}", {"role": "viewer"}).status_code == 200
    assert call(env, "admin", "POST", "/auth/api-keys", {"name": "x", "role": "operator", "user": uid}).status_code == 400
    assert call(env, "mover key", "GET", "/auth/me").status_code == 200
    assert call(env, "admin", "PATCH", f"/auth/users/{uid}", {"disabled": True}).status_code == 200
    assert call(env, "mover key", "GET", "/auth/me").status_code == 401
    assert call(env, "admin", "PATCH", f"/auth/users/{uid}", {"disabled": False}).status_code == 200
    assert call(env, "mover key", "GET", "/auth/me").status_code == 200
    assert call(env, "admin", "DELETE", f"/auth/users/{uid}").status_code == 200
    assert call(env, "mover key", "GET", "/auth/me").status_code == 401
    assert next(k for k in app.accounts.list_api_keys() if k["name"] == "mover")["revoked_at"] is not None


def _signed_in(env, email):
    env["tok"][email] = requests.post(env["base"] + "/auth/login", json={"email": email, "password": PW},
                                      timeout=10).json()["token"]
    return email


def test_taking_a_users_last_site_away_never_gives_every_site(two):
    """#593: null or an empty list is refused and changes nothing, so they still can't read another site."""
    env, app = two, two["app"]
    uid = app.accounts.create_user("last@example.com", PW, "viewer", sites=[SITE["alpha"]])["id"]
    for sites in ([], None):
        r = call(env, "admin", "PATCH", f"/auth/users/{uid}", {"sites": sites})
        assert r.status_code == 400 and "every site" in r.json()["error"], (sites, r.text)
        assert app.accounts.get_user(uid)["sites"] == [SITE["alpha"]]
        r = call(env, "admin", "POST", "/auth/users", {"email": "new593@example.com", "role": "viewer", "sites": sites})
        assert r.status_code == 400 and app.accounts.get_user_by_email("new593@example.com") is None
    who = _signed_in(env, "last@example.com")
    for p in ("/api/read?filter=site", "/faults", "/kpis", "/energy", "/alarms?state=all"):
        r = call(env, who, "GET", p)
        assert r.status_code == 200 and "zulu" not in r.text.lower(), (p, r.text[:200])
    assert not [c for c in call(env, "admin", "GET", "/auth/changes").json() if c["target"] == "last@example.com"]


def test_adding_a_user_refuses_a_key_it_does_not_know(two):
    """A misspelt `sites` was dropped, and the account got every site."""
    env, app = two, two["app"]
    for key in ("site", "Sites", "site_ids", "code"):
        r = call(env, "admin", "POST", "/auth/users", {"email": "typo@example.com", "role": "viewer", key: [SITE["alpha"]]})
        assert r.status_code == 400 and f"can't set {key}" in r.json()["error"], (key, r.text)
        assert app.accounts.get_user_by_email("typo@example.com") is None


def test_adding_a_user_without_sites_still_gives_every_site(two):
    """What API clients written before #593 send. The page always sends sites for a viewer or operator."""
    env = two
    r = call(env, "admin", "POST", "/auth/users", {"email": "nosites@example.com", "role": "viewer"})
    assert r.status_code == 201 and r.json()["sites"] is None, r.text


def test_only_the_exact_word_says_every_site(two):
    env, app = two, two["app"]
    uid = app.accounts.create_user("exact@example.com", PW, "viewer", sites=[SITE["alpha"]])["id"]
    for sites in ("ALL", "", [""], [None], ["all"]):
        assert call(env, "admin", "PATCH", f"/auth/users/{uid}", {"sites": sites}).status_code == 400, sites
        r = call(env, "admin", "POST", "/auth/users", {"email": "exact2@example.com", "role": "viewer", "sites": sites})
        assert r.status_code == 400 and app.accounts.get_user_by_email("exact2@example.com") is None, sites
    assert app.accounts.get_user(uid)["sites"] == [SITE["alpha"]]


@pytest.mark.parametrize("stored", ["not json", "[", '"all"', "null", "{}"])
def test_stored_sites_that_cannot_be_read_are_no_site(two, stored):
    from baler.single import access

    env, app = two, two["app"]
    user = app.accounts.get_user_by_email("garbled@example.com") or app.accounts.create_user(
        "garbled@example.com", PW, "viewer", sites=[SITE["alpha"]])
    with app.pool.connection() as conn:
        conn.execute("UPDATE users SET sites = ? WHERE id = ?", (stored, user["id"]))
    assert app.accounts.get_user(user["id"])["sites"] == []
    assert access.caller_sites(app, {"sub": user["id"], "role": "viewer"}) == ()
    r = call(env, _signed_in(env, "garbled@example.com"), "GET", "/api/read?filter=site")
    assert "alpha" not in r.text.lower() and "zulu" not in r.text.lower()


def test_every_site_is_an_explicit_choice_and_audited(two):
    env, app = two, two["app"]
    uid = app.accounts.create_user("widen@example.com", PW, "viewer", sites=[SITE["alpha"]])["id"]
    r = call(env, "admin", "PATCH", f"/auth/users/{uid}", {"sites": "all"})
    assert r.status_code == 200 and r.json()["sites"] is None, r.text
    audit = next(c for c in call(env, "admin", "GET", "/auth/changes").json() if c["target"] == "widen@example.com")
    assert (audit["event"], audit["actor"]) == ("sites changed", "admin@example.com")
    assert audit["before"] == {"sites": [SITE["alpha"]]} and audit["after"] == {"sites": None}
    assert "zulu" in call(env, _signed_in(env, "widen@example.com"), "GET", "/api/read?filter=site").text.lower()


@pytest.mark.parametrize("between", ["admin", "device"])
def test_a_limited_person_made_something_else_and_back_is_as_limited(two, between):
    """#606: the role change cleared the list, and the change back gave every site."""
    env, app = two, two["app"]
    who = f"back-{between}@example.com"
    uid = app.accounts.create_user(who, PW, "viewer", sites=[SITE["alpha"]])["id"]
    key = call(env, "admin", "POST", "/auth/api-keys", {"name": who, "role": "viewer", "user": uid}).json()["key"]
    env["tok"][who + " key"] = key
    assert call(env, "admin", "PATCH", f"/auth/users/{uid}", {"role": between}).status_code == 200
    if between == "admin":  # the stored list does not limit an admin, by session, key or Haystack
        _signed_in(env, who)
        # a key made for them now reaches every site; the one from before keeps the site it was given (#596)
        env["tok"][who + " new key"] = call(env, "admin", "POST", "/auth/api-keys",
                                            {"name": who + " new", "role": "viewer", "user": uid, "sites": "all"}).json()["key"]
        for caller in (who, who + " new key"):
            assert call(env, caller, "GET", "/auth/me").json()["sites"] is None
            assert "zulu" in call(env, caller, "GET", "/api/read?filter=site").text.lower()
            assert "zulu" in call(env, caller, "GET", "/faults").text.lower()
        assert call(env, who + " key", "GET", "/auth/me").json()["sites"] == [SITE["alpha"]]
        assert "zulu" not in call(env, who + " key", "GET", "/api/read?filter=site").text.lower()
    r = call(env, "admin", "PATCH", f"/auth/users/{uid}", {"role": "operator"})
    assert r.status_code == 200 and r.json()["sites"] == [SITE["alpha"]], r.text
    _signed_in(env, who)
    assert call(env, who, "GET", "/auth/me").json()["sites"] == [SITE["alpha"]]
    for caller in (who, who + " key", *([who + " new key"] if between == "admin" else [])):
        assert "zulu" not in call(env, caller, "GET", "/api/read?filter=site").text.lower()


@pytest.mark.parametrize("was", ["admin", "device"])
def test_an_unlimited_account_made_viewer_or_operator_must_be_given_sites(two, was):
    env, app = two, two["app"]
    for i, role in enumerate(("viewer", "operator")):
        uid = app.accounts.create_user(f"{was}{i}@example.com", PW, was)["id"]
        r = call(env, "admin", "PATCH", f"/auth/users/{uid}", {"role": role})
        assert r.status_code == 400 and "which sites" in r.json()["error"], r.text
        with pytest.raises(ValueError, match="which sites"):
            app.accounts.set_role(uid, role)
        assert app.accounts.get_user(uid)["role"] == was
        for sites, stored in (([SITE["alpha"]], [SITE["alpha"]]), ("all", None)):
            r = call(env, "admin", "PATCH", f"/auth/users/{uid}", {"role": role, "sites": sites})
            assert r.status_code == 200 and (r.json()["role"], r.json()["sites"]) == (role, stored), r.text
    # a viewer made operator keeps what they have, every site included
    assert call(env, "admin", "PATCH", f"/auth/users/{uid}", {"role": "viewer"}).json()["sites"] is None


def test_an_account_stored_with_every_site_keeps_it(two):
    """#593 changed what a request says, not what is stored: users.sites NULL, as every account made before has,
    is still every site, and another change to the account leaves it so."""
    env, app = two, two["app"]
    uid = app.accounts.create_user("old@example.com", PW, "viewer")["id"]
    with app.pool.connection() as conn:
        assert conn.execute("SELECT sites FROM users WHERE id = ?", (uid,)).fetchone()[0] is None
    assert call(env, "admin", "PATCH", f"/auth/users/{uid}", {"display_name": "Old"}).json()["sites"] is None
    got = call(env, _signed_in(env, "old@example.com"), "GET", "/api/read?filter=site").text.lower()
    assert "alpha" in got and "zulu" in got


def test_the_key_list_says_what_a_request_with_the_key_meets(two):
    """#591: a disabled, demoted or removed person's key reads as not usable, exactly while it is refused."""
    env, app = two, two["app"]
    uid = app.accounts.create_user("leaver@example.com", PW, "operator", sites=[SITE["alpha"]])["id"]
    env["tok"]["leaver key"] = call(env, "admin", "POST", "/auth/api-keys",
                                    {"name": "leaver key", "role": "operator", "user": uid}).json()["key"]

    def state():
        got = next(k for k in call(env, "admin", "GET", "/auth/api-keys").json() if k["name"] == "leaver key")["state"]
        assert call(env, "leaver key", "GET", "/auth/me").status_code == (200 if got == "active" else 401), got
        return got

    assert state() == "active"
    for change, says in (({"disabled": True}, "not usable: owner disabled"), ({"disabled": False}, "active"),
                         ({"role": "viewer"}, "not usable: owner's role is below the key's"), ({"role": "operator"}, "active")):
        assert call(env, "admin", "PATCH", f"/auth/users/{uid}", change).status_code == 200
        assert state() == says, change
    assert call(env, "admin", "DELETE", f"/auth/users/{uid}").status_code == 200
    assert state() == "not usable: owner removed"


def test_a_key_whose_user_was_demoted_below_it_stops(two):
    env, app = two, two["app"]
    app.accounts.create_user("demoted@example.com", PW, "operator", sites=[SITE["alpha"]])
    uid = app.accounts.get_user_by_email("demoted@example.com")["id"]
    env["tok"]["demoted key"] = call(env, "admin", "POST", "/auth/api-keys",
                                     {"name": "d", "role": "operator", "user": uid}).json()["key"]
    assert call(env, "demoted key", "GET", "/auth/me").status_code == 200
    app.accounts.set_role(uid, "viewer")
    assert call(env, "demoted key", "GET", "/auth/me").status_code == 401


def test_tag_suggestions_are_scoped_to_the_callers_sites(two, monkeypatch):
    """The suggestion engine's routes (merged beside this work): another site's workbench, equip card or
    suggestion reads as missing to a limited user, with suggestions switched on."""
    from baler.single import site_settings, tagsuggest

    env, app = two, two["app"]
    monkeypatch.setitem(site_settings.DEFAULTS, "tag_suggestions", True)
    for p in ("/tagging/workbench", "/tagging/equip?key=x"):
        for who in LIMITED:
            got = call(env, who, "GET", p + ("&" if "?" in p else "?") + "site=" + quote(SITE["zulu"]))
            assert got.status_code == 404 and "zulu" not in got.text.lower(), (p, who)
            assert call(env, who, "GET", p).status_code == 404, (p, who)  # no site: not the whole install
    assert call(env, "viewer", "GET", "/tagging/workbench?site=" + quote(SITE["alpha"])).status_code == 200
    with app.pool.connection() as conn:
        conn.execute(tagsuggest.LOG)
        conn.execute("INSERT OR REPLACE INTO tag_suggestions (key, site, kind, title, confidence, offered, shown_at) "
                     "VALUES ('zulu-key', ?, 'point', 'zulu dat', 0.9, 1, 0)", (SITE["zulu"],))
    for who in ("operator", "operator key"):
        got = call(env, who, "POST", "/tagging/suggestions/reject", {"key": "zulu-key"})
        assert got.status_code == 404 and "zulu" not in got.text.lower()
    with app.pool.connection() as conn:
        assert conn.execute("SELECT outcome FROM tag_suggestions WHERE key = 'zulu-key'").fetchone()[0] is None
    assert call(env, "wide", "POST", "/tagging/suggestions/reject", {"key": "zulu-key"}).status_code == 200


def _key(env, name, who="admin", **body):
    """A new key by POST /auth/api-keys, usable as `name` in call(); its row as the answer gives it."""
    r = call(env, who, "POST", "/auth/api-keys", {"name": name, **body})
    assert r.status_code == 201, r.text
    env["tok"][name] = r.json()["key"]
    return r.json()


def _sites_read(env, who):
    text = call(env, who, "GET", "/api/read?filter=site").text.lower()
    return {s for s in SITE if s in text}


def test_a_key_made_with_only_a_name_is_the_least_one(two):
    """#596: a client that says nothing more gets a viewer key for 90 days with its creator's sites, on record."""
    env, app = two, two["app"]
    k = _key(env, "plain")
    assert k["role"] == "viewer" and k["sites"] == "all" and k["user"] is None
    assert abs(k["expires_at"] - time.time() - 90 * 86400) < 60
    with app.pool.connection() as conn:
        assert conn.execute("SELECT sites FROM api_keys WHERE id = ?", (k["id"],)).fetchone()[0] == '"all"'
    k = _key(env, "for operator", user="operator@example.com")  # its person's sites, kept with the key
    assert k["sites"] == [SITE["alpha"]] and _sites_read(env, "for operator") == {"alpha"}


def test_no_expiry_and_every_site_are_said_never_left_empty(two):
    env = two
    assert _key(env, "forever", expires_in_days="never", sites="all")["expires_at"] is None
    for bad in ({"expires_in_days": None}, {"expires_in_days": 0}, {"expires_in_days": "soon"}, {"sites": None}, {"sites": []},
                {"sites": ["urn:equip:nope"]}):
        r = call(env, "admin", "POST", "/auth/api-keys", {"name": "bad", **bad})
        assert r.status_code == 400, (bad, r.text)
    assert "bad" not in {k["name"] for k in call(env, "admin", "GET", "/auth/api-keys").json()}


def test_a_key_reaches_only_the_sites_it_was_given_and_never_more_than_its_person(two):
    env, app = two, two["app"]
    k = _key(env, "one site", sites=[SITE["alpha"]])  # for nobody
    assert k["sites"] == [SITE["alpha"]] and _sites_read(env, "one site") == {"alpha"}
    assert call(env, "one site", "GET", "/jobs").status_code == 403  # limited, as a person is
    _key(env, "admin's alpha", user="admin@example.com", sites=[SITE["alpha"]])  # less than its person reaches
    assert _sites_read(env, "admin's alpha") == {"alpha"}
    for body, why in (({"user": "operator@example.com", "sites": [SITE["zulu"]]}, "can't reach a site they can't"),
                      ({"user": "viewer@example.com", "role": "operator"}, "more than their role"),
                      ({"role": "admin", "sites": [SITE["alpha"]]}, "admin key reaches every site")):
        r = call(env, "admin", "POST", "/auth/api-keys", {"name": "too much", **body})
        assert r.status_code == 400 and why in r.json()["error"], r.text
    # its person moved to another site: the key does not follow them there
    uid = app.accounts.create_user("moved@example.com", PW, "viewer", sites=[SITE["alpha"]])["id"]
    _key(env, "moved", user=uid)
    assert call(env, "admin", "PATCH", f"/auth/users/{uid}", {"sites": [SITE["zulu"]]}).status_code == 200
    assert _sites_read(env, "moved") == set()
    # a creator limited to some sites (none can make keys today) could give only those
    limited = {"role": "operator", "sub": app.accounts.get_user_by_email("operator@example.com")["id"]}
    assert access.sites_to_give(app, limited, {}) == [SITE["alpha"]]
    for sites in ("all", [SITE["zulu"]]):
        with pytest.raises(ValueError, match="its creator can't"):
            access.sites_to_give(app, limited, {"sites": sites})


def test_keys_made_before_keys_recorded_their_sites_reach_what_they_did(two):
    env, app = two, two["app"]
    _key(env, "old for nobody", sites=[SITE["alpha"]])
    uid = app.accounts.create_user("oldkey@example.com", PW, "viewer", sites=[SITE["alpha"]])["id"]
    _key(env, "old for a person", user=uid)
    with app.pool.connection() as conn:  # as such a key's row is
        conn.execute("UPDATE api_keys SET sites = NULL, expires_at = NULL WHERE name LIKE 'old for %'")
    assert _sites_read(env, "old for nobody") == {"alpha", "zulu"}
    assert _sites_read(env, "old for a person") == {"alpha"}
    app.accounts.update_user(uid, {"sites": [SITE["zulu"]]})
    assert _sites_read(env, "old for a person") == {"zulu"}  # it still follows its person
    with app.pool.connection() as conn:  # a stored list that can't be read: nothing, never everything
        conn.execute("UPDATE api_keys SET sites = '{' WHERE name = 'old for nobody'")
    assert _sites_read(env, "old for nobody") == set()


def test_a_page_closed_to_a_limited_person_is_audited(two):
    """#599: a site they lack, on the pages an admin asks about; an ordinary list's refusal isn't."""
    env = two
    for path in ("/jobs", "/tagging/changes"):
        assert call(env, "viewer", "GET", path).status_code == 403
    assert call(env, "operator", "POST", "/connectors/map", {}).status_code == 403
    rows = {(e["event"], e["who"], e["detail"].split(" (")[0]) for e in two["app"].accounts.throttle.recent(1000)}
    assert ("view refused", "viewer@example.com", "GET /jobs, as viewer") in rows
    assert ("change refused", "operator@example.com", "POST /connectors/map, as operator") in rows
    assert not [r for r in rows if "/tagging/changes" in r[2]]


def test_a_key_in_its_last_14_days_is_marked(two):
    env, app = two, two["app"]
    for name, days in (("ends in 13", 13), ("ends in 15", 15), ("no end", "never"), ("ended", 13), ("stopped", 13)):
        _key(env, name, expires_in_days=days)
    with app.pool.connection() as conn:
        conn.execute("UPDATE api_keys SET expires_at = ? WHERE name = 'ended'", (int(time.time()) - 5,))
        conn.execute("UPDATE api_keys SET revoked_at = 1 WHERE name = 'stopped'")
    got = {k["name"]: k["expires_soon"] for k in call(env, "admin", "GET", "/auth/api-keys").json()}
    assert {n: got[n] for n in ("ends in 13", "ends in 15", "no end", "ended", "stopped")} == {
        "ends in 13": True, "ends in 15": False, "no end": False, "ended": False, "stopped": False}


def test_a_connector_path_baler_does_not_pass_on_is_audited(two):
    env = two
    recent = two["app"].accounts.throttle.recent
    n = len(recent(1000, "change refused"))
    assert requests.post(env["base"] + "/connectors/bacnet/api/reboot", json={}, timeout=10).status_code == 404  # nobody
    assert len(recent(1000, "change refused")) == n
    for who in ("wide", "admin"):
        for m, path, code in (("POST", "write", 403), ("POST", "reboot/1", 404), ("DELETE", "reboot/2", 404), ("GET", "secrets", 404)):
            assert call(env, who, m, "/connectors/bacnet/api/" + path, None).status_code == code, (m, path)
        role = "operator" if who == "wide" else "admin"
        got = {(e["event"], e["detail"].split(" (1")[0].split(" (2")[0]) for e in recent(1000) if e["who"] == f"{who}@example.com"}
        other = "/connectors/bacnet/api/(a path Baler doesn't pass on), as " + role
        assert {("change refused", "POST " + other), ("change refused", "DELETE " + other), ("view refused", "GET " + other),
                ("change refused", f"POST /connectors/bacnet/api/write, as {role}")} <= got, got


def test_an_operator_keeps_the_calendar_of_their_sites_only(two):
    """#560: added and removed with the change in the audit; another site reads as one that isn't there."""
    env = two
    entry = {"from": "2026-07-01", "to": "2026-07-03", "kind": "closed", "label": "Refit"}
    assert call(env, "viewer", "POST", "/calendar", {**entry, "site": SITE["alpha"]}).status_code == 403
    for body in ({**entry, "site": SITE["zulu"]}, [{**entry, "site": SITE[s]} for s in ("alpha", "zulu")]):
        no = call(env, "operator", "POST", "/calendar", body)
        assert no.status_code == 400 and no.json()["error"].startswith("no such site")
    rows = call(env, "admin", "GET", "/calendar").json()
    assert not any(r["label"] == "Refit" for r in rows)  # nothing of the mixed list either
    zulu = next(r["id"] for r in rows if r["site"] == SITE["zulu"])
    assert call(env, "operator", "DELETE", f"/calendar/{zulu}").status_code == 404
    assert zulu in {r["id"] for r in call(env, "admin", "GET", "/calendar").json()}
    got = call(env, "operator", "POST", "/calendar", {**entry, "site": SITE["alpha"]})
    assert got.status_code == 200, got.text
    assert call(env, "operator", "DELETE", f"/calendar/{got.json()['added'][0]['id']}").status_code == 200
    gone, added = env["app"].accounts.changes(2)
    assert (added["event"], added["actor"], added["target"], added["after"]["label"]) == (
        "calendar entry added", "operator@example.com", SITE["alpha"], "Refit")
    assert gone["event"] == "calendar entry deleted" and gone["before"]["label"] == "Refit"
