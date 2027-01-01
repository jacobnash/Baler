"""Dashboards on single-node (baler.single.dashboards): tiles built without
code, scoped to a site or the portfolio, a view from a saved function, the
printable report, a scheduled email report, and who may edit."""

from __future__ import annotations

import email
import email.policy
import json
import re
import socketserver
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import ClassVar

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")
requests = pytest.importorskip("requests")

import synthetic_dataset as dataset

UTC = timezone.utc


class _Smtp(socketserver.StreamRequestHandler):
    got: ClassVar[list] = []

    def handle(self):
        w = self.wfile.write
        w(b"220 sink\r\n")
        data, in_data = [], False
        for raw in self.rfile:
            line = raw.decode().rstrip("\r\n")
            if in_data:
                if line == ".":
                    _Smtp.got.append("\n".join(data))
                    in_data = False
                    w(b"250 ok\r\n")
                else:
                    data.append(line[1:] if line.startswith("..") else line)
                continue
            cmd = line.split(" ")[0].upper()
            if cmd in ("EHLO", "HELO"):
                w(b"250 sink\r\n")
            elif cmd == "DATA":
                in_data = True
                w(b"354 go\r\n")
            elif cmd == "QUIT":
                w(b"221 bye\r\n")
                return
            else:
                w(b"250 ok\r\n")


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    from baler.haystack_import import import_records
    from baler.single import history as hist
    from baler.single.app import App, make_server

    app = App(tmp_path_factory.mktemp("dash"), graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))],
                   "site")
    for email_, role in (("admin@example.com", "admin"), ("op@example.com", "operator"),
                         ("viewer@example.com", "viewer")):
        app.accounts.create_user(email_, "correct-horse-9", role)
    t0 = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - timedelta(hours=6)
    with app.pool.connection() as conn:  # discharge air temps on both sites: s1 runs warmer
        hist.write_point_values(conn, [(f"urn:point:haystack/site/{s}.ahu1.dat", base + i, t0 + timedelta(hours=i))
                                       for s, base in (("s1", 60.0), ("s2", 50.0)) for i in range(6)])
    srv = make_server(app, "127.0.0.1", 0)
    smtp = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Smtp)
    for s in (srv, smtp):
        threading.Thread(target=s.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def hdr(email_="admin@example.com"):
        tok = requests.post(base + "/auth/login", json={"email": email_, "password": "correct-horse-9"}).json()["token"]
        return {"Authorization": f"Bearer {tok}"}
    h = hdr()
    # a KPI per site, as a job would compute it: one value a site-local day, on the three days that last ended
    # (#412: a KPI tile shows the KPI page's figure, which counts whole site-local days)
    r = requests.post(base + "/script/run", headers=h, json={"code": (
        "idx = pd.date_range(end=pd.Timestamp.now(tz='America/New_York').normalize() - pd.Timedelta(days=1), periods=3, freq='D')\n"
        "for _, s in read_all('site').iterrows():\n"
        "    kpi('Energy use', pd.Series([1.0, 2.0, 100.0 if s['dis'].startswith('River') else 40.0], index=idx),"
        " site=s, unit='kWh')\n")})
    assert r.json()["ok"], r.text
    sites = {s["dis"]: s["id"] for s in requests.post(base + "/script/run", headers=h, json={
        "code": "read_all('site')[['id', 'dis']].to_dict('records')"}).json()["value"]}
    yield app, base, hdr, sites, smtp.server_address[1]
    for s in (srv, smtp):
        s.shutdown()
    app.close()


TILES = [
    {"type": "kpi", "title": "Energy", "name": "Energy use", "fold": "last", "rollup": "sum"},
    {"type": "chart", "title": "Discharge air", "filter": "discharge and air and temp and sensor", "interval": "1h"},
    {"type": "table", "title": "AHUs", "filter": "ahu", "columns": ["dis", "siteRef"]},
    {"type": "alarms", "title": "Open alarms"},
]


def _page(base, h, name):
    """The KPI page's figures (GET /kpis): each site's, and the portfolio's. A KPI tile shows these (#412)."""
    k = requests.get(base + "/kpis", headers=h, params={"kpi": name, "range": "pastWeek"}).json()
    return {s["dis"]: s["value"] for s in k["sites"]}, k["portfolio"]["value"]


def _tile(k):
    return {r["dis"]: r["value"] for r in k["rows"]}, k["total"]


def test_a_portfolio_dashboard_rolls_up_and_a_site_picker_narrows_it(live):
    app, base, hdr, sites, _ = live
    h = hdr("op@example.com")  # an operator assembles it: no code
    r = requests.post(base + "/dashboards", headers=h, json={"name": "Portfolio", "range": "pastWeek", "tiles": TILES})
    assert r.status_code == 200, r.text
    did = r.json()["id"]
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at) VALUES (?,?,?,?,?)",
                     ("r1", "urn:point:haystack/site/s2.ahu1.dat", "too warm", "major", time.time()))

    v = requests.get(base + f"/dashboards/{did}/data", headers=hdr("viewer@example.com")).json()
    kpi, chart, table, alarms = (t["data"] for t in v["tiles"])
    # the tile was saved to show each site's latest day, added up across sites: a kWh adds, so it is honoured, made
    # from the KPI page's daily figures (whose total over the days is 103 and 43, 146 in all)
    assert kpi["kind"] == "kpi" and kpi["total"] == 140.0 and kpi["unit"] == "kWh", kpi
    assert {r["dis"]: r["value"] for r in kpi["rows"]} == {"Riverside Hospital": 100.0, "Northgate Clinic": 40.0}
    assert _page(base, h, "Energy use") == ({"Riverside Hospital": 103.0, "Northgate Clinic": 43.0}, 146.0)
    # the latest day is one day for the whole tile, named (#412, round 6)
    assert re.fullmatch(r"Figures for \d{1,2} [A-Z][a-z]{2} \d{4}, added up across 2 sites\.", kpi["rollup_text"]), kpi["rollup_text"]
    assert kpi["rollup_words"] == "added up across 2 sites" and "not used" not in (kpi["rollup_note"] or "")
    assert chart["kind"] == "chart" and {s["name"] for s in chart["series"]} == {"Riverside Hospital",
                                                                                "Northgate Clinic"}, chart
    assert table["kind"] == "table" and table["columns"] == ["dis", "siteRef"] and len(table["rows"]) >= 2
    assert "Northgate Clinic" in {r[1] for r in table["rows"]}  # refs shown by name
    assert [a["message"] for a in alarms["rows"]] == ["too warm"]

    # the site picker: one site, without changing the saved dashboard
    one = requests.get(base + f"/dashboards/{did}/data", headers=h,
                       params={"sites": sites["Riverside Hospital"]}).json()
    kpi, chart, table, alarms = (t["data"] for t in one["tiles"])
    assert kpi["total"] == 100.0 and [s["name"] for s in chart["series"]] == ["Riverside Hospital"]
    assert {r[1] for r in table["rows"]} == {"Riverside Hospital"} and alarms["rows"] == []
    assert requests.get(base + f"/dashboards/{did}", headers=h).json()["scope"] == {"sites": [], "equips": []}


