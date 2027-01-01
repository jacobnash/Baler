"""The Findings list (#557): limited to what is happening now (and opening that way for an operator), a cost column in
the finding's own words, and every heading sorting, the choices kept in the browser. #405: the list and its exports
limited to one site, and every row of a list that mixes sites (Findings, Alarms, a dashboard's fault and alarm tiles
and its report) names its site. #607: on a server whose zone (UTC) is not its sites', every time on Findings, Alarms,
fault history and the findings export is on its site's clock with its zone named; a list over sites on several clocks
says so once; a time a person types says which clock it is read on before it is saved. Each test names what it holds."""

from __future__ import annotations

import io
import os
import re
import subprocess
import threading
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from test_single_findings import (  # noqa: F401 - fixtures
    EQ,
    NOW,
    PW,
    RECS,
    RULE,
    SITE,
    D,
    H,
    _everything,
    alarm,
    app,
    oh,
    rules_ran,
    write,
)

from baler.single import findings as fx

E2E = Path(__file__).resolve().parent / "e2e"
ADMIN = {"who": "Ada Admin", "email": "admin@example.com", "kind": "user", "role": "admin", "sub": "a1"}


def _valid(app, aid):  # noqa: F811 - fixtures
    with app.pool.connection() as conn:  # judged on valid inputs: a building fault, priced
        conn.execute("UPDATE alarms SET inputs_valid = 1 WHERE id = ?", (aid,))


def _four(app, t):  # noqa: F811 - fixtures
    """Two faults on now (Alpha AHU-1 for 5 h, Zulu AHU-1 for 2 h), one that cleared a day ago (Alpha AHU-2) and one
    raised by hand (not costed, not on now)."""
    for p in ("alpha.ahu1.dat", "alpha.ahu1.datsp", "alpha.ahu1.hv", "alpha.ahu1.cv", "alpha.ahu2.dat", "zulu.ahu1.dat"):
        write(app, p, t - 2 * D, t + 60)
    rules_ran(app, t - 3 * D, t + D)
    for p, a, b in (("alpha.ahu1.hv", t - 5 * H, None), ("zulu.ahu1.dat", t - 2 * H, None),
                    ("alpha.ahu2.dat", t - 30 * H, t - 29 * H)):
        _valid(app, alarm(app, "r-hc", p, a, b))
    fx.sync(app, t)
    fx.raise_finding(app, {"equip": "@" + EQ["alpha.ahu2"], "title": "belt squeals",
                           "class": "equipment"}, ADMIN, _everything(), now=t)
    return {f["subject"] + ("+hand" if f["kind"] == "manual" else ""): f
            for f in fx.listing(app, _everything(), state="all", now=t) if f["kind"] != "data"}


def _operator(app, email, sites=None):  # noqa: F811 - fixtures
    u = app.accounts.create_user(email, PW, "operator", sites=sites)
    return {"role": "operator", "sub": u["id"], "email": email, "kind": "user"}


def test_the_list_carries_what_the_page_filters_and_sorts_on(app):  # noqa: F811 - fixtures
    """Happening now is the record's occurring; the cost is its one figure (findings.costs), a not costed one with why."""
    got = _four(app, time.time())
    on = {k: f["occurring"] for k, f in got.items()}
    assert on == {EQ["alpha.ahu1"]: True, EQ["zulu.ahu1"]: True, EQ["alpha.ahu2"]: False,
                  EQ["alpha.ahu2"] + "+hand": False}, on
    costs = {k: (f["cost"]["costed"], f["cost"].get("cost")) for k, f in got.items()}
    assert costs[EQ["alpha.ahu1"]] == (True, 10.0) and costs[EQ["zulu.ahu1"]] == (True, 4.0), costs
    assert costs[EQ["alpha.ahu2"]] == (True, 2.0), costs
    assert costs[EQ["alpha.ahu2"] + "+hand"][0] is False


