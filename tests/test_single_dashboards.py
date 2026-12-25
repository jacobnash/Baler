"""Dashboards on single-node (baler.single.dashboards): tiles built without
code, scoped to a site or the portfolio, a view from a saved function, the
printable report, a scheduled email report, and who may edit."""

from __future__ import annotations

import email
import email.policy
import json
import socketserver
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import ClassVar

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")
requests = pytest.importorskip("requests")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "bench"))
import dataset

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
    # a KPI per site, as a job would compute it
    r = requests.post(base + "/script/run", headers=h, json={"code": (
        "idx = pd.date_range(end=pd.Timestamp.now(tz='UTC').floor('h'), periods=3, freq='h')\n"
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
    assert kpi["kind"] == "kpi" and kpi["total"] == 140.0 and kpi["unit"] == "kWh", kpi
    assert {r["dis"]: r["value"] for r in kpi["rows"]} == {"Riverside Hospital": 100.0, "Northgate Clinic": 40.0}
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
    assert msg["To"] == "fm@example.com, cfo@example.com" and msg["Subject"].strip().startswith("Weekly <energy> (pastWeek (20")  # QA B5: the word and the date it meant
    parts = {p.get_content_type(): p.get_payload(decode=True).decode() for p in msg.walk() if not p.is_multipart()}
    assert "140" in parts["text/plain"] and "<svg" in parts["text/html"]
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
    app, base, hdr, sites, _ = live
    h = hdr()
    r = requests.post(base + "/script/run", headers=h, json={"code": (
        "idx = pd.date_range(end=pd.Timestamp.now(tz='UTC').floor('h'), periods=2, freq='h')\n"
        "s = read_all('site')\n"
        "river = s[s['dis'].str.startswith('River')].iloc[0]\n"
        "eq = read_all('ahu and equip'); eq = eq[eq['siteRef'] == river['id']]\n"
        "for i, (_, e) in enumerate(eq.head(2).iterrows()):\n"
        "    kpi('Comfort share', pd.Series([50.0, 100.0 - 10 * i], index=idx), equip=e, unit='%')\n"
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
    rep = requests.get(base + f"/dashboards/{d}/report", headers=h)
    assert rep.status_code == 200, rep.text
    assert "mean of 1 site" in rep.text and "no figure: Northgate Clinic" in rep.text