def test_a_view_defined_by_a_saved_function(live):
    _, base, hdr, sites, _ = live
    h = hdr()
    r = requests.post(base + "/script/functions", headers=h, json={"name": "warmest", "code": (
        "def warmest(sites=None, equips=None, range='pastWeek'):\n"
        "    pts = read_all('discharge and air and temp and sensor')\n"
        "    if sites: pts = pts[pts['siteRef'].isin(sites)]\n"
        "    his = his_read(list(pts['id']), range)\n"
        "    return pd.DataFrame({'point': his.columns, 'max': his.max().values}).sort_values('max')\n")})
    assert r.status_code == 200, r.text
    did = requests.post(base + "/dashboards", headers=h, json={
        "name": "Python view", "range": "pastWeek", "scope": {"sites": [sites["Northgate Clinic"]]},
        "tiles": [{"type": "function", "fn": "warmest"}, {"type": "function", "fn": "nope"}]}).json()["id"]
    v = requests.get(base + f"/dashboards/{did}/data", headers=hdr("viewer@example.com")).json()
    good, bad = (t["data"] for t in v["tiles"])
    assert good["kind"] == "table" and good["columns"] == ["point", "max"] and good["rows"][0][1] == 55.0, good
    assert bad["kind"] == "error" and "nope" in bad["error"]  # one broken tile doesn't sink the rest


def test_a_report_prints_a_functions_chart_whose_labels_are_no_times(live):
    """A saved function's labels can be months or weekdays: printed as they are, never a refused report."""
    _, base, hdr, _, _ = live
    h = hdr()
    for fn, ts in (("bymonth", ["2026-10", "2026-11"]), ("byday", ["Mon", "Tue"]), ("bydate", ["2026-10-01", "2026-10-02"])):
        r = requests.post(base + "/script/functions", headers=h, json={"name": fn, "code": (
            f"def {fn}(sites=None, equips=None, range='pastWeek'):\n"
            f"    return {{'kind': 'chart', 'ts': {ts!r}, 'series': [{{'name': 'a', 'unit': '', 'values': [1.0, 2.0]}}]}}\n")})
        assert r.status_code == 200, r.text
        did = requests.post(base + "/dashboards", headers=h, json={
            "name": fn, "range": "pastWeek", "tiles": [{"type": "function", "fn": fn}]}).json()["id"]
        got = requests.get(base + f"/dashboards/{did}/report", headers=h)
        assert got.status_code == 200, got.text
        assert all(f">{x}</text>" in got.text for x in ts), got.text