def test_every_finding_and_alarm_names_its_site(app):  # noqa: F811 - fixtures
    """#405: two sites each with an AHU-1: each row of Findings and of Alarms says which site it is at."""
    from baler.single import alarms

    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 2 * H)
    alarm(app, "r-hc", "zulu.ahu1.dat", NOW - 2 * H)
    fx.sync(app, NOW)
    got = {(f["equip_dis"], f["site_dis"]) for f in fx.listing(app, _everything(), state="all", now=NOW)
           if f["kind"] != "data"}
    assert got == {("AHU-1", "Alpha Campus"), ("Zulu AHU-1", "Zulu Campus")}, got
    on = {(a["point_dis"], a["site_dis"]) for a in alarms.list_alarms(app, "open", now=NOW)}
    assert on == {("AHU-1 heating valve", "Alpha Campus"), ("Zulu DAT", "Zulu Campus")}, on


def test_a_dashboards_fault_and_alarm_tiles_and_its_report_name_each_rows_site(app):  # noqa: F811 - fixtures
    """#405: the tiles already carry the site (dashboards take sites, and the faults tile and the report's tables had a
    site column); the emailed text report's fault lines did not."""
    from baler.single import dashboards as db

    for p in ("alpha.ahu1.hv", "zulu.ahu1.dat"):
        _valid(app, alarm(app, "r-hc", p, NOW - 5 * H))
    faults = db._faults_tile(app, None, None, "2026-12-23..2026-12-23")
    assert {(r["equip_dis"], r["site_dis"]) for r in faults["rows"]} == {("AHU-1", "Alpha Campus"),
                                                                          ("Zulu AHU-1", "Zulu Campus")}, faults["rows"]
    al = db._alarms_tile(app, None, None)
    assert {(r["point"], r["site"]) for r in al["rows"]} == {("AHU-1 heating valve", "Alpha Campus"),
                                                              ("Zulu DAT", "Zulu Campus")}, al["rows"]
    v = {"name": "Air handlers", "range": "today", "resolved": None, "scope": {"sites": [], "equips": []},
         "generated_at": "2026-12-23T17:00:00+00:00",
         "tiles": [{"type": "faults", "title": "Faults", "data": faults}, {"type": "alarms", "title": "Open alarms", "data": al}]}
    text = db.render_text(v)
    assert "on AHU-1 (Alpha Campus):" in text and "on Zulu AHU-1 (Zulu Campus):" in text, text
    assert "Alpha Campus: AHU-1 heating valve" in text and "Zulu Campus: Zulu DAT" in text, text
    page = db.render_html(v)
    assert page.count("Alpha Campus") >= 2 and page.count("Zulu Campus") >= 2


def test_the_export_is_of_the_site_chosen_and_never_of_one_the_caller_may_not_see(app):  # noqa: F811 - fixtures
    """#405: the list's export takes the site the list is limited to; a site outside the caller's is refused, as no
    such site, naming nothing of it."""
    from baler.single import access
    from baler.single import findings_export as fe

    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 2 * H)
    alarm(app, "r-hc", "zulu.ahu1.dat", NOW - 2 * H)
    fx.sync(app, NOW)
    me = _operator(app, "zed@example.com", [SITE["zulu"]])
    rows = fe.model(app, me, SITE["zulu"], "all", NOW)["rows"]
    assert [r["full"]["site"] for r in rows if r["full"]["kind"] != "data"] == [SITE["zulu"]], rows
    with pytest.raises(access.NotFound) as no:
        fe.model(app, me, SITE["alpha"], "all", NOW)
    assert "Alpha Campus" not in str(no.value)


