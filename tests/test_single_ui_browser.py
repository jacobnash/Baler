"""Single-node's screens in a real (headless Chromium) browser: first-run
setup, a trend, a rule's alarm acknowledged, a console grid
(tests/e2e/single_ui_smoke.js). Skips where Node and Playwright aren't
installed."""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

import synthetic_dataset as dataset

SCRIPT = Path(__file__).resolve().parent / "e2e" / "single_ui_smoke.js"


def _playwright() -> bool:
    if not shutil.which("node"):
        return False
    r = subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False)
    return r.returncode == 0


@pytest.mark.skipif(not _playwright(), reason="needs node with the playwright package")
def test_daily_screens_in_a_browser(tmp_path):
    from baler.haystack_import import import_records
    from baler.single import history
    from baler.single.app import App, make_server

    app = App(tmp_path / "data", graph_in_memory=True)  # no users: the first-run screen
    rows = [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))]
    import_records(app.store, rows, "site")
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    start = now - timedelta(days=2)
    ts = [start + timedelta(minutes=15 * i) for i in range(int((now - start).total_seconds() // 900))]
    pts = {r["bid"]: r for r in dataset.point_records(dataset.SMALL)}
    with app.pool.connection() as conn:
        for bid in ("s1.ahu1.dat", "s1.ahu1.datsp"):
            vals = dataset.series(pts[bid], dataset.timestamps(dataset.YEAR_START, dataset.YEAR_START + (now - start)))
            history.write_point_values(conn, [(f"urn:point:haystack/site/{bid}", float(v), t, "°F")
                                              for t, v in zip(ts, vals.tolist())])
        # a day ago, six hours of the outside air damper hunting at 12 minutes, trended every minute
        t0 = now - timedelta(hours=30)
        history.write_point_values(conn, [
            ("urn:point:haystack/site/s1.ahu1.oad",
             round(40 + 15 * math.sin(2 * math.pi * i / 12) * (60 <= i < 420) + 0.5 * math.sin(i * 1.7), 2),
             t0 + timedelta(minutes=i), "%") for i in range(480)])
        # the meters, for the Energy tab: six days, so a week's baseline has whole days to fit (QA B6 leaves
        # partial days out of it)
        mts = [now - timedelta(days=6) + timedelta(minutes=15 * i) for i in range(6 * 96)]
        for bid, kw in (("s1.mtr1.kw", 100.0), ("s2.mtr1.kw", 50.0)):
            history.write_point_values(conn, [(f"urn:point:haystack/site/{bid}", kw, t, "kW") for t in mts])
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    hooks: list[bytes] = []

    class Hook(BaseHTTPRequestHandler):  # the webhook a notification target posts to
        def do_POST(self):
            hooks.append(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass
    hook = ThreadingHTTPServer(("127.0.0.1", 0), Hook)
    threading.Thread(target=hook.serve_forever, daemon=True).start()
    try:
        env = {**os.environ, "BASE": f"http://127.0.0.1:{srv.server_address[1]}",
               "HOOK": f"http://127.0.0.1:{hook.server_address[1]}/hook",
               "SHOTS": os.environ.get("BALER_UI_SHOTS", "")}
        r = subprocess.run(["node", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=300, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 49, r.stdout
        assert [json.loads(b)["event"] for b in hooks] == ["test"]
    finally:
        hook.shutdown()
        srv.shutdown()
        app.close()


@pytest.mark.skipif(not _playwright(), reason="needs node with the playwright package")
def test_each_role_is_shown_what_it_can_use(tmp_path):
    """tests/e2e/single_ui_roles.js: the controls each role sees, a viewer's way to a fault's
    evidence from a dashboard, and New dashboard leaving the open one alone."""
    from baler.haystack_import import import_records
    from baler.single import dashboards, history, rule_packs
    from baler.single.app import App, make_server

    app = App(tmp_path / "data", graph_in_memory=True)
    rows = [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))]
    import_records(app.store, rows, "site")
    pw = "roles-pass-2026"
    for role in ("admin", "operator", "viewer"):
        app.accounts.create_user(f"{role}@example.com", pw, role)
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    t0 = now - timedelta(hours=30)
    with app.pool.connection() as conn:  # the outside air damper hunting at 12 minutes, trended every minute
        history.write_point_values(conn, [
            ("urn:point:haystack/site/s1.ahu1.oad",
             round(40 + 15 * math.sin(2 * math.pi * i / 12) * (60 <= i < 420) + 0.5 * math.sin(i * 1.7), 2),
             t0 + timedelta(minutes=i), "%") for i in range(480)])
    rule_packs.apply(app, ["ahu_valve_hunting"], backfill_days=3)
    dash = dashboards.save(app, {"name": "Roles overview", "range": "pastWeek",
                                 "tiles": [{"type": "faults", "title": "Faults"}]}, None)
    from baler.single import sources

    sources.save(app, {"name": "Old SkySpark", "url": "http://127.0.0.1:9/api", "username": "reader",
                       "password": "x", "since": "2026-01-01"})
    assert sources.run(app, sources.sources(app, with_password=True)[0])["ok"] is False  # nothing listens on port 9
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        env = {**os.environ, "BASE": f"http://127.0.0.1:{srv.server_address[1]}", "PASS": pw, "DASH": str(dash["id"]),
               "SHOTS": os.environ.get("BALER_UI_SHOTS", "")}
        r = subprocess.run(["node", str(SCRIPT.with_name("single_ui_roles.js"))], env=env, capture_output=True, text=True,
                           timeout=300, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 16, r.stdout
        # the pages they asked for and can't open are in the audit (#599)
        rows = {(e["event"], e["who"], e["detail"].split(" (")[0]) for e in app.accounts.throttle.recent(1000)}
        for role in ("viewer", "operator"):
            assert ("view refused", f"{role}@example.com", f"GET /script/reference, as {role}") in rows, rows
        assert ("view refused", "viewer@example.com", "GET /auth/users, as viewer") in rows, rows
    finally:
        srv.shutdown()
        app.close()


@pytest.mark.skipif(not _playwright(), reason="needs node with the playwright package")
def test_a_new_webhook_row_is_shown_with_its_secret_whatever_order_the_replies_arrive_in(tmp_path):
    """tests/e2e/single_ui_notify_order.js (QA C6 F3): the Alarms tab's own list request, held so
    it lands after the new target is made but reaches the page first, or is answered before and
    reaches the page last. Before the fix the first showed the row with no secret beside it and
    the second took the new row away."""
    from baler.single.app import App, make_server

    app = App(tmp_path / "data", graph_in_memory=True)
    pw = "notify-pass-2026"
    app.accounts.create_user("admin@example.com", pw, "admin")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        env = {**os.environ, "BASE": f"http://127.0.0.1:{srv.server_address[1]}", "PASS": pw}
        r = subprocess.run(["node", str(SCRIPT.with_name("single_ui_notify_order.js"))], env=env, capture_output=True,
                           text=True, timeout=300, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 4, r.stdout
    finally:
        srv.shutdown()
        app.close()


@pytest.mark.skipif(not _playwright(), reason="needs node with the playwright package")
def test_a_late_reply_never_undoes_what_a_panel_last_showed(tmp_path):
    """tests/e2e/single_ui_reply_order.js (the sweep after QA C6 F3): the overrides list after a
    relinquish, an alarm acknowledged during a refresh, and the site calendar after the site is
    changed, and a record's save coming back after another record was selected, each with the older
    reply held until the panel has redrawn. Before the shared check, each showed the older state: the
    override in force again, the alarm unacknowledged, the first site's calendar under the second
    site's name, the pane switched back to the saved record."""
    from baler.haystack_import import import_records
    from baler.single.app import App, make_server

    app = App(tmp_path / "data", graph_in_memory=True)
    recs = json.loads(json.dumps(dataset.records(dataset.SMALL)))
    for r in recs:
        if r["id"]["val"] == "s1.ahu1.dat":
            r["writable"] = {"_kind": "marker"}
    import_records(app.store, [oh.from_hayson(r) for r in recs], "site")
    pw = "order-pass-2026"
    app.accounts.create_user("admin@example.com", pw, "admin")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        env = {**os.environ, "BASE": f"http://127.0.0.1:{srv.server_address[1]}", "PASS": pw}
        r = subprocess.run(["node", str(SCRIPT.with_name("single_ui_reply_order.js"))], env=env, capture_output=True,
                           text=True, timeout=300, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 8, r.stdout
    finally:
        srv.shutdown()
        app.close()


@pytest.mark.skipif(not _playwright(), reason="needs node with the playwright package")
def test_every_time_is_in_the_sites_zone_and_says_so_whatever_the_browsers(tmp_path):
    """tests/e2e/single_ui_time_zone.js (#407): a browser in Tokyo, a site in New York. Today, Alarms (its
    "updated" stamp, a fault's times, the mute dialog's end time) and the pages no site owns show every time in
    New York's zone, named. Before, Alarms and those pages used the browser's zone and named none."""
    from baler.haystack_import import import_records
    from baler.single import calc_engine, calcs, history
    from baler.single.app import App, make_server

    app = App(tmp_path / "data", graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))], "site")
    pw = "zone-pass-2026"
    app.accounts.create_user("admin@example.com", pw, "admin")
    app.accounts.create_user("none@example.com", pw, "viewer", sites=[])
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    with app.pool.connection() as conn:  # readings for the rule the page adds, so a fault is open
        history.write_point_values(conn, [("urn:point:haystack/site/s1.ahu1.dat", 55.0, now - timedelta(minutes=15 * i), "°F")
                                          for i in range(8)])
        history.write_point_values(conn, [  # 100 kW, 200 kW...: each day's energy tells which day it is
            ("urn:point:haystack/site/s1.mtr1.kw", 100.0 * (1 + (now - t).days), t, "kW")
            for t in (now - timedelta(minutes=15 * i) for i in range(4 * 96))])
    calcs.save(app, {"name": "DAT copy", "targets": "ahu", "inputs": {"t": "discharge and air and temp and sensor"},
                     "interval": "15min", "fold": "mean", "unit": "°F", "expr": "t"}, "admin@example.com")
    calc_engine.tick(app)  # so its state says when it was last computed
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        assert _me(srv, pw)["tz"] == dataset.IANA  # how the zone reaches the page
        assert _me(srv, pw, "none@example.com")["tz"] == "UTC"  # no site: the install's, not that of sites it can't see
        env = {**os.environ, "BASE": f"http://127.0.0.1:{srv.server_address[1]}", "PASS": pw}
        r = subprocess.run(["node", str(SCRIPT.with_name("single_ui_time_zone.js"))], env=env, capture_output=True,
                           text=True, timeout=300, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 21, r.stdout
    finally:
        srv.shutdown()
        app.close()


@pytest.mark.skipif(not _playwright(), reason="needs node with the playwright package")
def test_a_chart_is_drawn_in_its_sites_zone_and_names_it(tmp_path):
    """tests/e2e/single_ui_chart_zone.js (#473): sites in Boston and Chicago, an install in UTC, a browser in Tokyo.
    A point's trend, a finding's evidence and a dashboard tile of one site's points are on that site's clock; a chart
    over both sites is on the install's; each names its zone. Each point reads its site's hour of the day."""
    from zoneinfo import ZoneInfo

    from test_single_findings import _rec, uri

    from baler.haystack_import import import_records
    from baler.single import calcs, dashboards, history
    from baler.single import findings as fx
    from baler.single.app import App, make_server

    app = App(tmp_path / "data", graph_in_memory=True)
    zones = {"boston": "New_York", "chicago": "Chicago"}
    recs = []
    for s, tz in zones.items():
        recs += [_rec(s, site=True, tz=tz, dis=s.title()),
                 _rec(f"{s}.ahu", equip=True, ahu=True, siteRef="@" + s, dis=f"{s[0].upper()}-AHU"),
                 _rec(f"{s}.hour", point=True, his=True, kind="Number", unit="h", temp=True, sensor=True, tz=tz,
                      equipRef=f"@{s}.ahu", siteRef="@" + s, dis=f"{s.title()} hour"),
                 _rec(f"{s}.mtr", equip=True, elec=True, meter=True, siteRef="@" + s, dis=f"{s.title()} meter"),
                 _rec(f"{s}.kw", point=True, his=True, kind="Number", unit="kW", elec=True, power=True, sensor=True,
                      tz="UTC" if s == "chicago" else tz,  # a meter point tagged with another zone than its site's
                      equipRef=f"@{s}.mtr", siteRef="@" + s, dis=f"{s.title()} kW")]
    import_records(app.store, [oh.from_hayson(r) for r in recs], "site")
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    # a day over at both sites (30 h back is past Chicago's midnight) and still inside what findings look back over
    noon = (now - timedelta(hours=30)).replace(hour=12)
    local = {s: ZoneInfo(f"America/{tz}") for s, tz in zones.items()}
    # a fault over Boston's noon that day: a finding's chart covers its fault period (#470), so 12:00 is on its axis
    fault_at = noon.astimezone(local["boston"]).replace(hour=12).timestamp()
    with app.pool.connection() as conn:
        history.write_point_values(conn, [(uri(f"{s}.{p}"), float(t.astimezone(z).hour), t, u) for s, z in local.items()
                                          for t in (now - timedelta(minutes=15 * i) for i in range(4 * 96))
                                          for p, u in (("hour", "h"), ("kw", "kW"))])
        conn.execute("INSERT INTO rules (id, name, filter, code, created_at, pack_rule) VALUES "
                     "('r-hc', 'Runs at night', 'temp', 'his.gt(10)', 0, 'ahu_heat_cool')")
        conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, cleared_at, backfilled) "
                     "VALUES ('r-hc', ?, 'm', 'warning', ?, ?, 0)",
                     (uri("boston.hour"), fault_at - 3600, fault_at + 3600))
        conn.execute("INSERT INTO record_edits (ts, entity_uri, action, detail) VALUES (?, ?, 'edit', '{}')",
                     (noon.timestamp(), "urn:equip:haystack:site:boston.ahu"))
    fx.sync(app, now.timestamp())
    with app.pool.connection() as conn:
        (finding,) = conn.execute("SELECT id FROM findings").fetchone()
    dash = dashboards.save(app, {"name": "Hours", "range": noon.date().isoformat(), "tiles": [
        {"type": "chart", "title": "Boston", "filter": 'temp and siteRef->dis=="Boston"', "interval": "1h"},
        {"type": "chart", "title": "Both", "filter": "temp", "interval": "1h"}]}, "admin@example.com")
    calc = calcs.save(app, {"name": "Hour copy", "targets": "ahu", "inputs": {"t": "temp"}, "interval": "1h", "fold": "mean",
                            "unit": "h", "expr": "t"}, "admin@example.com")
    pw = "zone-pass-2026"
    app.accounts.create_user("admin@example.com", pw, "admin")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        env = {**os.environ, "BASE": f"http://127.0.0.1:{srv.server_address[1]}", "PASS": pw, "FINDING": str(finding),
               "DASH": str(dash["id"]), "CALC": str(calc["id"]), "AT": str(int(noon.timestamp() * 1000)),
               "DAY": noon.date().isoformat(), "HOURS_AT_UTC_NOON": ",".join(str(noon.astimezone(z).hour) for z in local.values())}
        r = subprocess.run(["node", str(SCRIPT.with_name("single_ui_chart_zone.js"))], env=env, capture_output=True,
                           text=True, timeout=300, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 35, r.stdout
    finally:
        srv.shutdown()
        app.close()


def _me(srv, pw: str, email: str = "admin@example.com") -> dict:
    import urllib.request

    base = f"http://127.0.0.1:{srv.server_address[1]}"
    req = urllib.request.Request(base + "/auth/login", json.dumps({"email": email, "password": pw}).encode(),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as f:
        token = json.load(f)["token"]
    with urllib.request.urlopen(urllib.request.Request(base + "/auth/me", headers={"Authorization": f"Bearer {token}"}),
                                timeout=30) as f:
        return json.load(f)