def test_the_report_prints_and_emails_on_schedule(live, monkeypatch):
    from baler.single import dashboards

    app, base, hdr, _, smtp_port = live
    for k, v in {"BALER_SMTP_HOST": "127.0.0.1", "BALER_SMTP_PORT": str(smtp_port),
                 "BALER_SMTP_FROM": "baler@example.com", "BALER_SMTP_TLS": "none"}.items():
        monkeypatch.setenv(k, v)
    h = hdr()
    r = requests.post(base + "/dashboards", headers=h, json={
        "name": "Weekly <energy>", "range": "pastWeek", "tiles": TILES,
        "report_schedule": "daily 07:00", "report_to": "fm@example.com, cfo@example.com"})
    assert r.status_code == 200, r.text
    d = r.json()
    page = requests.get(base + f"/dashboards/{d['id']}/report", headers=h)
    assert page.status_code == 200 and page.headers["Content-Type"].startswith("text/html")
    assert "Weekly &lt;energy&gt;" in page.text and "<svg" in page.text and "Riverside Hospital" in page.text
    assert "default-src 'none'" in page.headers["Content-Security-Policy"]

    # not due yet; then due
    _Smtp.got.clear()
    assert dashboards.tick(app, now=d["next_report"] - 60) == []
    assert dashboards.tick(app, now=d["next_report"] + 1) == [d["id"]]
    for _ in range(100):
        if _Smtp.got:
            break
        time.sleep(0.1)
    assert len(_Smtp.got) == 1
    msg = email.message_from_string(_Smtp.got[0], policy=email.policy.default)  # unfolds a long subject
    assert msg["To"] == "fm@example.com, cfo@example.com" and msg["Subject"].strip().startswith("PROVISIONAL: Weekly <energy> (pastWeek (20")  # QA B5: the word and the date it meant; pastWeek runs to now, so provisional (file 17 #15)
    parts = {p.get_content_type(): p.get_payload(decode=True).decode() for p in msg.walk() if not p.is_multipart()}
    assert "140" in parts["text/plain"] and "<svg" in parts["text/html"]  # each site's latest day, added up
    again = dashboards.get(app, d["id"])
    assert again["last_report_error"] is None and again["next_report"] > d["next_report"]


def test_who_may_edit_and_what_is_refused(live):
    _, base, hdr, _, _ = live
    v = hdr("viewer@example.com")
    assert requests.post(base + "/dashboards", headers=v, json={"name": "x", "tiles": []}).status_code == 403
    assert requests.get(base + "/dashboards", headers=v).status_code == 200
    assert requests.get(base + "/dashboards").status_code == 401
    h = hdr("op@example.com")
    for bad in ({"name": "", "tiles": []}, {"name": "x", "tiles": [{"type": "script", "code": "1"}]},
                {"name": "x", "tiles": [{"type": "chart", "filter": "temp", "interval": "1h; import os"}]},
                {"name": "x", "tiles": [{"type": "function", "fn": "os.system"}]},
                {"name": "x", "tiles": [], "report_schedule": "daily 07:00"},
                {"name": "x", "tiles": [], "report_schedule": "daily 07:00", "report_to": "a@b\nBcc: c@d"}):
        r = requests.post(base + "/dashboards", headers=h, json=bad)
        assert r.status_code == 400, (bad, r.text)
    did = requests.post(base + "/dashboards", headers=h, json={"name": "gone", "tiles": []}).json()["id"]
    assert requests.delete(base + f"/dashboards/{did}", headers=v).status_code == 403
    assert requests.delete(base + f"/dashboards/{did}", headers=h).json() == {"deleted": True}


def test_a_kpi_tile_lists_each_site_once_and_counts_sites_not_points(live):
    """Acceptance (operator, 5fc632b): a KPI with two points at one site was listed twice and the tile said
    "mean of 4 sites" for three sites, leaving out a site with no figure. Each site is one row (its points folded
    with the tile's roll-up), the count is of sites with a figure, and a site without one is listed as such."""
    _app, base, hdr, _sites, _ = live
    h = hdr()
    r = requests.post(base + "/script/run", headers=h, json={"code": (
        "idx = pd.date_range(end=pd.Timestamp.now(tz='America/New_York').normalize() - pd.Timedelta(days=1), periods=2, freq='D')\n"
        "s = read_all('site')\n"
        "river = s[s['dis'].str.startswith('River')].iloc[0]\n"
        "eq = read_all('ahu and equip'); eq = eq[eq['siteRef'] == river['id']]\n"
        "for i, (_, e) in enumerate(eq.head(2).iterrows()):\n"
        "    kpi('Comfort share', pd.Series([100.0 - 10 * i] * 2, index=idx), equip=e, unit='%')\n"
        "len(eq)\n")})
    assert r.json()["ok"], r.text
    assert r.json()["value"] >= 2, "the fixture needs two AHUs at Riverside"
    d = requests.post(base + "/dashboards", headers=h, json={"name": "Comfort", "range": "pastWeek", "tiles": [
        {"type": "kpi", "title": "Comfort", "name": "Comfort share", "fold": "last", "rollup": "mean"}]}).json()["id"]
    k = requests.get(base + f"/dashboards/{d}/data", headers=h).json()["tiles"][0]["data"]
    names = [x["dis"] for x in k["rows"]]
    assert len(names) == len(set(names)), names                      # no site twice
    by = {x["dis"]: x["value"] for x in k["rows"]}
    assert by == {"Riverside Hospital": 95.0}, by
    assert k["no_figure"] == ["Northgate Clinic"] and k["counted"] == 1 and k["total"] == 95.0, k
    assert _tile(k) == _page(base, h, "Comfort share")
    rep = requests.get(base + f"/dashboards/{d}/report", headers=h)
    assert rep.status_code == 200, rep.text
    assert "averaged across 1 site" in rep.text and "no figure: Northgate Clinic" in rep.text