def test_a_cost_all_counted_under_another_fault_says_so(app):  # noqa: F811 - fixtures
    """#557 review: the list's Cost cell says "counted under" from the record, never a bare 0.00."""
    row = {"hours": 3.0, "cost": 0.0, "exact_per_hour": 2.0, "cost_per_hour": 2.0, "currency": "USD",
           "cost_shared_with": ["AHU not using free cooling"], "cost_shared_hours": 3.0, "cost_counted_elsewhere": True}
    c = fx._cost_of({}, row, NOW - 3 * H, NOW, NOW, "America/Toronto", {})
    assert c["counted_elsewhere"] and c["shared_with"] == ["AHU not using free cooling"], c
    row.update(cost=6.0, cost_counted_elsewhere=False, cost_shared_hours=1.0)
    assert not fx._cost_of({}, row, NOW - 3 * H, NOW, NOW, "America/Toronto", {})["counted_elsewhere"]


@pytest.fixture
def live(app):  # noqa: F811 - fixtures
    from baler.single.app import make_server

    got = _four(app, time.time())
    tomorrow = (datetime.now(timezone.utc) + timedelta(days=3)).date().isoformat()  # snoozed, and not on now (#635)
    fx.act(app, got[EQ["alpha.ahu2"] + "+hand"]["id"], "snooze", {"until": tomorrow}, ADMIN, now=time.time())
    app.accounts.create_user("operator@example.com", PW, "operator")
    app.accounts.create_user("admin@example.com", PW, "admin")
    app.accounts.throttle.wait_why = lambda keys: (0.0, "")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield app, f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def test_the_findings_list_in_a_browser(live):
    """tests/e2e/single_ui_findings_lists.js"""
    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    _app, base = live
    r = subprocess.run(["node", str(E2E / "single_ui_findings_lists.js")],
                       env={**os.environ, "BASE": base, "PASS": PW, "SHOTS": os.environ.get("BALER_UI_SHOTS", "")},
                       capture_output=True, text=True, timeout=240, check=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 23, r.stdout


# ------------------------------------------------------------------ #607: the site's clock, never the server's


def _zoned(tmp_path, zones):
    """The findings test site, its sites (and their points) on the given haystack zones; the server's is UTC."""
    from baler.haystack_import import import_records
    from baler.single.app import App

    def site_of(r):
        return r["id"]["val"].split(".")[0]
    recs = [{**r, "tz": zones[site_of(r)]} if "tz" in r else r for r in RECS]
    a = App(tmp_path / "data", graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in recs], "site")
    with a.pool.connection() as conn:
        conn.execute("INSERT INTO rules (id, name, filter, code, created_at, pack_rule, cost_per_hour) VALUES "
                     "(?,?,?,?,0,?,?)", (RULE["id"], RULE["name"], RULE["filter"], RULE["code"], RULE["pack_rule"],
                                         RULE["cost_per_hour"]))
    return a