def test_who_made_a_dashboard_is_not_shown_to_a_viewer(live):
    """Review L5: created_by is an email now; a viewer doesn't see it (as /jobs), an operator does."""
    _, base, hdr, _, _ = live
    did = requests.post(base + "/dashboards", headers=hdr("op@example.com"), json={"name": "mine", "tiles": []}).json()["id"]
    for who, shown in (("viewer@example.com", False), ("op@example.com", True)):
        h = hdr(who)
        listed = next(d for d in requests.get(base + "/dashboards", headers=h).json() if d["id"] == did)
        one = requests.get(base + f"/dashboards/{did}", headers=h).json()
        assert ("created_by" in listed, "created_by" in one) == (shown, shown), (who, listed, one)
        if shown:
            assert one["created_by"] == "op@example.com"


def test_the_report_carries_every_warning_the_screen_shows_and_states_its_alarm_count():
    """Acceptance run 3 (energy manager, 5fc632b): the PDF dropped the Hospital's "doubtful" warning the screen
    showed, and listed fewer open alarms than the screen with no word about scope. Export = screen: the report
    (HTML for print/PDF, and the emailed text) carries each data-quality warning, marks the doubtful site, and
    states how many alarms were open in scope when it was made, and whether the list is cut."""
    from baler.single import dashboards as db

    v = {"name": "Portfolio", "range": "pastMonth", "resolved": None, "scope": {"sites": [], "equips": []},
         "generated_at": "2026-12-24T01:00:00+00:00", "tiles": [
             {"type": "energy", "title": "Energy", "data": {
                 "kind": "energy", "range": "pastMonth",
                 "totals": {"kwh": 1000.0, "cost": None, "doubtful": True,
                            "doubtful_reason": "Demo Hospital: includes 1 doubtful day"},
                 "sites": [{"dis": "Demo Hospital", "kwh": 600.0, "peak_kw": 1.0, "cost": None, "currency": None,
                            "kwh_per_area": None, "kwh_per_area_unit": None, "hdd": None, "cdd": None,
                            "doubtful": True, "doubtful_reason": "includes 1 doubtful day"},
                           {"dis": "Demo Office", "kwh": 400.0, "peak_kw": 1.0, "cost": None, "currency": None,
                            "kwh_per_area": None, "kwh_per_area_unit": None, "hdd": None, "cdd": None,
                            "doubtful": False}]}},
             {"type": "alarms", "title": "Open alarms", "data": {
                 "kind": "alarms", "open": 205,
                 "rows": [{"point": f"P{i}", "rule": "r", "message": "m", "severity": "warning",
                           "opened_at": 1798070400, "acked": False} for i in range(200)]}}]}
    page = db.render_html(v)
    assert "Doubtful: Demo Hospital: includes 1 doubtful day" in page
    assert "⚠ doubtful" in page                       # the site's own row is marked
    assert "205 open alarms in scope when this was generated (the first 200 listed)" in page
    text = db.render_text(v)
    assert "WARNING Doubtful: Demo Hospital" in text and "205 open alarms in scope" in text


def test_a_percent_kpi_is_averaged_never_added_on_the_tile_the_report_and_the_kpi_view(live):
    """Acceptance runs 2 and 3 (5fc632b): "Zone comfort 4335.4 %" and "188.5 %/day": a script-written % KPI took
    the default roll-up, sum, over days and sites. A % is averaged wherever it is rolled up, even when the tile
    or the calc says sum, and the page and the report say so."""
    _app, base, hdr, _sites, _ = live
    h = hdr()
    r = requests.post(base + "/script/run", headers=h, json={"code": (
        "idx = pd.date_range(end=pd.Timestamp.now(tz='America/New_York').normalize() - pd.Timedelta(days=1), periods=3, freq='D')\n"
        "s = read_all('site')\n"
        "for i, (_, site) in enumerate(s.head(2).iterrows()):\n"
        "    kpi('Comfort pct', pd.Series([60.0 + 20 * i] * 3, index=idx), site=site, unit='%')\n"
        "len(s)\n")})
    assert r.json()["ok"], r.text
    d = requests.post(base + "/dashboards", headers=h, json={"name": "Pct", "range": "pastWeek", "tiles": [
        {"type": "kpi", "title": "Said sum", "name": "Comfort pct", "fold": "mean", "rollup": "sum"},
        {"type": "kpi", "title": "Default", "name": "Comfort pct", "fold": "mean"}]}).json()["id"]
    tiles = requests.get(base + f"/dashboards/{d}/data", headers=h).json()["tiles"]
    for t in tiles:
        k = t["data"]
        assert k["rollup"] == "mean" and k["total"] == 70.0, k
        assert _tile(k) == _page(base, h, "Comfort pct")
        assert "averaged over days and sites" in k["rollup_note"]  # the KPI's own note, as GET /kpis below
    assert "That setting is not used: a sum of its figures would be wrong" in tiles[0]["data"]["rollup_note"]
    assert "not used" not in tiles[1]["data"]["rollup_note"]  # a mean over days, the KPI's own
    assert tiles[0]["data"]["rollup_note"].count("can't be added up") == 1  # said once, not again for the tile
    rep = requests.get(base + f"/dashboards/{d}/report", headers=h).text
    assert "That setting is not used" in rep and "70" in rep
    k = requests.get(base + "/kpis", headers=h, params={"kpi": "Comfort pct", "range": "pastWeek"}).json()
    assert k["rollup"] == "mean" and "averaged over days and sites" in k["rollup_note"], k
    assert "%/day" not in (k["rate_unit"] or ""), k["rate_unit"]


def test_a_tile_that_folds_by_sum_never_adds_up_days_of_a_level_or_a_rate(live):
    """Review of 65a6f5f (H2): a tile's own fold (each site's days) said sum and was obeyed: 70 % on each of 3
    days read 210 %. A quantity that doesn't add (a %, kW, volts: calcs.not_added) is averaged over the days
    instead, and the tile and the report say so. kWh still adds."""
    _app, base, hdr, _sites, _ = live
    h = hdr()
    r = requests.post(base + "/script/run", headers=h, json={"code": (
        "idx = pd.date_range(end=pd.Timestamp.now(tz='America/New_York').normalize() - pd.Timedelta(days=1), periods=3, freq='D')\n"
        "s = read_all('site')\n"
        "for i, (_, site) in enumerate(s.head(2).iterrows()):\n"
        "    kpi('Fold pct', pd.Series([60.0 + 20 * i] * 3, index=idx), site=site, unit='%')\n"
        "    kpi('Fold kW', pd.Series([60.0 + 20 * i] * 3, index=idx), site=site, unit='kW')\n"
        "    kpi('Fold kWh', pd.Series([60.0 + 20 * i] * 3, index=idx), site=site, unit='kWh')\n"
        "len(s)\n")})
    assert r.json()["ok"], r.text
    d = requests.post(base + "/dashboards", headers=h, json={"name": "Folds", "range": "pastWeek", "tiles": [
        {"type": "kpi", "title": "pct", "name": "Fold pct", "fold": "sum", "rollup": "mean"},
        {"type": "kpi", "title": "kW", "name": "Fold kW", "fold": "sum", "rollup": "mean"},
        {"type": "kpi", "title": "kWh", "name": "Fold kWh", "fold": "sum", "rollup": "mean"}]}).json()["id"]
    pct, kw, kwh = (t["data"] for t in requests.get(base + f"/dashboards/{d}/data", headers=h).json()["tiles"])
    for k, name in ((pct, "Fold pct"), (kw, "Fold kW")):  # not added up over days: the KPI's own figure, and why
        assert sorted(x["value"] for x in k["rows"]) == [60.0, 80.0] and k["total"] == 70.0, k
        assert "That setting is not used: a sum of its figures would be wrong" in (k["rollup_note"] or ""), k
        assert _tile(k) == _page(base, h, name)
    # kWh adds: each site's total over the days, averaged across the sites, as the tile was saved to show
    assert sorted(x["value"] for x in kwh["rows"]) == [180.0, 240.0] and kwh["total"] == 210.0, kwh
    assert _page(base, h, "Fold kWh")[1] == 420.0  # the KPI's own: the sites added up
    assert "can't be added up" not in kwh["rollup_note"] and "not used" not in kwh["rollup_note"], kwh
    assert kwh["rollup_text"].startswith("Total for the ") and kwh["rollup_text"].endswith(", averaged across 2 sites.")
    rep = requests.get(base + f"/dashboards/{d}/report", headers=h).text
    assert rep.count("That setting is not used") == 2 and rep.count("figures can") == 2, rep
    assert "210.00 <small>%" not in rep and "210.00 <small>kW<" not in rep and "210.00 <small>kWh<" in rep