def _serve(a):
    import requests

    from baler.single.app import make_server

    a.accounts.create_user("admin@example.com", PW, "admin")
    a.accounts.create_user("operator@example.com", PW, "operator")
    a.accounts.throttle.wait_why = lambda keys: (0.0, "")
    srv = make_server(a, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    tok = requests.post(base + "/auth/login", json={"email": "admin@example.com", "password": PW}, timeout=10).json()["token"]
    return srv, base, {"Authorization": f"Bearer {tok}"}


def _faults_muted_acked(a, t):
    """On Alpha: a fault on now, acknowledged and muted; its finding snoozed and given a due date. On Zulu: one that
    cleared."""
    from baler.single import mutes

    for p in ("alpha.ahu1.dat", "alpha.ahu1.datsp", "alpha.ahu1.hv", "alpha.ahu1.cv", "alpha.ahu2.dat", "zulu.ahu1.dat"):
        write(a, p, t - 3 * D, t + 60)
    rules_ran(a, t - 4 * D, t + D)
    on = alarm(a, "r-hc", "alpha.ahu1.hv", t - 5 * H)
    _valid(a, on)
    _valid(a, alarm(a, "r-hc", "zulu.ahu1.dat", t - 30 * H, t - 29 * H))
    with a.pool.connection() as conn:
        conn.execute("UPDATE alarms SET acked_at = ?, acked_by = 'op' WHERE id = ?", (t - 4 * H, on))
    mutes.mute(a, on, "op", "contractor on site", t + 4 * H, now=t)
    fx.sync(a, t)
    f = next(f for f in fx.listing(a, _everything(), state="all", now=t) if f["subject"] == EQ["alpha.ahu1"])
    fx.act(a, f["id"], "assign", {"owner_name": "Acme", "owner_email": "acme@example.com", "due": "2030-01-02"},
           ADMIN, now=t)
    return on


SERVERS = re.compile(r"\bUTC\b|\+00:00|\bGMT\b")  # a time on the server's clock (UTC), said or as an offset


def _strings(v, path=""):
    if isinstance(v, dict):
        for k, x in v.items():
            yield from _strings(x, f"{path}.{k}")
    elif isinstance(v, list):
        for i, x in enumerate(v):
            yield from _strings(x, f"{path}[{i}]")
    elif isinstance(v, str):
        yield path, v


def test_every_list_and_export_on_a_server_in_another_zone_is_on_the_sites_clock(tmp_path):
    """Both sites in Tokyo, the server in UTC: no list, record or export says a time in UTC, and each row of a list
    whose times the page writes (Alarms, fault history, the mute log) carries its site's zone."""
    import requests

    a = _zoned(tmp_path, {"alpha": "Tokyo", "zulu": "Tokyo"})
    t = time.time()
    _faults_muted_acked(a, t)
    srv, base, hdr = _serve(a)
    try:
        def get(path):
            r = requests.get(base + path, headers=hdr, timeout=120)
            assert r.status_code == 200, (path, r.status_code, r.text[:300])
            return r
        day = time.strftime("%Y-%m-%d", time.gmtime(t - 2 * D)) + ".." + time.strftime("%Y-%m-%d", time.gmtime(t + D))
        got = {"/findings": get("/findings?state=all").json(), "/alarms": get("/alarms?state=all").json(),
               "/faults": get(f"/faults?range={day}").json(), "/writes/audit": get("/writes/audit?via=mute").json()}
        for f in got["/findings"]:
            got[f"/findings/{f['id']}"] = get(f"/findings/{f['id']}").json()
        book = zipfile.ZipFile(io.BytesIO(get("/findings/export.xlsx?state=all").content))
        got["/findings/export.xlsx"] = {n: book.read(n).decode("utf-8", "replace") for n in book.namelist()
                                        if n.startswith("xl/")}
        bad = [(route, where, x[:120]) for route, v in got.items() for where, x in _strings(v) if SERVERS.search(x)]
        assert not bad, bad
        # the times the page writes from epoch seconds: each row says whose clock
        rows = {"/alarms": got["/alarms"], "/faults": got["/faults"]["rows"], "/writes/audit": got["/writes/audit"]}
        zones = {k: {r.get("tz") for r in v} for k, v in rows.items()}
        assert zones == {k: {"Asia/Tokyo"} for k in rows}, zones
        assert all(len(v) for v in rows.values()), rows
    finally:
        srv.shutdown()
        a.close()


def test_an_export_of_sites_on_two_clocks_gives_its_times_on_each_never_the_servers(tmp_path):
    """Alpha in Tokyo, Zulu in Toronto, the server in UTC: the cover names both zones and gives its date on each."""
    from baler.single import findings_export as fe
    from baler.single import findings_pdf as fp

    a = _zoned(tmp_path, {"alpha": "Tokyo", "zulu": "Toronto"})
    try:
        t = time.time()
        _faults_muted_acked(a, t)
        m = fe.model(a, ADMIN, None, "all", t)
        cover = dict(m["cover"])
        for k in ("Time zone", "Period", "As of"):
            assert not SERVERS.search(cover[k]), (k, cover[k])
            assert "Alpha Campus" in cover[k] and "Zulu Campus" in cover[k], (k, cover[k])
        assert "Asia/Tokyo" in cover["Time zone"] and "America/Toronto" in cover["Time zone"], cover["Time zone"]
        assert re.search(r"\d{2}:\d{2} JST \(Alpha Campus\); .+ E[SD]T \(Zulu Campus\)", cover["As of"]), cover["As of"]
        # one site: its own clock alone
        one = dict(fe.model(a, ADMIN, SITE["alpha"], "all", t)["cover"])
        assert one["As of"].endswith(" JST") and one["Time zone"].startswith("Asia/Tokyo"), one
        pdf = fp.build(a, ADMIN, None, "all", t)[0]
        assert b"UTC" not in pdf
    finally:
        a.close()


def test_the_pdf_header_fits_its_page_for_five_sites_on_two_clocks(tmp_path):
    """#607 review: the running header gives "as of" once, on the first clock, and a long site list as "X and n
    more", so it fits between the margins beside the PROVISIONAL stamp; the cover keeps each clock's time."""
    from baler.haystack_import import import_records
    from baler.single import findings_export as fe
    from baler.single import findings_pdf as fp

    a = _zoned(tmp_path, {"alpha": "Tokyo", "zulu": "Toronto"})
    try:
        more = [{"id": {"_kind": "ref", "val": k}, "dis": n, "site": {"_kind": "marker"}, "tz": z} for k, n, z in (
            ("north", "Northgate Medical Centre", "Tokyo"), ("river", "Riverside Distribution Hub", "Toronto"),
            ("west", "Westfield Secondary School", "Toronto"))]
        import_records(a.store, [oh.from_hayson(r) for r in more], "site")
        t = time.time()
        _faults_muted_acked(a, t)
        m = fe.model(a, ADMIN, None, "all", t)
        assert len(m["chosen"]) == 5 and m["provisional"], m["chosen"]
        head = fp.header(m)
        room = fp.PAGE_W - 2 * fp.M - fp.STAMP_W
        assert fp.width(head, fp.HEADER_SIZE) <= room, (fp.width(head, fp.HEADER_SIZE), room, head)
        assert head.startswith("Findings log · Alpha Campus and 4 more · as of ") and \
            head.endswith("(times: each site's own clock)"), head
        assert head.count(":") == 2, head  # one time (hh:mm) and the clock words, not one per clock
        cover = dict(m["cover"])["As of"]
        assert "JST" in cover and re.search(r"E[SD]T", cover), cover  # the cover still gives each clock
        assert fp.build(a, ADMIN, None, "all", t)[0].startswith(b"%PDF")
    finally:
        a.close()


@pytest.fixture
def two_clocks(tmp_path):
    a = _zoned(tmp_path, {"alpha": "Tokyo", "zulu": "Toronto"})
    on = _faults_muted_acked(a, time.time())
    with a.pool.connection() as conn:  # the form makes this one's mute: none yet
        conn.execute("DELETE FROM alarm_mutes")
    srv, base, _hdr = _serve(a)
    yield a, base, on
    srv.shutdown()
    a.close()


def test_times_on_the_sites_clock_in_a_browser(two_clocks):
    """tests/e2e/single_ui_site_clock.js"""
    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    a, base, on = two_clocks
    t0 = time.time()
    r = subprocess.run(["node", str(E2E / "single_ui_site_clock.js")],
                       env={**os.environ, "BASE": base, "PASS": PW, "SHOTS": os.environ.get("BALER_UI_SHOTS", "")},
                       capture_output=True, text=True, timeout=240, check=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 10, r.stdout
    with a.pool.connection() as conn:  # the end the form offered (4 hours on, on Tokyo's clock) is that moment
        (until,) = conn.execute("SELECT until FROM alarm_mutes WHERE alarm_id = ?", (on,)).fetchone()
    assert t0 + 4 * H - 120 <= until <= time.time() + 4 * H + 60, (until - t0) / H