def test_a_temperature_difference_kpi_sums_on_a_tile(live):
    """Review 4 of c20b640 (H1): a change in temperature (Δ°F) adds, over days and over sites: a Δ°F KPI saved with
    roll-up sum parses, and its tile folds and rolls up by sum, with no note."""
    from baler.single import calcs

    try:
        d, refused = calcs.parse({"name": "Lift", "shape": "kpi", "targets": "site", "inputs": {"t": "zone and temp"},
                                  "expr": "t - t.shift(1)", "fold": "sum", "unit": "Δ°F",
                                  "kpi": {"rollup": "sum"}}), None
    except calcs.CalcError as e:
        d, refused = {}, str(e)
    assert refused is None, f"a Δ°F KPI with roll-up sum is refused: {refused}"
    assert d["kpi"]["rollup"] == "sum" and d["fold"] == "sum"
    _app, base, hdr, _sites, _ = live
    h = hdr()
    r = requests.post(base + "/script/run", headers=h, json={"code": (
        "idx = pd.date_range(end=pd.Timestamp.now(tz='America/New_York').normalize() - pd.Timedelta(days=1), periods=3, freq='D')\n"
        "s = read_all('site')\n"
        "for i, (_, site) in enumerate(s.head(2).iterrows()):\n"
        "    kpi('Lift dF', pd.Series([60.0 + 20 * i] * 3, index=idx), site=site, unit='Δ°F')\n"
        "len(s)\n")})
    assert r.json()["ok"], r.text
    d = requests.post(base + "/dashboards", headers=h, json={"name": "Lift", "range": "pastWeek", "tiles": [
        {"type": "kpi", "title": "dF", "name": "Lift dF", "fold": "sum", "rollup": "sum"}]}).json()["id"]
    [t] = requests.get(base + f"/dashboards/{d}/data", headers=h).json()["tiles"]
    k = t["data"]
    assert sorted(x["value"] for x in k["rows"]) == [180.0, 240.0] and k["total"] == 420.0, k
    assert _tile(k) == _page(base, h, "Lift dF")
    # no note that it was averaged, nor that the tile's setting is unused: only the KPI's own, that no calc declares it
    assert k["rollup"] == "sum" and "can't be added up" not in k["rollup_note"] and "no longer used" not in k["rollup_note"], k


def test_the_scheduled_report_is_stamped_provisional_when_its_figures_may_change(monkeypatch):
    """File 17 #15 (orchestrator): the scheduled (emailed) report carries the doubtful-data warning and is stamped
    provisional, in its subject and body, as is a report whose period runs to now; a final one isn't stamped."""
    from types import SimpleNamespace

    from baler import mailer
    from baler.single import dashboards as db

    energy = {"type": "energy", "title": "Energy", "data": {
        "kind": "energy", "range": "lastMonth", "totals": {"kwh": 1000.0, "cost": None, "doubtful": True,
                                                          "doubtful_reason": "Demo Hospital: includes 1 doubtful day"},
        "sites": [{"dis": "Demo Hospital", "kwh": 600.0, "peak_kw": 1.0, "cost": None, "currency": None,
                   "kwh_per_area": None, "kwh_per_area_unit": None, "hdd": None, "cdd": None, "doubtful": True,
                   "doubtful_reason": "includes 1 doubtful day"}]}}
    resolved = {"first": "2026-11-01", "last": "2026-11-30", "tz": "America/New_York", "dates": "2026-11-01..2026-11-30",
                "partial": False}
    sent = []
    monkeypatch.setattr(mailer, "send", lambda to, subject, text, html=None: sent.append((subject, text, html)))

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def transaction(self):
            return self

        def execute(self, *a):
            return None

    app = SimpleNamespace(pool=SimpleNamespace(connection=lambda: _Conn()))
    for tiles, partial, stamped in (([energy], False, True), ([], True, True), ([], False, False)):
        v = {"name": "Monthly", "range": "lastMonth", "resolved": {**resolved, "partial": partial},
             "generated_at": "2026-12-24T01:00:00+00:00", "tiles": tiles, "scope": {"sites": [], "equips": []}}
        monkeypatch.setattr(db, "view", lambda app, d, v=v: v)
        db.send_report(app, {"id": "x", "name": "Monthly", "report_to": "a@example.com"})
        subject, text, page = sent[-1]
        assert subject.startswith("PROVISIONAL: ") is stamped, subject
        assert ("PROVISIONAL" in text) is stamped and ("PROVISIONAL" in page) is stamped, text
    assert "Energy: energy data doubtful" in sent[0][1] and "WARNING Doubtful: Demo Hospital" in sent[0][1]
    assert "last day is still in progress" in sent[1][1] and "to now: the last day in progress" in sent[1][1]



# ------------------------------------------------------------------ export = screen, every mark on every channel
# Review of 65a6f5f (M3): the report dropped marks the page shows (each non-good site's reason, the goal marks'
# error, the energy tile's "energy only" note), and the emailed text dropped "no figure". One dashboard with every
# mark, every channel it goes out on, each mark looked for on each: a new mark or channel is one line here.
SAYS_U = "energy data doubtful: the register went backwards 2 times"
SAYS_F = "the calc is failing: Daily kWh: division by zero"
MARKS_ERR = "the calcs named 'Mixed' fold up differently (mean, sum): give them one roll-up"
FAKE_KPI = {"kind": "kpi", "total": 5.0, "rollup": "sum", "unit": "kWh", "counted": 1, "no_figure": ["Eastside Annex"],
            "rows": [{"site": "a", "dis": "Riverside Hospital", "value": 5.0, "points": 1, "data_status": "uncertain",
                      "data_says": SAYS_U},
                     {"site": "b", "dis": "Northgate Clinic", "value": None, "points": 1, "data_status": "failed",
                      "data_says": SAYS_F},
                     {"site": "c", "dis": "Westway Office", "value": 2.0, "points": 1, "data_status": "good",
                      "data_says": "computed on full data: every whole day in range counted"}]}
FAKE_MARKS_ERR = {"kind": "kpi", "total": 3.0, "rollup": "sum", "unit": "kWh", "counted": 1, "marks_error": MARKS_ERR,
                  "rows": [{"site": "a", "dis": "Riverside Hospital", "value": 3.0, "points": 1}]}
FAKE_ENERGY = {"kind": "energy", "range": "pastWeek", "resolved": None,
               "totals": {"kwh": 1000.0, "cost": 120.5, "currency": "USD", "doubtful": False,
                          "cost_note": "Riverside Hospital: demand and fixed charges are billed by calendar month",
                          "cost_includes": "energy only: demand and fixed are billed by calendar month, and no whole "
                                           "month is in this period"},
               "sites": [{"dis": "Riverside Hospital", "kwh": 1000.0, "peak_kw": 5.0, "cost": 120.5, "currency": "USD",
                          "kwh_per_area": None, "kwh_per_area_unit": None, "hdd": None, "cdd": None, "doubtful": False}]}


def _kpis(v):
    return [t["data"] for t in v["tiles"] if t["data"].get("kind") == "kpi"]


def _on_screen_row(v, dis, status, says):
    return any(r["dis"] == dis and r.get("data_status") == status and r.get("data_says") == says
               for d in _kpis(v) for r in d["rows"])


# mark: (what the page's data must hold for app.js renderTile to print it, the words the page prints)
MARKS = {
    "uncertain site": (lambda v: _on_screen_row(v, "Riverside Hospital", "uncertain", SAYS_U),
                       f"Riverside Hospital: uncertain: {SAYS_U}"),
    "failed site": (lambda v: _on_screen_row(v, "Northgate Clinic", "failed", SAYS_F),
                    f"Northgate Clinic: failed: {SAYS_F}"),
    "marks_error": (lambda v: any(d.get("marks_error") == MARKS_ERR for d in _kpis(v)), f"Goal marks: {MARKS_ERR}"),
    "what the cost includes": (lambda v: any(t["data"].get("kind") == "energy" and t["data"]["totals"]["cost"] is not None
                                             and t["data"]["totals"]["cost_includes"] for t in v["tiles"]),
                               ("(cost includes energy only: demand and fixed are billed by calendar month, and no whole "
                                "month is in this period)")),
    "no figure": (lambda v: any(d.get("no_figure") == ["Eastside Annex"] for d in _kpis(v)), "no figure: Eastside Annex"),
    "PROVISIONAL": (lambda v: bool(v.get("provisional")), "PROVISIONAL"),
}
CHANNELS = ("screen", "html report", "pdf (the printed report)", "email text", "email html")


def _plain(page: str) -> str:
    import html as H
    import re

    return " ".join(H.unescape(re.sub(r"<[^>]+>", " ", page)).split())


@pytest.fixture(scope="module")
def every_channel(live, tmp_path_factory):
    from baler import mailer
    from baler.single import dashboards as db

    app, base, hdr, _sites, _ = live
    h = hdr()
    d = requests.post(base + "/dashboards", headers=h, json={"name": "Marks", "range": "pastWeek", "tiles": [
        {"type": "kpi", "title": "Says", "name": "Energy use"}, {"type": "kpi", "title": "Err", "name": "Energy use"},
        {"type": "energy", "title": "Energy"}]}).json()["id"]
    mp = pytest.MonkeyPatch()
    mp.setattr(db, "_kpi_marks", lambda app, t, r, rng, s: {**(FAKE_KPI if t["title"] == "Says" else FAKE_MARKS_ERR)})
    mp.setitem(db.SERVER_TILES, "energy", lambda app, s, e, rng: dict(FAKE_ENERGY))
    sent = []
    mp.setattr(mailer, "send", lambda to, subject, body, html=None: sent.append((subject, body, html)))
    try:
        screen = requests.get(base + f"/dashboards/{d}/data", headers=h).json()
        page = requests.get(base + f"/dashboards/{d}/report", headers=h).text
        db.send_report(app, {**db.get(app, d), "report_to": "x@example.com"})
    finally:
        mp.undo()
    subject, body, mail_html = sent[0]
    return {"screen": screen, "html report": _plain(page), "pdf (the printed report)": _plain(page),
            "email text": subject + "\n" + body, "email html": _plain(mail_html)}


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("mark", list(MARKS))
def test_every_mark_the_screen_shows_is_on_every_channel(every_channel, mark, channel):
    on_screen, words = MARKS[mark]
    got = every_channel[channel]
    if channel == "screen":
        assert on_screen(got), f"{mark} isn't in the page's data"
    else:
        assert words in got, f"{mark}: {words!r} missing from the {channel}"


# ------------------------------------------------------------------ #496: a report that agrees with itself

def test_a_report_narrowed_to_a_unit_names_it_and_each_tile_says_what_it_does_not_follow(live):
    _, base, hdr, sites, _ = live
    h = hdr()
    did = requests.post(base + "/dashboards", headers=h, json={"name": "One room", "range": "lastMonth", "tiles": [
        {"type": "alarms", "title": "Alarms"}, {"type": "faults", "title": "Faults"}, {"type": "energy", "title": "Energy"},
        {"type": "table", "title": "AHUs", "filter": "ahu", "columns": ["dis"]}]}).json()["id"]
    sid = sites["Riverside Hospital"]
    v = requests.get(base + f"/dashboards/{did}/data", headers=h, params={"sites": sid}).json()
    unit = next(e for e in v["choices"]["equips"] if e["siteRef"] == sid)
    says = {t["type"]: t["data"].get("scope_says") for t in v["tiles"]}
    assert says["energy"] is None and "doesn't follow the period" in says["alarms"] and "doesn't follow the period" in says["table"]
    q = {"sites": sid, "equips": unit["id"]}
    page = requests.get(base + f"/dashboards/{did}/report", headers=h, params=q).text
    assert f"1 site (Riverside Hospital), 1 unit ({unit['dis']})" in page, page[:1500]
    assert "lists the alarms open when this was generated, whenever they opened" in _plain(page)
    assert "doesn't follow the equipment chosen: it shows each site's whole use" in _plain(page)


def test_the_count_of_units_not_judged_is_the_length_of_its_list(live):
    from baler.single import dashboards as db

    def e(n):
        return {"equip": f"site/u{n}", "equip_dis": f"Unit {n}", "site_dis": "Hospital", "says": "x",
                "state": "not_judged" if n in (3, 9) else "partly_checked",
                "not_judged": [{"reason": f"insufficient points {n}"}]}
    d = db._match_not_judged({"kind": "faults", "not_judged": [e(n) for n in range(1, 82)]})
    assert [x["equip_dis"] for x in d["not_judged"]] == ["Unit 3", "Unit 9"]  # the two counted, each once
    lines = db._not_judged_lines(d)
    assert lines[0] == "Unit 3 (Hospital): not judged: insufficient points 3"
    assert lines[2] == ("79 other units had a rule that could not check them as of now; only what that rule would have "
                        "found is missing:")
    assert len(lines) == 3 + 50 + 1 and lines[-1] == "and 29 more not judged"
    # and on a real install: the line's count is the list's
    app = live[0]
    tile = db.view(app, {"id": "d", "name": "D", "range": "pastWeek", "scope": {}, "tiles": [{"type": "faults"}]})["tiles"][0]["data"]
    assert tile["units_not_judged"]["not_judged"] == len(tile["not_judged"]) + tile.get("not_judged_more", 0) > 0
    assert all(x["not_judged"] for x in tile["not_judged"])  # each with why


def test_no_two_lines_of_a_reports_chart_share_colour_and_dash():
    """#499: printed in grey, lines are told apart by their dash, and the legend shows each as it is drawn."""
    from baler.single import dashboards as db

    page = db._svg({"ts": ["2026-06-01T00:00:00Z", "2026-06-01T01:00:00Z"],
                    "series": [{"name": f"Line {i}", "values": [i, i + 1]} for i in range(8)]}, "UTC")
    drawn = re.findall(r'<polyline fill="none" (stroke=.*?) points=', page)
    legend = re.findall(r'<line [^>]*?(stroke=.*?)/></svg> (Line \d)', page)
    assert len(set(drawn)) == 8 and [x for x, _n in legend] == drawn
    dashes = [x.partition("dasharray=")[2] for x in drawn]
    assert len(set(dashes[:5])) == 5, dashes

    # #628: a ninth line and more are drawn too, each still its own colour and dash
    page = db._svg({"ts": ["2026-06-01T00:00:00Z", "2026-06-01T01:00:00Z"],
                    "series": [{"name": f"Line {i}", "values": [i, i + 1]} for i in range(12)]}, "UTC")
    drawn = re.findall(r'<polyline fill="none" (stroke=.*?) points=', page)
    assert len(drawn) == 12 == len(set(drawn)) and "Line 11" in page
